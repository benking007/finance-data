"""Read through two upstream providers and the latest local snapshots."""

from datetime import datetime, timezone
from threading import BoundedSemaphore
from time import monotonic

import httpx
from sqlalchemy.exc import SQLAlchemyError

from .ingest import IngestError
from .realtime import (
    REALTIME_DATASETS, REALTIME_INTERVAL as PLATFORM_REFRESH_SECONDS, fetch_realtime, read_realtime, realtime_tables,
)
from .realtime_flow_health import last_failure
from .realtime_tencent import DELAYED_INDEX_STALE_SECONDS, DELAYED_INDEXES, GLOBAL_INDEX_ALIASES


STALE_SECONDS = 2 * PLATFORM_REFRESH_SECONDS
TUSHARE_QUERY_SECONDS = 3


class RealtimeUnavailable(RuntimeError):
    """No requested instrument had an available quote."""


def _instant(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def _quote(row, code, layer, *, now, stale_seconds=STALE_SECONDS):
    if not row or row.get("ts_code") != code:
        return None
    source_time = _instant(row.get("source_time"))
    collected_at = _instant(row.get("collected_at"))
    if collected_at is None:
        return None
    age = (now - (source_time or collected_at)).total_seconds()
    return {
        **row,
        "source": (row.get("source") or "internet") if layer == "internet" else layer,
        "source_layer": layer,
        "source_time": row.get("source_time") if source_time is not None else None,
        "age_seconds": max(0, int(age)),
        "stale": age > stale_seconds or age < -30,
    }


class RealtimeQuery:
    def __init__(self, store, internet, tushare, us_quotes=None):
        self.store = store
        self.internet = internet
        self.tushare = tushare
        self.us_quotes = us_quotes
        self._live_slots = BoundedSemaphore(8)

    def quotes(self, dataset_id, codes, *, allow_tushare=False):
        found = {}
        fallback = {}

        def pending():
            return tuple(code for code in codes if code not in found)

        def stale_after(code):
            if dataset_id == "rt_global_idx" and GLOBAL_INDEX_ALIASES.get(code, code) in DELAYED_INDEXES:
                return DELAYED_INDEX_STALE_SECONDS
            return STALE_SECONDS

        def add(rows, layer, *, keep_stale=False):
            now = datetime.now(timezone.utc)
            for code in pending():
                quote = _quote(rows.get(code), code, layer, now=now, stale_seconds=stale_after(code))
                if quote is None:
                    continue
                if layer == "platform" and quote["stale"]:
                    # Leave this code pending until any permitted direct read finishes.
                    fallback[code] = quote
                elif keep_stale or not quote["stale"]:
                    found[code] = quote

        # rt_us_k has no stored snapshot, so its only quote is the direct one, stale or not
        # (outside US hours it is the last print). Other restricted tables serve the stored snapshot.
        if dataset_id == "rt_us_k" and self.us_quotes is not None:
            try:
                add(self.us_quotes.fetch(codes), "internet", keep_stale=True)
            except (httpx.HTTPError, OSError, ValueError):
                pass
        live = dataset_id in REALTIME_DATASETS
        # Default reads stay on internet quotes and the platform snapshot.
        # Tushare penetration is a separate per-user permission.
        if live and self.internet is not None and self._live_slots.acquire(blocking=False):
            try:
                try:
                    add(self.internet.fetch(dataset_id, pending()), "internet")
                except (httpx.HTTPError, OSError, ValueError):
                    pass
            finally:
                self._live_slots.release()
        if self.store is not None and dataset_id in realtime_tables and (codes_needed := pending()):
            aliases = GLOBAL_INDEX_ALIASES if dataset_id == "rt_global_idx" else {}
            stored_as = {code: aliases.get(code, code) for code in codes_needed}
            try:
                rows = read_realtime(self.store, dataset_id, tuple(dict.fromkeys(stored_as.values())))
                add({code: {**rows[stored], "ts_code": code} for code, stored in stored_as.items() if stored in rows},
                    "platform")
            except (SQLAlchemyError, OSError):
                pass
        # Reserve the shared token's hourly convertible-bond quota for market snapshots.
        if (allow_tushare and live and dataset_id != "rt_cb_k" and self.tushare is not None
                and (codes_needed := pending()) and self._live_slots.acquire(blocking=False)):
            try:
                try:
                    deadline = monotonic() + TUSHARE_QUERY_SECONDS
                    rows = fetch_realtime(self.tushare, dataset_id, codes_needed,
                                          cancelled=lambda: monotonic() >= deadline)
                    add(rows, "tushare")
                except (IngestError, httpx.HTTPError, OSError, ValueError):
                    pass
            finally:
                self._live_slots.release()
        for code, snapshot in fallback.items():
            found.setdefault(code, snapshot)
        if not found:
            raise RealtimeUnavailable("指定标的暂无可用实时行情")
        missing = list(pending())
        failure = last_failure(self.store, dataset_id)
        return {"dataset_id": dataset_id, "status": "partial" if missing else "complete",
                **({"last_failure": failure} if failure else {}),
                "rows": [found[code] for code in codes if code in found], "missing_codes": missing,
                "platform_refresh_seconds": PLATFORM_REFRESH_SECONDS}
