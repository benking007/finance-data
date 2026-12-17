"""Read one ETF's cumulative turnover from the open through a completed grid point."""

from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import re

from .ingest import SHANGHAI, RequestError, _check_cancelled
from .tracker_grid import CLOSE_TIME, GRID_HHMM, LIVE_SOURCE, MINUTES


URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query"
LIVE_URL = "https://web.ifzq.gtimg.cn/appstock/app/minute/query"
_NUMBER = re.compile(r"[0-9]{1,17}(?:\.[0-9]{1,10})?")
_STAMP = re.compile(r"[0-9]{8}(?:[01][0-9]|2[0-3])[0-5][0-9][0-5][0-9]")


class TencentDateUnavailable(RequestError):
    """The requested session has rolled out of the recent-days response."""


def _check_quote(quotes, symbol, day, target, live_at):
    quote = quotes.get(symbol) if isinstance(quotes, dict) else None
    if not isinstance(quote, list) or len(quote) < 3 or quote[2] != symbol[2:]:
        raise RequestError(f"腾讯分时的报价代码与 {symbol} 不符")
    if live_at is None and len(quote) <= 30:
        return
    # At 10:54:xx Tencent can already label an unfinished minute 10:55.
    stamp = str(quote[30]) if len(quote) > 30 else ""
    if not _STAMP.fullmatch(stamp) or stamp < day + target + "00":
        raise RequestError(f"腾讯分时尚无 {symbol} 在 {day} {target[:2]}:{target[2:]} 或之后的报价")
    # A backfill can have a newer quote. A live day must match exactly.
    if live_at is not None:
        latest = (live_at + timedelta(seconds=30)).strftime("%Y%m%d%H%M%S")
        if stamp[:8] != day or stamp > latest:
            raise RequestError("腾讯分时报价日期不符或时间超前")


def _day(payload, symbol, day, slots, live_at):
    if not isinstance(payload, dict) or str(payload.get("code")) != "0":
        raise RequestError("腾讯分时接口未返回成功状态")
    data = payload.get("data")
    item = data.get(symbol) if isinstance(data, dict) else None
    live = live_at is not None
    if not isinstance(item, dict) or not isinstance(item.get("data"), dict if live else list):
        raise RequestError(f"腾讯分时未返回 {symbol} 的交易记录")
    if live or "qt" in item:
        _check_quote(item.get("qt"), symbol, day, GRID_HHMM[slots - 1], live_at)
    days = [item["data"]] if live else item["data"]
    matches = [row for row in days if isinstance(row, dict) and row.get("date") == day]
    if not matches:
        raise TencentDateUnavailable(f"腾讯近期分时未覆盖 {symbol} 的 {day}，请核对交易日和来源可用日期")
    if len(matches) != 1:
        raise RequestError(f"腾讯分时重复返回 {symbol} 的 {day}，无法确认哪一份有效")
    return matches[0].get("data")


