"""Regression cases for bounded catalog reads and code-level inspection."""

from datetime import date, datetime
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
import unittest

from sqlalchemy import event

from financedb import dashboard_check
from financedb.catalog import load_profiles
from financedb.coverage import CoverageWindow, day_coverage, series_as_of, table_coverage
from financedb.freshness import inspect_freshness
from financedb.public_query import PublicQuery
from financedb.storage import Store


END = date(2026, 12, 18)
START = date(2026, 12, 17)
NOW = datetime(2026, 12, 19, 12)
REPORTS = ("income", "balancesheet", "cashflow", "fina_indicator")


class CoverageWindowTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.profiles = load_profiles()

    def seed(self, key, rows):
        self.store.commit_partition(self.profiles[key], key, {}, rows)

    def query(self):
        query = PublicQuery(self.store, self.profiles, b"x" * 32)
        self.addCleanup(query.close)
        return query

    def record_reads(self):
        reads = []

        def log(conn, cursor, sql, params, context, executemany):
            if sql.startswith("SELECT"):
                reads.append(sql)

        event.listen(self.store.engine, "before_cursor_execute", log)
        self.addCleanup(event.remove, self.store.engine, "before_cursor_execute", log)
        return reads

    def test_catalog_queries_once_per_reporting_table_and_reuses_results(self):
        for key in REPORTS:
            self.seed(key, [dict(ts_code=code, end_date=stamp, report_type="1", comp_type="1",
                                 ann_date="20261031", f_ann_date="20261031")
                            for stamp, code in [("20260630", "000001.SZ"), ("20260630", "000002.SZ"),
                                                ("20260930", "000001.SZ")]])
        api = self.query()
        policy = SimpleNamespace(scopes=dict.fromkeys(REPORTS), csv=True)
        reads = self.record_reads()
        rows = api.datasets(policy)["datasets"]
        self.assertEqual(len(rows), 4)
        for row in rows:
            self.assertEqual(row["complete_date"], "2026-06-30")
            self.assertEqual(row["coverage_ratio"], 0.5)
            self.assertFalse(row["updated"])
        self.assertLessEqual(len(reads), 6)
        self.assertEqual(api.datasets(policy)["datasets"], rows)
        self.assertLessEqual(len(reads), 6)

    def test_catalog_does_not_block_or_cache_pending_status_on_slow_coverage(self):
        self.seed("fund_nav", [dict(ts_code="A.OF", nav_date="20261218", ann_date="20261218")])
        api = self.query()
        policy = SimpleNamespace(scopes={"fund_nav": None}, csv=True)
        release, finished = Event(), Event()

        def slow(*args, **kwargs):
            if not release.wait(timeout=4):
                raise AssertionError("catalog waited for scan")
            result = table_coverage(*args, **kwargs)
            finished.set()
            return result

        with patch("financedb.public_query.table_coverage", side_effect=slow) as read:
            try:
                item, = api.datasets(policy)["datasets"]
                self.assertTrue(item["coverage_pending"])
                self.assertFalse(item["updated"])
                self.assertIsNone(series_as_of(item))
                limited = SimpleNamespace(scopes={"fund_nav": ("ts_code",)}, csv=True)
                self.assertNotIn("coverage_pending", api.dataset("fund_nav", limited))
            finally:
                release.set()
            self.assertTrue(finished.wait(timeout=2))
            item, = api.datasets(policy)["datasets"]
            self.assertNotIn("coverage_pending", item)
            self.assertEqual(item["complete_date"], "2026-12-18")
            self.assertEqual(read.call_count, 1)

    def test_catalog_retries_failed_coverage_without_confusing_it_with_pending(self):
        self.seed("fund_nav", [dict(ts_code="A.OF", nav_date="20261218", ann_date="20261218")])
        api = self.query()
        policy = SimpleNamespace(scopes={"fund_nav": None}, csv=True)
        with patch("financedb.public_query.table_coverage", side_effect=TimeoutError("private")):
            with self.assertLogs("financedb.public_query", level="WARNING") as logged:
                item = api.dataset("fund_nav", policy)
            self.assertNotIn("private", str(logged.output))
            self.assertTrue(item["coverage_unavailable"])
            self.assertNotIn("coverage_pending", item)
            self.assertFalse(item["updated"])
        self.assertTrue(api.dataset("fund_nav", policy)["updated"])

    def test_stock_population_and_full_day_suspensions(self):
        self.seed("stock_basic", [
            dict(ts_code="600001.SH", list_date="20201201", list_status="L"),
            dict(ts_code="600002.SH", list_date="20261219", list_status="L"),
            dict(ts_code="600003.SH", delist_date="20261218", list_status="D"),
            dict(ts_code="600004.SH", list_status="L"),
            dict(ts_code="600005.SH", list_status="L"),
            dict(ts_code="900001.SH", list_status="L"),
            dict(ts_code="600006.SH", list_status="D"),
        ])
        self.seed("suspend_d", [
            dict(ts_code="600004.SH", trade_date="20261218", suspend_type="S"),
            dict(ts_code="600005.SH", trade_date="20261218", suspend_type="S", suspend_timing="09:30-10:30"),
        ])
        self.seed("daily", [dict(ts_code="600001.SH", trade_date="2026-12-18")])
        self.seed("trade_cal", [dict(cal_date="20261218", exchange="SSE", is_open="1")])
        window = CoverageWindow(self.store, "daily", START, END)
        self.assertIn("600003.SH", window.expected(START))
        self.assertEqual(window.expected(END), {"600001.SH", "600005.SH"})
        self.assertEqual(window.snapshot(END)["missing_codes"], ["600005.SH"])
        gaps = dashboard_check.code_coverage_gaps(
            self.store, {"daily": self.profiles["daily"]}, START, END, NOW, lambda: False)
        self.assertFalse(gaps[0]["advisory"])
        self.assertIn("600005.SH", gaps[0]["reason"])

    def test_etf_excludes_off_exchange_and_unlisted(self):
        self.seed("fund_basic", [
            dict(ts_code="510300.SH", market="E", status="L"),
            dict(ts_code="000001.OF", market="O", status="L"),
            dict(ts_code="159919.SZ", market="E", status="I"),
        ])
        self.seed("fund_daily", [dict(ts_code="510300.SH", trade_date="20261218")])
        self.assertTrue(day_coverage(self.store, "fund_daily", END)["complete"])
        self.assertEqual(table_coverage(self.store, "fund_daily")["expected_codes"], 1)

    def test_latest_stays_incomplete_even_with_a_complete_prior_day(self):
        self.seed("stock_basic", [dict(ts_code=f"{i:06}.SZ", list_status="L") for i in range(100)])
        self.seed("daily", [dict(ts_code=f"{i:06}.SZ", trade_date=day)
                            for day, count in [("20261217", 100), ("20261218", 1)] for i in range(count)])
        coverage = table_coverage(self.store, "daily")
        self.assertEqual(coverage["coverage_ratio"], 0.01)
        self.assertEqual(coverage["complete_date"], START.isoformat())
        self.assertFalse(coverage["updated"])

    def test_near_full_is_not_full_and_latest_does_not_replace_missing_complete_date(self):
        self.seed("fund_nav", [dict(ts_code="A.OF", nav_date="20261218", ann_date="20261218")])
        expected = {str(i) for i in range(24000)}
        with patch.object(CoverageWindow, "expected", return_value=expected), patch(
                "financedb.coverage._by_day", return_value={END: expected - {"10"}}):
            coverage = table_coverage(self.store, "fund_nav")
            findings = dashboard_check.code_coverage_gaps(
                self.store, {"fund_nav": self.profiles["fund_nav"]}, START, END, NOW, lambda: False)
        self.assertIn("不足 100%", findings[0]["reason"])
        self.assertIsNone(series_as_of(coverage))
        self.assertFalse(coverage["updated"])
        self.assertLess(coverage["coverage_ratio"], 1)

    def test_disclosure_is_visible_without_repair_or_calendar_claim(self):
        self.seed("fund_nav", [dict(ts_code=code, nav_date=day, ann_date=day)
                               for code, day in [("000001.OF", "20261217"), ("000002.OF", "20261218")]])
        profiles = {"fund_nav": self.profiles["fund_nav"]}
        reads = self.record_reads()
        findings = dashboard_check.code_coverage_gaps(
            self.store, profiles, date(2026, 11, 19), END, NOW, lambda: False)
        self.assertEqual(len(reads), 1)
        self.assertEqual(len(findings), 1)
        old = {k: v for k, v in findings[0].items() if k != "advisory"}
        saved = dashboard_check.view({"status": "complete", "recent": {"gaps": [old], "can_fix": True}})
        self.assertFalse(saved["can_fix"])
        self.assertEqual(saved["gaps"], [])
        self.assertIn("覆盖 1/2", saved["issues"][0])
        self.assertEqual(list(dashboard_check._steps(self.store, [old], END)), [])
        report = inspect_freshness(self.store, profiles, NOW)
        self.assertFalse(report["stale_tables"])
        self.assertEqual(report["unknown_tables"][0]["coverage_ratio"], 0.5)
        self.assertEqual(report["unknown_tables"][0]["basis"], "disclosure")
