"""Fund team tenures, fees and peer curves. The router verifies the unique fund_basic role."""

from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal, DecimalException
from hashlib import sha256
from io import BytesIO
import json
import re

from .ingest import SHANGHAI, IngestError, SourceRows, _check_cancelled
from .official_next import _Page, _require
from .official_sources import _num, _today


F10 = "https://fundf10.eastmoney.com/"
INDEX = "https://api.fund.eastmoney.com/f10/JJGG"
SNAPSHOTS = {
    "fund_manager_tenure": F10 + "jjjl_{}.html",
    "fund_fee_tier": F10 + "jjfl_{}.html",
    "fund_peer_return": "https://fund.eastmoney.com/pingzhongdata/{}.js",
}
DATASET_IDS = (*SNAPSHOTS, "fund_fee_change")
NUMBER = r"[0-9]+(?:\.[0-9]+)?"
MISSING = {"", "-", "--", "---", "—"}
FEE_ACTION = r"(?:调低|调整|降低)"
FEE_CHANGE_TITLE = re.compile(rf"{FEE_ACTION}.{{0,20}}费率|费率.{{0,20}}{FEE_ACTION}")


def _get(client, dataset_id, url, cancelled, *, limit=8_000_000, **kwargs):
    response = client._send(dataset_id, "GET", url, cancelled=cancelled, follow_redirects=False, **kwargs)
    # A missing pingzhongdata file may have a permanent redirect to the error page.
    # Never follow it or use another share class as a substitute.
    if (dataset_id == "fund_peer_return" and response.status_code == 301
            and response.headers.get("location") == "https://fund.eastmoney.com/notfound.html"):
        return None
    if response.status_code == 404 and url != INDEX:
        raise IngestError("该基金页面或公告原件不存在（HTTP 404）")
    _require(response, "东方财富基金")
    if not 0 < len(response.content) <= limit:
        raise IngestError("东方财富基金响应为空或超出大小限制")
    return response.content


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise IngestError("基金日期格式不明")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise IngestError("基金日期无效") from None


def _publish_day(value):
    if isinstance(value, str) and re.match(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T]", value):
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            raise IngestError("公告时间无效") from None
        return stamp.astimezone(SHANGHAI).date() if stamp.tzinfo else stamp.date()
    return _day(value)


def _compact(text):
    return "".join(text.split())


class _FundPage(_Page):
    """Keep header/table boundaries in addition to the common plain-text cells."""

    def __init__(self, document, code, *, profile=False):
        super().__init__()
        self.profile = profile
        self.sections = [("", [])]
        self.empty_sections = set()
        self.in_notice = False
        self.heading = None
        self.table_start = None
        self.tip_depth = 0
        self.feed(document)
        self.close()
        if re.findall(r"\(([0-9]{6})\)", "".join(self.title)) != [code]:
            raise IngestError("基金页面标题代码与请求不符或不唯一")
        if self.table_start is not None or self.heading is not None:
            raise IngestError("基金页面表格不完整")

    def handle_starttag(self, tag, attrs):
        # F10 profiles omit </td> before the next <th> in these two rows only.
        # Do not repair ambiguous cells in the legal name or fee tables.
        if (self.profile and self.table_start is not None and tag == "th" and self._in_cell
                and len(self._row) == 1 and self._row[0][1] in {"基金代码", "净资产规模"}):
            super().handle_endtag("td")
        if tag == "label" and self.table_start is None:
            self.in_notice = "tbnull" in (dict(attrs).get("class") or "").split()
        if self.heading is not None and tag == "div":
            attributes = dict(attrs)
            if self.tip_depth or (attributes.get("id") == "gzpmTips"
                                  and "FLTip" in (attributes.get("class") or "").split()):
                self.tip_depth += 1
        if self.table_start is not None and ((tag == "tr" and self._in_row)
                                             or (tag in {"td", "th"} and self._in_cell)):
            raise IngestError("基金页面表格行或单元格未闭合")
        super().handle_starttag(tag, attrs)
        if tag == "h4":
            self.heading = []
        elif tag == "table":
            if self.table_start is not None:
                raise IngestError("基金页面出现嵌套表格，无法核验列结构")
            self.table_start = len(self.rows)

    def handle_data(self, data):
        super().handle_data(data)
        if self.heading is not None and not self._skip and not self.tip_depth:
            self.heading.append(data)
        if self.in_notice and not self._skip and _compact(data).rstrip("!！") == "暂无数据":
            self.empty_sections.add(len(self.sections) - 1)

    def handle_endtag(self, tag):
        if tag == "label":
            self.in_notice = False
        if self.tip_depth:
            if tag == "h4":
                raise IngestError("基金费率标题提示未闭合")
            if tag == "div":
                self.tip_depth -= 1
        # An ETF operating-cost table can close its last row with </tbody>.
        if (tag == "tbody" and self._in_row and not self._in_cell and self.sections[-1][0] == "运作费用"):
            super().handle_endtag("tr")
        if self.table_start is not None and ((tag == "table" and self._in_row)
                                             or (tag == "tr" and self._in_cell)):
            raise IngestError("基金页面表格行或单元格未闭合")
        super().handle_endtag(tag)
        if tag == "h4" and self.heading is not None:
            self.sections.append((_compact("".join(self.heading)), []))
            self.heading = None
        elif tag == "table" and self.table_start is not None:
            table = [[cell for _, cell in row] for row in self.rows[self.table_start:]]
            self.sections[-1][1].append(table)
            self.table_start = None


