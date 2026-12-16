"""On-demand, title-only view of the same Sina focus feed as the offline dataset."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
from time import monotonic

import httpx

from .ingest import IngestError, SHANGHAI
from .official_market import FLASH_PAGE_SIZE, SINA_ARTICLE_URL, SINA_REFERER, parse_sina_flash, sina_flash_url


LOGGER = logging.getLogger(__name__)
CACHE_SECONDS = 20
TIMEOUT = 4
MAX_RESPONSE_BYTES = 1024 * 1024


class HeadlinesUnavailable(Exception):
    pass


class LiveHeadlines:
    """One bounded lookup per process and interval, including unsuccessful lookups."""

    def __init__(self, *, transport=None, clock=monotonic):
        self._transport = transport
        self._clock = clock
        self._lock = asyncio.Lock()
        self._until = 0
        self._page = None

    async def latest(self):
        async with self._lock:
            if self._clock() >= self._until:
                try:
                    async with asyncio.timeout(TIMEOUT):
                        self._page = await self._fetch()
                except (httpx.HTTPError, OSError, ValueError, TypeError, RecursionError, IngestError) as exc:
                    LOGGER.warning("Sina focus feed unavailable: %s", type(exc).__name__)
                    self._page = None
                self._until = self._clock() + CACHE_SECONDS
            if self._page is None:
                raise HeadlinesUnavailable
            return self._page

    async def _fetch(self):
        # An isolated client never inherits account credentials or cookies from an earlier read.
        raw = bytearray()
        async with httpx.AsyncClient(transport=self._transport, timeout=TIMEOUT, trust_env=False,
                                     follow_redirects=False) as client:
            async with client.stream("GET", sina_flash_url(1), headers={"Referer": SINA_REFERER}) as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise ValueError("Sina feed exceeds size limit")
                    raw.extend(chunk)
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("gb18030")
        parsed = parse_sina_flash(json.loads(text))
        if not 0 < len(parsed) <= FLASH_PAGE_SIZE:
            raise ValueError("Unexpected Sina feed size")
        checked = datetime.now(timezone.utc).replace(microsecond=0)
        rows = []
        for row in sorted(parsed, key=lambda r: r["pub_time"], reverse=True):
            stamp = datetime.strptime(row["pub_time"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=SHANGHAI)
            if stamp > checked + timedelta(seconds=30) or not row["title"].strip():
                raise ValueError("Invalid Sina headline")
            url = row["url"] or ""
            rows.append({"news_id": row["news_id"], "pub_date": row["pub_date"], "pub_time": row["pub_time"],
                         "title": row["title"], "url": url if SINA_ARTICLE_URL.fullmatch(url) else None})
        return {"dataset_id": "sina_flash_news", "checked_at": checked.isoformat().replace("+00:00", "Z"),
                "rows": rows}
