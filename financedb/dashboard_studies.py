"""Optional dashboard studies. Dated reference observations are served separately."""

from bisect import bisect_left, bisect_right, insort
from datetime import date, datetime
from math import isfinite

from . import dashboard_feeds as feeds
from .dashboard_calendars import read_calendars
from .dashboard_metal_drivers import reserve_tonnes
from .dashboard_data import SeriesSpec, _number
from .dashboard_study_exports import read_export

TOPICS = ("fedscope", "reserves", "crowding", "dividend")
# Keep extended reads separate: a restricted column must not break a previously available card.
FRED = {"CPIAUCSL": ("cpi", "美国 CPI 同比", "yoy"),
        "CPILFESL": ("coreCpi", "美国核心 CPI 同比", "yoy"),
        "WALCL": ("balance", "美联储总资产（月末）", "month_end")}
SPECS = (
    SeriesSpec("study:turnover", "a_turnover_concentration", None, "trade_date,total_amount"),
    SeriesSpec("study:target", "nyfed_reference_rate", None,
               "effective_date,rate_code,target_rate_from,target_rate_to", code="EFFR",
               keep=lambda row: row.get("rate_code") == "EFFR", date_field="effective_date", keep_months=36),
    SeriesSpec("study:fred", "fred_us_macro", None, "series_id,obs_date,value,transform",
               ident=("series_id",), keep=lambda row: row.get("series_id") in FRED,
               date_field="obs_date", keep_months=36, lookback_days=130),
    SeriesSpec("study:u6", "bls_u6", None, "series_id,obs_date,value",
               keep=lambda row: row.get("series_id") == "LNS13327709",
               date_field="obs_date", keep_months=36, lookback_days=130),
)
DATASETS = {spec.dataset for spec in SPECS + feeds.FEEDS}
INPUTS = DATASETS | {"index_daily", "gold_reserves", "us_tycr", "us_trycr", "trade_cal"}
CODE_REQUIRED = {feeds.GOLD, "nyfed_reference_rate", "bls_u6", "fred_us_macro", "index_daily", "trade_cal"}
WINDOW = 750


def _num(value):
    return None if isinstance(value, bool) else _number(value)


def _valid_day(day):
    try:
        return date.fromisoformat(day).weekday() < 5
    except (TypeError, ValueError):
        return False


def crowding(share, amounts, closes, calendar):
    """Align by observation date and never interpolate through a known missing session.

    Each rank uses its own trailing window, including that day. The horizontal reference
    is the 90th percentile of the latest such window, not a historical trading signal.
    """
    values = {day: x for day, x in share if x is not None and isfinite(x) and 0 < x <= 100
              and _valid_day(day) and calendar.get(day) not in (False, "0")}
    if not values:
        return {}
    first, last = min(values), max(values)
    expected = {d for d, opened in calendar.items() if opened in (True, "1") and first <= d <= last}
    for observations in (closes, amounts):
        expected.update(d for d, v in observations.items() if v and v > 0 and first <= d <= last
                        and calendar.get(d) not in (False, "0"))
    ordered, rows = [], []
    for day in sorted(set(values) | {d for d in expected if _valid_day(d)}):
        x = values.get(day)
        if len(rows) >= WINDOW:
            old = rows[-WINDOW][1]
            if old is not None:
                ordered.pop(bisect_left(ordered, old))
        if x is not None:
            insort(ordered, x)
        rank = None
        if len(ordered) == WINDOW:
            rank = round(100 * bisect_right(ordered, x) / WINDOW, 1)
        amount, close = amounts.get(day), closes.get(day)
        rows.append([day, x, rank, amount if amount and amount > 0 else None, close if close and close > 0 else None])
    threshold = None
    if len(ordered) == WINDOW:
        position = (WINDOW - 1) * .9
        i = int(position)
        threshold = round(ordered[i] + (ordered[i + 1] - ordered[i]) * (position - i), 4)
    return {"asOf": last, "rows": rows, "threshold": threshold, "window": WINDOW}


def readings(service, topic):
    def granted(dataset):
        return dataset in service.catalog and dataset not in service.study_denied and service._granted(dataset)

    def allowed(key, dataset):
        return service.cache.rows(key) if granted(dataset) else ()

    def points(key, dataset, field):
        return [[d, v] for d, row in allowed(key, dataset) if (v := _num(row.get(field))) is not None]

    if topic == "crowding":
        calendar = read_calendars(service.cache).get("SSE", {}) if granted("trade_cal") else {}
        return crowding(points("crowding", "a_turnover_concentration", "top_share"),
                        dict(points("study:turnover", "a_turnover_concentration", "total_amount")),
                        dict(points("close:sse", "index_daily", "close")), calendar)
    if topic == "reserves":
        history = points("metal:reserves", "gold_reserves", "gold_oz")
        result = {"drivers": [{"id": "reserves", "unit": "吨", "points": reserve_tonnes(history)}]}
        rows = allowed("study:" + feeds.GOLD, feeds.GOLD)
        if rows:
            from .dashboard_gold_reserves import build
            ranking = build([row for _, row in rows])
            if ranking:
                result["global"] = ranking
                result["synced"] = feeds.synced(service, feeds.GOLD)
                result["warning"] = service.cache.state("study:" + feeds.GOLD).get("error")
        return result
    if topic == "dividend":
        return read_export(topic, service.today())
    if topic != "fedscope":
        return {}

    observed = []

    def add(key, name, series, source, unit="%"):
        if series:
            observed.append({"id": key, "name": name, "points": series, "value": series[-1][1],
                             "unit": unit, "date": series[-1][0], "source": source})

    low, high = [], []
    for day, row in allowed("study:target", "nyfed_reference_rate"):
        a, b = _num(row.get("target_rate_from")), _num(row.get("target_rate_to"))
        if a is not None and b is not None and a <= b and row.get("rate_code") == "EFFR":
            low.append([day, a])
            high.append([day, b])
    add("targetLow", "联邦基金利率目标下限", low, "纽约联储")
    add("targetHigh", "联邦基金利率目标上限", high, "纽约联储")
    effr = points("metal:effr", "nyfed_reference_rate", "percent_rate")
    add("effr", "有效联邦基金利率", effr, "纽约联储")
    fred = list(allowed("study:fred", "fred_us_macro"))
    for code, (key, name, transform) in FRED.items():
        values = [[day, round(v / 100, 2) if key == "balance" else v]
                  for day, row in fred if row.get("series_id") == code and row.get("transform") == transform
                  and (v := _num(row.get("value"))) is not None]
        add(key, name, values, "FRED · 美联储" if key == "balance" else "FRED · 美国劳工统计局（季调）",
            "亿美元" if key == "balance" else "%")
    add("u6", "广义劳动力未充分利用率 U-6", points("study:u6", "bls_u6", "value"), "美国劳工统计局 · 季调")
    add("us2", "2 年期美债收益率", points("metal:nominal", "us_tycr", "y2"), "美国财政部")
    add("us10", "10 年期美债收益率", points("metal:nominal", "us_tycr", "y10"), "美国财政部")
    add("real10", "10 年期美债实际收益率", points("metal:real", "us_trycr", "y10"), "美国财政部")
    from .official_sources import NYFED_NOTICE
    market_day = datetime.fromtimestamp(service.clock(), feeds.NY).date()
    return {"observed": observed, "nyfedNotice": NYFED_NOTICE if effr or low else None,
            **read_export(topic, min(service.today(), market_day)),
            **feeds.fed_readings(allowed, service)}