def _percentage(value):
    text = str(value).strip()
    if not re.fullmatch(rf"[+-]?{NUMBER}%?", text):
        raise IngestError("基金收益率不是有效百分数")
    return Decimal(text.removesuffix("%"))


def _tenures(page, today):
    tables = [table for _, tables in page.sections for table in tables if table and len(table[0]) == 5
              and table[0][:4] == ["起始期", "截止期", "基金经理", "任职期间"]
              and table[0][4].startswith("任职回报")]
    if len(tables) != 1:
        raise IngestError("未找到唯一的经理团队任期表")
    rows = []
    starts = set()
    for cells in tables[0][1:]:
        if len(cells) != 5 or cells[2] in MISSING:
            raise IngestError("经理团队任期行不完整")
        begin = _day(cells[0])
        end = None if cells[1] == "至今" else _day(cells[1])
        if begin in starts or not begin <= (end or today) <= today:
            raise IngestError("经理团队起始日重复或任期无效")
        starts.add(begin)
        rows.append({
            "begin_date": begin.isoformat(), "end_date": end.isoformat() if end else None,
            "manager_team": cells[2], "tenure_text": cells[3], "is_incumbent": int(end is None),
            "return_pct": None if cells[4] in MISSING else _num(_percentage(cells[4])),
        })
    if sum(row["is_incumbent"] for row in rows) != 1:
        raise IngestError("经理团队任期表须明确且仅有一个在任团队")
    return rows


BOUND = re.compile(rf"(大于等于|小于等于|大于|小于)({NUMBER})(万元|元|天|日|个月|月|年)")


def _criterion(text, index):
    """Only structure explicit, same-unit Chinese bounds. Keep other descriptions verbatim."""
    prefix = f"criterion{index}"
    result = {prefix: text}
    value = _compact(text).replace("，", ",")
    parts = [BOUND.fullmatch(part) for part in value.split(",")]
    if not all(parts):
        return result
    synonyms = {"日": "天", "个月": "月"}
    units = {synonyms.get(part[3], part[3]) for part in parts}
    if len(units) != 1:
        raise IngestError("费率阶梯的同一条件混用单位")
    result[prefix + "_unit"] = units.pop()
    for part in parts:
        key = prefix + ("_min" if part[1].startswith("大") else "_max")
        if key in result:
            raise IngestError("费率阶梯重复边界")
        result[key] = part[2]
        result[key + "_inclusive"] = int("等于" in part[1])
    if len(parts) == 2:
        low, high = (Decimal(result[prefix + suffix]) for suffix in ("_min", "_max"))
        if low > high or (low == high and not all("等于" in part[1] for part in parts)):
            raise IngestError("费率阶梯区间无效")
    return result


def _original_fee(text, category, label):
    value = _compact(text)
    if value in {"不收取", "不收取" + category[:2] + "费"}:
        return "0", "%"
    # A channel offer may follow the original in the same cell. Never fall back to it.
    if "原费率" in label:
        value = re.split(r"[|｜]", value, maxsplit=1)[0]
    rate = re.fullmatch(rf"(?:每笔)?({NUMBER})(%|元)", value)
    if not rate or (rate[2] == "%" and Decimal(rate[1]) > 100):
        raise IngestError("无法核验原费率或单位")
    return rate[1], rate[2]


