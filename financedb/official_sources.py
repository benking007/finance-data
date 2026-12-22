"""Official-source fetchers for datasets that are not on Tushare.

History and incremental jobs still use the catalog profiles, date windows,
checkpoints and business tables. This module only replaces the upstream read.

SEC requires FINANCEDB_SEC_CONTACT or SEC_CONTACT (real name and email).
Chinabond curve ids and the FRED CSV/API fallback follow fin-data at
ai-agent-platform commit 10300a2. Third-party fund adapters share the HTTP
transport, not an assertion that their source is an official institution.
"""

from __future__ import annotations

from calendar import monthrange
from collections import OrderedDict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from importlib import import_module
from urllib.parse import urlsplit
from urllib.request import getproxies_environment, proxy_bypass_environment
import csv
import io
import json
import os
import re
import time
from threading import Lock
from xml.etree import ElementTree
from zipfile import ZipFile

import httpx

from . import ops_log
from .business_tables import business_tables
from .ingest import (
    SHANGHAI, STREAMED_SEC_DATASETS, HourlyQuotaError, IngestError, RequestError, SourceRows, _check_cancelled, _wait,
)


NYFED_NOTICE = (
    "The Federal Reserve Bank of New York makes no warranty, express or implied, "
    "as to the accuracy or completeness of the reference rates, and expressly disclaims "
    "any warranty of merchantability or fitness for a particular purpose. The New York Fed "
    "does not sanction or endorse any particular use of these rates and is not responsible "
    "for this reproduction."
)
BLS_NOTICE = (
    "BLS does not endorse any derived product or this redistribution. "
    "retrieved_on is the retrieval date. Unregistered access is limited to 25 requests a day, "
    "25 series a request and 10 years a request; an identical request is reused for one hour."
)
DOL_NOTICE = (
    "Weekly initial and continued claims are the U.S. Department of Labor ETA series, "
    "not the BLS unemployment rate. The Department of Labor does not endorse derived results. "
    "retrieved_on is the retrieval date."
)
TREASURY_NOTICE = (
    "Source: U.S. Department of the Treasury Fiscal Data API, no registration. "
    "Auction results and average interest rates on outstanding debt only. "
    "This dataset does not add another Treasury yield curve."
)
CHINABOND_NOTICE = (
    "来源与 fin-data（ai-agent-platform 10300a2）中债官网任务相同："
    "yield.chinabond.com.cn 到期收益率明细。曲线为 AA+、AAA 中短期票据与国开债。"
    "利差为同一交易日、同一期限的 AA+ 中票减国开，单位基点。"
    "不含国债到期收益率，不写入 yc_cb。"
    "对外再分发前须另行核对中债条款；本库未获得中债单独授权。"
)
FRED_NOTICE = (
    "与 fin-data macro_store 相同的 FRED 入口：未设置 FRED_API_KEY 时读取 fredgraph.csv，"
    "设置后先试 FRED API 并在失败时改读 CSV。仅 CPIAUCSL、CPILFESL、A191RL1Q225SBEA、"
    "A191RO1Q156NBEA、WALCL。CPI 与核心 CPI 为同比，两条 GDP 为原值，"
    "WALCL 取当月最后一次观测并记在月末，单位百万美元。请署名 FRED 及原发布机构。"
    "不接需要密钥的 BEA，不重抓核心 PCE、失业率、零售、新屋、建筑许可和 PPI。"
)
SEC_NOTICE = (
    "来源为 SEC EDGAR，不保存申报全文。必须设置 FINANCEDB_SEC_CONTACT 或 SEC_CONTACT"
    "（真实姓名和邮箱），User-Agent 会带上该联系人。采集按每秒不超过 8 次。"
    "请注明数据来自 SEC EDGAR。"
)

STUDY_ADAPTERS = {
    "etf_tracker_curve": "official_tracker_curve",
    "imf_gold_reserves": "official_gold_reserves",
    "us_event_calendar": "official_us_calendar",
    "fed_official_speeches": "official_fed_speeches",
}

OFFICIAL_DATASET_IDS = (
    *STUDY_ADAPTERS,
    "sec_filing_index",
    "sec_company_facts",
    "sec_form4_trade",
    "sec_13f_holding",
    "nyfed_reference_rate",
    "treasury_auction",
    "treasury_avg_rate",
    "dol_ui_claims",
    "bls_u6",
    "bls_release_calendar",
    "cn_credit_curve",
    "fred_us_macro",
    "eia_weekly_petroleum",
    "eia_monthly_supply",
    "fred_us_series",
    "cn_retail",
    "cn_fai",
    "cn_goods_trade",
    "cn_dev_inv",
    "cn_budget_exp",
    "cn_rmb_credit",
    "cn_bop_bpm6",
    "us_tic_ltn",
    "cn_cfets_valuation",
    "cftc_comex_gold",
    "ecb_key_rate",
    "ecb_yield_curve",
    "ecb_fx",
    "bis_policy_rate",
    "fed_h6_money",
    "fed_h10_fx",
    "cftc_futures_cot",
    "eia_weekly_stocks",
    "lme_closing_stock",
    "issuer_bullion_holding",
    "us_etf_constituent",
    "cn_sf_flow",
    "cn_budget_rev",
    "cn_gov_fund",
    "cn_house_sales",
    "cn_cb_assets",
    "cn_annual_release",
    "hb_labor_ss",
    "cn_repo_fixing",
    "global_asset_daily",
    "sina_flash_news",
)
FUND_ADAPTERS = {key: table.info["profile"]["fund_module"] for key, table in business_tables.items()
                 if table.info["profile"].get("fund_module")}
SEC_DATASETS = {
    "sec_filing_index", "sec_company_facts", "sec_form4_trade", "sec_13f_holding",
}
FINANCIAL_FORMS = {"10-K", "10-K/A", "10-Q", "10-Q/A", "20-F", "20-F/A", "40-F", "40-F/A"}
FORM4_FORMS = {"4", "4/A"}
FORM13F_FORMS = {"13F-HR", "13F-HR/A"}
# One OfficialClient serves every SEC dataset. Incremental windows are a few
# days; history must not keep every daily index for the life of the process.
SEC_INDEX_CACHE_LIMIT = 32
YOY_QUANTUM = Decimal("1e-18")
# SEC counts requests per egress IP across every process. Each job builds its
# own OfficialClient, so the SEC pace is shared at module level.
SEC_MIN_INTERVAL = 0.125
_SEC_PACE_LOCK = Lock()
_sec_next_request = 0.0
_FUND_PACE_LOCK = Lock()
_fund_next_request = 0.0
_COMPANY_FACT_KEYS = (
    "cik", "taxonomy", "tag", "unit", "start_date", "end_date", "accession", "frame", "filed_date",
)
# Filings made on or after this date report 13F market value in dollars.
# Earlier filings report thousands of dollars and are scaled on the way in.
THIRTEEN_F_DOLLAR_START = date(2023, 1, 3)
NYFED_RATES = ("SOFR", "EFFR", "OBFR", "TGCR", "BGCR")
CHINABOND_BASE = "https://yield.chinabond.com.cn/cbweb-mn/yc/downBzqxDetail"
CHINABOND_CURVES = (
    ("cdb", "8a8b2ca037a7ca910137bfaa94fa5057", "中债国开债到期收益率"),
    ("mtn_aaplus", "2c90818811d3f4ae0111e8b341f560e0", "中债中短期票据到期收益率（AA+）"),
    ("mtn_aaa", "2c9081880fa9d507010fb8505b393fe7", "中债中短期票据到期收益率（AAA）"),
)
SPREAD_ID = "mtn_aaplus_minus_cdb"
SPREAD_NAME = "AA+中票减国开（同期限，基点）"
SPREAD_BASIS = "mtn_aaplus - cdb, same term, basis points"
FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv"
FRED_API = "https://api.stlouisfed.org/fred/series/observations"
FRED_SERIES = {
    "CPIAUCSL": {"freq": "m", "transform": "yoy", "unit": "%", "series_title": "美国 CPI 同比"},
    "CPILFESL": {"freq": "m", "transform": "yoy", "unit": "%", "series_title": "美国核心 CPI 同比"},
    "A191RL1Q225SBEA": {"freq": "q", "transform": "raw", "unit": "%", "series_title": "实际 GDP 季调折年率"},
    "A191RO1Q156NBEA": {"freq": "q", "transform": "raw", "unit": "%", "series_title": "实际 GDP 同比"},
    "WALCL": {"freq": "w", "transform": "month_end", "unit": "百万美元", "series_title": "美联储资产负债表"},
}
BLS_SERIES_URL = "https://api.bls.gov/publicAPI/v2/timeseries/data/"


def bls_schedule_url(year: int) -> str:
    return f"https://www.bls.gov/schedule/{year}/"
CLAIMS_URL = "https://oui.doleta.gov/unemploy/csv/ar539.csv"
# 50 states, DC, Puerto Rico and the Virgin Islands; every week since 1989.
CLAIMS_REPORTING_UNITS = 53
NYFED_URL = "https://markets.newyorkfed.org/api/rates/all/search.json"
AUCTION_URL = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/od/auctions_query"
AVG_RATE_URL = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v2/accounting/od/avg_interest_rates"
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "sept": 9,
    "oct": 10, "nov": 11, "dec": 12,
}


