"""Pure daily coverage checks. Dates are source-market YYYY-MM-DD, never wall-clock guesses."""
from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta
from math import isfinite
from statistics import fmean

from .dashboard_data import pct_rank, window_label


VENUE = {"sse": "SSE", "hs300": "SSE", "cyb": "SZSE", "nasdaq": "US", "spx": "US"}
PEERS = {"SSE": ("sse", "hs300", "cyb"), "SZSE": ("sse", "hs300", "cyb"), "US": ("nasdaq", "spx")}
DAY = timedelta(days=1)


def _prices(points):
    return {d: v for d, v in points if d and isinstance(v, (int, float)) and not isinstance(v, bool)
            and isfinite(v) and v > 0}


def _open_days(calendar):
    return {d for d, value in calendar.items() if value in (True, "1")}


def _calendar_covers(calendar, first, last):
    begin = date.fromisoformat(first)
    length = (date.fromisoformat(last) - begin).days + 1
    return all((begin + i * DAY).isoformat() in calendar for i in range(length))


def market_coverage(series, calendars=None, through=None):
    """21 closes for 20 returns. Optional through[venue] is the last date due for publication."""
    observations = {key: sorted(_prices(rows)) for key, rows in series.items()}
    result = {}
    for key, days in observations.items():
        venue = VENUE.get(key, key)
        peers = {d for other in PEERS.get(venue, ()) if other != key for d in observations.get(other, ())}
        cutoff = (through or {}).get(venue) or max(peers.union(days), default=None)
        received = [d for d in days if d <= cutoff] if cutoff else []
        expected = received[-21:]
        basis, note = "observed", "仅按已有日线计算，未核实应收盘日期。"
        if key == "btc" and cutoff:
            last = date.fromisoformat(cutoff)
            expected = [(last - i * DAY).isoformat() for i in range(20, -1, -1)]
            basis, note = "natural", "按最近 21 个自然日核对。"
        elif venue in PEERS and cutoff:
            calendar = (calendars or {}).get(venue, {})
            official = {d for d in _open_days(calendar) if d <= cutoff}
            fallback = {d for d in peers.union(received) if d <= cutoff and d not in calendar}
            if official or peers:
                expected = sorted(official | fallback)[-21:]
                if official and expected and _calendar_covers(calendar, expected[0], expected[-1]):
                    basis, note = "calendar", "按交易所开市日核对。"
                else:
                    basis, note = "peers", "按同市场指数已有的收盘日交叉核对，无法识别同时缺报。"
        missing = sorted(set(expected).difference(received))
        last = received[-1] if received else None
        end = expected[-1] if expected else None
        result[key] = dict(basis=basis, note=note, start=expected[0] if expected else None, end=end, last=last,
                           expectedCount=None if basis == "observed" else len(expected),
                           actualCount=len(expected) - len(missing), missing=missing,
                           lagging=bool(end and (not last or last < end)),
                           comparable=len(expected) >= 2 and received[-2:] == expected[-2:],
                           volatilityReady=len(expected) == 21 and received[-21:] == expected)
    return result


def daily_leader(series, coverage, as_of):
    """Compare like-for-like close pairs. Ties include changes indistinguishable at display precision."""
    groups = defaultdict(list)
    for key, points in series.items():
        info = coverage.get(key, {})
        if not info.get("comparable") or info["last"] != as_of:
            continue
        prices = _prices(points)
        prior = max((d for d in prices if d < as_of), default=None)
        if prior and as_of in prices:
            change = round((prices[as_of] / prices[prior] - 1) * 100, 2)
            groups[prior].append((change, key))
    comparable = [group for group in groups.values() if len(group) >= 2]
    if len(comparable) != 1:
        return None
    first, second = sorted(comparable[0], reverse=True)[:2]
    return first[1] if first[0] > max(0, second[0]) else None


def _verified_ends(calendar, before):
    # A truncated calendar cannot prove that its final observation was the last open day.
    ends = {d[:7]: d for d in sorted(_open_days(calendar)) if d < before}
    for month, day in ends.items():
        last = date.fromisoformat(day)
        remaining = monthrange(last.year, last.month)[1] - last.day
        if all(calendar.get((last + n * DAY).isoformat()) in (False, "0") for n in range(1, remaining + 1)):
            yield month, day


def verified_crowding(points, calendar=None, *, market_day=None):
    """Daily Top-5% turnover shares and exact prior month ends from a dated SSE calendar."""
    calendar = calendar or {}
    prices = {d: v for d, v in _prices(points).items() if v <= 100 and calendar.get(d) not in (False, "0")}
    if not prices:
        return None
    day = max(prices)
    # Missing sessions break the recent average rather than stretching it into earlier weeks.
    days = sorted(set(prices) | {d for d in _open_days(calendar) if d <= day})[-21:]
    valid20 = len(days) >= 20 and all(d in prices for d in days[-20:])
    daily = dict(date=day, share=round(prices[day], 2),
                 avg20=round(fmean(prices[d] for d in days[-20:]), 2) if valid20 else None,
                 chg20=round(prices[day] - prices[days[0]], 2) if valid20 and len(days) == 21 and days[0] in prices else None)
    current = date.fromisoformat(max(day, market_day or day)).replace(day=1)
    target = (current - DAY).isoformat()[:7]
    ends = dict(_verified_ends(calendar, current.isoformat()))
    expected = ends.get(target)
    verified = [(d, prices[d]) for d in ends.values() if d in prices]
    reason = None
    if not expected:
        reason = f"{target} 的月末交易日尚未核实。"
    elif expected not in prices:
        reason = f"{expected} 缺少成交额集中度。"
    result = dict(daily=daily, expectedMonth=target, expectedMonthDay=expected, share=None, months=len(verified),
                  reason=reason, status="unverified" if not expected else "missing" if reason else "current")
    if verified:
        last, share = verified[-1]
        values = [v for _, v in verified]
        if reason:
            result.update(status="stale", reason=reason + f"沿用 {last} 的月末值。")
        result.update(share=round(share, 2), month=f"{last[:4]}年{int(last[5:7])}月", monthDay=last,
                      pct=pct_rank(values, share) if len(values) > 1 else None, mean=round(fmean(values), 2),
                      window=window_label(verified), start=verified[0][0])
    return result


def crowding_calendar(series, calendars):
    """Prove month ends from authorized dates or known A-share closes through calendar month end."""
    sessions = dict(calendars.get("SSE", {}))
    for asset in ("sse", "hs300"):
        for stamp, _ in series.get(asset, ()):
            sessions.setdefault(stamp, True)
    # Weekends cannot be A-share sessions. Never infer a missing weekday was a holiday.
    for day in list(sessions):
        d = date.fromisoformat(day)
        if d.weekday() == 4:
            for weekend in (d + DAY, d + 2 * DAY):
                sessions.setdefault(weekend.isoformat(), False)
    return sessions


def due_dates(series, calendars, today, *, new_york_today):
    """Check completed sessions. A current-day close may be available before other markets close."""
    due = {}
    for venue, peers in PEERS.items():
        actual = [series[name][-1][0] for name in peers if series.get(name)]
        if not actual:
            continue
        dates = _open_days(calendars.get(venue, {}))
        # After midnight in Beijing the prior New York session can still be trading.
        local_day = new_york_today if venue == "US" else today
        confirmed = max((day for day in dates if day < local_day.isoformat()), default=None)
        due[venue] = max(actual + ([confirmed] if confirmed else []))
    if series.get("btc"):
        # An unrelated Brent quote cannot confirm when a BTC close is due.
        due["btc"] = series["btc"][-1][0]
    return due