def _tiers(page):
    rows = []
    seen = set()
    missing = []
    for index, (category, tables) in enumerate(page.sections):
        category = category.replace("(", "（").replace(")", "）")
        if not re.fullmatch(r"(?:申购|认购|赎回)费率(?:（[前后]端）)?", category):
            if (re.search(r"(?:申购|认购|赎回).*费", category)
                    or any(_compact(cell).startswith(("原费率", "费率", "申购费率", "认购费率", "赎回费率"))
                           for table in tables if table for cell in table[0])):
                raise IngestError("申认赎费率标题格式不明")
            continue
        if not tables and index in page.empty_sections:
            missing.append(category)
            continue
        if len(tables) != 1 or len(tables[0]) < 2:
            raise IngestError("费率阶梯表缺失或不唯一")
        header, *body = tables[0]
        labels = [_compact(cell) for cell in header]
        rates = [i for i, label in enumerate(labels)
                 if label.startswith("原费率") or label in {"费率", category, category[:2] + "费率"}]
        if len(rates) != 1 or rates[0] > 2 or any(
                "优惠" not in label and "折扣" not in label for label in labels[rates[0] + 1:]):
            raise IngestError("无法确认费率表的原费率列或条件列")
        column = rates[0]
        if any("优惠" in label or "折扣" in label for label in labels[:column]):
            raise IngestError("费率表条件列混入渠道折扣")
        for cells in body:
            if len(cells) != len(header):
                raise IngestError("费率阶梯行与表头不符")
            key = (category, *cells[:column])
            if key in seen:
                raise IngestError("同费别同条件出现重复费率阶梯")
            seen.add(key)
            fee, unit = _original_fee(cells[column], category, labels[column])
            row = {"fee_type": category, "fee_value": fee, "fee_unit": unit}
            for i, text in enumerate(cells[:column], 1):
                row.update(_criterion(text, i))
                row[f"criterion{i}_label"] = header[i - 1]
            rows.append(row)
    if missing:
        return SourceRows(pending="、".join(missing) + "暂无数据，整组费率待复核")
    if not rows:
        raise IngestError("没有明确的申认赎费率阶梯或免收费披露")
    return rows


def _script_value(document, name):
    matches = list(re.finditer(r"\bvar\s+" + name + r"\s*=\s*", document))
    if len(matches) != 1:
        raise IngestError(f"同类曲线变量 {name} 缺失或不唯一")
    text = document[matches[0].end():]
    try:
        value, end = json.JSONDecoder(parse_float=Decimal).raw_decode(text)
    except (ValueError, RecursionError, DecimalException):
        raise IngestError("同类曲线变量不是有效 JSON") from None
    if not text[end:].lstrip().startswith(";"):
        raise IngestError("同类曲线变量不是独立的 JSON 常量")
    return value


