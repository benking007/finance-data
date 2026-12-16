"""Official and public market sources added for the market dashboard. OfficialClient does the HTTP read.

CFETS repo fixings come from the same chinamoney host as ``cn_cfets_valuation``. Brent and Bitcoin
daily bars come from Sina Finance quote pages; each request returns the whole history, so the
profile uses long windows and the rows are clipped to the window.
Tests use fixtures and do not call these hosts.
"""

from __future__ import annotations

from urllib.parse import urlencode
import html
import json
import re

from .ingest import IngestError, RequestError
from .official_next import _clip, _require, _span, _text_response
from .official_sources import _decimal, _num, _unique


MARKET_DATASET_IDS = (
    "cn_repo_fixing",
    "global_asset_daily",
    "sina_flash_news",
)

SINA_REFERER = "https://finance.sina.com.cn/"
SINA_OIL_URL = ("https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_OIL=/"
                "GlobalFuturesService.getGlobalFuturesDailyKLine?symbol=OIL")
SINA_BTC_URL = "https://quotes.sina.cn/fx/api/openapi.php/BtcService.getDayKLine?symbol=btcbtcusd"
GLOBAL_ASSETS = {
    "OIL": "ICE布伦特原油连续",
    "BTCUSD": "比特币美元指数",
}
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
# The 7×24 feed's 「焦点」 tag (id 9) carries about 200 items a day against roughly 2500 for the whole feed.
SINA_FLASH_URL = "https://zhibo.sina.com.cn/api/zhibo/feed"
SINA_ARTICLE_URL = re.compile(r"https://(?:[a-z0-9-]+\.)*sina\.(?:com\.cn|cn)/[^\s\\<>\x00-\x1f\"']+", re.ASCII)
FLASH_TAG_ID = 9
FLASH_PAGE_SIZE = 100
# Pages past 100 return page 100 again.
FLASH_MAX_PAGES = 100
FLASH_TITLE_CHARS = 60
FLASH_CONTENT_CHARS = 2000

CFETS_REPO_URL = "https://www.chinamoney.org.cn/ags/ms/cm-u-bk-currency/FrrHis"
REPO_FIXINGS = {
    "FR001": "隔夜回购定盘利率",
    "FR007": "7天回购定盘利率",
    "FR014": "14天回购定盘利率",
    "FDR001": "隔夜银银间回购定盘利率",
    "FDR007": "7天银银间回购定盘利率",
    "FDR014": "14天银银间回购定盘利率",
}


