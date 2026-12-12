"""Sina Finance quotes for Brent crude and Bitcoin (``rt_global_quote``).

``hq.sinajs.cn`` serves ``hf_OIL`` (ICE Brent, the same layout as the ``jin.js`` ``hf_`` entries)
and ``btc_btcbtcusd`` (Sina's Bitcoin–US dollar index) in one request. When Sina does not answer,
Brent falls back to the ``hf_OIL`` entry of ``jin.js``, the source ``rt_precious`` already uses.
The table is restricted like ``rt_precious``: it stays out of the public docs and is served only to
accounts with a dataset grant.
"""

from datetime import datetime, timezone
import logging
import os
import re

import httpx
from sqlalchemy.exc import SQLAlchemyError

from . import ops_log
from .realtime import RESTRICTED_REALTIME, _source_stamp, _utc_stamp, write_realtime
from .realtime_precious import JIN_URL, _at, _change, _failure, _jin_row, _positive, _range, _round, parse_jin


LOGGER = logging.getLogger(__name__)

DATASET_ID = "rt_global_quote"
SINA_HQ_URL = "https://hq.sinajs.cn/list="
SINA_REFERER = "https://finance.sina.com.cn/"
TIMEOUT = 5.0
GLOBAL_QUOTES = {"OIL": "hf_OIL", "BTCUSD": "btc_btcbtcusd"}
CLOCK = re.compile(r"\d{2}:\d{2}:\d{2}")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def global_quote_enabled():
    return os.getenv("FINANCEDB_GLOBAL_QUOTE_REALTIME", "").strip() == "1"


def _btc_row(code, values, collected_at):
    """btc_ entries: 0 time, 3 previous close, 5 open, 6 high, 7 low, 8 current, 11 date (Beijing time)."""
    current = _positive(_at(values, 8))
    if len(values) < 12 or current is None:
        return None
    last_close = _positive(_at(values, 3))
    high, low = _range(current, _positive(_at(values, 6)), _positive(_at(values, 7)))
    change, percent = _change(current, last_close)
    day = values[11] if DAY.fullmatch(values[11] or "") else None
    clock = values[0] if CLOCK.fullmatch(values[0] or "") else None
    return {"ts_code": code, "current_price": round(current, 4), "last_close": _round(last_close),
            "change": change, "change_percent": percent, "open": _round(_positive(_at(values, 5))),
            "high": _round(high), "low": _round(low), "date": day, "update_time": clock,
            "source": "新浪财经",
            "source_time": _source_stamp(f"{day}T{clock}") if day and clock else None,
            "collected_at": collected_at}


def global_quote_rows(sina_text, jin_text, *, observed):
    collected_at = _utc_stamp(observed)
    sina, jin = parse_jin(sina_text), parse_jin(jin_text)
    rows = {}
    oil = _jin_row("OIL", sina.get("hf_OIL", []), collected_at)
    if oil:
        oil["source"] = "新浪财经"
    else:
        oil = _jin_row("OIL", jin.get("hf_OIL", []), collected_at)
        if oil:
            oil["source"] = "黄金价格网 jin.js（新浪回退）"
    if oil:
        rows["OIL"] = oil
    btc = _btc_row("BTCUSD", sina.get("btc_btcbtcusd", []), collected_at)
    if btc:
        rows["BTCUSD"] = btc
    return rows


def _get(client, label, url, errors, **kwargs):
    try:
        response = client.get(url, timeout=TIMEOUT, **kwargs)
        response.raise_for_status()
        return response.content.decode("gb18030", "replace")
    except (httpx.HTTPError, OSError) as exc:
        errors.append(f"{label} {_failure(exc)}")
        LOGGER.warning("Global quote realtime source %s failed: %s", label, _failure(exc), extra={"ops_log": False})
        host, path = ops_log.upstream(url)
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        ops_log.emit("realtime.source_failed", "WARN", kind="realtime", dataset_id=DATASET_ID, source=label,
                     upstream_host=host, upstream_path=path, http_status=status, phase="fetch",
                     message=f"原油、比特币实时来源 {label} 请求失败：{_failure(exc)}", **ops_log.error_fields(exc))
        return ""


def update_global_quote(store, *, transport=None, now=None):
    """Refresh rt_global_quote once and return its report. Bitcoin trades around the clock, so the
    operations loop runs this whenever it is switched on."""
    observed = now or datetime.now(timezone.utc)
    errors = []
    with httpx.Client(transport=transport, follow_redirects=False,
                      headers={"User-Agent": "Mozilla/5.0 financedb"}) as client:
        sina = _get(client, "新浪财经", SINA_HQ_URL + ",".join(GLOBAL_QUOTES.values()), errors,
                    headers={"Referer": SINA_REFERER})
        rows = global_quote_rows(sina, "", observed=observed)
        if "OIL" not in rows:
            rows = global_quote_rows(sina, _get(client, "jin.js", JIN_URL, errors), observed=observed)
    report = {"id": DATASET_ID, "title": RESTRICTED_REALTIME[DATASET_ID]}
    try:
        write_realtime(store, DATASET_ID, rows)
    except SQLAlchemyError:
        return report | {"status": "failed", "rows": 0, "message": "实时快照数据库操作失败"}
    missing = [code for code in GLOBAL_QUOTES if code not in rows]
    status = "complete" if not missing else "partial" if rows else "failed"
    message = "；".join(part for part in (f"缺少 {', '.join(missing)}" if missing else None, *errors) if part) or None
    return report | {"status": status, "rows": len(rows), "message": message}