def _curve(curve, today):
    points = curve.get("data") if isinstance(curve, dict) else None
    if not isinstance(points, list) or not points:
        raise IngestError("同类或基金曲线缺失")
    values = {}
    for point in points:
        if (not isinstance(point, list) or len(point) != 2 or type(point[0]) is not int
                or not 10**11 <= point[0] < 10**13):
            raise IngestError("同类曲线需要毫秒时间戳和累计收益")
        day = datetime.fromtimestamp(point[0] // 1000, SHANGHAI).date()
        value = _percentage(point[1])
        if day in values or day > today or value <= -100:
            raise IngestError("同类曲线日期重复、超前或归一化值无效")
        values[day] = value + 100
    return values


def _peer_returns(document, code, today):
    if _script_value(document, "fS_code") != code:
        raise IngestError("同类曲线基金代码不符")
    name = _script_value(document, "fS_name")
    curves = _script_value(document, "Data_grandTotal")
    if (not isinstance(curves, list) or not all(isinstance(curve, dict) for curve in curves)
            or [i for i, curve in enumerate(curves) if curve.get("name") == "同类平均"] != [1]):
        raise IngestError("无法确认同类平均曲线")
    if (not isinstance(name, str) or name.strip() in MISSING
            or [i for i, curve in enumerate(curves) if curve.get("name") == name] != [0]):
        raise IngestError("首条曲线与该基金名称不符或不唯一")
    fund, peer = (_curve(curve, today) for curve in curves[:2])
    end = max(fund)
    if end != max(peer):
        raise IngestError("同类与基金曲线截止日不一致")
    common = fund.keys() & peer.keys()
    windows = {"1w": end - timedelta(days=7), "ytd": end.replace(month=1, day=1)}
    for name, months in (("1m", 1), ("3m", 3), ("6m", 6), ("1y", 12), ("3y", 36), ("5y", 60)):
        year, m = divmod(end.year * 12 + end.month - 1 - months, 12)
        windows[name] = date(year, m + 1, min(end.day, monthrange(year, m + 1)[1]))
    rows = []
    for name, cutoff in windows.items():
        base = max((d for d in common if d <= cutoff), default=None)
        if base is None or (cutoff - base).days > 7:
            continue
        row = {"period": name, "base_date": base.isoformat(), "end_date": end.isoformat()}
        for field, series in (("fund_return_pct", fund), ("peer_return_pct", peer)):
            value = (series[end] / series[base] - 1) * 100
            row[field] = _num(value.quantize(Decimal("0.0000000001")))
        rows.append(row)
    if not rows:
        raise IngestError("两条曲线没有共同覆盖的收益区间")
    return rows


def _announcements(client, code, start, end, cancelled):
    seen = set()
    total = None
    candidates = []
    for page in range(1, 21):
        raw = _get(client, "fund_fee_change", INDEX, cancelled,
                   params={"fundcode": code, "pageIndex": page, "pageSize": 500, "type": 0},
                   headers={"Referer": F10 + f"jjgg_{code}.html"})
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            raise IngestError("费率公告索引不是有效 JSON") from None
        if (not isinstance(body, dict) or type(body.get("ErrCode")) is not int or body["ErrCode"] != 0
                or type(body.get("PageIndex")) is not int or body["PageIndex"] != page
                or type(body.get("TotalCount")) is not int or not 0 <= body["TotalCount"] <= 10_000
                or not isinstance(body.get("Data"), list) or len(body["Data"]) > 500):
            raise IngestError("费率公告索引分页或总数无效")
        if total is not None and total != body["TotalCount"]:
            raise IngestError("费率公告总数在翻页时变化")
        total = body["TotalCount"]
        for item in body["Data"]:
            if (not isinstance(item, dict) or item.get("FUNDCODE") != code
                    or not isinstance(item.get("TITLE"), str) or not item["TITLE"].strip()
                    or not isinstance(item.get("ID"), str) or not item["ID"] or item["ID"] in seen):
                raise IngestError("费率公告基金身份不符、标题缺失或编号异常")
            seen.add(item["ID"])
            day = _publish_day(item.get("PUBLISHDATE"))
            if start <= day <= end and FEE_CHANGE_TITLE.search(_compact(item["TITLE"])):
                if not re.fullmatch(r"AN[0-9]{18}", item["ID"]) or len(candidates) >= 50:
                    raise IngestError("费率公告编号格式不符或候选超过 50 份")
                candidates.append((item["ID"], day))
        if len(seen) == total:
            return candidates
        if not body["Data"] or len(seen) > total:
            break
    raise IngestError("费率公告索引未收齐")


def _pdf_pages(raw, cancelled):
    from pypdf import PdfReader

    if not raw.startswith(b"%PDF-") or len(raw) < 1000:
        raise IngestError("费率变更原件不是完整 PDF")
    try:
        reader = PdfReader(BytesIO(raw))
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 100:
            raise IngestError("费率变更原件加密或页数异常")
        pages = []
        for page in reader.pages:
            _check_cancelled(cancelled)
            text = page.extract_text(extraction_mode="layout")
            if not text.strip():
                raise IngestError("费率变更原件含无法提取文字的页面")
            pages.append(text)
        return pages
    except IngestError:
        raise
    except Exception as exc:
        raise IngestError("无法解析费率变更 PDF") from exc


def _amendment(pages, legal_name, published):
    """Accept only an explicit old/new header and one complete, single-line six-cell row."""
    dates = set(re.findall(r"自(20[0-9]{2})年([0-9]{1,2})月([0-9]{1,2})日起", _compact("".join(pages))))
    if len(dates) != 1:
        raise IngestError("费率变更缺少唯一明确执行日")
    try:
        execute = date(*map(int, dates.pop()))
    except ValueError:
        raise IngestError("费率变更执行日无效") from None
    if execute < published:
        raise IngestError("费率变更执行日早于公告日")
    matches = []
    header = re.compile(r"序号基金(?:全称|名称)调整前调整后管理费率托管费率管理费率托管费率")
    for page in pages:
        lines = page.splitlines()
        for i, line in enumerate(lines):
            cells = line.split()
            if len(cells) < 6 or not cells[0].isdecimal() or "".join(cells[1:-4]) != legal_name:
                continue
            preceding = _compact("".join(lines[:i]))
            if (not header.match(preceding[preceding.rfind("序号"):])
                    or not all(re.fullmatch(NUMBER + "%", value) for value in cells[-4:])):
                raise IngestError("无法确认调整前后管理费、托管费的顺序或单位")
            matches.append([Decimal(value[:-1]) for value in cells[-4:]])
    if len(matches) != 1 or max(matches[0]) > 100:
        raise IngestError("公告中基金全称未唯一匹配或年费率无效")
    old_m, old_c, new_m, new_c = matches[0]
    return [{"execute_date": execute.isoformat(), "fee_type": label,
             "old_rate_pct": _num(old), "new_rate_pct": _num(new)}
            for label, old, new in (("管理费率", old_m, new_m), ("托管费率", old_c, new_c))]


def _changes(client, ts_code, params, cancelled):
    code = ts_code[:6]
    start, end = _day(params.get("start_date")), _day(params.get("end_date"))
    if start > end:
        raise IngestError("费率变更公告窗口无效")
    candidates = _announcements(client, code, start, end, cancelled)
    if not candidates:
        return []
    raw = _get(client, "fund_fee_change", F10 + f"jbgk_{code}.html", cancelled)
    page = _FundPage(raw.decode("utf-8"), code, profile=True)
    for row in page.rows:
        if row[0][1] == "基金代码":
            entries = _compact(row[1][1]).split("、") if len(row) > 1 else []
            if (not all(re.fullmatch(r"[0-9]{6}(?:（(?:主代码|前端|后端)）)?", item) for item in entries)
                    or code not in [item[:6] for item in entries]):
                raise IngestError("基金概况代码栏不明确或与请求不符")
    names = [_compact(row[i + 1][1]) for row in page.rows for i, (_, text) in enumerate(row[:-1])
             if text == "基金全称"]
    if len(names) != 1 or names[0] in MISSING:
        raise IngestError("费率变更需要唯一基金全称")
    rows = []
    for ann_id, published in candidates:
        url = f"https://pdf.dfcfw.com/pdf/H2_{ann_id}_1.pdf"
        pdf = _get(client, "fund_fee_change", url, cancelled, limit=20_000_000)
        changes = _amendment(_pdf_pages(pdf, cancelled), names[0], published)
        digest = sha256(pdf).hexdigest()
        rows.extend({"ts_code": ts_code, "fund_name": names[0], "ann_id": ann_id,
                     "ann_date": published.isoformat(), "pdf_sha256": digest, **row} for row in changes)
    return rows


def query(client, profile, params, cancelled):
    dataset_id = profile["id"]
    ts_code = params.get("ts_code")
    if dataset_id not in DATASET_IDS:
        raise IngestError("不支持的基金人员、费用或同类数据集")
    if not isinstance(ts_code, str) or not re.fullmatch(r"[0-9]{6}\.(?:OF|SH|SZ)", ts_code):
        raise IngestError("需要单个完整基金代码")
    code = ts_code[:6]
    try:
        if dataset_id == "fund_fee_change":
            return _changes(client, ts_code, params, cancelled)
        raw = _get(client, dataset_id, SNAPSHOTS[dataset_id].format(code), cancelled)
        if raw is None:
            return SourceRows(pending="东财同类收益曲线跳转至缺页提示（HTTP 301），待复核")
        document = raw.decode("utf-8")
        today = _today()
        if dataset_id == "fund_peer_return":
            rows = _peer_returns(document, code, today)
        else:
            page = _FundPage(document, code)
            rows = _tenures(page, today) if dataset_id == "fund_manager_tenure" else _tiers(page)
            if getattr(rows, "pending", None):
                return rows
    except (UnicodeError, DecimalException):
        raise IngestError("基金页面编码或数值无效") from None
    # Upserts do not delete vanished tiers. Keep complete daily versions, not a union of old/new rows.
    version = sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return [{"ts_code": ts_code, "observed_date": today.isoformat(), "snapshot_id": version,
             "seq": i, **row} for i, row in enumerate(rows, 1)]
