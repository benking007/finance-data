"""Per-table incremental defaults and calendar-aware Beijing schedule targets."""

from calendar import monthrange
from datetime import datetime, time, timedelta

from .catalog import retention_policy
from .ingest import SHANGHAI, SNAPSHOT_RELEASE_TIMES, incremental_release_times, presumed_closed, profile_for_mode


DEFAULT_POLL_TIME = time(21, 30)
PERIOD_CADENCES = {"week": "weekly", "month": "monthly"}
US_FINANCIAL_TABLES = {"us_income", "us_balancesheet", "us_cashflow", "us_fina_indicator"}
WEEKEND_RELEASE_TABLES = {"margin", "margin_detail"}
LOW_FREQUENCY_TRADE_DATE_TABLES = {"fut_inv_weekly", "index_weight"}
DAILY_REFERENCE_RATES = {"shibor", "shibor_quote", "hibor", "libor", "us_tycr", "us_trycr", "nyfed_reference_rate"}
# Beijing polling recommendations, not hard release gates. An operator may
# intentionally choose the previous day's window (e.g. SGE the next morning).
# NY Fed's prior-business-day EFFR follows SOFR by about an hour, at 09:00 ET.
DASHBOARD_POLL_TIMES = {
    "sge_daily": time(21, 30), "yc_cb": time(21, 45), "nyfed_reference_rate": time(22, 30),
    "us_tycr": time(8, 15), "us_trycr": time(8, 20),
    "fx_daily": time(8, 30), "usd_index_daily": time(9, 30),
}
DAY = timedelta(days=1)


def table_schedule_policy(profile):
    """Describe the ingestion kind, polling cadence, and reviewed release time."""
    profile = profile_for_mode(profile, "incremental")
    dataset_id = profile.get("id")
    request = profile["request"]
    retention = retention_policy(profile)
    same_day, next_day = incremental_release_times(profile)
    period = request.get("incremental_cadence")

    release = max(
        (point for point in (same_day, next_day, SNAPSHOT_RELEASE_TIMES.get(dataset_id)) if point is not None),
        default=None,
    )
    if period:
        # The ingest planner assigns the closed period only after this cutoff.
        period_cutoff = time.fromisoformat(request.get("incremental_release_time", "21:30"))
        release = max(release or period_cutoff, period_cutoff)
    elif request.get("incremental_include_today") and same_day is None and dataset_id not in DASHBOARD_POLL_TIMES:
        release = max(release or DEFAULT_POLL_TIME, DEFAULT_POLL_TIME)

    calendar_name = None
    exchange = None
    offset = 0
    if request.get("trading_days") and not period and dataset_id not in WEEKEND_RELEASE_TABLES:
        calendar_name = request.get("calendar_dataset") or "trade_cal"
        exchange = request.get("exchange") or ("SSE" if calendar_name == "trade_cal" else None)
        # Compare the calendar to the last date the incremental query can use.
        offset = int(next_day is not None or not request.get("incremental_include_today"))
    scheduled = PERIOD_CADENCES.get(period) or ("trading_day" if calendar_name else "daily")

    grouped_periods = set(request.get("dimensions", {}).get("freq", ())) & {"week", "month"}
    day_data = (
        not period and not grouped_periods and request.get("unit", "day") == "day"
        and dataset_id not in LOW_FREQUENCY_TRADE_DATE_TABLES
        and (request.get("trading_days") or profile.get("date_field") in {"trade_date", "nav_date"}
             or dataset_id in DAILY_REFERENCE_RATES)
    )
    kind = "current" if retention != "history" else "daily" if day_data else "history"
    default = DASHBOARD_POLL_TIMES.get(dataset_id, release or (
        time(7) if dataset_id in US_FINANCIAL_TABLES else DEFAULT_POLL_TIME))
    interval = request.get("incremental_interval_minutes")
    if interval is not None:
        if type(interval) is not int or not 15 <= interval <= 720 or 1440 % interval or scheduled != "daily":
            raise ValueError(f"{dataset_id} 的间隔须按整天等分且不短于 15 分钟")
        scheduled = "interval"
    return {
        **({"interval_minutes": interval} if interval else {}),
        "default_time": default.strftime("%H:%M"),
        "earliest_time": release.strftime("%H:%M") if release else None,
        "cadence": scheduled,
        "kind": kind,
        "retention": retention,
        "calendar": calendar_name,
        "exchange": exchange,
        "calendar_offset": offset,
    }


def table_target_key(target, plan):
    if plan.get("cadence") == "interval":
        return target.astimezone(SHANGHAI).replace(tzinfo=None).isoformat(timespec="minutes")
    return target.date().isoformat()


def table_schedule_target(now, clock, policy, *, next_run=False, session_open=None):
    """Return the next future schedule target, or the most recent due target.

    session_open(calendar, exchange, day) may report a known opening or closure.
    Unknown dates keep their normal polling slot, except unsynced weekends of
    the mainland calendar (ingest.presumed_closed).
    """
    local_now = now.astimezone(SHANGHAI)
    target_clock = time.fromisoformat(clock)
    if policy["cadence"] == "interval":
        anchor = datetime.combine(local_now.date(), target_clock, SHANGHAI)
        step = timedelta(minutes=policy["interval_minutes"])
        return anchor + ((local_now - anchor) // step + int(next_run)) * step
    direction = 1 if next_run else -1
    target_day = local_now.date()
    if (next_run and local_now.time() >= target_clock) or (not next_run and local_now.time() < target_clock):
        target_day += direction * DAY
    cadence = policy["cadence"]

    if cadence == "weekly":
        weekday = policy.get("weekday", 4)
        distance = (weekday - target_day.weekday()) * direction % 7
        target_day += timedelta(days=direction * distance)
    elif cadence == "monthly":
        month_end = target_day.replace(day=monthrange(target_day.year, target_day.month)[1])
        if not next_run and month_end > target_day:
            month_end = target_day.replace(day=1) - DAY
        target_day = month_end
    elif cadence == "trading_day" and session_open and policy.get("calendar"):
        market_offset = timedelta(days=policy["calendar_offset"])
        # A matching local calendar can span weekends or extended holidays.
        for _ in range(370):
            market_day = target_day - market_offset
            status = session_open(policy["calendar"], policy["exchange"], market_day)
            if status is None and presumed_closed(policy["calendar"], market_day):
                status = False
            if status is not False:
                break
            target_day += direction * DAY
        else:
            return None

    return datetime.combine(target_day, target_clock, SHANGHAI)
