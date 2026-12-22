"""Current observations adapted from ifund product_base/calculations/performance.

All inputs are local. A current master or taxonomy is not historical evidence.
"""

from bisect import bisect_right
import calendar
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import groupby, pairwise
import math
import re
from statistics import fmean, stdev

from .ingest import SHANGHAI, SourceRows, _check_cancelled
from .storage import normalize_date


WINDOWS = {"1m": 1, "3m": 3, "6m": 6, "1y": 12, "3y": 36, "5y": 60}
STOCK = re.compile(r"[0-9]{6}\.(SH|SZ|BJ)")


def _day(value):
    try:
        return date.fromisoformat(normalize_date(value))
    except ValueError:
        return None


def _stamp(when):
    return when.strftime("%Y%m%d")


def _today(profile):
    return profile.get("_observation_day") or datetime.now(SHANGHAI).date()


def _batches(codes, cancelled):
    from .computed import TECH_CODE_BATCH
    codes = sorted(codes)
    for offset in range(0, len(codes), TECH_CODE_BATCH):
        _check_cancelled(cancelled)
        yield codes[offset:offset + TECH_CODE_BATCH]


def _master(store, *, units=False):
    from .computed import UNIT_NAV_TYPES
    from .fund_identity import roles_from_rows
    rows = list(store.scan_rows("fund_basic", ("ts_code", "market", "fund_type", "benchmark")))
    try:
        roles = roles_from_rows(rows)
    except Exception:
        return
    benchmarks = {row["ts_code"]: row["benchmark"] for row in rows}
    types = {row["ts_code"]: row["fund_type"] for row in rows}
    for role in roles.values():
        if not role:
            continue
        code = role[0]
        if not units or types.get(code) in UNIT_NAV_TYPES:
            yield code, benchmarks.get(code)


def _components(formula):
    if not formula or len(formula) > 4096:
        return []
    parts = []
    for term in formula.replace("＋", "+").split("+"):
        match = re.fullmatch(r"\s*([^×*%]+?)\s*[×*]\s*([0-9]+(?:\.[0-9]{1,18})?)%\s*", term)
        if not match or not match[1].strip():
            return []
        weight = Decimal(match[2])
        if weight > 100:
            return []
        parts.append((match[1].strip(), weight))
    return parts if sum(w for _, w in parts) == 100 else []


def _benchmarks(store, profile, params, cancelled):
    observed = _stamp(_today(profile))
    rows = []
    for code, formula in _master(store):
        _check_cancelled(cancelled)
        for i, (name, weight) in enumerate(_components(formula), 1):
            rows.append(dict(ts_code=code, observed_date=observed, seq=i, benchmark=formula,
                             component=name, weight_pct=str(weight)))
    return rows


def _shift(end, months):
    year, month = divmod(end.year * 12 + end.month - 1 - months, 12)
    return date(year, month + 1, min(end.day, calendar.monthrange(year, month + 1)[1]))


def _anchors(end, days, tolerance, *, weekly=False):
    targets = [(label, _shift(end, n)) for label, n in WINDOWS.items()]
    targets.append(("ytd", date(end.year, 1, 1)))
    if weekly:
        targets.append(("1w", end - timedelta(days=7)))
    for label, target in targets:
        i = bisect_right(days, target - timedelta(days=int(label == "ytd"))) - 1
        if i >= 0 and (target - days[i]).days <= tolerance and days[i] < end:
            yield label, i


def _nav_series(rows, today):
    from .computed import _decimal
    latest = {}
    for row in rows:
        day, ann = _day(row["_date"]), _day(row["ann_date"])
        if not day or (ann and ann > today) or (row["ann_date"] and not ann):
            continue
        version = ann or date.min
        value = _decimal(row["adj_nav"])
        if day not in latest or latest[day][0] < version:
            latest[day] = version, value
        elif latest[day][0] == version and latest[day][1] != value:
            latest[day] = version, None
    return {d: v for d, (_, v) in latest.items() if v and v > 0}


