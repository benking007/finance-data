"""The two-market figure must never depend on sector coverage or sector grants."""

from contextlib import closing
from datetime import datetime
import unittest
from unittest.mock import patch

import httpx

from financedb.ingest import SHANGHAI
from financedb.realtime import initialize_realtime, read_realtime, realtime_catalog
from financedb.realtime_market_flow import parse_market_flow, update_market_flow
from financedb.storage import Store


def at(hour, minute, day=18):
    return datetime(2026, 12, day, hour, minute, tzinfo=SHANGHAI)


def series(*lines):
    return {"rc": 0, "data": {"code": "000001", "market": 1, "name": "上证指数", "klines": list(lines)}}


class MarketFlowTest(unittest.TestCase):
    def setUp(self):
        self.store = self.enterContext(closing(Store("sqlite://")))
        self.store.initialize()
        initialize_realtime(self.store)

    def update(self, *lines, now):
        def respond(request):
            params = request.url.params
            self.assertEqual(request.url.path, "/api/qt/stock/fflow/kline/get")
            self.assertEqual((params["secid"], params["secid2"], params["klt"]), ("1.000001", "0.399001", "1"))
            self.assertEqual(params["fields2"], "f51,f52,f53,f54,f55,f56")
            return httpx.Response(200, json=series(*lines))

        return update_market_flow(self.store, transport=httpx.MockTransport(respond), now=now)

    def read(self):
        return read_realtime(self.store, "rt_market_flow", ["SHSZ"])["SHSZ"]

    def test_combined_market_uses_last_cumulative_minute_and_yuan(self):
        report = self.update("2026-12-18 14:59,-36573203763,29131766848,7441435962,-20388384130,-16184819633",
                             "2026-12-18 15:00,-34780490547,28378813136,6401676730,-20118676866,-14661813681",
                             now=at(15, 3))
        self.assertEqual((report["id"], report["status"], report["rows"]), ("rt_market_flow", "complete", 1))
        self.assertEqual(report["source_end"], self.read()["source_time"])
        self.assertEqual(report["collected_at"], self.read()["collected_at"])
        row = self.read()
        self.assertEqual((row["net_amount"], row["buy_lg_amount"], row["buy_elg_amount"]),
                         (-34780490547, -20118676866, -14661813681))
        self.assertEqual(row["source_time"], "2026-12-18T07:00:00.000000Z")
        self.assertEqual(row["collected_at"], "2026-12-18T07:03:00.000000Z")
        self.assertFalse(read_realtime(self.store, "rt_sector_flow", ["SHSZ"]))
        self.assertNotIn("rt_market_flow", {d["id"] for d in realtime_catalog()})

    def test_clock_boundaries_and_zero_net(self):
        lunch = series("2026-12-18 11:30,0,0,0,-12,12")
        self.assertEqual(parse_market_flow(lunch, observed=at(12, 30))["net_amount"], 0)
        for minute, now in (("11:30", at(13, 0)), ("12:00", at(12, 1)), ("14:59", at(15, 1)),
                            ("15:01", at(15, 2)), ("14:50", at(14, 55)), ("14:58", at(14, 55))):
            with self.subTest(minute=minute), self.assertRaises(ValueError):
                parse_market_flow(series(f"2026-12-18 {minute},0,0,0,-12,12"), observed=now)

    def test_bad_tail_old_batch_or_outage_preserves_last_success(self):
        now = at(10, 3)
        current = "2026-12-18 10:02,20,0,0,-10,30"
        self.assertEqual(self.update(current, now=now)["status"], "complete")
        previous = self.read()
        for invalid in ("2026-12-18 10:01,0,0,0,0,0", "2026-12-17 10:03,0,0,0,0,0",
                        "2026-12-19 10:03,0,0,0,0,0", "2026-12-18 10:03,20,0,0,-10,25",
                        "2026-12-18 10:03,nan,0,0,1,2", "2026-12-18 10:03,1,0,0,-,1",
                        "2026-12-18 10:03,1,0,0,1", "bad,1,0,0,0,1", None):
            with self.subTest(invalid=invalid):
                report = self.update(current, invalid, now=now)
                self.assertEqual((report["status"], report["rows"]), ("failed", 0))
                self.assertEqual(self.read(), previous)
        with patch("financedb.realtime_market_flow.ops_log.emit") as emit:
            report = update_market_flow(self.store, transport=httpx.MockTransport(lambda _: httpx.Response(502)), now=now)
        self.assertEqual((report["status"], report["rows"]), ("failed", 0))
        self.assertIn("HTTP 502", report["message"])
        self.assertEqual(emit.call_args.kwargs["http_status"], 502)
        self.assertEqual(emit.call_args.kwargs["dataset_id"], "rt_market_flow")
        self.assertEqual(self.read(), previous)

    def test_missing_series_and_wrong_market_rejected(self):
        for body in (None, {"rc": 102}, series(), {"rc": 0, "data": {"code": "399001", "market": 0,
                                                                   "klines": ["2026-12-18 10:00,5,0,0,2,3"]}}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                parse_market_flow(body, observed=at(10, 0))
