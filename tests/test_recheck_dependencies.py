"""Exercise rechecks with local SQLite and simulated ETF minute data."""
from datetime import date, datetime, timedelta
import unittest
from unittest.mock import patch

from financedb import date_recheck, date_reset
from financedb.catalog import load_profiles
from financedb.computed import ComputedClient, TECH_LOOKBACK_DAYS, XAU, XAG
from financedb.ingest import SHANGHAI, Partition, _partition_id, run_ingestion, snapshot_scope_for
from financedb.storage import Store
from tests import test_tracker_backfill_ops as tracker


class DerivedRecheckTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.profiles = load_profiles()
        self.day = date(2024, 1, 2)

    def fx(self, gold):
        self.store.commit_partition(self.profiles["fx_daily"], "quotes", {"trade_date": "20240102"}, [
            {"ts_code": XAU, "trade_date": "20240102", "bid_close": gold},
            {"ts_code": XAG, "trade_date": "20240102", "bid_close": 25},
        ])

    def metals(self):
        key = "metal_indicator_daily"
        result = run_ingestion(self.store, self.profiles, [key], client=ComputedClient(self.store),
                               mode="history", start=self.day, end=self.day, today=self.day)
        self.assertEqual(result["datasets"][0]["completed"], 1, result)
        return self.store.query_rows(self.profiles[key])["rows"][0]["gsr"]

    def test_correction_recomputes_gold_silver_ratio_even_for_exact_same_window(self):
        self.fx(2000)
        self.assertEqual(self.metals(), "80")
        source = self.profiles["fx_daily"]
        plan = date_recheck.preview(self.store, source, self.day, self.day)
        self.assertIn("metal_indicator_daily", plan["dependents"])
        date_recheck.recheck(self.store, source, plan, self.profiles)
        self.assertEqual(self.store.row_count("fx_daily"), 2)
        self.fx(2100)
        self.assertEqual(self.metals(), "84")

    def test_clear_invalidates_only_affected_market_and_rolling_windows(self):
        tech = "equity_tech_indicator"
        for key, market, offset in (("before", "A", -1), ("other", "HK", 0), ("same", "A", 0),
                                    ("later", "A", TECH_LOOKBACK_DAYS), ("outside", "A", TECH_LOOKBACK_DAYS + 1)):
            stamp = (self.day + timedelta(days=offset)).strftime("%Y%m%d")
            self.store.commit_partition(self.profiles[tech], key, {
                "market": market, "start_date": stamp, "end_date": stamp}, [], status="empty")
        source = self.profiles["daily"]
        plan = date_reset.preview(self.store, source, self.day, self.day)
        result = date_reset.clear(self.store, source, plan, self.profiles)
        affected = next(item for item in result["dependents"] if item["dataset_id"] == tech)
        self.assertEqual(affected["partitions_reset"], 2)
        self.assertEqual(affected["start"], self.day.isoformat())
        self.assertEqual(affected["end"], (self.day + timedelta(days=TECH_LOOKBACK_DAYS)).isoformat())
        self.assertEqual({r["partition_id"] for r in self.store.list_partitions(tech)},
                         {"before", "other", "outside"})

    def test_snapshot_only_reopens_current_observation(self):
        source = self.profiles["fund_nav"]
        target = self.profiles["fund_return_snapshot"]
        today = datetime.now(SHANGHAI).date()
        yesterday = today - timedelta(days=1)
        for day in (yesterday, today):
            key = _partition_id(target, Partition({}), snapshot_scope_for(target, day))
            self.store.commit_partition(target, key, {}, [
                {"ts_code": "000001.OF", "observed_date": day.strftime("%Y%m%d")}])
        plan = date_recheck.preview(self.store, source, today, today)
        result = date_recheck.recheck(self.store, source, plan, self.profiles)
        affected = next(item for item in result["dependents"] if item["dataset_id"] == target["id"])
        self.assertTrue(affected["snapshot"])
        self.assertNotIn("start", affected)
        left = self.store.list_partitions(target["id"])
        self.assertEqual([row["partition_id"] for row in left],
                         [_partition_id(target, Partition({}), snapshot_scope_for(target, yesterday))])
        self.assertEqual(self.store.row_count(target["id"]), 1)

    def test_dependent_failure_stops_clear_before_touching_source(self):
        self.fx(2000)
        self.metals()
        source = self.profiles["fx_daily"]
        plan = date_reset.preview(self.store, source, self.day, self.day)
        with patch.object(self.store, "delete_partitions", side_effect=OSError("fixture")) as delete:
            with self.assertRaises(OSError):
                date_reset.clear(self.store, source, plan, self.profiles)
            self.assertEqual(delete.call_args.args[0], "metal_indicator_daily")
        self.assertTrue(self.store.partition_done("fx_daily", "quotes"))
        self.assertEqual(self.store.row_count("fx_daily"), 2)

    def test_recheck_reopens_the_whole_split_tree_without_dropping_rows(self):
        self.fx(2000)
        source = self.profiles["fx_daily"]
        params = {"trade_date": "20240102"}
        self.store.record_failure(source, "failed", params, "upstream unavailable")
        for status in ("empty", "split", "partial"):
            self.store.commit_partition(source, status, params, [], status=status)
        plan = date_recheck.preview(self.store, source, self.day, self.day)
        self.assertEqual(plan["partitions"], 5)
        date_recheck.recheck(self.store, source, plan, self.profiles)
        self.assertEqual(self.store.list_partitions("fx_daily"), [])
        self.assertEqual(self.store.row_count("fx_daily"), 2)


