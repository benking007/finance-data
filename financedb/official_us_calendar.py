"""US release dates in Eastern time. No estimates of missing release times."""
from __future__ import annotations

import hashlib
import html
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .ingest import SHANGHAI, DeadlineExceeded, RequestError, SourceRows, _check_cancelled


_NYFED = "https://www.newyorkfed.org/research/calendars/i-"
_BEA = "https://www.bea.gov/news/schedule"
_ICS = _BEA + "/ics/online-calendar-subscription.ics"
_FOMC = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
_ET = ZoneInfo("America/New_York")
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December")
_MONTH_NUMBER = {name[:3]: n for n, name in enumerate(_MONTHS, 1)}
_NY_URL = re.compile(re.escape(_NYFED) + "(" + "|".join(_MONTH_NUMBER).lower() + r")[0-9]{2}")


def is_event_url(url: str) -> bool:
    return isinstance(url, str) and (url in (_BEA, _FOMC) or bool(_NY_URL.fullmatch(url)))


def _row(source, url, key, day, name, category, *, clock="", period="", status="scheduled"):
    return {
        "event_id": f"{source.lower()}:{key}", "release_date": day.isoformat(),
        "release_time_et": clock, "event_name": name, "period": period, "category": category,
        "source": source, "source_url": url, "status": status,
    }


def _text(markup):
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", markup)).split())


# Keep a curated list. GDP, PCE and trade come directly from BEA, never twice.
_NY_EVENTS = {
    "Consumer Price Index": ("消费者价格指数（CPI）", "通胀"),
    "Producer Price Index (PPI)": ("生产者价格指数（PPI）", "通胀"),
    "Imports and Exports": ("进出口价格指数", "通胀"),
    "Survey of Consumer Expectations": ("纽约联储消费者预期调查", "通胀"),
    "Employment Situation": ("非农就业与失业率", "就业"),
    "Initial Claims": ("初请失业金人数", "就业"),
    "ADP National Employment Report": ("ADP 就业报告", "就业"),
    "JOLTS": ("职位空缺与劳动力流动调查（JOLTS）", "就业"),
    "Labor Market Tightness Index": ("劳动力市场紧张度指数", "就业"),
    "Advance Retail Sales": ("零售销售初值", "消费"),
    "Consumer Confidence": ("谘商会消费者信心指数", "消费"),
    "Michigan Consumer Survey (Preliminary)": ("密歇根大学消费者信心指数初值", "消费"),
    "Michigan Consumer Survey (Final)": ("密歇根大学消费者信心指数终值", "消费"),
    "Advance Durable Goods": ("耐用品订单初值", "增长"),
    "Manufacturing, Shipments, and Orders": ("制造业出货与订单", "增长"),
    "Industrial Production and Capacity Utilization": ("工业产出与产能利用率", "增长"),
    "Business Inventories": ("商业库存", "增长"),
    "Advance International Trade in Goods": ("商品贸易初值", "增长"),
    "Construction": ("建筑支出", "增长"),
    "ISM Manufacturing": ("ISM 制造业 PMI", "增长"),
    "ISM Non-Manufacturing": ("ISM 服务业 PMI", "增长"),
    "Empire State Manufacturing Survey": ("纽约联储制造业指数", "增长"),
    "Philadelphia Fed Manufacturing Survey": ("费城联储制造业指数", "增长"),
    "Richmond Fed Survey of Manufacturing Activity": ("里士满联储制造业指数", "增长"),
    "Dallas Fed Manufacturing Survey": ("达拉斯联储制造业指数", "增长"),
    "NAR Existing Home Sales": ("成屋销售", "房地产"),
    "NAR Pending Home Sales Index": ("成屋签约销售指数", "房地产"),
    "New Residential Sales": ("新屋销售", "房地产"),
    "New Residential Construction": ("新屋开工与营建许可", "房地产"),
}


