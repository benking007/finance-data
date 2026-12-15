"""One-click workbench repair. Temporary databases and offline sources only."""
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb import dashboard_repair as repair
from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.ops import JobManager
from financedb.storage import Store
from financedb.web import create_app

ORIGIN = "http://127.0.0.1:8765"
ENDPOINT = "/ops/jobs/dashboard-repair"
END = date(2026, 12, 14)
START = date(2026, 11, 27)
CHECK = "financedb.dashboard_repair_checks.verify_dashboard_repair"


class IndexClient:
    def __init__(self):
        self.close_price = 108
        self.requests = []

    def query(self, profile, params, *, cancelled):
        self.requests.append((profile["id"], params))
        day = params.get("start_date") or params.get("trade_date")
        return [{"ts_code": params["ts_code"], "trade_date": day, "close": self.close_price}]


class RepairPartitionsTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite:///:memory:")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.profiles = load_profiles()
        self.client = IndexClient()

    def test_sparse_repair_reads_missing_price_but_leaves_existing_history_and_holidays(self):
        step = repair.Step("index_global", START, END, ("SPX", "IXIC"))
        self.store.apply_business_rows(self.profiles["index_global"], [
            {"ts_code": "SPX", "trade_date": "20261127", "close": 99}])
        self.store.apply_business_rows(self.profiles["us_tradecal"], [
            {"cal_date": "20261130", "is_open": 0}])
        profiles, options = repair.prepare_step(self.store, self.profiles, step, 0, lambda: False)
        result = run_ingestion(self.store, profiles, [step.dataset], client=self.client, mode="history",
                               start=START, end=END, **options)
        self.assertEqual("complete", result["status"], result)
        requested = {(p["ts_code"], p["trade_date"]) for _, p in self.client.requests}
        self.assertIn(("IXIC", "20261127"), requested)
        self.assertNotIn(("SPX", "20261127"), requested)
        self.assertNotIn(("SPX", "20261130"), requested)
        self.assertNotIn(("IXIC", "20261128"), requested)
        self.assertEqual(len(requested), result["datasets"][0]["planned"])
        rows = list(self.store.scan_rows("index_global", ("ts_code", "close"), start=START, end=START))
        self.assertEqual({"SPX": 99, "IXIC": 108}, {r["ts_code"]: float(r["close"]) for r in rows})

    def test_repair_bypasses_ordinary_success_without_deleting_other_codes_then_resumes(self):
        step = repair.Step("index_daily", START, START, ("000001.SH",))
        base = dict(mode="history", client=self.client, start=START, end=START)
        run_ingestion(self.store, self.profiles, ["index_daily"],
                      dataset_codes={"index_daily": ["000001.SH", "000016.SH"]}, **base)
        self.client.close_price = 119
        self.client.requests.clear()
        for generation in (0, 0, 1):
            profiles, options = repair.prepare_step(self.store, self.profiles, step, generation, lambda: False)
            run_ingestion(self.store, profiles, ["index_daily"], **base, **options)
        self.assertEqual([p["ts_code"] for _, p in self.client.requests], ["000001.SH", "000001.SH"])
        rows = list(self.store.scan_rows("index_daily", ("ts_code", "close")))
        self.assertEqual({"000001.SH": 119, "000016.SH": 108}, {r["ts_code"]: float(r["close"]) for r in rows})
        self.assertEqual(2, self.store.row_count("index_daily"))
        self.assertNotIn("version", self.profiles["index_daily"]["request"])

    def test_basic_coverage_uses_source_dates_and_selects_gaps(self):
        self.store.apply_business_rows(self.profiles["daily_basic"], [
            {"trade_date": d, "ts_code": code, "pe_ttm": 11}
            for d in ("20261127", "2026-11-30") for code in ("A", "B")])
        self.store.apply_business_rows(self.profiles["trade_cal"], [
            {"exchange": "SSE", "cal_date": day, "is_open": 1}
            for day in ("20261127", "20261130", "20261201")])
        _, options = repair.prepare_step(self.store, self.profiles, repair.Step("daily_basic", START, END),
                                         0, lambda: False)
        self.assertEqual({(date(2026, 12, 1), None)}, options["history_selection"]["daily_basic"])

    def test_sparse_selector_not_available_to_incremental_tasks(self):
        with self.assertRaises(ValueError):
            run_ingestion(self.store, self.profiles, ["index_global"], client=self.client, mode="incremental",
                          history_selection={"index_global": set()})


class RepairJobTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.url = f"sqlite:///{root / 'business.sqlite3'}"
        self.accounts = str(root / "accounts.sqlite3")
        self.enterContext(patch.dict("os.environ", {"TUSHARE_TOKEN": ""}))
        self.enterContext(patch.object(JobManager, "_watch_schedule", return_value=None))
        self.calls = []
        self.client = IndexClient()

    def manager(self, runner=None):
        manager = JobManager(self.url, client_factory=lambda _: self.client, runner=runner)
        self.addCleanup(manager.close)
        manager.set_token("test-only-token")
        return manager

    def finish(self, manager):
        worker = manager._runs[repair.LANE].worker
        worker.join(15)
        self.assertFalse(worker.is_alive())
        return manager.state()["dashboard_repair"]

    def browser(self, manager):
        app = create_app(self.url, job_manager=manager, accounts_path=self.accounts)
        return self.enterContext(TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 49000),
                                            headers={"Origin": ORIGIN}))

    def test_admin_click_progress_duplicate_stop_resume_and_completion_survive_restart(self):
        ready = Event()
        release = Event()

        def runner(store, profiles, keys, *, progress, **kw):
            key = keys[-1]
            self.calls.append(key)
            progress(dict(event="dataset_started", dataset_id=key))
            progress(dict(event="partition_progress", dataset_id=key, planned=10, completed=4))
            if key == "us_tradecal" and not release.is_set():
                ready.set()
                release.wait(10)
            progress(dict(event="dataset_finished", dataset_id=key, status="complete"))
            return dict(status="complete")

        m = self.manager(runner)
        self.addCleanup(release.set)
        browser = self.browser(m)
        self.assertIn(browser.post(ENDPOINT).status_code, (401, 403))
        response = browser.post("/auth/register", json={"username": "repair-admin", "password": "repair-test-password"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(browser.post(ENDPOINT, headers={"Origin": "https://other.example"}).status_code, 403)
        self.assertEqual(browser.get("/ops/state").json()["dashboard_repair"]["status"], "idle")
        self.assertEqual(browser.post(ENDPOINT).status_code, 202)
        self.assertTrue(ready.wait(5))
        view = browser.get("/ops/state").json()["dashboard_repair"]
        self.assertEqual((view["completed"], view["status"]), (1, "running"))
        self.assertIn("4/10", view["current"])
        self.assertGreater(view["progress"], 0)
        self.assertEqual(browser.post(ENDPOINT).status_code, 409)
        self.assertEqual(browser.post("/ops/jobs/stop", params={"job_id": view["id"]}).status_code, 200)
        release.set()
        self.assertEqual(self.finish(m)["status"], "cancelled")
        self.assertIsNone(m.store.read_operation(repair.NOTICE))
        m.close()
        resumed = self.manager(runner)
        self.assertEqual(resumed.state()["dashboard_repair"]["completed"], 1)
        with patch(CHECK, return_value={"warnings": ["请核对黄金日期"]}):
            run = resumed.start_dashboard_repair()
            state = self.finish(resumed)
        self.assertEqual(view["end"], run["end"])
        self.assertEqual(self.calls.count("trade_cal"), 1)
        self.assertEqual(self.calls.count("us_tradecal"), 2)
        self.assertEqual((state["status"], state["progress"]), ("complete", 100))
        self.assertEqual(state["total"], state["completed"])
        self.assertEqual(state["issues"], ["请核对黄金日期"])
        self.assertNotIn("stock_basic", resumed.store.read_operation(repair.NOTICE)["datasets"])
        resumed.store.write_operation("job_history", [])
        resumed.close()
        final = self.manager(runner)
        self.assertEqual(final.state()["dashboard_repair"]["status"], "complete")
        with self.assertRaisesRegex(RuntimeError, "已完成"):
            final.start_dashboard_repair()

    def test_verification_failure_invalidates_inputs_and_dependents_not_unrelated_steps(self):
        def runner(store, profiles, keys, **kw):
            self.calls.extend(keys)
            return dict(status="complete")
        manager = self.manager(runner)
        with patch(CHECK, side_effect=[{"fx_daily": ["六项不齐"]}, {}]):
            manager.start_dashboard_repair()
            state = self.finish(manager)
            self.assertEqual("partial", state["status"])
            self.assertIn("六项不齐", state["issues"])
            notice = manager.store.read_operation(repair.NOTICE)
            self.assertNotIn("usd_index_daily", notice["datasets"])
            self.calls.clear()
            manager.start_dashboard_repair()
            self.assertEqual("complete", self.finish(manager)["status"])
            self.assertEqual(self.calls, ["fx_daily", "usd_index_daily"])
            self.assertEqual(notice["datasets"]["index_daily"],
                             manager.store.read_operation(repair.NOTICE)["datasets"]["index_daily"])

    def test_real_worker_uses_normal_gate_and_retries_only_missing_source(self):
        manager = self.manager()
        steps = (repair.Step("index_daily", START, START, ("000001.SH",)),)
        with patch.object(repair, "plan", return_value=steps), patch(CHECK, return_value={}):
            with patch.object(manager, "_hold_dataset", wraps=manager._hold_dataset) as gate:
                manager.start_dashboard_repair()
                self.assertEqual(self.finish(manager)["status"], "complete")
                self.assertEqual(gate.call_args.args[1], "index_daily")
        self.assertEqual(1, manager.store.row_count("index_daily"))
        self.assertEqual(1, len(self.client.requests))

    def test_failure_blocks_derived_step_and_keeps_partial_progress(self):
        def runner(store, profiles, keys, **kw):
            self.calls.extend(keys)
            return dict(status="failed" if "daily_basic" in keys else "complete")

        manager = self.manager(runner)
        with patch(CHECK, return_value={}):
            manager.start_dashboard_repair()
            result = self.finish(manager)
        self.assertEqual(result["status"], "partial")
        self.assertNotIn("index_ew_pe", self.calls)
        self.assertNotIn("industry_peer_valuation", self.calls)
        self.assertIn("cn_m", self.calls)
        self.assertTrue(any("每日指标" in issue for issue in result["issues"]))

    def test_saved_running_job_is_interrupted_and_fixed_end_survives(self):
        manager = self.manager(lambda *args, **kwargs: dict(status="complete"))
        saved = repair.initial(repair.plan(END), None)
        saved["done"] = ["trade_cal"]
        manager.store.write_operation(repair.OPERATION, {"id": "previous", "status": "running",
            "start": "2021-12-14", "end": END.isoformat(), "repair": saved})
        manager.close()
        second = self.manager(lambda *args, **kwargs: dict(status="complete"))
        self.assertEqual("interrupted", second.state()["dashboard_repair"]["status"])
        with patch(CHECK, return_value={}):
            job = second.start_dashboard_repair()
            self.assertEqual(job["end"], "2026-12-14")
            self.assertEqual(self.finish(second)["status"], "complete")

    def test_all_steps_with_real_ingestion_and_derived_tables(self):
        from dataclasses import replace
        from tests.test_dashboard_repair_checks import fixture, START as sample_start
        from financedb.storage import normalize_date

        # Use the real profiles and every step; shorten daily windows, but leave 61 monthly periods.
        sample = fixture()
        sample["stock_basic"] = [{"ts_code": row["ts_code"], "exchange": "SZSE", "list_status": "L"}
                                 for row in sample["index_member_all"]]
        sample["dc_index"] = [{"ts_code": "BK0001", "idx_type": "行业板块", "trade_date": "20261214"}]
        for row in sample["daily_basic"]:
            row.update(total_mv=100, pb=2)
        steps = tuple(replace(s, start=max(s.start, sample_start - timedelta(days=10)
                                          if s.dataset == "index_weight" else sample_start))
                      if s.dataset not in ("cn_m", "cn_pmi", "cn_cpi", "cn_ppi") else s
                      for s in repair.plan(END))
        class Source:
            def query(self, profile, params, *, cancelled):
                key = profile["id"]
                assert profile.get("provider") != "computed"
                for_field = profile.get("date_field")
                result = []
                for row in sample[key]:
                    stamp = normalize_date(row.get(for_field))
                    if "start_date" in params and not (normalize_date(params["start_date"]) <= stamp <=
                                                       normalize_date(params["end_date"])):
                        continue
                    if row.get("trade_date") and "trade_date" in params and stamp != normalize_date(params["trade_date"]):
                        continue
                    if "m" in params and row["month"] != params["m"]:
                        continue
                    if params.get("is_new") == "N":
                        continue
                    selectors = ("ts_code", "index_code", "exchange", "list_status", "content_type", "idx_type")
                    if all(name not in params or params[name] == row.get(name) for name in selectors):
                        result.append(row)
                return result

        m = self.manager()
        with patch.object(repair, "plan", return_value=steps), patch("financedb.official_sources.RoutingClient",
                                                                  return_value=Source()):
            m.start_dashboard_repair()
            m._runs[repair.LANE].worker.join(45)
            state = self.finish(m)
        self.assertEqual(state["status"], "complete", (state, m.state()["job"]["categories"]))
        self.assertEqual(state["total"], 22)
        self.assertEqual(m.store.row_count("cn_m"), 61)
        self.assertGreater(m.store.row_count("industry_peer_valuation"), 900)
        self.assertGreater(m.store.row_count("index_ew_pe"), 60)
        self.assertGreater(m.store.row_count("usd_index_daily"), 30)
