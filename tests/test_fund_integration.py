"""Offline synthetic workbench, permissions and local computation contracts."""

import os
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from financedb.catalog import load_profiles, public_profiles
from financedb.computed import ComputedClient
from financedb.fund_identity import master_roles, require_role
from financedb.ingest import IngestError, Partition, _grid, _partition_id, run_ingestion, snapshot_scope_for
from financedb.ops import full_offline_member, historical_table, parse_backfill_codes
from financedb.public_query import PublicQuery, PublicQueryError
from financedb.storage import Store
from financedb.web import grantable_datasets


DAY = date(2024, 3, 31)
CODE = "000001.OF"
OTC = "fund_share_otc"


class FundIntegrationTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(f"sqlite:///{Path(tmp.name) / 'fund.sqlite'}")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.catalog = load_profiles()
        self.review = {key for key, p in self.catalog.items() if p.get("fund_review")}
        with patch.dict(os.environ, FINANCEDB_FUND_COLLECTION_DATASETS=",".join(self.review)):
            self.profiles = load_profiles()

    def seed(self, key, rows):
        self.store.apply_business_rows(self.profiles[key], rows)

    def master(self, rows):
        p = self.profiles["fund_basic"]
        scope = snapshot_scope_for(p, DAY)
        for params in _grid(p["request"]):
            items = [dict(row, status="L") for row in rows if row["market"] == params["market"] and params["status"] == "L"]
            self.store.commit_partition(p, _partition_id(p, Partition(params), scope), params, items,
                                        status="complete" if items else "empty")

    def pull(self, key, query=None, **kwargs):
        client = SimpleNamespace(query=query or self.fail)
        return run_ingestion(self.store, self.profiles, [key], client=client, today=kwargs.pop("today", DAY),
                             mode=kwargs.pop("mode", "incremental"), **kwargs)

    def test_disabled_even_for_stale_grants(self):
        self.assertIn(OTC, self.review)
        self.assertTrue(all(not self.catalog[key]["offline_enabled"] for key in self.review))
        self.assertFalse(self.review.intersection(public_profiles(self.profiles)))
        self.assertFalse(self.review.intersection(row["id"] for row in grantable_datasets(self.profiles)))
        self.assertTrue(all(not full_offline_member(self.profiles[key]) for key in self.review))
        service = PublicQuery(self.store, self.profiles, b"x" * 32)
        self.addCleanup(service.close)
        for scopes in [None, {OTC: None}]:
            with self.assertRaises(PublicQueryError) as exc:
                service.rows(OTC, SimpleNamespace(scopes=scopes, csv=False))
            self.assertEqual(exc.exception.status, 404)
        with patch.dict(os.environ, FINANCEDB_FUND_PUBLIC_DATASETS="*,fund_share_otc"):
            self.assertEqual(self.review.intersection(public_profiles(load_profiles())), {OTC})

    def test_master_requires_current_receipts_and_all_roles_before_type_filter(self):
        p = self.profiles["fund_basic"]
        with self.assertRaises(IngestError):
            master_roles(self.store, p, DAY)
        self.master([dict(ts_code=CODE, market="O", fund_type="货币型"),
                     dict(ts_code="000001.SZ", market="E", fund_type="股票型"),
                     dict(ts_code="000002.OF", market="E", fund_type="货币型"),
                     dict(ts_code="000003.OF", market="O", fund_type="货币市场型"),
                     dict(ts_code="000004.OF", market="O", fund_type="货币市场型-其他")])
        roles = master_roles(self.store, p, DAY)
        money = dict(id="fund_money_income", _fund_roles=roles)
        for code in (CODE, "000001.SZ", "000002.OF", "000004.OF", "000005.OF", "000003.SH", "000003"):
            with self.subTest(code=code), self.assertRaises(IngestError):
                require_role(money, code)
        self.assertEqual(require_role(money, "000003.OF"), "000003.OF")
        with self.assertRaises(IngestError):
            master_roles(self.store, p, DAY + timedelta(days=1))

    def test_otc_complete_page_walk_then_filter_and_resume(self):
        profile = self.profiles[OTC]
        self.assertTrue(historical_table(profile))
        with self.assertRaises(ValueError):
            parse_backfill_codes(profile, ["000001.SZ"])
        profile["request"]["pagination"]["page_size"] = 3
        rows = [dict(ts_code=code, trade_date="20240324", fd_share=10)
                for code in ("000001.SZ", CODE, "000002.OF", "000003.SH")]
        positions = []

        def query(p, params, **kwargs):
            self.assertEqual(p["api_name"], "fund_share")
            self.assertNotIn("market", params)
            positions.append(params["offset"])
            return rows[positions[-1]:positions[-1] + params["limit"]]

        window = dict(mode="history", start="20240324", end="20240324")
        report = self.pull(OTC, query, **window)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(positions, [0, 1, 2, 4])
        self.assertEqual(self.store.instrument_codes(OTC), [CODE, "000002.OF"])
        self.assertEqual(self.pull(OTC, query, **window)["attempted_partitions"], 0)
        self.assertEqual(self.store.row_count("fund_share"), 0)

    def test_otc_late_empty_unverified_tail_or_invalid_share_not_checkpointed(self):
        window = dict(mode="history", start="20240330", end="20240330")
        valid = dict(ts_code=CODE, trade_date="20240330", fd_share=0)
        for response in ([], [valid], [dict(valid, fd_share=None)], [dict(valid, fd_share=-1)]):
            query = Mock(side_effect=[response, response if response == [valid] else []])
            self.assertNotEqual(self.pull(OTC, query, **window)["status"], "complete")
            self.assertEqual(self.store.row_count(OTC), 0)
        self.assertEqual(self.pull(OTC, Mock(side_effect=[[valid], []]), **window)["status"], "complete")
        self.assertEqual(self.store.row_count(OTC), 1)

    def test_calendar_returns_do_not_substitute_accumulated_nav(self):
        self.seed("fund_basic", [dict(ts_code=code, market="O", fund_type=t)
                                 for code, t in [(CODE, "混合型"), ("000002.OF", "货币型")]])
        self.seed("fund_nav", [dict(ts_code=c, nav_date=d, ann_date=d, adj_nav=v, accum_nav=999)
                              for c in (CODE, "000002.OF")
                              for d, v in [("20230301", 1), ("20231231", 2), ("20240101", 3),
                                           ("20240229", 4), ("20240331", 5)]])
        key = "fund_return_snapshot"
        report = self.pull(key)
        self.assertEqual(report["status"], "complete", report)
        row, = self.store.scan_rows(key, self.profiles[key]["fields"])
        self.assertEqual((row["ts_code"], row["return_1m"], row["return_ytd"]), (CODE, "25", "150"))
        self.assertEqual(row["base_1m"], "20240229")
        self.assertIsNone(row["return_1y"])
        self.assertNotEqual(self.pull(key, today=DAY + timedelta(days=11))["status"], "complete")
        self.assertEqual(self.store.row_count(key), 1)

    def test_benchmark_replaces_whole_snapshot_and_rejects_incomplete_weights(self):
        key = "fund_benchmark_component"
        self.seed("fund_basic", [dict(ts_code=CODE, market="O", benchmark="甲 × 20%＋乙*80%"),
                                 dict(ts_code="000002.OF", market="O", benchmark="乙*50%"),
                                 dict(ts_code="000003.OF", market="O", benchmark="乙")])
        self.assertEqual(self.pull(key)["status"], "complete")
        self.assertEqual(self.store.row_count(key), 2)
        self.seed("fund_basic", [dict(ts_code=CODE, market="O", benchmark="丙*100%")])
        self.assertEqual(self.pull(key, today=DAY + timedelta(days=1))["status"], "complete")
        row, = self.store.scan_rows(key, ("component", "weight_pct"))
        self.assertEqual((row["component"], row["weight_pct"]), ("丙", "100"))

    def test_risk_matching_benchmark_role_and_endpoints(self):
        self.seed("fund_basic", [dict(ts_code=CODE, market="O", fund_type="股票型", benchmark="甲*100%")])
        levels = [((DAY - timedelta(days=i)).strftime("%Y%m%d"), 100 + i % 9) for i in range(184)]
        self.seed("fund_nav", [dict(ts_code=CODE, nav_date=d, ann_date=d, adj_nav=v) for d, v in levels])
        self.seed("index_daily", [dict(ts_code="000100.SH", trade_date=d, close=v) for d, v in levels])
        profile = dict(self.profiles["fund_risk_snapshot"], _observation_day=DAY)
        client = ComputedClient(self.store)
        rows = client.query(profile, {})
        self.assertTrue(rows)
        self.assertTrue(all(not r["index_code"] and "beta" not in r for r in rows))
        profile["benchmark_bindings"] = {CODE: dict(benchmark="甲*100%", index_code="000100.SH")}
        row, = [r for r in client.query(profile, {}) if r["period"] == "6m"]
        self.assertEqual((row["correlation"], row["beta"], row["tracking_error_pct"]), (1, 1, 0))
        self.assertGreater(row["drawdown_pct"], 0)
        profile["benchmark_bindings"][CODE]["index_code"] = "000200.SH"
        self.assertEqual(client.query(profile, {}), [])

    def test_holding_prices_and_exact_cap_without_future_announcements(self):
        self.seed("fund_basic", [dict(ts_code=CODE, market="O")])
        self.seed("fund_portfolio", [dict(ts_code=CODE, symbol=s, ann_date="20240315", end_date="20231231")
                                     for s in ("600001.SH", "00002.HK")] + [
                                         dict(ts_code=CODE, symbol="600002.SH", ann_date="20240401", end_date="20240331")])
        self.seed("daily", [dict(ts_code="600001.SH", trade_date="20240329", close=10)])
        self.seed("daily_basic", [dict(ts_code="600001.SH", trade_date="20240329", total_mv=15)])
        self.seed("hk_daily", [dict(ts_code="00002.HK", trade_date=d, close=v)
                               for d, v in [("20231229", 10), ("20240329", 11)]])
        key = "fund_holding_stock_return"
        self.assertEqual(self.pull(key)["status"], "complete")
        rows = {r["symbol"]: r for r in self.store.scan_rows(key, self.profiles[key]["fields"])}
        self.assertEqual(rows["600001.SH"]["market_cap"], "150000")
        self.assertEqual(rows["00002.HK"]["return_ytd"], "10")
