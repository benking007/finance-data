"""Cross-sectional coverage from bounded reads of dates and instrument codes."""

from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import select

from .business_query import indexed_date_filter
from .business_tables import business_tables
from .ingest import _check_cancelled
from .storage import normalize_date


CODE_COMPLETE_TABLES = {
    "daily": "stock_basic", "daily_basic": "stock_basic",
    "adj_factor": "stock_basic", "fund_daily": "fund_basic",
}
# The reporting period is not a publication deadline. This is an observed
# universe for comparison, never a list of codes to forcibly backfill.
STAGGERED_TABLES = {
    "fund_nav": 15, "income": 120, "balancesheet": 120, "cashflow": 120,
    "fina_indicator": 120, "fund_portfolio": 120,
}
COMPLETE_RATIO_DAILY = 0.98
MISSING_CODE_SAMPLE = 20


def staggered(dataset_id):
    return dataset_id in STAGGERED_TABLES


def code_checked(dataset_id):
    return dataset_id in CODE_COMPLETE_TABLES or staggered(dataset_id)


def _iso(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(normalize_date(value))
    except ValueError:
        return None


def _by_day(store, dataset_id, first, last, cancelled):
    """Use the source date index. Normalize once per raw date, not once per row."""
    table = business_tables[dataset_id]
    stamp = table.c[table.info["date_field"]]
    code = table.c[table.info["code_field"]]
    query = select(stamp, code).where(indexed_date_filter(
        table, table.info, first.isoformat(), last.isoformat()))
    if dataset_id == "suspend_d":
        query = query.where(table.c.suspend_type == "S",
                            table.c.suspend_timing.is_(None) | (table.c.suspend_timing == ""))
    if dataset_id == "fund_portfolio":
        query = query.distinct()  # one row per holding, many rows per fund
    days, codes, values = {}, {}, defaultdict(set)
    with store._read_connection() as conn:
        with conn.execution_options(yield_per=4096).execute(query) as rows:
            for i, (raw, value) in enumerate(rows):
                if i % 4096 == 0:
                    _check_cancelled(cancelled)
                if raw not in days:
                    days[raw] = _iso(raw)
                day = days[raw]
                if value and day and first <= day <= last:
                    values[day].add(codes.setdefault(value, value))
    return values


def _roster(store, dataset_id):
    """Keep delisted instruments for historical dates within their listing."""
    name = CODE_COMPLETE_TABLES[dataset_id]
    fund = name == "fund_basic"
    fields = ["ts_code", "list_date", "delist_date", "status" if fund else "list_status"]
    if fund:
        fields.append("market")
    roster = {}
    for row in store.scan_rows(name, fields):
        code = row["ts_code"]
        if not code:
            continue
        if fund:
            if row["market"] != "E" or not code.endswith((".SH", ".SZ")) or row["status"] == "I":
                continue
        elif code.startswith(("900", "200")) or row["list_status"] in ("G", "UN"):
            # B shares and unlisted codes do not belong in the A-share cross section.
            continue
        end = _iso(row["delist_date"])
        if not end and (row["status"] if fund else row["list_status"]) in ("D", "P"):
            continue
        roster[code] = (_iso(row["list_date"]), end)
    return roster


class CoverageWindow:
    """Load each table once for a whole inspection, including its lookback."""

    def __init__(self, store, dataset_id, first, last, cancelled=None):
        self.dataset_id = dataset_id
        self.lookback = STAGGERED_TABLES.get(dataset_id, 10)
        self.roster = _roster(store, dataset_id) if dataset_id in CODE_COMPLETE_TABLES else {}
        since = first if self.roster else first - timedelta(days=self.lookback)
        self.days = _by_day(store, dataset_id, since, last, cancelled)
        self.suspended = (_by_day(store, "suspend_d", first, last, cancelled)
                          if CODE_COMPLETE_TABLES.get(dataset_id) == "stock_basic" else {})

    def expected(self, day):
        if self.roster:
            wanted = {code for code, (start, end) in self.roster.items()
                      if (not start or start <= day) and (not end or day < end)}
        else:
            first = day - timedelta(days=self.lookback)
            if staggered(self.dataset_id):
                wanted = set().union(*(codes for stamp, codes in self.days.items() if first <= stamp <= day))
            else:
                previous = max((stamp for stamp in self.days if first <= stamp < day), default=None)
                wanted = self.days.get(previous, set())
        return wanted.difference(self.suspended.get(day, ()))

    def snapshot(self, day):
        return _snapshot(day, self.expected(day), self.days.get(day, set()))


def _snapshot(day, wanted, present):
    missing = wanted - present
    covered = len(wanted) - len(missing)
    return {
        "date": day.isoformat(), "expected": len(wanted), "present": len(present),
        "covered": covered, "missing": len(missing),
        "coverage_ratio": covered / len(wanted) if wanted else None,
        "missing_codes": sorted(missing)[:MISSING_CODE_SAMPLE],
        "complete": bool(wanted) and not missing,
    }


def expected_codes(store, dataset_id, as_of, *, lookback_days=None):
    day = _iso(as_of)
    if not day:
        return []
    window = CoverageWindow(store, dataset_id, day - timedelta(days=lookback_days or 0), day)
    if lookback_days:
        window.lookback = lookback_days
    return sorted(window.expected(day))


def day_coverage(store, dataset_id, day, expected=None):
    day = _iso(day)
    if expected is None:
        return CoverageWindow(store, dataset_id, day, day).snapshot(day)
    return _snapshot(day, set(expected), set(store.instrument_values(dataset_id, event_date=day)))


def _meets_threshold(dataset_id, snapshot):
    if staggered(dataset_id):
        return snapshot["complete"]
    return bool(snapshot["expected"]) and snapshot["coverage_ratio"] >= COMPLETE_RATIO_DAILY


def table_coverage(store, dataset_id, *, today=None, window_days=30, stats=None):
    """The latest day's status is independent of any previous complete date."""
    if stats is None:
        stats = store.dataset_count_summaries(dataset_id).get(dataset_id, {})
        if not stats.get("max_date"):
            stats = store.dataset_date_coverage(dataset_id)
    latest = _iso(stats.get("max_date"))
    result = {
        "max_date": latest.isoformat() if latest else None,
        "coverage_basis": "code" if code_checked(dataset_id) else "table",
        "staggered": staggered(dataset_id),
    }
    if not code_checked(dataset_id) or latest is None:
        result.update(complete_date=result["max_date"], coverage_ratio=None,
                      expected_codes=None, covered_codes=None, updated=bool(latest))
        return result
    # Include at least the previous reporting period on quarterly tables.
    floor = latest - timedelta(days=max(window_days, STAGGERED_TABLES.get(dataset_id, 0)))
    window = CoverageWindow(store, dataset_id, floor, latest)
    on_max = window.snapshot(latest)
    updated = _meets_threshold(dataset_id, on_max)
    complete = latest if updated else None
    if not updated:
        for day in sorted(window.days, reverse=True):
            if floor <= day < latest and _meets_threshold(dataset_id, window.snapshot(day)):
                complete = day
                break
    result.update(complete_date=complete.isoformat() if complete else None,
                  coverage_ratio=on_max["coverage_ratio"], expected_codes=on_max["expected"],
                  covered_codes=on_max["covered"], missing_codes=on_max["missing"],
                  updated=updated, coverage_on_max_date=on_max)
    return result


def series_as_of(catalog_row, code=None):
    if not catalog_row:
        return None
    if catalog_row.get("staggered") or catalog_row.get("coverage_basis") == "code":
        return (catalog_row.get("code_max_dates") or {}).get(code) or catalog_row.get("complete_date")
    return catalog_row.get("max_date")
