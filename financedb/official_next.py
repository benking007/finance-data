"""Parsers for the next official batch. OfficialClient still does the HTTP read.

Sources follow fin-data at ai-agent-platform 10300a2: EIA HTML and STEO, NBS, the
Ministry of Finance, the PBOC credit PDF, SAFE's BPM6 workbook, Treasury TIC,
CFETS public valuation and the CFTC Socrata COMEX gold report. No a-stock or
global-stock scrapers.
"""

from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import urlencode, urljoin, urlsplit
from xml.etree import ElementTree
from zipfile import ZipFile
import re

from . import ops_log
from .ingest import IngestError, RequestError
from .official_sources import _decimal, _num, _unique, apply_fred_transform


BATCH_DATASET_IDS = (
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
)

FRED_NEXT = {
    "MTSR133FMS": {"freq": "m", "transform": "raw", "unit": "百万美元", "series_title": "美国联邦财政收入（美国财政部）"},
    "MTSO133FMS": {"freq": "m", "transform": "raw", "unit": "百万美元", "series_title": "美国联邦财政支出（美国财政部）"},
    "MTSDS133FMS": {"freq": "m", "transform": "raw", "unit": "百万美元", "series_title": "美国联邦财政赤字（美国财政部）"},
    "GFDEBTN": {"freq": "q", "transform": "raw", "unit": "百万美元", "series_title": "美国联邦债务存量（美国财政部）"},
    "CIVPART": {"freq": "m", "transform": "raw", "unit": "%", "series_title": "劳动参与率（BLS）"},
    "AHETPI": {"freq": "m", "transform": "yoy", "unit": "%", "series_title": "平均时薪同比（BLS）"},
    "INDPRO": {"freq": "m", "transform": "yoy", "unit": "%", "series_title": "工业产出同比（美联储）"},
    "UMCSENT": {"freq": "m", "transform": "raw", "unit": "指数", "series_title": "密歇根消费者信心（密歇根大学）"},
    "MORTGAGE30US": {"freq": "w", "transform": "raw", "unit": "%", "series_title": "30年期按揭利率（Freddie Mac，周）"},
    "CSUSHPINSA": {"freq": "m", "transform": "raw", "unit": "指数", "series_title": "Case-Shiller 房价指数（S&P CoreLogic）"},
    "BOPGSTB": {"freq": "m", "transform": "raw", "unit": "百万美元", "series_title": "货物贸易差额（BEA）"},
    "IEABC": {"freq": "q", "transform": "raw", "unit": "百万美元", "series_title": "经常账户（BEA）"},
    "NFCI": {"freq": "w", "transform": "raw", "unit": "指数", "series_title": "国家金融状况指数（芝加哥联储）"},
    "DTWEXBGS": {"freq": "d", "transform": "raw", "unit": "指数", "series_title": "贸易加权美元（美联储）"},
    "BAMLC0A0CM": {"freq": "d", "transform": "raw", "unit": "百分点", "series_title": "美国投资级期权调整利差（ICE BofA）"},
    "BAMLH0A0HYM2": {"freq": "d", "transform": "raw", "unit": "百分点", "series_title": "美国高收益期权调整利差（ICE BofA）"},
}

EIA_WEEKLY = {
    "WCESTUS1": ("美国商业原油库存（不含战略储备）", "Thousand Barrels", "Weekly U.S. Ending Stocks excluding SPR of Crude Oil", "千桶"),
    "WGTSTUS1": ("美国总汽油库存", "Thousand Barrels", "Weekly U.S. Ending Stocks of Total Gasoline", "千桶"),
    "WPULEUS3": ("美国炼厂可运行产能利用率", "Percent", "Weekly U.S. Percent Utilization of Refinery Operable Capacity", "%"),
}
EIA_TIGHT = (
    ("permian", "Permian"),
    ("bakken", "Bakken"),
    ("eagle_ford", "Eagle Ford"),
    ("niobrara_codell", "Niobrara-Codell"),
    ("austin_chalk", "Austin Chalk"),
    ("mississippian", "Mississippian"),
    ("woodford", "Woodford"),
    ("rest_of_us_l48", "Rest of U.S. L48"),
)
_MONTHS = {name: index for index, name in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}