def _risk(points, nav, prices, label):
    """Align levels first, then calculate returns of the same intervals."""
    elapsed = (points[-1] - points[0]).days
    levels = [float(nav[d]) for d in points]
    gain = levels[-1] / levels[0] - 1
    peak = levels[0]
    drawdown = 0
    for level in levels:
        peak = max(peak, level)
        drawdown = max(drawdown, 1 - level / peak)
    metrics = dict(return_pct=gain * 100, annual_pct=((1 + gain) ** (365.25 / elapsed) - 1) * 100,
                   simple_annual_pct=gain * 36525 / elapsed, drawdown_pct=drawdown * 100)
    left = [b / a - 1 for a, b in pairwise(levels)]
    if len(left) >= 20:
        mean = fmean(left)
        vol = stdev(left) * math.sqrt(252)
        downside = math.sqrt(fmean(min(r, 0) ** 2 for r in left) * 252)
        metrics.update(vol_pct=vol * 100, downside_pct=downside * 100)
        if vol:
            metrics["sharpe"] = mean * 252 / vol
        if downside:
            metrics["sortino"] = mean * 252 / downside
            metrics["omega"] = sum(max(r, 0) for r in left) / -sum(min(r, 0) for r in left)
        if drawdown:
            metrics["calmar"] = metrics["annual_pct"] / (100 * drawdown)
        if prices:
            right = [float(prices[b] / prices[a]) - 1 for a, b in pairwise(points)]
            excess = [a - b for a, b in zip(left, right)]
            tracking = stdev(excess) * math.sqrt(252)
            metrics["tracking_error_pct"] = tracking * 100
            if tracking:
                metrics["information"] = fmean(excess) * 252 / tracking
            sd = stdev(right)
            if vol:
                metrics["m2_pct"] = metrics["sharpe"] * sd * math.sqrt(252) * 100
            if sd:
                other = fmean(right)
                cov = sum((a - mean) * (b - other) for a, b in zip(left, right)) / (len(left) - 1)
                beta = cov / sd ** 2
                metrics["beta"] = beta
                if beta:
                    metrics["treynor"] = mean * 252 / beta
                if vol and len(left) >= 60 and label in ("6m", "1y", "3y", "5y"):
                    metrics["correlation"] = max(-1, min(1, cov / (sd * stdev(left))))
    return {k: round(v, 10) for k, v in metrics.items() if math.isfinite(v) and abs(v) < 1e27}


def _performance(store, profile, params, cancelled):
    from .computed import _decimal, _decimal_text
    today = _today(profile)
    start = _shift(today, 60) - timedelta(days=21)
    master = dict(_master(store, units=True))
    risk = profile["id"] == "fund_risk_snapshot"
    # A reviewed pair binds the full role AND the exact current benchmark
    # text. Neither a similar name nor the ETF tracking index is evidence.
    configured = profile.get("benchmark_bindings", {})
    bindings = {code: item["index_code"] for code, item in configured.items()
                if item.get("benchmark") and item["benchmark"] == master.get(code)}
    result = []
    for batch in _batches(master, cancelled):
        quotes = defaultdict(dict)
        indices = {bindings[c] for c in batch if c in bindings}
        if risk and indices:
            for row in store.scan_rows("index_daily", ("ts_code", "close"), start=start, end=today, codes=indices):
                value = _decimal(row["close"])
                if value and value > 0:
                    quotes[row["ts_code"]][_day(row["_date"])] = value
        source = store.scan_rows("fund_nav", ("ts_code", "ann_date", "adj_nav"), start=start, end=today, codes=batch)
        for code, rows in groupby(source, lambda r: r["ts_code"]):
            _check_cancelled(cancelled)
            nav = _nav_series(rows, today)
            if not nav or (today - max(nav)).days > 10:
                continue
            end = max(nav)
            base = dict(ts_code=code, observed_date=_stamp(today), nav_date=_stamp(end))
            if not risk:
                days = sorted(nav)
                for label, i in _anchors(end, days, 10):
                    gain = (nav[end] / nav[days[i]] - 1) * 100
                    base["base_" + label] = _stamp(days[i])
                    base["return_" + label] = _decimal_text(round(gain, 10))
                if len(base) > 3:
                    result.append(base)
                continue
            index = bindings.get(code)
            prices = quotes.get(index)
            if index and (not prices or max(prices) != end):
                continue
            days = sorted(nav.keys() & prices.keys() if prices else nav)
            quote_days = sorted(prices or {})
            gap = -1
            for j, (a, b) in enumerate(pairwise(days)):
                n = (b - a).days
                if n > 20 or (n > 10 and (not prices or bisect_right(quote_days, a) + 1 < bisect_right(quote_days, b))):
                    gap = j
            for label, i in _anchors(end, days, 7, weekly=True):
                if i <= gap or len(days) - i < 3:
                    continue
                try:
                    metrics = _risk(days[i:], nav, prices, label)
                except OverflowError:
                    continue
                result.append(dict(base, period=label, base_date=_stamp(days[i]), observations=len(days) - i - 1,
                                   index_code=index, **metrics))
    if not risk:
        return result
    indexed = [r["ts_code"] for r in result if r["index_code"]]
    correlated = [r["ts_code"] for r in result if r.get("correlation") is not None]
    notes = [f"基准配置 {len(configured)} 个代码，主档核对通过 {len(bindings)} 个，"
             f"有基准的区间 {len(indexed)} 行（{len(set(indexed))} 个代码），"
             f"有效相关系数 {len(correlated)} 行（{len(set(correlated))} 个代码）"]
    if not result:
        notes.append("未得到有效风险区间，请核对主档、复权净值和基准日期")
    elif not indexed:
        notes.append("本批结果仅含绝对风险收益指标")
    return SourceRows(result, warnings=notes)


