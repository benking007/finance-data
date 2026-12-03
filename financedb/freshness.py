"""Inspect the current target's business dates using verified local calendars."""

from datetime import date, time, timedelta

from .ingest import SNAPSHOT_STRATEGIES, CollectionRangeError, incremental_date_range, profile_for_mode
from .storage import normalize_date


DAY = timedelta(days=1)
MARKET_DAILY_TABLES = {
    "stock_basic_history", "daily", "daily_basic", "adj_factor", "stk_premarket", "stk_limit",
    "margin", "margin_detail", "moneyflow", "moneyflow_ths", "moneyflow_dc", "stk_factor",
    "stk_factor_pro", "stk_auction_o", "stk_auction_c", "factor_value",
    "fund_daily", "fund_adj", "etf_limit", "fund_factor_pro", "etf_share_size",
    "index_daily", "index_dailybasic", "sw_daily", "ci_daily", "idx_factor_pro",
    "daily_info", "sz_daily_info", "fut_daily", "fut_daily_adj", "fut_index_daily",
    "fut_settle", "ft_limit", "opt_daily", "cb_daily", "cb_factor_pro", "repo_daily",
    "hk_daily", "hk_daily_adj", "hk_adjfactor", "us_daily", "us_daily_adj", "us_adjfactor",
    "us_etf_daily",
}
CALENDAR_OVERRIDES = {
    "fut_daily": ("fut_trade_cal", None),
}
# Use the regular morning publication window plus time for batch completion.
NEXT_MORNING_PUBLICATION = {
    "etf_share_size": time(9),
    "margin": time(9, 15),
    "margin_detail": time(9, 15),
}


def _business_date(value):
    try:
        return date.fromisoformat(normalize_date(value))
    except ValueError:
        return None


def _calendar_for(dataset_id, request):
    calendar = request.get("calendar_dataset", "trade_cal")
    exchange = request.get("exchange") or ("SSE" if calendar == "trade_cal" else None)
    return CALENDAR_OVERRIDES.get(dataset_id, (calendar, exchange))


def _daily_result(store, profile, dataset_id, latest, now, calendar_cache):
    request = profile_for_mode(profile, "incremental")["request"]
    if request["strategy"] in SNAPSHOT_STRATEGIES:
        return "unknown", None, "快照表没有已配置的发布周期，业务日期无法判断快照是否过期。"
    if dataset_id not in MARKET_DAILY_TABLES or request.get("unit", "day") != "day":
        return "unknown", None, "尚无可核验的发布日历，可能按事件或低频更新。"
    if latest and latest > now.date():
        return "unknown", None, "当前库的最新业务日期晚于今天。"

    calendar, exchange = _calendar_for(dataset_id, request)
    try:
        _, cutoff = incremental_date_range(profile, now)
    except CollectionRangeError:
        return "unknown", None, "当前日期尚未进入表的可采集范围。"
    morning_release = time(6, 40) if calendar == "us_tradecal" else NEXT_MORNING_PUBLICATION.get(dataset_id)
    if morning_release:
        days = 2 if now.time() < morning_release else 1
        weekday = now.weekday()
        if dataset_id in {"margin", "margin_detail"} and (
            weekday >= 5 or (weekday == 0 and now.time() < morning_release)
        ):
            # Tushare publishes some Friday margin data on Monday morning.
            days = (weekday - 3) % 7  # Use Thursday as the latest possible date.
        cutoff = min(cutoff, now.date() - days * DAY)
    if latest and latest >= cutoff:
        return "fresh", cutoff, ""

    first = max(cutoff - timedelta(days=30), _business_date(profile.get("history_start")) or date.min)
    key = (calendar, exchange, first, cutoff)
    if key not in calendar_cache:
        sessions = store.calendar_sessions(first, cutoff, exchange=exchange, dataset_id=calendar)
        last_open = max((day for day, is_open in sessions.items() if is_open), default=None)
        calendar_cache[key] = sessions, last_open
    sessions, last_open = calendar_cache[key]
    if last_open and (latest is None or latest < last_open):
        reason = "最新业务日期早于本地日历已确认的交易日。" if latest else "当前库没有可用业务日期，已有应入库的交易日。"
        return "stale", last_open, reason
    if latest and last_open and all(latest + offset * DAY in sessions
                                    for offset in range(1, (cutoff - latest).days + 1)):
        return "fresh", last_open, ""
    return "unknown", None, "本地交易日历的近期覆盖不足，无法核验最新应入库日期。"


def inspect_freshness(store, profiles, now):
    """Classify already initialized and refreshable profiles without calling upstream."""
    summaries = store.dataset_count_summaries() if profiles else {}
    calendar_cache = {}
    stale_tables, unknown_tables = [], []
    fresh = 0
    for dataset_id, profile in profiles.items():
        latest = _business_date(summaries.get(dataset_id, {}).get("max_date"))
        if latest is None and dataset_id in MARKET_DAILY_TABLES:
            latest = _business_date(store.dataset_date_coverage(dataset_id)["max_date"])
        status, expected, reason = _daily_result(store, profile, dataset_id, latest, now, calendar_cache)
        if status == "fresh":
            fresh += 1
            continue
        row = {"dataset_id": dataset_id, "title": profile.get("title") or dataset_id,
               "category": profile.get("category") or "其他", "status": status, "reason": reason,
               "max_date": latest.isoformat() if latest else None,
               "expected_date": expected.isoformat() if expected else None}
        (stale_tables if status == "stale" else unknown_tables).append(row)
    return {"checked_at": now.isoformat(), "total": len(profiles), "checked": fresh + len(stale_tables),
            "fresh": fresh, "unknown": len(unknown_tables), "stale_tables": stale_tables,
            "unknown_tables": unknown_tables}