RETAIL_CODES = {
    "城镇": ("110232455", "110232460", "110232456", "110232459"),
    "乡村": ("110232462", "110232468", "110232461", "110232466"),
}
FAI_CODES = {
    "其中：国有控股": "110115280",
    "国有及国有控股": "110115280",
    "建筑安装工程": "110114481",
    "设备工器具购置": "110114479",
    "其他费用": "110114672",
}
FAI_REQUIRED = {"110115280", "110114481", "110114479", "110114672"}
TRADE_ROWS = {
    "进出口总额（亿元）": ("110081729", "110081749", "110183587", "110183586"),
    "出口额": ("110127295", "110006286", "110183585", "110183584"),
    "进口额": ("110005221", "110005222", "110183583", "110183582"),
}
DEV_ROWS = (
    ("房地产开发投资（亿元）", "110116170", "110116171"),
    ("其中：住宅", "110116448", "110116449"),
    ("办公楼", "110116444", "110116445"),
    ("商业营业用房", "110116442", "110116443"),
)
SAFE_PATHS = (
    "2.2", "asset-total", "liability-total", "2.2.1.1", "2.2.1.1.1", "2.2.1.1.1.1", "2.2.1.1.1.2",
    "2.2.1.1.2", "2.2.1.1.2.1", "2.2.1.1.2.2", "2.2.1.2", "2.2.1.2.1", "2.2.1.2.1.1", "2.2.1.2.1.2",
    "2.2.1.2.2", "2.2.1.2.2.1", "2.2.1.2.2.2", "2.2.1.3", "2.2.1.3.1", "2.2.1.3.2", "2.2.1.4", "2.2.1.4.1",
    "2.2.1.4.1.2", "2.2.1.4.1.3", "2.2.1.4.1.5", "2.2.1.4.2", "2.2.1.4.2.2", "2.2.1.4.2.3", "2.2.1.4.2.5", "2.2.2",
)
SAFE_LABELS = (
    "金融账户差额", "金融账户资产", "金融账户负债", "直接投资差额", "直接投资资产", "直接投资资产股权", "直接投资资产债务工具",
    "直接投资负债", "直接投资负债股权", "直接投资负债债务工具", "证券投资差额", "证券投资资产", "证券投资资产股权", "证券投资资产债券",
    "证券投资负债", "证券投资负债股权", "证券投资负债债券", "金融衍生工具差额", "金融衍生工具资产", "金融衍生工具负债",
    "其他投资差额", "其他投资资产", "其他投资资产货币和存款", "其他投资资产贷款", "其他投资资产贸易信贷",
    "其他投资负债", "其他投资负债货币和存款", "其他投资负债贷款", "其他投资负债贸易信贷", "储备资产差额",
)
CFTC_URL = "https://publicreporting.cftc.gov/resource/6dca-aqww.json"
CFTC_GOLD = "088691"
CFETS_BASE = "https://www.chinamoney.org.cn/ags/ms/cm-u-bk-bond/"
CFETS_FIELDS = {
    "dirty_price": "vfullPrice",
    "clean_price": "vnetPrice",
    "yield_pct": "vyield",
    "duration": "mdfdDrtn",
    "convexity": "vltnCnvxty",
    "bpv": "bssPntVl",
}


def _clean(value) -> str:
    return re.sub(r"\s+", "", str(value or "")).replace("\u3000", "")


def _end_month(year, month) -> str:
    year, month = int(year), int(month)
    return date(year, month, monthrange(year, month)[1]).isoformat()


def _span(params) -> tuple[date, date]:
    return date.fromisoformat(str(params["start_date"])[:10]), date.fromisoformat(str(params["end_date"])[:10])


def _in_span(stamp: str, start: date, end: date) -> bool:
    try:
        observed = date.fromisoformat(stamp[:10])
    except ValueError:
        return False
    return start <= observed <= end


def _text_response(response) -> str:
    raw = response.content
    if len(raw) > 20_000_000:
        raise IngestError("官方文件超过大小上限")
    if raw.startswith(b"FINANCEDB-PDF-TEXT\n"):
        return raw.split(b"\n", 1)[1].decode("utf-8")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("gb18030")


def _require(response, label: str):
    if response.status_code != 200:
        retryable = response.status_code in {408, 429, 500, 502, 503, 504}
        detail = response.extensions.get("financedb_detail")
        suffix = f"（{detail}）" if detail else ""
        error = RequestError(f"{label} HTTP {response.status_code}{suffix}", retryable=retryable, stop_dataset=True)
        try:
            host, path = ops_log.upstream(response.request.url)
        except RuntimeError:
            host = path = None
        ops_log.emit("request.failed", "WARN", kind="request", source="official", upstream_host=host,
                     upstream_path=path, http_status=response.status_code, phase="fetch", message=str(error),
                     **ops_log.error_fields(error))
        raise error


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = []
        self.rows: list[list[tuple[str, str]]] = []
        self.links: list[tuple[str, str]] = []
        self.metas: list[dict] = []
        self.text: list[str] = []
        self._skip = 0
        self._in_title = False
        self._in_row = False
        self._in_cell = False
        self._cell: list[str] = []
        self._cell_class = ""
        self._row: list[tuple[str, str]] = []
        self._href = None
        self._link: list[str] = []

    def handle_starttag(self, tag, attrs):
        attr = {key: value for key, value in attrs}
        if tag in {"script", "style"}:
            self._skip += 1
            return
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            self.metas.append(attr)
        elif tag == "tr":
            self._in_row = True
            self._row = []
        elif tag in {"td", "th"} and self._in_row:
            self._in_cell = True
            self._cell = []
            self._cell_class = attr.get("class") or ""
        elif tag == "a" and attr.get("href"):
            self._href = attr["href"]
            title = attr.get("title")
            self._link = [title] if title else []

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self._skip:
            self._skip -= 1
            return
        if tag == "title":
            self._in_title = False
        elif tag in {"td", "th"} and self._in_cell:
            self._row.append((self._cell_class, "".join(self._cell).strip()))
            self._in_cell = False
        elif tag == "tr" and self._in_row:
            if self._row:
                self.rows.append(self._row)
            self._in_row = False
        elif tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join("".join(self._link).split())))
            self._href = None

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_title:
            self.title.append(data)
        if self._in_cell:
            self._cell.append(data)
        if self._href is not None:
            self._link.append(data)
        self.text.append(data)


def parse_html(raw: str) -> _Page:
    page = _Page()
    page.feed(raw)
    page.close()
    return page


def _published(page: _Page) -> str:
    for meta in page.metas:
        if (meta.get("name") or "").lower() in {"pubdate", "publishdate", "publicationdate", "date"}:
            match = re.search(r"(\d{4})[-/](\d{2})[-/](\d{2})", meta.get("content") or "")
            if match:
                return date(*map(int, match.groups())).isoformat()
    text = " ".join("".join(page.text).split())
    match = re.search(r"(20\d{2})[-/](\d{2})[-/](\d{2})(?:\s|$)", text)
    if match:
        return date(*map(int, match.groups())).isoformat()
    return ""