def _stock_returns(store, profile, params, cancelled):
    from .computed import _decimal, _decimal_text
    today = _today(profile)
    jan = date(today.year, 1, 1)
    first = jan - timedelta(days=10)
    prices = {}
    result = []
    for batch in _batches(dict(_master(store)), cancelled):
        holdings = {}
        source = store.scan_rows("fund_portfolio", ("ts_code", "symbol", "ann_date"),
                                 start=date(today.year - 1, 1, 1), end=today, codes=batch)
        for code, rows in groupby(source, lambda r: r["ts_code"]):
            disclosed = [r for r in rows if _day(r["ann_date"]) and _day(r["ann_date"]) <= today]
            if not disclosed:
                continue
            end = max(r["_date"] for r in disclosed)
            current = [r for r in disclosed if r["_date"] == end]
            if len(current) <= 100 and len({r["ann_date"] for r in current}) == 1:
                holdings[code] = current
        symbols = {r["symbol"] for rows in holdings.values() for r in rows} - prices.keys()
        for dataset, pattern in (("daily", STOCK), ("hk_daily", re.compile(r"[0-9]{5}\.HK"))):
            for codes in _batches((s for s in symbols if pattern.fullmatch(s or "")), cancelled):
                bars = defaultdict(dict)
                for row in store.scan_rows(dataset, ("ts_code", "close"), start=first, end=today, codes=codes):
                    value = _decimal(row["close"])
                    if value and value > 0:
                        bars[row["ts_code"]][_day(row["_date"])] = value
                missing = []
                for symbol, series in bars.items():
                    last = max(series)
                    if last < jan or (today - last).days > 7:
                        continue
                    anchor = max((d for d in series if d < jan), default=None)
                    if anchor:
                        prices[symbol] = dict(trade_date=_stamp(last), base_date=_stamp(anchor),
                                              return_ytd=_decimal_text(round((series[last] / series[anchor] - 1) * 100, 10)))
                    elif dataset == "daily":
                        missing.append(symbol)
                if missing:
                    for row in store.scan_rows("daily_basic", ("ts_code", "total_mv"), codes=missing,
                                               start=today - timedelta(days=7), end=today):
                        symbol = row["ts_code"]
                        value = _decimal(row["total_mv"])
                        if value and value > 0 and _day(row["_date"]) == max(bars[symbol]):
                            prices[symbol] = dict(trade_date=_stamp(max(bars[symbol])), market_cap=_decimal_text(value * 10000))
        for code, rows in holdings.items():
            for row in rows:
                symbol = row["symbol"]
                if symbol in prices:
                    result.append(dict(ts_code=code, symbol=symbol, observed_date=_stamp(today),
                                       end_date=_stamp(_day(row["_date"])), ann_date=row["ann_date"], **prices[symbol]))
    return result


HANDLERS = {
    "fund_benchmark_component": _benchmarks,
    "fund_return_snapshot": _performance,
    "fund_risk_snapshot": _performance,
    "fund_holding_stock_return": _stock_returns,
}
