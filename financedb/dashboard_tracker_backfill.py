"""Read ETF curves and report live coverage separately from complete samples."""

from datetime import date, datetime, timedelta, timezone
import json
import logging
import math

import httpx

from .dashboard_calendars import read_calendars
from .dashboard_data import UpstreamError
from .dashboard_etf_tracker import EXCHANGES
from .tracker_grid import CLOSE_TIME, CURVE_SOURCES, LIVE_SOURCE, MINUTES, complete, decode_intraday


DATASET = "etf_tracker_curve"
FIELDS = "ts_code,trade_date,progress,amount_1500,source,collected_at"
KEY = "tracker:backfill:v1"
LIVE_KEY = "tracker:live_coverage:v1"
LOOKBACK = timedelta(days=60)
BEIJING = timezone(timedelta(hours=8))
LOG = logging.getLogger(__name__)


def _curve(row, codes, first, today, calendars, now):
    if not isinstance(row, dict) or row.get("source") not in CURVE_SOURCES:
        return None
    try:
        code = row["ts_code"]
        day = date.fromisoformat(row["trade_date"])
        stamp = datetime.fromisoformat(row["collected_at"])
        if (row["trade_date"] != day.strftime("%Y%m%d") or code not in codes
                or not first <= day <= today or day.weekday() >= 5
                or calendars.get(EXCHANGES[code[-2:]], {}).get(day.isoformat()) is False
                or not stamp.tzinfo or stamp.timestamp() > now + 30):
            return None
        local = stamp.astimezone(BEIJING)
        if local.date() > today or (row["source"] == LIVE_SOURCE and local.date() != day):
            return None
        if row["source"] == LIVE_SOURCE and row["amount_1500"] is None:
            points = decode_intraday(row["progress"])
            if local.hour * 60 + local.minute < MINUTES[len(points) - 1]:
                return None
            amount = None
        else:
            amount = float(row["amount_1500"])
            points = json.loads(row["progress"])
            close = datetime.combine(day, CLOSE_TIME, BEIJING)
            if (stamp < close or now < close.timestamp() or isinstance(row["amount_1500"], bool)
                    or not math.isfinite(amount) or amount <= 0 or not complete(points)):
                return None
        return day.isoformat(), code, (points, amount, row["source"])
    except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
        return None


class TrackerBackfill:
    """Only a successful catalog read can re-enable a previously cached public slice."""

    def __init__(self, cache, codes):
        self.cache, self.codes = cache, frozenset(codes)
        self.info = None
        self.curves = {}
        self.live = {}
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
        self.live = {}
        self.warning = None
        if self.cache.state(KEY).get("attempted_at") is not None:
            self.cache.reset(KEY, 1)
            self.cache.save_snapshot(LIVE_KEY, {})

    def _read(self, client, first, today, calendars, now, slots):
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
        closed = []
        for (day, code), (points, amount, source) in pending.items():
            if amount is not None:
                closed.append((day, code, {"code": code, "points": points, "source": source}))
            elif day == today.isoformat():
                # Keep only coverage. Unfinished amounts can never be returned as ratios.
                slots[code] = max(slots.get(code, 0), len(points))
        if closed:
            self.cache.upsert_observations(KEY, closed)
        if invalid or conflicts:
            return "部分 ETF 日内曲线未通过校验，已跳过异常记录。"
        if not pending and (self.info.get("max_date") or self.cache.first_day(KEY)):
            return "本次未读到有效日内曲线，保留已有样本。"
        return None

    def sync(self, client, today, now):
        if self.info is None:
            return
        first = today - LOOKBACK
        calendars = read_calendars(self.cache)
        self.cache.prune(KEY, first.isoformat())
        saved = self.cache.snapshot(LIVE_KEY) or {}
        slots = dict(saved["slots"]) if saved.get("day") == today.isoformat() else {}
        try:
            warning = self._read(client, first, today, calendars, now, slots)
        except (UpstreamError, httpx.HTTPError, TypeError, ValueError) as exc:
            if isinstance(exc, UpstreamError) and exc.status in (401, 403, 404, 422):
                self.catalog(None)
                return
            LOG.warning("Tracker curves unavailable (%s)", type(exc).__name__)
            warning = "本次未能同步 ETF 日内曲线，保留已有样本。"
        curves = {}
        for day, row in self.cache.rows(KEY):
            code = row["code"]
            if (code in self.codes and day <= today.isoformat() and complete(row["points"])
                    and calendars.get(EXCHANGES[code[-2:]], {}).get(day) is not False):
                auto = row.get("source") == LIVE_SOURCE
                curves.setdefault(day.replace("-", ""), {})[code[:6]] = (row["points"], auto)
                if day == today.isoformat():
                    if auto:
                        slots[code] = len(MINUTES)
                    else:
                        slots.pop(code, None)
        slots = {code: n for code, n in slots.items() if code in self.codes
                 and calendars.get(EXCHANGES[code[-2:]], {}).get(today.isoformat()) is not False}
        live = {"day": today.isoformat(), "slots": slots} if slots else {}
        if live != saved:
            self.cache.save_snapshot(LIVE_KEY, live)
        self.cache.set_state(KEY, attempted_at=now, seen_max=self.info.get("max_date"), error=warning)
        self.curves, self.warning, self.live = curves, warning, live

    def intraday(self, now):
        local = datetime.fromtimestamp(now, BEIJING)
        live = self.live
        if self.info is None or live.get("day") != local.date().isoformat():
            return None
        counts = list(live["slots"].values())
        n = max(counts)
        minute = MINUTES[n - 1]
        closed = n == len(MINUTES)
        # Allow the normal dashboard sync cycle, including the midday break.
        stale = not closed and local.hour * 60 + local.minute >= MINUTES[n] + 10
        return {"day": local.strftime("%Y%m%d"), "through": f"{minute // 60:02d}:{minute % 60:02d}",
                "slots": n, "count": counts.count(n), "total": len(self.codes),
                "closed": closed, "stale": stale}

    def status(self, now):
        if self.info is None:
            return {"granted": False, "max_date": None, "intraday": None}
        state = self.cache.state(KEY)
        return {"granted": True, "max_date": self.info.get("max_date"),
                "last_success": state.get("last_success"), "last_day": self.cache.last_day(KEY),
                "error": self.warning, "intraday": self.intraday(now)}

    def payload(self, sampled, now):
        """Prefer a whole local curve when it exists. Never mix individual slots."""
        curves, manual, automatic = dict(sampled), {}, {}
        for day, values in self.curves.items():
            local = sampled.get(day, {})
            extra = {}
            for code, (points, auto) in values.items():
                if not complete(local.get(code)):
                    extra[code] = points
                    (automatic if auto else manual).setdefault(day, []).append(code)
            if extra:
                curves[day] = {**local, **extra}
        result = {"curves": curves}
        if manual:
            result["backfilled"] = manual
        if automatic:
            result["automatic"] = automatic
        if live := self.intraday(now):
            result["intraday"] = live
        if self.warning:
            result["curveWarning"] = self.warning
        return result
