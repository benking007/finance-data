"""Synthetic A-share batches only. No network or real user data."""
from datetime import datetime, timedelta, timezone
import os
from threading import Event
import unittest
from unittest.mock import Mock, patch

from financedb.catalog import load_profiles
from financedb.ingest import RequestError
from financedb.ops import JobManager
from financedb.realtime import _utc_stamp, initialize_realtime, read_realtime, update_realtime
from financedb.realtime_participation import DATASET, Participation, participation_enabled
from financedb.realtime_query import RealtimeQuery
from financedb.storage import Store


NOW = datetime(2025, 1, 3, 2, 30, tzinfo=timezone.utc)
CODES = [f"801{i:03}.SI" for i in range(31)]
STOCKS = [f"600{i:03}.SH" for i in range(31)]


def member(stock, industry, **kw):
    return {"ts_code": stock, "l1_code": industry, "l1_name": f"模拟行业{industry}",
            "in_date": "20240101", **kw}


def stock_quote(amount=100, change=1, age=10):
    return {"close": 9 + change, "pre_close": 9, "amount": amount,
            "source_time": _utc_stamp(NOW - timedelta(seconds=age))}


class ParticipationTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        initialize_realtime(self.store)
        self.profile = load_profiles()["index_member_all"]
        self.store.apply_business_rows(self.profile, [
            *(member(stock, code) for stock, code in zip(STOCKS, CODES)),
            member("000001.SZ", CODES[1], out_date="20241231"),
            member("000001.SZ", CODES[0], in_date="20250101"),
            member("000002.SZ", CODES[0], in_date="20250107"),
        ])
        self.collector = Participation()
        self.quotes = {stock: stock_quote() for stock in STOCKS}
        self.quotes["000001.SZ"] = stock_quote(200, -1, 20)

    def publish(self, quotes, generation=1):
        return self.collector.update(self.store, quotes, generation, lambda: False, now=NOW)

    def test_local_batch_into_restricted_snapshot_without_any_reader_side_fetch(self):
        with patch.object(self.store, "scan_rows", wraps=self.store.scan_rows) as scan:
            report = self.publish(self.quotes)
            self.assertEqual((report["status"], report["rows"]), ("complete", 31), report)
            self.publish(self.quotes)
            self.assertEqual(scan.call_count, 1)
            self.publish(self.quotes, generation=2)
            self.assertEqual(scan.call_count, 2)
        rows = read_realtime(self.store, DATASET, CODES)
        self.assertAlmostEqual(sum(row["amount_share"] for row in rows.values()), 100)
        self.assertEqual({row["source_time"] for row in rows.values()}, {_utc_stamp(NOW - timedelta(seconds=20))})
        self.assertEqual({row["collected_at"] for row in rows.values()}, {_utc_stamp(NOW)})
        first = rows[CODES[0]]
        self.assertEqual((first["n_members"], first["n_traded"], first["advancers"], first["change_count"]),
                         (2, 2, 1, 2))
        self.assertAlmostEqual(first["amount_share"], 300 / 3300 * 100)
        self.assertEqual(first["coverage_pct"], 100)
        no_fetch = Mock()
        result = RealtimeQuery(self.store, no_fetch, no_fetch).quotes(DATASET, CODES[:2])
        self.assertEqual(result["status"], "complete")
        no_fetch.fetch.assert_not_called()
        no_fetch.query.assert_not_called()

    def test_incomplete_stale_mixed_or_regressing_batches_never_replace_the_previous_batch(self):
        self.publish(self.quotes)
        previous = read_realtime(self.store, DATASET, CODES)
        missing = self.quotes.copy()
        missing.pop(STOCKS[-1])
        for invalid in [{}, missing, self.quotes | {f"7000{i:02}.SH": stock_quote() for i in range(10)},
                        *[self.quotes | {STOCKS[-1]: q} for q in (
                            stock_quote(age=32), stock_quote(age=135), stock_quote(age=400),
                            stock_quote(age=86400), stock_quote(age=-40), stock_quote() | {"source_time": None},
                            stock_quote() | {"pre_close": 0}, stock_quote(0))]]:
            report = self.publish(invalid)
            self.assertEqual((report["status"], report["rows"]), ("failed", 0), report)
            self.assertEqual(read_realtime(self.store, DATASET, CODES), previous)

    def test_missing_group_and_cancellation_do_not_publish(self):
        report = self.collector.update(self.store, self.quotes, 1, lambda: True, now=NOW)
        self.assertEqual(report["status"], "interrupted")
        self.store.apply_business_rows(self.profile, [member("000003.SZ", "801999.SI")])
        self.assertEqual(self.publish(self.quotes, generation=2)["status"], "failed")
        self.assertFalse(read_realtime(self.store, DATASET, CODES))

    def test_capture_uses_only_the_current_successful_collection(self):
        capture = {"earlier": None}
        client = Mock()
        sh = [{"ts_code": STOCKS[0], "close": 20, "trade_time": "2025-01-03 10:30:00"}]
        client.query.side_effect = [sh, [], [], []]
        report, = update_realtime(self.store, client, scopes={"rt_k": None}, rt_k_batch=capture)
        self.assertEqual(report["status"], "complete")
        self.assertEqual(list(capture), STOCKS[:1])
        self.assertEqual(client.query.call_count, 4)
        client.query.side_effect = [sh, RequestError("blocked", status="blocked")]
        report, = update_realtime(self.store, client, scopes={"rt_k": None}, rt_k_batch=capture)
        self.assertEqual(report["status"], "partial")
        self.assertFalse(capture)

    def test_worker_opt_in_does_not_start_an_extra_refresh(self):
        for enabled in (False, True):
            triggered = Event()
            captures = []

            def refresh(store, client, **options):
                captures.append("rt_k_batch" in options)
                if captures[-1]:
                    options["rt_k_batch"].update(self.quotes)
                else:
                    triggered.set()
                return [{"id": "rt_k", "rows": len(self.quotes), "status": "complete"}]

            def publish(store, quotes, generation, cancelled):
                self.assertEqual(quotes, self.quotes)
                triggered.set()
                return {"id": DATASET, "rows": 31, "status": "complete"}

            with (self.subTest(enabled=enabled),
                  patch.dict(os.environ, {"TUSHARE_TOKEN": "fixture", "FINANCEDB_PRECIOUS_REALTIME": "",
                                          "FINANCEDB_TENCENT_REALTIME": "", "FINANCEDB_GLOBAL_QUOTE_REALTIME": "",
                                          "FINANCEDB_SECTOR_FLOW_REALTIME": "",
                                          "FINANCEDB_SW_PARTICIPATION_REALTIME": "1" if enabled else ""}),
                  patch("financedb.ops.realtime_schedule", return_value=({"rt_k": None}, ())),
                  patch("financedb.ops.update_realtime", side_effect=refresh),
                  patch.object(Participation, "update", side_effect=publish) as collector):
                self.assertEqual(participation_enabled(), enabled)
                manager = JobManager("sqlite://", client_factory=lambda token: token, realtime_enabled=True)
                try:
                    self.assertTrue(triggered.wait(3))
                    self.assertEqual(captures, [enabled])
                    self.assertEqual(collector.call_count, int(enabled))
                    self.assertEqual(manager.state()["realtime"]["sw_participation_enabled"], enabled)
                finally:
                    manager.close()
