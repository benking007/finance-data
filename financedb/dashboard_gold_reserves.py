"""Monthly IMF gold rankings from the granted local data only."""

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import re

from .official_gold_reserves import MAX_TONNES, REPORTERS, SECTORS

# Coverage safeguards for a useful global view. Late reporters may join the
# leaderboard before enough peers have filed to calculate that month's net.
_MIN_REPORTERS = 60
_MIN_PAIRS = 45
_REQUIRED = frozenset({"USA", "DEU", "ITA", "FRA", "CHN", "RUS", "CHE", "IND", "JPN"})
_MAX_LAG = 5


def _label(index):
    year, month = divmod(index, 12)
    return f"{year:04d}-{month + 1:02d}"


def _delta(series, month):
    current, prior = series[month], series.get(month - 1)
    if prior and prior[1] == current[1]:
        return current[0] - prior[0]
    return None


def _bar(code, series):
    month = max(series)
    tonnes, source = series[month]
    diff = _delta(series, month)
    streak = 0
    if diff:
        for m in range(month, min(series), -1):
            change = _delta(series, m)
            if not change or (change > 0) != (diff > 0):
                break
            streak += 1
    return {"name": REPORTERS[code], "code": code, "tonnes": float(tonnes), "month": _label(month),
            "diff": float(diff) if diff is not None else None, "streak": streak, "source": source}


def build(rows):
    """Retain actual report months. Never estimate ounces from dollar or SDR values."""
    observations = defaultdict(dict)
    counts = defaultdict(int)
    for row in rows:
        code, source = row.get("country_code"), row.get("source")
        if code not in REPORTERS or source not in SECTORS or (row.get("sector") or "") != SECTORS[source]:
            continue
        period = re.fullmatch(r"(\d{4})-?(0[1-9]|1[0-2])(?:-01)?", str(row.get("month")))
        try:
            tonnes = Decimal(str(row.get("tonnes")))
        except InvalidOperation:
            continue
        if not period or not tonnes.is_finite() or not 0 < tonnes <= MAX_TONNES:
            continue
        index = int(period[1]) * 12 + int(period[2]) - 1
        value = (tonnes, source)
        if index in observations[code]:
            if observations[code][index] != value:
                return {}
            continue
        observations[code][index] = value
        counts[index] += 1
    if not counts:
        return {}

    cutoff = max(counts) - _MAX_LAG
    candidates = {code: series for code, series in observations.items() if max(series) >= cutoff}
    if not _REQUIRED.issubset(candidates) or len(candidates) < _MIN_REPORTERS:
        return {}
    for index in sorted(counts, reverse=True):
        if index < cutoff or counts[index] < _MIN_REPORTERS:
            continue
        changes = [_delta(series, index) for series in observations.values() if index in series]
        comparable = [change for change in changes if change is not None]
        if len(comparable) >= _MIN_PAIRS:
            break
    else:
        return {}

    bars = sorted((_bar(code, series) for code, series in candidates.items()),
                  key=lambda item: (-item["tonnes"], item["code"]))[:15]
    hist, breaks = {}, {}
    for bar in bars:
        code = bar["code"]
        series = candidates[code]
        hist[code] = [[_label(m), float(series[m][0])] for m in sorted(series)]
        # Retain the reference's two-element points. A switch in series is a
        # comparison boundary even when both calendar months were published.
        breaks[code] = [_label(m) for m in sorted(series) if m - 1 in series and _delta(series, m) is None]
    return {
        "latest_month": _label(index), "reported_net": float(sum(comparable)),
        "reporting_count": counts[index], "reported_count": len(comparable),
        "bars": bars, "hist": hist, "breaks": breaks,
    }
