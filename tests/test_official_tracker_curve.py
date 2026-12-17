"""Offline tests of the ETF turnover backfill against synthetic Tencent responses."""

from datetime import date, datetime
import json
import unittest
from unittest.mock import patch

import httpx

from financedb import official_tracker_curve as adapter
from financedb.catalog import load_profiles
from financedb.ingest import IngestCancelled, IngestError, RequestError, SHANGHAI
from financedb.official_sources import OfficialClient
from financedb.tracker_grid import GRID_HHMM


DATASET = "etf_tracker_curve"
TODAY = date(2026, 12, 17)


def session(day="20261217"):
    return {"date": day, "data": [f"{t} 2.000 {n} {n * 200}.00" for n, t in enumerate(GRID_HHMM, 1)]}


def fixture(*days, symbol="sh510300", stamp="20261217150500"):
    quote = ["", "ETF", symbol[2:]] + [""] * 27 + [stamp]
    return {"code": 0, "data": {symbol: {"qt": {symbol: quote}, "data": list(days)}}}


class TrackerCurveSourceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = load_profiles()[DATASET]

    def setUp(self):
        self.calls = []
        self.clock = self.enterContext(patch.object(adapter, "datetime"))
        self.clock.now.return_value = datetime(2026, 12, 17, 15, 5, tzinfo=SHANGHAI)

    def query(self, payload, code="510300.SH", day=TODAY, end=None, cancelled=None):
        def respond(request):
            self.calls.append(request)
            return payload if isinstance(payload, httpx.Response) else httpx.Response(200, json=payload)

        params = {"ts_code": code, "start_date": day.isoformat(), "end_date": (end or day).isoformat()}
        with OfficialClient(transport=httpx.MockTransport(respond), min_interval=0) as client:
            return client.query(self.profile, params, cancelled=cancelled)

    def test_complete_curve_uses_cumulative_yuan_and_exact_close(self):
        self.assertEqual(len(GRID_HHMM), 48)
        self.assertEqual([GRID_HHMM[i] for i in (0, 23, 24, 41, 47)], ["0935", "1130", "1305", "1430", "1500"])
        today = session()
        lines = today["data"]
        lines.extend([lines[0], "0930 2.00 0 0", "1300 2.00 24 4800", "1459 2.00 47 9400", "1530 2.00 51 10200"])
        lines.reverse()
        row, = self.query(fixture(session("20261216"), today))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(str(self.calls[0].url), "https://web.ifzq.gtimg.cn/appstock/app/day/query?code=sh510300")
        self.assertEqual(self.calls[0].method, "GET")
        self.assertEqual(set(row), set(self.profile["fields"]))
        self.assertEqual(row["trade_date"], "20261217")
        self.assertEqual(row["ts_code"], "510300.SH")
        self.assertEqual(row["amount_1500"], 9600.0)
        self.assertEqual(row["source"], "tencent")
        self.assertEqual(row["collected_at"], "2026-12-17T15:05:00+08:00")
        self.assertNotIn(" ", row["progress"])
        self.assertEqual(json.loads(row["progress"]), [round(i / 48, 7) for i in range(1, 49)])

    def test_historical_sz_symbol_and_small_or_unchanged_amounts(self):
        old = session("20261216")
        old["data"][:3] = ["0935 0.010 0 0", "0940 0.010 1 1.01", "0945 0.010 1 1.01"]
        old["data"][-1] = "1500 2.003 48 9601.71"
        self.clock.now.return_value = self.clock.now.return_value.replace(hour=9)
        row, = self.query(fixture(session(), old, symbol="sz159919", stamp="20261217090000"),
                          code="159919.SZ", day=date(2026, 12, 16))
        self.assertEqual(self.calls[0].url.params["code"], "sz159919")
        self.assertEqual(row["amount_1500"], 9601.71)
        self.assertEqual(json.loads(row["progress"])[:3], [0, 0.0001052, 0.0001052])

    def test_bad_requests_do_not_call_upstream(self):
        self.clock.now.return_value = self.clock.now.return_value.replace(minute=4, second=59)
        with self.assertRaisesRegex(RequestError, "15:05"):
            self.query(fixture(session()))
        for args in (dict(day=date(2026, 12, 18)), dict(day=date(2026, 12, 13)),
                     dict(day=date(2026, 12, 16), end=TODAY), dict(code="600000.SH")):
            with self.subTest(args=args), self.assertRaises(IngestError):
                self.query(fixture(session()), **args)
        self.assertEqual(self.calls, [])

    def test_missing_slot_is_not_filled_from_lunch_after_hours_or_another_date(self):
        for i, replacement in ((0, "0936"), (23, "1300"), (47, "1459"), (47, "1501"), (47, "1530")):
            current = session()
            current["data"][i] = replacement + current["data"][i][4:]
            with self.subTest(i=i, replacement=replacement), self.assertRaisesRegex(RequestError, "47/48"):
                self.query(fixture(current, session("20261216")))

    def test_negative_decreasing_malformed_or_misscaled_values_fail_closed(self):
        for line in ("1015 2.00 9 -1800", "1015 2.00 9 NaN", "1015 2.00 9 Infinity",
                     "1015 2.00 9 0.18", "1015 2.00 9 18000000", "1015 2.00 9 1500",
                     "1015 2.00 7 1800", "1015 2.00 9", "1015 2.00 9 1800 3"):
            current = session()
            current["data"][8] = line
            with self.subTest(line=line), self.assertRaises(RequestError):
                self.query(fixture(current))
        with self.assertRaisesRegex(RequestError, "大于零"):
            self.query(fixture({"date": "20261217", "data": [f"{t} 2.00 0 0" for t in GRID_HHMM]}))

    def test_conflicting_duplicates_and_wrong_identity_fail_closed(self):
        conflict = session()
        conflict["data"].append("0935 2.00 1 199.95")
        mismatch = fixture(session())
        mismatch["data"]["sh510300"]["qt"]["sh510300"][2] = "510310"
        for payload in (fixture(conflict), fixture(session(), session()), fixture(session(), symbol="sz159919"),
                        fixture(session(), stamp="20261217145959"), mismatch, fixture(session("20261216")),
                        fixture({"date": "20261217", "data": []}), fixture(), {"code": -1}, {}):
            with self.subTest(i=len(self.calls)), self.assertRaises(RequestError):
                self.query(payload)

    def test_cancel_before_and_after_request_and_ignore_untrusted_redirect(self):
        with self.assertRaises(IngestCancelled):
            self.query(fixture(session()), cancelled=lambda: True)
        self.assertFalse(self.calls)
        with self.assertRaises(IngestCancelled):
            self.query(fixture(session()), cancelled=lambda: bool(self.calls))
        self.assertEqual(len(self.calls), 1)
        for response in (httpx.Response(302, headers={"Location": "https://example.invalid"}),
                         httpx.Response(404), httpx.Response(200, text="<html>unavailable</html>")):
            with self.subTest(status=response.status_code), self.assertRaises(RequestError):
                self.query(response)
        self.assertEqual(len(self.calls), 4)
