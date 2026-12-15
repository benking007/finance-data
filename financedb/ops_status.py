"""Target-local read snapshots used by the workbench and its scheduler."""

from dataclasses import dataclass, field
from datetime import date, timedelta
from threading import Lock, Thread
from time import monotonic


STATS_SECONDS = 30
CALENDAR_SECONDS = 300
RETRY_SECONDS = 10


@dataclass(frozen=True)
class Sessions:
    day: date | None = None
    expires: float = 0
    markets: dict = field(default_factory=dict)

    def covers(self, day, keys):
        return not keys or (self.day == day and monotonic() < self.expires and keys <= self.markets.keys())

    def is_open(self, calendar, exchange, day):
        return self.markets.get((calendar, exchange), {}).get(day)


class CalendarCache:
    """Readers use the previous immutable snapshot while a single writer refreshes it."""

    def __init__(self):
        self.current = Sessions()
        self._writer = Lock()

    def ensure(self, store, day, keys):
        # Never acquire this lock with JobManager._lock held. A scheduler may
        # wait for another reader, but the progress and stop paths must not.
        if self.current.covers(day, keys):
            return
        with self._writer:
            old = self.current
            if old.covers(day, keys):
                return
            reusable = old.day == day and monotonic() < old.expires
            markets = old.markets.copy() if reusable else {}
            for calendar, exchange in keys - markets.keys():
                markets[calendar, exchange] = store.calendar_sessions(
                    day - timedelta(days=31), day + timedelta(days=31), exchange=exchange, dataset_id=calendar,
                )
            # Adding a newly enabled market must not extend the age of the others.
            self.current = Sessions(day, old.expires if reusable else monotonic() + CALENDAR_SECONDS, markets)


@dataclass
class StatusCache:
    """Owned by one workspace. Replaced even if the same target is reconnected."""

    calendars: CalendarCache = field(default_factory=CalendarCache)
    counts: list = field(default_factory=list)
    updated_at: str | None = None
    expires: float = 0
    retry_after: float = 0
    worker: Thread | None = None
    revision: int = 0

    def invalidate(self, *, calendar=False):
        self.revision += 1
        self.expires = 0
        if calendar:
            self.calendars = CalendarCache()
