"""Operator confirmation, target isolation and real collection from a synthetic source."""
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb import dashboard_check, dashboard_repair
from financedb.ops import JobManager, history_backfill_tree
from financedb.web import create_app
from tests.test_dashboard_repair_checks import DATES, END, OPEN, fixture
from tests.test_workbench_dashboard_repair import IndexClient, ORIGIN

CHECK = "/ops/jobs/dashboard-check"
FIX = "/ops/jobs/dashboard-fix"


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 15, 15, tzinfo=tz)


class WorkbenchDashboardCheckTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.url = f"sqlite:///{root / 'finance.sqlite3'}"
        self.accounts = str(root / "accounts.sqlite3")
        self.enterContext(patch.dict("os.environ", {"TUSHARE_TOKEN": ""}))
        self.enterContext(patch.object(JobManager, "_watch_schedule", return_value=None))
        self.enterContext(patch("financedb.ops.datetime", Clock))
        self.client = IndexClient()
        self.manager = self.new_manager()
        self.rows = fixture()
        self.rows["global_asset_daily"] = [
            {"trade_date": d.isoformat(), "ts_code": key, "close": 10}
            for d in DATES for key in ("BTCUSD", "OIL") if d.weekday() < 5 or key == "BTCUSD"]
        self.rows["moneyflow_ind_dc"] = [
            {"trade_date": day, "content_type": "行业", "ts_code": "BK0001", "net_amount": 1} for day in OPEN]
        self.rows["index_daily"] = [row for row in self.rows["index_daily"]
                                    if (row["ts_code"], row["trade_date"]) != ("000001.SH", "20261127")]

    def new_manager(self):
        m = JobManager(self.url, client_factory=lambda _: self.client)
        self.addCleanup(m.close)
        return m

    def seed(self):
        for key, values in self.rows.items():
            if values:
                self.manager.store.apply_business_rows(self.manager.profiles[key], values)

    def finished(self):
        worker = self.manager._runs[dashboard_check.LANE].worker
        worker.join(12)
        self.assertFalse(worker.is_alive())
        return self.manager.state()["dashboard_check"]

    def browser(self):
        app = create_app(self.url, job_manager=self.manager, accounts_path=self.accounts)
        return self.enterContext(TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 49000),
                                            headers={"Origin": ORIGIN}))

    def test_admin_detect_then_targeted_repair_rechecks_and_protects_the_report(self):
        self.seed()
        browser = self.browser()
        self.assertIn(browser.post(CHECK).status_code, (401, 403))
        result = browser.post("/auth/register", json={"username": "check-admin", "password": "check-admin-password"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(browser.post(CHECK, headers={"Origin": "https://other.example"}).status_code, 403)
        with patch.object(self.manager, "_client_factory", side_effect=AssertionError("no API during checks")):
            response = browser.post(CHECK)
            self.assertEqual(response.status_code, 202, response.text)
            report = self.finished()
        self.assertEqual(("2026-11-15", "2026-12-14"), (report["start"], report["end"]))
        self.assertEqual("complete", report["status"], report)
        self.assertTrue(report["can_fix"])
        self.assertIn("snapshot_tables", report["freshness"])
        self.assertEqual([("index_daily", "2026-11-27", "000001.SH")],
                         [dashboard_check._identity(gap) for gap in report["gaps"]])
        body = {"check_id": report["check_id"]}
        self.assertEqual(browser.post(FIX, json=body).status_code, 422)
        self.assertEqual(browser.post(FIX, json=body | {"gaps": []}).status_code, 422)
        self.assertEqual(browser.post(FIX, json={"check_id": "0" * 32}).status_code, 409)
        self.manager.set_token("fixture-check-token")
        self.assertEqual(browser.post(FIX, json=body, headers={"Origin": "https://other.example"}).status_code, 403)
        self.assertEqual(browser.post(FIX, json=body).status_code, 202)
        after = self.finished()
        self.assertEqual(("fix", "complete", False, [], 100),
                         tuple(after[k] for k in ("mode", "status", "can_fix", "gaps", "progress")))
        self.assertEqual([("index_daily", {"ts_code": "000001.SH", "start_date": "20261127",
                                            "end_date": "20261127"})], self.client.requests)
        self.assertEqual(browser.post(FIX, json=body).status_code, 409)
        self.assertEqual(browser.post(CHECK).status_code, 202)
        self.assertFalse(self.finished()["can_fix"])
        self.assertEqual(self.manager.state()["dashboard_repair"]["status"], "idle")
        self.assertEqual(len(self.client.requests), 1)
        self.assertNotIn("recent", self.manager.store.read_operation("job_history")[0])

    def test_scope_is_rechecked_after_restart_and_does_not_expand(self):
        self.seed()
        m = self.manager
        m.start_dashboard_check()
        approved = self.finished()
        m.close()
        self.manager = m = self.new_manager()
        m.set_token("fixture-check-token")
        self.assertEqual(approved["check_id"], m.state()["dashboard_check"]["check_id"])
        # An incremental job filled the approved gap; a different gap appeared afterwards.
        m.store.apply_business_rows(m.profiles["index_daily"], [
            {"ts_code": "000001.SH", "trade_date": "20261127", "close": 105},
            {"ts_code": "000300.SH", "trade_date": "20261130", "close": 0}])
        m.start_dashboard_check(check_id=approved["check_id"])
        result = self.finished()
        self.assertEqual(self.client.requests, [])
        self.assertEqual((result["status"], result["can_fix"]), ("partial", True))
        self.assertEqual([("index_daily", "2026-11-30", "000300.SH")],
                         [dashboard_check._identity(g) for g in result["gaps"]])
        with self.assertRaises(RuntimeError):
            m.start_dashboard_check(check_id=approved["check_id"])

    def test_cancel_check_prevents_fix_and_excludes_the_campaign(self):
        started = Event()
        release = Event()
        self.addCleanup(release.set)
        def inspect(*args, **kw):
            started.set()
            release.wait(8)
            return [], []
        with patch("financedb.dashboard_recent.inspect_recent", side_effect=inspect):
            job = self.manager.start_dashboard_check()
            self.assertTrue(started.wait(4))
            with self.assertRaises(RuntimeError):
                self.manager.start_dashboard_check()
            with self.assertRaises(RuntimeError):
                self.manager.start_dashboard_repair()
            self.manager.stop_job(expected_job_id=job["id"])
            release.set()
            stopped = self.finished()
        self.assertEqual(stopped["status"], "cancelled")
        self.assertFalse(stopped["can_fix"])
        self.assertFalse(self.client.requests)

    def test_empty_upstream_is_not_success_and_old_check_cannot_be_reused(self):
        self.seed()
        self.manager.set_token("fixture-check-token")
        self.manager.start_dashboard_check()
        report = self.finished()
        with patch.object(self.client, "query", return_value=[]):
            self.manager.start_dashboard_check(check_id=report["check_id"])
            retry = self.finished()
        self.assertEqual(("partial", True), (retry["status"], retry["can_fix"]))
        self.assertNotEqual(report["check_id"], retry["check_id"])
        with self.assertRaises(RuntimeError):
            self.manager.start_dashboard_check(check_id=report["check_id"])
        self.manager.start_dashboard_check(check_id=retry["check_id"])
        self.assertEqual("complete", self.finished()["status"])

    def test_existing_daily_table_missing_interior_date_and_market_calendar(self):
        self.seed()
        m = self.manager
        m.store.apply_business_rows(m.profiles["daily"], [
            {"ts_code": "600000.SH", "trade_date": day, "close": 110} for day in OPEN if day != "20261127"])
        result = dashboard_check.other_daily_gaps(m.store, {"daily": m.profiles["daily"]},
                                                 date(2026, 11, 23), END, Clock.now(), lambda: False)
        self.assertEqual([("daily", "2026-11-27", "")], [dashboard_check._identity(r) for r in result])
        self.assertEqual([], dashboard_check.other_daily_gaps(m.store, {}, END, END, Clock.now(), lambda: False))

    def test_input_and_dependent_tasks_are_bounded_and_ordered(self):
        self.seed()
        gaps = [dict(dataset_id=key, date=day, code=code) for key, day, code in [
            ("fx_daily", "2026-11-27", "USDJPY.FXCM"), ("cn_m", "2026-11", ""),
            ("daily_basic", "2026-12-11", ""), ("index_ew_pe", "2026-12-11", "")]]
        steps = list(dashboard_check._steps(self.manager.store, gaps, END))
        self.assertEqual([s.dataset for s in steps],
                         ["fx_daily", "cn_m", "daily_basic", "usd_index_daily", "usd_index_daily",
                          "index_ew_pe", "industry_peer_valuation"])
        self.assertEqual(steps[0].codes, ("USDJPY.FXCM",))
        self.assertEqual(steps[1].end, date(2026, 11, 30))
        self.assertEqual(steps[4].end, date(2026, 11, 30))
        with self.assertRaises(ValueError):
            list(dashboard_check._steps(self.manager.store, [
                {"dataset_id": "index_daily", "date": "2026-11-27", "code": ""}], END))

    def test_fund_nav_observation_does_not_block_confirmed_index_repair(self):
        self.seed()
        m = self.manager
        m.mark_initialized_categories(categories=["公募基金"])
        m.store.commit_partition(m.profiles["fund_nav"], "nav", {}, [
            dict(ts_code=code, nav_date=day, ann_date=day, unit_nav="1.2") for code, day in (
                ("000001.OF", "20261210"), ("000002.OF", "20261210"), ("000001.OF", "20261211"))])
        m.set_token("fixture-check-token")
        m.start_dashboard_check()
        report = self.finished()
        self.assertEqual([gap["dataset_id"] for gap in report["gaps"]], ["index_daily"])
        self.assertTrue(any("覆盖 1/2" in note for note in report["issues"]))
        m.start_dashboard_check(check_id=report["check_id"])
        result = self.finished()
        self.assertEqual((result["status"], result["can_fix"]), ("complete", False), result)
        self.assertTrue(any("000002.OF" in note for note in result["issues"]))
        self.assertEqual([key for key, _ in self.client.requests], ["index_daily"])

    def test_repair_missing_effr_and_wrong_dxy_does_not_expand_to_manual_history(self):
        self.rows["index_daily"].append({"ts_code": "000001.SH", "trade_date": "20261127", "close": 100})
        self.rows["index_daily"] = [r for r in self.rows["index_daily"]
                                    if (r["ts_code"], r["trade_date"]) != ("H11001.CSI", "20261214")]
        self.rows["nyfed_reference_rate"] = [
            {"rate_code": "SOFR", "effective_date": "2026-12-11", "percent_rate": 4.05}]
        self.rows["usd_index_daily"][-1]["dxy_pct_chg"] = -0.17
        self.seed()
        self.manager.start_dashboard_check()
        report = self.finished()
        self.assertFalse(report["needs_token"])
        self.assertEqual({"nyfed_reference_rate", "usd_index_daily"}, {r["dataset_id"] for r in report["gaps"]})
        self.assertEqual({"index_daily", "sw_industry_rotation", "imf_gold_reserves"},
                         {r["dataset_id"] for r in report["manual"]})
        with patch("financedb.official_sources.OfficialClient.query", return_value=[
                {"rate_code": "EFFR", "effective_date": "2026-12-11", "percent_rate": 4.14}]) as fetch:
            self.manager.start_dashboard_check(check_id=report["check_id"])
            result = self.finished()
        self.assertEqual(("complete", False), (result["status"], result["can_fix"]), result)
        self.assertEqual(1, fetch.call_count)
        self.assertEqual({"start_date": "2026-12-11", "end_date": "2026-12-11"}, fetch.call_args.args[1])
        self.assertEqual([], self.client.requests)
        self.assertEqual(report["manual"], result["manual"])

    def test_manual_backfill_token_hint_keeps_external_directory_dependencies(self):
        profiles = {key: self.manager.profiles[key] for key in
                    ("imf_gold_reserves", "sw_industry_rotation", "fund_money_income")}
        groups = history_backfill_tree(profiles, {"entries": [], "tree": []})
        needs = {leaf["dataset_id"]: leaf.get("needs_token", True) for group in groups for leaf in group["children"]}
        self.assertEqual({"imf_gold_reserves": False, "sw_industry_rotation": False, "fund_money_income": True}, needs)

    def test_staggered_empty_days_do_not_stall_coverage_scan(self):
        nav = self.manager.profiles["fund_nav"]
        self.manager.store.commit_partition(nav, "nav-complete", {"nav_date": "20261217", "market": "O"}, [
            {"ts_code": "000001.OF", "nav_date": "20261217", "ann_date": "20261217", "unit_nav": "1.10"},
            {"ts_code": "000002.OF", "nav_date": "20261217", "ann_date": "20261217", "unit_nav": "1.20"},
        ])
        self.manager.store.commit_partition(nav, "nav-partial", {"nav_date": "20261218", "market": "O"}, [
            {"ts_code": "000001.OF", "nav_date": "20261218", "ann_date": "20261218", "unit_nav": "1.11"},
            {"ts_code": "000003.OF", "nav_date": "20261218", "ann_date": "", "unit_nav": "9.99"},
        ])
        calls = {"n": 0}

        def cancelled():
            calls["n"] += 1
            return calls["n"] > 400

        seen = []
        gaps = dashboard_check.code_coverage_gaps(
            self.manager.store, {"fund_nav": nav}, date(2026, 11, 19), date(2026, 12, 18),
            Clock.now(), cancelled, progress=lambda dataset_id, index, total: seen.append(dataset_id))
        matched = [gap for gap in gaps if gap["dataset_id"] == "fund_nav" and gap["date"] == "2026-12-18"]
        self.assertEqual(seen, ["fund_nav"])
        self.assertEqual(len(matched), 1)
        self.assertIn("覆盖 2/3", matched[0]["reason"])
        self.assertIn("000002.OF", matched[0]["reason"])