def _nyfed(text, month, url):
    heading = f"{_MONTHS[month.month - 1]} {month.year}"
    if not re.search(r">\s*" + heading + r"\s*<", text):
        raise ValueError("月历标题与请求月份不符")
    rows = []
    for cell in re.findall(r"<td\b[^>]*>(.*?)</td>", text, re.I | re.S):
        if "ts-accordion-content" not in cell:
            continue
        day = month.replace(day=int(_text(cell).split()[0]))
        # A time belongs only to the preceding link in this day cell.
        for part in re.split(r"<a\b[^>]*>", cell, flags=re.I)[1:]:
            label, _, rest = part.partition("</a>")
            title = _text(label)
            if title not in _NY_EVENTS:
                continue
            clock = re.search(r"\(([0-2]?\d:[0-5]\d)\)", _text(rest))
            key = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
            rows.append(_row("NYFed", url, f"{key}:{day}", day, *_NY_EVENTS[title],
                             clock=datetime.strptime(clock[1], "%H:%M").strftime("%H:%M") if clock else ""))
    if not rows:
        raise ValueError("月历中未找到已支持的指标")
    return rows


def _bea_name(summary):
    if summary.startswith("Personal Income and Outlays"):
        return "个人收入与支出（含 PCE 物价指数）", "通胀"
    if summary.startswith("U.S. International Trade in Goods and Services"):
        return "商品与服务贸易差额", "增长"
    if summary.startswith(("Gross Domestic Product,", "GDP (")):
        for term, label in (("Advance Estimate", "初值"), ("Second Estimate", "修正值"),
                            ("Third Estimate", "第三次估计")):
            if term in summary:
                return f"GDP {label}", "增长"
        return "GDP", "增长"
    return None


def _bea_period(summary):
    quarter = re.search(r"([1-4])(?:st|nd|rd|th) Quarter(?: and Year)? (\d{4})", summary)
    if quarter:
        return f"{quarter[2]}-Q{quarter[1]}"
    month = re.search(r"(" + "|".join(_MONTHS) + r")(?: and Annual)? (\d{4})", summary)
    return f"{month[2]}-{_MONTH_NUMBER[month[1][:3]]:02d}" if month else ""


def _et_start(params, value):
    if re.fullmatch(r"\d{8}", value):
        return datetime.strptime(value, "%Y%m%d").date(), ""
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        zone = re.search(r';TZID="?([^";]+)', params)
        instant = instant.replace(tzinfo=ZoneInfo(zone[1]) if zone else _ET)
    eastern = instant.astimezone(_ET)
    return eastern.date(), eastern.strftime("%H:%M")


def _bea(text):
    # Unfold iCalendar lines before parsing. Resolve revisions before date filtering
    # so a rescheduled UID cannot resurrect an outdated date in another window.
    text = re.sub(r"\r?\n[ \t]", "", text)
    blocks = re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S)
    if "END:VCALENDAR" not in text or len(blocks) != text.count("BEGIN:VEVENT"):
        raise ValueError("BEA 日历不完整")
    revisions = {}
    for block in blocks:
        fields = {}
        for line in block.splitlines():
            params, _, value = line.partition(":")
            fields[params.split(";")[0]] = value.replace(r"\,", ",")
            if params.startswith("DTSTART"):
                fields["start_params"] = params
        uid = fields["UID"]
        revision = (int(fields.get("SEQUENCE", "0")), fields.get("DTSTAMP", ""))
        if not uid or (uid in revisions and revision == revisions[uid][0] and fields != revisions[uid][1]):
            raise ValueError("BEA 事件编号缺失或同一版本内容冲突")
        if uid not in revisions or revision > revisions[uid][0]:
            revisions[uid] = revision, fields

    rows = []
    for uid, (_, fields) in revisions.items():
        summary = fields["SUMMARY"]
        label = _bea_name(summary)
        if not label:
            continue
        day, clock = _et_start(fields["start_params"], fields["DTSTART"])
        status = "cancelled" if fields.get("STATUS") == "CANCELLED" else "scheduled"
        key = hashlib.sha256(uid.encode()).hexdigest()[:32]
        rows.append(_row("BEA", _BEA, key, day, *label, clock=clock,
                         period=_bea_period(summary), status=status))
    if not rows:
        raise ValueError("BEA 日历中未找到 GDP、PCE 或贸易数据")
    return rows