def parse_repo_fixing(payload) -> list[dict]:
    """Rows of FrrHis ``records[].frValueMap``; "---" (not yet published or not fixed that day) is skipped."""
    head = payload.get("head") if isinstance(payload, dict) else None
    if not isinstance(head, dict) or str(head.get("rep_code") or "") != "200":
        message = str((head or {}).get("rep_message") or "")[:80]
        raise IngestError(f"货币网回购定盘利率接口没有成功返回{('：' + message) if message else ''}")
    records = payload.get("records")
    if not isinstance(records, list):
        raise IngestError("货币网回购定盘利率没有记录列表")
    rows = []
    for item in records:
        values = item.get("frValueMap") if isinstance(item, dict) else None
        if not isinstance(values, dict):
            raise IngestError("货币网回购定盘利率缺少 frValueMap")
        day = str(values.get("date") or "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise IngestError("货币网回购定盘利率的日期格式不对")
        for code, name in REPO_FIXINGS.items():
            number = _decimal(values.get(code))
            if number is None:
                continue
            rows.append({"rate_code": code, "rate_name": name, "trade_date": day, "rate_pct": _num(number),
                         "source": "中国货币网"})
    return _unique(rows, ("rate_code", "trade_date"))


def _repo_fixing(client, dataset_id, start, end, cancelled):
    url = CFETS_REPO_URL + "?" + urlencode({"lang": "CN", "startDate": start.isoformat(), "endDate": end.isoformat()})
    response = client._send(dataset_id, "POST", url, cancelled=cancelled, content=b"", headers={
        "Referer": "https://www.chinamoney.org.cn/",
    })
    _require(response, "货币网")
    try:
        payload = response.json()
    except ValueError as exc:
        raise RequestError("货币网回购定盘利率不是 JSON", retryable=True, stop_dataset=True) from exc
    return _clip(parse_repo_fixing(payload), "trade_date", start, end)


def _bar(code, day, open_, high, low, close, vol):
    prices = [_decimal(value) for value in (open_, high, low, close)]
    if not DAY.fullmatch(str(day or "")) or prices[3] is None or prices[3] <= 0:
        return None
    # Sina's daily high and low can miss the open or close by a tick, so the bar is widened to cover them.
    known = [value for value in prices if value is not None and value > 0]
    high_value, low_value = max(known), min(known)
    volume = _decimal(vol)
    return {"ts_code": code, "name": GLOBAL_ASSETS[code], "trade_date": day,
            "open": _num(prices[0]) if prices[0] and prices[0] > 0 else None,
            "high": _num(high_value), "low": _num(low_value), "close": _num(prices[3]),
            "vol": _num(volume) if volume is not None and volume > 0 else None, "source": "新浪财经"}


def parse_sina_oil(text: str) -> list[dict]:
    """GlobalFuturesService JSONP: ``var _OIL=([{"date","open","high","low","close","volume",...}]);``."""
    start, end = text.find("(["), text.rfind("])")
    if start < 0 or end < start:
        raise IngestError("新浪布伦特原油日线不是预期的 JSONP")
    try:
        items = json.loads(text[start + 1:end + 1])
    except ValueError as exc:
        raise IngestError("新浪布伦特原油日线无法解析") from exc
    rows = []
    for item in items:
        if not isinstance(item, dict):
            raise IngestError("新浪布伦特原油日线的记录格式不对")
        row = _bar("OIL", item.get("date"), item.get("open"), item.get("high"), item.get("low"),
                   item.get("close"), item.get("volume"))
        if row:
            rows.append(row)
    return _unique(rows, ("ts_code", "trade_date"))


def parse_sina_btc(payload) -> list[dict]:
    """BtcService.getDayKLine: ``result.data`` is ``date,open,low,high,close,volume,amount`` joined by ``|``."""
    result = payload.get("result") if isinstance(payload, dict) else None
    status = (result or {}).get("status") if isinstance(result, dict) else None
    if not isinstance(status, dict) or status.get("code") != 0 or not isinstance(result.get("data"), str):
        raise IngestError("新浪比特币日线接口没有成功返回")
    rows = []
    for line in result["data"].split("|"):
        parts = line.split(",")
        if len(parts) < 5:
            continue
        day, open_, low, high, close = parts[:5]
        row = _bar("BTCUSD", day, open_, high, low, close, parts[5] if len(parts) > 5 else None)
        if row:
            rows.append(row)
    return _unique(rows, ("ts_code", "trade_date"))


def _global_asset_daily(client, dataset_id, params, start, end, cancelled):
    codes = [code for code in GLOBAL_ASSETS if params.get("ts_code") in (None, "", code)]
    rows = []
    for code in codes:
        url = SINA_OIL_URL if code == "OIL" else SINA_BTC_URL
        response = client._send(dataset_id, "GET", url, cancelled=cancelled, headers={"Referer": SINA_REFERER})
        _require(response, "新浪财经")
        text = _text_response(response)
        if code == "OIL":
            parsed = parse_sina_oil(text)
        else:
            try:
                parsed = parse_sina_btc(json.loads(text))
            except ValueError as exc:
                raise RequestError("新浪比特币日线不是 JSON", retryable=True, stop_dataset=True) from exc
        rows += _clip(parsed, "trade_date", start, end)
    return rows


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()


def sina_flash_url(page: int) -> str:
    return SINA_FLASH_URL + "?" + urlencode({"page": page, "page_size": FLASH_PAGE_SIZE, "zhibo_id": 152,
                                             "tag_id": FLASH_TAG_ID, "dire": "f", "dpc": 1, "type": 0})


def parse_sina_flash(payload) -> list[dict]:
    """Rows of zhibo ``feed.list``: id, ``create_time`` (Beijing time), ``rich_text`` (【title】body), tags, docurl."""
    result = payload.get("result") if isinstance(payload, dict) else None
    status = (result or {}).get("status") if isinstance(result, dict) else None
    data = result.get("data") if isinstance(result, dict) else None
    feed = data.get("feed") if isinstance(data, dict) else None
    if not isinstance(status, dict) or status.get("code") != 0 or not isinstance(feed, dict):
        raise IngestError("新浪 7×24 快讯接口没有成功返回")
    items = feed.get("list")
    if not isinstance(items, list):
        raise IngestError("新浪 7×24 快讯没有列表")
    rows = []
    for item in items:
        if not isinstance(item, dict) or item.get("is_delete") not in (0, "0", None):
            continue
        stamp = str(item.get("create_time") or "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", stamp) or not item.get("id"):
            raise IngestError("新浪 7×24 快讯的编号或时间格式不对")
        text = _plain(str(item.get("rich_text") or ""))
        if not text:
            continue
        match = re.match(r"【([^】]{1,120})】\s*(.*)", text)
        title, body = (match.group(1), match.group(2)) if match else (text[:FLASH_TITLE_CHARS], text)
        tags = [str(tag.get("name")) for tag in item.get("tag") or [] if isinstance(tag, dict) and tag.get("name")]
        url = str(item.get("docurl") or "")
        rows.append({"news_id": str(item["id"]), "pub_date": stamp[:10], "pub_time": stamp, "title": title,
                     "content": body[:FLASH_CONTENT_CHARS], "tags": ",".join(tags),
                     "url": url if url.startswith("https://") else None, "source": "新浪财经 7×24"})
    return _unique(rows, ("news_id",))


def _sina_flash(client, dataset_id, start, end, cancelled):
    rows = []
    for page in range(1, FLASH_MAX_PAGES + 1):
        url = sina_flash_url(page)
        response = client._send(dataset_id, "GET", url, cancelled=cancelled, headers={"Referer": SINA_REFERER})
        _require(response, "新浪财经")
        try:
            parsed = parse_sina_flash(json.loads(_text_response(response)))
        except ValueError as exc:
            raise RequestError("新浪 7×24 快讯不是 JSON", retryable=True, stop_dataset=True) from exc
        rows += parsed
        if not parsed or min(row["pub_date"] for row in parsed) < start.isoformat():
            # New items arriving while paging push rows onto the next page; the first copy wins.
            return list({row["news_id"]: row for row in reversed(_clip(rows, "pub_date", start, end))}.values())
    raise IngestError(f"新浪 7×24 快讯最多往前翻 {FLASH_MAX_PAGES} 页，到不了 {start.isoformat()}")


def query_market(client, dataset_id, api_name, profile, params, cancelled):
    """Return rows for a dashboard market dataset, or None when another module owns it."""
    if api_name not in MARKET_DATASET_IDS:
        return None
    start, end = _span(params)
    if api_name == "cn_repo_fixing":
        return _repo_fixing(client, dataset_id, start, end, cancelled)
    if api_name == "global_asset_daily":
        return _global_asset_daily(client, dataset_id, params, start, end, cancelled)
    if api_name == "sina_flash_news":
        return _sina_flash(client, dataset_id, start, end, cancelled)
    raise IngestError(f"未实现的市场数据集 {dataset_id}")
