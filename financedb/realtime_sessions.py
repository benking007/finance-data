"""Trading sessions for the realtime snapshot collector, in exchange local time."""

from datetime import date, datetime, time, timedelta
import re
from zoneinfo import ZoneInfo

from .storage import Store


SHANGHAI = ZoneInfo("Asia/Shanghai")
MAINLAND_DATASETS = (
    "rt_k", "rt_etf_k", "rt_idx_k", "rt_sw_k", "rt_cb_k", "rt_etf_sz_iopv",
    "rt_min", "rt_etf_min", "rt_idx_min",
)
MAINLAND_HOURS = ((time(9, 30), time(11, 30)), (time(13), time(15)))
HK_MORNING = (time(9, 30), time(12))
HK_AFTERNOON = (time(13), time(16))
COMMODITY_HOURS = ((time(9), time(10, 15)), (time(10, 30), time(11, 30)), (time(13, 30), time(15)))
BOND_FUTURES_AFTERNOON = (time(15), time(15, 15))

FUTURES_EXCHANGES = {"CFX": "CFFEX", "DCE": "DCE", "ZCE": "CZCE", "SHF": "SHFE", "INE": "INE"}
NIGHT_OPEN = time(21)
FUTURES_NIGHT_PRODUCTS = {
    "DCE": {time(23): frozenset("A B BZ C CS EB EG I J JM L M P PG PP RR V Y".split())},
    "ZCE": {time(23): frozenset("CF CY FG MA OI PF PL PR PX RM SA SH SO SR TA ZC".split())},
    "SHF": {
        time(23): frozenset("BR BU FU HC OP RB RU SP".split()),
        time(1): frozenset("AD AL AO CU NI PB SN SS ZN".split()),
        time(2, 30): frozenset({"AG", "AU"}),
    },
    "INE": {time(23): frozenset({"LU", "NR"}), time(1): frozenset({"BC"}), time(2, 30): frozenset({"SC"})},
}
BOND_FUTURES = frozenset({"T", "TF", "TL", "TS"})

# HKEX annual securities-market notices list the Lunar New Year's Eve half days.
HK_LUNAR_NEW_YEAR_EVES = frozenset({date(2025, 1, 28), date(2026, 2, 16), date(2027, 2, 5)})


def _local(now: datetime) -> datetime:
    return now.astimezone(SHANGHAI) if now.tzinfo else now.replace(tzinfo=SHANGHAI)


def _in_hours(clock: time, *hours: tuple[time, time]) -> bool:
    return any(start <= clock < end for start, end in hours)


def _in_night(clock: time, end: time) -> bool:
    if end < NIGHT_OPEN:
        return clock >= NIGHT_OPEN or clock < end
    return NIGHT_OPEN <= clock < end


def _night_dates(local: datetime) -> tuple[date, date] | None:
    clock = local.time()
    if not _in_night(clock, time(2, 30)):
        return None
    evening = local.date() if clock >= NIGHT_OPEN else local.date() - timedelta(days=1)
    if evening.weekday() >= 5:
        return None
    # A normal Friday night belongs to Monday. If the next normal weekday is
    # a holiday, the last trading evening before the holiday is closed.
    return evening, evening + timedelta(days=3 if evening.weekday() == 4 else 1)


def _hk_hours(day: date, clock: time) -> bool:
    half_day = (day.month, day.day) in {(12, 24), (12, 31)} or day in HK_LUNAR_NEW_YEAR_EVES
    return _in_hours(clock, HK_MORNING) or (not half_day and _in_hours(clock, HK_AFTERNOON))


def active_cash_dataset(dataset_id: str, now: datetime) -> bool:
    """Check quote hours within a date already verified by the market calendar."""
    local = _local(now)
    if local.weekday() >= 5:
        return False
    if dataset_id == "rt_hk_k":
        return _hk_hours(local.date(), local.time())
    return dataset_id in MAINLAND_DATASETS and _in_hours(local.time(), *MAINLAND_HOURS)


def mainland_trading_day(store: Store, day: date) -> bool | None:
    for exchange in ("SSE", "SZSE"):
        status = store.calendar_sessions(day, day, exchange=exchange).get(day)
        if status is not None:
            return status
    return None


def realtime_schedule(store: Store, now: datetime) -> tuple[dict[str, frozenset[str] | None], tuple[str, ...]]:
    """Return open scopes and any calendars needed to verify a potential session."""
    local = _local(now)
    day, clock = local.date(), local.time()
    scopes = {}
    missing = set()
    futures = set()

    if day.weekday() < 5:
        mainland_hours = _in_hours(clock, *MAINLAND_HOURS)
        commodity_hours = _in_hours(clock, *COMMODITY_HOURS)
        if mainland_hours or commodity_hours:
            mainland_open = mainland_trading_day(store, day)
            if mainland_open is None:
                missing.add("trade_cal")
            if mainland_open:
                if mainland_hours:
                    scopes.update(dict.fromkeys(MAINLAND_DATASETS))
                if commodity_hours:
                    # Tushare's futures calendar does not include GFEX.
                    futures.add("GFE")
        if _hk_hours(day, clock):
            hk_open = store.calendar_sessions(day, day, dataset_id="hk_tradecal").get(day)
            if hk_open is None:
                missing.add("hk_tradecal")
            elif hk_open:
                scopes["rt_hk_k"] = None
        financial_hours = mainland_hours or _in_hours(clock, BOND_FUTURES_AFTERNOON)
        for suffix, exchange in FUTURES_EXCHANGES.items():
            if not (financial_hours if suffix == "CFX" else commodity_hours):
                continue
            status = store.calendar_sessions(day, day, exchange=exchange, dataset_id="fut_trade_cal").get(day)
            if status is None:
                missing.add("fut_trade_cal")
            elif status:
                futures.add(suffix)

    night = _night_dates(local)
    if night:
        evening, session_day = night
        for suffix, products_by_end in FUTURES_NIGHT_PRODUCTS.items():
            if not any(_in_night(clock, end) for end in products_by_end):
                continue
            sessions = store.calendar_sessions(evening, session_day, exchange=FUTURES_EXCHANGES[suffix],
                                               dataset_id="fut_trade_cal")
            dates = (sessions.get(evening), sessions.get(session_day))
            if False in dates:
                continue
            if None in dates:
                missing.add("fut_trade_cal")
            else:
                futures.add(suffix)

    if futures:
        scopes["rt_fut_min"] = frozenset(futures)
    return scopes, tuple(sorted(missing))


def active_futures_code(code: str, now: datetime) -> bool:
    """Check a contract's hours after its exchange calendar has been checked."""
    local = _local(now)
    clock = local.time()
    contract, _, suffix = code.upper().rpartition(".")
    matched = re.match(r"([A-Z]+)\d", contract)
    if not matched:
        return False
    product = matched[1]
    if local.weekday() < 5:
        if suffix == "CFX":
            return _in_hours(clock, *MAINLAND_HOURS) or (
                product in BOND_FUTURES and _in_hours(clock, BOND_FUTURES_AFTERNOON)
            )
        if (suffix in FUTURES_EXCHANGES or suffix == "GFE") and _in_hours(clock, *COMMODITY_HOURS):
            return True
    return bool(_night_dates(local)) and any(
        product in products and _in_night(clock, end)
        for end, products in FUTURES_NIGHT_PRODUCTS.get(suffix, {}).items()
    )
