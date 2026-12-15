"""Optional exchange calendars. Read only already-granted datasets via the public API."""
from datetime import date, timedelta
import logging

import httpx

from .dashboard_data import UpstreamError


LOGGER = logging.getLogger(__name__)
VENUES = {"trade_cal": ("SSE", "SZSE"), "us_tradecal": ("US",)}
PREFIX = "market_calendar_v1:"
HOUR = 3600


def read_calendars(cache):
    return {venue: days for markets in VENUES.values() for venue in markets
            if (days := cache.snapshot(PREFIX + venue))}


def _fetch(client, dataset, first, last):
    updates = {venue: {} for venue in VENUES[dataset]}
    fields = ("exchange," if dataset == "trade_cal" else "") + "cal_date,is_open"
    for row in client.rows(dataset, start=first.strftime("%Y%m%d"), end=last.strftime("%Y%m%d"), fields=fields):
        if not isinstance(row, dict):
            raise ValueError("invalid calendar row")
        venue = row.get("exchange") if dataset == "trade_cal" else "US"
        if venue not in updates:
            continue
        day = date.fromisoformat(str(row.get("cal_date")))
        if not first <= day <= last:
            continue
        value = row.get("is_open")
        if value not in (True, False, "0", "1"):
            raise ValueError("invalid calendar flag")
        opened = value in (True, "1")
        if updates[venue].setdefault(day.isoformat(), opened) != opened:
            raise ValueError("conflicting calendar rows")
    return updates


def sync_calendars(client, cache, catalog, today, now):
    """One paged query per dataset, including a 40-day correction window after initial load."""
    for dataset, venues in VENUES.items():
        key = PREFIX + dataset
        state = cache.snapshot(key) or {}
        info = catalog.get(dataset) or {}
        if not info.get("max_date") or info.get("granted") is False:
            if state:
                for venue in venues:
                    cache.save_snapshot(PREFIX + venue, {})
                cache.save_snapshot(key, {})
            continue
        # Persist attempts, including failures, so a restart cannot trigger a retry storm.
        age = now - state.get("checked", now - 6 * HOUR)
        if 0 <= age < HOUR:
            continue
        try:
            last = min(today, date.fromisoformat(str(info["max_date"])))
            floor = date(2015, 1, 1) if dataset == "trade_cal" else today - timedelta(days=90)
            if info.get("min_date"):
                floor = max(floor, date.fromisoformat(str(info["min_date"])))
            revision = (info.get("dashboard_repair") or {}).get("id")
            saved = state.get("end")
            low, high = floor.isoformat(), last.isoformat()
            resume = saved and saved <= high and state.get("revision") == revision and state["floor"] <= low
            if resume and saved == high and state["floor"] == low and 0 <= age < 6 * HOUR:
                continue
            first = max(floor, date.fromisoformat(saved) - timedelta(days=39)) if resume else floor
            fresh = _fetch(client, dataset, first, last) if first <= last else {}
            # Only update snapshots after all pages have arrived. Sparse replies
            # do not turn unknown dates into holidays or discard earlier valid rows.
            for venue in venues:
                days = cache.snapshot(PREFIX + venue) or {}
                days.update(fresh.get(venue, {}))
                cache.save_snapshot(PREFIX + venue, {d: v for d, v in days.items() if low <= d <= high})
            if any(fresh.values()):
                state.update(end=high, floor=low, revision=revision)
        except (UpstreamError, httpx.HTTPError, ValueError, TypeError) as error:
            LOGGER.warning("optional calendar %s unavailable: %s", dataset, error)
            if isinstance(error, UpstreamError) and error.status in (401, 403, 404):
                for venue in venues:
                    cache.save_snapshot(PREFIX + venue, {})
                state = {}
        cache.save_snapshot(key, dict(state, checked=now))