class WorkbenchRecheckTest(unittest.TestCase):
    def setUp(self):
        self.fixture = tracker.TrackerBackfillOpsTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.manager = self.fixture.manager
        self.manager.set_token("fixture")

    def test_source_and_derived_table_are_reserved_together(self):
        request = dict(dataset_id="fx_daily", start="2026-12-07", end="2026-12-08")
        plan = self.manager.preview_date_recheck(**request)
        busy = type("Run", (), {"job": {"mode": "history", "lane": "backfill"}})()
        with patch.dict(self.manager._dataset_owners, {"metal_indicator_daily": busy}):
            with self.assertRaisesRegex(RuntimeError, "metal_indicator_daily"):
                self.manager.recheck_dates(**request, fingerprint=plan["fingerprint"],
                                           confirm=plan["confirm_phrase"], user="fixture")
            self.assertEqual(self.manager._dataset_owners, {"metal_indicator_daily": busy})
        with self.assertRaisesRegex(RuntimeError, "重新预览"):
            self.manager.recheck_dates(**request, fingerprint="stale", confirm=plan["confirm_phrase"], user="fixture")
        self.assertFalse(self.manager._dataset_owners)

    def test_multiday_explicit_recheck_then_retry_only_failed_etf_day(self):
        fixture = self.fixture
        store = self.manager.store
        first, last = "2026-12-07", "2026-12-08"
        key = tracker.DATASET
        request = dict(dataset_id=key, start=first, end=last)
        self.assertEqual(fixture.post_range(first, last)["status"], "complete")
        self.assertEqual(store.row_count(key), 48)
        fixture.minute_calls.clear()
        # A valid curve may have arrived via live collection, without a receipt.
        store.delete_partitions(key, [store.list_partitions(key)[0]["partition_id"]])
        self.assertEqual(fixture.post_range(first, last)["status"], "complete")
        self.assertFalse(fixture.minute_calls)
        url = "/ops/date-rechecks"
        self.assertEqual(fixture.client.post(url + "/preview", json=request | {"codes": ["510300.SH"]}).status_code, 422)
        plan = fixture.client.post(url + "/preview", json=request).json()
        body = request | {"fingerprint": plan["fingerprint"], "confirm": plan["confirm_phrase"]}
        self.assertEqual(fixture.client.post(url, json=body, headers={"Origin": "https://other.example"}).status_code, 403)
        answer = fixture.client.post(url, json=body).json()["date_recheck"]
        self.assertEqual((answer["partitions_reset"], answer["rows_kept"]), (47, 48))
        fixture.gaps.add(("510300.SH", first))
        self.assertEqual(fixture.post_range(first, last)["status"], "partial")
        self.assertEqual(len(fixture.minute_calls), 24)
        self.assertEqual(store.row_count(key), 48)
        fixture.gaps.clear()
        fixture.minute_calls.clear()
        self.assertEqual(fixture.post_range(first, last)["status"], "complete")
        self.assertEqual([(m["ts_code"], m["start_date"][:10], m["end_date"][:10])
                          for m in fixture.minute_calls], [("510300.SH", first, first)])
        fixture.minute_calls.clear()
        self.assertEqual(fixture.post_range(first, last)["status"], "complete")
        self.assertFalse(fixture.minute_calls)