def _period(title: str) -> str:
    match = re.search(r"(20\d{2})年\s*1\s*[—–－-]\s*(\d{1,2})\s*月", title)
    if match:
        return _end_month(*match.groups())
    match = re.search(r"(20\d{2})年(前三季度|上半年|一季度|第一季度|全年)", title)
    if match:
        month = {"前三季度": 9, "上半年": 6, "一季度": 3, "第一季度": 3, "全年": 12}[match.group(2)]
        return _end_month(match.group(1), month)
    match = re.search(r"(20\d{2})年(?:全国|全年|固定|中国)", title)
    if match:
        return _end_month(match.group(1), 12)
    raise IngestError("官方统计稿没有可识别的期次")


def _indicator(code, name, period, value, unit, source, published) -> dict:
    number = _decimal(value)
    if number is None:
        raise IngestError(f"指标 {code} 没有数值")
    return {
        "indicator_code": str(code),
        "indicator_name": name,
        "period_end": period,
        "value": _num(number),
        "unit": unit,
        "pub_date": published,
        "source": source,
    }


def _plain_rows(page: _Page) -> list[list[str]]:
    return [[cell for _klass, cell in row] for row in page.rows]


def parse_retail(raw: str) -> list[dict]:
    page = parse_html(raw)
    title = " ".join("".join(page.title).split())
    text = " ".join("".join(page.text).split())
    if "社会消费品零售总额" not in title or "亿元" not in text:
        raise IngestError("不是社零发布或单位不是亿元")
    published = _published(page)
    if not published:
        raise IngestError("社零发布稿没有发布日期")
    period = _period(title)
    rows = []
    for row in _plain_rows(page):
        key = _clean(row[0]) if row else ""
        codes = RETAIL_CODES.get(key)
        if codes and len(row) == 5:
            for code, value in zip(codes, row[1:]):
                if _clean(value) not in {"", "-", "—"}:
                    rows.append(_indicator(code, key, period, _clean(value), "见指标说明", "国家统计局", published))
    if len({row["indicator_code"] for row in rows}) < 8:
        raise IngestError("社零表缺少城镇或乡村的当月、累计及同比")
    return _unique(rows, ("indicator_code", "period_end"))


def parse_fai(raw: str) -> list[dict]:
    page = parse_html(raw)
    title = " ".join("".join(page.title).split())
    text = " ".join("".join(page.text).split())
    if "固定资产投资" not in title or "%" not in text:
        raise IngestError("不是固定资产投资发布")
    published = _published(page)
    if not published:
        raise IngestError("固投发布稿没有发布日期")
    period = _period(title)
    rows = []
    for row in _plain_rows(page):
        if len(row) == 2 and _clean(row[0]) in FAI_CODES and _clean(row[1]) not in {"", "-"}:
            code = FAI_CODES[_clean(row[0])]
            rows.append(_indicator(code, _clean(row[0]), period, _clean(row[1]), "%", "国家统计局", published))
    found = {row["indicator_code"] for row in rows}
    if found != FAI_REQUIRED:
        raise IngestError("固投缺少已披露的累计同比分项")
    return _unique(rows, ("indicator_code", "period_end"))


def _trade_period(flat: str, title: str, published: str) -> str:
    match = re.search(r"(20\d{2})年\s*(\d{1,2})月份(?:及|主要)", flat)
    if match:
        return _end_month(*match.groups())
    # Since 2026 the monthly release names the month only in the title
    # ("10月份国民经济运行…"); the year is the release year, or the year before
    # for December figures released in January.
    match = re.match(r"(\d{1,2})月份", title)
    quarter = re.match(r"(前三季度|上半年|一季度|全年)", title)
    if not (match or quarter) or not published:
        return ""
    month = int(match.group(1)) if match else {"前三季度": 9, "上半年": 6, "一季度": 3, "全年": 12}[quarter.group(1)]
    released = date.fromisoformat(published)
    year = released.year - 1 if month >= released.month else released.year
    return _end_month(year, month)


def _trade_row_name(cell: str) -> str:
    return re.sub(r"^[一二三四五六七八九十]+、", "", _clean(cell))


def parse_trade(raw: str) -> list[dict]:
    page = parse_html(raw)
    text = " ".join("".join(page.text).split())
    flat = _clean(text)
    plain = _plain_rows(page)
    if not any(row and _trade_row_name(row[0]) in TRADE_ROWS for row in plain):
        return []
    published = _published(page)
    title = _clean("".join(page.title))
    period = _trade_period(flat, title, published)
    if not published or not period:
        raise IngestError("进出口稿缺少发布日期或观察月")
    if "进出口数据来源于海关总署" not in flat:
        raise IngestError("进出口稿没有海关总署来源")
    found = {}
    rows = []
    for row in plain:
        name = _trade_row_name(row[0]) if row else ""
        if name in TRADE_ROWS and len(row) == 5:
            found[name] = row
            for code, value in zip(TRADE_ROWS[name], row[1:]):
                rows.append(_indicator(code, name, period, _clean(value), "亿元或%", "国家统计局（海关总署）", published))
    if set(found) != set(TRADE_ROWS):
        raise IngestError("进出口表缺总额、出口或进口")
    export, imports = found["出口额"], found["进口额"]
    rows.append(_indicator(
        "210032348", "当月出口减进口", period,
        _decimal(_clean(export[1])) - _decimal(_clean(imports[1])), "亿元", "国家统计局（海关总署）", published,
    ))
    rows.append(_indicator(
        "210032347", "累计出口减进口", period,
        _decimal(_clean(export[3])) - _decimal(_clean(imports[3])), "亿元", "国家统计局（海关总署）", published,
    ))
    return _unique(rows, ("indicator_code", "period_end"))


