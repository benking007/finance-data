"""Tencent qt.gtimg.cn quotes for Hong Kong and US indices and US stocks.

Same source as fin-data ``/api/v1/realtime/quotes`` (``realtime_quotes.py``),
approved for this database on 2026-12-09 on the same terms as ``rt_precious``:
both tables stay out of the public docs and are served only to accounts with a
dataset grant.

- ``rt_global_idx`` has a fixed list of indices, refreshed by the operations
  realtime loop.
- ``rt_us_k`` is not polled. The public API requests the codes it is asked for
  and keeps each answer for ``US_CACHE_SECONDS``.

Tencent reports the quote time in the market's own clock: Hong Kong quotes in
Hong Kong time, US quotes in New York time (fin-data read both as Beijing time,
which puts US quotes 12 or 13 hours early).
"""

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import logging
import math
import os
import re
from threading import BoundedSemaphore, Lock
from time import monotonic
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy.exc import SQLAlchemyError

from .ingest import SHANGHAI
from .realtime import RESTRICTED_REALTIME, _utc_stamp, write_realtime


LOGGER = logging.getLogger(__name__)

TENCENT_URL = "https://qt.gtimg.cn/q="
TIMEOUT = 5.0
MAX_RESPONSE_BYTES = 256 * 1024
FUTURE_TOLERANCE = timedelta(seconds=30)
US_CACHE_SECONDS = 30
US_CACHE_SIZE = 4096
US_CONCURRENT_REQUESTS = 4
# Tencent serves the S&P 500 as usINX; usSPX returns nothing.
GLOBAL_INDEXES = {"HSI": "hkHSI", "HSTECH": "hkHSTECH", "HSCEI": "hkHSCEI",
                  "NDX": "usNDX", "SPX": "usINX", "DJI": "usDJI", "IXIC": "usIXIC"}
# Other names for indices already on the list. They are answered from the same stored row and never
# sent to Tencent, where usDJIA, usINDU and usCOMP are an ETF and two stocks (checked 2026-12-09).
GLOBAL_INDEX_ALIASES = {"DJIA": "DJI", "INDU": "DJI", "COMP": "IXIC", "GSPC": "SPX", "INX": "SPX"}
# Tencent's Hong Kong index quotes run about 15 minutes behind; the user accepted them as live
# on 2026-12-09, so they turn stale only after 20 minutes. US indices keep the default rule.
DELAYED_INDEXES = frozenset({"HSI", "HSTECH", "HSCEI"})
DELAYED_INDEX_STALE_SECONDS = 20 * 60
MARKET_ZONES = {"hk": ZoneInfo("Asia/Hong_Kong"), "us": ZoneInfo("America/New_York")}
US_CODE = re.compile(r"[A-Z][A-Z0-9]{0,9}(?:[.-][A-Z0-9]{1,4})?", re.ASCII)
ASSIGNMENT = re.compile(r'^[ \t]*v_([A-Za-z0-9._-]+)="([^"\r\n]*)";?[ \t]*\r?$', re.MULTILINE)
PRICE_FIELDS = {"close": 3, "pre_close": 4, "open": 5, "high": 33, "low": 34}
US_VOLUME_FIELDS = {"vol": 6, "amount": 37}
TIME_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y%m%d%H%M%S")


def tencent_enabled():
    return os.getenv("FINANCEDB_TENCENT_REALTIME", "").strip() == "1"


def global_index_open(now):
    """Hong Kong and US index sessions, with US after-close prints, fall between Monday 06:00 and
    Saturday 08:00 Beijing time."""
    local = now.astimezone(SHANGHAI)
    weekday, hour = local.weekday(), local.hour
    return (weekday == 0 and hour >= 6) or 1 <= weekday <= 4 or (weekday == 5 and hour < 8)


def _number(value, *, positive):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0 or (positive and number == 0):
        return None
    return number


def quote_time(symbol, value):
    zone = MARKET_ZONES.get(symbol[:2])
    if zone is None:
        return None
    for date_format in TIME_FORMATS:
        try:
            return datetime.strptime(value.strip(), date_format).replace(tzinfo=zone)
        except ValueError:
            continue
    return None


def _echoes(symbol, reported):
    """Tencent echoes the symbol with an exchange suffix (AAPL.OQ, BRK.B.N) or a leading dot (.NDX)."""
    expected = symbol[2:].upper()
    reported = reported.strip().upper().lstrip(".")
    return reported == expected or reported.startswith(expected + ".")


