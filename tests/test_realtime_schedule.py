from contextvars import copy_context
from datetime import datetime, timedelta
import os
from threading import Event
from time import monotonic
import unittest
from unittest.mock import patch

from financedb.ops import LOCAL_ZONE, REALTIME_INTERVAL, JobManager


class RealtimeScheduleTest(unittest.TestCase):
    def test_flow_wake_does_not_reschedule_other_quotes_or_poll_a_known_holiday(self):
        origin = datetime(2026, 12, 18, 10, 0, tzinfo=LOCAL_ZONE)
        elapsed = 0
        regular, market, sector = [], [], []
        # Drive the real loop with a virtual clock and no scheduler threads doing work.
        def advance(seconds):
            nonlocal elapsed
            self.assertGreater(seconds, 0)
            elapsed += seconds
            if elapsed > 540:
                manager._shutdown.set()

        def collect(times, key):
            times.append(elapsed)
            return {"id": key, "status": "complete", "rows": 1}

        with (patch.dict(os.environ, {"TUSHARE_TOKEN": "test-token", "FINANCEDB_SECTOR_FLOW_REALTIME": "1",
                                      "FINANCEDB_PRECIOUS_REALTIME": "", "FINANCEDB_TENCENT_REALTIME": "",
                                      "FINANCEDB_GLOBAL_QUOTE_REALTIME": "", "FINANCEDB_TRACKER_INTRADAY": ""}),
              patch.object(JobManager, "_watch_schedule"),
              patch("financedb.ops.realtime_schedule", return_value=({"rt_k": None}, ())),
              patch("financedb.ops.mainland_trading_day", side_effect=lambda *_: elapsed < 540),
              patch("financedb.ops.update_realtime", side_effect=lambda *a, **k: [collect(regular, "rt_k")]),
              patch("financedb.ops.update_market_flow", side_effect=lambda _: collect(market, "rt_market_flow")),
              patch("financedb.ops.update_sector_flow", side_effect=lambda _: collect(sector, "rt_sector_flow"))):
            manager = JobManager("sqlite://", client_factory=lambda token: token, realtime_enabled=False)
            try:
                with (patch("financedb.ops.monotonic", side_effect=lambda: elapsed),
                      patch("financedb.ops.datetime") as clock,
                      patch("financedb.realtime_flow_poll.datetime", clock),
                      patch.object(manager._realtime_wake, "wait", side_effect=advance)):
                    clock.now.side_effect = lambda _: origin + timedelta(seconds=elapsed)
                    copy_context().run(manager._watch_realtime)
                self.assertEqual(regular, [0, 120, 240, 360, 480])
                self.assertEqual(market, [0, 180, 360])
                self.assertEqual(sector, market)
                self.assertEqual({r["id"] for r in manager._realtime_state["datasets"]},
                                 {"rt_k", "rt_market_flow", "rt_sector_flow"})
            finally:
                manager.close()

    def test_manual_sector_refresh_obeys_the_reported_switch_outside_trading_hours(self):
        for enabled in (False, True):
            checks = []

            def calendar(store, now):
                checks.append(now)
                return {}, ()

            with (self.subTest(enabled=enabled),
                  patch.dict(os.environ, {"TUSHARE_TOKEN": "test-token", "FINANCEDB_PRECIOUS_REALTIME": "",
                                          "FINANCEDB_TENCENT_REALTIME": "", "FINANCEDB_GLOBAL_QUOTE_REALTIME": "",
                                          "FINANCEDB_SECTOR_FLOW_REALTIME": "1" if enabled else ""}),
                  patch("financedb.ops.REALTIME_INTERVAL", 0.05),
                  patch("financedb.ops.realtime_schedule", side_effect=calendar),
                  patch("financedb.ops.sector_flow_open", return_value=False),
                  patch("financedb.ops.update_realtime", return_value=[]),
                  patch("financedb.ops.update_market_flow",
                        return_value={"id": "rt_market_flow", "status": "failed", "rows": 0}) as market,
                  patch("financedb.ops.update_sector_flow",
                        return_value={"id": "rt_sector_flow", "status": "complete", "rows": 12}) as collect):
                manager = JobManager("sqlite://", client_factory=lambda token: token, realtime_enabled=True)
                try:
                    state = self.wait_for_closed(manager, checks, 1)
                    self.assertEqual(state["sector_flow_enabled"], enabled)
                    collect.assert_not_called()
                    market.assert_not_called()
                    manager.refresh_realtime()
                    state = self.wait_for_closed(manager, checks, len(checks) + 2)
                    self.assertEqual("rt_sector_flow" in state["completed_at"], enabled)
                    self.assertNotIn("rt_market_flow", state["completed_at"])
                    self.assertEqual(collect.call_count, int(enabled))
                    self.assertEqual(market.call_count, int(enabled))
                finally:
                    manager.close()

    def test_industry_failure_does_not_prevent_the_market_snapshot(self):
        checks = []

        def calendar(store, now):
            checks.append(now)
            return {}, ()

        with (patch.dict(os.environ, {"TUSHARE_TOKEN": "test-token", "FINANCEDB_PRECIOUS_REALTIME": "",
                                      "FINANCEDB_TENCENT_REALTIME": "", "FINANCEDB_GLOBAL_QUOTE_REALTIME": "",
                                      "FINANCEDB_SECTOR_FLOW_REALTIME": "1"}),
              patch("financedb.ops.REALTIME_INTERVAL", 0.05),
              patch("financedb.ops.realtime_schedule", side_effect=calendar),
              patch("financedb.ops.sector_flow_open", side_effect=lambda now: len(checks) == 1),
              patch("financedb.ops.update_market_flow",
                    return_value={"id": "rt_market_flow", "status": "complete", "rows": 1}) as market,
              patch("financedb.ops.update_sector_flow",
                    return_value={"id": "rt_sector_flow", "status": "failed", "rows": 0}) as sector):
            manager = JobManager("sqlite://", client_factory=lambda token: token, realtime_enabled=True)
            try:
                state = self.wait_for_closed(manager, checks, 2)
                market.assert_called_once()
                sector.assert_called_once()
                self.assertIn("rt_market_flow", state["completed_at"])
                self.assertNotIn("rt_sector_flow", state["completed_at"])
                self.assertEqual({r["id"]: r["status"] for r in state["datasets"]},
                                 {"rt_market_flow": "complete", "rt_sector_flow": "failed"})
            finally:
                manager.close()

    def test_two_minute_worker_waits_for_credentials_then_repeats(self):
        self.assertEqual(REALTIME_INTERVAL, 120)
        refreshed = Event()
        calls = []

        def update(store, client, *, cancelled, scopes, market_time):
            self.assertFalse(cancelled())
            calls.append((store, client, scopes, market_time))
            if len(calls) == 2:
                refreshed.set()
            return [{"id": "rt_k", "title": "A股实时日线", "status": "complete", "rows": 1}]

        with (patch.dict(os.environ, {"TUSHARE_TOKEN": ""}),
              patch("financedb.ops.REALTIME_INTERVAL", 0.1),
              patch("financedb.ops.realtime_schedule", return_value=({"rt_k": None}, ())),
              patch("financedb.ops.initialize_realtime") as initialize,
              patch("financedb.ops.update_realtime", side_effect=update)):
            manager = JobManager("sqlite://", client_factory=lambda token: token, realtime_enabled=True)
            try:
                self.assertEqual(manager.state()["realtime"]["status"], "waiting")
                manager.set_token("test-token")
                self.assertTrue(refreshed.wait(3))
                self.assertEqual([client for _, client, _, _ in calls[:2]], ["test-token", "test-token"])
                self.assertTrue(all(store is manager.store and scopes == {"rt_k": None} and market_time is not None
                                    for store, _, scopes, market_time in calls[:2]))
                initialize.assert_called_once_with(manager.store)
                manager.clear_token()
                self.assertEqual(manager.state()["realtime"]["status"], "waiting")
            finally:
                manager.close()

    def test_closed_market_skips_upstream_and_allows_one_manual_cycle(self):
        started, finish = Event(), Event()
        checks = []
        calls = []

        def calendar(store, now):
            checks.append(now)
            return {}, ()

        def refresh(store, client, *, cancelled, scopes, market_time):
            calls.append((store, client, scopes, market_time))
            started.set()
            finish.wait(2)
            return [{"id": "rt_k", "title": "实时日线", "status": "complete", "rows": 1}]

        with (patch.dict(os.environ, {"TUSHARE_TOKEN": "test-token"}),
              patch("financedb.ops.REALTIME_INTERVAL", 0.05),
              patch("financedb.ops.realtime_schedule", side_effect=calendar),
              patch("financedb.ops.initialize_realtime") as initialize,
              patch("financedb.ops.update_realtime", side_effect=refresh)):
            manager = JobManager("sqlite://", client_factory=lambda token: token, realtime_enabled=True)
            try:
                self.wait_for_closed(manager, checks, 2)
                self.assertEqual(calls, [])
                initialize.assert_not_called()
                submitted = manager.refresh_realtime()
                self.assertTrue(started.wait(2))
                self.assertEqual(manager.progress()["realtime"]["run_id"], submitted["id"])
                self.assertEqual(calls, [(manager.store, "test-token", None, None)])
                with self.assertRaisesRegex(RuntimeError, "已有实时刷新任务"):
                    manager.refresh_realtime()
                previous_checks = len(checks)
                finish.set()
                state = self.wait_for_closed(manager, checks, previous_checks + 2)
                self.assertEqual(len(calls), 1)
                self.assertEqual(state["run_id"], submitted["id"])
                self.assertEqual(state["trigger"], "manual")
                self.assertEqual(state["datasets"][0]["rows"], 1)
            finally:
                finish.set()
                manager.close()

    def wait_for_closed(self, manager, checks, count):
        deadline = monotonic() + 2
        while monotonic() < deadline:
            state = manager.state()["realtime"]
            if state["status"] == "closed" and len(checks) >= count:
                return state
            Event().wait(0.01)
        self.fail("实时任务未进入休市状态")

    def test_missing_calendar_is_synced_to_existing_store_before_auto_quotes(self):
        updated = Event()
        calls = []

        def calendar(store, now):
            return ({"rt_hk_k": None}, ()) if calls else ({}, ("hk_tradecal",))

        def load_calendar(store, profiles, dataset_ids, **options):
            calls.append((store, dataset_ids, options))

        def refresh(store, client, *, cancelled, scopes, market_time):
            self.assertEqual(scopes, {"rt_hk_k": None})
            self.assertEqual(client, "test-token")
            updated.set()
            return [{"id": "rt_hk_k", "title": "港股实时日线", "status": "complete", "rows": 1}]

        with (patch.dict(os.environ, {"TUSHARE_TOKEN": "test-token"}),
              patch("financedb.ops.realtime_schedule", side_effect=calendar),
              patch("financedb.ops.run_ingestion", side_effect=load_calendar),
              patch("financedb.ops.initialize_realtime"),
              patch("financedb.ops.update_realtime", side_effect=refresh)):
            manager = JobManager("sqlite://", client_factory=lambda token: token, realtime_enabled=True)
            try:
                self.assertTrue(updated.wait(2))
                self.assertEqual(len(calls), 1)
                store, datasets, options = calls[0]
                self.assertIs(store, manager.store)
                self.assertEqual(datasets, ["hk_tradecal"])
                self.assertEqual(options["client"], "test-token")
                self.assertGreater(options["end"], options["today"])
            finally:
                manager.close()