def parse_dev_inv(raw: str) -> list[dict]:
    page = parse_html(raw)
    title = " ".join("".join(page.title).split())
    if "房地产" not in title:
        raise IngestError("不是房地产开发投资发布")
    published = _published(page)
    if not published:
        raise IngestError("房地产发布稿没有发布日期")
    period = _period(title)
    plain = _plain_rows(page)
    start = next((index for index, row in enumerate(plain) if row and _clean(row[0]) == "房地产开发投资（亿元）"), None)
    if start is None:
        raise IngestError("房地产发布稿没有开发投资段")
    block = plain[start:start + 4]
    expected = [label for label, _amount, _yoy in DEV_ROWS]
    if [_clean(row[0]) for row in block] != expected:
        raise IngestError("房地产开发投资分项变了")
    rows = []
    for row, (label, amount_code, yoy_code) in zip(block, DEV_ROWS):
        if len(row) != 3:
            raise IngestError("房地产开发投资列数变了")
        rows.append(_indicator(amount_code, label + "累计额", period, _clean(row[1]), "亿元", "国家统计局", published))
        rows.append(_indicator(yoy_code, label + "官方同比", period, _clean(row[2]), "%", "国家统计局", published))
    return _unique(rows, ("indicator_code", "period_end"))


def parse_budget(raw: str) -> list[dict]:
    page = parse_html(raw)
    title = " ".join("".join(page.title).split())
    flat = _clean(" ".join(page.text))
    published = _published(page)
    match = re.search(r"全国一般公共预算支出([\d.]+)亿元，同比(增长|下降)([\d.]+)%", flat)
    if not match or not published:
        raise IngestError("财政收支稿没有累计支出、同比或发布日期")
    amount, direction, growth = match.groups()
    signed = _decimal(growth)
    if direction == "下降":
        signed = -signed
    period = _period(title)
    return _unique([
        _indicator("110002480", "全国一般公共预算累计支出", period, amount, "亿元", "财政部", published),
        _indicator("110002481", "全国一般公共预算累计支出同比", period, signed, "%", "财政部", published),
    ], ("indicator_code", "period_end"))


_CREDIT_LEVELS = (
    (re.compile(r"^[一二三四五六七八九十]+、"), 1),
    (re.compile(r"^（[一二三四五六七八九十]+）"), 2),
    (re.compile(r"^\d+[.．、]"), 3),
    (re.compile(r"^（\d+）"), 4),
)


def _credit_label(raw: str) -> tuple[int, str]:
    """Return (level, Chinese name) for a credit table row label.

    Since 2026 the PBOC table prints "一、各项存款 Total Deposits". The English
    half and the ordinal are dropped. Totals have level 0; an unnumbered row
    (消费贷款 under 短期贷款) sits one level below the numbered row above it.
    """
    text = _clean(raw)
    level = 5
    for pattern, depth in _CREDIT_LEVELS:
        match = pattern.match(text)
        if match:
            text, level = text[match.end():], depth
            break
    name = re.split(r"[A-Za-z]", text, maxsplit=1)[0].strip("　 ")
    if name.endswith("总计"):
        level = 0
    return level, name


def parse_credit_text(text: str) -> list[dict]:
    flat = _clean(text)
    if "金融机构人民币信贷收支表" not in flat or "Unit:100 Million Yuan" not in text:
        raise IngestError("不是金融机构人民币信贷收支表，或单位不是亿元")
    if "存款类金融机构人民币" in flat:
        raise IngestError("这份表是存款类金融机构，不入库")
    dates: list[str] = []
    rows = []
    path: list[tuple[int, str]] = []
    for line in text.splitlines():
        if not dates:
            dates = re.findall(r"20\d{2}\.\d{2}", line)
            continue
        values = re.search(r"(?<![\d.])(-?\d+(?:\.\d+)?(?:\s+-?\d+(?:\.\d+)?){0,11})\s*$", line)
        level, name = _credit_label(line[:values.start()]) if values else (0, "")
        if not values or not name or len(name) > 80:
            if "资金运用总计" in _clean(line):
                break
            continue
        numbers = values.group(1).split()
        if not 1 <= len(numbers) <= len(dates):
            raise IngestError("信贷收支表的月份和数字对不上")
        # Sub-items repeat under different parents (活期存款 under households
        # and enterprises), so the code is the path of names from the top item.
        path = [item for item in path if item[0] < level] + [(level, name)] if level else []
        code = "/".join(item[1] for item in path) if level else name
        for stamp, value in zip(dates, numbers):
            year, month = stamp.split(".")
            rows.append({
                "item_code": code,
                "item_name": name,
                "period_end": _end_month(year, month),
                "value": _num(_decimal(value)),
                "unit": "亿元",
                "source": "中国人民银行",
            })
        if name == "资金运用总计":
            break
    if not dates or not rows or not any(row["item_code"] == "资金运用总计" for row in rows):
        raise IngestError("信贷收支表没有月份或资金运用总计")
    return _unique(rows, ("item_code", "period_end"))


def parse_credit_pdf(raw: bytes) -> list[dict]:
    if raw.startswith(b"FINANCEDB-PDF-TEXT\n"):
        return parse_credit_text(raw.split(b"\n", 1)[1].decode("utf-8"))
    from pypdf import PdfReader
    reader = PdfReader(BytesIO(raw))
    if len(reader.pages) > 20:
        raise IngestError("信贷收支 PDF 页数异常")
    text = "\n".join(page.extract_text(extraction_mode="layout") or "" for page in reader.pages)
    return parse_credit_text(text)


def _cell_text(node) -> str:
    parts = []
    for item in node.iter():
        if item.text:
            parts.append(item.text)
        if item.tail:
            parts.append(item.tail)
    return "".join(parts)


