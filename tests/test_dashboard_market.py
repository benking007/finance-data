"""Synthetic observations only. No network, local database or wall clock."""
from datetime import date, timedelta
import unittest

from financedb.dashboard_market import daily_leader, due_dates, market_coverage, verified_crowding


DATES = [date(2026, 9, 1) + timedelta(days=i) for i in range(96)]
CAL = {d.isoformat(): d.weekday() < 5 for d in DATES}
OPEN = [d for d in CAL if CAL[d]]


def prices(days, value=100):
    return [(day, value) for day in days]


class MarketContinuityTest(unittest.TestCase):
    def test_due_calendar_window_distinguishes_a_hole_from_a_late_last_close(self):
        due = OPEN[-2]
        series = {"sse": prices(OPEN[:-2]),
                  "hs300": prices(OPEN[:-8] + OPEN[-7:-1]) + [(OPEN[-8], 0)]}
        result = market_coverage(series, {"SSE": CAL}, {"SSE": due})
        for item in result.values():
            self.assertEqual((item["basis"], item["start"], item["end"]), ("calendar", OPEN[-22], due))
            self.assertEqual((item["expectedCount"], item["actualCount"]), (21, 20))
            self.assertFalse(item["volatilityReady"])
        self.assertEqual(result["sse"]["missing"], [due])
        self.assertTrue(result["sse"]["lagging"])
        self.assertFalse(result["sse"]["comparable"])
        self.assertEqual(result["hs300"]["missing"], [OPEN[-8]])
        self.assertFalse(result["hs300"]["lagging"])
        self.assertTrue(result["hs300"]["comparable"])

    def test_cross_checks_stay_in_market_and_use_only_observed_days(self):
        series = {"nasdaq": prices(OPEN[:-1]), "spx": prices(OPEN[:-4] + OPEN[-3:]),
                  "sse": prices(OPEN[:-2]), "cyb": prices(OPEN[:-3])}
        result = market_coverage(series)
        self.assertEqual(result["nasdaq"]["basis"], "peers")
        self.assertEqual(result["nasdaq"]["missing"], [OPEN[-1]])
        self.assertEqual(result["spx"]["missing"], [OPEN[-4]])
        self.assertFalse(result["sse"]["lagging"])
        self.assertEqual(result["cyb"]["missing"], [OPEN[-3]])
        self.assertTrue(result["sse"]["volatilityReady"])

    def test_no_stock_calendar_assumptions_for_oil_gold_bonds_or_crypto(self):
        series = {key: prices(OPEN[:-1]) for key in ("gold", "bond", "oil")}
        series.update(sse=prices(OPEN), btc=prices(list(CAL)[:-1]))
        due = DATES[-1].isoformat()
        result = market_coverage(series, {"SSE": CAL}, {"btc": due})
        for key in ("gold", "bond", "oil"):
            self.assertEqual(result[key]["basis"], "observed")
            self.assertEqual(result[key]["missing"], [])
            self.assertIsNone(result[key]["expectedCount"])
        self.assertEqual(result["btc"]["basis"], "natural")
        self.assertEqual(result["btc"]["missing"], [due])
        self.assertEqual(result["btc"]["actualCount"], 20)

    def test_leader_requires_unique_positive_display_change_and_comparable_pair(self):
        def leader(**observations):
            series = {key: [(prior, 100), (OPEN[-1], value)] for key, (prior, value) in observations.items()}
            return daily_leader(series, market_coverage(series), OPEN[-1])
        day, older = OPEN[-2], OPEN[-3]
        self.assertEqual(leader(sse=(day, 100), cyb=(day, 101)), "cyb")
        self.assertIsNone(leader(sse=(day, 99), cyb=(day, 100)))
        self.assertIsNone(leader(sse=(day, 101), cyb=(day, 101.001)))
        self.assertIsNone(leader(sse=(day, 102)))
        self.assertIsNone(leader(sse=(day, 101), spx=(older, 105)))
        self.assertIsNone(leader(sse=(day, 101), cyb=(day, 102), spx=(older, 103), nasdaq=(older, 105)))

    def test_confirmed_month_end_never_uses_an_earlier_trade_in_the_same_month(self):
        points = [("2026-09-30", 42), ("2026-10-30", 61), ("2026-11-27", 100), ("2026-12-01", 31)]
        stale = verified_crowding(points, CAL)
        self.assertEqual((stale["status"], stale["expectedMonthDay"]), ("stale", "2026-11-30"))
        self.assertEqual((stale["monthDay"], stale["share"], stale["months"]), ("2026-10-30", 61, 2))
        self.assertEqual(stale["daily"]["date"], "2026-12-01")
        self.assertIn("2026-11-30", stale["reason"])
        self.assertIsNone(stale["daily"]["avg20"])
        current = verified_crowding(points + [("2026-11-30", 32)], CAL)
        self.assertEqual((current["status"], current["share"], current["pct"]), ("current", 32, 33.3))
        self.assertEqual((current["months"], current["mean"]), (3, 45))

    def test_missing_or_truncated_calendar_and_insufficient_daily_coverage(self):
        points = [("2026-10-30", 61), ("2026-11-02", 51)]
        for calendar in (None, {"2026-10-30": True}):
            result = verified_crowding(points, calendar)
            self.assertEqual(result["status"], "unverified")
            self.assertIsNone(result["share"])
        self.assertEqual(verified_crowding(points[1:], CAL)["status"], "missing")
        result = verified_crowding(points, CAL)
        self.assertEqual(result["monthDay"], "2026-10-30")
        self.assertIsNone(result["pct"])
        self.assertIsNone(verified_crowding(prices(OPEN[-19:]), CAL)["daily"]["avg20"])
        self.assertIsNone(verified_crowding(prices(OPEN[:-3] + OPEN[-2:]), CAL)["daily"]["avg20"])
        daily = verified_crowding(prices(OPEN[-20:], 36), CAL)["daily"]
        self.assertEqual(daily["avg20"], 36)
        self.assertIsNone(daily["chg20"])
        self.assertEqual(verified_crowding(prices(OPEN), CAL)["daily"]["chg20"], 0)


