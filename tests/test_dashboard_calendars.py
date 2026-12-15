"""Public calendar adapter exercised entirely against synthetic API replies and SQLite memory."""
from datetime import date, timedelta
import unittest
from unittest.mock import Mock

import httpx

from financedb.dashboard_data import SeriesCache, UpstreamError
from financedb.dashboard_calendars import read_calendars, sync_calendars


TODAY = date(2026, 12, 15)
CN = {"max_date": "2026-12-15"}
US = {"max_date": "20261231"}
HOUR = 3600


def row(day="20261215", opened="1", venue="SSE"):
    return {"exchange": venue, "cal_date": day, "is_open": opened}


class CalendarTest(unittest.TestCase):
    def setUp(self):
        self.cache = SeriesCache(":memory:")
        self.addCleanup(self.cache.close)
        self.client = Mock()

    def sync(self, catalog, now=0, today=TODAY):
        sync_calendars(self.client, self.cache, catalog, today, now)
        return read_calendars(self.cache)

    def test_no_extra_grants_and_revocation_clears_dates_immediately(self):
        self.assertEqual(self.sync({"index_daily": CN, "trade_cal": {}, "us_tradecal": {"max_date": None}}), {})
        self.client.rows.assert_not_called()
        self.client.rows.return_value = [row()]
        self.assertEqual(self.sync({"trade_cal": CN}), {"SSE": {"2026-12-15": True}})
        self.assertEqual(self.sync({}, 1), {})
        self.assertEqual(self.client.rows.call_count, 1)

    def test_independent_venues_boundaries_and_normalization(self):
        self.client.rows.side_effect = [
            [row("20141231"), row("20150101", 0), row(), row(venue="BSE"), row(opened="0", venue="SZSE")],
            [{"cal_date": d, "is_open": 1} for d in ("2026-01-01", "2026-12-14", "2026-12-16")],
        ]
        dates = self.sync({"trade_cal": CN, "us_tradecal": US})
        self.assertEqual(dates, {"SSE": {"2015-01-01": False, "2026-12-15": True},
                                 "SZSE": {"2026-12-15": False}, "US": {"2026-12-14": True}})
        cn, us = self.client.rows.call_args_list
        self.assertEqual(cn.kwargs, dict(fields="exchange,cal_date,is_open", start="20150101", end="20261215"))
        self.assertEqual(us.kwargs, dict(fields="cal_date,is_open", start="20260916", end="20261215"))

    def test_incremental_correction_preserves_prior_rows_and_throttles_equal_max(self):
        self.client.rows.side_effect = [[row("20160101", 0), row()], [row(opened=0)], [row("20261216")]]
        catalog = {"trade_cal": CN}
        first = self.sync(catalog)
        self.assertEqual(self.sync(catalog, 6 * HOUR - 1), first)
        self.assertEqual(self.client.rows.call_count, 1)
        result = self.sync(catalog, 6 * HOUR)
        self.assertEqual(result["SSE"], {"2016-01-01": False, "2026-12-15": False})
        self.assertEqual(self.client.rows.call_args.kwargs["start"], "20261106")
        result = self.sync({"trade_cal": US}, 7 * HOUR, TODAY + timedelta(days=1))
        self.assertTrue(result["SSE"]["2026-12-16"])
        self.assertEqual(self.client.rows.call_args.kwargs["start"], "20261106")

    def test_partial_page_timeout_preserves_prior_market_and_other_dataset_can_refresh(self):
        def partial():
            yield row(opened=0)
            raise httpx.ReadTimeout("fixture")

        self.client.rows.side_effect = [[row()], partial(), [row()]]
        self.sync({"trade_cal": CN})
        catalog = {"trade_cal": CN, "us_tradecal": US}
        with self.assertLogs(level="WARNING"):
            result = self.sync(catalog, 6 * HOUR)
        self.assertEqual(result, {"SSE": {"2026-12-15": True}, "US": {"2026-12-15": True}})
        self.assertEqual(self.sync(catalog, 6 * HOUR + 600), result)
        self.assertEqual(self.client.rows.call_count, 3)

    def test_errors_do_not_invent_holidays_or_serve_revoked_rows(self):
        self.client.rows.side_effect = [
            [row()], [row(opened="unknown")], [row(), row(opened=False)], UpstreamError(403, "forbidden", "fixture")]
        catalog = {"trade_cal": CN}
        original = self.sync(catalog)
        with self.assertLogs(level="WARNING"):
            self.assertEqual(self.sync(catalog, 6 * HOUR), original)
            self.assertEqual(self.sync(catalog, 12 * HOUR), original)
            self.assertEqual(self.sync(catalog, 18 * HOUR), {})
            self.assertEqual(self.sync(catalog, 18 * HOUR + 30), {})
        self.assertEqual(self.client.rows.call_count, 4)