def read_xlsx(raw: bytes) -> tuple[str, dict[str, list[list]]]:
    if len(raw) > 30_000_000:
        raise IngestError("工作簿超过大小上限")
    try:
        archive = ZipFile(BytesIO(raw))
    except Exception as exc:
        raise IngestError("不是有效的工作簿") from exc
    blob = "\n".join(
        archive.read(name).decode("utf-8", "replace")
        for name in archive.namelist() if name.endswith(".xml")
    )
    shared: list[str] = []
    if "xl/sharedStrings.xml" in archive.namelist():
        root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
        for node in root:
            if node.tag.rsplit("}", 1)[-1] == "si":
                shared.append(_cell_text(node))
    workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
    rels = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    targets = {}
    for node in rels:
        if node.tag.rsplit("}", 1)[-1] == "Relationship":
            targets[node.get("Id")] = node.get("Target")
    sheets = []
    for node in workbook.iter():
        if node.tag.rsplit("}", 1)[-1] != "sheet":
            continue
        rel = node.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
        target = targets.get(rel) or ""
        # A leading slash is relative to the package root (LME writes
        # "/xl/worksheets/sheet1.xml"); otherwise it is relative to xl/.
        if target.startswith("/"):
            target = target.lstrip("/")
        elif not target.startswith("xl/"):
            target = "xl/" + target
        sheets.append((node.get("name") or "", target))
    parsed = {}
    for name, target in sheets:
        if target not in archive.namelist():
            continue
        root = ElementTree.fromstring(archive.read(target))
        matrix: dict[int, dict[int, object]] = {}
        for cell in root.iter():
            if cell.tag.rsplit("}", 1)[-1] != "c" or not cell.get("r"):
                continue
            ref = cell.get("r")
            column = 0
            for char in ref:
                if char.isalpha():
                    column = column * 26 + ord(char.upper()) - 64
            row_number = int("".join(char for char in ref if char.isdigit()) or "0")
            kind = cell.get("t") or ""
            value = None
            for child in list(cell):
                local = child.tag.rsplit("}", 1)[-1]
                if local == "v" and child.text is not None:
                    value = child.text
                elif local == "is":
                    value = _cell_text(child)
                    kind = "inline"
            if kind == "s" and value is not None and value.isdigit():
                value = shared[int(value)]
            elif kind not in {"inline", "str"} and value not in (None, ""):
                number = _decimal(value)
                value = float(number) if number is not None else value
            matrix.setdefault(row_number, {})[column] = value
        last = max(matrix, default=0)
        table = []
        for index in range(1, last + 1):
            cells = matrix.get(index, {})
            width = max(cells, default=0)
            table.append([cells.get(column) for column in range(1, width + 1)])
        parsed[name] = table
    return blob, parsed


def _excel_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value[:10]):
        return date.fromisoformat(value[:10])
    number = _decimal(value)
    if number is None or number < 20000 or number > 80000:
        return None
    return date(1899, 12, 30) + timedelta(days=int(number))


def parse_crude_monthly(raw: str) -> list[dict]:
    page = parse_html(raw)
    title = " ".join("".join(page.title).split())
    if "U.S. Field Production of Crude Oil" not in title or "Thousand Barrels per Day" not in title:
        raise IngestError("不是美国原油月度日均产量，或单位不是千桶/日")
    rows = []
    for row in _plain_rows(page):
        if len(row) != 13 or not re.fullmatch(r"\d{4}", _clean(row[0])):
            continue
        for month, value in enumerate(row[1:], 1):
            if re.fullmatch(r"-?\d[\d,]*(?:\.\d+)?", _clean(value)):
                rows.append({
                    "series_id": "MCRFPUS2",
                    "series_title": "美国原油月度日均产量",
                    "obs_date": _end_month(row[0], month),
                    "value": _num(_decimal(_clean(value).replace(",", ""))),
                    "unit": "千桶/日",
                    "vintage": "",
                    "source": "EIA",
                })
    if not rows:
        raise IngestError("原油月度产量页没有观测")
    return _unique(rows, ("series_id", "obs_date"))


def parse_tight_oil(raw: bytes) -> list[dict]:
    blob, sheets = read_xlsx(raw)
    if "Monthly U.S. tight oil production by formation" not in blob or "million barrels per day" not in blob:
        raise IngestError("STEO 工作簿不是致密油分产区图，或单位变了")
    rows = next(iter(sheets.values()), [])
    vintage = None
    for row in rows[:6]:
        match = re.search(r"Short-Term Energy Outlook, ([A-Z][a-z]+) (20\d{2})", str((row or [""])[0]))
        if match:
            vintage = match
            break
    if vintage is None:
        raise IngestError("STEO 工作簿没有报告月份")
    cutoff = datetime.strptime(" ".join(vintage.groups()), "%B %Y").date().replace(day=1)
    headers = [label for _code, label in EIA_TIGHT]
    head = next((index for index, row in enumerate(rows) if list(row[1:9]) == headers), None)
    if head is None:
        raise IngestError("STEO 产区列变了")
    output = []
    for row in rows[head + 1:]:
        when = _excel_date(row[0] if row else None)
        if when is None or when >= cutoff:
            continue
        values = [_decimal(value) for value in row[1:9]]
        if len(values) != 8 or any(value is None or value < 0 for value in values):
            raise IngestError("STEO 产区数值不完整")
        for (code, label), value in zip(EIA_TIGHT, values):
            output.append({
                "series_id": code,
                "series_title": label,
                "obs_date": _end_month(when.year, when.month),
                "value": _num(value),
                "unit": "百万桶/日",
                "vintage": f"{vintage.group(1)} {vintage.group(2)}",
                "source": "EIA STEO",
            })
    if not output:
        raise IngestError("STEO 没有已实现的致密油月份")
    return _unique(output, ("series_id", "obs_date"))


