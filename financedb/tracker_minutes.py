"""Build the ETF tracker's daily curves from Tushare etf_mins 1min bars."""

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import json
import re
from zoneinfo import ZoneInfo

from .tracker_grid import CLOSE_TIME, MINUTES, TUSHARE_SOURCE as SOURCE


ROW_LIMIT = 8000
NO_BARS = "Tushare 未返回该交易日的 ETF 分钟行情"
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_CLOCK = re.compile(r" (?:[01][0-9]|2[0-3]):[0-5][0-9]:00")
# Tushare's separate opening auction belongs to the 09:35 cumulative amount.
_BARS = (570, *(end - i for end in MINUTES for i in range(4, -1, -1)))
_SESSION = frozenset(_BARS)


def _number(value):
    try:
        x = Decimal(str(value))
    except InvalidOperation:
        raise ValueError from None
    if not x.is_finite() or x < 0 or (x and not -10 <= x.adjusted() <= 17):
        raise ValueError
    return x


def _bar(row, clock):
    try:
        price, shares, amount = (_number(row.get(k)) for k in ("close", "vol", "amount"))
        ohl = tuple(_number(row[k]) if k in row else None for k in ("open", "high", "low"))
    except ValueError:
        raise ValueError(f"{clock} 价格、成交量或成交额无效") from None
    # The minute's last trade need not equal VWAP. Reject incompatible units
    # (lots instead of shares, or thousands of yuan instead of yuan).
    implied = price * shares
    if (shares != shares.to_integral_value() or (shares and not price)
            or not implied / 2 <= amount <= implied * 2):
        raise ValueError(f"{clock} 价格、成交量（股）和成交额（元）不匹配")
    return amount, shares, price, ohl


def _curve(rows, code):
    points = {}
    for row in rows:
        if row.get("ts_code") != code or row.get("freq", "1min") != "1min":
            raise ValueError("Tushare 返回的 ETF 代码或分钟频度不符")
        stamp = row["trade_time"]
        if not _CLOCK.fullmatch(stamp[10:]):
            raise ValueError("Tushare 分钟行情的交易时间无效")
        minute = int(stamp[11:13]) * 60 + int(stamp[14:16])
        if minute not in _SESSION:
            continue  # Never count lunch or after-hours trades.
        point = _bar(row, stamp[11:16])
        if points.setdefault(minute, point) != point:
            raise ValueError(f"{stamp[11:16]} 的分钟行情相互冲突")

    if not points:
        raise ValueError(NO_BARS)
    if _BARS[0] not in points:
        raise ValueError("缺少 09:30 集合竞价记录，无法确认开盘成交额")
    total = Decimal(0)
    amounts = []
    for minute in _BARS:
        if minute not in points:
            raise ValueError(f"仅有 {len(points)}/{len(_BARS)} 条分钟行情，首个缺口 {minute // 60:02d}:{minute % 60:02d}")
        total += points[minute][0]
        if minute in MINUTES:
            amounts.append(total)
    if not total:
        raise ValueError("全天累计成交额为零，无法计算成交进度")
    ratios = [float(round(value / total, 7)) for value in amounts]
    return json.dumps(ratios, separators=(",", ":")), float(total)


def build_curves(rows, code: str, days: list[date], now: datetime) -> tuple[list[dict], dict[date, str]]:
    """Return only whole ETF-days and identify failures by requested trading day."""
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", code):
        raise ValueError("请指定一个沪深 ETF 代码")
    if now.utcoffset() is None:
        raise ValueError("ETF 采集时间须包含时区")
    now = now.astimezone(_SHANGHAI)
    grouped = {day: [] for day in days}
    if len(rows) >= ROW_LIMIT:
        return [], dict.fromkeys(grouped, f"Tushare 分钟行情达到 {ROW_LIMIT} 行上限，请缩短回刷区间")
    for row in rows:
        stamp = row.get("trade_time") if isinstance(row, dict) else None
        try:
            day = date.fromisoformat(stamp[:10])
            if day.isoformat() != stamp[:10]:
                raise ValueError
        except (TypeError, ValueError):
            return [], dict.fromkeys(grouped, "Tushare 分钟行情缺少可识别的交易日期")
        if day in grouped:
            grouped[day].append(row)

    valid, problems = [], {}
    for day, bars in grouped.items():
        if day > now.date() or day.weekday() >= 5:
            problems[day] = "ETF 日内成交曲线不支持未来日期或周末"
        elif day == now.date() and now.time() < CLOSE_TIME:
            problems[day] = "当日 ETF 日内成交曲线请在北京时间 15:05 后回刷"
        else:
            try:
                progress, total = _curve(bars, code)
            except ValueError as exc:
                problems[day] = str(exc)
                continue
            valid.append({"ts_code": code, "trade_date": day.strftime("%Y%m%d"), "progress": progress,
                          "amount_1500": total, "source": SOURCE, "collected_at": now.isoformat(timespec="seconds")})
    return valid, problems