def _fomc(text):
    rows = []
    sections = re.split(r"(\d{4}) FOMC Meetings\s*</", text)
    for heading, section in zip(sections[1::2], sections[2::2]):
        for block in section.split("fomc-meeting__month")[1:]:
            months = _text(block.partition(">")[2].partition("</div>")[0]).split("/")
            dates = re.search(r"fomc-meeting__date[^>]*>(.*?)</div>", block, re.S)
            if not dates:
                raise ValueError("FOMC 会议日期缺失")
            days = _text(dates[1])
            if "notation vote" in days.lower():
                continue
            span = re.fullmatch(r"(\d{1,2})\s*[-–]\s*(\d{1,2})\*?", days)
            if not span:
                raise ValueError("未识别的 FOMC 会议日期")
            first = date(int(heading), _MONTH_NUMBER[months[0][:3]], int(span[1]))
            last = date(first.year, _MONTH_NUMBER[months[-1][:3]], int(span[2]))
            if "strategy meeting" in _text(block).lower():
                rows.append(_row("FOMC", _FOMC, f"strategy:{first}", first,
                                 "FOMC 货币政策策略会议开始（不议息）", "美联储"))
                continue
            rows.append(_row("FOMC", _FOMC, f"start:{first}", first, "FOMC 议息会议开始", "美联储"))
            rows.append(_row("FOMC", _FOMC, f"decision:{last}", last, "FOMC 利率决议", "美联储"))
            minutes = re.search(r"\(Released ([A-Za-z]+) (\d{1,2}), (\d{4})\)", block)
            if minutes:
                released = date(int(minutes[3]), _MONTH_NUMBER[minutes[1][:3]], int(minutes[2]))
                rows.append(_row("FOMC", _FOMC, f"minutes:{last}", released, "FOMC 会议纪要",
                                 "美联储", period=last.isoformat()))
    if not rows:
        raise ValueError("未找到 FOMC 会议日程")
    return rows


def fetch(client, dataset_id: str, start: date, end: date, cancelled=None) -> SourceRows:
    """Return only successful source snapshots. A missing month must not clear prior rows."""
    if dataset_id != "us_event_calendar" or start > end:
        raise RequestError("美国经济日历的数据集或采集日期范围无效")
    retrieved = datetime.now(SHANGHAI).date().isoformat()
    first, last = start.isoformat(), end.isoformat()
    warnings, rows = [], {}
    sources = [("BEA", _ICS, _bea, ()), ("FOMC", _FOMC, _fomc, ())]
    month = start.replace(day=1)
    while month <= end:
        url = f"{_NYFED}{_MONTHS[month.month - 1][:3].lower()}{month.year % 100:02d}"
        sources.append((f"NYFed {month:%Y-%m}", url, _nyfed, (month, url)))
        month = date(month.year + month.month // 12, month.month % 12 + 1, 1)
    for name, url, parse, args in sources:
        _check_cancelled(cancelled)
        try:
            response = client._send(dataset_id, "GET", url, cancelled=cancelled)
            if response.status_code != 200:
                raise ValueError(f"HTTP {response.status_code}")
            if not 0 < len(response.text) <= 3_500_000:
                raise ValueError("页面为空或过大")
            events = {}
            for event in parse(response.text, *args):
                key = event["event_id"]
                if key in events and events[key] != event:
                    raise ValueError("同一事件出现相互矛盾的日程")
                events[key] = event
        except DeadlineExceeded:
            raise
        except (RequestError, ValueError, KeyError, IndexError) as exc:
            warnings.append(f"{name} 日历未更新（{exc}）")
            continue
        for row in events.values():
            if first <= row["release_date"] <= last:
                rows[row["event_id"]] = dict(row, retrieved_on=retrieved)
    _check_cancelled(cancelled)
    if len(warnings) == len(sources):
        raise RequestError("；".join(warnings), retryable=True, stop_dataset=True)
    return SourceRows(sorted(rows.values(), key=lambda r: (
        r["release_date"], r["release_time_et"] or "24:00", r["event_id"]
    )), warnings)
