"""发行人定期报告。只读明确的报告、份额列和单位，不从名称猜代码或补缺项。"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import re
from threading import Condition
import unicodedata

from pypdf import PdfReader

from .ingest import SHANGHAI, IngestCancelled, IngestError, RequestError, SourceRows, _check_cancelled


INDEX = "https://api.fund.eastmoney.com/f10/JJGG"
PDF = "https://pdf.dfcfw.com/pdf/H2_{}_1.pdf"
PERIOD = re.compile(r"(20[0-9]{2})(?:年第([1-4一二三四])季度|(年年度|年度|年中期|年半年度|半年度))报告")
QUARTER_DIGITS = str.maketrans("一二三四", "1234")
CODE = re.compile(r"[0-9]{6}")
NUMBER = re.compile(r"-?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?")


def _compact(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


def _day(value):
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.strip())
            return stamp.astimezone(SHANGHAI).date() if stamp.tzinfo else stamp.date()
        except ValueError:
            pass
    raise IngestError("基金报告日期无效")


def _metadata(row, ts_code, published=None):
    title = row.get("TITLE")
    if not isinstance(title, str) or not title.strip():
        raise IngestError("报告索引缺标题")
    compact = _compact(title)
    if re.search(r"报告(?:\(|【|:|-)?摘要|提示性公告|关于.+报告.+公告", compact):
        return None
    periods = set()
    for year, quarter, longer in PERIOD.findall(compact):
        if quarter:
            kind = "Q" + quarter.translate(QUARTER_DIGITS)
        else:
            kind = "FY" if longer in {"年度", "年年度"} else "H1"
        periods.add((int(year), kind))
    if not periods:
        return None
    if len(periods) != 1:
        raise IngestError("报告标题不能唯一确定报告期")
    year, kind = periods.pop()
    month, day = {"Q1": (3, 31), "Q2": (6, 30), "Q3": (9, 30), "Q4": (12, 31),
                  "H1": (6, 30), "FY": (12, 31)}[kind]
    end = date(year, month, day)
    if published is None:
        published = _day(row.get("PUBLISHDATE"))
    if published < end:
        raise IngestError("公告日早于报告期末")
    return {
        "ts_code": ts_code, "ann_date": published.isoformat(), "end_date": end.isoformat(),
        "ann_id": row["ID"], "report_type": kind, "is_revision": int(bool(re.search(r"修订|更正|更新", compact))),
        "title": title.strip(), "pdf_url": PDF.format(row["ID"]),
    }


def _get(client, dataset, url, cancelled, **options):
    _check_cancelled(cancelled)
    response = client._send(dataset, "GET", url, cancelled=cancelled, follow_redirects=False, **options)
    if response.status_code != 200:
        raise RequestError(f"基金报告 HTTP {response.status_code}", retryable=response.status_code >= 500,
                           stop_dataset=response.status_code in {401, 429})
    return response


def _index(client, dataset, ts_code, start, end, cancelled):
    # 完整主档的六位唯一性由共享入口核验；在这里再次逐条校验来源回显。
    code = ts_code[:6]
    seen, reports, total = set(), [], None
    for page in range(1, 21):
        response = _get(client, dataset, INDEX, cancelled,
                        params={"fundcode": code, "pageIndex": page, "pageSize": 100, "type": 3},
                        headers={"Referer": f"https://fundf10.eastmoney.com/jjgg_{code}_3.html"})
        if len(response.content) > 8_000_000:
            raise IngestError("基金报告索引响应过大")
        try:
            payload = response.json()
        except ValueError:
            raise IngestError("基金报告索引不是 JSON") from None
        if (not isinstance(payload, dict) or type(payload.get("ErrCode")) is not int or payload["ErrCode"] != 0
                or type(payload.get("PageIndex")) is not int or payload["PageIndex"] != page
                or type(payload.get("TotalCount")) is not int or not 0 <= payload["TotalCount"] <= 2000
                or not isinstance(payload.get("Data"), list) or len(payload["Data"]) > 100):
            raise IngestError("基金报告索引分页协议异常")
        if total is None:
            total = payload["TotalCount"]
        if payload["TotalCount"] != total:
            raise IngestError("基金报告索引翻页时总数变化")
        for row in payload["Data"]:
            if not isinstance(row, dict) or row.get("FUNDCODE") != code:
                raise IngestError("基金报告索引代码不一致")
            identifier = row.get("ID")
            if not isinstance(identifier, str) or not re.fullmatch(r"AN[0-9]{18}", identifier) or identifier in seen:
                raise IngestError("基金报告索引公告编号异常或重复")
            seen.add(identifier)
            # 全部页都要核验代码、公告编号和公告日。旧公告的标题异常只影响它所属的窗口。
            published = _day(row.get("PUBLISHDATE"))
            if not start <= published <= end:
                continue
            report = _metadata(row, ts_code, published)
            if report:
                reports.append(report)
        if len(seen) == total:
            return sorted(reports, key=lambda item: (item["ann_date"], item["ann_id"]))
        if not payload["Data"] or len(seen) > total:
            break
    raise IngestError("基金报告索引分页不完整")


def _pdf_text(content, cancelled):
    if (not content.startswith(b"%PDF-") or b"%%EOF" not in content[-1024:]
            or not 1000 <= len(content) <= 20_000_000):
        raise IngestError("基金报告 PDF 格式或大小异常")
    pages, length = [], 0
    try:
        reader = PdfReader(BytesIO(content))
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 200:
            raise IngestError("基金报告加密或页数超限")
        for page in reader.pages:
            _check_cancelled(cancelled)
            text = page.extract_text(extraction_mode="layout", layout_mode_space_vertically=False)
            length += len(text)
            if length > 2_000_000:
                raise IngestError("基金报告文字过长")
            pages.append(text)
    except IngestError:
        raise
    except Exception as exc:
        # pypdf 的各种解码错误不携带 PDF 内容进入工作台日志。
        raise IngestError(f"无法解析基金报告 PDF（{type(exc).__name__}）") from None
    return pages


@dataclass(frozen=True)
class Report:
    lines: list[str]
    main: str
    classes: tuple[str, ...]
    names: tuple[str, ...]
    column: int


def _identify(pages, metadata):
    # 允许标题分行，但不让较短的原版标题命中同名“（更正版）”。
    title = _compact(metadata["title"])
    cover = [_compact(line) for line in pages[0].splitlines() if line.strip()]
    if not any("".join(cover[i:i + width]) == title for i in range(len(cover)) for width in range(1, 7)):
        raise IngestError("PDF 首页标题与公告不一致")
    lines = [" ".join(line.split()) for page in pages
             for line in unicodedata.normalize("NFKC", page).splitlines() if line.strip()]
    mains = set()
    has_class_heading = False
    classes = names = ()
    for line in lines:
        compact = _compact(line)
        match = re.fullmatch(r"基金(?:主代码|交易代码):?([0-9]{6})", compact)
        if match:
            mains.add(match[1])
        if compact.startswith(("下属分级基金的交易代码", "下属分级基金的基金代码")):
            if classes:
                raise IngestError("PDF 份额代码行重复")
            raw = re.sub(r"^下属分级基金的(?:交易|基金)代码:?\s*", "", line)
            classes = tuple(raw.split())
            if not classes or not all(map(CODE.fullmatch, classes)) or len(set(classes)) != len(classes):
                raise IngestError("PDF 份额代码不完整或重复")
        elif compact.startswith("下属分级基金的基金简称"):
            if names:
                raise IngestError("PDF 份额简称行重复")
            names = tuple(line.split()[1:])
        elif re.match(r"下属.*(?:交易代码|基金代码)", compact):
            # 不能在未读懂分级表时把主代码当成唯一份额。
            raise IngestError("PDF 分级份额格式无法核实")
        elif compact.startswith(("下属分级基金", "份额级别")):
            has_class_heading = True
    if len(mains) != 1 or (not classes and (names or has_class_heading)):
        raise IngestError("PDF 主代码或份额身份不明确")
    main, code = mains.pop(), metadata["ts_code"][:6]
    classes = classes or (main,)
    if code not in classes:
        raise IngestError("请求代码不属于 PDF 披露的份额")
    return Report(lines, main, classes, names, classes.index(code))


def _number(token, *, ratio=False, signed=False):
    raw = token.removesuffix("%") if ratio else token
    if len(raw) > 48 or not NUMBER.fullmatch(raw):
        raise IngestError("基金报告数字缺失或格式异常")
    value = Decimal(raw.replace(",", ""))
    if (not signed and value < 0) or (ratio and value > 100):
        raise IngestError("基金报告数值超出范围")
    return value


def _one(items, label):
    if len(items) != 1:
        raise IngestError(f"基金报告{label}缺失或重复")
    return items[0]


def _section(lines, title_pattern):
    """只读编号标题到下一同级或更高层标题，不让别的表串入，也不匹配带页码的目录。"""
    headings = []
    for i, line in enumerate(lines):
        match = re.fullmatch(r"(?:§\s*)?([0-9]{1,3}(?:\.[0-9]{1,3})*)\s+(.+)", line)
        if match and re.fullmatch(title_pattern, _compact(match[2])):
            headings.append((i, match[1]))
    start, number = _one(headings, "章节标题")
    for end in range(start + 1, len(lines)):
        match = re.match(r"^(§\s*)?([0-9]{1,3}(?:\.[0-9]{1,3})*)\s+[\u4e00-\u9fff]", lines[end])
        if not match or match[2].count(".") > number.count("."):
            continue
        # “1 权益投资 …”“9 合计 …”是表中序号，不是一级章号。
        if match[1] or "." in match[2] or ("." not in number and int(match[2]) == int(number) + 1):
            return lines[start:end]
    raise IngestError("基金报告章节终止边界缺失")


def _columns(report, lines, labels):
    values = {}
    first = None
    for i, line in enumerate(lines):
        label = re.sub(r"^[1-5][.、]\s*", "", line)
        for text, key in labels.items():
            if not _compact(label).startswith(text):
                continue
            tokens = label.split()
            n = len(report.classes)
            if key in values or _compact("".join(tokens[:-n])) != text:
                raise IngestError("基金报告财务或流量份额列数不一致或重复")
            if first is None:
                first = i
            values[key] = tokens[-n:][report.column]
            break
    if values.keys() != set(labels.values()):
        raise IngestError("基金报告财务或流量指标不完整")
    if len(report.classes) > 1:
        # 仅列数一致不能证明顺序；要求表头重复代码或相同的份额简称序列。
        headers = {report.classes}
        if len(report.names) == len(report.classes) == len(set(report.names)):
            headers.add(report.names)
        matching = []
        for line in lines[:first]:
            cells = tuple(line.split()[-len(report.classes):])
            if any(set(cells) == set(header) for header in headers):
                matching.append(cells in headers)
        if not matching or not all(matching):
            raise IngestError("基金报告份额列顺序无法核实")
    return values


def _quarter(report):
    lines = _section(report.lines, "主要财务指标")
    if not lines[0].startswith("3.1 ") or "单位:人民币元" not in _compact("".join(lines)):
        raise IngestError("季度主要财务指标章节或人民币元单位缺失")
    cells = _columns(report, lines, {
        "本期已实现收益": "realized_profit", "本期利润": "profit",
        "加权平均基金份额本期利润": "weighted_profit_per_share",
        "期末基金资产净值": "net_assets", "期末基金份额净值": "unit_nav",
    })
    values = {k: _number(v, signed=k not in {"net_assets", "unit_nav"}) for k, v in cells.items()}
    values["fair_value_change"] = values["profit"] - values["realized_profit"]
    return [values]


def _flow(report):
    lines = _section(report.lines, "开放式基金份额变动")
    if not any(_compact(line) in {"单位:份", "份额单位:份"} for line in lines):
        raise IngestError("开放式基金份额变动单位不是份")
    labels = {
        "报告期期初基金份额总额": "begin_share", "报告期期间基金总申购份额": "subscribe_share",
        "减:报告期期间基金总赎回份额": "redeem_share", "报告期期末基金份额总额": "end_share",
    }
    split = "报告期期间基金拆分变动份额"
    if any(_compact(line).startswith(split) for line in lines):
        labels[split] = "split_share"
    cells = _columns(report, lines, labels)
    values = {k: _number(v) for k, v in cells.items() if k != "split_share"}
    extra = cells.get("split_share")
    values["split_share"] = _number(extra, signed=True) if extra not in {None, "-", "—"} else None
    if (values["begin_share"] + values["subscribe_share"] - values["redeem_share"]
            + (values["split_share"] or 0) != values["end_share"]):
        raise IngestError("基金份额变动与期末份额不符")
    return [values]


def _relation(report):
    return [{"related_code": code, "relation_type": 10} for code in report.classes
            if code != report.classes[report.column]]


def _holder(report):
    if len(report.classes) != 1:
        raise IngestError("持有人结构暂只支持报告明示的单一份额")
    lines = _section(report.lines, r"期末基金份额持有人户数及持有人结构")
    header = _compact("".join(lines[1:8]))
    if (not re.search(r"单位:份(?!额)", header)
            or not re.search(r"持有人户数.*户均持有.*机构投资者.*个人投资者", header)):
        raise IngestError("基金持有人列身份或单位不明确")
    rows = [line.split() for line in lines if re.match(r"^[0-9][0-9,]*\s", line)]
    cells = _one(rows, "持有人行")
    if len(cells) != 6 or not re.fullmatch(r"[0-9,]+", cells[0]):
        raise IngestError("基金持有人列数或户数异常")
    values = {
        "holder_count": int(_number(cells[0])), "avg_share": _number(cells[1]),
        "inst_share": _number(cells[2]), "inst_ratio": _number(cells[3], ratio=True),
        "retail_share": _number(cells[4]), "retail_ratio": _number(cells[5], ratio=True),
        "staff_share": None, "staff_ratio": None,
    }
    if abs(values["inst_ratio"] + values["retail_ratio"] - 100) > Decimal("0.02"):
        raise IngestError("基金持有人占比不平")
    label = "基金管理人所有从业人员持有本基金"
    for line in report.lines:
        if _compact(line).startswith(label):
            parts = line.split()
            if values["staff_share"] is not None or "".join(parts[:-2]) != label:
                raise IngestError("基金从业人员持有份额行不明确")
            values.update(staff_share=_number(parts[-2]), staff_ratio=_number(parts[-1], ratio=True))
    return [values]


def _fof(report):
    if not any("基金投资明细" in _compact(line) for line in report.lines):
        return []
    lines = _section(report.lines, r"(?:报告)?期末按公允价值.{0,50}基金投资明细")
    header = _compact("".join(lines[1:8]))
    if not re.search(r"基金代码.*持有份额\(份\).*公允价值\((?:人民币)?元\).*净值比.*%", header):
        raise IngestError("FOF 持仓表头或单位无法核实")
    records, seen = [], set()
    for line in lines[1:]:
        if not re.match(r"^[0-9]+(?:\s|$)", line):
            continue
        parts = line.split()
        if (len(parts) not in (7, 8) or (len(parts) == 8 and parts[7] not in {"是", "否"})
                or parts[0] != str(len(records) + 1)
                or not CODE.fullmatch(parts[1]) or parts[1] in seen):
            raise IngestError("FOF 持仓代码、列数或序号异常")
        seen.add(parts[1])
        records.append({
            "rank": int(parts[0]), "holding_code": parts[1], "holding_shares": _number(parts[4]),
            "holding_value": _number(parts[5]), "holding_ratio": _number(parts[6], ratio=True),
            "section_title": lines[0],
        })
    if not records or sum(row["holding_ratio"] for row in records) > Decimal("100.2"):
        raise IngestError("FOF 基金投资明细缺行或比例异常")
    return records


def _asset_totals(report):
    """只取同一资产组合表的明示值；不把权益投资、市值合计或净资产当作总资产。"""
    if not any(_compact(line).endswith("期末基金资产组合情况") for line in report.lines):
        return None, None
    lines = _section(report.lines, "(?:报告)?期末基金资产组合情况")
    header = _compact("".join(lines[1:5]))
    if not ("基金总资产" in header and "金额" in header and "人民币元" in header):
        return None, None
    values = {}
    for line in lines:
        match = re.fullmatch(r"(?:[0-9]+\s+)?(其中\s*:\s*股票|股票|合\s*计)\s+(\S+)\s+(\S+)", line)
        if match:
            key = "gross" if _compact(match[1]) == "合计" else "stock"
            if key in values:
                raise IngestError("资产组合金额行重复")
            values[key] = _number(match[2])
            if key == "gross" and (_number(match[3], ratio=True) != 100 or values[key] <= 0):
                raise IngestError("基金资产组合总资产合计不明确")
    return values.get("gross"), values.get("stock")


def _stock(report):
    text = _compact("".join(report.lines))
    if re.search(r"本基金(?:本)?报告期末未持有股票(?:投资)?[。;]", text) and "所有股票投资明细" not in text:
        return []
    lines = _section(report.lines, r"(?:报告)?期末按公允价值.{0,35}所有股票投资明细")
    header = _compact("".join(lines[1:12]))
    if ("金额单位:人民币元" not in header
            or not re.search(r"(?:股票|证券)代码.*数量\(股\).*公允价值.*净值比.*%", header)):
        raise IngestError("所有股票明细表头或单位缺失")
    gross, total = _asset_totals(report)
    records, seen, strategies = [], set(), set()
    strategy, previous = "default", 0
    section_number = lines[0].split()[0]
    for line in lines[1:]:
        if match := re.match(re.escape(section_number) + r"\.[0-9]+\s+.*?(指数投资|积极投资)", line):
            strategy = "index" if match[1] == "指数投资" else "active"
            if strategy in strategies or (previous and not strategies) or (strategies and not previous):
                raise IngestError("全持股策略章节重复或重叠")
            strategies.add(strategy)
            previous = 0
            continue
        if not re.match(r"^[0-9]+(?:\s|$)", line):
            continue
        parts = line.split()
        stock = re.fullmatch(r"([0-9]{6})(?:\.(SH|SZ|BJ))?", parts[1]) if len(parts) >= 6 else None
        if (not stock or parts[0] != str(previous + 1) or (strategy, stock[1]) in seen
                or any(NUMBER.fullmatch(token) for token in parts[2:-3])):
            raise IngestError("全持股证券代码、列数或序号异常")
        previous += 1
        seen.add((strategy, stock[1]))
        records.append({
            "strategy": strategy, "rank": previous, "stock_code": stock[1], "stock_name": "".join(parts[2:-3]),
            "market": stock[2], "market_evidence": parts[1] if stock[2] else None,
            "shares": _number(parts[-3]), "market_value": _number(parts[-2]), "value_unit": "人民币元",
            "nav_ratio": _number(parts[-1], ratio=True), "gross_assets": gross, "stock_total": total,
            "section_title": lines[0],
        })
    if not previous or sum(row["nav_ratio"] for row in records) > Decimal("100.2"):
        raise IngestError("全持股明细缺失或占净值比例异常")
    if total is not None and (sum(row["market_value"] for row in records) != total or (gross and total > gross)):
        raise IngestError("全持股市值与报告股票投资总额不符")
    return [dict(row, is_complete=int(total is not None)) for row in records]


PARSERS = {
    "fund_report_quarter": _quarter, "fund_report_relation": _relation, "fund_report_flow": _flow,
    "fund_report_holder": _holder, "fund_report_fof": _fof, "fund_report_stock": _stock,
}
LONG_REPORTS = {"fund_report_holder", "fund_report_stock"}


class _ReportEntries:
    """同键只取一次。序列化后按大小淘汰，避免某张表后续写入时改到其他表的索引。"""

    def __init__(self, max_entries, max_bytes):
        self.max_entries, self.max_bytes = max_entries, max_bytes
        self.entries = OrderedDict()
        self.size = 0
        self.loading = set()
        self.changed = Condition()

    def read(self, key, load, cancelled, project=lambda value: value):
        while True:
            _check_cancelled(cancelled)
            with self.changed:
                cached = self.entries.get(key)
                if cached is not None:
                    self.entries.move_to_end(key)
                    break
                if key not in self.loading:
                    self.loading.add(key)
                    break
                self.changed.wait(timeout=0.1)
        if cached is not None:
            return project(json.loads(cached))
        try:
            value = load()
            result = project(value)
            _check_cancelled(cancelled)
            payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(errors="backslashreplace")
            if len(payload) <= self.max_bytes:
                with self.changed:
                    self.entries[key] = payload
                    self.size += len(payload)
                    while len(self.entries) > self.max_entries or self.size > self.max_bytes:
                        self.size -= len(self.entries.popitem(last=False)[1])
            return result
        finally:
            with self.changed:
                self.loading.remove(key)
                self.changed.notify_all()


class ReportCache:
    """仅由同一次采集的报告表共享。索引按完整代码和公告日窗口，PDF 按公告编号。"""

    def __init__(self, *, index_entries=50_000, index_bytes=32 << 20, pdf_bytes=64 << 20):
        self.index = _ReportEntries(index_entries, index_bytes)
        self.pdf = _ReportEntries(2_000, pdf_bytes)


def _document(client, dataset, metadata, cancelled, cache):
    def fetch():
        content = _get(client, dataset, metadata["pdf_url"], cancelled).content
        return _pdf_text(content, cancelled), sha256(content).hexdigest()

    def identify(document):
        # 多个份额可能用同一公告，只复用 PDF 提取的原文和摘要，每次重新验证标题与份额列。
        pages, digest = document
        return _identify(pages, metadata), digest

    if cache is None:
        return identify(fetch())
    return cache.pdf.read(metadata["ann_id"], fetch, cancelled, identify)


def query(client, profile, params, cancelled=None):
    """按北京时间公告日选窗，保留同一期的每个公告版本，不按公告 ID 猜修订顺序。"""
    dataset = profile["id"]
    if dataset != "fund_report_index" and dataset not in PARSERS:
        raise IngestError("未知基金报告数据集")
    code = params.get("ts_code")
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}\.(?:SH|SZ|OF)", code):
        raise IngestError("需提供完整的单个基金代码")
    start, end = _day(params.get("start_date")), _day(params.get("end_date"))
    if start > end:
        raise IngestError("基金报告窗口无效")
    cache = profile.get("_report_cache")

    def fetch():
        return _index(client, dataset, code, start, end, cancelled)

    reports = fetch() if cache is None else cache.index.read((code, start, end), fetch, cancelled)
    if dataset == "fund_report_index":
        return reports
    records, warnings = [], []
    for metadata in reports:
        if (dataset in LONG_REPORTS) != (metadata["report_type"] in {"H1", "FY"}):
            continue
        try:
            report, digest = _document(client, dataset, metadata, cancelled, cache)
            rows = PARSERS[dataset](report)
        except (IngestCancelled, RequestError):
            raise
        except IngestError as exc:
            raise IngestError(f"{metadata['ann_id']}：{exc}") from None
        if not rows:
            warnings.append(f"{metadata['ann_id']} 未见该项明细，不推断为零")
        common = {
            **metadata, "main_code": report.main, "class_codes": ",".join(report.classes),
            "shared_portfolio": int(len(report.classes) > 1), "pdf_sha256": digest,
        }
        records.extend({**common, **row} for row in rows)
    return SourceRows(records, warnings)
