from datetime import datetime, timezone
import unittest

from financedb.catalog import load_profiles
from financedb.realtime import REALTIME_DATASETS
from financedb.realtime_sessions import (
    FUTURES_EXCHANGES, SHANGHAI, active_cash_dataset, active_futures_code, realtime_schedule,
)
from financedb.storage import Store


class RealtimeSessionsTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.profiles = load_profiles()

    def set_sessions(self, dataset, sessions, exchange=None):
        rows = [{"cal_date": day, "is_open": int(status)} for day, status in sessions.items()]
        if exchange:
            rows = [row | {"exchange": exchange} for row in rows]
        self.store.commit_partition(self.profiles[dataset], f"{dataset}-{exchange}", {}, rows)

    def set_all_futures(self, sessions):
        for exchange in FUTURES_EXCHANGES.values():
            self.set_sessions("fut_trade_cal", sessions, exchange)

    def schedule(self, value):
        local = datetime.fromisoformat(value).replace(tzinfo=SHANGHAI)
        return realtime_schedule(self.store, local.astimezone(timezone.utc))

    def test_separate_market_hours_and_breaks(self):
        friday = {"20261204": True}
        self.set_sessions("trade_cal", friday, "SSE")
        self.set_sessions("hk_tradecal", friday)
        self.set_all_futures(friday)

        scopes, missing = self.schedule("2026-12-04 10:00")
        self.assertEqual(set(scopes), set(REALTIME_DATASETS))
        self.assertFalse(missing)
        self.assertEqual(scopes["rt_fut_min"], {"GFE", *FUTURES_EXCHANGES})
        scopes, _ = self.schedule("2026-12-04 10:15")
        self.assertEqual(scopes["rt_fut_min"], {"CFX"})
        self.assertEqual(self.schedule("2026-12-04 11:30"), ({"rt_hk_k": None}, ()))
        self.assertEqual(self.schedule("2026-12-04 12:30"), ({}, ()))
        self.assertEqual(self.schedule("2026-12-04 15:00"), ({"rt_hk_k": None, "rt_fut_min": {"CFX"}}, ()))
        self.assertEqual(self.schedule("2026-12-04 15:15"), ({"rt_hk_k": None}, ()))
        self.assertEqual(self.schedule("2026-12-04 16:00"), ({}, ()))

    def test_local_calendars_and_hong_kong_half_day(self):
        eve = "20260216"
        self.set_sessions("trade_cal", {eve: False}, "SSE")
        self.set_sessions("hk_tradecal", {eve: True})
        self.set_all_futures({eve: False})
        self.assertEqual(self.schedule("2026-02-16 10:00"), ({"rt_hk_k": None}, ()))
        self.assertEqual(self.schedule("2026-02-16 14:00"), ({}, ()))

    def test_friday_night_and_saturday_morning_use_monday_calendar(self):
        self.set_all_futures({"20261204": True, "20261207": True})
        self.assertEqual(self.schedule("2026-12-04 21:00"), ({"rt_fut_min": {"DCE", "ZCE", "SHF", "INE"}}, ()))
        self.assertEqual(self.schedule("2026-12-04 23:00"), ({"rt_fut_min": {"SHF", "INE"}}, ()))
        self.assertEqual(self.schedule("2026-12-05 00:30"), ({"rt_fut_min": {"SHF", "INE"}}, ()))
        self.assertEqual(self.schedule("2026-12-05 02:30"), ({}, ()))
        self.assertEqual(self.schedule("2026-12-05 14:00"), ({}, ()))
        self.assertEqual(self.schedule("2026-12-06 21:30"), ({}, ()))
        self.assertEqual(self.schedule("2026-12-07 01:00"), ({}, ()))

    def test_skips_holiday_eve_and_requests_missing_calendar_only_in_possible_session(self):
        self.set_all_futures({"20260403": True, "20260406": False})
        self.assertEqual(self.schedule("2026-04-03 21:33"), ({}, ()))
        self.assertEqual(self.schedule("2026-04-04 01:33"), ({}, ()))
        self.assertEqual(self.schedule("2026-04-07 20:59"), ({}, ()))
        self.assertEqual(self.schedule("2026-04-07 21:01"), ({}, ("fut_trade_cal",)))
        self.assertEqual(self.schedule("2026-04-07 10:30"), ({}, ("fut_trade_cal", "hk_tradecal", "trade_cal")))

    def test_closed_venue_and_missing_venue_do_not_block_open_venue(self):
        day = "20261202"
        self.set_sessions("trade_cal", {day: True}, "SZSE")
        self.set_sessions("hk_tradecal", {day: False})
        self.set_sessions("fut_trade_cal", {day: True}, "DCE")
        self.set_sessions("fut_trade_cal", {day: False}, "CZCE")
        scopes, missing = self.schedule("2026-12-02 09:30")
        self.assertIn("rt_k", scopes)
        self.assertNotIn("rt_hk_k", scopes)
        self.assertEqual(scopes["rt_fut_min"], {"DCE", "GFE"})
        self.assertEqual(missing, ("fut_trade_cal",))

    def test_only_open_products_are_requested_after_market_specific_cutoffs(self):
        evening = datetime(2026, 12, 4, 22, 10, tzinfo=SHANGHAI)
        self.assertTrue(active_futures_code("RB2612.SHF", evening))
        self.assertTrue(active_futures_code("BZ2701.DCE", evening))
        self.assertTrue(active_futures_code("L2701F.DCE", evening))
        self.assertTrue(active_futures_code("CF701.ZCE", evening))
        self.assertFalse(active_futures_code("JD2701.DCE", evening))
        self.assertFalse(active_futures_code("LG2701.DCE", evening))
        self.assertFalse(active_futures_code("AP701.ZCE", evening))
        self.assertFalse(active_futures_code("WR2701.SHF", evening))
        self.assertFalse(active_futures_code("EC2702.INE", evening))
        self.assertFalse(active_futures_code("LC2701.GFE", evening))
        overnight = datetime(2026, 12, 5, 1, 15, tzinfo=SHANGHAI)
        self.assertTrue(active_futures_code("SC2701.INE", overnight))
        self.assertTrue(active_futures_code("AU2612.SHF", overnight))
        self.assertFalse(active_futures_code("CU2701.SHF", overnight))
        self.assertFalse(active_futures_code("RB2701.SHF", overnight))
        financial = datetime(2026, 12, 4, 15, 10, tzinfo=SHANGHAI)
        self.assertTrue(active_futures_code("T2703.CFX", financial))
        self.assertFalse(active_futures_code("IF2612.CFX", financial))

    def test_cash_batch_gate_stops_on_market_specific_close(self):
        continuous = datetime(2026, 12, 4, 11, 45, tzinfo=SHANGHAI)
        self.assertTrue(active_cash_dataset("rt_hk_k", continuous))
        self.assertFalse(active_cash_dataset("rt_k", continuous))
        evening = datetime(2026, 12, 4, 16, 0, tzinfo=SHANGHAI)
        self.assertFalse(active_cash_dataset("rt_hk_k", evening))
        half_day = datetime(2026, 12, 31, 13, 30, tzinfo=SHANGHAI)
        self.assertFalse(active_cash_dataset("rt_hk_k", half_day))


if __name__ == "__main__":
    unittest.main()
