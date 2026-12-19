"""Coverage for tables whose instruments are not updated at the same time.

A table-level max_date only means at least one instrument reached that day.
``fund_nav`` is the usual example: funds disclose on different clocks, so
completeness, freshness, the public catalog and dashboard refresh must look
at codes or a coverage ratio.
"""

from datetime import date, datetime, timedelta


def normalize_date(value):
    if value in (None, ""):
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text[:10]


# Daily bars that land as a same-session cross-section still need a code check,
# but their "updated" date can stay on the table max once the roster is covered.
CODE_COMPLETE_TABLES = {
    "daily": "stock_basic",
    "daily_basic": "stock_basic",
    "adj_factor": "stock_basic",
    "fund_daily": "fund_basic",
}

# Instruments disclose independently. Table max_date is not "the table is updated".
STAGGERED_TABLES = {
    "fund_nav": {"roster": "fund_basic", "lookback_days": 15, "complete_ratio": 1.0},
    "income": {"roster": "stock_basic", "lookback_days": 120, "complete_ratio": 1.0},
    "balancesheet": {"roster": "stock_basic", "lookback_days": 120, "complete_ratio": 1.0},
    "cashflow": {"roster": "stock_basic", "lookback_days": 120, "complete_ratio": 1.0},
    "fina_indicator": {"roster": "stock_basic", "lookback_days": 120, "complete_ratio": 1.0},
    "fund_portfolio": {"roster": "fund_basic", "lookback_days": 120, "complete_ratio": 1.0},
}

COMPLETE_RATIO_DAILY = 0.98
MISSING_CODE_SAMPLE = 20


def staggered(dataset_id):
    return dataset_id in STAGGERED_TABLES


def code_checked(dataset_id):
    return dataset_id in CODE_COMPLETE_TABLES or dataset_id in STAGGERED_TABLES


def _iso(value):
    try:
        return date.fromisoformat(normalize_date(value))
    except (TypeError, ValueError):
        return None


def _roster_codes(store, dataset_id):
    settings = STAGGERED_TABLES.get(dataset_id) or {}
    roster = settings.get("roster") or CODE_COMPLETE_TABLES.get(dataset_id)
    if not roster:
        return []
    try:
        return store.instrument_values(roster)
    except Exception:
        return []


def expected_codes(store, dataset_id, as_of, *, lookback_days=None):
    """Codes that should be judged for ``as_of``.

    Staggered tables use instruments that disclosed in the lookback window,
    falling back to the current roster. Daily bars use the current roster,
    falling back to codes present on the previous stored day.
    """
    as_of = as_of if isinstance(as_of, date) else _iso(as_of)
    if as_of is None:
        return []
    if dataset_id in STAGGERED_TABLES:
        window = lookback_days or STAGGERED_TABLES[dataset_id]["lookback_days"]
        start = as_of - timedelta(days=window)
        recent = store.instrument_values(dataset_id, event_date=None)
        # Prefer codes that actually appeared recently; a full roster includes
        # funds that do not publish a NAV every calendar day.
        appeared = set()
        day = start
        while day <= as_of:
            appeared.update(store.instrument_values(dataset_id, event_date=day))
            day += timedelta(days=1)
        if appeared:
            return sorted(appeared)
        return _roster_codes(store, dataset_id) or recent
    roster = _roster_codes(store, dataset_id)
    if roster:
        return roster
    previous = as_of - timedelta(days=1)
    for _ in range(10):
        codes = store.instrument_values(dataset_id, event_date=previous)
        if codes:
            return codes
        previous -= timedelta(days=1)
    return store.instrument_values(dataset_id)


def day_coverage(store, dataset_id, day, expected=None):
    day = day if isinstance(day, date) else _iso(day)
    expected = list(expected if expected is not None else expected_codes(store, dataset_id, day))
    present = set(store.instrument_values(dataset_id, event_date=day))
    wanted = set(expected)
    missing = sorted(wanted - present)
    covered = len(wanted) - len(missing)
    ratio = (covered / len(wanted)) if wanted else (1.0 if present else 0.0)
    return {
        "date": day.isoformat() if day else None,
        "expected": len(wanted),
        "present": len(present),
        "covered": covered,
        "missing": len(missing),
        "coverage_ratio": round(ratio, 4),
        "missing_codes": missing[:MISSING_CODE_SAMPLE],
        "complete": bool(wanted) and not missing,
    }


def table_coverage(store, dataset_id, *, today=None, window_days=30):
    """Catalog and freshness summary. ``max_date`` stays the latest stored day."""
    today = today or date.today()
    stats_max = None
    try:
        summary = store.dataset_count_summaries(dataset_id).get(dataset_id, {})
        stats_max = _iso(summary.get("max_date"))
    except Exception:
        stats_max = None
    if stats_max is None:
        try:
            stats_max = _iso(store.dataset_date_coverage(dataset_id).get("max_date"))
        except Exception:
            stats_max = None
    result = {
        "max_date": stats_max.isoformat() if stats_max else None,
        "coverage_basis": "code" if code_checked(dataset_id) else "table",
        "staggered": staggered(dataset_id),
    }
    if not code_checked(dataset_id) or stats_max is None:
        result.update(complete_date=result["max_date"], coverage_ratio=None,
                      expected_codes=None, covered_codes=None, updated=bool(stats_max))
        return result
    expected = expected_codes(store, dataset_id, stats_max)
    on_max = day_coverage(store, dataset_id, stats_max, expected)
    complete = None
    day = stats_max
    floor = stats_max - timedelta(days=window_days)
    threshold = (STAGGERED_TABLES[dataset_id]["complete_ratio"]
                 if dataset_id in STAGGERED_TABLES else COMPLETE_RATIO_DAILY)
    while day >= floor:
        snapshot = day_coverage(store, dataset_id, day, expected_codes(store, dataset_id, day))
        if snapshot["expected"] and snapshot["coverage_ratio"] >= threshold:
            complete = day
            break
        day -= timedelta(days=1)
    updated = bool(complete) and (not staggered(dataset_id) or complete == stats_max or on_max["complete"])
    if staggered(dataset_id):
        updated = bool(on_max["complete"])
    result.update(
        complete_date=complete.isoformat() if complete else None,
        coverage_ratio=on_max["coverage_ratio"],
        expected_codes=on_max["expected"],
        covered_codes=on_max["covered"],
        missing_codes=on_max["missing"],
        updated=updated,
        coverage_on_max_date=on_max,
    )
    return result


def series_as_of(catalog_row, code=None):
    """Date a consumer should treat as 'updated' for this catalog row."""
    if not catalog_row:
        return None
    if catalog_row.get("staggered") or catalog_row.get("coverage_basis") == "code":
        if code and catalog_row.get("code_max_dates"):
            return catalog_row["code_max_dates"].get(code) or catalog_row.get("complete_date")
        return catalog_row.get("complete_date") or catalog_row.get("max_date")
    return catalog_row.get("max_date")
