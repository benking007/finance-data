"""Read complete, permissioned ETF-day curves without modifying the live sampler."""

from datetime import date, datetime, time, timedelta, timezone
import json
import logging
import math

import httpx

from .dashboard_calendars import read_calendars
from .dashboard_data import UpstreamError
from .dashboard_etf_tracker import EXCHANGES
from .tracker_grid import MINUTES


DATASET = "etf_tracker_curve"
FIELDS = "ts_code,trade_date,progress,amount_1500,source,collected_at"
KEY = "tracker:backfill:v1"
LOOKBACK = timedelta(days=60)
BEIJING = timezone(timedelta(hours=8))
LOG = logging.getLogger(__name__)


def _complete(points):
    return (isinstance(points, list) and len(points) == len(MINUTES)
            and all(type(p) in (float, int) and 0 <= p <= 1 for p in points)
            and points[-1] == 1 and all(a <= b for a, b in zip(points, points[1:])))


def _curve(row, codes, first, today, calendars, now):
    if not isinstance(row, dict) or row.get("source") != "tencent":
        return None
    try:
        code = row["ts_code"]
        day = date.fromisoformat(row["trade_date"])
        stamp = datetime.fromisoformat(row["collected_at"])
        amount = float(row["amount_1500"])
        points = json.loads(row["progress"])
        if (row["trade_date"] != day.strftime("%Y%m%d") or code not in codes
                or not first <= day <= today or day.weekday() >= 5
                or calendars.get(EXCHANGES[code[-2:]], {}).get(day.isoformat()) is False
                or not stamp.tzinfo or stamp < datetime.combine(day, time(15, 5), BEIJING)
                or stamp.astimezone(BEIJING).date() > today or stamp.timestamp() > now + 30
                or isinstance(row["amount_1500"], bool) or not math.isfinite(amount) or amount <= 0
                or not _complete(points)):
            return None
        return day.isoformat(), code, (points, amount)
    except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
        return None


class TrackerBackfill:
    """Only a successful catalog read can re-enable a previously cached public slice."""

    def __init__(self, cache, codes):
        self.cache, self.codes = cache, frozenset(codes)
        self.info = None
        self.curves = {}
        self.warning = None

    def catalog(self, info):
        fields = (info or {}).get("visible_fields")
        if (info and info.get("granted", True) and info.get("date_field") == "trade_date"
                and info.get("code_field") == "ts_code"
                and (fields is None or (isinstance(fields, list) and set(FIELDS.split(",")).issubset(fields)))):
            self.info = info
            return
        self.info = None
        self.curves = {}
        self.warning = None
        if self.cache.state(KEY).get("attempted_at") is not None:
            self.cache.reset(KEY, 1)

    def _read(self, client, first, today, calendars, now):
        # Keys can arrive out of sequence and be corrected at an unchanged max_date.
        # Read one bounded, paginated slice on each background refresh.
        rows = client.rows(DATASET, start=first.strftime("%Y%m%d"), end=today.strftime("%Y%m%d"), fields=FIELDS)
        pending, conflicts = {}, set()
        invalid = False
        for row in rows:
            item = _curve(row, self.codes, first, today, calendars, now)
            if item is None:
                invalid = True
                continue
            day, code, values = item
            if pending.setdefault((day, code), values) != values:
                conflicts.add((day, code))
        for key in conflicts:
            del pending[key]
        # Nothing is written until every page has arrived. Sparse replies never
        # replace another ETF's complete observation for the same date.
        if pending:
            self.cache.upsert_observations(KEY, [
                (day, code, {"code": code, "points": points}) for (day, code), (points, _) in pending.items()
            ])
        if invalid or conflicts:
            return "部分 ETF 回刷曲线未通过校验，已跳过异常记录。"
        if not pending and (self.info.get("max_date") or self.cache.first_day(KEY)):
            return "本次未读到有效回刷曲线，保留已有样本。"
        return None

    def sync(self, client, today, now):
        if self.info is None:
            return
        first = today - LOOKBACK
        calendars = read_calendars(self.cache)
        self.cache.prune(KEY, first.isoformat())
        try:
            warning = self._read(client, first, today, calendars, now)
        except (UpstreamError, httpx.HTTPError, TypeError, ValueError) as exc:
            if isinstance(exc, UpstreamError) and exc.status in (401, 403, 404, 422):
                self.catalog(None)
                return
            LOG.warning("Tracker curves unavailable (%s)", type(exc).__name__)
            warning = "本次未能同步 ETF 回刷曲线，保留已有样本。"
        curves = {}
        for day, row in self.cache.rows(KEY):
            code = row["code"]
            if (code in self.codes and day <= today.isoformat() and _complete(row["points"])
                    and calendars.get(EXCHANGES[code[-2:]], {}).get(day) is not False):
                curves.setdefault(day.replace("-", ""), {})[code[:6]] = row["points"]
        self.cache.set_state(KEY, attempted_at=now, seen_max=self.info.get("max_date"), error=warning)
        self.curves, self.warning = curves, warning

    def status(self):
        if self.info is None:
            return {"granted": False, "max_date": None}
        state = self.cache.state(KEY)
        return {"granted": True, "max_date": self.info.get("max_date"),
                "last_success": state.get("last_success"), "last_day": self.cache.last_day(KEY),
                "error": self.warning}

    def payload(self, sampled):
        """Prefer a whole local curve when it exists. Never mix individual slots."""
        curves, used = dict(sampled), {}
        for day, values in self.curves.items():
            local = sampled.get(day, {})
            extra = {k: v for k, v in values.items() if not _complete(local.get(k))}
            if extra:
                curves[day] = {**local, **extra}
                used[day] = sorted(extra)
        result = {"curves": curves}
        if used:
            result["backfilled"] = used
        if self.warning:
            result["curveWarning"] = self.warning
        return result
