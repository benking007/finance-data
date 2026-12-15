"""Gold and silver readings. Keep daily comparisons separate from browser quotes."""

from datetime import date, timedelta
from statistics import StatisticsError, correlation

from .dashboard_data import (DAILY_FIELDS, POSITION_MONTHS, SeriesSpec, _number, pct_rank,
                             window_label, within)
from .dashboard_metal_drivers import build_drivers, driver_specs

TROY_OUNCE_G = 31.1034768
SGE = {"autd": "Au(T+D)", "agtd": "Ag(T+D)", "au9999": "Au99.99", "ag9999": "Ag99.99"}


def metal_specs():
    return [
        SeriesSpec("metal:silver", "fx_daily", None, "ts_code,trade_date,bid_close",
                   code="XAGUSD.FXCM", keep_months=POSITION_MONTHS),
        *(SeriesSpec(f"metal:{key}", "sge_daily", None, DAILY_FIELDS + ",price_avg,vol,amount",
                     code=code, keep_months=POSITION_MONTHS) for key, code in SGE.items()),
        *driver_specs(),
    ]


def _sge(service, key):
    """Tushare documents yuan/g even for Ag. Compare turnover/kg with VWAP when available."""
    points, rejected = [], 0
    if service._granted("sge_daily"):
        for day, row in service.cache.rows("metal:" + key):
            close = _number(row.get("close"))
            if not close or close < 0 or row.get("ts_code") != SGE[key]:
                continue
            if key.startswith("ag"):
                avg, vol, amount = (_number(row.get(f)) for f in ("price_avg", "vol", "amount"))
                # Reject order-of-magnitude discontinuities, not ordinary daily variation.
                anchors = [avg] if avg and avg > 0 else []
                if vol and amount and min(vol, amount) > 0:
                    anchors.append(amount / vol / 1000)
                if any(not 0.5 < close / anchor < 2 for anchor in anchors):
                    rejected += 1
                    continue
                close *= 1000
            points.append((day, close))
    return points, rejected


def _join(left, right, formula):
    values = dict(right)
    return [(d, formula(v, values[d])) for d, v in left if d in values]


def _series(points, reason=None, warning=None):
    history = within(points, POSITION_MONTHS)
    if not history:
        return {"points": [], "reason": reason or "暂无共同收盘日", "warning": warning}
    values = [v for _, v in history]
    return {"points": [(d, round(v, 6)) for d, v in within(history, 60)],
            "rank": pct_rank(values, values[-1]) if len(values) >= 244 else None,
            "rankWindow": window_label(history, POSITION_MONTHS), "rankStart": history[0][0],
            "rankCount": len(history), "warning": warning}


def _link(prices, driver):
    """Pearson correlation of 60 changes on the same 61 observation dates, never levels."""
    if not prices or not driver["points"]:
        return None
    floor = (date.fromisoformat(prices[-1][0]) - timedelta(days=120)).isoformat()
    factors = dict(driver["points"])
    pairs = [(d, p, factors[d]) for d, p in prices if d >= floor and d in factors][-61:]
    if len(pairs) != 61:
        return None
    rates = driver["unit"] == "%"
    x, y = [], []
    for (d, p0, f0), (day, p, f) in zip(pairs, pairs[1:]):
        if (date.fromisoformat(day) - date.fromisoformat(d)).days > 7 or (not rates and min(f, f0) <= 0):
            return None
        x.append(p / p0 - 1)
        y.append(f - f0 if rates else f / f0 - 1)
    try:
        return {"value": round(correlation(x, y), 2), "start": pairs[0][0], "end": pairs[-1][0]}
    except StatisticsError:
        return None  # No variation in one of the two series.


def build_metals(service):
    series, raw = {}, {}
    for key, cache_key in (("gold", "close:gold"), ("silver", "metal:silver"), ("fx", "fx:usdcnh")):
        raw[key] = [(d, v) for d, v in service._points(cache_key, "bid_close") if v > 0]
        reason = "等待外汇日线" if service._granted("fx_daily") else "看板未获外汇日线授权"
        if key != "fx":
            series[key] = _series(raw[key], reason)
    for key in SGE:
        points, rejected = _sge(service, key)
        raw[key] = points
        reason = "等待上金所日线" if service._granted("sge_daily") else "看板未获上金所日线授权"
        warning = f"{rejected} 条银价单位待核对，已剔除" if rejected else None
        series[key] = _series(points, reason, warning)
    series["ratio"] = _series(_join(raw["gold"], raw["silver"], lambda g, s: g / s))
    for key, domestic, scale in (("gold", "autd", 1), ("silver", "agtd", 1000)):
        converted = _join(raw[key], raw["fx"], lambda usd, fx: usd * fx * scale / TROY_OUNCE_G)
        series[key + "Cnh"] = _series(converted, "缺少同日美元收盘和离岸汇率")
        spread = _join(raw[domestic], converted, lambda cny, cnh: 100 * (cny / cnh - 1))
        series[key + "Spread"] = _series(spread, series[domestic].get("reason") or "缺少同日内外盘和离岸汇率")
    context = build_drivers(service)
    for driver in context["drivers"]:
        if driver["id"] in {"dxy", "usdcnh", "real10", "us2", "breakeven", "oil"}:
            driver["links"] = {key: _link(raw[key], driver) for key in ("gold", "silver")}
    return {"updatedAt": service.refreshed_at, "series": series, **context}
