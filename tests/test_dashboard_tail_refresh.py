"""Bounded refresh of macro revisions using an offline API fixture and a disposable cache."""

from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

import httpx

from financedb.dashboard import DashboardService, MACRO_RECHECK_SECONDS, RETRY_LAGGING_SECONDS
from financedb.dashboard_data import SeriesCache, UpstreamError, series_specs


class MacroTailRefreshTest(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.path = Path(self.enterContext(TemporaryDirectory())) / "cache.sqlite"
        self.client = Mock()
        self.specs = {spec.key: spec for spec in series_specs()}
        self.service = self.restart()

    def restart(self):
        return DashboardService(self.client, self.enterContext(closing(SeriesCache(self.path))),
                                clock=lambda: self.now, today=lambda: date(2026, 12, 15))

    def seed(self, key, rows, first="2026-10-01", last="2026-11-01"):
        spec = self.specs[key]
        self.service.catalog[spec.dataset] = {"min_date": first, "max_date": last, "row_count": len(rows)}
        self.client.rows.return_value = rows
        self.service._sync(spec)
        self.client.rows.reset_mock()
        return spec

    def test_late_bond_retries_its_own_code_and_keeps_valid_prices(self):
        row = {"ts_code": "H11001.CSI", "trade_date": "20261214", "close": 271.0}
        spec = self.seed("close:bond", [row], first="2026-12-14", last="2026-12-15")
        self.client.rows.return_value = [dict(row, close=None), dict(row, trade_date="20261215", ts_code="000001.SH")]
        self.now = 600
        self.service._sync(spec)
        self.assertEqual(self.service._points(spec.key, "close"), [("2026-12-14", 271.0)])
        self.client.rows.reset_mock()
        self.client.rows.return_value = [dict(row, trade_date="20261215", close=272.0)]
        self.now += 599
        self.service._sync(spec)
        self.client.rows.assert_not_called()
        self.now += 1
        self.service._sync(spec)
        self.assertEqual(self.service._points(spec.key, "close"), [("2026-12-14", 271.0), ("2026-12-15", 272.0)])

    def test_all_monthly_series_recheck_the_tail_without_a_new_max_or_row_count(self):
        fields = {"macro:cpi": "nt_yoy", "macro:ppi": "ppi_yoy", "macro:pmi": "pmi010000",
                  "macro:m2": "m2_yoy"}
        for key, field in fields.items():
            with self.subTest(key=key):
                rows = [{"month": "202610", field: 7.1},
                        {"month": "202611", field: None if key == "macro:m2" else 6.9}]
                spec = self.seed(key, rows)
                self.client.rows.return_value = [{"month": "202611", field: 7.1}]
                self.now += MACRO_RECHECK_SECONDS - 1
                self.service._sync(spec)
                self.client.rows.assert_not_called()
                self.now += 1
                self.service._sync(spec)
                since = (date(2026, 11, 1) - timedelta(days=spec.lookback_days)).strftime("%Y%m%d")
                self.client.rows.assert_called_once_with(spec.dataset, code=None, fields=spec.fields,
                                                         start=since, end="20261101")
                self.assertEqual(self.service._points(key, field), [("2026-10-01", 7.1), ("2026-11-01", 7.1)])
                self.assertIsNone(self.service.cache.state(key)["error"])
                self.service._sync(spec)
                self.assertEqual(self.client.rows.call_count, 1)

    def test_failed_recheck_preserves_last_value_and_backoff_across_restart(self):
        spec = self.seed("macro:m2", [{"month": "202610", "m2_yoy": 6.9}, {"month": "202611", "m2_yoy": 7.1}])
        before = self.service.cache.rows(spec.key)
        for reply in (httpx.ReadTimeout("fixture timeout"), UpstreamError(503, "timeout", "fixture 503"),
                      [], [None], [{"month": "202611", "m2_yoy": float("nan")}],
                      [{"month": "202611", "m2_yoy": v} for v in (1, 2)],
                      [{"month": "202610", "m2_yoy": 1}, {"month": "202611", "m2_yoy": None}]):
            with self.subTest(reply=reply):
                self.now += MACRO_RECHECK_SECONDS
                self.client.rows.side_effect = [reply]
                self.service._sync(spec)
                self.assertIsNotNone(self.service.cache.state(spec.key)["error"])
                self.assertEqual(self.service.cache.rows(spec.key), before)
                self.client.rows.reset_mock(side_effect=True)
                restarted = self.restart()
                restarted.catalog = self.service.catalog
                self.service = restarted
                self.now += 600
                self.service._sync(spec)
                self.client.rows.assert_not_called()
        self.client.rows.return_value = [{"month": "202610", "m2_yoy": -1}, {"month": "202611", "m2_yoy": 0}]
        self.now += MACRO_RECHECK_SECONDS
        self.service._sync(spec)
        self.assertEqual(self.service._points(spec.key, "m2_yoy"), [("2026-10-01", -1), ("2026-11-01", 0)])
        self.assertIsNone(self.service.cache.state(spec.key)["error"])

    def test_new_max_and_repair_notice_take_priority_over_backoff(self):
        spec = self.seed("macro:m2", [{"month": "202610", "m2_yoy": 7.1}], last="2026-10-01")
        self.now += MACRO_RECHECK_SECONDS
        self.client.rows.return_value = []
        self.service._sync(spec)
        self.assertTrue(self.service.cache.state(spec.key)["error"])
        self.client.rows.reset_mock()
        self.now += 600
        self.service.catalog[spec.dataset].update(max_date="2026-11-01", row_count=2)
        self.client.rows.return_value = [{"month": "202610", "m2_yoy": 7.1}, {"month": "202611", "m2_yoy": 7.1}]
        self.service._sync(spec)
        self.assertEqual(self.service.cache.last_day(spec.key), "2026-11-01")
        self.assertEqual(self.client.rows.call_count, 1)
        self.client.rows.reset_mock()
        self.now += MACRO_RECHECK_SECONDS
        self.service.catalog[spec.dataset]["dashboard_repair"] = {
            "id": "a" * 32, "start": "2026-11-01", "end": "2026-11-30"}
        self.client.rows.return_value = [{"month": "202611", "m2_yoy": 7.2}]
        self.service._sync(spec)
        self.now += 600
        self.service._sync(spec)
        self.client.rows.assert_called_once_with(spec.dataset, code=None, fields=spec.fields,
                                                 start="20261101", end="20261101")
        self.assertEqual(self.service._points(spec.key, "m2_yoy")[-1], ("2026-11-01", 7.2))
        self.assertEqual(self.service.cache.state(spec.key)["repair_id"], "a" * 32)

    def test_notice_starting_after_old_tail_does_not_skip_intermediate_months(self):
        spec = self.seed("macro:m2", [{"month": "202609", "m2_yoy": 6.9}],
                         first="2026-09-01", last="2026-09-01")
        self.service.catalog[spec.dataset].update(max_date="2026-11-01", row_count=3, dashboard_repair={
            "id": "a" * 32, "start": "2026-11-01", "end": "2026-11-30"})
        self.client.rows.return_value = [{"month": "202609", "m2_yoy": 6.9}, {"month": "202610", "m2_yoy": 7.1},
                                         {"month": "202611", "m2_yoy": 7.2}]
        self.service._sync(spec)
        self.assertEqual(self.client.rows.call_count, 2)
        self.assertEqual(self.service._points(spec.key, "m2_yoy"),
                         [("2026-09-01", 6.9), ("2026-10-01", 7.1), ("2026-11-01", 7.2)])

    def test_sparse_treasury_revision_keeps_other_tenors_and_respects_history_floor(self):
        self.service.history_start = "2026-12-11"
        base = {"trade_date": "20261214", "curve_type": "0"}
        rows = [dict(base, curve_term=term, **{"yield": 1.5}) for term in (2, 3, 10)]
        spec = self.seed("yield:cn", rows, "2026-12-14", "2026-12-14")
        self.client.rows.return_value = [
            dict(base, curve_term="3.0", **{"yield": 1.7}), dict(base, curve_term=10, **{"yield": None})]
        self.now += MACRO_RECHECK_SECONDS
        self.service._sync(spec)
        self.client.rows.assert_called_once_with(spec.dataset, code=spec.code, fields=spec.fields,
                                                 start="20261211", end="20261214")
        self.assertEqual(self.service._yields(), {term: [("2026-12-14", 1.7 if term == 3 else 1.5)]
                                                  for term in (2, 3, 10)})

    def test_inactive_fallback_and_unrelated_assets_are_not_probed_more_often(self):
        stock = self.seed("close:sse", [{"trade_date": "20261214", "close": 101}], "2026-12-14", "2026-12-14")
        self.now += MACRO_RECHECK_SECONDS
        self.service._sync(stock)
        self.client.rows.assert_not_called()
        missing = self.seed("credit:aaplus", [], "2026-12-14", "2026-12-14")
        self.now += RETRY_LAGGING_SECONDS - 1
        self.service._sync(missing)
        self.client.rows.assert_not_called()
        self.now += 1
        self.service._sync(missing)
        self.assertEqual(self.client.rows.call_count, 1)

    def test_sparse_new_month_preserves_previous_and_rejects_duplicate_values(self):
        spec = self.seed("macro:m2", [{"month": "202609", "m2_yoy": 6.9}, {"month": "202610", "m2_yoy": 7.1}],
                         first="2026-09-01", last="2026-10-01")
        self.service.catalog[spec.dataset]["max_date"] = "2026-11-01"
        nov = {"month": "202611", "m2_yoy": 7.1}
        self.client.rows.return_value = [nov, dict(nov, m2_yoy=200)]
        self.service._sync(spec)
        self.assertEqual(self.service.cache.last_day(spec.key), "2026-10-01")
        self.assertTrue(self.service.cache.state(spec.key)["error"])
        self.client.rows.return_value = [nov]
        self.now += MACRO_RECHECK_SECONDS
        self.service._sync(spec)
        current = next(c for c in self.service._macro()["cards"] if c["id"] == "m2")
        self.assertEqual((current["count"], current["prev"], current["delta"]), (3, 7.1, 0))
        self.service.catalog[spec.dataset]["dashboard_repair"] = {
            "id": "a" * 32, "start": "2026-11-01", "end": "2026-11-30"}
        self.client.rows.return_value = [dict(nov, m2_yoy=None)]
        self.service._sync(spec)
        self.assertTrue(self.service.cache.state(spec.key)["repair_error"])
        self.assertEqual(self.service._points(spec.key, "m2_yoy")[-1], ("2026-11-01", 7.1))

    def test_successful_empty_catalog_does_not_serve_revoked_cached_observations(self):
        self.seed("macro:m2", [{"month": "202611", "m2_yoy": 7.1}])
        self.client.datasets.return_value = {}
        self.assertTrue(self.service.refresh())
        for service in (self.service, self.restart()):
            card = next(c for c in service._macro()["cards"] if c["id"] == "m2")
            self.assertTrue(card["placeholder"])
            self.assertIn("授权", card["reason"])
            self.assertIsNone(service._assets()["portfolio"])
