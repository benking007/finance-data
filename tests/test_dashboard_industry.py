from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from financedb.dashboard import DashboardService, DEFAULT_REFRESH_SECONDS, INDUSTRY_REPAIR_SECONDS
from financedb.dashboard_data import SeriesCache, UpstreamError
from financedb.dashboard_industry import industry_item


DAY = "2026-12-14"
CODE = "801780.SI"
ENTRY = {"code": CODE, "name": "银行"}


def point(day, pe, **overrides):
    return day, dict({"level": "L1", "trade_date": day.replace("-", ""), "ind_code": CODE, "ind_name": "银行",
                      "n_constituents": 42, "n_members": 41, "pe_count": 40, "pe_median": 12,
                      "pe_ttm_valid_count": 39, "pe_ttm_aggregate": pe, "pb_valid_count": 38, "pb_aggregate": 2},
                     **overrides)


def history(n):
    return [point((date.fromisoformat(DAY) - timedelta(days=i)).isoformat(), 10)
            for i in reversed(range(n))]


class IndustryReadingsTest(unittest.TestCase):
    def test_window_dates_counts_and_rank_are_independent(self):
        older = [point("2015-05-01", 30), point("2016-12-13", 30), point("2016-12-14", 30),
                 point("2021-12-13", 30), point("2021-12-14", 30)]
        rows = older + history(244) + [point("2026-12-15", 99)]
        rows[-2] = point(DAY, 10, pe_median=3, pb_aggregate=1)
        result = industry_item(ENTRY, DAY, rows)
        self.assertEqual((result["pe"], result["date"], result["constituents"], result["count"]), (10, DAY, 42, 41))
        for win, count, start in [("all", 249, "2015-05-01"), ("10y", 247, "2016-12-14"), ("5y", 245, "2021-12-14")]:
            m = result["windows"][win]
            self.assertEqual((m["pe"]["start"], m["pe"]["end"], m["pe"]["days"]), (start, DAY, count))
            self.assertEqual(m["pe"]["pct"], round(244 / count * 100, 1))
            self.assertEqual(m["median"]["pct"], round(100 / count, 1))
            self.assertEqual(m["pb"]["pct"], round(100 / count, 1))

    def test_no_forward_fill_or_median_substitution(self):
        rows = history(246)
        missing = industry_item(ENTRY, DAY, rows[:-1])
        self.assertIsNone(missing["count"])
        self.assertIsNone(missing["pe"])
        self.assertIsNone(missing["pct"])
        for value in (None, 0, -5, "nan", "inf"):
            rows[-1] = point(DAY, value)
            read = industry_item(ENTRY, DAY, rows)["windows"]["all"]
            self.assertIsNone(read["pe"]["value"])
            self.assertIsNone(read["pe"]["pct"])
            self.assertEqual(read["median"]["value"], 12)
            self.assertEqual(read["pb"]["pct"], 100)
        rows[-1] = point(DAY, 10, pe_ttm_valid_count=0, pb_valid_count=0)
        metric = industry_item(ENTRY, DAY, rows)["windows"]["all"]
        self.assertIsNone(metric["pe"]["pct"])
        self.assertIsNone(metric["pb"]["pct"])

    def test_short_or_partially_rebuilt_history_does_not_create_spurious_extremes(self):
        short = industry_item(ENTRY, DAY, history(243))
        self.assertEqual(short["pe"], 10)
        self.assertIsNone(short["pct"])
        old = point("2018-12-14", None, pe_ttm_valid_count=None)
        windows = industry_item(ENTRY, DAY, [old] + history(244))["windows"]
        self.assertIn("待重算", windows["10y"]["pe"]["reason"])
        self.assertIsNone(windows["all"]["pe"]["pct"])
        self.assertEqual(windows["5y"]["pe"]["pct"], 100)
        self.assertEqual(windows["all"]["median"]["pct"], 100)


class IndustrySyncTest(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "cache.db"
        self.cache = self.enterContext(closing(SeriesCache(path)))
        self.now = 1000
        self.client = Mock()
        self.client.rows.side_effect = self.read
        self.rows = history(245)
        self.service = DashboardService(self.client, self.cache, clock=lambda: self.now)
        self.service.catalog = {"industry_peer_valuation": {"max_date": DAY, "min_date": self.rows[0][0]}}

    def read(self, _dataset, start, end=None, **_):
        return [row for _, row in self.rows if start <= row["trade_date"] <= (end or "99999999")]

    def refresh(self):
        self.service._sync_industry()
        return self.service._industry()

    def test_corrected_or_deleted_latest_valuation_replaces_cached_reading(self):
        self.assertEqual(self.refresh()["ranked"], 1)
        self.client.rows.reset_mock()
        self.refresh()
        self.client.rows.assert_not_called()
        self.rows[-1] = point(DAY, 5)
        self.now += DEFAULT_REFRESH_SECONDS
        self.assertEqual(self.refresh()["items"][0]["pe"], 5)
        self.assertEqual(self.client.rows.call_count, 1)
        self.rows.pop()
        self.now += DEFAULT_REFRESH_SECONDS
        payload = self.refresh()
        self.assertEqual(payload["ranked"], 0)
        self.assertIsNone(payload["items"][0]["pe"])
        self.assertEqual(payload["asOf"], DAY)

    def test_upgrade_and_backfill_with_unchanged_max_date(self):
        self.cache.save_snapshot("industry_roster", {"max_date": DAY, "items": [ENTRY]})
        self.cache.replace_rows("industry:" + CODE, [(DAY, "", {"pe_median": 99})], since=DAY, keep_from=DAY)
        self.rows[0] = point(self.rows[0][0], None, pe_ttm_valid_count=None)
        item = self.refresh()["items"][0]
        self.assertIsNone(item["pct"])
        self.assertEqual(item["windows"]["all"]["median"]["value"], 12)
        self.rows[0] = point(self.rows[0][0], 15)
        self.now += INDUSTRY_REPAIR_SECONDS
        self.assertEqual(self.refresh()["items"][0]["pct"], round(24400 / 245, 1))

    def test_unavailable_or_forbidden_catalog_does_not_present_stale_rankings(self):
        self.refresh()
        self.now += DEFAULT_REFRESH_SECONDS
        self.client.rows.side_effect = UpstreamError(503, "unavailable", "fixture")
        self.assertTrue(self.refresh()["placeholder"])
        self.service.catalog = {}
        self.assertIn("授权", self.refresh()["reason"])
