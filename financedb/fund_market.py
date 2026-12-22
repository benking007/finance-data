"""Eastmoney fund observations. The shared router resolves fund_basic identities.

Snapshots return *source* codes for that resolution. For history the caller must
verify the full ts_code and, for lsjz, the money-fund type even on manual runs.
"""

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
import json
import re

from .ingest import SHANGHAI, IngestError, RequestError, _check_cancelled


PURCHASE_URL = "https://fund.eastmoney.com/Data/Fund_JJJZ_Data.aspx"
CLASSIFICATION_URL = "https://fund.eastmoney.com/js/fundcode_search.js"
INCOME_URL = "https://api.fund.eastmoney.com/f10/lsjz"
F10 = "https://fundf10.eastmoney.com"
PAGE_SIZE = 20
MISSING = {"", "-", "--", "---", "—"}


def _get(client, dataset_id, url, cancelled, **kwargs):
    response = client._send(dataset_id, "GET", url, cancelled=cancelled, follow_redirects=False, **kwargs)
    _check_cancelled(cancelled)
    if response.status_code != 200:
        raise RequestError(f"东财基金 HTTP {response.status_code}", stop_dataset=response.status_code != 404)
    if len(response.content) > 8_000_000:
        raise IngestError("东财基金响应超过大小上限")
    return response.content.decode("utf-8-sig")


def _text(value):
    if not isinstance(value, str) or value.strip() in MISSING:
        raise IngestError("东财基金缺少必要文本")
    return value.strip()


def _status(value):
    if value is None or isinstance(value, str) and value.strip() in MISSING:
        return None
    return _text(value)


def _source_day(value):
    text = _text(value)
    day = date.fromisoformat(text)
    if day.isoformat() != text:
        raise IngestError("东财基金日期不是 YYYY-MM-DD")
    return day


