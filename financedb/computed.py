"""Derived datasets computed only from tables already stored in this database.

Profiles carry ``provider: computed``. Planning, checkpoints, schedules and the
public API treat them like any other dataset; ``ComputedClient.query`` reads
local business tables instead of an upstream and returns the rows of one
partition window. Inputs that are missing for a date produce no row for it, so
a later incremental run fills the date once the inputs arrive.

The equity indicators follow invstbot ``tech_snapshot.py`` and the gold factors
follow fin-data ``gold_factors/factor_core.py`` (ai-agent-platform ``58e9272c``).
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from itertools import groupby, pairwise
import math
import re
from statistics import fmean, median, pstdev

from .fund_exposure import exposure_rows, reverse_rows
from .fund_metrics import HANDLERS as FUND_HANDLERS
from .ingest import IngestError, _check_cancelled
from .storage import normalize_date


COMPUTED_DATASET_IDS = frozenset({
    "equity_tech_indicator", "metal_indicator_daily", "gold_factor_daily", "bullion_holding_change",
    "usd_index_daily", "eps_consensus", "industry_peer_valuation", "index_ew_pe", "a_turnover_concentration",
    "sw_industry_rotation", "fund_premium_daily", "fund_exposure", "fund_exposure_reverse", *FUND_HANDLERS,
})
NAN = float("nan")

# tech_snapshot reads the latest 120 daily bars and seeds EMA, RSI and KDJ from the first of them.
TECH_DAYS = 120
# Calendar span that holds 120 bars for instruments with ordinary suspensions.
TECH_LOOKBACK_DAYS = 550
# Codes per input query, so each read stays on the (code, date) index and the
# server sorts only that batch instead of a market's whole lookback window.
TECH_CODE_BATCH = 200
EQUITY_MARKETS = {
    # market: (daily table, factor table, factor field, volume in shares rather than hands)
    "A": ("daily", "adj_factor", "adj_factor", False),
    "FUND": ("fund_daily", "fund_adj", "adj_factor", False),
    "HK": ("hk_daily", "hk_adjfactor", "cum_adjfactor", True),
    "US": ("us_daily", "us_adjfactor", "cum_adjfactor", True),
}
PRICE_FIELDS = ("open", "high", "low", "close", "pre_close")

XAU, XAG, USDCNH = "XAUUSD.FXCM", "XAGUSD.FXCM", "USDCNH.FXCM"
AU9999 = "Au99.99"
GOLD_ETF = "518880.SH"
METAL_LOOKBACK_DAYS = 800
PERCENTILE_WINDOW = 250

TROY_G = 31.1034768
A_MA = 20
A_BAND = 60
C_DRAWDOWN = -0.10
C_RECOVER = 0.97
C_MEDIAN = -1.49
C_WEAK = 0.0
BETA_W120 = 120
REGIME_LOOKBACK = 250
REGIME_MIN = 120
REGIME_LO = 0.30
REGIME_HI = 0.70
PCT_LOOKBACK = 250
PCT_MIN = 60
CROWD_EXTREME_HI = 90.0
CROWD_HI = 80.0
CROWD_LO = 20.0
CROWD_EXTREME_LO = 10.0
BAND_HI = 80.0
BAND_LO = 20.0
FACTOR_META = {
    "gold_etf_entry": "黄金ETF进场信号",
    "gold_smart_money": "黄金聪明钱",
    "gold_crowding": "黄金拥挤度",
    "gold_anchoring": "黄金定价锚",
    "gold_sge_premium": "黄金溢价率",
    "gold_gsr": "金银比",
}
FACTOR_KEYS = tuple(FACTOR_META)


def is_computed(profile) -> bool:
    return profile.get("provider") == "computed"


def _float(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _finite(value) -> bool:
    return value is not None and math.isfinite(value)


def _nan(value):
    number = _float(value)
    return NAN if number is None else number


def _out(value, digits=10):
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits) + 0.0


def _compact(day: str) -> str:
    return day.replace("-", "")


def _iso(value: date) -> str:
    return value.isoformat()


def _window(profile, params) -> tuple[date, date]:
    from .official_sources import _window as official_window
    return official_window(profile, params)


def _grouped(rows, field):
    for code, items in groupby(rows, key=lambda row: row[field]):
        yield code, list(items)


def _join(primary, secondary, field):
    """Pair code groups of two streams that are both ordered by ``field``."""
    other = _grouped(secondary, field)
    pending = next(other, None)
    for code, rows in _grouped(primary, field):
        while pending is not None and pending[0] < code:
            pending = next(other, None)
        yield code, rows, pending[1] if pending is not None and pending[0] == code else []


def _by_date(rows, field):
    """Last stored value per date, skipping missing values."""
    values = {}
    for row in rows:
        value = _float(row.get(field))
        if value is not None:
            values[row["_date"]] = value
    return values


# --- tech_snapshot.py -------------------------------------------------------

def _mean(values, period):
    return fmean(values[-period:]) if len(values) >= period else None


def _ema(values, period):
    result = []
    for value in values:
        result.append(value if not result else result[-1] + 2 / (period + 1) * (value - result[-1]))
    return result


def _cross(previous_left, previous_right, left, right):
    if any(value is None for value in (previous_left, previous_right, left, right)):
        return None
    if previous_left <= previous_right and left > right:
        return "golden"
    if previous_left >= previous_right and left < right:
        return "dead"
    return "none"


def _rsi(values, period):
    if len(values) <= period:
        return None
    diffs = [b - a for a, b in pairwise(values)]
    gain = fmean(max(v, 0) for v in diffs[:period])
    loss = fmean(max(-v, 0) for v in diffs[:period])
    for value in diffs[period:]:
        gain = (gain * (period - 1) + max(value, 0)) / period
        loss = (loss * (period - 1) + max(-value, 0)) / period
    return 100 * gain / (gain + loss) if gain + loss else 50.0


def _tail_values(daily, key):
    values = []
    for row in reversed(daily):
        value = row.get(key)
        if value is None:
            break
        values.append(value)
    return values[::-1]


def tech_indicators(daily, last):
    """The 26 indicator columns of tech_snapshot.indicators for qfq bars ending at one day."""
    data = {}
    closes = _tail_values(daily, "close")
    for period in (5, 10, 20, 60):
        data[f"ma{period}"] = _mean(closes, period)
    if data["ma20"] is not None:
        a, b, c = (data[f"ma{n}"] for n in (5, 10, 20))
        data["ma_align"] = "golden" if a > b > c else "bear" if a < b < c else "mixed"
        if last is not None:
            data["price_vs_ma20"] = "above" if last > c else "below"
        data["ma5_cross_ma20"] = _cross(_mean(closes[:-1], 5), _mean(closes[:-1], 20), a, c)
        width = 2 * pstdev(closes[-20:])
        data.update(boll_mid=c, boll_upper=c + width, boll_lower=c - width)
        if last is not None:
            data["boll_pos"] = ("mid" if last == c else "upper" if last >= c + width
                                else "lower" if last <= c - width else "inside")
            data["boll_break"] = "up" if last > c + width else "down" if last < c - width else "none"

    volumes = _tail_values(daily, "vol")
    data["vol"] = volumes[-1] if volumes else None
    data["vol_ma5"] = _mean(volumes, 5)
    if data["vol_ma5"] and data["vol_ma5"] > 0:
        ratio = data["vol"] / data["vol_ma5"]
        data["vol_ratio_5d"] = ratio
        data["vol_state"] = "heavy" if ratio >= 1.5 else "light" if ratio <= 0.7 else "normal"

    if len(closes) >= 26:
        dif = [fast - slow for fast, slow in zip(_ema(closes, 12), _ema(closes, 26))]
        dea = _ema(dif, 9)
        data["macd_dif"] = dif[-1]
        if len(closes) >= 34:
            data.update(macd_dea=dea[-1], macd_hist=2 * (dif[-1] - dea[-1]))
        if len(closes) >= 35:
            data["macd_cross"] = _cross(dif[-2], dea[-2], dif[-1], dea[-1])

    ohlc = []
    for row in reversed(daily):
        h, low, c = (row.get(key) for key in ("high", "low", "close"))
        if any(v is None for v in (h, low, c)) or not low <= c <= h:
            break
        ohlc.append((h, low, c))
    ohlc.reverse()
    k = d = 50.0
    kd = []
    for i in range(8, len(ohlc)):
        high = max(row[0] for row in ohlc[i - 8: i + 1])
        low = min(row[1] for row in ohlc[i - 8: i + 1])
        rsv = 100 * (ohlc[i][2] - low) / (high - low) if high > low else 50.0
        k = (2 * k + rsv) / 3
        d = (2 * d + k) / 3
        kd.append((k, d))
    if kd:
        data.update(kdj_k=k, kdj_d=d, kdj_j=3 * k - 2 * d)
    if len(kd) >= 2:
        data["kdj_cross"] = _cross(*kd[-2], *kd[-1])
    for period in (6, 14):
        data[f"rsi{period}"] = _rsi(closes, period)
    return data


TECH_NUMBER_FIELDS = (
    "ma5", "ma10", "ma20", "ma60", "vol", "vol_ma5", "vol_ratio_5d", "macd_dif", "macd_dea", "macd_hist",
    "kdj_k", "kdj_d", "kdj_j", "rsi6", "rsi14", "boll_upper", "boll_mid", "boll_lower",
)
TECH_STATE_FIELDS = (
    "ma_align", "price_vs_ma20", "ma5_cross_ma20", "vol_state", "macd_cross", "kdj_cross", "boll_pos", "boll_break",
)


def equity_rows_for_code(code, market, bars, factors, factor_field, *, first, last):
    """Rows for one instrument. Each day uses only the 120 bars that end on it.

    Prices are forward-adjusted to that day's factor, the view tech_snapshot had
    when that day was the latest bar, so a later ex-rights event leaves stored
    rows unchanged. A missing factor inside the window skips the day.
    """
    _daily_table, _factor_table, _field, scale_volume = EQUITY_MARKETS[market]
    by_date = {}
    conflicts = set()
    for row in factors:
        value = _float(row.get(factor_field))
        if value is None or value <= 0:
            continue
        day = row["_date"]
        if day in by_date and by_date[day] != value:
            conflicts.add(day)
        by_date[day] = value
    for day in conflicts:
        del by_date[day]
    unique = {}
    for row in bars:
        if row["_date"]:
            unique[row["_date"]] = row
    ordered = [unique[day] for day in sorted(unique)]
    output = []
    for index, bar in enumerate(ordered):
        day = bar["_date"]
        if day < first or day > last:
            continue
        window = ordered[max(0, index - TECH_DAYS + 1): index + 1]
        if any(item["_date"] not in by_date for item in window):
            continue
        latest = by_date[day]
        daily = []
        for item in window:
            scale = by_date[item["_date"]] / latest
            adjusted = {}
            for key in PRICE_FIELDS:
                value = _float(item.get(key))
                adjusted[key] = value * scale if value is not None else None
            volume = _float(item.get("vol"))
            adjusted["vol"] = volume / 100 if scale_volume and volume is not None else volume
            daily.append(adjusted)
        data = tech_indicators(daily, daily[-1]["close"])
        row = {"ts_code": code, "trade_date": _compact(day), "market": market,
               "close": _out(_float(bar.get("close"))), "bar_count": len(window)}
        row.update({name: _out(data.get(name)) for name in TECH_NUMBER_FIELDS})
        row.update({name: data.get(name) for name in TECH_STATE_FIELDS})
        output.append(row)
    return output


def _equity_rows(store, profile, params, cancelled):
    market = params.get("market")
    if market not in EQUITY_MARKETS:
        raise IngestError(f"未知的市场 {market}")
    first, last = _window(profile, params)
    daily_table, factor_table, factor_field, _ = EQUITY_MARKETS[market]
    scan_start = first - timedelta(days=TECH_LOOKBACK_DAYS)
    codes = store.instrument_values(daily_table)
    rows = []
    for offset in range(0, len(codes), TECH_CODE_BATCH):
        _check_cancelled(cancelled)
        batch = codes[offset:offset + TECH_CODE_BATCH]
        # Read each batch to the end before the next query so only one pooled
        # connection is held and no server-side cursor waits on the other.
        bars = list(store.scan_rows(daily_table, ("ts_code", "trade_date", *PRICE_FIELDS, "vol"),
                                    start=scan_start, end=last, codes=batch))
        factors = list(store.scan_rows(factor_table, ("ts_code", "trade_date", factor_field),
                                       start=scan_start, end=last, codes=batch))
        for code, code_bars, code_factors in _join(bars, factors, "ts_code"):
            _check_cancelled(cancelled)
            rows.extend(equity_rows_for_code(code, market, code_bars, code_factors, factor_field,
                                             first=_iso(first), last=_iso(last)))
    return rows


# --- factor_core.py --------------------------------------------------------

def rolling_percentile(values, window=PCT_LOOKBACK, min_periods=PCT_MIN):
    """Share of the previous ``window`` finite values strictly below the current one; current excluded."""
    output = []
    for index, current in enumerate(values):
        if not _finite(current):
            output.append(None)
            continue
        history = [value for value in values[max(0, index - window): index] if _finite(value)]
        output.append(sum(value < current for value in history) / len(history)
                      if len(history) >= min_periods else None)
    return output


def _rolling_full(values, window, reduce):
    output = [None] * len(values)
    for index in range(window - 1, len(values)):
        chunk = values[index - window + 1: index + 1]
        if all(_finite(value) for value in chunk):
            output[index] = reduce(chunk)
    return output


def _shift(values, fill=None):
    return [fill, *values[:-1]] if values else []


def rolling_beta(y, x, window):
    xp, yp = _shift(x), _shift(y)
    output = [None] * len(y)
    for index in range(window - 1, len(y)):
        xs, ys = xp[index - window + 1: index + 1], yp[index - window + 1: index + 1]
        if not all(_finite(value) for value in xs) or not all(_finite(value) for value in ys):
            continue
        mx, my = fmean(xs), fmean(ys)
        variance = fmean((value - mx) ** 2 for value in xs)
        covariance = fmean((a - mx) * (b - my) for a, b in zip(xs, ys))
        output[index] = covariance / variance if variance > 0 else None
    return output


def asof(target_dates, source_dates, values):
    """Latest finite source value on or before each target date."""
    pairs = {}
    for day, value in zip(source_dates, values):
        if _finite(value):
            pairs[day] = value
    days = sorted(pairs)
    output = []
    for day in target_dates:
        position = bisect_right(days, day)
        output.append(pairs[days[position - 1]] if position else None)
    return output


def _r4(value):
    return round(value, 4) if _finite(value) else None


def _factor_row(day, key, value, percentile, state, note):
    return {"date": day, "factor_key": key, "name": FACTOR_META[key], "value": _r4(value),
            "percentile": _r4(percentile), "state": state, "note": note}


def compute_etf_entry(dates, known):
    ma = _rolling_full(known, A_MA, fmean)
    shifted = _shift(ma)
    upper = _rolling_full(shifted, A_BAND, max)
    lower = _rolling_full(shifted, A_BAND, min)
    high = [m is not None and u is not None and m > u for m, u in zip(ma, upper)]
    low = [m is not None and lo is not None and m < lo for m, lo in zip(ma, lower)]
    rows = []
    holding = False
    last_up = last_down = None
    for i, day in enumerate(dates):
        up = high[i] and not (high[i - 1] if i else False)
        down = low[i] and not (low[i - 1] if i else False)
        value = None
        if ma[i] is not None and upper[i] is not None and lower[i] is not None and upper[i] - lower[i] > 0:
            value = min(1.0, max(-1.0, 2.0 * (ma[i] - lower[i]) / (upper[i] - lower[i]) - 1.0))
        if up:
            if not holding:
                last_up = day
            holding = True
        elif down:
            holding = False
            last_down = day
        state = "进场" if holding else "观望"
        if value is None:
            note = "MA20 与此前60日区间尚未形成，观望。"
        elif holding:
            note = f"处于进场状态（上穿于 {last_up}），当前读数 {value:.4f}（-1=下沿，1=上沿）。"
        elif last_up is not None:
            note = f"空仓观望（最近下穿于 {last_down}），当前读数 {value:.4f}（-1=下沿，1=上沿）。"
        else:
            note = f"尚无进场信号，当前读数 {value:.4f}（-1=下沿，1=上沿）。"
        rows.append(_factor_row(day, "gold_etf_entry", value, None, state, note))
    return rows


def _smart_state(ratio):
    if ratio < C_MEDIAN:
        return "承接强"
    if ratio > C_WEAK:
        return "承接偏弱"
    return "承接一般"


def _div(a, b):
    return a / b if math.isfinite(a) and math.isfinite(b) and b != 0 else NAN


def compute_smart_money(dates, price, share):
    peak = 0
    active = False
    trough = 0
    last_done = None
    rows = []
    for i, day in enumerate(dates):
        if i > 0 and math.isfinite(price[i]):
            if not active:
                if math.isfinite(price[peak]) and price[i] > price[peak]:
                    peak = i
                if math.isfinite(price[peak]) and _div(price[i], price[peak]) - 1 <= C_DRAWDOWN:
                    active = True
                    trough = i
            if active:
                if price[i] < price[trough]:
                    trough = i
                recovered = price[i] >= C_RECOVER * price[peak]
                window = [value for value in price[max(0, i - 20): i] if math.isfinite(value)]
                new_high = bool(window) and price[i] > max(window)
                if i > trough and (recovered or new_high):
                    pr = _div(price[trough], price[peak]) - 1
                    hr = (share[trough] / share[peak] - 1
                          if math.isfinite(share[trough]) and math.isfinite(share[peak]) and share[peak] > 0 else NAN)
                    done_ratio = hr / pr if math.isfinite(hr) and math.isfinite(pr) and pr != 0 else NAN
                    last_done = {"peak": dates[peak], "trough": dates[trough], "end": day, "ratio": _r4(done_ratio)}
                    peak, trough, active = i, i, False
        if active:
            pr = _div(price[i], price[peak]) - 1 if math.isfinite(price[i]) else NAN
            hr = (share[i] / share[peak] - 1
                  if math.isfinite(share[i]) and math.isfinite(share[peak]) and share[peak] > 0 else NAN)
            ratio = hr / pr if math.isfinite(hr) and math.isfinite(pr) and pr != 0 else NAN
            if math.isfinite(ratio):
                state = _smart_state(ratio)
                note = (f"活跃下跌段内实时留存率{ratio:.4f}（份额变化%/价格变化%，前高{dates[peak]}），"
                        f"{state}（境内完成段中位{C_MEDIAN}）。")
                rows.append(_factor_row(day, "gold_smart_money", ratio, None, state, note))
            else:
                rows.append(_factor_row(day, "gold_smart_money", None, None, "承接一般",
                                        f"活跃下跌段中留存率不可算（价格变化为0或份额缺失），前高{dates[peak]}。"))
        else:
            if last_done and last_done["ratio"] is not None:
                note = (f"当前无活跃下跌段；最近完成段留存率{last_done['ratio']:.4f}"
                        f"（前高{last_done['peak']}至谷底{last_done['trough']}，确认{last_done['end']}）。")
            elif last_done:
                note = f"当前无活跃下跌段；最近完成段前高{last_done['peak']}至谷底{last_done['trough']}，留存率缺失。"
            else:
                note = "当前无活跃下跌段，尚无已完成下跌段可作参考。"
            rows.append(_factor_row(day, "gold_smart_money", None, None, "当前无活跃下跌段", note))
    return rows


def _crowd_state(percentile):
    if percentile is None:
        return "未就绪"
    if percentile > CROWD_EXTREME_HI:
        return "极端拥挤"
    if percentile > CROWD_HI:
        return "偏拥挤"
    if percentile < CROWD_EXTREME_LO:
        return "极端折价"
    if percentile < CROWD_LO:
        return "偏折价"
    return "正常"


def compute_crowding(dates, price, unit_nav):
    previous_nav = _shift(unit_nav, NAN)
    tradeable = [_div(p, n) - 1 for p, n in zip(price, previous_nav)]
    pct = rolling_percentile(tradeable)
    rows = []
    for i, day in enumerate(dates):
        value = tradeable[i] * 100.0 if math.isfinite(tradeable[i]) else None
        percentile = pct[i] * 100.0 if pct[i] is not None else None
        state = _crowd_state(percentile)
        if value is None:
            note = "可交易溢价（close/unit_nav.shift(1)−1）缺失。"
        elif percentile is None:
            note = f"可交易溢价{value:.4f}%，250日分位未就绪。"
        else:
            note = f"可交易溢价{value:.4f}%，250日分位{percentile:.1f}，{state}。"
        rows.append(_factor_row(day, "gold_crowding", value, percentile, state, note))
    return rows


def _band_state(percentile):
    if percentile is None:
        return "未就绪"
    if percentile > BAND_HI:
        return "偏高"
    if percentile < BAND_LO:
        return "偏低"
    return "正常"


def _anchor_state(percentile):
    if percentile is None:
        return "未就绪"
    if percentile < REGIME_LO * 100.0:
        return "利率模式"
    if percentile > REGIME_HI * 100.0:
        return "央行模式"
    return "混合"


def compute_anchoring(dates, xau_dates, xau_price, tips_dates, tips_y10):
    tips = asof(xau_dates, tips_dates, tips_y10)
    g_ret = [NAN] + [_div(b, a) - 1 for a, b in pairwise(xau_price)]
    d_tips = [NAN] + [b - a if _finite(a) and _finite(b) else NAN for a, b in pairwise(tips)]
    beta = rolling_beta(g_ret, d_tips, BETA_W120)
    pct = rolling_percentile(beta, REGIME_LOOKBACK, REGIME_MIN)
    mapped_pct = asof(dates, xau_dates, pct)
    mapped_beta = asof(dates, xau_dates, beta)
    rows = []
    for i, day in enumerate(dates):
        percentile = mapped_pct[i] * 100.0 if mapped_pct[i] is not None else None
        state = _anchor_state(percentile)
        if percentile is None:
            note = "金价对TIPS 10Y的120日beta及其250日分位尚未就绪。"
        else:
            beta_txt = "—" if mapped_beta[i] is None else f"{mapped_beta[i]:.4f}"
            note = f"XAUUSD对TIPS 10Y的120日滚动beta={beta_txt}，250日分位{percentile:.1f}，{state}。"
        rows.append(_factor_row(day, "gold_anchoring", percentile, percentile, state, note))
    return rows


def compute_sge_premium(dates, au, xau, usdcnh):
    au_s = asof(dates, *au)
    xau_s = asof(dates, *xau)
    cnh_s = asof(dates, *usdcnh)
    spread = []
    for a, x, c in zip(au_s, xau_s, cnh_s):
        london = x * c / TROY_G if x is not None and c is not None else None
        spread.append(a / london - 1 if a is not None and london else NAN)
    pct = rolling_percentile(spread)
    rows = []
    for i, day in enumerate(dates):
        value = spread[i] * 100.0 if math.isfinite(spread[i]) else None
        percentile = pct[i] * 100.0 if pct[i] is not None else None
        state = _band_state(percentile)
        if value is None:
            note = "沪伦价差缺失（Au99.99 / XAUUSD / USDCNH 未齐）。"
        elif percentile is None:
            note = f"沪伦价差{value:.4f}%，250日分位未就绪。"
        else:
            note = (f"沪伦价差{value:.4f}%（Au99.99×{TROY_G}/(XAUUSD×USDCNH)−1），"
                    f"250日分位{percentile:.1f}，{state}。")
        rows.append(_factor_row(day, "gold_sge_premium", value, percentile, state, note))
    return rows


def gsr_series(xau, xag):
    """Daily bid gold/silver ratio on gold dates and its 250-day strict percentile (0–1)."""
    gold_dates = [day for day, value in zip(*xau) if _finite(value)]
    gold = [value for value in xau[1] if _finite(value)]
    silver = asof(gold_dates, *xag)
    gsr = [g / s if s else NAN for g, s in zip(gold, silver)]
    return gold_dates, gold, silver, gsr, rolling_percentile(gsr)


def compute_gsr(dates, xau, xag):
    gold_dates, _gold, _silver, gsr, pct = gsr_series(xau, xag)
    mapped = asof(dates, gold_dates, gsr)
    mapped_pct = asof(dates, gold_dates, pct)
    rows = []
    for i, day in enumerate(dates):
        value = mapped[i]
        percentile = mapped_pct[i] * 100.0 if mapped_pct[i] is not None else None
        state = _band_state(percentile)
        if value is None:
            note = "金银比缺失（XAUUSD/XAGUSD 未齐）。"
        elif percentile is None:
            note = f"金银比{value:.4f}，250日分位未就绪。"
        else:
            note = f"金银比{value:.4f}（XAUUSD/XAGUSD），250日分位{percentile:.1f}，{state}。"
        rows.append(_factor_row(day, "gold_gsr", value, percentile, state, note))
    return rows


def compute_factor_history(panel, xau, xag, au, usdcnh, tips):
    """All panel dates × six factors. ``panel`` is (dates, share, price, unit_nav); others are (dates, values)."""
    dates, share, price, unit_nav = panel
    known = [NAN, *share[:-1]] if share else []
    chunks = [
        compute_etf_entry(dates, [value if math.isfinite(value) else None for value in known]),
        compute_smart_money(dates, price, share),
        compute_crowding(dates, price, unit_nav),
        compute_anchoring(dates, xau[0], xau[1], *tips),
        compute_sge_premium(dates, au, xau, usdcnh),
        compute_gsr(dates, xau, xag),
    ]
    rows = [row for chunk in chunks for row in chunk]
    rows.sort(key=lambda item: (item["date"], FACTOR_KEYS.index(item["factor_key"])))
    return rows


def _series(store, dataset_id, code, field, *, end, date_field="trade_date", latest_by=None):
    """(dates, values) for one code, ISO dates ascending, NaN for missing values."""
    fields = ["ts_code", date_field, field] + ([latest_by] if latest_by else [])
    best = {}
    for row in store.scan_rows(dataset_id, fields, end=end, codes=(code,)):
        day = row["_date"]
        if not day:
            continue
        previous = best.get(day)
        if latest_by and previous is not None:
            prev_ann, next_ann = str(previous.get(latest_by) or ""), str(row.get(latest_by) or "")
            if prev_ann > next_ann:
                continue
            if prev_ann == next_ann and previous.get(field) != row.get(field):
                best[day] = {**row, field: None}
                continue
        best[day] = row
    days = sorted(best)
    return days, [_nan(best[day].get(field)) for day in days]


def _gold_factor_rows(store, profile, params, cancelled):
    first, last = _window(profile, params)
    end = _iso(last)
    price_dates, prices = _series(store, "fund_daily", GOLD_ETF, "close", end=end)
    share_dates, shares = _series(store, "etf_share_size", GOLD_ETF, "total_share", end=end)
    nav_dates, navs = _series(store, "fund_nav", GOLD_ETF, "unit_nav", end=end, date_field="nav_date",
                              latest_by="ann_date")
    _check_cancelled(cancelled)
    share_by = dict(zip(share_dates, shares))
    nav_by = dict(zip(nav_dates, navs))
    panel = (price_dates, [share_by.get(day, NAN) for day in price_dates], prices,
             [nav_by.get(day, NAN) for day in price_dates])
    xau = _series(store, "fx_daily", XAU, "bid_close", end=end)
    xag = _series(store, "fx_daily", XAG, "bid_close", end=end)
    usdcnh = _series(store, "fx_daily", USDCNH, "bid_close", end=end)
    au = _series(store, "sge_daily", AU9999, "close", end=end)
    tips_rows = list(store.scan_rows("us_trycr", ("date", "y10"), end=end))
    tips = ([row["_date"] for row in tips_rows], [_nan(row.get("y10")) for row in tips_rows])
    _check_cancelled(cancelled)
    if not price_dates:
        return []
    lower, upper = _iso(first), end
    return [row for row in compute_factor_history(panel, xau, xag, au, usdcnh, tips) if lower <= row["date"] <= upper]


# --- metal_indicator_daily -------------------------------------------------

def metal_indicator_rows(xau, xag, *, first, last):
    """Gold and silver bid closes, their ratio and two 250-day percentiles on gold dates.

    xau_percentile_250d: the latest 250 positive gold closes including the day,
    share less than or equal to the day's close, times 100 (metals_snapshot).
    gsr_percentile_250d: the previous 250 ratios, current excluded, share strictly
    below, at least 60 values, times 100 (factor_core.rolling_percentile).
    """
    gold_dates, gold, silver, gsr, gsr_pct = gsr_series(xau, xag)
    history = []
    rows = []
    for i, day in enumerate(gold_dates):
        if gold[i] > 0:
            history.append(gold[i])
        if not first <= day <= last:
            continue
        window = history[-PERCENTILE_WINDOW:]
        xau_pct = (100 * sum(value <= gold[i] for value in window) / PERCENTILE_WINDOW
                   if gold[i] > 0 and len(window) == PERCENTILE_WINDOW else None)
        rows.append({
            "trade_date": _compact(day), "xau_usd": _out(gold[i]), "xag_usd": _out(silver[i]),
            "gsr": _out(gsr[i]), "xau_percentile_250d": _out(xau_pct),
            "gsr_percentile_250d": _out(gsr_pct[i] * 100.0 if gsr_pct[i] is not None else None),
        })
    return rows


def _metal_rows(store, profile, params, cancelled):
    first, last = _window(profile, params)
    scan_start = first - timedelta(days=METAL_LOOKBACK_DAYS)
    xau = _series_between(store, XAU, scan_start, last)
    xag = _series_between(store, XAG, scan_start, last)
    _check_cancelled(cancelled)
    return metal_indicator_rows(xau, xag, first=_iso(first), last=_iso(last))


def _series_between(store, code, start, end):
    values = {}
    for row in store.scan_rows("fx_daily", ("ts_code", "trade_date", "bid_close"), start=start, end=end, codes=(code,)):
        if row["_date"]:
            values[row["_date"]] = _nan(row.get("bid_close"))
    days = sorted(values)
    return days, [values[day] for day in days]


# --- usd_index_daily -------------------------------------------------------

# ICE weights as in fin-data gold_market_extra.py; a day missing any pair gets no row.
DXY_BASE = 50.14348112
DXY_PAIRS = (
    ("eurusd", "EURUSD.FXCM", -0.576),
    ("usdjpy", "USDJPY.FXCM", 0.136),
    ("gbpusd", "GBPUSD.FXCM", -0.119),
    ("usdcad", "USDCAD.FXCM", 0.091),
    ("usdsek", "USDSEK.FXCM", 0.042),
    ("usdchf", "USDCHF.FXCM", 0.036),
)
# Calendar days searched before a window for the previous complete day of dxy_pct_chg.
DXY_LOOKBACK_DAYS = 31


def usd_index_rows(closes, *, first, last):
    """DXY from six FXCM bid closes. ``closes`` maps ts_code to {ISO date: close}.

    dxy_pct_chg compares with the previous day on which all six pairs exist.
    """
    columns = {code: column for column, code, _weight in DXY_PAIRS}
    by_day = {}
    for code, values in closes.items():
        column = columns.get(code)
        if column is None:
            continue
        for day, value in values.items():
            if _finite(value) and value > 0:
                by_day.setdefault(day, {})[column] = value
    rows = []
    previous = None
    for day in sorted(by_day):
        rates = by_day[day]
        if len(rates) < len(DXY_PAIRS):
            continue
        dxy = DXY_BASE
        for column, _code, weight in DXY_PAIRS:
            dxy *= rates[column] ** weight
        if first <= day <= last:
            change = (dxy / previous - 1) * 100 if previous else None
            rows.append({"trade_date": _compact(day), "dxy": _out(dxy), "dxy_pct_chg": _out(change),
                         **{column: _out(rates[column]) for column, _code, _weight in DXY_PAIRS}})
        previous = dxy
    return rows


def _usd_index_rows(store, profile, params, cancelled):
    first, last = _window(profile, params)
    scan_start = first - timedelta(days=DXY_LOOKBACK_DAYS)
    closes = {}
    for row in store.scan_rows("fx_daily", ("ts_code", "trade_date", "bid_close"), start=scan_start, end=last,
                               codes=tuple(code for _column, code, _weight in DXY_PAIRS)):
        if row["_date"]:
            closes.setdefault(row["ts_code"], {})[row["_date"]] = _float(row.get("bid_close"))
    _check_cancelled(cancelled)
    return usd_index_rows(closes, first=_iso(first), last=_iso(last))


# --- eps_consensus ---------------------------------------------------------

# fin-data core/open_market_consensus.py (platform-explicit-fy-institution-consensus-v1):
# each institution's latest report within 180 calendar days, equal weights, YYYYQ4 forecasts only.
CONSENSUS_WINDOW_DAYS = 180
ANNUAL_QUARTER = re.compile(r"(20\d{2})Q4")
CONSENSUS_VALUES = ("eps", "np", "max_price", "min_price")


def consensus_reports(rows):
    """One entry per (institution, report date, title, author) of one stock, annual forecasts by year.

    A report that states two different forecasts for the same year is marked ambiguous.
    Rows without an institution or title cannot be attributed and are skipped.
    """
    grouped = {}
    for row in rows:
        match = ANNUAL_QUARTER.fullmatch(str(row.get("quarter") or ""))
        day = row.get("_date")
        org = str(row.get("org_name") or "").strip()
        title = str(row.get("report_title") or "").strip()
        if not match or not day or not org or not title:
            continue
        key = (org, day, title, str(row.get("author_name") or "").strip())
        item = grouped.setdefault(key, {"org": org, "day": day, "years": {}, "ambiguous": False})
        year = int(match.group(1))
        values = {field: number for field in CONSENSUS_VALUES if (number := _float(row.get(field))) is not None}
        if year in item["years"] and item["years"][year] != values:
            item["ambiguous"] = True
        item["years"][year] = values
    return sorted(grouped.values(), key=lambda item: (item["day"], item["org"]))


def consensus_cohort(reports, day):
    """Latest report per institution published in the 180 days ending on ``day``.

    An institution whose latest day carries differing forecasts is left out of that day's cohort.
    """
    lower = (date.fromisoformat(day) - timedelta(days=CONSENSUS_WINDOW_DAYS)).isoformat()
    latest = {}
    for report in reports:
        if not lower <= report["day"] <= day:
            continue
        previous = latest.get(report["org"])
        if previous and previous["day"] == report["day"]:
            if previous["years"] != report["years"] or report["ambiguous"]:
                previous["ambiguous"] = True
            continue
        latest[report["org"]] = {"day": report["day"], "years": report["years"], "ambiguous": report["ambiguous"]}
    return [item for item in latest.values() if not item["ambiguous"]]


def eps_consensus_rows(code, rows, *, first, last):
    """Per publication day of ``code`` inside [first, last], one row per forecast year with any EPS."""
    reports = consensus_reports(rows)
    output = []
    for day in sorted({report["day"] for report in reports if first <= report["day"] <= last}):
        cohort = consensus_cohort(reports, day)
        for year in sorted({year for item in cohort for year in item["years"]}):
            forecasts = [item["years"][year] for item in cohort if year in item["years"]]
            eps = [values["eps"] for values in forecasts if "eps" in values]
            if not eps:
                continue
            profit = [values["np"] for values in forecasts if "np" in values]
            high = [values["max_price"] for values in forecasts if "max_price" in values]
            low = [values["min_price"] for values in forecasts if "min_price" in values]
            output.append({
                "ts_code": code, "calc_date": _compact(day), "year": str(year), "n_institutions": len(eps),
                "eps_avg": _out(fmean(eps)), "eps_median": _out(median(eps)), "eps_min": _out(min(eps)),
                "eps_max": _out(max(eps)), "np_avg": _out(fmean(profit)) if profit else None,
                "max_price": _out(max(high)) if high else None, "min_price": _out(min(low)) if low else None,
                "window_days": CONSENSUS_WINDOW_DAYS,
            })
    return output


def _eps_consensus_rows(store, profile, params, cancelled):
    first, last = _window(profile, params)
    scan_start = first - timedelta(days=CONSENSUS_WINDOW_DAYS)
    fields = ("ts_code", "report_date", "org_name", "report_title", "author_name", "quarter", *CONSENSUS_VALUES)
    rows = []
    for code, items in _grouped(store.scan_rows("report_rc", fields, start=scan_start, end=last), "ts_code"):
        _check_cancelled(cancelled)
        if code:
            rows.extend(eps_consensus_rows(code, items, first=_iso(first), last=_iso(last)))
    return rows


# --- industry_peer_valuation -----------------------------------------------

# Stats follow fin-data composite_routes/industry_valuation.py: PE(TTM) and PB use positive values only,
# quantiles interpolate linearly. ROE is the latest annual report disclosed by the trade date.
PEER_LEVELS = ("L1", "L2")
PEER_STATS = ("count", "min", "p25", "median", "p75", "max", "mean")
ROE_LOOKBACK_DAYS = 800


def _quantile(values, q):
    position = (len(values) - 1) * q
    low, high = math.floor(position), math.ceil(position)
    return values[low] if low == high else values[low] * (high - position) + values[high] * (position - low)


def _stats(prefix, values):
    values = sorted(values)
    if not values:
        return {f"{prefix}_count": 0}
    return {f"{prefix}_count": len(values), f"{prefix}_min": _out(values[0]), f"{prefix}_p25": _out(_quantile(values, 0.25)),
            f"{prefix}_median": _out(_quantile(values, 0.5)), f"{prefix}_p75": _out(_quantile(values, 0.75)),
            f"{prefix}_max": _out(values[-1]), f"{prefix}_mean": _out(fmean(values))}


def _memberships(rows):
    """{ts_code: [(in ISO, out ISO or "", {level: (code, name)})]} from index_member_all."""
    members = {}
    for row in rows:
        code, start = row.get("ts_code"), row.get("_date")
        if not code or not start:
            continue
        levels = {level: (row.get(f"{level.lower()}_code"), row.get(f"{level.lower()}_name")) for level in PEER_LEVELS}
        # The snapshot table keeps distinct rows. A later snapshot can close a
        # previously open span without deleting the original open record.
        key = (start, row.get("l1_code"), row.get("l2_code"), row.get("l3_code"))
        spans = members.setdefault(code, {})
        end = normalize_date(row.get("out_date"))
        if key not in spans or end > spans[key][1]:
            spans[key] = (start, end, levels)
    return {code: sorted(spans.values(), key=lambda span: (span[0], span[1] or "9999-12-31"), reverse=True)
            for code, spans in members.items()}


def _industry_on(spans, day):
    """Industry levels of one stock on ``day``; a stock in two spans that day keeps the later entry."""
    for start, end, levels in spans:
        if start <= day and (not end or end >= day):
            return levels
    return None


def _annual_roe(rows):
    """{ts_code: (ann ISO dates ascending, latest-annual ROE known on each)} from fina_indicator."""
    reports = {}
    for row in rows:
        roe, announced = _float(row.get("roe")), normalize_date(row.get("ann_date"))
        if row["_date"].endswith("-12-31") and roe is not None and announced:
            reports.setdefault(row["ts_code"], []).append((announced, row["_date"], roe))
    output = {}
    for code, items in reports.items():
        items.sort()
        days, values, best = [], [], None
        for announced, period, roe in items:
            if best is None or period >= best[0]:
                best = (period, roe)
            days.append(announced)
            values.append(best[1])
        output[code] = (days, values)
    return output


def _aggregate_multiple(market_values, multiples):
    """Reconstruct earnings or book equity from the same stocks as the numerator."""
    valid = market_values.keys() & multiples.keys()
    if not valid:
        return None, 0
    cap = math.fsum(market_values[code] for code in valid)
    base = math.fsum(market_values[code] / multiples[code] for code in valid)
    return _out(cap / base, 18), len(valid)


def industry_peer_rows(daily, members, roe, *, first, last):
    """One row per trade date, level and Shenwan industry from ``daily`` = {ISO date: [daily_basic rows]}."""
    output = []
    for day in sorted(daily):
        if not first <= day <= last or not daily[day]:
            continue
        quotes = {row["ts_code"]: row for row in daily[day]}
        groups = {}
        for stock, spans in members.items():
            levels = _industry_on(spans, day)
            if levels is None:
                continue
            for level, (code, name) in levels.items():
                if code:
                    group = groups.setdefault((level, code), {"name": name, "stocks": []})
                    group["stocks"].append(stock)
        for (level, code), group in sorted(groups.items()):
            rows = [quotes[stock] for stock in group["stocks"] if stock in quotes]
            pe, pb, mv = {}, {}, {}
            roes = []
            for row in rows:
                stock = row["ts_code"]
                for field, values in (("pe_ttm", pe), ("pb", pb), ("total_mv", mv)):
                    value = _float(row.get(field))
                    if value is not None and value > 0:
                        values[stock] = value
                days, series = roe.get(stock, ((), ()))
                position = bisect_right(days, day)
                if position:
                    roes.append(series[position - 1])
            item = {"trade_date": _compact(day), "level": level, "ind_code": code, "ind_name": group["name"],
                    "n_constituents": len(group["stocks"]), "n_members": len(rows)}
            item["pe_ttm_aggregate"], item["pe_ttm_valid_count"] = _aggregate_multiple(mv, pe)
            item["pb_aggregate"], item["pb_valid_count"] = _aggregate_multiple(mv, pb)
            item.update(_stats("pe", pe.values()))
            item.update(_stats("pb", pb.values()))
            item.update(_stats("roe", roes))
            if pe:
                item["pe_min_code"] = min(pe, key=lambda stock: (pe[stock], stock))
                item["pe_max_code"] = max(pe, key=lambda stock: (pe[stock], stock))
            if mv:
                item.update(total_mv_sum=_out(sum(mv.values())), total_mv_median=_out(median(mv.values())))
            output.append(item)
    return output


def _industry_peer_rows(store, profile, params, cancelled):
    first, last = _window(profile, params)
    members = _memberships(store.scan_rows(
        "index_member_all", ("ts_code", "in_date", "out_date", "l1_code", "l1_name", "l2_code", "l2_name", "l3_code")))
    _check_cancelled(cancelled)
    roe = _annual_roe(store.scan_rows("fina_indicator", ("ts_code", "end_date", "ann_date", "roe"),
                                      start=first - timedelta(days=ROE_LOOKBACK_DAYS), end=last))
    _check_cancelled(cancelled)
    daily = {}
    for row in store.scan_rows("daily_basic", ("ts_code", "trade_date", "pe_ttm", "pb", "total_mv"), start=first, end=last):
        if row["_date"]:
            daily.setdefault(row["_date"], []).append(row)
    _check_cancelled(cancelled)
    return industry_peer_rows(daily, members, roe, first=_iso(first), last=_iso(last))


# --- bullion_holding_change ------------------------------------------------

def _decimal(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _decimal_text(number):
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def bullion_change_rows(rows, *, first, last):
    """Difference between consecutive issuer-reported tonnages of each ticker.

    Rows without tons are skipped; ``prev_as_of`` names the observation compared.
    This is a reported-holding difference, not a flow inferred from shares and NAV.
    """
    output = []
    for ticker, items in _grouped(rows, "ticker"):
        previous = None
        for row in items:
            tons = _decimal(row.get("tons"))
            if tons is None or not row["_date"]:
                continue
            if previous is not None and first <= row["_date"] <= last:
                output.append({
                    "ticker": ticker, "as_of": row["_date"], "tons": _decimal_text(tons),
                    "prev_as_of": previous[0], "prev_tons": _decimal_text(previous[1]),
                    "change_tons": _decimal_text(tons - previous[1]),
                })
            previous = (row["_date"], tons)
    return output


def _bullion_rows(store, profile, params, cancelled):
    first, last = _window(profile, params)
    rows = store.scan_rows("issuer_bullion_holding", ("ticker", "as_of", "tons"), end=last)
    return bullion_change_rows(rows, first=_iso(first), last=_iso(last))


# --- index_ew_pe -----------------------------------------------------------

# Members come from index_weight snapshots, except the SSE Composite, which Tushare does not list there:
# it is every SSE A share in daily_basic (STAR shares from 2020-07-23, when the index took them in).
EW_INDEXES = {
    "000001.SH": ("上证指数", "exchange"),
    "000300.SH": ("沪深300", "index_weight"),
    "399006.SZ": ("创业板指", "index_weight"),
}
EW_SNAPSHOT_DAYS = 62
EW_CODE_BATCH = 400
SSE_STAR_FROM = "2020-07-23"


def _sse_member(code, day):
    if not code.endswith(".SH"):
        return False
    return code.startswith("60") or (code.startswith("68") and day >= SSE_STAR_FROM)


def _ew_snapshots(rows):
    """{index code: (snapshot ISO dates ascending, [member sets])} from index_weight."""
    grouped = {}
    for row in rows:
        if row["_date"] and row.get("con_code"):
            grouped.setdefault(row["index_code"], {}).setdefault(row["_date"], set()).add(row["con_code"])
    return {code: (sorted(days), [days[day] for day in sorted(days)]) for code, days in grouped.items()}


def index_ew_pe_rows(daily, snapshots, *, first, last):
    """Equal-weight PE-TTM per index and day from ``daily`` = {ISO date: {ts_code: pe_ttm or None}}.

    The value is the PE of a portfolio holding the same amount of every member with a positive PE-TTM,
    i.e. their harmonic mean. Tushare leaves pe_ttm empty for loss makers; those count in loss_count.
    """
    output = []
    for day in sorted(daily):
        if not first <= day <= last:
            continue
        values = daily[day]
        for index_code, (name, method) in EW_INDEXES.items():
            member_date = None
            if method == "exchange":
                members = [code for code in values if _sse_member(code, day)]
            else:
                days, sets = snapshots.get(index_code, ((), ()))
                position = bisect_right(days, day)
                if not position:
                    continue
                member_date = days[position - 1]
                if (date.fromisoformat(day) - date.fromisoformat(member_date)).days > EW_SNAPSHOT_DAYS:
                    continue
                members = [code for code in sets[position - 1] if code in values]
            positive = sorted(pe for code in members if (pe := _float(values[code])) is not None and pe > 0)
            if not positive:
                continue
            output.append({
                "trade_date": _compact(day), "ts_code": index_code, "name": name, "method": method,
                "member_date": member_date and _compact(member_date), "n_members": len(members),
                "pe_count": len(positive), "loss_count": len(members) - len(positive),
                "pe_ttm_ew": _out(len(positive) / sum(1 / pe for pe in positive)),
                "pe_ttm_median": _out(_quantile(positive, 0.5)),
            })
    return output


def _daily_by_code_batches(store, dataset_id, field, *, first, last, cancelled, keep=None):
    """{ISO date: {ts_code: value}} read in code batches so each query stays on the (code, date) index."""
    codes = [code for code in store.instrument_values(dataset_id) if keep is None or keep(code)]
    daily = {}
    for offset in range(0, len(codes), EW_CODE_BATCH):
        _check_cancelled(cancelled)
        for row in list(store.scan_rows(dataset_id, ("ts_code", "trade_date", field), start=first, end=last,
                                        codes=codes[offset:offset + EW_CODE_BATCH])):
            if row["_date"]:
                daily.setdefault(row["_date"], {})[row["ts_code"]] = row.get(field)
    return daily


def _index_ew_pe_rows(store, profile, params, cancelled):
    first, last = _window(profile, params)
    weighted = tuple(code for code, (_name, method) in EW_INDEXES.items() if method == "index_weight")
    snapshots = _ew_snapshots(store.scan_rows("index_weight", ("index_code", "con_code", "trade_date"),
                                              start=first - timedelta(days=EW_SNAPSHOT_DAYS), end=last,
                                              codes=weighted))
    _check_cancelled(cancelled)
    daily = _daily_by_code_batches(store, "daily_basic", "pe_ttm", first=first, last=last, cancelled=cancelled)
    return index_ew_pe_rows(daily, snapshots, first=_iso(first), last=_iso(last))


# --- a_turnover_concentration ----------------------------------------------

TOP_SHARE = 0.05


def turnover_concentration_rows(daily, *, first, last):
    """Share of the day's A-share turnover taken by the top 5% of stocks by turnover.

    ``daily`` = {ISO date: {ts_code: amount}}; stocks with no positive amount (suspended) are left out,
    and the top count rounds up.
    """
    output = []
    for day in sorted(daily):
        if not first <= day <= last:
            continue
        amounts = sorted((value for raw in daily[day].values() if (value := _float(raw)) is not None and value > 0),
                         reverse=True)
        if not amounts:
            continue
        top_n = math.ceil(len(amounts) * TOP_SHARE)
        total, top = sum(amounts), sum(amounts[:top_n])
        output.append({
            "trade_date": _compact(day), "n_stocks": len(amounts), "top_n": top_n,
            "total_amount": _out(total / 1e5), "top_amount": _out(top / 1e5), "top_share": _out(top / total * 100),
        })
    return output


def _is_a_share(code):
    return code.endswith((".SH", ".SZ", ".BJ"))


def _turnover_concentration_rows(store, profile, params, cancelled):
    first, last = _window(profile, params)
    daily = _daily_by_code_batches(store, "daily", "amount", first=first, last=last, cancelled=cancelled,
                                   keep=_is_a_share)
    return turnover_concentration_rows(daily, first=_iso(first), last=_iso(last))


# --- sw_industry_rotation --------------------------------------------------

# Screen incomplete market loads in both directions. Suspensions, recent listings
# and stocks awaiting classification make exact agreement unrealistic.
ROTATION_MIN_COVERAGE = 0.90


@dataclass
class _IndustryDay:
    name: str
    members: int = 0
    traded: int = 0
    amount: float = 0
    comparable: int = 0
    advancers: int = 0
    rates: list = field(default_factory=list)
    breadth: int = 0
    above: int = 0
    eligible: int = 0


@dataclass
class _RotationDay:
    traded: int = 0
    industries: dict = field(default_factory=dict)
    scores: list = field(default_factory=list)

    def add(self, stock, industry, amount, change, rate, five, prices):
        if amount > 0:
            self.traded += 1
        if not industry or not industry[0]:
            return
        code, name = industry
        if code not in self.industries:
            self.industries[code] = _IndustryDay(name)
        group = self.industries[code]
        group.members += 1
        if amount <= 0:
            return
        group.traded += 1
        group.amount += amount
        if change is not None:
            group.comparable += 1
            group.advancers += change > 0
        if rate is not None and rate >= 0:
            group.rates.append(rate)
        if len(five) == 5 and min(five) > 0:
            group.eligible += 1
            # All candidates have five sessions. Sorting by sum yields the same
            # order as by mean. Break ties by code, independent of batch size.
            self.scores.append((-math.fsum(five), stock, code))
        if len(prices) == 20 and min(prices) > 0:
            group.breadth += 1
            mean = fmean(prices)
            group.above += prices[-1] > mean and not math.isclose(prices[-1], mean, rel_tol=1e-12)

    def summarize(self, day, previous):
        groups = self.industries
        matched = sum(g.traded for g in groups.values())
        roster = sum(g.members for g in groups.values())
        if not matched or matched < ROTATION_MIN_COVERAGE * max(roster, self.traded):
            return [], None
        total = math.fsum(g.amount for g in groups.values())
        shares = hhi = speed = None
        counts = Counter()
        if len(self.scores) >= ROTATION_MIN_COVERAGE * matched:
            size = math.ceil(len(self.scores) * TOP_SHARE)
            counts.update(code for _, _, code in sorted(self.scores)[:size])
            shares = {code: counts[code] / size for code in groups}
            hhi = math.fsum(part ** 2 for part in shares.values())
            if previous is not None:
                speed = 50 * math.fsum(abs(shares.get(k, 0) - previous.get(k, 0))
                                       for k in shares.keys() | previous.keys())
        rows = []
        for code, g in sorted(groups.items()):
            active = shares is not None and g.eligible > 0
            minimum_sample = ROTATION_MIN_COVERAGE * g.traded
            rows.append({
                "trade_date": _compact(day), "ind_code": code, "ind_name": g.name,
                "n_members": g.members, "n_traded": g.traded, "coverage_pct": _out(100 * matched / self.traded),
                "change_count": g.comparable, "advancers": g.advancers if g.comparable else None,
                "amount_share": _out(100 * g.amount / total) if g.traded else None,
                "turnover_count": len(g.rates),
                "turnover_rate": _out(fmean(g.rates)) if g.rates and len(g.rates) >= minimum_sample else None,
                "breadth_count": g.breadth,
                "above_ma20": _out(100 * g.above / g.breadth) if g.breadth and g.breadth >= minimum_sample else None,
                "eligible_count": g.eligible, "active_count": counts[code] if active else None,
                "active_share": _out(100 * shares[code]) if active else None,
                "excess_share": _out(100 * (shares[code] - g.eligible / len(self.scores))) if active else None,
                "hhi": _out(hhi), "rotation_speed": _out(speed),
            })
        return rows, shares


def _rotation_sessions(store, first, last):
    # Unknown weekdays count as potential sessions, so missing open days cannot
    # silently compress MA20, the 5-day ranking or the day-over-day comparison.
    start = first - timedelta(days=60)
    calendar = {row["_date"]: str(row["is_open"]) for row in store.scan_rows(
        "trade_cal", ("exchange", "cal_date", "is_open"), start=start, end=last)
        if row["exchange"] == "SSE" and str(row["is_open"]) in ("0", "1")}
    days = (start + timedelta(days=i) for i in range((last - start).days + 1))
    sessions = [_iso(d) for d in days if calendar.get(_iso(d), "1" if d.weekday() < 5 else "0") == "1"]
    return sessions[max(0, bisect_left(sessions, _iso(first)) - 19):]


def _rotation_rows(store, profile, params, cancelled):
    _check_cancelled(cancelled)
    first, last = _window(profile, params)
    sessions = _rotation_sessions(store, first, last)
    start = bisect_left(sessions, _iso(first))
    if start == len(sessions):
        return []
    members = _memberships(store.scan_rows(
        "index_member_all", ("ts_code", "in_date", "out_date", "l1_code", "l1_name", "l2_code", "l3_code")))
    if not members:
        return []
    _check_cancelled(cancelled)
    # Include one earlier session to calculate rotation on the first requested
    # date, even for a one-day rerun. No dependency on stored derived rows.
    days = {day: _RotationDay() for day in sessions[max(0, start - 1):] if day >= profile["history_start"]}
    if not days:
        return []
    codes = sorted(code for code in set(store.instrument_values("daily")) | members.keys() if _is_a_share(code))
    for offset in range(0, len(codes), EW_CODE_BATCH):
        _check_cancelled(cancelled)
        batch = codes[offset:offset + EW_CODE_BATCH]
        # Drain each stream before the next query. Only keep this code batch's
        # inputs, plus per-day aggregates and five-session candidate scores.
        quotes = defaultdict(dict)
        for row in store.scan_rows("daily", ("ts_code", "trade_date", "amount", "close", "pct_chg"),
                                   start=sessions[0], end=last, codes=batch):
            amount = _float(row["amount"])
            if amount and amount > 0:
                quotes[row["ts_code"]][row["_date"]] = (amount, _float(row["close"]), _float(row["pct_chg"]))
        _check_cancelled(cancelled)
        factors = {(r["ts_code"], r["_date"]): _float(r["adj_factor"]) for r in store.scan_rows(
            "adj_factor", ("ts_code", "trade_date", "adj_factor"), start=sessions[0], end=last, codes=batch)}
        _check_cancelled(cancelled)
        rates = {(r["ts_code"], r["_date"]): _float(r["turnover_rate"]) for r in store.scan_rows(
            "daily_basic", ("ts_code", "trade_date", "turnover_rate"), start=first, end=last, codes=batch)}
        for stock in batch:
            spans = members.get(stock, ())
            amounts, prices = [], []
            for day in sessions:
                amount, close, change = quotes[stock].get(day, (0, None, None))
                factor = factors.get((stock, day))
                amounts.append(amount)
                # Comparing close * factor with its mean is invariant to the
                # common positive divisor (the as-of adjustment factor).
                prices.append(close * factor if close and close > 0 and factor and factor > 0 else 0)
                if day in days:
                    industry = (_industry_on(spans, day) or {}).get("L1")
                    days[day].add(stock, industry, amount, change, rates.get((stock, day)), amounts[-5:], prices[-20:])
    output, previous = [], None
    for day, snapshot in days.items():
        _check_cancelled(cancelled)
        rows, previous = snapshot.summarize(day, previous)
        if day >= _iso(first):
            output.extend(rows)
    return output


# --- fund_premium_daily ---------------------------------------------------

# Exact matches only, following ifund's unit-NAV eligibility list. Unknown
# types and money-market income per 10,000 shares cannot be priced as NAV.
UNIT_NAV_TYPES = (
    "股票型", "混合型", "混合型-偏股", "混合型-偏债", "混合型-灵活", "混合型-股债平衡",
    "债券型", "债券型-长债", "债券型-中短债", "债券型-利率债", "债券型-信用债",
    "债券型-混合一级", "债券型-混合二级", "指数型-股票", "指数型-固收",
    "FOF-稳健型", "FOF-均衡型", "FOF-进取型", "REITs", "QDII", "保本型",
    "QDII-混合偏股", "QDII-普通股票", "QDII-纯债", "QDII-混合灵活", "QDII-混合债",
    "QDII-商品", "QDII-FOF", "QDII-混合平衡", "QDII-REITs",
)


def _fund_premium_rows(store, profile, params, cancelled):
    first, last = _window(profile, params)
    filters = {"market": ("E",), "fund_type": UNIT_NAV_TYPES}
    if params.get("ts_code"):
        filters["ts_code"] = (params["ts_code"],)
    codes = [code for code in store.instrument_values("fund_basic", filters=filters)
             if re.fullmatch(r"[0-9]{6}\.(SH|SZ)", code)]
    output = []
    for offset in range(0, len(codes), TECH_CODE_BATCH):
        _check_cancelled(cancelled)
        batch = codes[offset:offset + TECH_CODE_BATCH]
        prices = {(row["ts_code"], row["_date"]): row["close"]
                  for row in store.scan_rows("fund_daily", ("ts_code", "close"), start=first, end=last, codes=batch)}
        if not prices:
            continue
        _check_cancelled(cancelled)
        # As for gold_factor_daily, select the latest announcement BEFORE
        # checking the value: a bad correction must not revive an older NAV.
        navs = {}
        for row in store.scan_rows("fund_nav", ("ts_code", "ann_date", "unit_nav"),
                                   start=first, end=last, codes=batch):
            key = row["ts_code"], row["_date"]
            if key not in prices:
                continue
            announced = _compact(normalize_date(row["ann_date"]))
            nav = _decimal(row["unit_nav"])
            previous = navs.get(key)
            if previous is None or announced > previous[0]:
                navs[key] = announced, nav
            elif announced == previous[0] and nav != previous[1]:
                # A nullable announcement key allows distinct undated rows.
                # Only a strictly newer announcement can resolve this tie.
                navs[key] = announced, None
        for (code, day), (announced, nav) in navs.items():
            close = _decimal(prices[code, day])
            if close is None or close <= 0 or nav is None or nav <= 0:
                continue
            output.append({
                "ts_code": code, "trade_date": _compact(day), "close": _decimal_text(close),
                "unit_nav": _decimal_text(nav), "nav_ann_date": announced or None,
                "premium_pct": _decimal_text(round((close / nav - 1) * 100, 10)),
            })
    return output


HANDLERS = {
    **FUND_HANDLERS,
    "fund_exposure": exposure_rows,
    "fund_exposure_reverse": reverse_rows,
    "equity_tech_indicator": _equity_rows,
    "fund_premium_daily": _fund_premium_rows,
    "index_ew_pe": _index_ew_pe_rows,
    "a_turnover_concentration": _turnover_concentration_rows,
    "sw_industry_rotation": _rotation_rows,
    "metal_indicator_daily": _metal_rows,
    "gold_factor_daily": _gold_factor_rows,
    "bullion_holding_change": _bullion_rows,
    "usd_index_daily": _usd_index_rows,
    "eps_consensus": _eps_consensus_rows,
    "industry_peer_valuation": _industry_peer_rows,
}


class ComputedClient:
    """Answer ``query()`` for computed profiles from the local business tables."""

    workers = 1

    def __init__(self, store) -> None:
        self.store = store
        self._metrics = {}

    def dataset_metrics(self, dataset_id):
        return self._metrics.setdefault(dataset_id, {"requests": 0, "response_rows": 0})

    def query(self, profile, params, *, cancelled=None):
        dataset_id = profile.get("id") or profile["api_name"]
        handler = HANDLERS.get(profile["api_name"])
        if handler is None:
            raise IngestError(f"未注册的派生数据集 {dataset_id}")
        rows = handler(self.store, profile, params, cancelled)
        metrics = self.dataset_metrics(dataset_id)
        metrics["requests"] += 1
        metrics["response_rows"] += len(rows)
        return rows

    def close(self) -> None:
        pass


class WithComputed:
    """Route computed profiles to ``ComputedClient`` and everything else to ``inner``."""

    def __init__(self, inner, store) -> None:
        self.inner = inner
        self.computed = ComputedClient(store)
        self.workers = getattr(inner, "workers", 1)

    def query(self, profile, params, *, cancelled=None):
        if is_computed(profile):
            return self.computed.query(profile, params, cancelled=cancelled)
        return self.inner.query(profile, params, cancelled=cancelled)

    def dataset_metrics(self, dataset_id):
        if dataset_id in COMPUTED_DATASET_IDS:
            return self.computed.dataset_metrics(dataset_id)
        inner = getattr(self.inner, "dataset_metrics", None)
        if callable(inner):
            return inner(dataset_id)
        return getattr(self.inner, "metrics", {})

    def __getattr__(self, name):
        if name == "inner":
            raise AttributeError(name)
        return getattr(self.inner, name)


def with_computed(client, store, profiles):
    if isinstance(client, WithComputed) or not any(is_computed(profile) for profile in profiles.values()):
        return client
    return WithComputed(client, store)
