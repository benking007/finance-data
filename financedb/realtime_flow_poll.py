"""Per-source pacing for the two Eastmoney flow snapshots in the realtime worker."""

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from math import ceil
from time import monotonic

import httpx

from . import ops_log
from .ingest import SHANGHAI
from .realtime import RESTRICTED_REALTIME
from .realtime_flow_health import FLOW_TABLES, record_attempt


FLOW_INTERVAL = 180
BACKOFF = (300, 600, 1200, 1800)


def flow_failure(exc, now=None):
    """Keep status and delay, never a request URL, response body or raw header."""
    if isinstance(exc, ValueError):
        return {"message": f"东方财富 {str(exc)[:160]}"}
    if not isinstance(exc, httpx.HTTPStatusError):
        return {"message": f"东方财富 {type(exc).__name__}", "network_error": True}
    status = exc.response.status_code
    fields = {"message": f"东方财富 HTTP {status}", "http_status": status}
    value = exc.response.headers.get("Retry-After", "").strip()
    if not value:
        return fields
    if value.isascii() and value.isdecimal() and len(value) <= 10:
        fields["retry_after_seconds"] = int(value)
    else:
        try:
            delay = parsedate_to_datetime(value) - (now or datetime.now(timezone.utc))
            fields["retry_after_seconds"] = max(0, ceil(delay.total_seconds()))
        except (TypeError, ValueError, OverflowError):
            pass
    return fields


class FlowPoll:
    """One worker owns both schedules. A 429 pauses both paths on the same host."""

    def __init__(self):
        self.due = {}
        self.failures = dict.fromkeys(FLOW_TABLES, 0)

    def remaining(self, now):
        return min((self.due.get(key, now) - now).total_seconds() for key in FLOW_TABLES)

    def _schedule(self, report, started, finished):
        key = report["id"]
        # A successful HTTP response with yesterday's data just before the open
        # must not carry yesterday's transport backoff into today's session.
        unavailable = report.get("http_status") or report.get("network_error")
        self.failures[key] = self.failures[key] + 1 if unavailable else 0
        next_at = started + timedelta(seconds=FLOW_INTERVAL)
        if unavailable:
            seconds = BACKOFF[min(self.failures[key], len(BACKOFF)) - 1]
            next_at = finished + timedelta(seconds=max(seconds, report.get("retry_after_seconds", 0)))
            # Leave a chance to collect the final print, without bypassing an upstream cooldown.
            if report.get("http_status") != 429 and not report.get("retry_after_seconds"):
                for hour, minute in ((11, 30), (15, 0)):
                    close = finished.replace(hour=hour, minute=minute, second=0, microsecond=0)
                    # A response (or the start of the second request) can cross the
                    # bell. sector_flow_open includes the whole 11:35 / 15:05 minute.
                    probe = max(close, finished + timedelta(seconds=FLOW_INTERVAL))
                    if probe < next_at and probe < close + timedelta(minutes=6):
                        next_at = probe
                        break
        self.due[key] = next_at
        if report.get("http_status") == 429:
            for other in FLOW_TABLES:
                self.due[other] = max(self.due.get(other, next_at), next_at)

    def collect(self, store, sources, cancelled, manual):
        reports = []
        for key, update in sources:
            if cancelled():
                break
            started = datetime.now(SHANGHAI)
            due = self.due.get(key, started)
            if due > started:
                if manual or (reports and reports[-1].get("http_status") == 429):
                    message = f"东财资金流采集间隔未到，预计 {due:%m-%d %H:%M:%S}（北京）后可重试。"
                    ops_log.emit("realtime.flow_deferred", kind="realtime", dataset_id=key,
                                 status="quota_wait", message=message, detail={"next_eligible_at": due.isoformat()})
                    reports.append({"id": key, "title": RESTRICTED_REALTIME[key], "status": "quota_wait",
                                    "rows": 0, "message": message})
                continue
            begin = monotonic()
            report = update(store)
            finished = datetime.now(SHANGHAI)
            self._schedule(report, started, finished)
            record_attempt(store, report)
            reports.append(report)
            ops_log.emit("realtime.flow_attempt", "WARN" if report["status"] == "failed" else "INFO", kind="realtime",
                         dataset_id=key, status=report["status"], rows_written=report["rows"],
                         http_status=report.get("http_status"), duration_ms=int((monotonic() - begin) * 1000),
                         message=report.get("message") or "东财资金流快照已更新",
                         detail={"normal_interval_seconds": FLOW_INTERVAL,
                                 "source_start": report.get("source_start"), "source_end": report.get("source_end"),
                                 "collected_at": report.get("collected_at"),
                                 "consecutive_transport_failures": self.failures[key],
                                 "delay_seconds": max(0, ceil((self.due[key] - finished).total_seconds())),
                                 "retry_after_seconds": report.get("retry_after_seconds"),
                                 "shared_cooldown": report.get("http_status") == 429,
                                 "next_eligible_at": self.due[key].isoformat()})
        return reports
