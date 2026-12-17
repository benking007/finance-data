"""Intraday collection in the existing workbench loop, without network access."""

from datetime import datetime
import json
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import httpx

from financedb.catalog import load_profiles
from financedb.dashboard_data import SeriesCache
from financedb.dashboard_tracker_backfill import TrackerBackfill
from financedb.ingest import IngestCancelled, RequestError
from financedb.ops import JobManager, LOCAL_ZONE
from financedb.public_query import PublicQuery
from financedb.realtime_tracker_curve import DATASET, TrackerCurveSync, target_slots
from financedb.storage import Store
from financedb.tracker_grid import GRID_HHMM, decode_intraday


def at(hour, minute, day=17):
    return datetime(2026, 12, day, hour, minute, tzinfo=LOCAL_ZONE)


def running():
    return False


class TrackerRealtimeTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {"FINANCEDB_TRACKER_INTRADAY": "1"}))
        self.profile = load_profiles()[DATASET]
        self.sync = TrackerCurveSync(self.profile)
        self.trading = self.enterContext(patch("financedb.realtime_tracker_curve.mainland_trading_day",
                                                return_value=True))
        self.send = self.enterContext(patch("financedb.official_sources.OfficialClient._send", side_effect=self.reply))
        self.now = at(10, 47)
        self.missing = set()

    def reply(self, dataset, method, url, *, params, **kwargs):
        self.assertEqual((dataset, method), (DATASET, "GET"))
        self.assertTrue(url.endswith("/minute/query"))
        code = params["code"]
        stamp = self.now.strftime("%Y%m%d%H%M%S")
        quote = [""] * 31
        quote[2], quote[30] = code[2:], stamp
        grid = [f"{t} 2.0 {i} {i * 200}" for i, t in enumerate(GRID_HHMM, 1)]
        if code in self.missing:
            del grid[0]
        value = {"data": {"date": stamp[:8], "data": grid}, "qt": {code: quote}}
        return httpx.Response(200, json={"code": 0, "data": {code: value}})

    def test_trading_calendar_slot_boundaries_and_master_switch(self):
        for h, m, count in [(9, 34, 0), (9, 35, 1), (10, 47, 15), (11, 30, 24), (12, 58, 24),
                            (13, 4, 24), (13, 5, 25), (15, 0, 47), (15, 4, 47), (15, 5, 48), (21, 0, 48)]:
            self.assertEqual(target_slots(at(h, m)), count, (h, m))
        self.assertEqual(target_slots(at(10, 0, day=19)), 0)
        with patch.dict("os.environ", {"FINANCEDB_TRACKER_INTRADAY": "0"}):
            self.assertEqual(self.sync.due(None, self.now, 1, manual=True), 0)
        self.trading.assert_not_called()
        for known, expected in [(None, None), (False, 0), (True, 15)]:
            self.trading.return_value = known
            self.assertEqual(self.sync.due(None, self.now, 1), expected)

    def dashboard(self, store):
        # Exercise the real field projection: the API restores null fields omitted by the store.
        query = PublicQuery(store, {DATASET: self.profile}, b"x" * 32)
        self.addCleanup(query.close)
        policy = SimpleNamespace(scopes={DATASET: None}, csv=False)
        client = Mock()
        client.rows.side_effect = lambda dataset, **kw: query.rows(dataset, policy, **kw)["rows"]
        cache = SeriesCache(":memory:")
        self.addCleanup(cache.close)
        tracker = TrackerBackfill(cache, self.sync.codes)
        tracker.catalog({"date_field": "trade_date", "code_field": "ts_code"})
        tracker.sync(client, self.now.date(), self.now.timestamp())
        return tracker.payload({}, self.now.timestamp())

    def test_midday_start_repairs_from_open_and_finalizes_one_row_per_fund(self):
        store = Store("sqlite://")
        self.addCleanup(store.close)
        store.initialize()

        def collect(now, manual=False):
            self.now = now
            slots = self.sync.due(store, now, 1, manual)
            self.assertGreater(slots, 0)
            return self.sync.update(store, now, 1, slots, running, manual)

        self.missing.add("sh510300")
        first = collect(self.now)
        self.assertEqual((first["status"], first["rows"]), ("partial", 23), first)
        self.assertIn("510300.SH", first["message"])
        intraday = self.dashboard(store)
        self.assertEqual(intraday["curves"], {})
        self.assertEqual(intraday["intraday"]["count"], 23)
        self.assertEqual(intraday["intraday"]["through"], "10:45")
        self.missing.clear()
        self.assertEqual(collect(at(10, 49))["rows"], 1)
        self.assertEqual(self.send.call_count, 25)
        row = store.query_rows(self.profile, code="510300.SH")["rows"][0]
        self.assertEqual(decode_intraday(row["progress"]), list(range(200, 3001, 200)))
        self.assertNotIn("amount_1500", row)  # Store omits nulls. The public query projects them as null.
        self.assertEqual(self.sync.due(store, self.now, 1), 0)
        self.assertEqual(self.sync.due(store, self.now, 2), 15)
        self.assertEqual(collect(at(11, 31))["rows"], 24)
        self.assertEqual(self.sync.due(store, at(13, 4), 1), 0)
        self.assertEqual(collect(at(13, 5))["rows"], 24)
        self.assertEqual(collect(at(15, 5))["rows"], 24)
        self.assertEqual(self.sync.due(store, at(16, 12), 1), 0)
        self.assertEqual(collect(at(16, 12), manual=True)["rows"], 0)
        rows = store.query_rows(self.profile)["rows"]
        self.assertEqual(len(rows), 24)
        for row in rows:
            self.assertEqual(float(row["amount_1500"]), 9600)
            self.assertEqual(json.loads(row["progress"]), [round(i / 48, 7) for i in range(1, 49)])
        self.assertEqual(store.list_partitions(DATASET), [])
        final = self.dashboard(store)
        self.assertTrue(final["intraday"]["closed"])
        self.assertEqual(len(final["curves"]["20261217"]), 24)
        self.assertEqual(len(final["automatic"]["20261217"]), 24)

    def test_timeout_cancellation_and_write_errors_leave_retryable_rows(self):
        store = Mock()
        store.apply_business_rows.return_value = {"inserted": 1, "updated": 0}
        self.send.side_effect = [self.reply(DATASET, "GET", "/minute/query", params={"code": "sh510300"}),
                                 IngestCancelled()]
        report = self.sync.update(store, self.now, 1, 15, running)
        self.assertEqual((report["status"], report["failed_segments"]), ("partial", 23))
        self.assertIn("超时", report["message"])
        self.send.side_effect = self.reply
        store.apply_business_rows.side_effect = RuntimeError("private connection details")
        report = self.sync.update(store, self.now, 1, 15, running)
        self.assertEqual(report["status"], "failed")
        self.assertNotIn("private", report["message"])
        report = self.sync.update(store, self.now, 1, 15, lambda: True)
        self.assertEqual(report["status"], "interrupted")
        self.assertEqual(store.apply_business_rows.call_count, 2)
        self.assertEqual(self.sync.due(store, self.now, 1), 0)
        self.assertEqual(self.sync.due(store, at(10, 51), 1), 16)

    def test_retries_do_not_starve_other_codes_after_one_timeout(self):
        store = Mock()
        self.now = at(15, 6)
        self.send.side_effect = RequestError("timeout", stop_dataset=True)
        for _ in range(3):
            slots = self.sync.due(store, self.now, 1)
            report = self.sync.update(store, self.now, 1, slots, running)
            self.assertEqual(report["failed_segments"], 24)
        self.assertEqual([c.kwargs["params"]["code"] for c in self.send.call_args_list],
                         ["sh510300", "sh510310", "sh510050"])
        self.assertEqual(self.sync.due(store, self.now, 1), 0)
        self.assertEqual(self.sync.due(store, self.now, 1, manual=True), 48)
        store.apply_business_rows.assert_not_called()

    def test_switch_during_write_rolls_back_the_borrowed_store(self):
        store = Store("sqlite://")
        self.addCleanup(store.close)
        store.initialize()
        original = store._write_business_rows
        switched = False

        def write(*args):
            nonlocal switched
            result = original(*args)
            switched = True
            return result

        with patch.object(store, "_write_business_rows", side_effect=write):
            report = self.sync.update(store, self.now, 1, 15, lambda: switched)
        self.assertTrue(switched)
        self.assertEqual(report["status"], "interrupted")
        self.assertEqual(store.row_count(DATASET), 0)
        self.assertFalse(store.query_rows(self.profile)["rows"])

    def test_calendar_lookup_error_is_isolated_and_regular_session_reuses_scopes(self):
        self.trading.side_effect = RuntimeError("calendar unavailable")
        self.assertEqual(self.sync.due(None, self.now, 1, scopes={"rt_etf_k": None}), 15)
        self.trading.assert_not_called()
        with self.assertLogs("financedb.realtime_tracker_curve", level="WARNING"):
            self.assertIsNone(self.sync.due(None, at(15, 6), 1))

    def test_existing_worker_fills_missing_calendar_and_runs_after_quote_hours(self):
        self.now = at(15, 6)
        self.trading.return_value = None

        def fill(store, profiles, calendars, **kwargs):
            self.assertEqual(calendars, ["trade_cal"])
            self.trading.return_value = True

        with (patch.dict("os.environ", {"TUSHARE_TOKEN": "test-token", "FINANCEDB_PRECIOUS_REALTIME": "",
                                        "FINANCEDB_SECTOR_FLOW_REALTIME": "", "FINANCEDB_TENCENT_REALTIME": "",
                                        "FINANCEDB_GLOBAL_QUOTE_REALTIME": ""}),
              patch("financedb.ops.datetime", wraps=datetime) as clock,
              patch("financedb.ops.REALTIME_INTERVAL", 0.04),
              patch.object(JobManager, "_watch_schedule", return_value=None),
              patch("financedb.ops.realtime_schedule", return_value=({}, ())),
              patch("financedb.ops.run_ingestion", side_effect=fill) as ingestion,
              patch("financedb.ops.update_realtime", return_value=[]) as quotes):
            clock.now.return_value = self.now
            manager = JobManager("sqlite://", client_factory=lambda token: token, realtime_enabled=True)
            try:
                end = monotonic() + 6
                while monotonic() < end:
                    state = manager.state()["realtime"]
                    if state.get("tracker_curve") and state["status"] == "closed":
                        break
                    sleep(0.03)
                self.assertTrue(state["tracker_curve_enabled"])
                self.assertEqual(state["tracker_curve"]["status"], "complete", state)
                self.assertIn("15:00", state["tracker_curve"]["message"])
                self.assertEqual(manager.store.row_count(DATASET), 24)
                self.assertEqual(self.send.call_count, 24)
                ingestion.assert_called_once()
                quotes.assert_not_called()
                manager.clear_token()
                self.assertNotIn("tracker_curve", manager.state()["realtime"])
            finally:
                manager.close()