def parse_eia_weekly(raw: str, series_id: str) -> list[dict]:
    label, english_unit, heading, unit = EIA_WEEKLY[series_id]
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


def parse_bop(raw: bytes, published: str) -> list[dict]:
    if not published:
        raise IngestError("外汇局落地页没有发布日期")
    _blob, sheets = read_xlsx(raw)
    rows = sheets.get("季度BOP（美元）")
    if not rows:
        raise IngestError("外汇局工作簿没有季度BOP（美元）")
    if _clean(rows[2][0] if len(rows) > 2 and rows[2] else "") != "单位:亿美元":
        raise IngestError("外汇局季度表单位不是亿美元")
    header = rows[3]
    periods = {}
    for index, value in enumerate(header):
        if isinstance(value, str) and re.fullmatch(r"20\d{2}Q[1-4]", value):
            periods[index] = _end_month(value[:4], int(value[-1]) * 3)
    indexed = {}
    for offset, row in enumerate(rows):
        if not row or not row[0]:
            continue
        match = re.match(r"^([\d.]+)(?=[\u3400-\u9fff])", _clean(row[0]))
        if match:
            indexed[match.group(1)] = row
        if _clean(row[0]) == "2.2金融账户":
            if offset + 2 >= len(rows) or _clean(rows[offset + 1][0]) != "资产" or _clean(rows[offset + 2][0]) != "负债":
                raise IngestError("外汇局金融账户下没有资产和负债")
            indexed["asset-total"] = rows[offset + 1]
            indexed["liability-total"] = rows[offset + 2]
    missing = [path for path in SAFE_PATHS if path not in indexed]
    if missing:
        raise IngestError("外汇局金融账户缺分项")
    output = []
    for index, (path, label) in enumerate(zip(SAFE_PATHS, SAFE_LABELS), 1):
        row = indexed[path]
        for column, period in periods.items():
            if column >= len(row) or row[column] in (None, "", "/"):
                continue
            number = _decimal(row[column])
            if number is None:
                raise IngestError(f"外汇局 {label} 的数值无法解析")
            output.append(_indicator(
                str(110349000 + index), label + "（BPM6单季）", period, number, "亿美元", "国家外汇管理局", published,
            ))
    if not output:
        raise IngestError("外汇局季度表没有金融账户观测")
    return _unique(output, ("indicator_code", "period_end"))


def parse_tic(raw: str) -> list[dict]:
    if "Millions of dollars" not in raw:
        raise IngestError("TIC 文件单位不是百万美元")
    lines = raw.splitlines()
    index = next((i for i, line in enumerate(lines) if line.startswith("country\tcountry_code\tdate\t")), None)
    if index is None:
        raise IngestError("TIC 文件没有表头")
    import csv
    from io import StringIO
    rows = []
    for row in csv.DictReader(StringIO("\n".join(lines[index:])), delimiter="\t"):
        if row.get("country_code") != "99996" or _clean(row.get("country")).lower() != "grandtotal":
            continue
        if not re.fullmatch(r"20\d{2}-\d{2}", row.get("date") or ""):
            continue
        if not re.fullmatch(r"-?\d+(?:\.\d+)?", row.get("for_lt_treas_net") or ""):
            continue
        year, month = row["date"].split("-")
        rows.append({
            "series_id": "TIC_LT_NOTES",
            "series_title": "外国及国际组织净买入美国长期国债（不含 Bills）",
            "obs_date": _end_month(year, month),
            "value": _num(_decimal(row["for_lt_treas_net"])),
            "unit": "百万美元",
            "source": "美国财政部 TIC",
        })
    if not rows:
        raise IngestError("TIC 文件没有 grand total 的长期国债净买入")
    return _unique(rows, ("series_id", "obs_date"))


def parse_cot(payload) -> list[dict]:
    if isinstance(payload, dict):
        raise IngestError("CFTC 响应不是持仓数组")
    if not isinstance(payload, list):
        raise IngestError("CFTC 响应无法解析")
    rows = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        if str(item.get("cftc_contract_market_code") or CFTC_GOLD) != CFTC_GOLD:
            continue
        observed = str(item.get("report_date_as_yyyy_mm_dd") or "")[:10]
        long_side = _decimal(item.get("noncomm_positions_long_all"))
        short_side = _decimal(item.get("noncomm_positions_short_all"))
        interest = _decimal(item.get("open_interest_all"))
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", observed) or None in {long_side, short_side, interest}:
            continue
        rows.append({
            "report_date": observed,
            "noncomm_long": _num(long_side),
            "noncomm_short": _num(short_side),
            "noncomm_net": _num(long_side - short_side),
            "open_interest": _num(interest),
            "source": "CFTC",
        })
    if not rows:
        raise IngestError("CFTC 响应没有 COMEX 黄金持仓")
    return _unique(rows, ("report_date",))


def parse_cfets(payload, expected: str) -> list[dict]:
    if str((payload.get("head") or {}).get("rep_code") or "") not in {"", "200"}:
        raise IngestError("货币网估值接口没有成功返回")
    records = payload.get("records")
    if not isinstance(records, list):
        raise IngestError("货币网估值没有记录列表")
    rows = []
    kept = set()
    for item in records:
        if not isinstance(item, dict):
            continue
        code = str(item.get("bondcode") or "")
        when = str(item.get("showDate") or "")[:10]
        if not re.fullmatch(r"[0-9A-Za-z.]{6,24}", code) or when != expected:
            raise IngestError("货币网估值的债券代码或日期对不上")
        duration = _decimal(item.get("mdfdDrtn"))
        dirty = _decimal(item.get("vfullPrice"))
        if duration is None or dirty is None:
            continue
        row = {
            "bond_code": code,
            "bond_name": str(item.get("bondName") or ""),
            "value_date": when,
            "source": "中国货币网",
        }
        for field, raw_name in CFETS_FIELDS.items():
            number = _decimal(item.get(raw_name))
            if number is not None:
                row[field] = _num(number)
        # One day's list can repeat a bond. Keep the first row that has a
        # duration and a dirty price so the partition still completes.
        identity = (row["bond_code"], row["value_date"])
        if identity not in kept:
            kept.add(identity)
            rows.append(row)
    return rows


