"""East Money F10 disclosures. The caller verifies a unique fund_basic role first."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from html.parser import HTMLParser
import json
import re

from .ingest import SHANGHAI, IngestError, SourceRows, _check_cancelled


F10 = "https://fundf10.eastmoney.com/"
API = "https://api.fund.eastmoney.com/f10/"
CODE_PATTERN = r"[0-9]{6}\.(?:OF|SH|SZ)"
ECHO_FIELDS = ("FundCode", "FUNDCODE", "fundCode", "fundcode", "FCODE", "BZDM")
QUARTER_ENDS = ("03-31", "06-30", "09-30", "12-31")
FINANCIAL_PERIODS = {"06-30": "I", "12-31": "F"}
ASSET_RATIOS = {
    "股票占净比": "stock_pct",
    "债券占净比": "bond_pct",
    "现金占净比": "cash_pct",
    "存托凭证占净比": "depositary_receipt_pct",
}
FINANCIAL_FIELDS = {
    "COMPROFIT": "realized_profit",
    "NETPROFIT": "profit",
    "UNITPROFIT": "weighted_profit_per_share",
    "NGROWTH": "weighted_nav_return_pct",
    "FNGROWTH": "nav_change_pct",
    "DISPROFIT": "distributable_income",
    "DIFUNTIPROFIT": "distributable_income_per_share",
    "ENDNAV": "net_assets",
    "ENDUNITNAV": "unit_nav",
    "FCNGROWTH": "cumulative_nav_return_pct",
}


def _day(value) -> date:
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})"
        r"(?:[ T][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})?)?",
        value,
    ):
        raise IngestError("东财披露日期格式异常")
    stamp = datetime.fromisoformat(value)
    return stamp.astimezone(SHANGHAI).date() if stamp.tzinfo else stamp.date()


def _number(value, *, percent=False, nonnegative=False):
    if value is None or str(value).strip() in ("", "--", "---", "—"):
        return None
    text = str(value).strip()
    if percent:
        text = text.removesuffix("%").strip()
    if not re.fullmatch(r"-?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?", text):
        raise IngestError("东财披露数值或单位异常")
    number = Decimal(text.replace(",", ""))
    if nonnegative and number < 0:
        raise IngestError("东财披露数量或金额为负")
    return number


def _text(value):
    if not isinstance(value, str) or not value.strip() or value.strip() in ("--", "---", "—"):
        raise IngestError("东财披露缺少必要文本")
    return value.strip()


def _check_echo(data, code):
    # GetArrayCwzb and FundArchivesDatas do not guarantee an echoed code.
    for key in ECHO_FIELDS:
        if key in data and data[key] != code:
            raise IngestError("东财披露基金代码与请求不符")


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise IngestError("东财披露响应字段重复")
    return result


class _Tables(HTMLParser):
    """Associate each holding table with its own heading, never by row position."""

    def __init__(self, headings):
        super().__init__()
        self.headings = headings
        self.title = []
        self.tables = []
        self.heading = None
        self.table = self.row = self.cell = None
        self.in_title = self.in_heading = self.skip = False
        self.tip_depth = 0

    def handle_starttag(self, tag, attrs):
        # The F10 bond ratio heading sometimes embeds a tooltip about leverage.
        # Restrict this exception to the known popup in the asset header row.
        if self.tip_depth:
            self.tip_depth += int(tag == "div")
        elif (tag == "div" and not self.headings and self.cell is not None and not self.table
              and "gzpmTips" in (dict(attrs).get("class") or "").split()):
            self.tip_depth = 1
        elif tag in ("script", "style"):
            self.skip = True
        elif tag == "title":
            self.in_title = True
        elif self.headings and tag == "h4" and "t" in (dict(attrs).get("class") or "").split():
            if self.heading is not None:
                raise IngestError("东财持仓标题没有对应表格")
            self.heading = []
            self.in_heading = True
        elif tag == "table":
            if self.table is not None:
                raise IngestError("东财披露表格嵌套异常")
            self.table = []
        elif tag == "tr" and self.table is not None:
            self.row = []
        elif tag in ("th", "td") and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.skip or self.tip_depth:
            return
        if self.in_title:
            self.title.append(data)
        if self.in_heading:
            self.heading.append(data)
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if self.tip_depth:
            if tag in ("th", "td", "tr", "table"):
                raise IngestError("东财资产配置表头提示未闭合")
            self.tip_depth -= int(tag == "div")
        elif tag in ("script", "style"):
            self.skip = False
        elif tag == "title":
            self.in_title = False
        elif tag == "h4":
            self.in_heading = False
        elif tag in ("th", "td") and self.cell is not None:
            self.row.append("".join(self.cell).strip())
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            self.tables.append(("".join(self.heading or ()), self.table))
            self.table = self.heading = None

    @classmethod
    def parse(cls, document, *, headings=False):
        page = cls(headings)
        page.feed(document)
        page.close()
        if page.heading is not None or page.table is not None or not page.tables:
            raise IngestError("东财披露表格缺失或不完整，不能确认零持仓")
        return page


def _assets(document, code, today):
    page = _Tables.parse(document)
    if re.findall(r"[(（]([0-9]{6})[)）]", "".join(page.title)) != [code]:
        raise IngestError("东财资产配置页基金身份不符")
    full = {"报告期", "净资产（亿元）", *ASSET_RATIOS}
    tables = []
    for _, table in page.tables:
        if not table:
            continue
        header = ["".join(cell.split()) for cell in table[0]]
        if len(header) == len(set(header)) and set(header) in (full, full - {"存托凭证占净比"}):
            tables.append((header, table[1:]))
    if len(tables) != 1 or not tables[0][1]:
        raise IngestError("东财资产配置表缺失或表头变化")
    header, body = tables[0]
    reports = {}
    for cells in body:
        if len(cells) != len(header):
            raise IngestError("东财资产配置列数异常")
        row = dict(zip(header, cells, strict=True))
        period = _day(row["报告期"])
        if period in reports or period > today:
            raise IngestError("东财资产配置报告期重复或在未来")
        reports[period] = row
    latest = max(reports)
    row = reports[latest]
    values = {key: _number(row.get(label), percent=True) for label, key in ASSET_RATIOS.items()}
    assets = _number(row["净资产（亿元）"], nonnegative=True)
    if assets is None and all(value is None for value in values.values()):
        raise IngestError("东财最新资产配置没有实际指标")
    return [{"end_date": latest.isoformat(), **values, "net_assets": assets * 100_000_000 if assets is not None else None}]


def _industry(data, code, today):
    if not isinstance(data, dict) or data.get("FundCode") != code:
        raise IngestError("东财行业配置缺少基金代码或身份不符")
    quarters = data.get("QuarterInfos")
    if not isinstance(quarters, list):
        raise IngestError("东财行业配置报告期列表缺失或格式异常")
    if not quarters:
        return SourceRows(pending="东财行业配置暂无报告期，待复核")
    periods = [_day(item["JZRQ"]) for item in quarters]
    latest = max(periods)
    if latest > today or periods.count(latest) != 1:
        raise IngestError("东财最新行业报告期重复或在未来")
    items = quarters[periods.index(latest)]["HYPZInfo"]
    if not isinstance(items, list):
        raise IngestError("东财行业配置明细格式异常")
    if not items:
        return SourceRows(pending=f"东财行业配置 {latest} 暂无明细，待复核")
    rows = {}
    for item in items:
        if item["BZDM"] != code or _day(item["FSRQ"]) != latest:
            raise IngestError("东财行业披露混入其他基金或报告期")
        native_code = item["HYDM"]
        industry = str(native_code) if type(native_code) is int else _text(native_code)
        ratio = _number(item["ZJZBL"], percent=True)
        if industry in rows or ratio is None or not 0 <= ratio <= 100:
            raise IngestError("东财行业代码重复或占净值比例异常")
        rows[industry] = {"end_date": latest.isoformat(), "con_code": industry,
                          "industry_name": _text(item["HYMC"]), "nav_ratio_pct": ratio}
    return list(rows.values())


def _financial(data, code):
    columns = data["data"]
    dates = columns["FSRQ"]
    if not isinstance(dates, list) or len(dates) > 100 or any(
        not isinstance(columns[key], list) or len(columns[key]) != len(dates) for key in FINANCIAL_FIELDS
    ):
        raise IngestError("东财财务指标列未对齐")
    for key in ECHO_FIELDS:
        if key in columns and columns[key] != [code] * len(dates):
            raise IngestError("东财财务指标混入其他基金")
    for index, stamp in enumerate(dates):
        period = _day(stamp).isoformat()
        report_type = FINANCIAL_PERIODS.get(period[5:])
        if not report_type:
            raise IngestError("东财财务指标不是半年报或年报")
        values = {name: _number(columns[key][index], percent=name.endswith("_pct"))
                  for key, name in FINANCIAL_FIELDS.items()}
        if all(value is None for value in values.values()):
            raise IngestError("东财财务披露缺少实际指标")
        yield {"end_date": period, "report_type": report_type, **values}


def _archive(document):
    """Decode only the JSON literals of var apidata={content:...,arryear:...}."""
    prefix = re.match(r"\s*var\s+apidata\s*=\s*\{", document)
    if not prefix:
        raise IngestError("东财持仓响应不是 apidata")
    offset = prefix.end()
    result = {}
    decoder = json.JSONDecoder()
    field = re.compile(r'\s*("?[A-Za-z_][A-Za-z_0-9]*"?)\s*:\s*')
    delimiter = re.compile(r"\s*([,}])\s*")
    while True:
        key = field.match(document, offset)
        if not key or key[1].startswith('"') != key[1].endswith('"'):
            raise IngestError("东财持仓响应字段异常")
        name = key[1].strip('"')
        if name in result:
            raise IngestError("东财持仓响应字段异常或重复")
        result[name], offset = decoder.raw_decode(document, key.end())
        token = delimiter.match(document, offset)
        if not token:
            raise IngestError("东财持仓响应含非字面量")
        offset = token.end()
        if token[1] == "}":
            if document[offset:].strip() not in ("", ";"):
                raise IngestError("东财持仓响应有尾随内容")
            return result


def _holdings(document, code, year, stock):
    data = _archive(document)
    _check_echo(data, code)
    if "code" in data and data["code"] != code:
        raise IngestError("东财持仓基金代码与请求不符")
    if "curyear" in data and str(data["curyear"]) != str(year):
        raise IngestError("东财持仓返回年份与请求不符")
    kind = "股票" if stock else "债券"
    content = data.get("content")
    if not isinstance(content, str):
        raise IngestError(f"东财{kind}持仓正文缺失或格式异常")
    if not content.strip():
        return SourceRows(pending=f"东财{kind}持仓 {year} 年响应正文为空")
    page = _Tables.parse(_text(content), headings=True)
    rows = {}
    periods = set()
    for heading, table in page.tables:
        labels = re.findall(r"([0-9]{4})年([1-4])季度(股票|债券)投资明细", heading)
        if len(labels) != 1 or labels[0][0] != str(year) or labels[0][2] != kind:
            raise IngestError("东财持仓报告季度或资产类别与请求不符")
        period = f"{year}-{QUARTER_ENDS[int(labels[0][1]) - 1]}"
        if any(raw != code for raw in re.findall(r"[(（]([0-9]{6})[)）]", heading)):
            raise IngestError("东财持仓页基金身份不符")
        if period in periods or any(raw != period for raw in re.findall(r"\d{4}-\d{2}-\d{2}", heading)):
            raise IngestError("东财持仓报告期重复或截止日不符")
        periods.add(period)
        if len(table) < 2:
            raise IngestError("东财持仓缺少明细，不能证明零持仓")
        header = ["".join(name.split()).replace("（万元人民币）", "（万元）") for name in table[0]]
        required = {kind + "代码", kind + "名称", "占净值比例", "持仓市值（万元）"}
        if stock:
            required.add("持股数（万股）")
        if not required.issubset(header) or len(header) != len(set(header)):
            raise IngestError("东财持仓表头、分母或单位变化")
        for record in table[1:]:
            item = dict(zip(header, record, strict=True))
            symbol = item[kind + "代码"]
            if not re.fullmatch(r"[0-9A-Za-z.]{1,32}", symbol) or (period, symbol) in rows:
                raise IngestError("东财持仓证券代码缺失、异常或重复")
            ratio = _number(item["占净值比例"], percent=True, nonnegative=True)
            value = _number(item["持仓市值（万元）"], nonnegative=True)
            if ratio is None and value is None:
                raise IngestError("东财持仓没有净值占比和市值")
            row = {"end_date": period, "symbol": symbol, "name": _text(item[kind + "名称"]),
                   "nav_ratio_pct": ratio, "market_value_10k": value}
            if stock:
                row["shares_10k"] = _number(item["持股数（万股）"], nonnegative=True)
            rows[period, symbol] = row
    return list(rows.values())


def _announcements(fetch, code):
    records = {}
    for category in ("2", "3", "4"):
        total = None
        seen = set()
        for page in range(1, 21):
            payload = fetch(API + "JJGG", f"jjgg_{code}_{category}.html",
                            fundcode=code, type=category, pageSize=100, pageIndex=page)
            current = payload["Data"]
            count = payload["TotalCount"]
            if (type(count) is not int or not 0 <= count <= 2000 or total not in (None, count)
                    or type(payload["PageIndex"]) is not int or payload["PageIndex"] != page
                    or not isinstance(current, list) or len(current) > 100):
                raise IngestError("东财公告分页或总数异常")
            total = count
            for item in current:
                identity = item["ID"]
                _check_echo(item, code)
                if item["FUNDCODE"] != code or not re.fullmatch(r"AN[0-9]{18}", identity) or identity in seen:
                    raise IngestError("东财公告基金身份不符、报告编号异常或重复")
                seen.add(identity)
                name = item.get("FUNDNAME")
                row = {"ann_id": identity, "ann_date": _day(item["PUBLISHDATE"]).isoformat(),
                       "title": _text(item["TITLE"]), "fund_name": _text(name) if name else None}
                if identity in records:
                    previous = records[identity]
                    if any(previous[key] != value for key, value in row.items()):
                        raise IngestError("同一东财公告编号对应不同内容")
                    previous["ann_types"] += "," + category
                else:
                    records[identity] = {**row, "ann_types": category}
            if len(seen) == total:
                break
            if not current or len(seen) > total:
                raise IngestError("东财公告分页不完整")
        else:
            raise IngestError("东财公告超过分页上限")
    return list(records.values())


def query(client, profile, params, cancelled=None):
    """Use only reviewed endpoints. An upstream error never becomes an empty partition."""
    from .official_next import _require
    from .official_sources import _today

    dataset = profile["id"]
    ts_code = params.get("ts_code")
    if not isinstance(ts_code, str) or not re.fullmatch(CODE_PATTERN, ts_code):
        raise IngestError("东财披露需要单个完整基金代码")
    code = ts_code[:6]

    def get(url, referer, **query_params):
        response = client._send(dataset, "GET", url, params=query_params, cancelled=cancelled,
                                headers={"Referer": F10 + referer}, follow_redirects=False)
        _require(response, "东财基金披露")
        _check_cancelled(cancelled)
        if len(response.content) > 8_000_000:
            raise IngestError("东财基金披露响应过大")
        return response.content.decode("utf-8-sig")

    def fetch(url, referer, **query_params):
        payload = json.loads(get(url, referer, **query_params), parse_float=Decimal, object_pairs_hook=_object)
        if not isinstance(payload, dict) or type(payload.get("ErrCode")) is not int or payload["ErrCode"] != 0:
            raise IngestError("东财披露接口未返回成功状态")
        _check_echo(payload, code)
        if isinstance(payload["Data"], dict):
            _check_echo(payload["Data"], code)
        return payload

    _check_cancelled(cancelled)
    today = _today()
    try:
        if dataset == "fund_asset_allocation":
            path = f"zcpz_{code}.html"
            rows = _assets(get(F10 + path, path), code, today)
        elif dataset == "fund_industry_allocation":
            payload = fetch(API + "HYPZ/", f"hytz_{code}.html", fundCode=code, year=today.year)
            rows = _industry(payload["Data"], code, today)
        else:
            start, end = _day(params["start_date"]), _day(params["end_date"])
            if start > end or end.year - start.year >= 50:
                raise IngestError("东财披露查询日期范围异常")
            if dataset == "fund_announcements":
                rows = [row for row in _announcements(fetch, code)
                        if start.isoformat() <= row["ann_date"] <= end.isoformat()]
            elif dataset in ("fund_financial_indicators", "fund_stock_holdings", "fund_bond_holdings"):
                rows = _period_window(get, fetch, dataset, code, start, end)
            else:
                raise IngestError("未知基金披露数据集")
        for row in rows:
            row["ts_code"] = ts_code
        return rows
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, ArithmeticError):
        raise IngestError(f"东财披露 {dataset} 响应结构、数值或日期格式异常") from None


def _period_window(get, fetch, dataset, code, start, end):
    """A response for a year does not prove coverage of every requested period."""
    financial = dataset == "fund_financial_indicators"
    dates = FINANCIAL_PERIODS if financial else QUARTER_ENDS
    targets = {f"{year:04d}-{day}" for year in range(start.year, end.year + 1) for day in dates
               if start.isoformat() <= f"{year:04d}-{day}" <= end.isoformat()}
    if not targets:
        return []
    years = {int(period[:4]) for period in targets}
    notes = []
    if financial:
        rows = _financial_window(fetch, code, years, targets)
    else:
        stock = dataset == "fund_stock_holdings"
        page = "ccmx" if stock else "ccmx1"
        options = {"type": "jjcc", "topline": 100, "month": ""} if stock else {"type": "zqcc"}
        rows = []
        for year in sorted(years):
            raw = get(F10 + "FundArchivesDatas.aspx", f"{page}_{code}.html", code=code, year=year, **options)
            holdings = _holdings(raw, code, year, stock)
            if getattr(holdings, "pending", ""):
                notes.append(holdings.pending)
            rows.extend(row for row in holdings if row["end_date"] in targets)
    missing = targets.difference(row["end_date"] for row in rows)
    if missing:
        notes.append("东财披露缺少目标报告期 " + "、".join(sorted(missing)) + "，待复核")
        return SourceRows(rows, pending="；".join(notes))
    return rows


def _financial_window(fetch, code, target_years, targets):
    def reports(year):
        return fetch(API + "GetArrayCwzb", f"cwzb_{code}.html", fundcode=code, showtype=0, year=year)["Data"]

    current = reports("")
    years = current["years"]
    if (not isinstance(years, list) or len(years) > 50
            or any(type(year) is not int or not 1900 <= year <= 2100 for year in years)
            or len(set(years)) != len(years)):
        raise IngestError("东财财务披露年份列表异常")
    unique = {}
    selected = [year for year in years if year in target_years]
    for year in [None, *selected]:
        data = current if year is None else reports(year)
        rows = list(_financial(data, code))
        if year is not None and not rows:
            raise IngestError("东财已列出的财务披露年份没有明细")
        # GetArrayCwzb can return a rolling series anchored at the selected year.
        if year is not None and not any(int(row["end_date"][:4]) == year for row in rows):
            raise IngestError("东财财务披露仅返回了其他年份")
        for row in rows:
            period = row["end_date"]
            if period not in targets:
                continue
            if unique.setdefault(period, row) != row:
                raise IngestError("同一报告期的东财财务披露版本冲突")
    return list(unique.values())
