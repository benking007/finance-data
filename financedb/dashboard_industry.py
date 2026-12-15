"""Industry readings share a valuation day, never a forward-filled price or a proxy multiple."""

from .dashboard_data import ANNUAL_DAYS, _number, months_before, pct_rank, window_label


WINDOWS = {"5y": 60, "10y": 120, "all": None}
DEFAULT_WINDOW = "10y"
METRICS = {
    "pe": ("pe_ttm_aggregate", "pe_ttm_valid_count"),
    "median": ("pe_median", "pe_count"),
    "pb": ("pb_aggregate", "pb_valid_count"),
}
METHOD = ("申万一级 · 按整体法 PE-TTM 历史分位排名。PE 与 PB 分别按有效样本汇总，"
          "中位数仅供对照。少于 244 个有效交易日不计算分位。")


def _count(row, key):
    value = _number(row.get(key))
    return int(value) if value is not None and value >= 0 and value.is_integer() else None


def _readings(history, current, day, field, count_field, floors):
    """The count is null on legacy rows, zero on recalculated rows with no valid constituents."""
    points = []
    pending_day = None
    for date, row in history:
        n = _count(row, count_field)
        if n is None:
            pending_day = date
            continue
        value = _number(row.get(field))
        if n and value is not None and value > 0:
            points.append((date, value))
    count = _count(current, count_field)
    latest = points[-1][1] if points and points[-1][0] == day else None
    for key, floor in floors.items():
        sample = [point for point in points if point[0] >= floor]
        if not current:
            reason = "当日缺数据"
        elif count is None:
            reason = "当日指标待重算"
        elif latest is None:
            reason = "当日无有效样本" if not count else "当日估值缺失"
        elif pending_day and pending_day >= floor:
            reason = "窗口内历史数据待重算"
        elif len(sample) < ANNUAL_DAYS:
            reason = f"有效交易日不足 {ANNUAL_DAYS} 天"
        else:
            reason = None
        yield key, {
            "value": round(latest, 2) if latest is not None else None,
            "pct": pct_rank([v for _, v in sample], latest) if not reason else None,
            "start": sample[0][0] if sample else None,
            "end": sample[-1][0] if sample else None,
            "days": len(sample), "count": count, "reason": reason,
            "window": window_label(sample, WINDOWS[key]),
        }


def industry_item(entry, day, rows):
    """Keep missing industries visible. Day and series are ISO and the cache is ordered by day."""
    history = [(date, row) for date, row in rows if date <= day]
    current = history[-1][1] if history and history[-1][0] == day else {}
    floors = {key: months_before(day, months) if months else "" for key, months in WINDOWS.items()}
    windows = {key: {} for key in WINDOWS}
    for metric, fields in METRICS.items():
        for key, reading in _readings(history, current, day, *fields, floors):
            windows[key][metric] = reading
    main = windows[DEFAULT_WINDOW]["pe"]
    return {"code": entry["code"], "name": entry["name"], "date": day,
            "constituents": _count(current, "n_constituents"), "count": _count(current, "n_members"),
            "pe": main["value"], "pct": main["pct"], "start": main["start"], "window": main["window"],
            "windows": windows}