def parse_quotes(payload, symbols, *, observed, volume=False, name=False):
    """Map ``v_<symbol>="..."`` lines back to the requested codes; ``symbols`` is {symbol: code}."""
    rows = {}
    collected_at = _utc_stamp(observed)
    for match in ASSIGNMENT.finditer(payload or ""):
        code = symbols.get(match[1])
        fields = match[2].split("~")
        if code is None or len(fields) <= 34 or not _echoes(match[1], fields[2]):
            continue
        reported_at = quote_time(match[1], fields[30])
        prices = {key: _number(fields[index], positive=True) for key, index in PRICE_FIELDS.items()}
        if reported_at is None or reported_at > observed + FUTURE_TOLERANCE or prices["close"] is None:
            continue
        row = {"ts_code": code, **prices}
        if name:
            row["name"] = fields[1].strip()[:128] or None
        if volume:
            row.update({key: _number(fields[index], positive=False) if index < len(fields) else None
                        for key, index in US_VOLUME_FIELDS.items()})
        rows[code] = row | {"source_time": _utc_stamp(reported_at), "collected_at": collected_at,
                            "source": "tencent"}
    return rows


def _read(client, url):
    with client.stream("GET", url, timeout=TIMEOUT) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes():
            if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                raise ValueError("腾讯行情响应过大")
            data.extend(chunk)
    return data.decode("gb18030", "replace")


def _failure(exc):
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    detail = str(exc).strip()
    return f"{type(exc).__name__}: {detail[:160]}" if detail else type(exc).__name__


def _client(transport):
    return httpx.Client(transport=transport, follow_redirects=False, headers={"User-Agent": "Mozilla/5.0 financedb"})


def update_global_index(store, *, transport=None, now=None):
    """Refresh rt_global_idx once and return its report."""
    observed = now or datetime.now(timezone.utc)
    report = {"id": "rt_global_idx", "title": RESTRICTED_REALTIME["rt_global_idx"]}
    symbols = {symbol: code for code, symbol in GLOBAL_INDEXES.items()}
    error = None
    try:
        with _client(transport) as client:
            payload = _read(client, TENCENT_URL + ",".join(symbols))
    except (httpx.HTTPError, OSError, ValueError) as exc:
        error, payload = f"腾讯行情 {_failure(exc)}", ""
        LOGGER.warning("Global index realtime source failed: %s", _failure(exc))
    rows = parse_quotes(payload, symbols, observed=observed, name=True)
    try:
        write_realtime(store, "rt_global_idx", rows)
    except SQLAlchemyError:
        return report | {"status": "failed", "rows": 0, "message": "实时快照数据库操作失败"}
    missing = [code for code in GLOBAL_INDEXES if code not in rows]
    status = "complete" if not missing else "partial" if rows else "failed"
    message = "；".join(part for part in (f"缺少 {', '.join(missing)}" if missing else None, error) if part) or None
    return report | {"status": status, "rows": len(rows), "message": message}


class UsQuotes:
    """Per-request rt_us_k quotes with a short per-code cache, so repeated reads do not reach Tencent."""

    def __init__(self, *, transport=None, ttl=US_CACHE_SECONDS, clock=monotonic):
        self._client = _client(transport)
        self._ttl = ttl
        self._clock = clock
        self._cache = OrderedDict()
        self._lock = Lock()
        self._slots = BoundedSemaphore(US_CONCURRENT_REQUESTS)

    def close(self):
        self._client.close()

    def fetch(self, codes):
        started = self._clock()
        found, needed = {}, []
        with self._lock:
            for code in codes:
                cached = self._cache.get(code)
                if cached is not None and started - cached[0] < self._ttl:
                    if cached[1] is not None:
                        found[code] = cached[1]
                else:
                    needed.append(code)
        symbols = {f"us{code}": code for code in needed if US_CODE.fullmatch(code)}
        if not symbols or not self._slots.acquire(timeout=TIMEOUT):
            return found
        try:
            payload = _read(self._client, TENCENT_URL + ",".join(symbols))
        except (httpx.HTTPError, OSError, ValueError) as exc:
            LOGGER.warning("US realtime source failed: %s", _failure(exc))
            return found
        finally:
            self._slots.release()
        rows = parse_quotes(payload, symbols, observed=datetime.now(timezone.utc), volume=True)
        fetched = self._clock()
        with self._lock:
            # Codes Tencent does not know are cached as misses too.
            for code in symbols.values():
                self._cache[code] = (fetched, rows.get(code))
                self._cache.move_to_end(code)
            while len(self._cache) > US_CACHE_SIZE:
                self._cache.popitem(last=False)
        return found | rows
