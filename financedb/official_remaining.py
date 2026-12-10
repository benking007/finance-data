"""Parsers for the remaining official batch. OfficialClient still does the HTTP read.

Eighteen new datasets. Existing official tables keep their columns and business
keys. ECB observations are not forward-filled. H.6 keeps the published figure
and a separate multiplier. H.10 keeps the file's quote direction. Tests use
fixtures and do not call these hosts.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode, urljoin, urlsplit
from zoneinfo import ZoneInfo
import csv
import html
import io
import json
import re

from .ingest import IngestError, RequestError, SourceRows
from .official_next import (
    _clip, _end_month, _get, _in_span, _period, _published, _require, _span, _text_response,
    parse_html, read_xlsx,
)
from .official_sources import _decimal, _num, _unique


REMAINING_DATASET_IDS = (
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
)

# Frozen at implementation on 2026-12-07. Euro-area national rates that stopped
# in 1998 and Croatia's empty series stay out. Euro area is XM. Argentina stays
# because its last printed observation is still on or after 2025-01-01.
BIS_POLICY_AREAS = (
    "AR", "AU", "BR", "CA", "CH", "CL", "CN", "CO", "CZ", "DK",
    "GB", "HK", "HU", "ID", "IL", "IN", "IS", "JP", "KR", "MK",
    "MX", "MY", "NO", "NZ", "PE", "PH", "PL", "RO", "RS", "RU",
    "SA", "SE", "SG", "TH", "TR", "US", "XM", "ZA",
)
ECB_FX_CURRENCIES = (
    "USD", "JPY", "GBP", "CHF", "CNY", "HKD", "AUD", "CAD", "SGD", "KRW",
    "INR", "SEK", "NOK", "DKK", "NZD", "BRL", "MXN", "ZAR", "TRY", "PLN",
)
ECB_TENORS = ("3M", "1Y", "2Y", "5Y", "10Y", "30Y")
ECB_KEY_RATES = {
    "DFR": "存款便利",
    "MRR_FR": "主要再融资",
    "MLFR": "边际贷款",
}
LME_METALS = ("AA", "AH", "CA", "CO", "NA", "NI", "PB", "SN", "ZS")
CFTC_GOLD = "088691"
CFTC_URL = "https://publicreporting.cftc.gov/resource/6dca-aqww.json"
EIA_STOCKS = {
    "WCSSTUS1": ("美国战略储备原油库存", "Thousand Barrels", "Weekly U.S. Ending Stocks of Crude Oil in SPR", "千桶"),
    "WDISTUS1": ("美国馏分油库存", "Thousand Barrels", "Weekly U.S. Ending Stocks of Distillate Fuel Oil", "千桶"),
}
# ir.eia.gov/ngs/ngshistory.xls is a BIFF .xls behind a signed CloudFront
# redirect; the dnav page carries the same weekly Lower 48 series as HTML.
EIA_GAS_URL = "https://www.eia.gov/dnav/ng/hist/nw2_epg0_swo_r48_bcfw.htm"
EIA_GAS = (
    "L48_BCF", "美国本土48州地下工作气库存", "Billion Cubic Feet",
    "Lower 48 States Natural Gas Working Underground Storage", "十亿立方英尺",
)
# Locked to the 2021+ increment template, total excluded. A different header fails the period.
SF_FLOW_ITEMS = (
    "人民币贷款",
    "外币贷款（折合人民币）",
    "委托贷款",
    "信托贷款",
    "未贴现银行承兑汇票",
    "企业债券",
    "政府债券",
    "非金融企业境内股票融资",
    "其他融资",
    "存款类金融机构资产支持证券",
    "贷款核销",
    "地方政府专项债券",
)
HUBEI_PINNED = "https://rst.hubei.gov.cn/zfxxgk/fdzdgknr/tjxx/2026_tjxx/202608/t20260805_5989346.shtml"
HUBEI_INDEX = "https://rst.hubei.gov.cn/zfxxgk/fdzdgknr/tjxx/"
LME_WORKBOOK = (
    "https://www.lme.com/-/media/Files/Data/Reports-and-data/Warehouse-and-stock-reports/"
    "Stocks-summary/Stocks-{month}-{year}.xlsx"
)
LME_LOOKBACK_MONTHS = 3
SPDR_ARCHIVE = "https://api.spdrgoldshares.com/api/v1/historical-archive"
ISHARES = {
    "IAU": "https://www.ishares.com/us/products/239561/iau-ishares-gold-trust-fund",
    "SLV": "https://www.ishares.com/us/products/239855/ishares-silver-trust",
}
SPY_URL = "https://www.ssga.com/library-content/products/fund-data/etfs/us/holdings-daily-us-en-spy.xlsx"
SPY_PAGE = "https://www.ssga.com/us/en/intermediary/etfs/spdr-sp-500-etf-trust-spy"
# Invesco's old ...holdings/0?action=download link now serves the site's HTML
# shell; the fund page reads holdings from this JSON endpoint instead.
QQQ_URL = "https://dng-api.invesco.com/cache/v1/accounts/en_US/shareclasses/QQQ/holdings/fund?idType=ticker&productType=ETF"
# Cash, collateral, synthetic cash and index futures are not constituents.
INVESCO_NON_CONSTITUENT_TYPES = {"CURR", "CURRCOL", "SYN", "IFUT", "FUT"}
FED_PACKAGES = {
    "H6": "798e2796917702a5f8423426ba7e6b42",
    "H10": "60f32914ab61dfab590e0e470153e3ae",
}
# SAFE's old whfx column returns 404. The live column is whcb, and its
# year-end figures sit in spreadsheet attachments, not in the prose parser.
# A missing index is skipped; rows still need an official article URL.
ANNUAL_INDEXES = (
    ("https://gks.mof.gov.cn/tongjishuju/", ("财政收支情况", "全年"), "parse_fiscal_year"),
    ("https://www.nfra.gov.cn/cn/view/pages/ItemList.html?itemId=927&itemPId=923", ("保险业经营情况",), "parse_insurance_year"),
    ("https://www.safe.gov.cn/safe/whfx/index.html", ("外汇储备",), "parse_fx_year"),
    ("https://www.stats.gov.cn/sj/zxfb/", ("统计公报",), "parse_trade_year"),
)
_MONTHS = {name: index for index, name in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _clean(value) -> str:
    return re.sub(r"\s+", "", str(value or "")).replace("\u3000", "")


def _today() -> date:
    return datetime.now(_SHANGHAI).date()


def _csv_rows(text: str) -> list[dict]:
    return list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))


def _obs_date(value) -> str:
    text = str(value or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text[:10]) and len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    if re.fullmatch(r"\d{4}-\d{2}", text):
        year, month = text.split("-")
        return _end_month(year, month)
    for fmt in ("%m/%d/%Y", "%d-%b-%Y", "%b %d, %Y", "%B %d, %Y", "%b-%Y"):
        try:
            observed = datetime.strptime(text, fmt).date()
        except ValueError:
            continue
        if fmt == "%b-%Y":
            return _end_month(observed.year, observed.month)
        return observed.isoformat()
    return ""


def _excel_day(serial: float) -> str:
    if not serial.is_integer() or not 20000 < serial < 80000:
        return ""
    return (date(1899, 12, 30) + timedelta(days=int(serial))).isoformat()


def _sheet_rows(raw: bytes, name: str) -> list[list]:
    _blob, sheets = read_xlsx(raw)
    rows = sheets.get(name)
    if not rows:
        raise IngestError(f"工作簿没有工作表 {name}")
    return rows


def _host_links(page, page_url: str, keywords: tuple[str, ...]) -> list[str]:
    host = urlsplit(page_url).hostname or ""
    found = []
    seen = set()
    for href, title in page.links:
        if keywords and not all(word in title for word in keywords):
            continue
        absolute = urljoin(page_url, href)
        if (urlsplit(absolute).hostname or "") != host or absolute in seen:
            continue
        seen.add(absolute)
        found.append(absolute)
    return found


def parse_ecb_key_rates(text: str) -> list[dict]:
    rows = []
    for item in _csv_rows(text):
        key = str(item.get("KEY") or "")
        series_id = next((code for code in ECB_KEY_RATES if f".{code}." in f".{key}."), "")
        observed = _obs_date(item.get("TIME_PERIOD"))
        value = _decimal(item.get("OBS_VALUE"))
        if not series_id or not observed or value is None:
            continue
        rows.append({
            "series_id": series_id,
            "series_title": ECB_KEY_RATES[series_id],
            "obs_date": observed,
            "value": _num(value),
            "unit": "%",
            "source": "ECB",
        })
    if not rows:
        raise IngestError("ECB 关键利率没有观测")
    return _unique(rows, ("series_id", "obs_date"))


def parse_ecb_curve(text: str) -> list[dict]:
    rows = []
    for item in _csv_rows(text):
        key = str(item.get("KEY") or "")
        curve_id = "AAA" if ".G_N_A." in f".{key}." else "ALL" if ".G_N_C." in f".{key}." else ""
        tenor = next((code for code in ECB_TENORS if key.endswith(f"SR_{code}") or f".SR_{code}." in key or key.endswith(f".SR_{code}")), "")
        match = re.search(r"SR_(\d{1,2}[MY])", key)
        if match and match.group(1) in ECB_TENORS:
            tenor = match.group(1)
        observed = _obs_date(item.get("TIME_PERIOD"))
        value = _decimal(item.get("OBS_VALUE"))
        if curve_id not in {"AAA", "ALL"} or tenor not in ECB_TENORS or not observed or value is None:
            continue
        rows.append({
            "curve_id": curve_id,
            "tenor": tenor,
            "obs_date": observed,
            "value": _num(value),
            "unit": "%",
            "source": "ECB",
        })
    if not rows:
        raise IngestError("ECB 收益率曲线没有观测")
    return _unique(rows, ("curve_id", "tenor", "obs_date"))


def parse_ecb_fx(text: str) -> list[dict]:
    rows = []
    allowed = set(ECB_FX_CURRENCIES)
    for item in _csv_rows(text):
        parts = str(item.get("KEY") or "").split(".")
        currency = next((part for part in parts if part in allowed), "")
        observed = _obs_date(item.get("TIME_PERIOD"))
        value = _decimal(item.get("OBS_VALUE"))
        if currency not in allowed or not observed or value is None:
            continue
        rows.append({
            "currency": currency,
            "obs_date": observed,
            "rate": _num(value),
            "quote": "foreign per 1 EUR",
            "source": "ECB",
        })
    if not rows:
        raise IngestError("ECB 汇率没有观测")
    return _unique(rows, ("currency", "obs_date"))


def parse_bis_policy(text: str) -> list[dict]:
    allowed = set(BIS_POLICY_AREAS)
    rows = []
    for item in _csv_rows(text):
        area = str(item.get("REF_AREA") or "").strip().upper()
        if area not in allowed:
            continue
        observed = _obs_date(item.get("TIME_PERIOD"))
        value = _decimal(item.get("OBS_VALUE"))
        if not observed or value is None:
            continue
        parts = str(item.get("TITLE") or "").split(" - ")
        name = parts[1].strip() if len(parts) > 2 else area
        rows.append({
            "ref_area": area,
            "area_name": name,
            "obs_date": observed,
            "rate": _num(value),
            "unit": "%",
            "source": "BIS",
        })
    if not rows:
        raise IngestError("BIS 政策利率没有观测")
    return _unique(rows, ("ref_area", "obs_date"))


def parse_fed_package(text: str, release: str) -> list[dict]:
    lines = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    header = {row[0].strip().rstrip(":"): row[1:] for row in lines if row and not row[0][:1].isdigit()}
    codes = header.get("Time Period") or []
    if not codes:
        raise IngestError("美联储数据包没有序列表头")
    descriptions = header.get("Series Description") or [""] * len(codes)
    units = header.get("Unit") or [""] * len(codes)
    multipliers = header.get("Multiplier") or [""] * len(codes)
    currencies = header.get("Currency") or [""] * len(codes)
    rows = []
    for line in lines:
        if not line or not line[0][:1].isdigit():
            continue
        observed = _obs_date(line[0])
        if not observed:
            continue
        for index, code in enumerate(codes):
            if index + 1 >= len(line):
                continue
            value = _decimal(line[index + 1])
            if value is None or not str(code).strip():
                continue
            if release == "H6":
                multiplier = _decimal(multipliers[index] if index < len(multipliers) else None)
                rows.append({
                    "series_id": str(code).strip(),
                    "series_title": descriptions[index] if index < len(descriptions) else str(code),
                    "obs_date": observed,
                    "value": _num(value),
                    "multiplier": _num(multiplier) if multiplier is not None else "",
                    "unit": units[index] if index < len(units) else "",
                    "source": "Federal Reserve Board",
                })
            else:
                currency = currencies[index] if index < len(currencies) else ""
                quote = f"USD per 1 {currency}" if "$US" in str(code) else f"{currency} per 1 USD"
                rows.append({
                    "series_id": str(code).strip(),
                    "currency": currency,
                    "obs_date": observed,
                    "rate": _num(value),
                    "quote": quote,
                    "unit": units[index] if index < len(units) else "",
                    "source": "Federal Reserve Board",
                })
    if not rows:
        raise IngestError(f"美联储 {release} 没有观测")
    key = ("series_id", "obs_date")
    return _unique(rows, key)


def _gold_market(item: dict) -> bool:
    code = str(item.get("cftc_contract_market_code") or "")
    name = " ".join(str(item.get(field) or "") for field in ("contract_market_name", "market_and_exchange_names"))
    return code == CFTC_GOLD or "GOLD" in name.upper()


def parse_cftc_other(payload) -> list[dict]:
    if isinstance(payload, dict) or not isinstance(payload, list):
        raise IngestError("CFTC 响应无法解析")
    rows = []
    for item in payload:
        if not isinstance(item, dict) or _gold_market(item):
            continue
        code = str(item.get("cftc_contract_market_code") or "")
        observed = str(item.get("report_date_as_yyyy_mm_dd") or "")[:10]
        long_side = _decimal(item.get("noncomm_positions_long_all"))
        short_side = _decimal(item.get("noncomm_positions_short_all"))
        interest = _decimal(item.get("open_interest_all"))
        if not code or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", observed) or None in {long_side, short_side, interest}:
            continue
        name = str(item.get("contract_market_name") or item.get("market_and_exchange_names") or code)
        rows.append({
            "market_code": code,
            "market_name": name,
            "report_date": observed,
            "noncomm_long": _num(long_side),
            "noncomm_short": _num(short_side),
            "noncomm_net": _num(long_side - short_side),
            "open_interest": _num(interest),
            "source": "CFTC",
        })
    return _unique(rows, ("market_code", "report_date"))


def parse_eia_stock_page(raw: str, series_id: str) -> list[dict]:
    label, english_unit, heading, unit = EIA_STOCKS[series_id]
    return _eia_leaf_rows(raw, series_id, label, english_unit, heading, unit)


def parse_gas_storage_page(raw: str) -> list[dict]:
    """Read the Lower 48 working gas page; it has the petroleum leaf layout."""
    return _eia_leaf_rows(raw, *EIA_GAS)


def _eia_leaf_rows(raw: str, series_id: str, label: str, english_unit: str, heading: str, unit: str) -> list[dict]:
    page = parse_html(raw)
    title = " ".join("".join(page.title).split())
    if heading not in title or english_unit not in title:
        raise IngestError(f"EIA 周度页面不是 {series_id}")
    output = []
    for row in page.rows:
        cells = [(klass.split()[0].upper() if klass else "", value) for klass, value in row]
        if not cells or cells[0][0] != "B6":
            continue
        match = re.fullmatch(r"(\d{4})-([A-Z][a-z]{2})", cells[0][1])
        if not match:
            continue
        year, month = int(match.group(1)), _MONTHS[match.group(2)]
        body = cells[1:]
        if len(body) % 2:
            raise IngestError("EIA 周度表列数变了")
        for offset in range(0, len(body), 2):
            left, right = body[offset:offset + 2]
            if left[0] != "B5" or right[0] != "B3":
                raise IngestError("EIA 周度表的日期列和数值列变了")
            if not left[1] and not right[1]:
                continue
            parts = re.fullmatch(r"(\d{2})/(\d{2})", left[1])
            if not parts or int(parts.group(1)) != month:
                raise IngestError("EIA 周截止日和月份对不上")
            number = _decimal(right[1].replace(",", ""))
            if number is None:
                continue
            output.append({
                "series_id": series_id,
                "series_title": label,
                "obs_date": date(year, month, int(parts.group(2))).isoformat(),
                "value": _num(number),
                "unit": unit,
                "source": "EIA",
            })
    if not output:
        raise IngestError(f"EIA 周度页面没有 {series_id} 的观测")
    return _unique(output, ("series_id", "obs_date"))


def parse_lme_stock(raw: bytes) -> list[dict]:
    rows = _sheet_rows(raw, "Closing Stock")
    header = next((row for row in rows if row and "BusinessDate" in [str(cell) for cell in row]), None)
    if header is None:
        raise IngestError("LME 日期表头变了")
    positions = {str(cell): index for index, cell in enumerate(header) if cell is not None}
    if not set(LME_METALS) <= set(positions) or "Total" not in positions:
        raise IngestError("LME 金属集合变了")
    output = []
    seen = set()
    for row in rows:
        stamp = row[positions["BusinessDate"]] if positions["BusinessDate"] < len(row) else None
        # The live workbooks store BusinessDate as an Excel serial day number.
        observed = _excel_day(stamp) if isinstance(stamp, float) else _obs_date(stamp)
        if not observed:
            continue
        if observed in seen:
            raise IngestError("LME 营业日重复")
        seen.add(observed)
        parts = []
        for code in LME_METALS:
            value = _decimal(row[positions[code]] if positions[code] < len(row) else None)
            if value is None or value < 0:
                raise IngestError("LME 库存不是非负合计")
            parts.append(value)
        total = _decimal(row[positions["Total"]] if positions["Total"] < len(row) else None)
        if total is None or abs(sum(parts) - total) > Decimal("0.00001"):
            raise IngestError("LME 九种金属之和与合计不一致")
        for code, value in zip(LME_METALS, parts):
            output.append({
                "metal_code": code,
                "trade_date": observed,
                "inventory_close": _num(value),
                "unit": "公吨",
                "source": "LME",
            })
    if not output:
        raise IngestError("LME 工作簿没有收盘库存")
    return _unique(output, ("metal_code", "trade_date"))


def parse_spdr_archive(raw: bytes, ticker: str) -> list[dict]:
    sheet = f"US {ticker.upper()} Historical Archive"
    rows = _sheet_rows(raw, sheet)
    header = [str(cell or "").strip() for cell in rows[0]]
    def column(name):
        if name not in header:
            raise IngestError(f"SPDR 档案没有 {name}")
        return header.index(name)
    date_at, tons_at = column("Date"), column("Tonnes of Gold")
    ounces_at = header.index("Total Ounces of Gold in the Trust") if "Total Ounces of Gold in the Trust" in header else None
    nav_at = header.index("Total Net Asset Value in the Trust") if "Total Net Asset Value in the Trust" in header else None
    output = []
    for row in rows[1:]:
        observed = _obs_date(row[date_at] if date_at < len(row) else None)
        tons = _decimal(row[tons_at] if tons_at < len(row) else None)
        if not observed or tons is None:
            continue
        item = {
            "ticker": ticker.upper(),
            "as_of": observed,
            "tons": _num(tons),
            "source": "SPDR",
        }
        if ounces_at is not None and ounces_at < len(row):
            ounces = _decimal(row[ounces_at])
            if ounces is not None:
                item["ounces"] = _num(ounces)
        if nav_at is not None and nav_at < len(row):
            nav = _decimal(row[nav_at])
            if nav is not None:
                item["nav_usd"] = _num(nav)
        output.append(item)
    if not output:
        raise IngestError("SPDR 档案没有实物持仓")
    return _unique(output, ("ticker", "as_of"))


def _visible_text(raw: str) -> str:
    text = re.sub(r"<!--.*?-->", "", raw, flags=re.S)
    text = re.sub(r"<(script|style)\b.*?</\1\s*>", " ", text, flags=re.S | re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"\s+", " ", text)


def parse_ishares_snapshot(raw: str, ticker: str) -> list[dict]:
    # The fund page wraps each label, value and "as of" date in separate tags.
    text = _visible_text(raw)
    if re.search(r"shares outstanding", text, re.I) and "Tonnes in Trust" not in text and "Ounces in Trust" not in text:
        return []
    found = {}
    dates = set()
    for label, field in (("Tonnes in Trust", "tons"), ("Ounces in Trust", "ounces"), ("Net Assets of Fund", "nav_usd")):
        match = re.search(re.escape(label) + r"\s+\$?([\d,.]+)\s+as of\s+([A-Za-z]{3,9} \d{1,2}, \d{4})", text)
        if not match:
            continue
        observed = _obs_date(match.group(2))
        value = _decimal(match.group(1))
        if not observed or value is None:
            continue
        found[field] = _num(value)
        dates.add(observed)
    if not dates or "tons" not in found and "ounces" not in found:
        return []
    if len(dates) != 1:
        raise IngestError("发行商持仓的 as-of 日期不一致")
    return [{
        "ticker": ticker,
        "as_of": dates.pop(),
        "source": "iShares",
        **found,
    }]


def parse_etf_holdings(raw: bytes, fund: str) -> list[dict]:
    if not raw.startswith(b"PK"):
        head = raw[:200].lstrip().lower()
        kind = "网页" if head.startswith((b"<", b"<!")) else "非 xlsx 内容"
        raise IngestError(f"{fund} 持仓文件不是 xlsx（上游返回了{kind}）")
    _blob, sheets = read_xlsx(raw)
    rows = next(iter(sheets.values()), [])
    header_index = None
    header = []
    holdings_date = ""
    for index, row in enumerate(rows[:12]):
        names = [re.sub(r"[^a-z0-9]+", "", str(cell or "").strip().lower()) for cell in row]
        if not holdings_date:
            for cell in row:
                # SSGA writes the date as "As of 07-Dec-2026".
                text = re.sub(r"^as\s+of[:\s]*", "", str(cell or "").strip(), flags=re.I)
                holdings_date = holdings_date or _obs_date(text)
        if "ticker" in names and "weight" in names:
            header_index = index
            header = names
            break
    if header_index is None or not holdings_date:
        missing = "、".join(
            label for label, absent in (("代码和权重表头", header_index is None), ("持仓日", not holdings_date)) if absent
        )
        raise IngestError(f"{fund} 持仓文件前 12 行找不到{missing}")
    def at(name):
        return header.index(name) if name in header else None
    ticker_at, weight_at, name_at, shares_at = at("ticker"), at("weight"), at("name"), at("sharesheld") or at("shares")
    output = []
    for row in rows[header_index + 1:]:
        ticker = str(row[ticker_at] or "").strip().upper() if ticker_at is not None and ticker_at < len(row) else ""
        name = str(row[name_at] or "").strip() if name_at is not None and name_at < len(row) else ""
        if not ticker or ticker in {"-", "USD", "CASH", "CASH_USD"} or "CASH" in name.upper() or "US DOLLAR" in name.upper():
            continue
        # SSGA keeps residual "CONTRA <issuer>" lines after an acquisition.
        if name.upper().startswith("CONTRA "):
            continue
        weight = _decimal(row[weight_at] if weight_at is not None and weight_at < len(row) else None)
        if weight is None:
            continue
        item = {
            "fund": fund,
            "holdings_date": holdings_date,
            "ticker": ticker,
            "name": name,
            "weight": _num(weight),
            "source": "SSGA" if fund == "SPY" else "Invesco",
        }
        if shares_at is not None and shares_at < len(row):
            shares = _decimal(row[shares_at])
            if shares is not None:
                item["shares"] = _num(shares)
        output.append(item)
    if not output:
        raise IngestError(f"{fund} 持仓文件没有成分")
    return _unique(output, ("fund", "holdings_date", "ticker"))


def parse_invesco_holdings(raw: bytes, fund: str) -> list[dict]:
    try:
        payload = json.loads(raw)
    except ValueError:
        head = raw[:200].lstrip().lower()
        kind = "网页" if head.startswith((b"<", b"<!")) else "非 JSON 内容"
        raise IngestError(f"{fund} 持仓接口不是 JSON（上游返回了{kind}）") from None
    if not isinstance(payload, dict):
        raise IngestError(f"{fund} 持仓接口格式不对")
    holdings_date = _obs_date(payload.get("effectiveDate"))
    items = payload.get("holdings")
    if not holdings_date or not isinstance(items, list):
        raise IngestError(f"{fund} 持仓接口没有 effectiveDate 或 holdings")
    output = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        ticker = str(entry.get("ticker") or "").strip().upper()
        name = html.unescape(str(entry.get("issuerName") or "").strip())
        kind = str(entry.get("securityTypeCode") or "").strip().upper()
        if not ticker or kind in INVESCO_NON_CONSTITUENT_TYPES or ticker in {"-", "USD", "CASH", "CASH_USD"}:
            continue
        weight = _decimal(entry.get("percentageOfTotalNetAssets"))
        if weight is None:
            continue
        item = {
            "fund": fund,
            "holdings_date": holdings_date,
            "ticker": ticker,
            "name": name,
            "weight": _num(weight),
            "source": "Invesco",
        }
        shares = _decimal(entry.get("units"))
        if shares is not None:
            item["shares"] = _num(shares)
        output.append(item)
    if not output:
        raise IngestError(f"{fund} 持仓接口没有成分")
    return _unique(output, ("fund", "holdings_date", "ticker"))


def _sf_name(value: str) -> str:
    text = _clean(value)
    text = re.sub(r"^其中[:：]", "", text)
    return text


def parse_sf_flow(raw: str) -> list[dict]:
    page = parse_html(raw)
    title = " ".join("".join(page.title).split())
    period = _period(title)
    if period < "2021-01-01":
        raise IngestError("2021 年前的社融表样不解析")
    rows = []
    for table_row in page.rows:
        cells = [_clean(value) for _klass, value in table_row]
        if not cells or not cells[0]:
            continue
        if cells[0] in {"指标", "项目"} or "当月" in cells[0]:
            continue
        name = _sf_name(cells[0])
        if not name or name.startswith("社会融资规模"):
            continue
        value = _decimal(cells[1] if len(cells) > 1 else None)
        if value is None:
            raise IngestError(f"社融分项 {name} 没有当月值")
        rows.append({
            "item_code": name,
            "item_name": name,
            "period_end": period,
            "value": _num(value),
            "unit": "亿元",
            "source": "中国人民银行",
        })
    found = {row["item_code"] for row in rows}
    if found != set(SF_FLOW_ITEMS):
        raise IngestError("社融增量分项不是锁定的 12 行")
    return _unique(rows, ("item_code", "period_end"))


def _signed_growth(page_text: str, pattern: str) -> tuple[Decimal, Decimal] | None:
    match = re.search(pattern, _clean(page_text))
    if not match:
        return None
    amount = _decimal(match.group(1))
    growth = _decimal(match.group(3))
    if amount is None or growth is None:
        raise IngestError("官方同比无法解析")
    if match.group(2) == "下降":
        growth = -growth
    return amount, growth


def parse_budget_rev(raw: str) -> list[dict]:
    page = parse_html(raw)
    title = " ".join("".join(page.title).split())
    published = _published(page)
    found = _signed_growth(" ".join(page.text), r"全国一般公共预算收入([\d.]+)亿元，同比(增长|下降)([\d.]+)%")
    if not found or not published:
        raise IngestError("财政收支稿没有一般公共预算收入、同比或发布日期")
    period = _period(title)
    amount, growth = found
    return _unique([
        {"indicator_code": "rev_cum", "indicator_name": "全国一般公共预算累计收入", "period_end": period,
         "value": _num(amount), "unit": "亿元", "pub_date": published, "source": "财政部"},
        {"indicator_code": "rev_yoy", "indicator_name": "全国一般公共预算累计收入同比", "period_end": period,
         "value": _num(growth), "unit": "%", "pub_date": published, "source": "财政部"},
    ], ("indicator_code", "period_end"))


def parse_gov_fund(raw: str) -> list[dict]:
    page = parse_html(raw)
    title = " ".join("".join(page.title).split())
    published = _published(page)
    if not published:
        raise IngestError("财政收支稿没有发布日期")
    period = _period(title)
    text = " ".join(page.text)
    specs = (
        ("fund_rev_cum", "fund_rev_yoy", "全国政府性基金预算收入", r"全国政府性基金预算收入([\d.]+)亿元，同比(增长|下降)([\d.]+)%"),
        ("fund_exp_cum", "fund_exp_yoy", "全国政府性基金预算支出", r"全国政府性基金预算支出([\d.]+)亿元，同比(增长|下降)([\d.]+)%"),
    )
    rows = []
    for amount_code, yoy_code, name, pattern in specs:
        found = _signed_growth(text, pattern)
        if found is None:
            continue
        amount, growth = found
        rows.append({"indicator_code": amount_code, "indicator_name": name + "累计", "period_end": period,
                     "value": _num(amount), "unit": "亿元", "pub_date": published, "source": "财政部"})
        rows.append({"indicator_code": yoy_code, "indicator_name": name + "同比", "period_end": period,
                     "value": _num(growth), "unit": "%", "pub_date": published, "source": "财政部"})
    return _unique(rows, ("indicator_code", "period_end")) if rows else []


def parse_house_sales(raw: str) -> list[dict]:
    page = parse_html(raw)
    title = " ".join("".join(page.title).split())
    published = _published(page)
    found = _signed_growth(" ".join(page.text), r"商品房销售面积([\d.]+)万平方米，同比(增长|下降)([\d.]+)%")
    if not found or not published:
        raise IngestError("房地产稿没有商品房销售面积、同比或发布日期")
    period = _period(title)
    amount, growth = found
    return _unique([
        {"indicator_code": "area_cum", "indicator_name": "商品房销售面积累计", "period_end": period,
         "value": _num(amount), "unit": "万平方米", "pub_date": published, "source": "国家统计局"},
        {"indicator_code": "area_yoy", "indicator_name": "商品房销售面积累计同比", "period_end": period,
         "value": _num(growth), "unit": "%", "pub_date": published, "source": "国家统计局"},
    ], ("indicator_code", "period_end"))


def parse_cb_assets(text: str) -> list[dict]:
    flat = _clean(text)
    if "货币当局资产负债表" not in flat:
        raise IngestError("不是货币当局资产负债表")
    if "金融机构人民币信贷收支表" in flat:
        raise IngestError("这份表是信贷收支，不入库")
    dates = re.findall(r"20\d{2}\.\d{2}", text)
    if not dates:
        raise IngestError("货币当局资产负债表没有月份")
    asset_line = next((line for line in text.splitlines() if _clean(line).startswith("总资产")), "")
    numbers = re.findall(r"-?\d+(?:\.\d+)?", asset_line)
    if not numbers:
        raise IngestError("货币当局资产负债表没有总资产")
    if len(numbers) > len(dates):
        raise IngestError("货币当局总资产的月份和数字对不上")
    rows = []
    for stamp, raw_value in zip(dates, numbers):
        value = _decimal(raw_value)
        if value is None:
            raise IngestError("货币当局总资产无法解析")
        year, month = stamp.split(".")
        rows.append({
            "item_code": "total_assets",
            "item_name": "货币当局总资产",
            "period_end": _end_month(year, month),
            "value": _num(value),
            "unit": "亿元",
            "source": "中国人民银行",
        })
    return _unique(rows, ("item_code", "period_end"))


def _annual_row(code, name, year, value, unit, source, source_url, published) -> dict:
    if not source_url:
        raise IngestError("年度发布没有官方稿 URL")
    number = _decimal(value)
    if number is None:
        raise IngestError(f"年度指标 {code} 没有数值")
    return {
        "indicator_code": code,
        "indicator_name": name,
        "year": year,
        "period_end": f"{year}-12-31",
        "value": _num(number),
        "unit": unit,
        "pub_date": published,
        "source_url": source_url,
        "source": source,
    }


def _year_of(title: str) -> str:
    match = re.search(r"(20\d{2})年", title)
    if not match:
        raise IngestError("年度稿没有年份")
    return match.group(1)


def parse_fiscal_year(raw: str, source_url: str) -> list[dict]:
    page = parse_html(raw)
    title = " ".join("".join(page.title).split())
    if "全年" not in title and "全年" not in "".join(page.text):
        return []
    year = _year_of(title)
    published = _published(page)
    text = _clean(" ".join(page.text))
    specs = (
        ("fiscal_rev_year", "全年一般公共预算收入", r"全国一般公共预算收入([\d.]+)亿元", "亿元", "财政部"),
        ("fiscal_exp_year", "全年一般公共预算支出", r"全国一般公共预算支出([\d.]+)亿元", "亿元", "财政部"),
    )
    rows = []
    for code, name, pattern, unit, source in specs:
        match = re.search(pattern, text)
        if not match:
            continue
        rows.append(_annual_row(code, name, year, match.group(1), unit, source, source_url, published))
    balance = re.search(r"收支差额([\d.]+)亿元", text) or re.search(r"财政赤字([\d.]+)亿元", text)
    if balance:
        number = _decimal(balance.group(1))
        if number is None:
            raise IngestError("年度收支差额无法解析")
        if "赤字" in balance.group(0) or "下降" in text[max(0, balance.start() - 4):balance.start()]:
            number = -number
        rows.append(_annual_row("fiscal_balance_year", "全年财政收支差额", year, number, "亿元", "财政部", source_url, published))
    return _unique(rows, ("indicator_code", "period_end")) if rows else []


def parse_insurance_year(raw: str, source_url: str) -> list[dict]:
    page = parse_html(raw)
    title = " ".join("".join(page.title).split())
    if "保险业经营情况" not in title and "保险业经营情况" not in "".join(page.text):
        return []
    year = _year_of(title)
    match = re.search(r"总资产([\d.]+)亿元", _clean(" ".join(page.text)))
    if not match:
        return []
    return [_annual_row("insurance_assets_year", "保险业年末总资产", year, match.group(1), "亿元",
                        "国家金融监督管理总局", source_url, _published(page))]


def parse_fx_year(raw: str, source_url: str) -> list[dict]:
    page = parse_html(raw)
    title = " ".join("".join(page.title).split())
    year = _year_of(title)
    match = re.search(r"外汇储备([\d.]+)亿美元", _clean(" ".join(page.text)))
    if not match:
        return []
    return [_annual_row("fx_reserves_year", "年末外汇储备", year, match.group(1), "亿美元",
                        "国家外汇管理局", source_url, _published(page))]


def parse_trade_year(raw: str, source_url: str) -> list[dict]:
    page = parse_html(raw)
    title = " ".join("".join(page.title).split())
    year = _year_of(title)
    text = _clean(" ".join(page.text))
    match = re.search(r"货物贸易(顺差|逆差)([\d.]+)(亿元|亿美元)", text)
    if not match:
        return []
    number = _decimal(match.group(2))
    if number is None:
        raise IngestError("年度货物贸易差额无法解析")
    if match.group(1) == "逆差":
        number = -number
    return [_annual_row("goods_trade_balance_year", "年度货物贸易顺差", year, number, match.group(3),
                        "国家统计局", source_url, _published(page))]


def _hubei_period(title: str) -> str:
    try:
        return _period(title)
    except IngestError:
        match = re.search(r"(20\d{2})年\s*(\d{1,2})\s*月", title)
        if match:
            return _end_month(*match.groups())
        match = re.search(r"(20\d{2})年", title)
        if match:
            return _end_month(match.group(1), 12)
        raise


def parse_hubei_labor(raw: str, source_url: str) -> list[dict]:
    if "全国城镇调查失业率" in raw:
        raise IngestError("湖北人社稿混入了全国城镇调查失业率")
    page = parse_html(raw)
    title = " ".join("".join(page.title).split())
    period = _hubei_period(title)
    published = _published(page)
    rows = []
    for table_row in page.rows:
        cells = [value.strip() for _klass, value in table_row]
        if len(cells) < 2 or not cells[0] or cells[0] in {"指标", "项目"}:
            continue
        value = _decimal(cells[1].replace(",", ""))
        if value is None:
            continue
        rows.append({
            "item_code": _clean(cells[0]),
            "item_name": cells[0].strip(),
            "period_end": period,
            "value": _num(value),
            "unit": cells[2].strip() if len(cells) > 2 and cells[2].strip() else "",
            "pub_date": published,
            "source_url": source_url,
            "source": "湖北省人力资源和社会保障厅",
        })
    if not rows:
        raise IngestError("湖北人社稿没有就业或社保指标")
    return _unique(rows, ("item_code", "period_end"))


def _sdmx(client, dataset_id, url, start, end, cancelled, label: str, fmt: str = "csvdata") -> str:
    params = urlencode({"format": fmt, "startPeriod": start.isoformat(), "endPeriod": end.isoformat()})
    response = _get(client, dataset_id, f"{url}?{params}", cancelled, label)
    if response is None:
        raise RequestError(f"{label} 序列不存在", stop_dataset=True)
    return _text_response(response)


def _fed(client, dataset_id, release: str, start, end, cancelled) -> str:
    params = urlencode({
        "rel": release,
        "series": FED_PACKAGES[release],
        "from": start.isoformat(),
        "to": end.isoformat(),
        "filetype": "csv",
        "label": "include",
        "layout": "seriescolumn",
        "type": "package",
    })
    response = _get(client, dataset_id, "https://www.federalreserve.gov/datadownload/Output.aspx?" + params, cancelled, "美联储")
    if response is None:
        raise RequestError("美联储数据包不存在", stop_dataset=True)
    return _text_response(response)


def _missing_article(label: str, url: str) -> str:
    return f"{label}不存在，已跳过：{url}"


def _articles(client, dataset_id, start, end, cancelled, discovery, keywords, parser, field):
    rows = []
    skipped = []
    for url in _index_pages(client, dataset_id, discovery, keywords, cancelled):
        response = _get(client, dataset_id, url, cancelled, dataset_id)
        if response is None:
            # An index can keep a link to a removed article. The other
            # articles still complete the window; the warning stays on it.
            skipped.append(_missing_article("官方发布稿", url))
            continue
        parsed = parser(_text_response(response))
        rows.extend(row for row in parsed if _in_span(row[field], start, end))
    return SourceRows(_unique(rows, ("indicator_code", "period_end")) if rows else [], skipped)


def _index_pages(client, dataset_id, discovery, keywords, cancelled) -> list[str]:
    urls = []
    seen = set()
    root = discovery if discovery.endswith("/") else discovery.rsplit("/", 1)[0] + "/"
    for index in range(40):
        url = discovery if index == 0 else urljoin(root, f"index_{index}.html")
        response = _get(client, dataset_id, url, cancelled, dataset_id)
        if response is None:
            if index == 0:
                raise RequestError(f"{dataset_id} 列表不存在", stop_dataset=True)
            break
        matched = _host_links(parse_html(_text_response(response)), url, keywords)
        if index and not matched:
            break
        for absolute in matched:
            if absolute not in seen:
                seen.add(absolute)
                urls.append(absolute)
        if len(urls) > 240:
            raise IngestError(f"{dataset_id} 的往期稿超过单次上限")
    return urls


def _query_cftc(client, dataset_id, start, end, cancelled):
    rows = []
    where = (
        f"cftc_contract_market_code != '{CFTC_GOLD}' AND "
        f"report_date_as_yyyy_mm_dd >= '{start.isoformat()}' AND "
        f"report_date_as_yyyy_mm_dd <= '{end.isoformat()}'"
    )
    for offset in range(0, 50000, 5000):
        response = client._send(dataset_id, "GET", CFTC_URL, cancelled=cancelled, params={
            "$where": where,
            "$order": "report_date_as_yyyy_mm_dd",
            "$limit": 5000,
            "$offset": offset,
        })
        _require(response, "CFTC")
        try:
            payload = response.json()
        except ValueError as exc:
            raise RequestError("CFTC 响应不是 JSON", retryable=True, stop_dataset=True) from exc
        if not payload:
            break
        rows.extend(parse_cftc_other(payload))
        if not isinstance(payload, list) or len(payload) < 5000:
            break
    else:
        raise IngestError("CFTC 分页超过上限")
    return _clip(_unique(rows, ("market_code", "report_date")) if rows else [], "report_date", start, end)


def lme_workbook_url(year: int, month: int) -> str:
    return LME_WORKBOOK.format(month=date(year, month, 1).strftime("%B"), year=year)


def _lme_workbook(client, dataset_id, year: int, month: int, cancelled):
    """Return the month's workbook, or None when LME has not published it.

    A missing workbook is a 302 to /system-pages/404-page, and that page sits
    behind the Cloudflare challenge, so redirects are not followed.
    """
    response = client._send(dataset_id, "GET", lme_workbook_url(year, month), cancelled=cancelled, follow_redirects=False)
    if response.status_code == 404 or (
        response.is_redirect and "404" in response.headers.get("location", "")
    ):
        return None
    _require(response, "LME")
    if not response.content.startswith(b"PK"):
        raise IngestError("LME 月度库存不是 xlsx 工作簿")
    return parse_lme_stock(response.content)


def _months(first: date, last: date):
    year, month = first.year, first.month
    while (year, month) <= (last.year, last.month):
        yield year, month
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def _query_lme(client, dataset_id, start, end, cancelled):
    # The Stocks summary landing page is behind a Cloudflare challenge. The
    # monthly workbooks under /-/media/ are not, so they are addressed by name.
    today = _today()
    newest = None
    for back in range(LME_LOOKBACK_MONTHS):
        year, month = today.year, today.month - back
        while month < 1:
            year, month = year - 1, month + 12
        newest_rows = _lme_workbook(client, dataset_id, year, month, cancelled)
        if newest_rows is not None:
            newest = (year, month)
            break
    if newest is None:
        raise IngestError(f"LME 最近 {LME_LOOKBACK_MONTHS} 个月都没有月度库存工作簿")
    last_day = max(row["trade_date"] for row in newest_rows)
    if (today - date.fromisoformat(last_day)).days > 90:
        raise IngestError("LME 最新公开库存超过 90 天")
    rows = list(newest_rows)
    skipped = []
    for year, month in _months(start, min(end, today)):
        if (year, month) >= newest:
            continue
        monthly = _lme_workbook(client, dataset_id, year, month, cancelled)
        if monthly is None:
            # LME never posted some months (December 2025). The other months
            # still complete the window; the gap is noted on the partition.
            skipped.append(f"LME {year} 年 {month} 月库存工作簿不存在，已跳过：{lme_workbook_url(year, month)}")
            continue
        rows.extend(monthly)
    return SourceRows(_clip(_unique(rows, ("metal_code", "trade_date")), "trade_date", start, end), skipped)


def _query_hubei(client, dataset_id, start, end, cancelled):
    urls = [HUBEI_PINNED]
    index = _get(client, dataset_id, HUBEI_INDEX, cancelled, "湖北人社")
    if index is not None:
        for href, title in parse_html(_text_response(index)).links:
            if not href.lower().split("?")[0].endswith(".shtml"):
                continue
            if not any(word in title for word in ("就业", "社保", "社会保险", "统计")):
                continue
            absolute = urljoin(HUBEI_INDEX, href)
            if urlsplit(absolute).hostname == "rst.hubei.gov.cn" and absolute not in urls:
                urls.append(absolute)
    rows = []
    for url in urls:
        response = _get(client, dataset_id, url, cancelled, "湖北人社")
        if response is None:
            if url == HUBEI_PINNED:
                raise RequestError("湖北人社稿不存在", stop_dataset=True)
            continue
        parsed = parse_hubei_labor(_text_response(response), url)
        rows.extend(row for row in parsed if _in_span(row["period_end"], start, end))
    return _unique(rows, ("item_code", "period_end")) if rows else []


def _query_annual(client, dataset_id, start, end, cancelled):
    parsers = {
        "parse_fiscal_year": parse_fiscal_year,
        "parse_insurance_year": parse_insurance_year,
        "parse_fx_year": parse_fx_year,
        "parse_trade_year": parse_trade_year,
    }
    rows = []
    skipped = []
    for index_url, keywords, parser_name in ANNUAL_INDEXES:
        response = _get(client, dataset_id, index_url, cancelled, "年度发布")
        if response is None:
            # That source has no index for this window. The other sources can
            # still finish it. An empty window is a completed empty partition.
            continue
        parser = parsers[parser_name]
        for url in _host_links(parse_html(_text_response(response)), index_url, keywords):
            article = _get(client, dataset_id, url, cancelled, "年度发布")
            if article is None:
                skipped.append(_missing_article("年度发布稿", url))
                continue
            for row in parser(_text_response(article), url):
                source_url = str(row.get("source_url") or "").strip()
                if source_url and _in_span(row["period_end"], start, end):
                    rows.append({**row, "source_url": source_url})
    return SourceRows(_unique(rows, ("indicator_code", "period_end")) if rows else [], skipped)


def _query_cb(client, dataset_id, start, end, cancelled):
    rows = []
    skipped = []
    for year in range(start.year, end.year + 1):
        index = f"https://www.pbc.gov.cn/diaochatongjisi/116219/116319/{year}ntjsj/index.html"
        response = _get(client, dataset_id, index, cancelled, "央行")
        if response is None:
            continue
        body = _text_response(response)
        links = []
        for row_html in re.findall(r"<tr\b[^>]*>.*?</tr>", body, flags=re.I | re.S):
            label = _clean(re.sub(r"<[^>]+>", "", row_html))
            if "货币当局资产负债表" not in label:
                continue
            links.extend(urljoin(index, href) for href in re.findall(r'href=["\']([^"\']+)["\']', row_html, flags=re.I))
        if len(links) > 1:
            raise IngestError(f"{year} 年货币当局资产负债表链接不唯一")
        if not links:
            continue
        document = _get(client, dataset_id, links[0], cancelled, "央行")
        if document is None:
            skipped.append(_missing_article(f"{year} 年货币当局资产负债表", links[0]))
            continue
        rows.extend(parse_cb_assets(_text_response(document)))
    return SourceRows(_clip(_unique(rows, ("item_code", "period_end")) if rows else [], "period_end", start, end), skipped)


def query_remaining(client, dataset_id, api_name, profile, params, cancelled):
    """Return rows for a remaining-batch dataset, or None when another module owns it."""
    if api_name not in REMAINING_DATASET_IDS:
        return None
    del profile
    start, end = _span(params)
    if api_name == "ecb_key_rate":
        url = "https://data-api.ecb.europa.eu/service/data/FM/B.U2.EUR.4F.KR.DFR+MRR_FR+MLFR.LEV"
        return _clip(parse_ecb_key_rates(_sdmx(client, dataset_id, url, start, end, cancelled, "ECB")), "obs_date", start, end)
    if api_name == "ecb_yield_curve":
        tenors = "+".join(f"SR_{tenor}" for tenor in ECB_TENORS)
        url = f"https://data-api.ecb.europa.eu/service/data/YC/B.U2.EUR.4F.G_N_A+G_N_C.SV_C_YM.{tenors}"
        return _clip(parse_ecb_curve(_sdmx(client, dataset_id, url, start, end, cancelled, "ECB")), "obs_date", start, end)
    if api_name == "ecb_fx":
        currencies = "+".join(ECB_FX_CURRENCIES)
        url = f"https://data-api.ecb.europa.eu/service/data/EXR/D.{currencies}.EUR.SP00.A"
        return _clip(parse_ecb_fx(_sdmx(client, dataset_id, url, start, end, cancelled, "ECB")), "obs_date", start, end)
    if api_name == "bis_policy_rate":
        areas = "+".join(BIS_POLICY_AREAS)
        url = f"https://stats.bis.org/api/v1/data/WS_CBPOL/D.{areas}/all"
        text = _sdmx(client, dataset_id, url, start, end, cancelled, "BIS", fmt="csv")
        return _clip(parse_bis_policy(text), "obs_date", start, end)
    if api_name == "fed_h6_money":
        return _clip(parse_fed_package(_fed(client, dataset_id, "H6", start, end, cancelled), "H6"), "obs_date", start, end)
    if api_name == "fed_h10_fx":
        return _clip(parse_fed_package(_fed(client, dataset_id, "H10", start, end, cancelled), "H10"), "obs_date", start, end)
    if api_name == "cftc_futures_cot":
        return _query_cftc(client, dataset_id, start, end, cancelled)
    if api_name == "eia_weekly_stocks":
        rows = []
        for series_id in EIA_STOCKS:
            url = f"https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s={series_id}&f=W"
            response = _get(client, dataset_id, url, cancelled, "EIA")
            if response is None:
                raise RequestError(f"EIA 周度页面不存在（{series_id}）", stop_dataset=True)
            rows.extend(parse_eia_stock_page(_text_response(response), series_id))
        gas = _get(client, dataset_id, EIA_GAS_URL, cancelled, "EIA")
        if gas is None:
            raise RequestError("EIA 天然气库存页面不存在", stop_dataset=True)
        rows.extend(parse_gas_storage_page(_text_response(gas)))
        return _clip(rows, "obs_date", start, end)
    if api_name == "lme_closing_stock":
        return _query_lme(client, dataset_id, start, end, cancelled)
    if api_name == "issuer_bullion_holding":
        rows = []
        for ticker in ("gld", "gldm"):
            url = f"{SPDR_ARCHIVE}?product={ticker}&exchange=NYSE&lang=en"
            response = _get(client, dataset_id, url, cancelled, "SPDR")
            if response is None:
                raise RequestError(f"SPDR {ticker} 档案不存在", stop_dataset=True)
            rows.extend(parse_spdr_archive(response.content, ticker.upper()))
        for ticker, url in ISHARES.items():
            response = _get(client, dataset_id, url, cancelled, "iShares")
            if response is None:
                raise RequestError(f"iShares {ticker} 页面不存在", stop_dataset=True)
            rows.extend(parse_ishares_snapshot(_text_response(response), ticker))
        return _clip(rows, "as_of", start, end)
    if api_name == "us_etf_constituent":
        rows = []
        page = _get(client, dataset_id, SPY_PAGE, cancelled, "SSGA")
        spy_url = SPY_URL
        if page is not None:
            for href, _title in parse_html(_text_response(page)).links:
                if "holdings-daily-us-en-spy.xlsx" in href.lower():
                    spy_url = urljoin(SPY_PAGE, href)
                    break
        for fund, url, parse in (("SPY", spy_url, parse_etf_holdings), ("QQQ", QQQ_URL, parse_invesco_holdings)):
            response = _get(client, dataset_id, url, cancelled, fund)
            if response is None:
                raise RequestError(f"{fund} 持仓文件不存在", stop_dataset=True)
            rows.extend(parse(response.content, fund))
        return _clip(rows, "holdings_date", start, end)
    if api_name == "cn_sf_flow":
        return _articles(
            client, dataset_id, start, end, cancelled,
            "https://www.pbc.gov.cn/diaochatongjisi/116219/116319/index.html",
            ("社会融资规模增量统计表",), parse_sf_flow, "period_end",
        )
    if api_name == "cn_budget_rev":
        return _articles(
            client, dataset_id, start, end, cancelled,
            "https://gks.mof.gov.cn/tongjishuju/",
            ("财政收支情况",), parse_budget_rev, "period_end",
        )
    if api_name == "cn_gov_fund":
        return _articles(
            client, dataset_id, start, end, cancelled,
            "https://gks.mof.gov.cn/tongjishuju/",
            ("财政收支情况",), parse_gov_fund, "period_end",
        )
    if api_name == "cn_house_sales":
        return _articles(
            client, dataset_id, start, end, cancelled,
            "https://www.stats.gov.cn/sj/zxfb/",
            ("房地产市场",), parse_house_sales, "period_end",
        )
    if api_name == "cn_cb_assets":
        return _query_cb(client, dataset_id, start, end, cancelled)
    if api_name == "cn_annual_release":
        return _query_annual(client, dataset_id, start, end, cancelled)
    if api_name == "hb_labor_ss":
        return _query_hubei(client, dataset_id, start, end, cancelled)
    raise IngestError(f"未注册的官方数据集 {api_name}")