class MarketPayloadTest(unittest.TestCase):
    def test_missing_close_blocks_spurious_volatility_and_repair_restores_it(self):
        from contextlib import closing
        from financedb.dashboard import DashboardService
        from financedb.dashboard_data import SeriesCache

        with closing(SeriesCache(":memory:")) as cache:
            service = DashboardService(None, cache, today=lambda: DATES[-1])
            service.catalog = {"index_daily": {}, "global_asset_daily": {}}
            def put(key, days):
                cache.replace_rows("close:" + key, [(d, "", {"close": 100 + i}) for i, d in enumerate(days)],
                                   since="2026-01-01", keep_from="2026-01-01")
            put("sse", OPEN)
            put("hs300", [d for d in OPEN if d != OPEN[-8]])
            put("btc", [d for d in CAL if d != list(CAL)[-2]])
            def assets():
                return {x["id"]: x for x in service._assets()["assets"]}
            rows = assets()
            self.assertIsNone(rows["btc"]["vol"])
            self.assertIsNone(rows["btc"]["chgPct"])
            self.assertIsNone(rows["hs300"]["vol"])
            self.assertEqual(rows["hs300"]["coverage"]["missing"], [OPEN[-8]])
            self.assertEqual(rows["sse"]["vol"]["perYear"], 244)
            put("hs300", OPEN)
            put("btc", list(CAL))
            rows = assets()
            self.assertEqual(rows["btc"]["vol"]["perYear"], 244)
            self.assertEqual(rows["hs300"]["vol"]["base"], OPEN[-21])

    def test_baseline_precedes_weekend_and_exactly_21_closes_give_one_volatility(self):
        from financedb.dashboard_data import trend_block, volatility_block

        first = date(2025, 12, 12)
        values = [((first + timedelta(days=n)).isoformat(), 100 + n)
                  for n in range(368) if (first + timedelta(days=n)).weekday() < 5]
        trend = trend_block(values)
        self.assertEqual(trend["base12m"], "2025-12-12")
        self.assertEqual(trend["base3m"], "2026-09-14")
        self.assertIsNone(volatility_block(values[-20:]))
        vol = volatility_block(values[-21:])
        self.assertIsNotNone(vol["ann20"])
        self.assertIsNone(vol["pctAll"])
        self.assertEqual(vol["count"], 1)


    def test_new_york_day_is_still_trading_at_beijing_midnight(self):
        calendars = {"US": {"2026-12-11": True, "2026-12-14": True}}
        series = {"spx": [("2026-12-11", 100)], "nasdaq": [("2026-12-11", 100)]}
        today = date(2026, 12, 15)
        self.assertEqual(due_dates(series, calendars, today, new_york_today=date(2026, 12, 14))["US"], "2026-12-11")
        self.assertEqual(due_dates(series, calendars, today, new_york_today=today)["US"], "2026-12-14")

    def test_new_market_month_does_not_hide_the_latest_confirmed_month_end(self):
        share = verified_crowding([("2026-10-30", 32), ("2026-11-30", 41)], CAL, market_day="2026-12-04")
        self.assertEqual((share["monthDay"], share["share"], share["status"]), ("2026-11-30", 41, "current"))
