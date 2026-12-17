"""Offline unit tests for the tracker's Tushare 1min conversion."""

from datetime import date, datetime, timezone
from decimal import Decimal
import json
import unittest

from financedb.tracker_grid import complete
from financedb.tracker_minutes import NO_BARS, ROW_LIMIT, build_curves


CODE = "510330.SH"
TODAY = date(2026, 12, 17)
PREVIOUS = date(2026, 12, 16)
NOW = datetime(2026, 12, 17, 7, 5, tzinfo=timezone.utc)


def session(day=TODAY, code=CODE):
    return [{"ts_code": code, "trade_time": f"{day} {m // 60:02d}:{m % 60:02d}:00",
             "close": Decimal("2.00"), "vol": 100, "amount": 200}
            for m in (*range(570, 691), *range(781, 901))]


class TrackerMinuteTest(unittest.TestCase):
    def test_full_ohlc_rows_accept_trade_amount_rounded_to_yuan(self):
        rows = session()
        rows[0].update(open=3.983, high=3.983, low=3.983, close=3.983, vol=20700.0, amount=82448.0)
        rows[-1].update(open=3.991, high=3.991, low=3.991, close=3.991, vol=800600.0, amount=3194805.0)
        valid, issues = build_curves(rows, CODE, [TODAY], NOW)
        self.assertFalse(issues)
        self.assertEqual(valid[0]["amount_1500"], 82448 + 239 * 200 + 3194805)

    def test_reverse_auction_lunch_and_after_hours(self):
        rows = session()
        rows[0].update(vol=1000, amount="2000.20")
        rows.extend(rows[1] | {"trade_time": f"{TODAY} {clock}:00"}
                    for clock in ("09:25", "11:31", "13:00", "15:01", "15:30"))
        rows.reverse()
        valid, problems = build_curves(rows, CODE, [TODAY], NOW)
        self.assertEqual(problems, {})
        item, = valid
        points = json.loads(item["progress"])
        self.assertTrue(complete(points))
        self.assertEqual(points, [round((2000.2 + 1000 * i) / 50000.2, 7) for i in range(1, 49)])
        self.assertEqual(item, {"ts_code": CODE, "trade_date": "20261217", "source": "tushare_etf_mins",
                                "progress": json.dumps(points, separators=(",", ":")),
                                "amount_1500": 50000.2, "collected_at": "2026-12-17T15:05:00+08:00"})

    def test_mixed_days_validate_independently_and_only_return_requested_days(self):
        code = "159919.SZ"
        missing, ignored = date(2026, 12, 14), date(2026, 12, 15)
        bars = session(PREVIOUS, code)
        bars[121].update(vol=50, amount="100.01")
        rows = session(TODAY, code)[1:] + session(ignored, code) + bars
        valid, problems = build_curves(rows, code, [missing, PREVIOUS, TODAY], NOW)
        self.assertEqual(problems[missing], NO_BARS)
        self.assertIn("09:30", problems[TODAY])
        self.assertEqual([r["trade_date"] for r in valid], ["20261216"])
        self.assertEqual(valid[0]["amount_1500"], 48100.01)
        points = json.loads(valid[0]["progress"])
        self.assertAlmostEqual(points[23], 24200 / 48100.01, places=7)
        self.assertAlmostEqual(points[24], 25100.01 / 48100.01, places=7)

    def test_missing_minute_cannot_be_replaced_by_other_rows(self):
        for idx in (0, 1, 4, 5, 120, 121, 240):
            rows = session()
            clock = rows.pop(idx)["trade_time"][11:16]
            with self.subTest(clock=clock):
                valid, problems = build_curves(rows + [rows[10]], CODE, [TODAY], NOW)
                self.assertEqual(valid, [])
                self.assertIn(clock, problems[TODAY])

    def test_identical_bars_are_counted_once_and_conflicts_fail_the_day(self):
        rows = session()
        result, issues = build_curves(rows + [rows[3] | {"amount": "200.0"}], CODE, [TODAY], NOW)
        self.assertFalse(issues)
        self.assertEqual(result[0]["amount_1500"], 48200)
        for delta in ({"vol": 101}, {"amount": 201}, {"close": "2.1"}, {"high": 2.4}):
            with self.subTest(delta=delta):
                result, issues = build_curves(rows + [rows[3] | delta], CODE, [TODAY], NOW)
                self.assertFalse(result)
                self.assertIn("冲突", issues[TODAY])

    def test_bad_units_values_times_or_wrong_symbol(self):
        for delta in ({"ts_code": "510300.SH"}, {"freq": "5min"}, {"close": 0}, {"close": float("nan")},
                      {"vol": 100.5}, {"vol": -100}, {"vol": 0}, {"vol": 1}, {"amount": "0.20"},
                      {"amount": True}, {"amount": "Infinity"}, {"amount": None}, {"amount": -1},
                      {"amount": "1e999999"}, {"trade_time": f"{TODAY} 10:45:30"}):
            with self.subTest(delta=delta):
                rows = session()
                rows[75].update(delta)
                result, issues = build_curves(rows, CODE, [TODAY], NOW)
                self.assertFalse(result)
                self.assertIn(TODAY, issues)

    def test_zero_volume_minute_and_suspended_day(self):
        rows = session()
        for row in rows:
            row.update(vol=0, amount=0)
        result, issues = build_curves(rows, CODE, [TODAY], NOW)
        self.assertFalse(result)
        self.assertIn("成交额为零", issues[TODAY])
        rows[-1].update(vol=100, amount=200)
        result, issues = build_curves(rows, CODE, [TODAY], NOW)
        self.assertFalse(issues)
        self.assertEqual(json.loads(result[0]["progress"]), [0] * 47 + [1])

    def test_limit_and_unassignable_rows_reject_the_batch(self):
        rows = session()
        for extra, hint in (([rows[1]] * (ROW_LIMIT - len(rows)), "8000"),
                            ([{"trade_time": "n/a"}], "交易日期"), ([{}], "交易日期"),
                            ([{"trade_time": "2026-W51-4 09:30:00"}], "交易日期")):
            result, issues = build_curves(rows + extra, CODE, [PREVIOUS, TODAY], NOW)
            self.assertFalse(result)
            self.assertEqual(set(issues), {PREVIOUS, TODAY})
            self.assertIn(hint, issues[TODAY])

    def test_collect_before_close_fails_only_for_unavailable_days(self):
        tomorrow, saturday = date(2026, 12, 18), date(2026, 12, 12)
        result, issues = build_curves(session(PREVIOUS) + session(), CODE, [saturday, PREVIOUS, TODAY, tomorrow],
                                      NOW.replace(minute=4, second=59))
        self.assertEqual([r["trade_date"] for r in result], ["20261216"])
        self.assertEqual(set(issues), {saturday, TODAY, tomorrow})
        self.assertIn("15:05", issues[TODAY])
        with self.assertRaises(ValueError):
            build_curves([], CODE, [TODAY], NOW.replace(tzinfo=None))
        with self.assertRaises(ValueError):
            build_curves([], "510330", [TODAY], NOW)
