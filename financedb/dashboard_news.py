"""On-demand Sina focus headlines, separate from the dashboard's daily-series sync."""

from datetime import datetime, timedelta, timezone
import logging
from threading import Lock

import httpx

from .dashboard_data import NEWS_KEYWORDS, UpstreamError, news_matches
from .dashboard_metal_drivers import focus_headlines, metal_headlines


SOURCE = "sina_flash_news"
LOGGER = logging.getLogger(__name__)
POLL_SECONDS = 30
BEIJING = timezone(timedelta(hours=8))


def _read_page(page, now):
    if not isinstance(page, dict) or page.get("dataset_id") != SOURCE:
        raise ValueError("unexpected feed")
    checked = datetime.fromisoformat(str(page.get("checked_at")))
    if not checked.tzinfo or not -30 <= now - checked.timestamp() <= 2 * POLL_SECONDS:
        raise ValueError("invalid feed timestamp")
    rows = page.get("rows")
    if not isinstance(rows, list) or not 0 < len(rows) <= 100:
        raise ValueError("missing feed rows")
    seen, latest = set(), ""
    for row in rows:
        if (not isinstance(row, dict) or not row.get("news_id") or not isinstance(row.get("title"), str)
                or not row["title"].strip() or str(row["news_id"]) in seen):
            raise ValueError("invalid headline")
        seen.add(str(row["news_id"]))
        stamp = str(row.get("pub_time"))
        published = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BEIJING)
        if published > checked + timedelta(seconds=30) or row.get("pub_date") != stamp[:10]:
            raise ValueError("invalid publication time")
        latest = max(latest, stamp)
    return rows, checked, latest


def asset_headlines(rows, reason=None):
    return {key: {"items": news_matches(rows, words), "reason": reason}
            for key, words in NEWS_KEYWORDS.items()}


class DashboardNews:
    """One feed per dashboard process. A page view never starts an ingestion job."""

    def __init__(self, service):
        self.service = service
        self._lock = Lock()
        self._next = 0
        self._blocked = False
        self._rows = []
        self._latest = self._checked = self._cached = None

    @property
    def blocked(self):
        return self._blocked or not self.service._granted(SOURCE)

    def _deny(self, view):
        self._blocked = True
        self._rows = []
        self._latest = self._checked = None
        denied = {"status": "forbidden", "checkedAt": None, "sourceLatest": None,
                  "newsReason": "看板暂时无权读取新浪快讯"}
        self._cached = {"metals": {**denied, "news": []}, "assets": {**denied, "assets": {}}}
        return self._cached[view]

    def read(self, view="metals"):
        # Separate from the offline refresh lock. Waiters share the result, including a failed attempt.
        with self._lock:
            service = self.service
            if not service._granted(SOURCE):
                return self._deny(view)
            now = service.clock()
            if now < self._next and self._cached:
                return self._cached[view]
            self._next = now + POLL_SECONDS
            reason = None
            try:
                page = service.client.latest_headlines()
                rows, checked, latest = _read_page(page, service.clock())
                if self._latest and (latest < self._latest or checked < self._checked):
                    raise ValueError("older feed replica")
                self._rows, self._checked, self._latest = rows, checked, latest
                self._blocked = False
            except (UpstreamError, httpx.HTTPError, ValueError, OverflowError) as exc:
                status = exc.status if isinstance(exc, UpstreamError) else None
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    self._blocked = True
                if status == 429:
                    self._next = now + max(POLL_SECONDS, min(getattr(exc, "retry_after", None) or 60, 86400))
                    reason = "快讯请求受限，稍后自动重试"
                else:
                    reason = "新浪快讯刷新失败，稍后自动重试"
                LOGGER.warning("dashboard.news dataset=%s status=%s http_status=%s error=%s retry_seconds=%d",
                               SOURCE, "forbidden" if self.blocked else "stale",
                               status if isinstance(status, int) else None, type(exc).__name__, self._next - now,
                               extra={"ops_log": False})
            else:
                LOGGER.info("dashboard.news dataset=%s status=ok checked_at=%s source_latest=%s rows=%d",
                            SOURCE, checked.isoformat(), latest, len(rows))
            if self.blocked:
                # Also covers the offline catalog changing while the request was in flight.
                return self._deny(view)
            through = datetime.fromtimestamp(service.clock(), BEIJING).replace(tzinfo=None)
            rows = focus_headlines(service, self._rows, through=through)
            news = metal_headlines(rows)
            shared = {
                "status": "stale" if reason else "ok",
                "checkedAt": self._checked.isoformat() if self._checked else None,
                "sourceLatest": self._latest,
            }
            self._cached = {
                "metals": {**shared, "news": news, "newsReason": reason or (None if news else "近一周暂无匹配的焦点快讯")},
                "assets": {**shared, "assets": asset_headlines(rows), "newsReason": reason},
            }
            return self._deny(view) if self.blocked else self._cached[view]
