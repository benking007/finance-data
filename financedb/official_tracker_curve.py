"""Rebuild a single ETF's full 48-point day from Tencent cumulative minute amounts."""

from datetime import date, datetime, time
from decimal import Decimal
import json
import re

from .ingest import SHANGHAI, RequestError, _check_cancelled
from .tracker_grid import GRID_HHMM


URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query"
_NUMBER = re.compile(r"[0-9]{1,17}(?:\.[0-9]{1,10})?")


def _day(payload, symbol, day):
    if not isinstance(payload, dict) or str(payload.get("code")) != "0":
        raise RequestError("腾讯分时接口未返回成功状态")
    data = payload.get("data")
    item = data.get(symbol) if isinstance(data, dict) else None
    if not isinstance(item, dict) or not isinstance(item.get("data"), list):
        raise RequestError(f"腾讯分时未返回 {symbol} 的交易记录")
    # The quote is for the latest day, not necessarily the requested session.
    # A still-forming minute may already bear the next minute's label.
    if "qt" in item:
        quote = item["qt"].get(symbol) if isinstance(item["qt"], dict) else None
        if not isinstance(quote, list) or len(quote) < 3 or quote[2] != symbol[2:]:
            raise RequestError(f"腾讯分时的报价代码与 {symbol} 不符")
        if len(quote) > 30:
            stamp = str(quote[30])
            if not re.fullmatch(r"[0-9]{14}", stamp) or stamp < day + "150000":
                raise RequestError(f"腾讯分时尚无 {symbol} 在 {day} 15:00 或之后的报价")
    matches = [row for row in item["data"] if isinstance(row, dict) and row.get("date") == day]
    if not matches:
        raise RequestError(f"腾讯近期分时未覆盖 {symbol} 的 {day}，请核对交易日和来源可用日期")
    if len(matches) != 1:
        raise RequestError(f"腾讯分时重复返回 {symbol} 的 {day}，无法确认哪一份有效")
    return matches[0].get("data")


def _curve(lines):
    if not isinstance(lines, list) or not lines:
        raise RequestError("腾讯分时未返回有效的分钟记录")
    points = {}
    for line in lines:
        fields = line.split() if isinstance(line, str) else []
        if not fields or fields[0] not in GRID_HHMM:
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

    missing = [stamp for stamp in GRID_HHMM if stamp not in points]
    if missing:
        first = missing[0]
        raise RequestError(f"腾讯分时仅有 {len(points)}/{len(GRID_HHMM)} 个时点，首个缺口 {first[:2]}:{first[2:]}")
    amounts = []
    last_lots = last_amount = 0
    for stamp in GRID_HHMM:
        _, lots, amount = points[stamp]
        if amount < last_amount or lots < last_lots:
            raise RequestError(f"腾讯分时 {stamp} 累计成交额或成交量回退")
        amounts.append(amount)
        last_lots, last_amount = lots, amount
    # Some funds continue to report after 15:00. Match the live sampler's
    # exact denominator, even when the response extends to 15:30.
    total = amounts[-1]
    if total <= 0:
        raise RequestError("腾讯分时 15:00 累计成交额必须大于零")
    progress = [float(round(amount / total, 7)) for amount in amounts]
    return json.dumps(progress, separators=(",", ":")), float(total)


def fetch(client, dataset_id, code, start, end, cancelled=None):
    """Read one code/day. Invalid days fail their shard instead of completing empty."""
    _check_cancelled(cancelled)
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", code):
        raise RequestError("请指定一个沪深 ETF 代码")
    if type(start) is not date or start != end:
        raise RequestError("ETF 日内成交曲线每个分片只支持一个交易日")
    now = datetime.now(SHANGHAI)
    if start > now.date() or start.weekday() >= 5:
        raise RequestError("ETF 日内成交曲线不支持未来日期或周末")
    if start == now.date() and now.time() < time(15, 5):
        raise RequestError("当日 ETF 日内成交曲线请在北京时间 15:05 后回刷")
    symbol = code[-2:].lower() + code[:6]
    day = start.strftime("%Y%m%d")
    response = client._send(dataset_id, "GET", URL, params={"code": symbol}, cancelled=cancelled,
                            follow_redirects=False)
    _check_cancelled(cancelled)
    if response.status_code != 200:
        raise RequestError(f"腾讯分时请求失败（HTTP {response.status_code}）")
    try:
        payload = response.json()
    except ValueError as exc:
        raise RequestError("腾讯分时响应不是有效的 JSON") from exc
    progress, total = _curve(_day(payload, symbol, day))
    _check_cancelled(cancelled)
    return [{"ts_code": code, "trade_date": day, "progress": progress, "amount_1500": total,
             "source": "tencent", "collected_at": datetime.now(SHANGHAI).isoformat(timespec="seconds")}]