def is_official(profile) -> bool:
    return profile.get("provider") == "official"


def _is_sec(host: str) -> bool:
    return host == "sec.gov" or host.endswith(".sec.gov")


def forbidden_message(host: str, response) -> str:
    """Name the upstream and the kind of refusal behind an HTTP 403."""
    head = response.content[:8000].decode("utf-8", "replace")
    if _is_sec(host):
        if "Request Rate Threshold Exceeded" in head:
            return ("SEC 拒绝访问（HTTP 403，请求超过每秒 10 次的限速）。"
                    "同一出口 IP 上所有进程合计超限都会被封约 10 分钟，降速后自动恢复")
        return ("SEC 拒绝访问（HTTP 403，未声明的自动化工具）。核对运营站进程的 FINANCEDB_SEC_CONTACT "
                "是否为「姓名 邮箱」；格式正确仍被拒，说明出口 IP 被 SEC 标记，需要换出口或联系 opendata@sec.gov")
    if response.headers.get("cf-mitigated") == "challenge":
        return f"{host} 返回 Cloudflare 人机验证（HTTP 403），程序无法通过"
    return f"上游拒绝访问（HTTP 403，{host or '未知主机'}）"


def _peer_trace(peer: dict):
    """httpcore trace hook that records the address the TCP connection reached."""
    def record(name, info):
        if name == "connection.connect_tcp.complete":
            try:
                address = info["return_value"].get_extra_info("server_addr")
            except Exception:
                return
            if address:
                peer["address"] = address[0]
    return record


def _env_proxied(url: str) -> bool:
    parts = urlsplit(url)
    proxies = getproxies_environment()
    if not (proxies.get(parts.scheme) or proxies.get("all")):
        return False
    return not proxy_bypass_environment(parts.hostname or "", proxies)


def misdirected_detail(response, peer: str | None, *, proxied: bool) -> str:
    """Say which hop answered HTTP 421: the address reached, its Server/Via headers, and any proxy."""
    parts = [f"对端 {peer}" if peer else "对端地址未知"]
    for name in ("server", "via"):
        value = " ".join(str(response.headers.get(name) or "").split())[:80]
        if value:
            parts.append(f"{name.capitalize()} {value}")
    parts.append("经环境变量代理" if proxied else "未经代理")
    return "，".join(parts)


def sec_user_agent() -> str:
    """Build the SEC User-Agent from a real contact. Never invent a name."""
    raw = os.environ.get("FINANCEDB_SEC_CONTACT") or os.environ.get("SEC_CONTACT") or ""
    contact = " ".join(raw.split())
    name, _, email = contact.rpartition(" ")
    if not name or not _EMAIL.fullmatch(email):
        raise RequestError(
            "SEC 请求需要环境变量 FINANCEDB_SEC_CONTACT 或 SEC_CONTACT，内容为真实姓名和邮箱",
            stop_dataset=True,
        )
    return f"finance-data/1.0 ({contact})"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(node, name):
    for item in list(node):
        if _local(item.tag) == name:
            return item
    return None


def _text_at(node, path: tuple[str, ...]) -> str:
    current = node
    for name in path:
        current = _child(current, name) if current is not None else None
        if current is None:
            return ""
    valued = _child(current, "value")
    if valued is not None and (valued.text or "").strip():
        return valued.text.strip()
    return (current.text or "").strip()


