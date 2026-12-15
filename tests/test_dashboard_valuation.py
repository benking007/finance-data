"""Offline valuation history and optional sample snapshot checks."""
from contextlib import closing
import unittest
from unittest.mock import Mock

from financedb.dashboard import DashboardService
from financedb.dashboard_data import SeriesCache, UpstreamError, series_specs
from financedb.dashboard_valuation import SAMPLE_RECHECK_SECONDS, index_valuation, sync_index_samples


TODAY = "2026-12-14"
SAMPLE = dict(ts_code="000300.SH", trade_date="20261214", pe_ttm_ew="15.5",
              member_date="20261130", n_members="298", pe_count=251)


class IndexValuationTest(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.cache = self.enterContext(closing(SeriesCache(":memory:")))
        self.client = Mock()
        self.client.rows.return_value = [SAMPLE]
        self.service = DashboardService(self.client, self.cache, clock=lambda: self.now)
        self.service.catalog = {"index_ew_pe": {}, "index_dailybasic": {}}

    def put(self, key, points):
        field = "pe_ttm_ew" if key.startswith("ewpe:") else "pe_ttm"
        self.cache.replace_rows(key, [(day, "", {field: value}) for day, value in points],
                                since="2000-01-01", keep_from="2000-01-01")

    def test_positive_histories_are_independent_and_both_proxy_labels_are_explicit(self):
        self.put("ewpe:hs300", [("2026-12-09", 18), ("2026-12-10", -1), ("2026-12-11", 15), (TODAY, 0)])
        self.put("pe:hs300", [("2026-12-08", 9), ("2026-12-10", 0), ("2026-12-11", 10), (TODAY, 12)])
        result = index_valuation(self.service, "sse", TODAY)
        self.assertEqual(result["source"], "index_ew_pe")
        self.assertEqual((result["date"], result["count"], result["pe"], result["pePct"]),
                         ("2026-12-11", 2, 15, 50))
        self.assertIn(TODAY, result["timingNote"])
        self.assertIn("2026-12-11", result["timingNote"])
        for key in ("aggregate", "equalWeight"):
            self.assertIn("沪深300代理", result[key]["label"])
            self.assertEqual(result[key]["proxy"], "沪深300")
        other = result["aggregate"]
        self.assertEqual((other["date"], other["start"], other["count"], other["pe"], other["pePct"]),
                         (TODAY, "2026-12-08", 3, 12, 100))

    def test_only_positive_aggregate_can_replace_absent_equal_weight(self):
        self.put("ewpe:cyb", [(TODAY, -10)])
        self.put("pe:cyb", [(TODAY, 42)])
        sync_index_samples(self.service)
        self.client.rows.assert_not_called()
        result = index_valuation(self.service, "cyb", TODAY)
        self.assertEqual((result["source"], result["label"], result["count"]),
                         ("index_dailybasic", "整体法市盈率 · TTM", 1))
        for field in ("equalWeight", "pePct", "sample", "timingNote"):
            self.assertIsNone(result[field])
        del self.service.catalog["index_dailybasic"]
        self.assertEqual(index_valuation(self.service, "cyb", TODAY)["type"], "placeholder")

    def test_single_day_requests_are_shared_with_proxy_and_throttled_per_code(self):
        self.put("ewpe:hs300", [("2026-12-11", 14), (TODAY, 15.5)])
        self.put("ewpe:cyb", [("2026-12-11", 40)])
        self.client.rows.side_effect = [[SAMPLE], [dict(SAMPLE, ts_code="399006.SZ", trade_date="20261211",
                                                        pe_ttm_ew=40, n_members=99, pe_count=88)]]
        sync_index_samples(self.service)
        self.now += SAMPLE_RECHECK_SECONDS - 1
        sync_index_samples(self.service)
        self.assertEqual([(c.kwargs["code"], c.kwargs["start"], c.kwargs["end"])
                          for c in self.client.rows.call_args_list],
                         [("000300.SH", "20261214", "20261214"), ("399006.SZ", "20261211", "20261211")])
        for asset, n, p in (("hs300", 298, 251), ("sse", 298, 251), ("cyb", 99, 88)):
            self.assertEqual(index_valuation(self.service, asset, TODAY)["sample"],
                             {"memberDate": "2026-11-30", "matched": n, "positive": p})

    def test_transient_error_preserves_only_the_same_valuation_and_never_relabels_it(self):
        self.put("ewpe:hs300", [(TODAY, 15.5)])
        sync_index_samples(self.service)
        self.client.rows.side_effect = UpstreamError(503, "timeout", "fixture")
        self.now += SAMPLE_RECHECK_SECONDS
        sync_index_samples(self.service)
        result = index_valuation(self.service, "hs300", TODAY)
        self.assertEqual(result["sample"]["positive"], 251)
        self.assertIn("沿用", result["timingNote"])
        for day, value in ((TODAY, 15.6), ("2026-12-15", 15.5)):
            self.put("ewpe:hs300", [(day, value)])
            sync_index_samples(self.service)
            self.assertIsNone(index_valuation(self.service, "hs300", day)["sample"])
        self.assertEqual(self.client.rows.call_count, 4)

    def test_optional_fields_never_replace_or_invalidate_pe_history(self):
        self.put("ewpe:hs300", [("2026-12-11", 14), (TODAY, 15.5)])
        self.assertEqual(next(s for s in series_specs() if s.key == "ewpe:hs300").fields,
                         "ts_code,trade_date,pe_ttm_ew")
        responses = [UpstreamError(422, "invalid_query", "fixture"), [SAMPLE, SAMPLE],
                     [dict(SAMPLE, ts_code="399006.SZ")], [dict(SAMPLE, trade_date="20261211")],
                     [dict(SAMPLE, member_date="20261215")], [dict(SAMPLE, pe_count=299)],
                     [dict(SAMPLE, n_members=None)], [dict(SAMPLE, pe_ttm_ew=18)]]
        self.client.rows.side_effect = responses
        for i in range(len(responses)):
            self.now += SAMPLE_RECHECK_SECONDS
            sync_index_samples(self.service)
            sync_index_samples(self.service)
            self.assertEqual(self.client.rows.call_count, i + 1)
            result = index_valuation(self.service, "hs300", TODAY)
            self.assertIsNone(result["sample"])
            self.assertEqual((result["pe"], result["count"]), (15.5, 2))

    def test_repair_revision_invalidates_unchanged_price_sample_and_respects_revoked_fields(self):
        self.put("ewpe:hs300", [(TODAY, 15.5)])
        sync_index_samples(self.service)
        self.cache.apply_repair("ewpe:hs300", "a" * 32, checked_at=self.now)
        self.assertIsNone(index_valuation(self.service, "hs300", TODAY)["sample"])
        self.client.rows.return_value = [dict(SAMPLE, pe_count=256)]
        sync_index_samples(self.service)
        self.assertEqual(index_valuation(self.service, "hs300", TODAY)["sample"]["positive"], 256)
        self.now += SAMPLE_RECHECK_SECONDS
        self.client.rows.side_effect = UpstreamError(403, "denied", "fixture")
        sync_index_samples(self.service)
        self.assertIsNone(index_valuation(self.service, "hs300", TODAY)["sample"])
        self.assertEqual(index_valuation(self.service, "hs300", TODAY)["pe"], 15.5)
