"""History for the fixed ETF watch list. Use only the dashboard's granted API cache."""

from datetime import timedelta
import re

from .dashboard_calendars import read_calendars
from .dashboard_data import SeriesSpec, _number, iso_day


TRACKER_DATASETS = frozenset({"fund_daily", "etf_share_size"})
DAILY_DAYS = 90
SHARE_YEARS = 13 / 12
EXCHANGES = {"SH": "SSE", "SZ": "SZSE"}


def tracker_specs(codes):
    """One small slice per code, refreshed by the existing max_date and repair logic."""
    specs = []
    seen = set()
    for code in dict.fromkeys(codes):
        if not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", code) or code[:6] in seen:
            raise ValueError("跟踪器需要唯一的沪深 ETF 代码")
        seen.add(code[:6])
        specs.extend([
            SeriesSpec(f"tracker:daily:{code}", "fund_daily", DAILY_DAYS / 365.25,
                       "trade_date,ts_code,amount,close,pct_chg", code=code,
                       keep=lambda row, c=code: row.get("ts_code") == c),
            SeriesSpec(f"tracker:shares:{code}", "etf_share_size", SHARE_YEARS,
                       "trade_date,ts_code,total_share,exchange", code=code,
                       keep=lambda row, c=code: row.get("ts_code") == c and _exchange_matches(row, c)),
        ])
    return specs


def _exchange_matches(row, code):
    return row.get("exchange") in (None, "", EXCHANGES[code[-2:]])


def _value(raw):
    return None if isinstance(raw, bool) else _number(raw)


def _dates(service, first, last):
    calendar = read_calendars(service.cache).get("SSE", {}) if service._granted("trade_cal") else {}
    days = (first + timedelta(days=i) for i in range((last - first).days + 1))
    weekdays = {d.isoformat() for d in days if d.weekday() < 5}
    verified = weekdays <= calendar.keys()
    possible = {d for d in weekdays if calendar.get(d, True)}
    sessions = {d for d in possible if calendar.get(d)}
    if not verified and service._granted("index_daily"):
        # A hole in the index and all observed funds cannot prove a holiday.
        sessions.update(possible.intersection(service.cache.days("close:sse")))
    return possible, sessions, verified


def tracker_history(service, codes):
    """Return raw observations, not forward-filled balances or inferred ownership."""
    specs = tracker_specs(codes)
    allowed = {key: service._granted(key) and all(service.catalog.get(key, {}).get(field, True)
                                                 for field in ("date_field", "code_field"))
               for key in TRACKER_DATASETS}
    today = service.today()
    first = today - timedelta(days=round(SHARE_YEARS * 365.25))
    daily_start = (today - timedelta(days=DAILY_DAYS)).isoformat()
    possible, sessions, verified = _dates(service, first, today)
    daily, history, failed, share_reads = {}, {}, set(), {}
    watched = {spec.code for spec in specs}

    def add_share(day, row):
        code = row.get("ts_code")
        shares = _value(row.get("total_share"))
        if code in watched and _exchange_matches(row, code) and shares is not None and shares > 0:
            history.setdefault(day.replace("-", ""), {})[code[:6]] = shares / 10_000  # 万份 → 亿份
            sessions.add(day)

    for spec in specs:
        if not allowed[spec.dataset]:
            continue
        state = service.cache.state(spec.key)
        if state.get("error") or state.get("repair_error"):
            failed.add(spec.dataset)
        elif spec.dataset == "etf_share_size":
            share_reads[spec.code] = state.get("attempted_at") or 0
        for day, row in service.cache.rows(spec.key):
            if day not in possible or row.get("ts_code") != spec.code:
                continue
            if spec.dataset == "etf_share_size":
                add_share(day, row)
                continue
            amount = _value(row.get("amount"))
            if day < daily_start or amount is None or amount < 0:
                continue
            close = _value(row.get("close"))
            daily.setdefault(spec.code[:6], []).append({
                "date": day.replace("-", ""), "amount_yi": amount / 100_000,  # 千元 → 亿元
                "close": close if close and close > 0 else None, "pct": _value(row.get("pct_chg")),
            })
            sessions.add(day)

    # The flow tab already rechecks the T+1 tail for late exchange batches.
    # Reuse it for matching codes only, without another full-market request.
    if allowed["etf_share_size"] and watched:
        tail = service.cache.state("flow:etf")
        updated = 0 if tail.get("error") else (tail.get("attempted_at") or 0)
        for day, row in service.cache.rows("flow:etf"):
            code = row.get("ts_code")
            if day not in possible or code not in watched:
                continue
            if updated < share_reads.get(code, 0) and code[:6] in history.get(day.replace("-", ""), {}):
                continue
            add_share(day, row)

    sessions = sorted(d.replace("-", "") for d in sessions)
    latest_daily = max((series[-1]["date"] for series in daily.values()), default=None)
    latest_share = max(history, default=None)
    warnings = []
    for key, label, latest, count in (
        ("fund_daily", "ETF 日线", latest_daily, sum(r[-1]["date"] == latest_daily for r in daily.values())),
        ("etf_share_size", "ETF 份额", latest_share, len(history.get(latest_share, {}))),
    ):
        expected = iso_day(service.catalog.get(key, {}).get("max_date"))
        if not allowed[key]:
            warnings.append(f"看板暂无 {label}读取权限。")
        elif not latest:
            warnings.append(f"暂无可用的 {label}记录。")
        elif key in failed:
            warnings.append(f"部分 {label}更新失败，保留已读取的记录。")
        elif expected and expected.replace("-", "") > latest:
            warnings.append(f"{label}截至 {iso_day(latest)}，尚未收到 {expected} 的数据。")
        elif count < len(watched):
            warnings.append(f"{label}在 {iso_day(latest)} 仅收到 {count}/{len(watched)} 只。")
    return {"daily": daily, "shares_history": dict(sorted(history.items())),
            "latest_daily_date": latest_daily, "latest_share_date": latest_share,
            "permissions": allowed, "sessions": sessions, "calendar_verified": verified, "warnings": warnings}
