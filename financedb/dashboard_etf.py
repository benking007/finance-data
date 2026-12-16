"""ETF share changes on adjacent sessions, using the dashboard's public API cache only."""

from collections import Counter, defaultdict
from datetime import date, timedelta
from itertools import pairwise
import math
import re

from .dashboard_data import _number


# Upstream publishes in batches, and a late NAV should not suppress the observed shares.
MIN_COVERAGE = 0.90
VENUES = {"SH": "SSE", "SZ": "SZSE"}


def _positive(raw):
    value = _number(raw)
    return value if not isinstance(raw, bool) and value is not None and value > 0 else None


def _per_venue(codes):
    return Counter(code[-2:] for code in codes)


def _observations(rows):
    days = defaultdict(dict)
    for day, row in rows:
        code = str(row.get("ts_code") or "").strip().upper()
        if not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", code):
            continue
        if row.get("exchange") not in (None, "", VENUES[code[-2:]]):
            continue
        shares = _positive(row.get("total_share"))
        if shares is not None:
            days[day][code] = (shares, _positive(row.get("nav")), row.get("etf_name") or code)
    return days


def _pair(days, trading_days, calendar):
    """Keep both exchanges on one pair. Never span an intervening missing session."""
    dates = set(trading_days)
    dates.update(day for day, opened in calendar.items() if opened)
    first, end = min(days), max(days)
    sessions = sorted(day for day in dates if first <= day <= end and calendar.get(day, True))
    # A partial response from one exchange can still have a credible combined row count.
    reference = Counter()
    for day in sessions:
        if day in days:
            reference |= _per_venue(days[day])
    for current, previous in pairwise(reversed(sessions)):
        if previous not in days or current not in days or any(previous < day < current for day in days):
            continue
        # Without a confirmed holiday, a missing weekday may be a gap in both
        # the index series and the ETF series. Do not label it a single-session move.
        start = date.fromisoformat(previous)
        between = (start + timedelta(days=i) for i in range(1, (date.fromisoformat(current) - start).days))
        if any(d.weekday() < 5 and calendar.get(d.isoformat()) is not False for d in between):
            continue
        shared = days[previous].keys() & days[current].keys()
        counts = _per_venue(shared)
        if all(counts[key] and counts[key] >= MIN_COVERAGE * reference[key] for key in VENUES):
            return previous, current, shared
    return None


def _estimate(prior_nav, nav, delta, before, after):
    # A factor change can also reflect a distribution. Exclude it rather than assuming
    # a split ratio. The NAV continuity check also works without an adjustment grant.
    if before and after and before != after:
        return None, "factor"
    if not nav or (not prior_nav and not (before and after)):
        return None, "nav"
    if prior_nav and round(abs(nav / prior_nav - 1), 8) >= 0.20:
        return None, "jump"
    amount = delta * nav  # 万份 × 元/份 = 万元
    return (round(amount, 6), None) if math.isfinite(amount) else (None, "nav")


def etf_flow(share_rows, trading_days, *, factor_rows=(), reason=None, calendar=None):
    """Use daily shares, not assets under management or exchange trading volume."""
    days = _observations(share_rows)
    if not days:
        return {"asOf": None, "reason": reason or "暂无沪深 ETF 份额数据。"}
    trading_days = set(trading_days)
    pair = _pair(days, trading_days, calendar or {})
    if not pair:
        return {"asOf": None, "latest": max(days),
                "reason": "尚未取得沪深两市连续两个交易日的可比份额，暂不计算变化。"}
    previous, current, shared = pair
    factors = {(day, row.get("ts_code")): _positive(row.get("adj_factor"))
               for day, row in factor_rows if day in (previous, current)}
    items = []
    checked = 0
    for code in sorted(shared):
        shares, nav, name = days[current][code]
        old_shares, old_nav, _ = days[previous][code]
        delta = round(shares - old_shares, 6)
        before, after = factors.get((previous, code)), factors.get((current, code))
        if before and after:
            checked += 1
        amount, issue = _estimate(old_nav, nav, delta, before, after)
        items.append({"code": code, "name": name, "shares": shares, "change": delta,
                      "nav": nav, "amount": amount, "issue": issue})

    valid = [item for item in items if item["amount"] is not None]
    totals = None
    covered = _per_venue(shared)
    valued = _per_venue(item["code"] for item in valid)
    if all(valued[key] >= MIN_COVERAGE * covered[key] for key in VENUES):
        totals = {
            "in": round(math.fsum(item["amount"] for item in valid if item["amount"] > 0), 6),
            "out": round(math.fsum(item["amount"] for item in valid if item["amount"] < 0), 6),
            "net": round(math.fsum(item["amount"] for item in valid), 6),
        }
    return {
        "asOf": current, "previous": previous, "latest": max(days),
        "behindIndex": sum(day > current for day in trading_days),
        "matched": len(items), "unmatched": len(days[current].keys() ^ days[previous].keys()),
        "valued": len(valid), "checked": checked, "totals": totals, "items": items,
        "minimumPct": round(MIN_COVERAGE * 100),
    }