def _clip(rows: list[dict], field: str, start: date, end: date) -> list[dict]:
    return [row for row in rows if _in_span(str(row.get(field) or ""), start, end)]


def _get(client, dataset_id, url, cancelled, label: str):
    response = client._send(dataset_id, "GET", url, cancelled=cancelled)
    if response.status_code == 404:
        return None
    _require(response, label)
    return response


def _links(page: _Page, keywords: tuple[str, ...], title_re: str) -> list[tuple[str, str]]:
    found = []
    seen = set()
    pattern = re.compile(title_re)
    for href, title in page.links:
        if not all(word in title for word in keywords) or not pattern.search(title):
            continue
        if href not in seen:
            seen.add(href)
            found.append((href, title))
    return found


def _discover(client, dataset_id, discovery: str, keywords, title_re, cancelled, label: str) -> list[str]:
    urls = []
    seen = set()
    root = discovery if discovery.endswith("/") else discovery.rsplit("/", 1)[0] + "/"
    for index in range(40):
        url = discovery if index == 0 else urljoin(root, f"index_{index}.html")
        response = _get(client, dataset_id, url, cancelled, label)
        if response is None:
            if index == 0:
                raise RequestError(f"{label} 列表不存在", stop_dataset=True)
            break
        matched = _links(parse_html(_text_response(response)), keywords, title_re)
        if index and not matched:
            break
        for href, _title in matched:
            absolute = urljoin(url, href)
            host = urlsplit(absolute).hostname or ""
            if absolute not in seen and host.endswith("gov.cn"):
                seen.add(absolute)
                urls.append(absolute)
        if len(urls) > 240:
            raise IngestError(f"{label} 的往期稿超过单次上限")
    return urls


def _release_rows(parser, raw: str) -> list[dict]:
    try:
        return parser(raw)
    except IngestError:
        raise
    except (ValueError, TypeError, ArithmeticError) as exc:
        raise IngestError("官方发布稿无法解析") from exc


