"""Optional five-minute ETF turnover shapes, sampled via the dashboard's public API."""

from datetime import datetime, timedelta, timezone
import logging
import math
import os
import re
import sqlite3

import httpx

from .dashboard_calendars import read_calendars
from .dashboard_data import UpstreamError


BEIJING = timezone(timedelta(hours=8))
HISTORY = "tracker:etf_curves_v1"
WORKING = "tracker:etf_samples_v1"
KEEP_DAYS = 30
# 09:35 ... 11:30, 13:05 ... 15:00. Every cell is the day's cumulative turnover.
MINUTES = (*range(575, 691, 5), *range(785, 901, 5))
LOGGER = logging.getLogger(__name__)


def _point(row, now, target):
    """Only a real market timestamp can align the cumulative amount to a grid point."""
    if row.get("stale") or isinstance(row.get("amount"), bool):
        return None
    try:
        stamp = datetime.fromisoformat(row.get("source_time"))
        if not stamp.tzinfo:
            return None
        stamp = stamp.astimezone(BEIJING)
        amount = float(row.get("amount"))
    except (ValueError, TypeError, OverflowError):
        return None
    if (not math.isfinite(amount) or amount < 0 or stamp.date() != target.date()
            or abs((target - stamp).total_seconds()) > 120 or not -30 <= (now - stamp).total_seconds() <= 120):
        return None
    # Do not mistake the last pre-auction print for the final daily denominator.
    if (target.hour, target.minute) in ((11, 30), (15, 0)) and stamp < target:
        return None
    return amount


class TrackerCurves:
    """Single writer. Publish only complete individual ETF days; never interpolate gaps."""

    def __init__(self, client, cache, codes):
        self.client, self.cache = client, cache
        self.codes = tuple(codes)
        if (any(not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", c) for c in self.codes)
                or len({c[:6] for c in self.codes}) != len(self.codes)):
            raise ValueError("跟踪器需要唯一的沪深 ETF 代码")
        self.enabled = bool(self.codes) and os.getenv("FINANCEDB_TRACKER_INTRADAY", "").strip() == "1"
        stored = (cache.snapshot(HISTORY) or {}) if self.enabled else {}
        numbers = {c[:6] for c in self.codes}
        self._history = {day: {c: points for c, points in curves.items() if c in numbers}
                         for day, curves in stored.items() if numbers.intersection(curves)}
        self._samples = (cache.snapshot(WORKING) or {}) if self.enabled else {}
        self._denied = None

    def data(self):
        """Return dates as YYYYMMDD and ETF keys without exchange suffixes."""
        return self._history

    def _clear(self, slot):
        self._history, self._samples, self._denied = {}, {}, slot
        self.cache.save_snapshot(HISTORY, {})
        self.cache.save_snapshot(WORKING, {})

    def _publish(self, day):
        curves = {}
        for code in self.codes:
            values = self._samples.get(code, {}).get("points", [])
            if len(values) != len(MINUTES) or None in values or values[-1] <= 0:
                continue
            if any(a > b for a, b in zip(values, values[1:])):
                continue
            curves[code[:6]] = [round(value / values[-1], 7) for value in values]
        if curves:
            updated = {**self._history, day: curves}
            updated = {key: updated[key] for key in sorted(updated)[-KEEP_DAYS:]}
            self.cache.save_snapshot(HISTORY, updated)
            self._history = updated

    def sample(self, now, stop=None):
        if not self.enabled:
            return
        now = now.astimezone(BEIJING)
        minute = now.hour * 60 + now.minute
        end = minute - minute % 5
        if now.weekday() >= 5 or end not in MINUTES:
            return
        target = now.replace(minute=end % 60, second=0, microsecond=0)
        if (now - target).total_seconds() > 120:
            return
        day, pos = now.strftime("%Y%m%d"), MINUTES.index(end)
        if self._denied == (day, pos) or day < self._samples.get("day", ""):
            return
        if self._samples.get("day") != day:
            self._samples = {"day": day}
        wanted = [c for c in self.codes if c not in self._samples or self._samples[c]["points"][pos] is None]
        if not wanted:
            return
        sessions = read_calendars(self.cache)
        if any(sessions.get(venue, {}).get(now.date().isoformat()) is False for venue in ("SSE", "SZSE")):
            return
        accepted = {}
        for start in range(0, len(wanted), 20):
            if stop is not None and stop.is_set():
                return
            batch = wanted[start:start + 20]
            try:
                response = self.client.realtime("rt_etf_k", batch)
            except UpstreamError as exc:
                if exc.status in (401, 403, 404):
                    self._clear((day, pos))
                    return
                raise
            rows = response.get("rows") if isinstance(response, dict) else None
            if not isinstance(rows, list):
                continue
            seen = set()
            for row in rows:
                code = row.get("ts_code") if isinstance(row, dict) else None
                if code not in batch:
                    continue
                if code in seen:
                    accepted.pop(code, None)
                    continue
                seen.add(code)
                amount = _point(row, now, target)
                source = row.get("source") or row.get("source_layer") or "rt_etf_k"
                prior = self._samples.get(code)
                if amount is None or (prior and prior["source"] != source):
                    continue
                # Reject a lagging replica now so this slot can be retried in the same window.
                if prior and any(x is not None and x > amount for x in prior["points"][:pos]):
                    continue
                accepted[code] = (amount, source)
        if not accepted or (stop is not None and stop.is_set()):
            return
        for code, (amount, source) in accepted.items():
            item = self._samples.setdefault(code, {"source": source, "points": [None] * len(MINUTES)})
            item["points"][pos] = amount
        self.cache.save_snapshot(WORKING, self._samples)
        if pos == len(MINUTES) - 1:
            self._publish(day)

    def run(self, stop):
        """A successful slot uses at most two calls for the 24 funds, independent of page traffic."""
        while self.enabled and not stop.is_set():
            try:
                self.sample(datetime.now(BEIJING), stop)
            except (UpstreamError, httpx.HTTPError, sqlite3.Error, OSError, ValueError) as exc:
                LOGGER.warning("ETF tracker sample unavailable (%s)", type(exc).__name__)
            stop.wait(30)
