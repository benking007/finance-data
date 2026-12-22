"""Offline synthetic workbench, permissions and local computation contracts."""

from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import httpx

from financedb.api_reference import _fund_samples
from financedb.catalog import catalog_snapshot, load_profiles, public_profiles
from financedb.computed import ComputedClient
from financedb.fund_identity import master_roles, require_role
from financedb.fund_migration import preview_export
from financedb.ingest import IngestError, Partition, SourceRows, _grid, _partition_id, run_ingestion, snapshot_scope_for
from financedb.official_sources import OfficialClient, RoutingClient
from financedb.ops import JobManager, full_offline_member, historical_table, history_backfill_tree, parse_backfill_codes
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
        self.profiles = load_profiles()
        self.review = {key for key, p in self.profiles.items() if p.get("fund_review")}

    def seed(self, key, rows):
        self.store.apply_business_rows(self.profiles[key], rows)

    def master(self, rows, day=DAY):
        p = self.profiles["fund_basic"]
        scope = snapshot_scope_for(p, day)
        for params in _grid(p["request"]):
            items = [dict(row, status="L") for row in rows if row["market"] == params["market"] and params["status"] == "L"]
            self.store.commit_partition(p, _partition_id(p, Partition(params), scope), params, items,
                                        status="complete" if items else "empty")

    def directory(self, name, row):
        p = self.profiles[name]
        for params in _grid(p["request"]):
            values = [row] if all(row.get(k) == v for k, v in params.items()) else []
            partition = _partition_id(p, Partition(params), snapshot_scope_for(p, DAY))
            self.store.commit_partition(p, partition, params, values, status="complete" if values else "empty")

    def pull(self, key, query=None, **kwargs):
        client = SimpleNamespace(query=query or self.fail)
        return run_ingestion(self.store, self.profiles, [key], client=client, today=kwargs.pop("today", DAY),
                             mode=kwargs.pop("mode", "incremental"), **kwargs)

    def test_reviewed_tables_collect_by_default_and_still_require_a_grant(self):
        self.assertIn(OTC, self.review)
        self.assertTrue(all(self.profiles[key].get("offline_enabled", True) for key in self.review))
        self.assertEqual(self.review, self.review.intersection(public_profiles(self.profiles)))
        self.assertTrue(self.review <= {row["id"] for row in grantable_datasets(self.profiles)})
        self.assertTrue(all(not full_offline_member(self.profiles[key]) for key in self.review))
        self.assertTrue(all(self.profiles[key].get("full_offline_enabled") is False for key in self.review))
        service = PublicQuery(self.store, self.profiles, b"x" * 32)
        self.addCleanup(service.close)
        for scopes in ({}, {"daily": None}):
            with self.assertRaises(PublicQueryError) as caught:
                service.rows(OTC, SimpleNamespace(scopes=scopes, csv=False))
            self.assertEqual(caught.exception.status, 403)
        granted = service.rows(OTC, SimpleNamespace(scopes={OTC: None}, csv=False))
        self.assertEqual(granted["dataset_id"], OTC)
        self.assertEqual(granted["rows"], [])

    def test_every_reviewed_table_has_documented_keys_fields_and_scoped_example(self):
        examples = _fund_samples()
        self.assertEqual(set(examples), self.review)
        for key, example in examples.items():
            profile = self.profiles[key]
            self.assertEqual(set(profile["fields"]), set(profile["field_info"]), key)
            self.assertLessEqual(set(profile["key"]), example["row"].keys(), key)
            self.assertLessEqual(set(example["row"]), profile["field_info"].keys(), key)
            self.assertEqual(example["query"]["code"], example["row"][profile["code_field"]])
            if profile.get("fund_module"):
                self.assertEqual(profile["category"], "公募基金（第三方）")
                self.assertEqual(profile["request"]["code_source"], "fund_basic")

    def test_operations_page_states_report_budget_and_dedup_limits(self):
        page = (Path(__file__).resolve().parents[1] / "financedb" / "static" / "index.html").read_text()
        self.assertIn("同一任务内共享", page)
        self.assertIn("只发布当天主档能唯一匹配的样本", page)
        self.assertIn("持有人只收单一份额", page)
        self.assertIn("is_complete", page)
        self.assertIn("不回退旧版", page)
        self.assertIn("默认可采集", page)
        for name in ("FINANCEDB_FUND_COLLECTION_DATASETS", "FINANCEDB_FUND_TRIAL_CODES", "FINANCEDB_FUND_PUBLIC_DATASETS"):
            self.assertNotIn(name, page)

    def test_workbench_uses_master_codes_and_keeps_an_explicit_schedule(self):
        key = "fund_money_income"

        def dataset_ids(nodes):
            for node in nodes:
                if "dataset_id" in node:
                    yield node["dataset_id"]
                else:
                    yield from dataset_ids(node.get("children") or ())

        with TemporaryDirectory() as tmp:
            manager = JobManager(f"sqlite:///{Path(tmp) / 'jobs.sqlite'}", realtime_enabled=False)
            try:
                state = manager.state()
                sources = {row["dataset_id"]: row for row in state["fund_sources"]}
                self.assertEqual(set(sources), self.review)
                self.assertTrue(all(row["enabled"] and not row["trial_codes"] for row in sources.values()))
                self.assertTrue(sources[key]["backfill"])
                self.assertFalse(sources["fund_manager_tenure"]["backfill"])
                self.assertIn(key, manager._category_datasets["公募基金（第三方）"])
                self.assertIn(OTC, manager._category_datasets["公募基金"])
                self.assertIn("fund_return_snapshot", manager._category_datasets["派生指标"])
                scheduled = {row["dataset_id"] for row in state["table_schedules"]}
                self.assertTrue({key, OTC, "fund_return_snapshot"} <= scheduled)
                listed = set(dataset_ids(history_backfill_tree(manager.profiles, catalog_snapshot(manager.profiles))))
                self.assertIn(key, listed)
                self.assertIn(OTC, listed)
                self.assertEqual(set(manager._with_dependencies([key])), {key, "fund_basic"})
                self.assertFalse(manager._table_schedule_config(key)["enabled"])
                self.assertNotIn("code_source_filters", manager.profiles["fund_basic"]["request"])
                self.assertEqual(parse_backfill_codes(manager.profiles[key], ["000002.OF"]), ["000002.OF"])
                self.profiles = manager.profiles
            finally:
                manager.close()
        self.master([dict(ts_code=code, market="O", fund_type="货币型") for code in (CODE, "000002.OF")])
        query = Mock(return_value=[])
        result = self.pull(key, query, mode="history", start="20240301", end="20240303", codes=["000002.OF"])
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual([call.args[1]["ts_code"] for call in query.call_args_list], ["000002.OF"])
        query.reset_mock()
        result = self.pull(key, query, mode="history", start="20240301", end="20240303")
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual([call.args[1]["ts_code"] for call in query.call_args_list], [CODE])

    def test_ifund_migration_preview_never_writes_or_trusts_unknown_roles_or_units(self):
        self.master([dict(ts_code=CODE, market="O")])

        def preview(source, *rows):
            return preview_export(self.store, self.profiles, source, rows, today=DAY)

        share = dict(fund_code="000001", ts_code=CODE, source="tushare", trade_date="2024-01-05",
                     share_type="fund_total", share_unit="10k_shares", source_field="fd_share", share_value=12)
        target, row = preview("fund_share", share)[0]
        self.assertEqual((target, row["trade_date"], row["fd_share"]), (OTC, "20240105", "12"))
        holding = dict(fund_code="000001", holding_type="stock", quarter="2024Q1", asset_code="00002",
                       hold_market_value=5, hold_ratio=2.5, hold_amount=1, raw_data="不可透传")
        target, row = preview("fund_holdings", holding)[0]
        self.assertEqual((target, row["end_date"], row["symbol"], row["shares_10k"]),
                         ("fund_stock_holdings", "2024-03-31", "00002", "1"))
        self.assertNotIn("raw_data", row)
        event = dict(fund_code="000001", event_type="split", source="eastmoney:explicit-split-table",
                     ex_date="2024-01-02", split_ratio=1.2)
        self.assertIsNone(preview("fund_div_split", event)[0][1]["ratio_text"])
        for source, rows in [
            ("fund_share", [dict(share, share_unit="shares")]), ("fund_share", [share, share]),
            ("fund_holdings", [dict(holding, fund_code="999999")]), ("fund_div_split", [dict(event, event_type="div")]),
            ("fund_details", [share]),
        ]:
            with self.assertRaises(IngestError):
                preview(source, *rows)
        for key in (OTC, "fund_stock_holdings", "fund_split"):
            self.assertEqual(self.store.row_count(key), 0)
            self.assertFalse(self.store.list_partitions(key))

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

    def test_protected_single_code_requests_never_send_on_ambiguity(self):
        self.master([dict(ts_code=CODE, market="O", fund_type="货币型"),
                     dict(ts_code="000001.SZ", market="E", fund_type="股票型"),
                     dict(ts_code="000002.OF", market="E", fund_type="货币型"),
                     dict(ts_code="000003.OF", market="O", fund_type="股票型")])
        query = Mock(return_value=[])
        for key, p in self.profiles.items():
            if not p.get("fund_module") or p["request"]["strategy"] == "snapshot":
                continue
            for code in (CODE, "000001.SZ", "000002.OF", "000009.OF"):
                with self.subTest(key=key, code=code):
                    report = self.pull(key, query, mode="history", start="20240301", end="20240303",
                                       dataset_codes={key: [code]})
                    self.assertNotEqual(report["status"], "complete", report)
                    self.assertFalse(self.store.list_partitions(key))
        report = self.pull("fund_money_income", query, mode="history", start="20240301", end="20240303",
                           codes=["000003.OF"])
        self.assertNotEqual(report["status"], "complete")
        query.assert_not_called()

    def test_explicit_and_automatic_money_through_routing_client(self):
        key = "fund_money_income"
        self.master([dict(ts_code=CODE, market="O", fund_type="货币型"),
                     dict(ts_code="000002.SZ", market="E", fund_type="货币市场型"),
                     dict(ts_code="000003.OF", market="O", fund_type="股票型")])
        codes = []

        def handle(req):
            codes.append(req.url.params["fundCode"])
            return httpx.Response(200, json={"Data": {"LSJZList": [
                {"FSRQ": "2024-03-02", "DWJZ": "0.02", "LJJZ": "1.23%"}]}, "TotalCount": 1, "ErrCode": 0})

        with RoutingClient(official=OfficialClient(transport=httpx.MockTransport(handle), min_interval=0)) as client:
            for chosen in ([CODE], []):
                result = run_ingestion(self.store, self.profiles, [key], client=client, mode="history", today=DAY,
                                       start="20240301", end="20240303", dataset_codes={key: chosen})
                self.assertEqual(result["status"], "complete", result)
        self.assertEqual(codes, ["000001", "000002"])
        self.assertEqual(self.store.instrument_codes(key), [CODE, "000002.SZ"])
        self.assertEqual({r["yield_7d_pct"] for r in self.store.scan_rows(key, ("yield_7d_pct",))}, {"1.23"})
        groups = history_backfill_tree(self.profiles, {"entries": [], "tree": []})
        group, = [g for g in groups if g["title"] == "公募基金（第三方）"]
        self.assertIn(key, {row["dataset_id"] for row in group["children"]})
        self.assertNotIn("group", group)

    def test_six_digit_batch_joins_atomically_no_stale_subjects(self):
        self.master([dict(ts_code=CODE, market="O"), dict(ts_code="000002.SZ", market="E")])
        for key in ("fund_purchase_status", "fund_classification"):
            def batch(*raw_codes):
                details = (dict(subscribe_status="开放", redeem_status="开放") if key == "fund_purchase_status"
                           else dict(fund_type="债券型"))
                return [dict(fund_code=raw, observed_at="2024-03-31T10:30:00.000000+08:00", name="示例基金", **details)
                        for raw in raw_codes]
            for rows, success, expected in [
                (batch("000001", "000002"), True, [CODE, "000002.SZ"]),
                (batch("000002", "000003"), False, [CODE, "000002.SZ"]),
                ([], False, [CODE, "000002.SZ"]),
                ([*batch("000001"), dict(batch("000002")[0], observed_at="2024-03-31T11:30:00.000000+08:00")],
                 False, [CODE, "000002.SZ"]),
                (batch("000002"), False, [CODE, "000002.SZ"]),
            ]:
                report = self.pull(key, Mock(return_value=rows), refresh_dataset=key)
                self.assertEqual(report["status"] == "complete", success, report)
                self.assertEqual(self.store.instrument_codes(key), expected)
                self.assertEqual(self.store.row_count(key), len(expected))

    def test_bulk_observations_isolate_only_unresolved_identities_and_report_coverage(self):
        self.master([dict(ts_code=CODE, market="O"), dict(ts_code="000002.OF", market="O"),
                     dict(ts_code="000002.SZ", market="E"), dict(ts_code="000003.SH", market="E")])
        for key in ("fund_purchase_status", "fund_classification"):
            def batch(p, params, **kw):
                fields = dict(subscribe_status="开放", redeem_status="开放") if key == "fund_purchase_status" else dict(fund_type="混合型")
                return [dict(fund_code=code, name="示例", observed_at="2024-03-31T11:00:00.000000+08:00", **fields)
                        for code in ("000001", "000002", "000003", "000999")]
            result, = self.pull(key, batch)["datasets"]
            self.assertEqual(result["status"], "complete", result)
            self.assertEqual(self.store.instrument_codes(key), [CODE, "000003.SH"])
            self.assertEqual(result["metrics"]["unmatched_subjects"], 2)
            self.assertIn("2/4", result["message"])
            self.assertIn("000002", result["message"])
            self.assertEqual(self.store.list_partitions(key)[0]["source_count"], 4)

    def test_no_partial_batch_if_verified_status_column_empty_or_all_codes_unresolved(self):
        self.master([dict(ts_code=CODE, market="O")])
        key = "fund_purchase_status"
        obs = dict(name="示例", observed_at="2024-03-31T11:00:00.000000+08:00", subscribe_status="开放", redeem_status="开放")
        extra = dict(obs, fund_code="999999")
        for batch in ([extra], [extra, dict(obs, fund_code="000001", subscribe_status=None)],
                      [extra, extra, dict(obs, fund_code="000001")]):
            result = self.pull(key, Mock(return_value=batch))
            self.assertEqual(result["status"], "failed", result)
            self.assertEqual(self.store.row_count(key), 0)

    def test_automatic_identity_quarantine_is_visible_and_never_checkpointed(self):
        self.master([dict(ts_code=CODE, market="O"), dict(ts_code="000002.OF", market="O"),
                     dict(ts_code="000002.SZ", market="E")])
        key = "fund_report_index"
        client = Mock(return_value=[])
        summary, = self.pull(key, client, mode="history", start="20240301", end="20240331")["datasets"]
        self.assertEqual(summary["status"], "partial")
        self.assertEqual((summary["planned"], summary["completed"], summary["failed"]), (3, 1, 0))
        self.assertEqual(summary["metrics"]["identity_partitions"], 2)
        self.assertIn("身份待核 2 片", summary["message"])
        self.assertEqual(len(self.store.list_partitions(key)), 1)
        self.assertEqual([call.args[1]["ts_code"] for call in client.call_args_list], [CODE])

    def test_missing_quarter_is_rechecked_despite_legacy_empty_and_partial_rows_are_preserved(self):
        key = "fund_stock_holdings"
        self.master([dict(ts_code=CODE, market="O")])
        params = dict(ts_code=CODE, start_date="2023-12-31", end_date="2024-03-31")
        p = self.profiles[key]
        legacy = dict(p, request=dict(p["request"], version=1))
        legacy_id = _partition_id(legacy, Partition(params), "history")
        self.store.commit_partition(legacy, legacy_id, params, [], status="empty")
        rows = [dict(ts_code=CODE, end_date=d, symbol="600001", name="示例", rank=1)
                for d in ("2023-12-31", "2024-03-31")]
        client = Mock(side_effect=[SourceRows(pending="未见两期持仓"),
                                   SourceRows(rows[:1], pending="缺 2024-03-31"), rows])
        def collect():
            return self.pull(key, client, mode="history", start="20231231", end="20240331")["datasets"][0]
        for count in (0, 1):
            result = collect()
            self.assertEqual((result["status"], result["failed"], result["metrics"]["pending_partitions"]),
                             ("partial", 0, 1), result)
            self.assertEqual(self.store.row_count(key), count)
        self.assertEqual(collect()["status"], "complete")
        self.assertEqual(self.store.row_count(key), 2)
        self.assertEqual(collect()["skipped"], 1)
        self.assertEqual(client.call_count, 3)

    def test_pending_industry_and_peer_snapshots_never_publish_empty_values(self):
        self.master([dict(ts_code=CODE, market="O")])
        for key in ("fund_industry_allocation", "fund_peer_return"):
            def query(p, params, **kw):
                self.assertEqual(p["id"], key)
                return SourceRows(pending="待复核")
            result = self.pull(key, query)
            entry = next(item for item in result["datasets"] if item["dataset_id"] == key)
            self.assertEqual(entry["status"], "partial", result)
            self.assertEqual(entry["metrics"]["pending_partitions"], 1)
            self.assertEqual(entry["completed"], 0)
            self.assertEqual(self.store.row_count(key), 0)
        self.assertFalse(self.store.current_membership_observations("fund_industry_allocation", [CODE]))

    def test_scheduled_history_retry_uses_original_target_after_midnight_and_current_master(self):
        key = "fund_report_index"
        master = [dict(ts_code=code, market="O") for code in (CODE, "000002.OF")]
        self.master(master)
        self.profiles[key] = dict(self.profiles[key], _fund_target_day=DAY)
        client = Mock(side_effect=[[], IngestError("标题异常"), [], [], []])
        class Clock(datetime):
            now = Mock()

        with patch("financedb.ingest.datetime", Clock) as clock:
            clock.now.return_value = datetime(2024, 3, 31, 23, 55)
            self.assertEqual(self.pull(key, client)["status"], "partial")
            tomorrow = DAY + timedelta(days=1)
            clock.now.return_value = datetime(2024, 4, 1, 0, 35)
            self.assertEqual(self.pull(key, client, today=tomorrow)["status"], "failed")
            self.master(master, day=tomorrow)
            result, = self.pull(key, client, today=tomorrow)["datasets"]
            self.assertEqual((result["skipped"], result["completed"]), (1, 1), result)
            self.assertEqual(client.call_args_list[1].args[1], client.call_args_list[2].args[1])
            self.assertEqual(client.call_args_list[2].args[1]["end_date"], "2024-03-31")
            self.profiles[key]["_fund_target_day"] = tomorrow
            clock.now.return_value = clock.now.return_value.replace(hour=23)
            self.assertEqual(self.pull(key, client, today=tomorrow)["attempted_partitions"], 2)

    def test_team_same_day_versions_are_not_union_or_last_writer_wins(self):
        key = "fund_manager_tenure"
        self.master([dict(ts_code="009999.OF", market="O")])
        document = """<title>样本(009999)</title><table>
        <tr><th>起始期</th><th>截止期</th><th>基金经理</th><th>任职期间</th><th>任职回报(%)</th></tr>
        <tr><td>2023-12-29</td><td>至今</td><td>甲、乙</td><td>94天</td><td>-2.35%</td></tr></table>"""
        for text in (document, document, document.replace("甲、乙", "丙")):
            transport = httpx.MockTransport(lambda request: httpx.Response(200, text=text))
            with OfficialClient(transport=transport, min_interval=0) as client:
                result = self.pull(key, client.query, refresh_dataset=key)
                self.assertEqual(result["status"], "complete", result)
        versions = {row["snapshot_id"] for row in self.store.scan_rows(key, ("snapshot_id",))}
        self.assertEqual(len(versions), 2)
        self.assertEqual(self.store.row_count(key), 2)

    def test_industry_membership_has_no_roster_count_and_replaces_per_code(self):
        key = "fund_industry_allocation"
        self.master([dict(ts_code=CODE, market="O")])
        for codes in (["A", "B"], ["C"]):
            rows = [dict(ts_code=CODE, con_code=code, industry_name="示例", end_date="2023-12-31",
                         nav_ratio_pct="10") for code in codes]
            # Refresh also refreshes the fund master; simulate all six responses.
            def query(profile, params, **kw):
                if profile["id"] == "fund_basic":
                    return [dict(ts_code=CODE, **params)] if params == {"status": "L", "market": "O"} else []
                return rows
            result = self.pull(key, query, refresh_dataset=key)
            self.assertEqual(result["status"], "complete", result)
            self.assertEqual(sorted(r["con_code"] for r in self.store.scan_rows(key, ("con_code",))), codes)
        self.assertIn(CODE, self.store.current_membership_observations(key, [CODE]))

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

    def test_report_exposures_require_evidence_and_do_not_revive_older_reports(self):
        key = "fund_exposure"
        etf, stock, theme = "510123.SH", "600001.SH", "880001.TI"
        self.directory("stock_basic", dict(ts_code=stock, symbol="600001", exchange="SSE", list_status="L"))
        self.directory("etf_basic", dict(ts_code=etf, exchange="SH", list_status="L"))
        self.directory("ths_index", dict(ts_code=theme, type="N", name="主题", exchange="A", count=1))
        self.store.commit_partition(self.profiles["ths_member"], "member", {"ts_code": theme},
                                    [dict(ts_code=theme, con_code=stock, in_date="20230101")],
                                    current_membership_observed_at="2024-03-31T01:00:00Z")
        profile = self.profiles["index_member_all"]
        selector = dict(ts_code=stock, is_new="Y")
        partition = _partition_id(profile, Partition(selector), snapshot_scope_for(profile, DAY))
        self.store.commit_partition(profile, partition, selector, [
            dict(selector, l1_code="801001.SI", l1_name="行业", in_date="20230101")])
        index = dict(ts_code=etf, ann_id="A", ann_date="2024-03-01", end_date="2023-12-31", report_type="FY")
        self.seed("fund_report_index", [index])
        detail = dict(index, stock_code="600001", market=None, stock_total=40, gross_assets=200,
                      pdf_sha256="a" * 64, value_unit="人民币元", is_complete=1)
        self.seed("fund_report_stock", [dict(detail, strategy=s, market_value=20, nav_ratio=15)
                                         for s in ("index", "active")])
        result = self.pull(key)
        self.assertEqual(result["status"], "complete", result)
        rows = {row["taxonomy"]: row["weight_pct"] for row in self.store.scan_rows(key, ("taxonomy", "weight_pct"))}
        self.assertEqual(rows, {"SW1": "20", "THS_N": "30"})
        reverse = "fund_exposure_reverse"
        self.assertEqual(self.pull(reverse)["status"], "complete")
        self.assertEqual(self.store.instrument_codes(reverse), ["801001.SI", theme])
        self.seed("stock_basic", [dict(ts_code="600001.BJ", symbol="600001")])
        for correction, reason in ((None, "ambiguous_stock"), ("B", "missing_detail"), ("C", "ambiguous_version")):
            if correction:
                self.seed("fund_report_index", [dict(index, ann_id=correction, ann_date="2024-03-02")])
            result = self.pull(key, refresh_dataset=key)
            self.assertEqual(result["status"], "complete", result)
            rows = list(self.store.scan_rows(key, ("status", "weight_pct")))
            self.assertEqual([(r["status"], r["weight_pct"]) for r in rows], [(reason, None)] * 2)