def query_batch(client, dataset_id, api_name, profile, params, cancelled):
    """Return rows for a next-batch dataset, or None when another module owns it."""
    from .official_market import query_market
    from .official_remaining import query_remaining
    remaining = query_remaining(client, dataset_id, api_name, profile, params, cancelled)
    if remaining is not None:
        return remaining
    market = query_market(client, dataset_id, api_name, profile, params, cancelled)
    if market is not None:
        return market
    if api_name == "fred_us_series":
        return _fred_rows(client, dataset_id, profile, params, cancelled)
    if api_name not in BATCH_DATASET_IDS:
        return None
    start, end = _span(params)
    if api_name == "eia_weekly_petroleum":
        rows = []
        for series_id in EIA_WEEKLY:
            url = f"https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s={series_id}&f=W"
            response = _get(client, dataset_id, url, cancelled, "EIA")
            if response is None:
                raise RequestError(f"EIA 周度页面不存在（{series_id}）", stop_dataset=True)
            rows.extend(parse_eia_weekly(_text_response(response), series_id))
        return _clip(rows, "obs_date", start, end)
    if api_name == "eia_monthly_supply":
        crude = _get(client, dataset_id, "https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s=MCRFPUS2&f=M", cancelled, "EIA")
        if crude is None:
            raise RequestError("EIA 月度产量页面不存在", stop_dataset=True)
        tight = _get(client, dataset_id, "https://www.eia.gov/outlooks/steo/xls/Fig42.xlsx", cancelled, "EIA")
        if tight is None:
            raise RequestError("EIA 致密油工作簿不存在", stop_dataset=True)
        rows = parse_crude_monthly(_text_response(crude)) + parse_tight_oil(tight.content)
        return _clip(rows, "obs_date", start, end)
    if api_name == "us_tic_ltn":
        response = _get(client, dataset_id, "https://ticdata.treasury.gov/Publish/slt_table1.txt", cancelled, "TIC")
        if response is None:
            raise RequestError("TIC 文件不存在", stop_dataset=True)
        return _clip(parse_tic(_text_response(response)), "obs_date", start, end)
    if api_name == "cftc_comex_gold":
        rows = []
        for offset in range(0, 20000, 5000):
            response = client._send(dataset_id, "GET", CFTC_URL, cancelled=cancelled, params={
                "$where": f"cftc_contract_market_code='{CFTC_GOLD}'",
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
            rows.extend(parse_cot(payload))
            if not isinstance(payload, list) or len(payload) < 5000:
                break
        return _clip(_unique(rows, ("report_date",)), "report_date", start, end)
    if api_name == "cn_cfets_valuation":
        return _cfets(client, dataset_id, start, end, cancelled)
    if api_name == "cn_rmb_credit":
        return _credit(client, dataset_id, start, end, cancelled)
    if api_name == "cn_bop_bpm6":
        return _bop(client, dataset_id, start, end, cancelled)
    spec = {
        "cn_retail": ("https://www.stats.gov.cn/sj/zxfb/", ("社会消费品零售总额",), r"^20\d{2}年.*社会消费品零售", parse_retail, "period_end"),
        "cn_fai": ("https://www.stats.gov.cn/sj/zxfb/", ("固定资产投资",), r"^20\d{2}年.*固定资产投资", parse_fai, "period_end"),
        "cn_goods_trade": ("https://www.stats.gov.cn/sj/zxfb/", ("经济",), r"^(?:前[一二三四]季度|[一二三四]季度|\d{1,2}月份|20\d{2}年)(?:国民)?经济", parse_trade, "period_end"),
        "cn_dev_inv": ("https://www.stats.gov.cn/sj/zxfb/", ("房地产市场",), r"^20\d{2}年.*房地产市场", parse_dev_inv, "period_end"),
        "cn_budget_exp": ("https://gks.mof.gov.cn/tongjishuju/", ("财政收支情况",), r"^20\d{2}年", parse_budget, "period_end"),
    }[api_name]
    return _articles(client, dataset_id, start, end, cancelled, *spec)


def _articles(client, dataset_id, start, end, cancelled, discovery, keywords, title_re, parser, field):
    rows = []
    for url in _discover(client, dataset_id, discovery, keywords, title_re, cancelled, dataset_id):
        response = _get(client, dataset_id, url, cancelled, dataset_id)
        if response is None:
            raise RequestError("官方发布稿不存在", stop_dataset=True)
        parsed = _release_rows(parser, _text_response(response))
        rows.extend(row for row in parsed if _in_span(row[field], start, end))
    return _unique(rows, ("indicator_code", "period_end")) if rows else []


def _credit(client, dataset_id, start, end, cancelled):
    rows = []
    for year in range(start.year, end.year + 1):
        index = f"https://www.pbc.gov.cn/diaochatongjisi/116219/116319/{year}ntjsj/jrjgxdsztj/index.html"
        response = _get(client, dataset_id, index, cancelled, "央行")
        if response is None:
            continue
        body = _text_response(response)
        links = []
        for row_html in re.findall(r"<tr\b[^>]*>.*?</tr>", body, flags=re.I | re.S):
            label = _clean(re.sub(r"<[^>]+>", "", row_html))
            if not label.startswith("金融机构人民币信贷收支表") or "存款类金融机构人民币" in label:
                continue
            links.extend(urljoin(index, href) for href in re.findall(r'href=["\']([^"\']+\.pdf)["\']', row_html, flags=re.I))
        if len(links) != 1:
            if not links:
                continue
            raise IngestError(f"{year} 年金融机构人民币信贷收支表链接不唯一")
        pdf = _get(client, dataset_id, links[0], cancelled, "央行")
        if pdf is None:
            raise RequestError("央行信贷收支 PDF 不存在", stop_dataset=True)
        rows.extend(parse_credit_pdf(pdf.content))
    return _clip(_unique(rows, ("item_code", "period_end")) if rows else [], "period_end", start, end)


def _bop(client, dataset_id, start, end, cancelled):
    landing_url = "https://www.safe.gov.cn/safe/2019/0627/13519.html"
    landing = _get(client, dataset_id, landing_url, cancelled, "外汇局")
    if landing is None:
        raise RequestError("外汇局落地页不存在", stop_dataset=True)
    page = parse_html(_text_response(landing))
    published = _published(page)
    links = [urljoin(landing_url, href) for href, _title in page.links if href.lower().split("?")[0].endswith(".xlsx")]
    if len(links) != 1:
        raise IngestError("外汇局落地页上的工作簿链接不唯一")
    workbook = _get(client, dataset_id, links[0], cancelled, "外汇局")
    if workbook is None:
        raise RequestError("外汇局工作簿不存在", stop_dataset=True)
    return _clip(parse_bop(workbook.content, published), "period_end", start, end)


def _cfets(client, dataset_id, start, end, cancelled):
    rows = []
    found = 0
    cursor = end
    while cursor >= start and found < 10 and (end - cursor).days <= 20:
        if cursor.weekday() >= 5:
            cursor -= timedelta(days=1)
            continue
        params = {"lang": "CN", "showDate": cursor.isoformat(), "bondCcy": "01", "pageSize": 1000}
        count_url = CFETS_BASE + "ClsBndValCount?" + urlencode(params)
        counted = client._send(dataset_id, "POST", count_url, cancelled=cancelled, content=b"", headers={
            "Referer": "https://www.chinamoney.org.cn/",
        })
        _require(counted, "货币网")
        try:
            total = int((counted.json().get("data") or {}).get("total"))
        except (ValueError, TypeError) as exc:
            raise RequestError("货币网估值计数不是 JSON", retryable=True, stop_dataset=True) from exc
        if total <= 0:
            cursor -= timedelta(days=1)
            continue
        page_url = CFETS_BASE + "ClsBndVal?" + urlencode({**params, "pageNum": 1})
        page = client._send(dataset_id, "POST", page_url, cancelled=cancelled, content=b"", headers={
            "Referer": "https://www.chinamoney.org.cn/",
        })
        _require(page, "货币网")
        try:
            payload = page.json()
        except ValueError as exc:
            raise RequestError("货币网估值不是 JSON", retryable=True, stop_dataset=True) from exc
        if str((payload.get("head") or {}).get("rep_code") or "200") != "200":
            raise IngestError("货币网估值接口拒绝该日期")
        rows.extend(parse_cfets(payload, cursor.isoformat()))
        found += 1
        cursor -= timedelta(days=1)
    return _unique(rows, ("bond_code", "value_date")) if rows else []


def _fred_rows(client, dataset_id, profile, params, cancelled):
    series_id = str(params.get("series_id") or "")
    spec = FRED_NEXT.get(series_id)
    if spec is None:
        raise IngestError(f"未配置的 FRED 序列 {series_id}")
    start, end = _span(params)
    points, source = client._fred_points(dataset_id, series_id, profile.get("history_start") or "1919-01-01", cancelled)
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