def _curve(lines, slots):
    if not isinstance(lines, list) or not lines:
        raise RequestError("腾讯分时未返回有效的分钟记录")
    points = {}
    grid = GRID_HHMM[:slots]
    for line in lines:
        fields = line.split() if isinstance(line, str) else []
        if not fields or fields[0] not in grid:
            continue
        stamp = fields[0]
        if len(fields) != 4 or not all(_NUMBER.fullmatch(x) for x in fields[1:]):
            raise RequestError(f"腾讯分时 {stamp} 的价格、成交量或成交额无效")
        price, lots, amount = map(Decimal, fields[1:])
        # HHMM, last price, cumulative lots, cumulative yuan. The last price
        # needn't equal VWAP. Guard only against a units or column mismatch.
        implied = price * lots * 100
        if (lots and not price) or not implied / 10 <= amount <= implied * 10:
            raise RequestError(f"腾讯分时 {stamp} 的价格、成交手数与成交额（元）不匹配")
        point = price, lots, amount
        if points.setdefault(stamp, point) != point:
            raise RequestError(f"腾讯分时 {stamp} 有相互冲突的记录")

    missing = [stamp for stamp in grid if stamp not in points]
    if missing:
        first = missing[0]
        raise RequestError(f"腾讯分时仅有 {len(points)}/{slots} 个时点，首个缺口 {first[:2]}:{first[2:]}")
    amounts = []
    last_lots = last_amount = 0
    for stamp in grid:
        _, lots, amount = points[stamp]
        if amount < last_amount or lots < last_lots:
            raise RequestError(f"腾讯分时 {stamp} 累计成交额或成交量回退")
        amounts.append(amount)
        last_lots, last_amount = lots, amount
    if slots < len(MINUTES):
        return json.dumps({"amounts_yuan": list(map(float, amounts))}, separators=(",", ":")), None
    # Some funds continue to report after 15:00. Match the live sampler's
    # exact denominator, even when the response extends to 15:30.
    total = amounts[-1]
    if total <= 0:
        raise RequestError("腾讯分时 15:00 累计成交额必须大于零")
    progress = [float(round(amount / total, 7)) for amount in amounts]
    return json.dumps(progress, separators=(",", ":")), float(total)


def _read(client, dataset_id, code, day, slots, cancelled, *, live_at=None):
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", code):
        raise RequestError("请指定一个沪深 ETF 代码")
    symbol = code[-2:].lower() + code[:6]
    url = LIVE_URL if live_at is not None else URL
    response = client._send(dataset_id, "GET", url, params={"code": symbol}, cancelled=cancelled,
                            follow_redirects=False)
    _check_cancelled(cancelled)
    if response.status_code != 200:
        raise RequestError(f"腾讯分时请求失败（HTTP {response.status_code}）")
    try:
        payload = response.json()
    except ValueError as exc:
        raise RequestError("腾讯分时响应不是有效的 JSON") from exc
    progress, total = _curve(_day(payload, symbol, day, slots, live_at), slots)
    _check_cancelled(cancelled)
    return {"ts_code": code, "trade_date": day, "progress": progress, "amount_1500": total,
            "source": LIVE_SOURCE if live_at is not None else "tencent",
            "collected_at": (live_at or datetime.now(SHANGHAI)).isoformat(timespec="seconds")}


def fetch(client, dataset_id, code, start, end, cancelled=None):
    """Read one code/day. Invalid days fail their shard instead of completing empty."""
    _check_cancelled(cancelled)
    if type(start) is not date or start != end:
        raise RequestError("ETF 日内成交曲线每个分片只支持一个交易日")
    now = datetime.now(SHANGHAI)
    if start > now.date() or start.weekday() >= 5:
        raise RequestError("ETF 日内成交曲线不支持未来日期或周末")
    if start == now.date() and now.time() < CLOSE_TIME:
        raise RequestError("当日 ETF 日内成交曲线请在北京时间 15:05 后回刷")
    return [_read(client, dataset_id, code, start.strftime("%Y%m%d"), len(MINUTES), cancelled)]


def fetch_live(client, dataset_id, code, now, slots, cancelled=None) -> dict:
    """Re-read the complete prefix from today's tape, never merging individual slots."""
    _check_cancelled(cancelled)
    if now.utcoffset() is None:
        raise RequestError("ETF 采集时间须包含时区")
    now = now.astimezone(SHANGHAI)
    if now.weekday() >= 5 or type(slots) is not int or not 1 <= slots <= len(MINUTES):
        raise RequestError("ETF 日内成交曲线采集日期或时点数无效")
    if slots == len(MINUTES) and now.time() < CLOSE_TIME:
        raise RequestError("ETF 完整成交曲线请在北京时间 15:05 后采集")
    if now.hour * 60 + now.minute < MINUTES[slots - 1]:
        raise RequestError("ETF 日内成交曲线尚未到达指定时点")
    return _read(client, dataset_id, code, now.strftime("%Y%m%d"), slots, cancelled, live_at=now)