def _number(value, *, yuan=False, percent=False):
    text = str(value).strip()
    if value is None or text in MISSING:
        return None
    if yuan:
        text = text.removeprefix("￥")
    if percent:
        text = text.removesuffix("%")
    if not re.fullmatch(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?", text):
        raise IngestError("东财基金金额或收益格式异常")
    number = Decimal(text.replace(",", ""))
    if yuan and number < 0:
        raise IngestError("东财基金申购限额为负")
    return number


def _count(value):
    if not re.fullmatch(r"[0-9]{1,8}", str(value)):
        raise IngestError("东财基金分页字段异常")
    return int(value)


def _unique_keys(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise IngestError("东财基金响应字段重复")
    return values


def _invalid_constant(_value):
    raise IngestError("东财基金响应含非有限数值")


DECODER = json.JSONDecoder(parse_float=Decimal, object_pairs_hook=_unique_keys, parse_constant=_invalid_constant)


def _purchase_index(document):
    # reData is a JS object with unquoted field names but JSON literal values.
    start = re.match(r"\s*var\s+reData\s*=\s*\{\s*", document)
    if not start:
        raise IngestError("东财基金申赎索引缺少 reData")
    offset, values = start.end(), {}
    field = re.compile(r'(?:"([a-zA-Z_]\w*)"|([a-zA-Z_]\w*))\s*:\s*')
    separator = re.compile(r"\s*([,}])\s*")
    while True:
        match = field.match(document, offset)
        if not match or (key := match[1] or match[2]) in values:
            raise IngestError("东财基金申赎索引字段错误或重复")
        values[key], offset = DECODER.raw_decode(document, match.end())
        token = separator.match(document, offset)
        if not token:
            raise IngestError("东财基金申赎索引不是字面量")
        offset = token.end()
        if token[1] == "}":
            if document[offset:].strip() not in {"", ";"}:
                raise IngestError("东财基金申赎索引含额外内容")
            break
    rows = values.get("datas")
    if (not isinstance(rows, list) or not 1 <= len(rows) <= 50_000
            or _count(values.get("record")) != len(rows)
            or _count(values.get("pages")) != 1 or _count(values.get("curpage")) != 1):
        raise IngestError("东财基金申赎索引分页不完整")
    return rows


def _classification_index(document):
    start = re.match(r"\s*var\s+r\s*=\s*", document)
    if not start:
        raise IngestError("东财基金分类缺少 r")
    rows, offset = DECODER.raw_decode(document, start.end())
    if (document[offset:].strip() not in {"", ";"} or not isinstance(rows, list)
            or not 1 <= len(rows) <= 100_000):
        raise IngestError("东财基金分类字典异常")
    return rows


def _snapshot(client, dataset_id, cancelled):
    purchase = dataset_id == "fund_purchase_status"
    if purchase:
        document = _get(client, dataset_id, PURCHASE_URL, cancelled, params={
            "t": "8", "page": "1,50000", "js": "reData", "sort": "fcode,asc",
        })
        rows = _purchase_index(document)
    else:
        rows = _classification_index(_get(client, dataset_id, CLASSIFICATION_URL, cancelled))
    observed_at = datetime.now(SHANGHAI).isoformat(timespec="microseconds")
    result, seen = [], set()
    for row in rows:
        _check_cancelled(cancelled)
        if not isinstance(row, list) or len(row) != (13 if purchase else 5):
            raise IngestError("东财基金快照列数异常")
        code = row[0]
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code) or code in seen:
            raise IngestError("东财基金快照代码无效或重复")
        seen.add(code)
        if purchase:
            fields = {"name": _text(row[1]), "subscribe_status": _status(row[5]),
                      "redeem_status": _status(row[6]), "subscribe_limit": _number(row[9], yuan=True)}
        else:
            category = row[3]
            if category is not None and (not isinstance(category, str) or len(category) > 100):
                raise IngestError("东财基金分类格式异常")
            category = (category or "").strip()
            fields = {"name": _text(row[2]), "fund_type": None if category in MISSING else category}
        result.append({"fund_code": code, "observed_at": observed_at, **fields})
    if purchase and not all(any(row[key] for row in result) for key in ("subscribe_status", "redeem_status")):
        raise IngestError("东财申购或赎回状态整列缺失，保留上一批")
    if not purchase and not any(row["fund_type"] for row in result):
        raise IngestError("东财基金分类全部缺失")
    return result


def _check_income_code(item, code):
    # The reviewed adapter doesn't require an echo. Never accept a contradictory one.
    for key, value in item.items():
        if key.lower() in {"fcode", "fundcode"} and value != code:
            raise IngestError("东财货币基金回显代码不符")


def _income(client, ts_code, start, end, cancelled):
    code = ts_code[:6]
    params = {"fundCode": code, "pageSize": PAGE_SIZE, "startDate": start.isoformat(), "endDate": end.isoformat()}
    headers = {"Referer": f"{F10}/jjjz_{code}.html"}
    result, seen = [], set()
    total, page = None, 1
    while total is None or len(result) < total:
        document = _get(client, "fund_money_income", INCOME_URL, cancelled,
                        params={**params, "pageIndex": page}, headers=headers)
        raw = DECODER.decode(document)
        if (not isinstance(raw, dict) or str(raw.get("ErrCode")) != "0"
                or not isinstance(raw.get("Data"), dict) or not isinstance(raw["Data"].get("LSJZList"), list)):
            raise IngestError("东财货币基金收益响应异常")
        _check_income_code(raw, code)
        _check_income_code(raw["Data"], code)
        rows = raw["Data"]["LSJZList"]
        count = _count(raw.get("TotalCount"))
        if (count > (end - start).days + 1 or (total is not None and total != count)
                or _count(raw.get("PageIndex", page)) != page or _count(raw.get("PageSize", PAGE_SIZE)) != PAGE_SIZE
                or len(rows) != min(PAGE_SIZE, count - len(result))):
            raise IngestError("东财货币基金收益分页不完整或总数异常")
        total = count
        for row in rows:
            if not isinstance(row, dict) or not {"FSRQ", "DWJZ", "LJJZ"} <= row.keys():
                raise IngestError("东财货币基金收益列缺失")
            _check_income_code(row, code)
            day = _source_day(row["FSRQ"])
            if not start <= day <= end or day in seen:
                raise IngestError("东财货币基金收益日期越界或重复")
            seen.add(day)
            income, yield_pct = _number(row["DWJZ"]), _number(row["LJJZ"], percent=True)
            if income is None and yield_pct is None:
                raise IngestError("东财货币基金收益两项均缺失")
            result.append({"ts_code": ts_code, "income_date": day.isoformat(),
                           "income_per_10k": income, "yield_7d_pct": yield_pct})
        page += 1
    return result


class _SplitPage(HTMLParser):
    """Keep table boundaries: the neighbouring dividend table is not a split."""

    def __init__(self):
        super().__init__()
        self.titles = []
        self.tables = []
        self.table = self.row = self.cell = self.title = None

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            if self.title is not None:
                raise IngestError("东财拆分页面标题未闭合")
            self.title = []
        elif tag == "table":
            if self.table is not None:
                raise IngestError("东财拆分页面表格嵌套")
            self.table = []
        elif tag == "tr" and self.table is not None:
            if self.row is not None:
                raise IngestError("东财拆分表行未闭合")
            self.row = []
        elif tag in {"th", "td"} and self.row is not None:
            if self.cell is not None:
                raise IngestError("东财拆分表单元格未闭合")
            self.cell = []

    def handle_data(self, data):
        if self.title is not None:
            self.title.append(data)
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag == "title" and self.title is not None:
            self.titles.append("".join(self.title))
            self.title = None
        elif tag in {"th", "td"} and self.cell is not None:
            self.row.append("".join(self.cell).strip())
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.cell is not None:
                raise IngestError("东财拆分表单元格未闭合")
            self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            if self.row is not None:
                raise IngestError("东财拆分表行未闭合")
            self.tables.append(self.table)
            self.table = None


def _splits(client, ts_code, start, end, cancelled):
    code = ts_code[:6]
    page = _SplitPage()
    page.feed(_get(client, "fund_split", f"{F10}/fhsp_{code}.html", cancelled))
    page.close()
    if page.title is not None or len(page.titles) != 1 or re.findall(r"\(([0-9]{6})\)", page.titles[0]) != [code]:
        raise IngestError("东财拆分页面基金身份不符")
    header = ["年份", "拆分折算日", "拆分类型", "拆分折算比例"]
    tables = [table[1:] for table in page.tables if table and table[0] == header]
    if page.table is not None or len(tables) != 1 or not tables[0]:
        raise IngestError("东财拆分表缺失、重复或不完整")
    if tables[0] == [["暂无拆分信息!"]]:
        return []
    result, seen = [], set()
    for row in tables[0]:
        if len(row) != 4:
            raise IngestError("东财拆分表列数异常")
        day = _source_day(row[1])
        ratio = re.fullmatch(r"1[:：]([0-9]+(?:\.[0-9]+)?)", row[3])
        if day in seen or not ratio or Decimal(ratio[1]) <= 0:
            raise IngestError("东财拆分日期重复或比例不是明确的 1:X")
        seen.add(day)
        kind = _text(row[2])
        if start <= day <= end:
            result.append({"ts_code": ts_code, "ex_date": day.isoformat(), "split_type": kind,
                           "ratio_text": row[3], "split_ratio": Decimal(ratio[1])})
    return result


def query(client, profile, params, cancelled=None):
    """Read a complete source batch; never publish part of a failed window."""
    _check_cancelled(cancelled)
    dataset_id = profile["id"]
    try:
        if dataset_id in {"fund_purchase_status", "fund_classification"}:
            return _snapshot(client, dataset_id, cancelled)
        if dataset_id not in {"fund_money_income", "fund_split"}:
            raise IngestError("未知的东财基金市场数据集")
        code = params.get("ts_code")
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}\.(?:OF|SH|SZ)", code):
            raise IngestError("东财基金历史需要完整 ts_code")
        start = date.fromisoformat(_text(params.get("start_date")))
        end = date.fromisoformat(_text(params.get("end_date")))
        if end < start or (dataset_id == "fund_money_income" and (end - start).days >= 366):
            raise IngestError("东财基金历史窗口无效")
        reader = _income if dataset_id == "fund_money_income" else _splits
        return reader(client, code, start, end, cancelled)
    except (ValueError, RecursionError, InvalidOperation) as exc:
        raise IngestError(f"{dataset_id} 东财基金响应或日期格式异常") from exc
