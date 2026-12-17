"""Offline tests of live and backfilled turnover against synthetic Tencent responses."""

from datetime import date, datetime, timezone
import json
import unittest
from unittest.mock import patch

import httpx

from financedb import official_tracker_curve as adapter
from financedb.catalog import load_profiles
from financedb.ingest import IngestCancelled, IngestError, RequestError, SHANGHAI
from financedb.official_sources import OfficialClient
from financedb.tracker_grid import GRID_HHMM, complete, decode_intraday


DATASET = "etf_tracker_curve"
TODAY = date(2026, 12, 17)


def session(day="20261217"):
    return {"date": day, "data": [f"{t} 2.000 {n} {n * 200}.00" for n, t in enumerate(GRID_HHMM, 1)]}


def fixture(*days, symbol="sh510300", stamp="20261217150500"):
    quote = ["", "ETF", symbol[2:]] + [""] * 27 + [stamp]
    return {"code": 0, "data": {symbol: {"qt": {symbol: quote}, "data": list(days)}}}


def live_fixture(day=None, symbol="sh510300", stamp="20261217105523"):
    payload = fixture(symbol=symbol, stamp=stamp)
    payload["data"][symbol]["data"] = session() if day is None else day
    return payload


class TrackerGridTest(unittest.TestCase):
    def test_intraday_is_a_strict_sequence_of_yuan_amounts_not_a_closed_curve(self):
        self.assertEqual(decode_intraday('{"amounts_yuan":[0,1.1,1.1]}'), [0.0, 1.1, 1.1])
        self.assertFalse(complete({"amounts_yuan": [1.0] * 48}))
        self.assertFalse(complete([0] * 47 + [True]))
        self.assertTrue(complete([0] * 47 + [1]))
        for invalid in (None, {}, "", "null", "{}", "[]", "[1]", '{"amounts_yuan":[0],"extra":0}',
                        '{"amounts_yuan":1}', "[" * 2000 + "]" * 2000):
            with self.subTest(value=str(invalid)[:50]), self.assertRaises(ValueError):
                decode_intraday(invalid)
        for points in ([], [0] * 48, [True], [False], ["1"], [None], [1, 0], [-1], [float("nan")],
                       [float("inf")], [float("-inf")], [10**400]):
            with self.subTest(points=points), self.assertRaises(ValueError):
                decode_intraday(json.dumps({"amounts_yuan": points}))


class TrackerCurveSourceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = load_profiles()[DATASET]

    def setUp(self):
        self.calls = []
        self.clock = self.enterContext(patch.object(adapter, "datetime"))
        self.clock.now.return_value = datetime(2026, 12, 17, 15, 5, tzinfo=SHANGHAI)

    def client(self, payload):
        def respond(request):
            self.calls.append(request)
            return payload if isinstance(payload, httpx.Response) else httpx.Response(200, json=payload)

        return OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)

    def query(self, payload, code="510300.SH", day=TODAY, end=None, cancelled=None):
        params = {"ts_code": code, "start_date": day.isoformat(), "end_date": (end or day).isoformat()}
        with self.client(payload) as client:
            return client.query(self.profile, params, cancelled=cancelled)

    def live(self, payload, slots=17, now=datetime(2026, 12, 17, 10, 55, 23, tzinfo=SHANGHAI),
             code="510300.SH", cancelled=None):
        with self.client(payload) as client:
            return adapter.fetch_live(client, DATASET, code, now, slots, cancelled)

    def test_live_rebuilds_from_open_and_ignores_unfinished_minutes(self):
        current = session()
        current["data"] = current["data"][:16] + ["1055 2.00 17 3400.52", "1056 2.00 18 3600"]
        row = self.live(live_fixture(current))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(str(self.calls[0].url), "https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=sh510300")
        self.assertEqual(set(row), set(self.profile["fields"]))
        self.assertEqual(row["source"], "tencent_live")
        self.assertEqual(row["collected_at"], "2026-12-17T10:55:23+08:00")
        self.assertEqual(row["trade_date"], "20261217")
        self.assertEqual(row["ts_code"], "510300.SH")
        self.assertIsNone(row["amount_1500"])
        self.assertNotIn(" ", row["progress"])
        self.assertEqual(decode_intraday(row["progress"]), [200 * i for i in range(1, 17)] + [3400.52])
        # The next grid label can also be present even though that minute is still forming.
        early = datetime(2026, 12, 17, 10, 54, 59, tzinfo=SHANGHAI)
        row = self.live(live_fixture(current, stamp="20261217105459"), slots=16, now=early)
        self.assertEqual(decode_intraday(row["progress"])[-1], 3200)

    def test_live_prefix_spans_lunch_without_interpolation(self):
        for slots, stamp, local_time in ((1, "093500", "093500"), (24, "113000", "121500"),
                                         (25, "130500", "130500"), (47, "145500", "150459")):
            with self.subTest(slots=slots):
                now = datetime.fromisoformat(f"2026-12-17T{local_time}+08:00").astimezone(timezone.utc)
                row = self.live(live_fixture(symbol="sz159919", stamp="20261217" + stamp),
                                slots=slots, now=now, code="159919.SZ")
                self.assertEqual(self.calls[-1].url.params["code"], "sz159919")
                self.assertEqual(row["collected_at"], now.astimezone(SHANGHAI).isoformat())
                self.assertIsNone(row["amount_1500"])
                self.assertEqual(len(decode_intraday(row["progress"])), slots)
        short = session()
        short["data"].pop(16)
        with self.assertRaisesRegex(RequestError, "16/17.*10:55"):
            self.live(live_fixture(short))
        for replacement in ("0936 2.0 1 200", "1300 2.0 1 200", "0935 2.0 1 NaN", "0935 2.0 1 500"):
            current = session()
            current["data"][0] = replacement
            with self.subTest(replacement=replacement), self.assertRaises(RequestError):
                self.live(live_fixture(current))

    def test_live_rejects_quote_lag_wrong_date_wrong_code_and_missing_stamp(self):
        for stamp in ("20261217105459", "20261216150000", "20261218105523", "20261217105554",
                      "20261217105560", "", None):
            with self.subTest(stamp=stamp), self.assertRaises(RequestError):
                self.live(live_fixture(stamp=stamp))
        mismatch = live_fixture()
        mismatch["data"]["sh510300"]["qt"]["sh510300"][2] = "510310"
        missing = live_fixture()
        del missing["data"]["sh510300"]["qt"]
        short = live_fixture()
        short["data"]["sh510300"]["qt"]["sh510300"].pop()
        for payload in (mismatch, missing, short, live_fixture(session("20261216")), fixture(session())):
            with self.subTest(i=len(self.calls)), self.assertRaises(RequestError):
                self.live(payload)

    def test_live_close_requires_exact_complete_day_and_matches_backfill(self):
        now = self.clock.now.return_value
        current = session()
        current["data"].append("1530 2.0 50 10000")
        payload = live_fixture(current, stamp="20261217150000")
        row = self.live(payload, slots=48, now=now)
        historical, = self.query(fixture(current))
        self.assertEqual(row, {**historical, "source": "tencent_live"})
        self.assertEqual(row["amount_1500"], 9600)
        self.assertTrue(complete(json.loads(row["progress"])))
        with self.assertRaises(RequestError):
            self.live(live_fixture(stamp="20261217145959"), slots=48, now=now)
        current["data"].pop(47)
        with self.assertRaisesRegex(RequestError, "47/48"):
            self.live(payload, slots=48, now=now)

    def test_live_rejects_premature_slots_and_checks_cancellation(self):
        now = self.clock.now.return_value
        for args in (dict(slots=0), dict(slots=49), dict(slots=True), dict(slots=2.0),
                     dict(slots=48, now=now.replace(minute=4, second=59)),
                     dict(slots=18), dict(now=now.replace(tzinfo=None)), dict(now=now.replace(day=19))):
            with self.subTest(args=args), self.assertRaises(RequestError):
                self.live(live_fixture(), **args)
        with self.assertRaises(IngestCancelled):
            self.live(live_fixture(), cancelled=lambda: True)
        self.assertEqual(self.calls, [])
        with self.assertRaises(IngestCancelled):
            self.live(live_fixture(), cancelled=lambda: bool(self.calls))
        self.assertEqual(len(self.calls), 1)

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
