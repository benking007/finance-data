import json
import os
import unittest
from collections import deque
from datetime import datetime, timedelta, timezone
from threading import Event, Lock
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from financedb import ingest
from financedb.ingest import SHANGHAI, DeadlineExceeded, RateLimiter, RequestError, TushareClient
from financedb.ops import JobManager
from financedb.realtime import (
    REALTIME_INTERVAL, REALTIME_REQUEST_SETTINGS, initialize_realtime, read_realtime, realtime_request_settings,
    realtime_tables, update_realtime, write_realtime,
)
from financedb.realtime_query import RealtimeQuery
from financedb.storage import Store

PROFILE = {"id": "rt_k", "api_name": "rt_k", "fields": ["ts_code", "close"], "quota": {"per_minute": 50}}
SETTING_NAMES = [name for name, *_ in REALTIME_REQUEST_SETTINGS.values()]


class FakeClock:
    """Shared monotonic clock; sleeping and simulated request latency advance it instantly.

    Every read ticks a microsecond, as a real clock would, so a wait rounded to zero still ends.
    """

    def __init__(self):
        self.now = 1000.0
        self._lock = Lock()

    def monotonic(self):
        with self._lock:
            self.now += 1e-6
            return self.now

    def sleep(self, seconds):
        self.advance(seconds)

    def advance(self, seconds):
        with self._lock:
            self.now += max(0.0, seconds)

    def install(self, case):
        patcher = patch("financedb.ingest.time", SimpleNamespace(monotonic=self.monotonic, sleep=self.sleep))
        patcher.start()
        case.addCleanup(patcher.stop)


def ok(request, codes=("600000.SH",)):
    fields = json.loads(request.content)["fields"].split(",")
    stamp = datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
    items = [[code if field == "ts_code" else "名称" if field == "name" else stamp if field == "trade_time" else 10
              for field in fields] for code in codes]
    return httpx.Response(200, json={"code": 0, "data": {"fields": fields, "items": items}})


class RealtimeSettingsTest(unittest.TestCase):
    def test_defaults_fit_inside_one_refresh_period(self):
        with patch.dict(os.environ, dict.fromkeys(SETTING_NAMES, "")):
            settings = realtime_request_settings()
        self.assertEqual(settings, {"timeout": 15.0, "attempts": 3, "retry_backoff": 1.0, "cycle_budget": 90.0})
        self.assertLess(REALTIME_REQUEST_SETTINGS["cycle_budget"][3], REALTIME_INTERVAL)

    def test_environment_overrides_and_rejects_out_of_range_values(self):
        overrides = {"FINANCEDB_REALTIME_TIMEOUT_SECONDS": "20", "FINANCEDB_REALTIME_ATTEMPTS": "2",
                     "FINANCEDB_REALTIME_RETRY_BACKOFF_SECONDS": "0.5",
                     "FINANCEDB_REALTIME_CYCLE_BUDGET_SECONDS": "60"}
        with patch.dict(os.environ, overrides):
            self.assertEqual(realtime_request_settings(),
                             {"timeout": 20.0, "attempts": 2, "retry_backoff": 0.5, "cycle_budget": 60.0})
        for name, value in (("FINANCEDB_REALTIME_ATTEMPTS", "0"), ("FINANCEDB_REALTIME_ATTEMPTS", "1.5"),
                            ("FINANCEDB_REALTIME_TIMEOUT_SECONDS", "nan"),
                            ("FINANCEDB_REALTIME_CYCLE_BUDGET_SECONDS", "120")):
            with self.subTest(name=name, value=value), patch.dict(os.environ, {name: value}):
                with self.assertRaisesRegex(ValueError, name):
                    realtime_request_settings()

    def test_manager_builds_deadline_bound_client_from_environment(self):
        updated = Event()
        seen = {}

        def refresh(store, client, *, cancelled, scopes, market_time):
            seen["client"] = client
            updated.set()
            return [{"id": "rt_k", "title": "A 股实时日线", "status": "complete", "rows": 1}]

        overrides = {"TUSHARE_TOKEN": "test-token", "FINANCEDB_REALTIME_TIMEOUT_SECONDS": "20",
                     "FINANCEDB_REALTIME_ATTEMPTS": "2", "FINANCEDB_REALTIME_RETRY_BACKOFF_SECONDS": "0.5",
                     "FINANCEDB_REALTIME_CYCLE_BUDGET_SECONDS": "60"}
        with (patch.dict(os.environ, overrides),
              patch("financedb.ops.TushareClient") as client_type,
              patch("financedb.ops.realtime_schedule", return_value=({"rt_k": None}, ())),
              patch("financedb.ops.initialize_realtime"),
              patch("financedb.ops.update_realtime", side_effect=refresh)):
            started = monotonic()
            manager = JobManager("sqlite://", realtime_enabled=True)
            try:
                self.assertTrue(updated.wait(3))
                state = manager.state()["realtime"]
            finally:
                manager.close()
        self.assertIs(seen["client"], client_type.return_value)
        realtime_calls = [call for call in client_type.call_args_list if "deadline" in call.kwargs]
        self.assertEqual(len(realtime_calls), 1)
        options = realtime_calls[0].kwargs
        self.assertEqual((options["timeout"], options["attempts"], options["retry_backoff"]), (20.0, 2, 0.5))
        self.assertGreaterEqual(options["deadline"], started + 60)
        self.assertLessEqual(options["deadline"], monotonic() + 60)
        self.assertIsNotNone(state["datasets"][0]["last_complete_at"])

    def test_manager_refuses_invalid_realtime_settings(self):
        with patch.dict(os.environ, {"FINANCEDB_REALTIME_ATTEMPTS": "9"}):
            with self.assertRaisesRegex(ValueError, "FINANCEDB_REALTIME_ATTEMPTS"):
                JobManager("sqlite://", realtime_enabled=False)


class DeadlineClientTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.clock.install(self)
        self.timeouts = []
        self.waits = []

    def client(self, respond, **options):
        def handler(request):
            self.timeouts.append(request.extensions["timeout"]["read"])
            return respond(request)

        return TushareClient("fixture", transport=httpx.MockTransport(handler), limiter=RateLimiter(), **options)

    def record_waits(self):
        real_wait = ingest._wait

        def wait(seconds, cancelled):
            self.waits.append(seconds)
            real_wait(seconds, cancelled)

        patcher = patch("financedb.ingest._wait", side_effect=wait)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_read_timeout_is_retried_with_scaled_backoff(self):
        self.record_waits()
        replies = deque(["slow", "slow", "ok"])

        def respond(request):
            if replies.popleft() == "slow":
                self.clock.advance(request.extensions["timeout"]["read"])
                raise httpx.ReadTimeout("slow", request=request)
            return ok(request)

        with self.client(respond, timeout=15, attempts=3, retry_backoff=0.5) as client:
            rows = client.query(PROFILE, {"ts_code": "6*.SH"})
            self.assertEqual(client.metrics["retries"], 2)
        self.assertEqual([row["ts_code"] for row in rows], ["600000.SH"])
        self.assertEqual(self.timeouts, [15, 15, 15])
        self.assertEqual(len(self.waits), 2)
        self.assertTrue(0.5 <= self.waits[0] <= 0.75 and 1.0 <= self.waits[1] <= 1.25, self.waits)

    def test_request_timeout_is_trimmed_to_the_remaining_budget(self):
        with self.client(ok, timeout=15, deadline=self.clock.now + 6) as client:
            client.query(PROFILE, {"ts_code": "6*.SH"})
        self.assertEqual(len(self.timeouts), 1)
        self.assertAlmostEqual(self.timeouts[0], 6, places=3)

    def test_retry_that_cannot_finish_before_the_deadline_is_skipped(self):
        def respond(request):
            self.clock.advance(request.extensions["timeout"]["read"])
            raise httpx.ReadTimeout("slow", request=request)

        with self.client(respond, timeout=15, attempts=3, deadline=self.clock.now + 17) as client:
            with self.assertRaises(RequestError) as caught:
                client.query(PROFILE, {"ts_code": "6*.SH"})
            self.assertEqual(client.metrics["retries"], 0)
        self.assertTrue(caught.exception.timed_out)
        self.assertEqual(self.timeouts, [15])

    def test_no_attempt_starts_after_the_deadline(self):
        with self.client(ok, deadline=self.clock.now + 1) as client:
            with self.assertRaisesRegex(DeadlineExceeded, "本轮时间已用完"):
                client.query(PROFILE, {"ts_code": "6*.SH"})
        self.assertEqual(self.timeouts, [])

    def test_limiter_refuses_waits_past_the_deadline_without_taking_a_slot(self):
        limiter = RateLimiter()
        for _ in range(45):
            limiter.acquire(PROFILE)
        with self.assertRaisesRegex(DeadlineExceeded, "需等待限速"):
            limiter.acquire(PROFILE, deadline=self.clock.now + 30)
        self.assertEqual(len(limiter._calls["rt_k", 60]), 45)
        self.assertLess(self.clock.now, 1000.1)


class RealtimeCycleTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        initialize_realtime(self.store)
        self.clock = FakeClock()
        self.clock.install(self)
        self.sent = []
        self.sent_lock = Lock()

    def client(self, respond, **options):
        def handler(request):
            with self.sent_lock:
                self.sent.append((self.clock.monotonic(), json.loads(request.content)["params"].get("ts_code")))
            return respond(request)

        options.setdefault("deadline", self.clock.now + 90)
        return TushareClient("fixture", transport=httpx.MockTransport(handler), limiter=RateLimiter(), **options)

    def seed_old_quote(self, code, minutes):
        old = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="microseconds")
        old = old.replace("+00:00", "Z")
        row = dict.fromkeys(column.name for column in realtime_tables["rt_k"].columns)
        row.pop("_snapshot_version")
        row.update(ts_code=code, close=9, source_time=old, collected_at=old)
        write_realtime(self.store, "rt_k", {code: row})

    def test_timed_out_selector_does_not_stop_other_exchanges_and_old_rows_read_as_stale(self):
        self.seed_old_quote("600000.SH", 10)
        codes = {"0*.SZ": ("000001.SZ",), "3*.SZ": ("300750.SZ",), "9*.BJ": ("920001.BJ",)}

        def respond(request):
            selector = json.loads(request.content)["params"]["ts_code"]
            if selector == "6*.SH":
                self.clock.advance(request.extensions["timeout"]["read"])
                raise httpx.ReadTimeout("slow", request=request)
            return ok(request, codes[selector])

        with self.client(respond, timeout=15, attempts=3, retry_backoff=1) as client:
            report, = update_realtime(self.store, client, scopes={"rt_k": None})
        selectors = [selector for _, selector in self.sent]
        self.assertEqual(selectors.count("6*.SH"), 3)
        self.assertEqual(set(selectors), {"6*.SH", "0*.SZ", "3*.SZ", "9*.BJ"})
        self.assertEqual((report["status"], report["rows"]), ("partial", 3))
        self.assertIn("ReadTimeout", report["message"])
        self.assertEqual(read_realtime(self.store, "rt_k", ["600000.SH"])["600000.SH"]["close"], 9)

        quotes = RealtimeQuery(self.store, None, None).quotes("rt_k", ["600000.SH", "000001.SZ"])
        stale = {row["ts_code"]: row["stale"] for row in quotes["rows"]}
        self.assertEqual(stale, {"600000.SH": True, "000001.SZ": False})

    def test_all_timeouts_end_within_the_cycle_budget(self):
        started = self.clock.now

        def respond(request):
            self.clock.advance(request.extensions["timeout"]["read"])
            raise httpx.ReadTimeout("slow", request=request)

        with self.client(respond, timeout=15, attempts=3, retry_backoff=1) as client:
            report, = update_realtime(self.store, client, scopes={"rt_hk_k": None})
        self.assertEqual(report["status"], "failed")
        self.assertIn("顺延到下一轮", report["message"])
        self.assertLessEqual(self.clock.now - started, 90.001)
        self.assertLess(len(self.sent), 10 * 3)

    def test_retries_stay_within_ninety_percent_of_the_minute_quota(self):
        started = self.clock.now

        def respond(request):
            self.clock.advance(0.1)
            raise httpx.ReadTimeout("slow", request=request)

        with self.client(respond, timeout=15, attempts=5, retry_backoff=0) as client:
            report, = update_realtime(self.store, client, scopes={"rt_hk_k": None})
        times = [sent for sent, _ in self.sent]
        self.assertEqual(len(times), 10 * 5)
        busiest = max(sum(1 for other in times if first <= other < first + 60) for first in times)
        self.assertEqual(busiest, 45)
        self.assertLessEqual(max(times) - started, 90)
        self.assertEqual(report["status"], "failed")


if __name__ == "__main__":
    unittest.main()
