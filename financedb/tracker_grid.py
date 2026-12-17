"""Shared grid for the ETF tracker's intraday cumulative turnover, Beijing time."""

from datetime import time
import json
import math


LIVE_SOURCE = "tencent_live"
TUSHARE_SOURCE = "tushare_etf_mins"
CURVE_SOURCES = ("tencent", LIVE_SOURCE, TUSHARE_SOURCE)
CLOSE_TIME = time(15, 5)

# 09:35 through 11:30 and 13:05 through 15:00, excluding the lunch break.
MINUTES = (*range(575, 691, 5), *range(785, 901, 5))
GRID_HHMM = tuple(f"{m // 60:02d}{m % 60:02d}" for m in MINUTES)


def complete(points) -> bool:
    """A closed day has 48 nondecreasing fractions ending at exactly 100%."""
    return (isinstance(points, list) and len(points) == len(MINUTES)
            and all(type(p) in (float, int) and 0 <= p <= 1 for p in points)
            and points[-1] == 1 and all(a <= b for a, b in zip(points, points[1:])))


def decode_intraday(progress: str) -> list[float]:
    """Decode only a partial day's consecutive, cumulative yuan amounts."""
    if not isinstance(progress, str):
        raise ValueError("盘中成交曲线须为 JSON 字符串")
    try:
        payload = json.loads(progress)
    except RecursionError as exc:
        raise ValueError("盘中成交曲线格式无效") from exc
    if not isinstance(payload, dict) or payload.keys() != {"amounts_yuan"}:
        raise ValueError("盘中成交曲线须包含累计成交额")
    points = payload["amounts_yuan"]
    if not isinstance(points, list) or not 1 <= len(points) < len(MINUTES):
        raise ValueError("盘中成交曲线须有 1 至 47 个时点")
    previous = 0
    for amount in points:
        if type(amount) not in (int, float) or not previous <= amount < math.inf:
            raise ValueError("盘中累计成交额须为非负有限数，且不能回退")
        previous = amount
    try:
        return [float(amount) for amount in points]
    except OverflowError as exc:
        raise ValueError("盘中累计成交额超出数值范围") from exc