def _decimal(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().replace(",", "")
    if not text or text in {".", "null", "NA", "N/A"}:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _num(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _iso(value: str) -> str:
    text = value.strip()
    if re.fullmatch(r"\d{8}", text):
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text[:10]):
        return text[:10]
    return ""


def _today() -> date:
    return datetime.now(SHANGHAI).date()


def _parse_day(value: str) -> date:
    text = value.strip()
    if re.fullmatch(r"\d{8}", text):
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return date.fromisoformat(text[:10])


def _window(profile, params) -> tuple[date, date]:
    request = profile["request"]
    if request.get("strategy") == "date":
        day = _parse_day(str(params[request.get("date_param", "trade_date")]))
        return day, day
    return _parse_day(str(params["start_date"])), _parse_day(str(params["end_date"]))


def _unique(rows: list[dict], key_fields: tuple[str, ...]) -> list[dict]:
    found = {}
    for row in rows:
        identity = tuple(row.get(name) for name in key_fields)
        previous = found.get(identity)
        if previous is None:
            found[identity] = row
        elif previous != row:
            raise IngestError("同一业务键出现不同的值")
    return list(found.values())


def _header_value(text: str, label: str) -> str:
    match = re.search(rf"(?m)^{re.escape(label)}:\s*(.+?)\s*$", text)
    return match.group(1).strip() if match else ""


def _xml_roots(text: str):
    roots = []
    for block in re.findall(r"<XML>(.*?)</XML>", text, flags=re.IGNORECASE | re.DOTALL):
        payload = block.strip()
        if not payload:
            continue
        try:
            roots.append(ElementTree.fromstring(payload))
        except ElementTree.ParseError:
            continue
    if not roots and "<" in text:
        try:
            roots.append(ElementTree.fromstring(text))
        except ElementTree.ParseError:
            return []
    return roots


def parse_master_index(text: str) -> list[dict]:
    """Parse an EDGAR master.idx file. Full documents are not retained."""
    rows = []
    for line in text.splitlines():
        if line.count("|") < 4:
            continue
        cik, name, form, filed, filename = [part.strip() for part in line.split("|", 4)]
        filed_on = _iso(filed)
        match = re.search(r"(\d{10}-\d{2}-\d{6})", filename)
        if not cik.isdigit() or not filed_on or not match:
            continue
        rows.append({
            "cik": cik.zfill(10),
            "company_name": " ".join(name.split()),
            "form_type": form,
            "filing_date": filed_on,
            "accession": match.group(1),
            "filename": filename.replace("\\", "/"),
        })
    return _unique(rows, ("accession",))


def normalize_13f_value(reported, filed_on: date) -> tuple[str, str, str]:
    """Return value_usd, value_reported and value_unit.

    Filings before 2023-01-03 use thousands of dollars. Later filings use dollars.
    """
    amount = _decimal(reported)
    if amount is None:
        raise IngestError("13F 持仓缺少可解析的市值")
    reported_text = _num(amount)
    if filed_on < THIRTEEN_F_DOLLAR_START:
        return _num(amount * 1000), reported_text, "USD_THOUSANDS"
    return reported_text, reported_text, "USD"


def parse_form4_submission(text: str, filing: dict) -> list[dict]:
    rows = []
    sequence = 0
    for root in _xml_roots(text):
        owners = [node for node in root.iter() if _local(node.tag) == "reportingOwner"]
        if not owners:
            owners = [root]
        transactions = [
            node for node in root.iter()
            if _local(node.tag) in {"nonDerivativeTransaction", "derivativeTransaction"}
        ]
        for owner in owners:
            owner_cik = _text_at(owner, ("reportingOwnerId", "rptOwnerCik")) or filing["cik"]
            owner_name = _text_at(owner, ("reportingOwnerId", "rptOwnerName"))
            relationship = _child(owner, "reportingOwnerRelationship")
            if relationship is None:
                relationship = owner
            for node in transactions:
                shares = _text_at(node, ("transactionAmounts", "transactionShares"))
                if _decimal(shares) is None:
                    continue
                sequence += 1
                kind = "derivative" if _local(node.tag) == "derivativeTransaction" else "non_derivative"
                title = _text_at(node, ("securityTitle",)) or _text_at(node, ("underlyingSecurity", "underlyingSecurityTitle"))
                flag = ""
                for item in node.iter():
                    if _local(item.tag) == "aff10b5One":
                        flag = "1" if (item.text or "").strip() in {"1", "true", "Y", "y"} else "0"
                        break
                rows.append({
                    "accession": filing["accession"],
                    "row_seq": str(sequence),
                    "filed_date": filing["filing_date"],
                    "issuer_cik": filing["cik"],
                    "issuer_name": _text_at(root, ("issuer", "issuerName")) or filing["company_name"],
                    "issuer_ticker": _text_at(root, ("issuer", "issuerTradingSymbol")),
                    "owner_cik": owner_cik.zfill(10) if owner_cik.isdigit() else owner_cik,
                    "owner_name": owner_name,
                    "is_director": _text_at(relationship, ("isDirector",)),
                    "is_officer": _text_at(relationship, ("isOfficer",)),
                    "is_ten_percent": _text_at(relationship, ("isTenPercentOwner",)),
                    "officer_title": _text_at(relationship, ("officerTitle",)),
                    "transaction_kind": kind,
                    "transaction_date": _iso(_text_at(node, ("transactionDate",))),
                    "transaction_code": _text_at(node, ("transactionCoding", "transactionCode")),
                    "acquired_disposed": _text_at(node, ("transactionAmounts", "transactionAcquiredDisposedCode")),
                    "shares": _num(_decimal(shares)),
                    "price": _num(price) if (price := _decimal(_text_at(node, ("transactionAmounts", "transactionPricePerShare")))) is not None else None,
                    "shares_owned_following": _num(following) if (following := _decimal(_text_at(node, ("postTransactionAmounts", "sharesOwnedFollowingTransaction")))) is not None else None,
                    "is_10b5_1": flag,
                    "security_title": title,
                })
    return _unique(rows, ("accession", "row_seq"))


def parse_13f_submission(text: str, filing: dict) -> list[dict]:
    filed_on = _parse_day(filing["filing_date"])
    period = _iso(_header_value(text, "CONFORMED PERIOD OF REPORT"))
    filer_name = _header_value(text, "COMPANY CONFORMED NAME") or filing["company_name"]
    rows = []
    sequence = 0
    for root in _xml_roots(text):
        tables = [node for node in root.iter() if _local(node.tag) == "infoTable"]
        for node in tables:
            reported = _text_at(node, ("value",))
            if _decimal(reported) is None:
                continue
            sequence += 1
            value_usd, value_reported, value_unit = normalize_13f_value(reported, filed_on)
            shares = _decimal(_text_at(node, ("shrsOrPrnAmt", "sshPrnamt")))
            rows.append({
                "accession": filing["accession"],
                "row_seq": str(sequence),
                "filed_date": filing["filing_date"],
                "period_of_report": period,
                "filer_cik": filing["cik"],
                "filer_name": filer_name,
                "cusip": _text_at(node, ("cusip",)),
                "issuer_name": _text_at(node, ("nameOfIssuer",)),
                "class_title": _text_at(node, ("titleOfClass",)),
                "value_usd": value_usd,
                "value_reported": value_reported,
                "value_unit": value_unit,
                "shares": _num(shares) if shares is not None else None,
                "share_type": _text_at(node, ("shrsOrPrnAmt", "sshPrnamtType")),
                "put_call": _text_at(node, ("putCall",)),
                "investment_discretion": _text_at(node, ("investmentDiscretion",)),
                "voting_sole": _num(vote) if (vote := _decimal(_text_at(node, ("votingAuthority", "Sole")))) is not None else None,
                "voting_shared": _num(vote) if (vote := _decimal(_text_at(node, ("votingAuthority", "Shared")))) is not None else None,
                "voting_none": _num(vote) if (vote := _decimal(_text_at(node, ("votingAuthority", "None")))) is not None else None,
            })
    return _unique(rows, ("accession", "row_seq"))


def _company_fact_row(cik: str, entity_name: str, tag, unit, item, filed_start: str, filed_end: str) -> dict | None:
    """One us-gaap fact whose filed date sits in the partition window."""
    if not isinstance(item, dict):
        return None
    filed = str(item.get("filed") or "")[:10]
    if len(filed) != 10 or not (filed_start <= filed <= filed_end):
        return None
    end = _iso(str(item.get("end") or ""))
    accession = str(item.get("accn") or "").strip()
    value = _decimal(item.get("val"))
    if not end or not accession or value is None:
        return None
    return {
        "cik": cik,
        "entity_name": entity_name,
        "taxonomy": "us-gaap",
        "tag": str(tag),
        "unit": str(unit),
        "start_date": _iso(str(item.get("start") or "")) or "point",
        "end_date": end,
        "filed_date": filed,
        "accession": accession,
        "frame": str(item.get("frame") or "").strip() or "-",
        "form": str(item.get("form") or ""),
        "fy": str(item.get("fy") or ""),
        "fp": str(item.get("fp") or ""),
        "value": _num(value),
    }


def parse_company_facts(payload: dict, *, cik: str, entity_name: str, filed_on: str) -> list[dict]:
    facts = ((payload or {}).get("facts") or {}).get("us-gaap") or {}
    name = (payload or {}).get("entityName") or entity_name
    rows = []
    if not isinstance(facts, dict):
        return rows
    for tag, spec in facts.items():
        if not isinstance(spec, dict):
            continue
        units = spec.get("units") or {}
        if not isinstance(units, dict):
            continue
        for unit, items in units.items():
            if not isinstance(items, list):
                continue
            for item in items:
                row = _company_fact_row(cik, name, tag, unit, item, filed_on, filed_on)
                if row is not None:
                    rows.append(row)
    return _unique(rows, _COMPANY_FACT_KEYS)


class _JsonCursor:
    """Walk JSON bytes, building values only for the objects the caller asks for."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.i = 0
        self.n = len(data)

    def _ws(self) -> None:
        data, i, n = self.data, self.i, self.n
        while i < n and data[i] in b" \t\r\n":
            i += 1
        self.i = i

    def _peek(self) -> int:
        self._ws()
        if self.i >= self.n:
            raise ValueError("JSON 提前结束")
        return self.data[self.i]

    def _expect(self, byte: int) -> None:
        if self._peek() != byte:
            raise ValueError("JSON 格式无效")
        self.i += 1

    def _literal(self, text: bytes):
        self._ws()
        if not self.data.startswith(text, self.i):
            raise ValueError("JSON 字面量无效")
        self.i += len(text)
        if text == b"true":
            return True
        if text == b"false":
            return False
        return None

    def _skip_string(self) -> None:
        self._expect(0x22)
        data, i, n = self.data, self.i, self.n
        while i < n:
            char = data[i]
            if char == 0x5C:
                if i + 1 >= n:
                    break
                i += 6 if data[i + 1] == 0x75 else 2
                continue
            if char == 0x22:
                self.i = i + 1
                return
            i += 1
        raise ValueError("JSON 字符串未结束")

    def _parse_string(self) -> str:
        self._expect(0x22)
        data, n = self.data, self.n
        i = self.i
        chars: list[str] = []
        while i < n:
            char = data[i]
            if char == 0x22:
                self.i = i + 1
                return "".join(chars)
            if char == 0x5C:
                if i + 1 >= n:
                    break
                escaped = data[i + 1]
                plain = {
                    0x22: '"', 0x5C: "\\", 0x2F: "/", 0x62: "\b", 0x66: "\f",
                    0x6E: "\n", 0x72: "\r", 0x74: "\t",
                }
                if escaped in plain:
                    chars.append(plain[escaped])
                    i += 2
                    continue
                if escaped == 0x75 and i + 5 < n:
                    try:
                        chars.append(chr(int(data[i + 2:i + 6], 16)))
                    except ValueError as exc:
                        raise ValueError("JSON 字符串转义无效") from exc
                    i += 6
                    continue
                raise ValueError("JSON 字符串转义无效")
            if char < 0x20:
                raise ValueError("JSON 字符串含控制字符")
            if char < 0x80:
                chars.append(chr(char))
                i += 1
                continue
            width = 2 if char < 0xE0 else 3 if char < 0xF0 else 4 if char < 0xF8 else 0
            if not width or i + width > n:
                raise ValueError("JSON 字符串编码无效")
            try:
                chars.append(data[i:i + width].decode("utf-8"))
            except UnicodeDecodeError as exc:
                raise ValueError("JSON 字符串编码无效") from exc
            i += width
        raise ValueError("JSON 字符串未结束")

    def _skip_number(self) -> None:
        self._ws()
        start = self.i
        data, n = self.data, self.n
        i = start
        if i < n and data[i] == 0x2D:
            i += 1
        digits = i
        while i < n and 48 <= data[i] <= 57:
            i += 1
        if i == digits:
            raise ValueError("JSON 数字无效")
        if i < n and data[i] == 0x2E:
            i += 1
            fraction = i
            while i < n and 48 <= data[i] <= 57:
                i += 1
            if i == fraction:
                raise ValueError("JSON 数字无效")
        if i < n and data[i] in b"eE":
            i += 1
            if i < n and data[i] in b"+-":
                i += 1
            exponent = i
            while i < n and 48 <= data[i] <= 57:
                i += 1
            if i == exponent:
                raise ValueError("JSON 数字无效")
        self.i = i

    def _parse_number(self) -> Decimal:
        self._ws()
        start = self.i
        self._skip_number()
        try:
            return Decimal(self.data[start:self.i].decode("ascii"))
        except InvalidOperation as exc:
            raise ValueError("JSON 数字无效") from exc

    def _skip_value(self) -> None:
        char = self._peek()
        if char == 0x22:
            self._skip_string()
        elif char == 0x7B:
            self._skip_object()
        elif char == 0x5B:
            self._skip_array()
        elif char == 0x74:
            self._literal(b"true")
        elif char == 0x66:
            self._literal(b"false")
        elif char == 0x6E:
            self._literal(b"null")
        else:
            self._skip_number()

    def _skip_object(self) -> None:
        self._expect(0x7B)
        while True:
            if self._peek() == 0x7D:
                self.i += 1
                return
            self._skip_string()
            self._expect(0x3A)
            self._skip_value()
            if self._peek() == 0x2C:
                self.i += 1
                continue
            if self._peek() == 0x7D:
                self.i += 1
                return
            raise ValueError("JSON 对象格式无效")

    def _skip_array(self) -> None:
        self._expect(0x5B)
        while True:
            if self._peek() == 0x5D:
                self.i += 1
                return
            self._skip_value()
            if self._peek() == 0x2C:
                self.i += 1
                continue
            if self._peek() == 0x5D:
                self.i += 1
                return
            raise ValueError("JSON 数组格式无效")

    def _walk_object(self, on_key) -> None:
        self._expect(0x7B)
        while True:
            if self._peek() == 0x7D:
                self.i += 1
                return
            key = self._parse_string()
            self._expect(0x3A)
            on_key(key)
            if self._peek() == 0x2C:
                self.i += 1
                continue
            if self._peek() == 0x7D:
                self.i += 1
                return
            raise ValueError("JSON 对象格式无效")

    def _parse_fact(self) -> dict:
        self._expect(0x7B)
        item = {}
        wanted = {"start", "end", "accn", "fy", "fp", "form", "filed", "frame", "val"}
        while True:
            if self._peek() == 0x7D:
                self.i += 1
                return item
            key = self._parse_string()
            self._expect(0x3A)
            if key in wanted:
                item[key] = self._parse_scalar()
            else:
                self._skip_value()
            if self._peek() == 0x2C:
                self.i += 1
                continue
            if self._peek() == 0x7D:
                self.i += 1
                return item
            raise ValueError("JSON 对象格式无效")

    def _parse_scalar(self):
        char = self._peek()
        if char == 0x22:
            return self._parse_string()
        if char == 0x74:
            return self._literal(b"true")
        if char == 0x66:
            return self._literal(b"false")
        if char == 0x6E:
            return self._literal(b"null")
        if char in b"{[":
            self._skip_value()
            return None
        return self._parse_number()


def rows_from_company_facts(payload: bytes | str, *, cik: str, entity_name: str,
                            filed_start: str, filed_end: str | None = None) -> list[dict]:
    """Read companyfacts JSON without retaining taxonomies or dates this dataset drops.

    Only us-gaap concepts, their units, and facts filed inside
    ``filed_start``..``filed_end`` become rows. Other taxonomies, labels, and
    historical facts are skipped and not kept.
    """
    if isinstance(payload, str):
        data = payload.encode("utf-8")
    else:
        data = payload
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    filed_end = filed_end or filed_start
    cursor = _JsonCursor(data)
    cursor._ws()
    if cursor.i >= cursor.n:
        raise ValueError("SEC companyfacts 不是有效 JSON")
    if cursor._peek() != 0x7B:
        cursor._skip_value()
        cursor._ws()
        if cursor.i < cursor.n:
            raise ValueError("SEC companyfacts 不是有效 JSON")
        return []
    rows: list[dict] = []
    context = {"cik": cik, "entity_name": entity_name}

    def on_root(key: str) -> None:
        if key == "entityName":
            if cursor._peek() == 0x22:
                name = cursor._parse_string().strip()
                if name:
                    context["entity_name"] = name
            else:
                cursor._skip_value()
        elif key == "facts":
            _read_facts(cursor, rows, context, filed_start, filed_end)
        else:
            cursor._skip_value()

    cursor._walk_object(on_root)
    cursor._ws()
    if cursor.i < cursor.n:
        raise ValueError("SEC companyfacts 不是有效 JSON")
    name = context["entity_name"]
    for row in rows:
        row["entity_name"] = name
    return _unique(rows, _COMPANY_FACT_KEYS)


def _read_facts(cursor: _JsonCursor, rows: list[dict], context: dict, filed_start: str, filed_end: str) -> None:
    if cursor._peek() != 0x7B:
        cursor._skip_value()
        return

    def on_taxonomy(key: str) -> None:
        if key == "us-gaap":
            _read_taxonomy(cursor, rows, context, filed_start, filed_end)
        else:
            cursor._skip_value()

    cursor._walk_object(on_taxonomy)


def _read_taxonomy(cursor: _JsonCursor, rows: list[dict], context: dict, filed_start: str, filed_end: str) -> None:
    if cursor._peek() != 0x7B:
        cursor._skip_value()
        return

    def on_tag(tag: str) -> None:
        _read_concept(cursor, rows, context, tag, filed_start, filed_end)

    cursor._walk_object(on_tag)


def _read_concept(cursor: _JsonCursor, rows: list[dict], context: dict, tag: str,
                  filed_start: str, filed_end: str) -> None:
    if cursor._peek() != 0x7B:
        cursor._skip_value()
        return

    def on_field(key: str) -> None:
        if key == "units":
            _read_units(cursor, rows, context, tag, filed_start, filed_end)
        else:
            cursor._skip_value()

    cursor._walk_object(on_field)


def _read_units(cursor: _JsonCursor, rows: list[dict], context: dict, tag: str,
                filed_start: str, filed_end: str) -> None:
    if cursor._peek() != 0x7B:
        cursor._skip_value()
        return

    def on_unit(unit: str) -> None:
        _read_fact_array(cursor, rows, context, tag, unit, filed_start, filed_end)

    cursor._walk_object(on_unit)


def _read_fact_array(cursor: _JsonCursor, rows: list[dict], context: dict, tag: str, unit: str,
                     filed_start: str, filed_end: str) -> None:
    if cursor._peek() != 0x5B:
        cursor._skip_value()
        return
    cursor.i += 1
    while True:
        if cursor._peek() == 0x5D:
            cursor.i += 1
            return
        if cursor._peek() == 0x7B:
            item = cursor._parse_fact()
            row = _company_fact_row(
                context["cik"], context["entity_name"], tag, unit, item, filed_start, filed_end,
            )
            if row is not None:
                rows.append(row)
        else:
            cursor._skip_value()
        if cursor._peek() == 0x2C:
            cursor.i += 1
            continue
        if cursor._peek() == 0x5D:
            cursor.i += 1
            return
        raise ValueError("JSON 数组格式无效")


def apply_fred_transform(points: list[tuple[date, Decimal]], freq: str, transform: str):
    """Match fin-data macro_store: CPI year-over-year, GDP raw, WALCL month-end.

    Each result is (published_date, published_value, source_observation_date, raw_level).
    Year-over-year compares with the observation dated one year earlier. A
    missing month (FRED has no October 2025 CPI) leaves that month and the one
    a year later without a value; fin-data took the 12th previous observation
    and shifted every later month by one. The percent is quantized to the
    DECIMAL(45, 18) storage scale.
    """
    ordered = sorted(points, key=lambda item: item[0])
    if transform == "month_end":
        buckets: dict[tuple[int, int], tuple[date, Decimal]] = {}
        for observed, value in ordered:
            buckets[(observed.year, observed.month)] = (observed, value)
        published = []
        for (year, month), (observed, value) in sorted(buckets.items()):
            published.append((date(year, month, monthrange(year, month)[1]), value, observed, value))
        return published
    if transform == "raw":
        return [(observed, value, observed, value) for observed, value in ordered]
    if transform == "yoy":
        if freq not in {"m", "q"}:
            raise IngestError(f"FRED 同比只支持月度和季度（{freq}）")
        levels = dict(ordered)
        published = []
        for observed, value in ordered:
            try:
                previous = levels.get(observed.replace(year=observed.year - 1))
            except ValueError:
                previous = None
            if previous is None or previous == 0:
                continue
            percent = ((value / previous - 1) * 100).quantize(YOY_QUANTUM)
            published.append((observed, percent, observed, value))
        return published
    raise IngestError(f"未知 FRED 加工方式 {transform}")


def parse_fred_csv(text: str, series_id: str) -> list[tuple[date, Decimal]]:
    if "DATE" not in text[:120] and "observation_date" not in text[:120]:
        raise IngestError(f"FRED CSV 格式异常（{series_id}）")
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        raise IngestError(f"FRED CSV 为空（{series_id}）")
    header = [item.strip() for item in lines[0].split(",")]
    try:
        value_index = header.index(series_id)
    except ValueError:
        value_index = 1 if len(header) > 1 else 0
    points = []
    for line in lines[1:]:
        cells = [item.strip() for item in line.split(",")]
        if len(cells) <= value_index:
            continue
        try:
            observed = date.fromisoformat(cells[0][:10])
        except ValueError:
            continue
        value = _decimal(cells[value_index])
        if value is not None:
            points.append((observed, value))
    return points


def parse_fred_api(payload: dict, series_id: str) -> list[tuple[date, Decimal]]:
    observations = payload.get("observations") if isinstance(payload, dict) else None
    if not isinstance(observations, list):
        raise IngestError(f"FRED API 响应异常（{series_id}）")
    points = []
    for row in observations:
        if not isinstance(row, dict):
            continue
        try:
            observed = date.fromisoformat(str(row.get("date") or "")[:10])
        except ValueError:
            continue
        value = _decimal(row.get("value"))
        if value is not None:
            points.append((observed, value))
    return points


def _xlsx_sheet_rows(payload: bytes) -> list[list[str]]:
    try:
        archive = ZipFile(BytesIO(payload))
    except Exception as exc:
        raise IngestError("中债曲线文件不是有效的工作簿") from exc
    with archive:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
            for item in root.iter():
                if _local(item.tag) == "si":
                    shared.append("".join(node.text or "" for node in item.iter() if _local(node.tag) == "t"))
        sheet_name = next((name for name in archive.namelist() if name.startswith("xl/worksheets/sheet")), "")
        if not sheet_name:
            raise IngestError("中债曲线文件缺少工作表")
        root = ElementTree.fromstring(archive.read(sheet_name))
    rows = []
    for row in root.iter():
        if _local(row.tag) != "row":
            continue
        cells = {}
        for cell in list(row):
            if _local(cell.tag) != "c":
                continue
            ref = cell.attrib.get("r") or ""
            column = 0
            for char in ref:
                if char.isalpha():
                    column = column * 26 + ord(char.upper()) - 64
            if column:
                column -= 1
            kind = cell.attrib.get("t")
            value_node = _child(cell, "v")
            inline = _child(cell, "is")
            if kind == "s" and value_node is not None and value_node.text and value_node.text.isdigit():
                index = int(value_node.text)
                text = shared[index] if index < len(shared) else ""
            elif kind == "inlineStr" and inline is not None:
                text = "".join(node.text or "" for node in inline.iter() if _local(node.tag) == "t")
            else:
                text = (value_node.text or "") if value_node is not None else ""
            cells[column] = text.strip()
        if cells:
            width = max(cells) + 1
            rows.append([cells.get(index, "") for index in range(width)])
    return rows


def parse_curve_sheet(payload: bytes) -> dict[str, str]:
    """Read chinabond downBzqxDetail: column 2 is the term, column 3 is the yield."""
    points = {}
    for row in _xlsx_sheet_rows(payload):
        if len(row) < 3:
            continue
        term = _decimal(row[1])
        value = _decimal(row[2])
        if term is None or value is None or term < 0:
            continue
        points[_num(term)] = _num(value)
    return points


def credit_curve_rows(trade_date: str, curves: dict[str, dict[str, str]]) -> list[dict]:
    rows = []
    for curve_id, points in curves.items():
        title = next(name for key, _, name in CHINABOND_CURVES if key == curve_id)
        for term, value in sorted(points.items(), key=lambda item: Decimal(item[0])):
            rows.append({
                "curve_id": curve_id,
                "curve_name": title,
                "trade_date": trade_date,
                "term": term,
                "yield_pct": value,
                "spread_bp": None,
                "spread_basis": "",
                "source": "中债官网-到期",
            })
    left = curves.get("mtn_aaplus") or {}
    right = curves.get("cdb") or {}
    for term in sorted(set(left) & set(right), key=Decimal):
        spread = (_decimal(left[term]) - _decimal(right[term])) * 100
        rows.append({
            "curve_id": SPREAD_ID,
            "curve_name": SPREAD_NAME,
            "trade_date": trade_date,
            "term": term,
            "yield_pct": None,
            "spread_bp": _num(spread),
            "spread_basis": SPREAD_BASIS,
            "source": "中债官网-到期",
        })
    return _unique(rows, ("curve_id", "trade_date", "term"))


def parse_nyfed_rates(payload: dict) -> list[dict]:
    rates = payload.get("refRates") if isinstance(payload, dict) else None
    if not isinstance(rates, list):
        raise IngestError("纽约联储响应缺少 refRates")
    rows = []
    for item in rates:
        if not isinstance(item, dict):
            continue
        code = str(item.get("type") or "").upper()
        effective = _iso(str(item.get("effectiveDate") or ""))
        rate = _decimal(item.get("percentRate"))
        if code not in NYFED_RATES or not effective or rate is None:
            continue
        def cell(name):
            number = _decimal(item.get(name))
            return _num(number) if number is not None else None
        rows.append({
            "rate_code": code,
            "effective_date": effective,
            "percent_rate": _num(rate),
            "percentile_1": cell("percentPercentile1"),
            "percentile_25": cell("percentPercentile25"),
            "percentile_75": cell("percentPercentile75"),
            "percentile_99": cell("percentPercentile99"),
            "volume_billions": cell("volumeInBillions"),
            "target_rate_from": cell("targetRateFrom"),
            "target_rate_to": cell("targetRateTo"),
            "revision_indicator": str(item.get("revisionIndicator") or ""),
        })
    return _unique(rows, ("rate_code", "effective_date"))


def parse_fiscal_page(payload: dict) -> tuple[list[dict], str | None]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise IngestError("财政部响应缺少 data")
    link = payload.get("links") or {}
    nxt = link.get("next") if isinstance(link, dict) else None
    return payload["data"], nxt or None


def auction_row(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    auction_date = _iso(str(item.get("auction_date") or ""))
    cusip = str(item.get("cusip") or "").strip()
    if not auction_date or not cusip:
        return None
    def cell(name):
        number = _decimal(item.get(name))
        return _num(number) if number is not None else None
    return {
        "cusip": cusip,
        "auction_date": auction_date,
        "security_type": str(item.get("security_type") or ""),
        "security_term": str(item.get("security_term") or ""),
        "issue_date": _iso(str(item.get("issue_date") or "")),
        "maturity_date": _iso(str(item.get("maturity_date") or "")),
        "high_yield": cell("high_yield"),
        "high_discount_rate": cell("high_discount_rate"),
        "interest_rate": cell("int_rate") or cell("interest_rate"),
        "bid_to_cover_ratio": cell("bid_to_cover_ratio"),
        "offering_amt": cell("offering_amt"),
        "total_accepted": cell("total_accepted"),
    }


def average_rate_row(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    record_date = _iso(str(item.get("record_date") or ""))
    security_desc = " ".join(str(item.get("security_desc") or "").split())
    security_type = " ".join(str(item.get("security_type_desc") or "").split())
    rate = _decimal(item.get("avg_interest_rate_amt"))
    if not record_date or not security_desc or not security_type or rate is None:
        return None
    return {
        "record_date": record_date,
        "security_type_desc": security_type,
        "security_desc": security_desc,
        "avg_interest_rate_amt": _num(rate),
    }


def parse_claims_csv(text: str, *, retrieved_on: str) -> list[dict]:
    """Sum the ETA 539 state rows into national unadjusted claims.

    ar539.csv has one row per state and report week, with coded columns (DOL
    data map "TABLE ar539"): rptdate is the week the claims were filed, c2 the
    week the continued claims reflect, c3 state UI initial claims, c7 workshare
    equivalent initial claims, c8 continued weeks claimed, c12 workshare
    equivalent continued weeks. IC + WSEIC and CW + WSECW summed over the 50
    states, DC, PR and VI match the DOL national ICNSA and CCNSA series.
    Continued claims are dated by the reflected week, as DOL publishes them.
    """
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    needed = {"st", "rptdate", "c2", "c3", "c7", "c8", "c12"}
    if not needed <= set(reader.fieldnames or ()):
        raise IngestError("失业金周报缺少 ETA 539 的州、周、初请或续请列")
    weeks: dict[str, dict] = {}
    for item in reader:
        state = (item.get("st") or "").strip().upper()
        filed = _iso(item.get("rptdate") or "")
        if not state or not filed:
            continue
        week = weeks.setdefault(filed, {"states": set(), "reflected": set(), "initial": Decimal(0), "continued": Decimal(0)})
        if state in week["states"]:
            raise IngestError(f"失业金周报同一周同一州出现两行（{state}，{filed}）")
        claims, claimed = _decimal(item.get("c3")), _decimal(item.get("c8"))
        reflected = _iso(item.get("c2") or "")
        if claims is None or claimed is None or not reflected:
            continue
        week["states"].add(state)
        week["reflected"].add(reflected)
        week["initial"] += claims + (_decimal(item.get("c7")) or 0)
        week["continued"] += claimed + (_decimal(item.get("c12")) or 0)
    rows = []
    for filed, week in sorted(weeks.items()):
        # A week still missing a state would understate the national total.
        if len(week["states"]) < CLAIMS_REPORTING_UNITS:
            continue
        if len(week["reflected"]) != 1:
            raise IngestError(f"失业金周报 {filed} 的续请反映周不一致")
        for series_id, observed, value in (
            ("INITIAL_CLAIMS", filed, week["initial"]),
            ("CONTINUED_CLAIMS", next(iter(week["reflected"])), week["continued"]),
        ):
            rows.append({
                "series_id": series_id, "week_ending": observed, "value": _num(value),
                "unit": "人", "source": "DOL ETA", "retrieved_on": retrieved_on,
            })
    return _unique(rows, ("series_id", "week_ending"))


def parse_bls_series(payload: dict, *, retrieved_on: str) -> list[dict]:
    if not isinstance(payload, dict) or payload.get("status") not in {"REQUEST_SUCCEEDED", "REQUEST_NOT_PROCESSED"}:
        message = " ".join(payload.get("message", [])) if isinstance(payload, dict) else ""
        raise IngestError(f"BLS 响应异常 {message[:180]}".strip())
    series = ((payload.get("Results") or {}).get("series") or [])
    rows = []
    for item in series:
        if not isinstance(item, dict):
            continue
        series_id = str(item.get("seriesID") or "")
        for point in item.get("data") or []:
            if not isinstance(point, dict):
                continue
            period = str(point.get("period") or "")
            if not re.fullmatch(r"M(0[1-9]|1[0-2])", period):
                continue
            value = _decimal(point.get("value"))
            year = str(point.get("year") or "")
            if value is None or not re.fullmatch(r"\d{4}", year):
                continue
            rows.append({
                "series_id": series_id,
                "obs_date": f"{year}-{period[1:]}-01",
                "value": _num(value),
                "unit": "%",
                "seasonal": "S",
                "source": "BLS",
                "retrieved_on": retrieved_on,
            })
    return _unique(rows, ("series_id", "obs_date"))


def parse_bls_schedule(html: str, *, retrieved_on: str) -> list[dict]:
    rows = []
    for match in re.finditer(r"<tr\b[^>]*>(.*?)</tr>", html, flags=re.IGNORECASE | re.DOTALL):
        cells = [
            re.sub(r"<[^>]+>", " ", body)
            for body in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", match.group(1), flags=re.IGNORECASE | re.DOTALL)
        ]
        cells = [" ".join(cell.split()) for cell in cells]
        if len(cells) < 3:
            continue
        date_match = re.search(
            r"([A-Za-z]+)\.?\s+(\d{1,2}),?\s+(\d{4})", cells[0],
        )
        time_match = re.search(r"(\d{1,2}):(\d{2})\s*([AP]M)", cells[1], flags=re.IGNORECASE)
        if not date_match or not time_match:
            continue
        month = _MONTHS.get(date_match.group(1).lower().rstrip("."))
        if not month:
            continue
        try:
            release_date = date(int(date_match.group(3)), month, int(date_match.group(2))).isoformat()
        except ValueError:
            continue
        hour = int(time_match.group(1)) % 12
        if time_match.group(3).upper() == "PM":
            hour += 12
        release_name = cells[2]
        if not release_name:
            continue
        rows.append({
            "release_date": release_date,
            "release_time_et": f"{hour:02d}:{time_match.group(2)}",
            "release_name": release_name,
            "timezone": "America/New_York",
            "source": "BLS",
            "retrieved_on": retrieved_on,
        })
    return _unique(rows, ("release_date", "release_time_et", "release_name"))


def _clip(rows: list[dict], field: str, start: date, end: date) -> list[dict]:
    kept = []
    for row in rows:
        try:
            observed = date.fromisoformat(str(row.get(field) or "")[:10])
        except ValueError:
            continue
        if start <= observed <= end:
            kept.append(row)
    return kept


SEC_FILING_PARSERS = {
    "sec_form4_trade": (FORM4_FORMS, parse_form4_submission),
    "sec_13f_holding": (FORM13F_FORMS, parse_13f_submission),
}


class OfficialClient:
    """Read official HTTP sources with the same query() shape as the Tushare client."""

    def __init__(self, *, transport: httpx.BaseTransport | None = None, min_interval: float = 0.125,
                 timeout: float = 60) -> None:
        if min_interval < 0:
            raise ValueError("min_interval must be non-negative")
        self.workers = 1
        self._min_interval = min_interval
        self._next_request = 0.0
        self._lock = Lock()
        self._metrics_lock = Lock()
        self._metrics = {}
        self._index_cache: OrderedDict[str, list[dict]] = OrderedDict()
        self._bls_cache: dict[str, tuple[float, dict]] = {}
        self._bls_day = date.min
        self._bls_count = 0
        self._timeout = timeout
        self._transport = transport
        self._cfets = None
        self._cfets_direct = None
        self._http = httpx.Client(timeout=timeout, follow_redirects=True, transport=transport)

    def __enter__(self) -> OfficialClient:
        return self

    def __exit__(self, *_args) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()
        for client in (self._cfets, self._cfets_direct):
            if client is not None:
                client.close()

    def _cfets_client(self, *, direct_ipv4=False):
        """Return the chinamoney client; ``direct_ipv4`` is the fallback used after an HTTP 421.

        The chinamoney origin needs legacy TLS renegotiation and answers on
        IPv4 (180.168.81.211, 27.115.79.93) for any Host or SNI and on reused
        connections, so a 421 comes from something between us and it: an
        environment proxy or the IPv6 front end. The fallback binds to IPv4 and,
        because it has an explicit transport, ignores HTTP(S)_PROXY.
        """
        current = self._cfets_direct if direct_ipv4 else self._cfets
        if current is not None:
            return current
        import ssl
        context = ssl.create_default_context()
        context.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
        # No keep-alive, so every retry opens a new connection.
        limits = httpx.Limits(max_keepalive_connections=0)
        options = {"timeout": self._timeout, "follow_redirects": True}
        if self._transport is not None:
            options["transport"] = self._transport
        elif direct_ipv4:
            options["transport"] = httpx.HTTPTransport(verify=context, limits=limits, local_address="0.0.0.0")
        else:
            options.update(verify=context, limits=limits)
        current = httpx.Client(**options)
        if direct_ipv4:
            self._cfets_direct = current
        else:
            self._cfets = current
        return current

    def _pace_sec(self, cancelled) -> float:
        global _sec_next_request
        if self._min_interval <= 0:
            return 0.0
        with _SEC_PACE_LOCK:
            now = time.monotonic()
            delay = max(0.0, _sec_next_request - now)
            _sec_next_request = max(now, _sec_next_request) + SEC_MIN_INTERVAL
        if not delay:
            return 0.0
        started = time.monotonic()
        _wait(delay, cancelled)
        return time.monotonic() - started

    def _bucket(self, dataset_id):
        return self._metrics.setdefault(dataset_id, {
            "requests": 0, "response_rows": 0, "retries": 0, "http_seconds": 0.0,
            "rate_wait_seconds": 0.0, "retry_wait_seconds": 0.0, "scope_requests": 0,
        })

    def dataset_metrics(self, dataset_id):
        with self._metrics_lock:
            return self._bucket(dataset_id)

    def _add(self, dataset_id, **changes):
        with self._metrics_lock:
            bucket = self._bucket(dataset_id)
            for name, value in changes.items():
                bucket[name] += value

    def _pace(self, cancelled, *, fund=False):
        global _fund_next_request
        if self._min_interval <= 0:
            _check_cancelled(cancelled)
            return
        # Jobs have separate clients but share the same East Money request budget.
        with _FUND_PACE_LOCK if fund else self._lock:
            now = time.monotonic()
            if fund:
                delay = max(0.0, _fund_next_request - now)
                _fund_next_request = max(now, _fund_next_request) + self._min_interval
            else:
                delay = max(0.0, self._next_request - now)
                self._next_request = max(now, self._next_request) + self._min_interval
        if delay:
            started = time.monotonic()
            _wait(delay, cancelled)
            return time.monotonic() - started
        return 0.0

    def _send(self, dataset_id, method: str, url: str, *, cancelled=None, headers=None, **kwargs):
        headers = {"User-Agent": "finance-data/1.0", "Accept": "application/json,text/plain,*/*", **(headers or {})}
        error = None
        misdirected = False
        for attempt in range(3):
            _check_cancelled(cancelled)
            host = urlsplit(url).hostname or ""
            waited = self._pace(cancelled, fund=dataset_id in FUND_ADAPTERS) or 0.0
            if _is_sec(host):
                waited += self._pace_sec(cancelled)
            self._add(dataset_id, rate_wait_seconds=waited, requests=1)
            started = time.monotonic()
            chinamoney = "chinamoney" in host
            http = self._cfets_client(direct_ipv4=misdirected) if chinamoney else self._http
            peer = {}
            options = kwargs
            if chinamoney:
                options = {**kwargs, "extensions": {**(kwargs.get("extensions") or {}), "trace": _peer_trace(peer)}}
            log_host, log_path = ops_log.upstream(url)
            trace = {"kind": "request", "dataset_id": dataset_id, "source": "official", "upstream_host": log_host,
                     "upstream_path": log_path, "attempt": attempt + 1, "phase": "fetch"}
            try:
                response = http.request(method, url, headers=headers, **options)
            except httpx.RequestError as exc:
                self._add(dataset_id, http_seconds=time.monotonic() - started)
                error = RequestError(
                    f"官方数据源连接失败（{host or '未知主机'}，{type(exc).__name__}）",
                    retryable=True,
                    stop_dataset=True,
                    network_unavailable=isinstance(exc, httpx.ConnectError),
                )
            else:
                self._add(dataset_id, http_seconds=time.monotonic() - started)
                status = response.status_code
                trace["http_status"] = status
                if status == 514 and dataset_id in FUND_ADAPTERS:
                    error = RequestError("东财基金 HTTP 514", retryable=True, stop_dataset=True)
                    if attempt >= 1:
                        ops_log.emit("request.failed", "WARN", **trace, **ops_log.error_fields(error),
                                     message="东财基金仍返回 HTTP 514，暂停该表")
                        raise error
                elif status in {408, 429, 500, 502, 503, 504} and attempt < 2:
                    error = RequestError(f"上游 HTTP {status}", retryable=True, stop_dataset=True)
                elif status == 421:
                    # Misdirected Request: RFC 9110 allows a retry on a new connection.
                    proxied = self._transport is None and not (misdirected and chinamoney) and _env_proxied(url)
                    detail = misdirected_detail(response, peer.get("address"), proxied=proxied)
                    response.extensions["financedb_detail"] = detail
                    if attempt == 2:
                        return response
                    fallback = "，改走 IPv4 直连重试" if chinamoney else ""
                    error = RequestError(f"上游 HTTP 421（{host}，{detail}{fallback}）", retryable=True, stop_dataset=True)
                    misdirected = True
                elif status == 403:
                    message = forbidden_message(host, response)
                    ops_log.emit("request.failed", "WARN", **trace, error_code="permission", retryable=False,
                                 message=message)
                    raise RequestError(message, stop_dataset=True)
                else:
                    return response
            delay = min(2 ** attempt, 4)
            if attempt == 2:
                ops_log.emit("request.failed", "WARN", **trace, **ops_log.error_fields(error),
                             message=f"请求失败（共 3 次）：{error}")
            else:
                ops_log.note_retry(delay)
                ops_log.emit("request.retry", "WARN", **trace, **ops_log.error_fields(error), retry_wait_ms=delay * 1000,
                             message=f"重试：{error}，{delay} 秒后第 {attempt + 2} 次尝试")
            self._add(dataset_id, retries=1)
            _wait(delay, cancelled)
        raise error or RequestError("上游请求失败", retryable=True, stop_dataset=True)

    def _sec_headers(self):
        return {"User-Agent": sec_user_agent(), "Accept-Encoding": "gzip, deflate", "Accept": "*/*"}

    def _cache_index(self, key: str, rows: list[dict]) -> list[dict]:
        cache = self._index_cache
        cache[key] = rows
        cache.move_to_end(key)
        while len(cache) > SEC_INDEX_CACHE_LIMIT:
            cache.popitem(last=False)
        return rows

    def _master_index(self, dataset_id, day: date, cancelled) -> list[dict]:
        key = day.isoformat()
        cached = self._index_cache.get(key)
        if cached is not None:
            self._index_cache.move_to_end(key)
            return cached
        if day.weekday() >= 5:
            return self._cache_index(key, [])
        quarter = (day.month - 1) // 3 + 1
        url = (
            "https://www.sec.gov/Archives/edgar/daily-index/"
            f"{day.year}/QTR{quarter}/master.{day.strftime('%Y%m%d')}.idx"
        )
        response = self._send(dataset_id, "GET", url, cancelled=cancelled, headers=self._sec_headers())
        if response.status_code == 404:
            return self._cache_index(key, [])
        if response.status_code != 200:
            raise RequestError(f"SEC 每日索引 HTTP {response.status_code}", retryable=response.status_code >= 500, stop_dataset=True)
        text = response.content.decode("utf-8", "replace")
        if "\ufffd" in text[:200]:
            text = response.content.decode("latin-1")
        rows = [row for row in parse_master_index(text) if row["filing_date"] == key]
        return self._cache_index(key, rows)

    def _submission(self, dataset_id, filing: dict, cancelled) -> str:
        filename = filing["filename"].lstrip("/")
        response = self._send(
            dataset_id, "GET", f"https://www.sec.gov/Archives/{filename}",
            cancelled=cancelled, headers=self._sec_headers(),
        )
        if response.status_code != 200:
            raise RequestError(
                f"SEC 申报文件 HTTP {response.status_code}（{filing['accession']}）",
                retryable=response.status_code >= 500 or response.status_code == 429,
                stop_dataset=True,
            )
        return response.content.decode("utf-8", "replace")

    def _company_fact_rows(self, dataset_id, cik: str, entity_name: str, filed_start: str,
                           filed_end: str, cancelled) -> list[dict]:
        """Fetch one company's facts and keep only the partition's us-gaap rows.

        The response body is released before this returns. Historical facts and
        other taxonomies are never materialized.
        """
        response = self._send(
            dataset_id, "GET", f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json",
            cancelled=cancelled, headers=self._sec_headers(),
        )
        try:
            if response.status_code == 404:
                return []
            if response.status_code != 200:
                raise RequestError(f"SEC companyfacts HTTP {response.status_code}", retryable=True, stop_dataset=True)
            body = response.content
            try:
                return rows_from_company_facts(
                    body, cik=cik, entity_name=entity_name, filed_start=filed_start, filed_end=filed_end,
                )
            except IngestError:
                raise
            except ValueError as exc:
                raise RequestError("SEC companyfacts 不是有效 JSON", retryable=True, stop_dataset=True) from exc
        finally:
            response.close()

    def iter_sec_batches(self, profile, params, *, cancelled=None, metrics=True, only=None):
        """Yield ``(batch, rows)`` one company or one filing at a time.

        ``batch`` is the CIK for sec_company_facts and the accession for Form 4
        and 13F. Callers write or compare each batch before the next document is
        downloaded, so a day's rows are never held together. ``only`` limits the
        read to a single batch.
        """
        dataset_id = profile.get("id") or profile["api_name"]
        api_name = profile["api_name"]
        start, end = _window(profile, params)
        total = 0
        try:
            if api_name == "sec_company_facts":
                filed_start, filed_end = start.isoformat(), end.isoformat()
                seen = set()
                for filing in self._master_index(dataset_id, start, cancelled):
                    cik = filing["cik"]
                    if filing["form_type"] not in FINANCIAL_FORMS or cik in seen or only not in (None, cik):
                        continue
                    seen.add(cik)
                    rows = self._company_fact_rows(
                        dataset_id, cik, filing["company_name"], filed_start, filed_end, cancelled,
                    )
                    total += len(rows)
                    if rows:
                        yield cik, rows
                return
            forms, parse = SEC_FILING_PARSERS[api_name]
            for filing in self._master_index(dataset_id, start, cancelled):
                accession = filing["accession"]
                if filing["form_type"] not in forms or only not in (None, accession):
                    continue
                rows = parse(self._submission(dataset_id, filing, cancelled), filing)
                total += len(rows)
                if rows:
                    yield accession, rows
        finally:
            if metrics:
                self._add(dataset_id, response_rows=total)

    def _fred_points(self, dataset_id, series_id: str, start: str, cancelled):
        key = (os.environ.get("FRED_API_KEY") or "").strip()
        if key:
            response = self._send(dataset_id, "GET", FRED_API, cancelled=cancelled, params={
                "series_id": series_id, "api_key": key, "file_type": "json",
                "observation_start": start, "sort_order": "asc",
            })
            if response.status_code == 200:
                try:
                    return parse_fred_api(response.json(parse_float=Decimal), series_id), "FRED"
                except (ValueError, IngestError):
                    pass
        response = self._send(
            dataset_id, "GET", FRED_CSV, cancelled=cancelled,
            params={"id": series_id, "cosd": start},
            headers={"User-Agent": "finance-data/1.0 (fredgraph.csv)"},
        )
        if response.status_code != 200:
            raise RequestError(f"FRED CSV HTTP {response.status_code}（{series_id}）", retryable=True, stop_dataset=True)
        return parse_fred_csv(response.text, series_id), "fredgraph.csv"

    def _fiscal_rows(self, dataset_id, url: str, params: dict, cancelled):
        rows = []
        page = 1
        while page <= 20:
            response = self._send(dataset_id, "GET", url, cancelled=cancelled, params={**params, "page[number]": page, "page[size]": 1000})
            if response.status_code != 200:
                raise RequestError(f"财政部 HTTP {response.status_code}", retryable=True, stop_dataset=True)
            try:
                data, nxt = parse_fiscal_page(response.json(parse_float=Decimal))
            except ValueError as exc:
                raise RequestError("财政部响应不是有效 JSON", retryable=True, stop_dataset=True) from exc
            rows.extend(data)
            if not nxt:
                break
            page += 1
        return rows

    def _bls_series(self, dataset_id, series_id: str, start: date, end: date, cancelled) -> dict:
        body = {
            "seriesid": [series_id],
            "startyear": str(start.year),
            "endyear": str(end.year),
        }
        cache_key = json.dumps(body, sort_keys=True)
        cached = self._bls_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 3600:
            return cached[1]
        today = _today()
        if self._bls_day != today:
            self._bls_day = today
            self._bls_count = 0
        if self._bls_count >= 25:
            raise HourlyQuotaError("BLS 免注册接口今日 25 次额度已用完")
        self._bls_count += 1
        response = self._send(
            dataset_id, "POST", BLS_SERIES_URL, cancelled=cancelled,
            json=body, headers={"User-Agent": "finance-data/1.0 (BLS public API)"},
        )
        if response.status_code != 200:
            raise RequestError(f"BLS HTTP {response.status_code}", retryable=True, stop_dataset=True)
        try:
            payload = response.json(parse_float=Decimal)
        except ValueError as exc:
            raise RequestError("BLS 响应不是有效 JSON", retryable=True, stop_dataset=True) from exc
        self._bls_cache[cache_key] = (time.monotonic(), payload)
        return payload

    def query(self, profile, params, *, cancelled=None):
        dataset_id = profile.get("id") or profile["api_name"]
        api_name = profile["api_name"]
        try:
            rows = self._query(dataset_id, api_name, profile, params, cancelled)
        except IngestError:
            raise
        except RequestError:
            raise
        self._add(dataset_id, response_rows=len(rows))
        return rows

    def _query(self, dataset_id, api_name, profile, params, cancelled):
        if dataset_id in FUND_ADAPTERS:
            if not profile.get("offline_enabled", True) or not profile.get("_fund_roles"):
                raise IngestError("基金数据源未启用或尚未核验完整主档")
            if profile["request"]["strategy"] != "snapshot":
                from .fund_identity import require_role
                require_role(profile, params.get("ts_code"))
            adapter = import_module(f".fund_{FUND_ADAPTERS[dataset_id]}", __package__)
            return adapter.query(self, profile, params, cancelled)
        from .official_next import query_batch
        batched = query_batch(self, dataset_id, api_name, profile, params, cancelled)
        if batched is not None:
            return batched
        start, end = _window(profile, params)
        if api_name in STUDY_ADAPTERS:
            adapter = import_module("." + STUDY_ADAPTERS[api_name], __package__)
            if api_name == "etf_tracker_curve":
                code = params.get("ts_code")
                if code not in profile["request"]["fixed_codes"]:
                    raise IngestError("请从跟踪器名单中选择 ETF 代码")
                return adapter.fetch(self, dataset_id, code, start, end, cancelled)
            if api_name == "fed_official_speeches" and profile.get("_rss_only"):
                return adapter.fetch(self, dataset_id, start, end, cancelled, rss_only=True)
            return adapter.fetch(self, dataset_id, start, end, cancelled)
        if api_name == "sec_filing_index":
            return self._master_index(dataset_id, start, cancelled)
        if api_name in STREAMED_SEC_DATASETS:
            # Direct query() callers still receive the day's rows. Ingestion,
            # audit and repair read iter_sec_batches instead of this list.
            return [row for _batch, rows in self.iter_sec_batches(
                {**profile, "api_name": api_name}, params, cancelled=cancelled, metrics=False,
            ) for row in rows]
        if api_name == "nyfed_reference_rate":
            response = self._send(dataset_id, "GET", NYFED_URL, cancelled=cancelled, params={
                "startDate": start.isoformat(), "endDate": end.isoformat(),
            })
            if response.status_code != 200:
                raise RequestError(f"纽约联储 HTTP {response.status_code}", retryable=True, stop_dataset=True)
            try:
                rows = parse_nyfed_rates(response.json(parse_float=Decimal))
            except ValueError as exc:
                raise RequestError("纽约联储响应不是有效 JSON", retryable=True, stop_dataset=True) from exc
            return _clip(rows, "effective_date", start, end)
        if api_name == "treasury_auction":
            raw = self._fiscal_rows(dataset_id, AUCTION_URL, {
                "filter": f"auction_date:gte:{start.isoformat()},auction_date:lte:{end.isoformat()}",
                "sort": "auction_date",
            }, cancelled)
            rows = [row for item in raw if (row := auction_row(item))]
            return _unique(_clip(rows, "auction_date", start, end), ("cusip", "auction_date"))
        if api_name == "treasury_avg_rate":
            raw = self._fiscal_rows(dataset_id, AVG_RATE_URL, {
                "filter": f"record_date:gte:{start.isoformat()},record_date:lte:{end.isoformat()}",
                "sort": "record_date",
            }, cancelled)
            rows = [row for item in raw if (row := average_rate_row(item))]
            return _unique(_clip(rows, "record_date", start, end), ("record_date", "security_type_desc", "security_desc"))
        if api_name == "dol_ui_claims":
            response = self._send(dataset_id, "GET", CLAIMS_URL, cancelled=cancelled, headers={"User-Agent": "finance-data/1.0 (DOL ETA)"})
            if response.status_code != 200:
                raise RequestError(f"劳工部失业金 HTTP {response.status_code}", retryable=True, stop_dataset=True)
            rows = parse_claims_csv(response.text, retrieved_on=_today().isoformat())
            return _clip(rows, "week_ending", start, end)
        if api_name == "bls_u6":
            payload = self._bls_series(dataset_id, "LNS13327709", start, end, cancelled)
            rows = parse_bls_series(payload, retrieved_on=_today().isoformat())
            return _clip(rows, "obs_date", start, end)
        if api_name == "bls_release_calendar":
            today = _today()
            rows, warnings = [], []
            for year in range(start.year, end.year + 1):
                response = self._send(
                    dataset_id, "GET", bls_schedule_url(year), cancelled=cancelled,
                    headers={"User-Agent": "finance-data/1.0 (BLS schedule)"},
                )
                # The next annual page may not exist yet. Never hide an unavailable
                # current year, a single-year query failure or an access error.
                if response.status_code == 404 and year == end.year == today.year + 1 and start.year <= today.year:
                    warnings.append(f"BLS {year} 年日程页暂不可用（HTTP 404），已保留本年日程")
                    continue
                if response.status_code != 200:
                    raise RequestError(f"BLS 发布日程 HTTP {response.status_code}", retryable=True, stop_dataset=True)
                page = parse_bls_schedule(response.text, retrieved_on=today.isoformat())
                yearly = [row for row in page if row["release_date"].startswith(f"{year}-")]
                if not yearly:
                    raise RequestError(f"BLS {year} 年日程页未找到该年的发布日期", retryable=True, stop_dataset=True)
                rows.extend(yearly)
            rows = _unique(rows, ("release_date", "release_time_et", "release_name"))
            return SourceRows(_clip(rows, "release_date", start, end), warnings)
        if api_name == "cn_credit_curve":
            if start.weekday() >= 5:
                return []
            curves = {}
            for curve_id, yc_def_id, _title in CHINABOND_CURVES:
                url = (
                    f"{CHINABOND_BASE}?ycDefIds={yc_def_id}&zblx=txy&workTime={start.isoformat()}"
                    "&dxbj=&qxlx=&yqqxN=&yqqxK=&wrjxCBFlag=0&locale=zh_CN"
                )
                response = self._send(dataset_id, "POST", url, cancelled=cancelled, content=b"", headers={
                    "User-Agent": "finance-data/1.0 (chinabond yield curve)",
                    "Referer": "https://yield.chinabond.com.cn/",
                })
                if response.status_code != 200:
                    raise RequestError(f"中债曲线 HTTP {response.status_code}", retryable=True, stop_dataset=True)
                body = response.content
                if body.startswith(b"PK"):
                    curves[curve_id] = parse_curve_sheet(body)
                elif b"<html" in body[:800].lower() or len(body) < 80:
                    curves[curve_id] = {}
                else:
                    raise RequestError("中债曲线没有返回工作簿", retryable=True, stop_dataset=True)
            if not any(curves.values()):
                return []
            return credit_curve_rows(start.isoformat(), curves)
        if api_name == "fred_us_macro":
            series_id = str(params.get("series_id") or "")
            spec = FRED_SERIES.get(series_id)
            if spec is None:
                raise IngestError(f"未配置的 FRED 序列 {series_id}")
            history_start = profile.get("history_start") or "1947-01-01"
            points, source = self._fred_points(dataset_id, series_id, history_start, cancelled)
            rows = []
            for observed, value, source_date, raw in apply_fred_transform(points, spec["freq"], spec["transform"]):
                if not start <= observed <= end:
                    continue
                rows.append({
                    "series_id": series_id,
                    "series_title": spec["series_title"],
                    "obs_date": observed.isoformat(),
                    "value": _num(value),
                    "raw_value": _num(raw),
                    "source_obs_date": source_date.isoformat(),
                    "unit": spec["unit"],
                    "transform": spec["transform"],
                    "source": source,
                })
            return _unique(rows, ("series_id", "obs_date"))
        raise IngestError(f"未注册的官方数据集 {api_name}")


class RoutingClient:
    """Send official profiles to OfficialClient and everything else to Tushare."""

    def __init__(self, tushare=None, *, official: OfficialClient | None = None) -> None:
        self.tushare = tushare
        self.official = official or OfficialClient()
        self.workers = getattr(tushare, "workers", 1)

    def __enter__(self) -> RoutingClient:
        return self

    def __exit__(self, *_args) -> None:
        self.close()

    def close(self) -> None:
        closer = getattr(self.tushare, "close", None)
        if callable(closer):
            closer()
        self.official.close()

    def dataset_metrics(self, dataset_id):
        if dataset_id in OFFICIAL_DATASET_IDS or dataset_id in FUND_ADAPTERS:
            return self.official.dataset_metrics(dataset_id)
        inner = getattr(self.tushare, "dataset_metrics", None)
        if callable(inner):
            return inner(dataset_id)
        return self.official.dataset_metrics(dataset_id)

    def query(self, profile, params, *, cancelled=None):
        if is_official(profile) or profile.get("api_name") in OFFICIAL_DATASET_IDS:
            return self.official.query(profile, params, cancelled=cancelled)
        return self.tushare.query(profile, params, cancelled=cancelled)

    def __getattr__(self, name):
        if self.tushare is None:
            raise AttributeError(name)
        return getattr(self.tushare, name)
