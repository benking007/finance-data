from datetime import datetime
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb.catalog import load_profiles
from financedb.ops import (
    FAST_INCREMENTAL, LOCAL_ZONE, SLOW_INCREMENTAL, JobManager, _CollectionRun, table_run_state,
)
from financedb.web import create_app


ORIGIN = "http://127.0.0.1:8765"
TOKEN = "fixture-filter-token"
TABLES = ("daily", "weekly", "monthly", "adj_factor")
STATIC = Path(__file__).resolve().parents[1] / "financedb" / "static"


class ScriptedRunner:
    """Finish each table with a scripted status; tables in ``hold`` wait until released."""

    def __init__(self, results=None):
        self.results = results or {}
        self.hold = set()
        self.entered = {}
        self.release = Event()
        self.calls = []

    def __call__(self, store, profiles, datasets, *, progress, cancelled, **kwargs):
        self.calls.append(list(datasets))
        status = "complete"
        for dataset in datasets:
            progress({"event": "dataset_started", "dataset_id": dataset})
            self.entered.setdefault(dataset, Event()).set()
            if dataset in self.hold:
                while not cancelled() and not self.release.wait(0.02):
                    pass
            result = "cancelled" if cancelled() else self.results.get(dataset, "complete")
            if result != "complete":
                status = "partial" if status == "complete" else status
            progress({"event": "dataset_finished", "dataset_id": dataset, "status": result})
        return {"status": "cancelled" if cancelled() else status}

    def started(self, dataset, timeout=3):
        until = monotonic() + timeout
        while monotonic() < until:
            if dataset in self.entered and self.entered[dataset].wait(0.02):
                return True
        return False


class TableFilterTestCase(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.directory = Path(directory)
        registry = load_profiles()
        request = {"strategy": "date", "date_param": "trade_date"}
        self.profiles = {key: registry[key] | {"request": request} for key in TABLES}
        self.profiles["factor_list"] = registry["factor_list"]
        self.enterContext(patch.dict(os.environ, {"TUSHARE_TOKEN": ""}))
        self.enterContext(patch("financedb.ops.load_profiles", return_value=self.profiles))
        self.enterContext(patch.object(JobManager, "_watch_schedule", return_value=None))

    def manager(self, runner, name="filter", **environment):
        with patch.dict(os.environ, environment):
            manager = JobManager(f"sqlite:///{self.directory / (name + '.sqlite3')}",
                                 client_factory=lambda _: object(), runner=runner)
        self.addCleanup(manager.close)
        if isinstance(runner, ScriptedRunner):
            self.addCleanup(runner.release.set)
        manager.set_token(TOKEN)
        return manager

    def until(self, read, predicate, timeout=5):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            value = read()
            if predicate(value):
                return value
            sleep(0.02)
        self.fail(f"Expected state was not reached: {read()}")

    @staticmethod
    def states(manager):
        return {row["dataset_id"]: row["run_state"] for row in manager.state()["table_schedules"]}

    def idle(self, manager):
        return self.until(manager.state, lambda value: not value["active_jobs"])


class RunStateTest(TableFilterTestCase):
    def test_statuses_fall_into_the_seven_filter_buckets(self):
        expected = {
            None: "never", "": "never", "complete": "success", "empty": "success", "skipped": "success",
            "partial": "partial", "failed": "failed", "blocked": "failed", "unsupported": "failed",
            "cancelled": "stopped", "interrupted": "stopped", "running": "running", "stopping": "running",
            "queued": "queued", "starting": "queued", "something-new": "failed",
        }
        for status, state in expected.items():
            with self.subTest(status=status):
                self.assertEqual(table_run_state(status), state)

    def test_rows_report_the_latest_run_of_each_table(self):
        runner = ScriptedRunner({"weekly": "failed", "monthly": "partial"})
        manager = self.manager(runner, FINANCEDB_MAX_CONCURRENT_JOBS="1")
        self.assertEqual(set(self.states(manager).values()), {"never"})
        for key in ("daily", "weekly", "monthly"):
            manager.start_table_job(dataset_id=key)
            self.idle(manager)
        runner.hold = {"adj_factor"}
        stopped = manager.start_table_job(dataset_id="adj_factor")
        self.assertTrue(runner.started("adj_factor"))
        manager.stop_job(expected_job_id=stopped["id"])
        self.idle(manager)
        self.assertEqual(self.states(manager), {"daily": "success", "weekly": "failed", "monthly": "partial",
                                                "adj_factor": "stopped", "factor_list": "never"})

        runner.release.clear()
        runner.entered.clear()
        runner.hold = {"daily"}
        manager.start_table_job(dataset_id="daily")
        self.assertTrue(runner.started("daily"))
        manager.start_table_job(dataset_id="weekly")
        states = self.until(lambda: self.states(manager), lambda value: value["weekly"] == "queued")
        self.assertEqual(states["daily"], "running")
        runner.release.set()
        self.idle(manager)
        self.assertEqual(self.states(manager)["weekly"], "failed")

    def test_waiting_for_token_keeps_the_previous_state(self):
        manager = self.manager(ScriptedRunner({"daily": "failed"}))
        manager.start_table_job(dataset_id="daily")
        self.idle(manager)
        manager.set_table_schedule(dataset_id="daily", enabled=True)
        manager._token = None
        with patch.object(manager, "_table_due", return_value=(datetime.now(LOCAL_ZONE), None)):
            row = next(row for row in manager.state()["table_schedules"] if row["dataset_id"] == "daily")
        self.assertEqual((row["last_status"], row["run_state"]), ("waiting_token", "failed"))


class BatchJobTest(TableFilterTestCase):
    def test_batch_is_one_manual_job_per_lane(self):
        runner = ScriptedRunner()
        manager = self.manager(runner)
        result = manager.start_table_jobs(dataset_ids=["daily", "weekly", "factor_list", "daily"])
        self.assertEqual(result["skipped"], [])
        self.assertEqual(sorted(result["started"]), ["daily", "factor_list", "weekly"])
        lanes = {job["lane"]: job for job in result["jobs"]}
        self.assertEqual(set(lanes), {SLOW_INCREMENTAL, FAST_INCREMENTAL})
        self.assertEqual(lanes[SLOW_INCREMENTAL]["table_targets"], {"daily": None, "weekly": None})
        self.assertEqual({job["trigger"] for job in result["jobs"]}, {"table_manual"})
        final = self.idle(manager)
        self.assertEqual({job["status"] for job in final["history"]}, {"complete"})
        self.assertEqual(sorted(runner.calls), [["daily", "weekly"], ["factor_list"]])
        rows = {row["dataset_id"]: row for row in final["table_schedules"]}
        self.assertEqual({key: rows[key]["last_trigger"] for key in result["started"]},
                         dict.fromkeys(result["started"], "table_manual"))
        self.assertEqual(rows["daily"]["attempts"], 0)

    def test_batch_waits_for_a_job_slot(self):
        runner = ScriptedRunner()
        runner.hold = {"monthly"}
        manager = self.manager(runner, FINANCEDB_MAX_CONCURRENT_JOBS="1")
        manager.start_table_job(dataset_id="monthly")
        self.assertTrue(runner.started("monthly"))
        batch = manager.start_table_jobs(dataset_ids=["daily", "weekly"])
        job_id, = (job["id"] for job in batch["jobs"])
        state = self.until(manager.state, lambda value: value["job_slots"]["queued"] == 1)
        self.assertEqual(next(job for job in state["active_jobs"] if job["id"] == job_id)["status"], "queued")
        self.assertFalse(runner.started("daily", timeout=0.3))
        runner.release.set()
        self.assertTrue(runner.started("daily"))
        self.idle(manager)
        self.assertEqual(runner.calls, [["monthly"], ["daily", "weekly"]])

    def test_tables_already_running_are_skipped(self):
        runner = ScriptedRunner()
        runner.hold = {"daily"}
        manager = self.manager(runner)
        manager.start_table_job(dataset_id="daily")
        self.assertTrue(runner.started("daily"))
        result = manager.start_table_jobs(dataset_ids=["daily", "weekly"])
        self.assertEqual(result["started"], ["weekly"])
        self.assertEqual(result["skipped"], [{"dataset_id": "daily", "reason": "该表已在运行或排队"}])
        with self.assertRaisesRegex(RuntimeError, "都已在运行或排队"):
            manager.start_table_jobs(dataset_ids=["daily"])
        runner.release.set()
        self.idle(manager)

    def test_busy_fast_lane_is_reported_and_slow_tables_still_start(self):
        runner = ScriptedRunner()
        runner.hold = {"factor_list"}
        manager = self.manager(runner)
        manager.start_table_job(dataset_id="factor_list")
        self.assertTrue(runner.started("factor_list"))
        result = manager.start_table_jobs(dataset_ids=["factor_list", "daily"])
        self.assertEqual(result["started"], ["daily"])
        self.assertEqual(result["skipped"][0]["dataset_id"], "factor_list")
        runner.release.set()
        self.idle(manager)

    def test_invalid_requests_are_rejected(self):
        manager = self.manager(ScriptedRunner())
        with self.assertRaisesRegex(ValueError, "至少选择"):
            manager.start_table_jobs(dataset_ids=[])
        with self.assertRaisesRegex(ValueError, "no_such_table"):
            manager.start_table_jobs(dataset_ids=["daily", "no_such_table"])
        manager._token = None
        with self.assertRaisesRegex(ValueError, "Token"):
            manager.start_table_jobs(dataset_ids=["daily"])
        self.assertFalse(manager.state()["active_jobs"])


class BatchTableLockTest(TableFilterTestCase):
    """The batch goes through run_ingestion's dataset gate, so #42's same-table rule still applies."""

    def test_table_held_by_a_backfill_is_blocked_inside_the_batch(self):
        decisions = {}

        def gated(store, profiles, datasets, *, progress, dataset_gate, cancelled, **kwargs):
            for dataset in datasets:
                with dataset_gate(dataset, cancelled) as decision:
                    decisions[dataset] = decision
                    status = decision[0] if decision else "complete"
                progress({"event": "dataset_finished", "dataset_id": dataset, "status": status})
            return {"status": "partial"}

        self.enterContext(patch("financedb.ops.run_ingestion", gated))
        manager = self.manager(None)
        backfill = _CollectionRun(
            {"id": "fixture-backfill", "mode": "history", "lane": "backfill", "status": "running",
             "trigger": "history_backfill", "is_full": False, "category": None, "dataset_id": "daily"},
            {"daily": {"dataset_id": "daily", "dependency": False, "status": "running", "category": "股票数据"}})
        with manager._hold_dataset(backfill, "daily", lambda: False) as held:
            self.assertIsNone(held)
            manager.start_table_jobs(dataset_ids=["daily", "weekly"])
            self.idle(manager)
        self.assertEqual(decisions["daily"][0], "blocked")
        self.assertIsNone(decisions["weekly"])
        self.assertEqual(self.states(manager)["daily"], "failed")


class BatchHttpTest(TableFilterTestCase):
    def test_batch_endpoint_needs_a_same_origin_admin(self):
        runner = ScriptedRunner({"weekly": "failed"})
        manager = self.manager(runner)
        app = create_app(f"sqlite:///{self.directory / 'filter.sqlite3'}", job_manager=manager,
                         accounts_path=self.directory / "accounts.sqlite3")
        path = "/ops/table-jobs/batch"
        with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}, client=("127.0.0.1", 49000)) as browser:
            self.assertEqual(browser.post(path, json={"dataset_ids": ["daily"]}).status_code, 401)
            registered = browser.post("/auth/register", json={"username": "filter-admin", "password": "fixture-admin-pass"})
            self.assertEqual(registered.status_code, 200, registered.text)
            foreign = browser.post(path, json={"dataset_ids": ["daily"]}, headers={"Origin": "https://example.net"})
            self.assertEqual(foreign.status_code, 403)
            self.assertEqual(browser.post(path, json={"dataset_ids": []}).status_code, 422)
            self.assertEqual(browser.post(path, json={"dataset_ids": ["no_such_table"]}).status_code, 422)
            self.assertFalse(runner.calls)

            started = browser.post(path, json={"dataset_ids": ["daily", "weekly"]})
            self.assertEqual(started.status_code, 202, started.text)
            body = started.json()
            self.assertEqual(body["batch"]["started"], ["daily", "weekly"])
            self.assertEqual(len(body["batch"]["job_ids"]), 1)
            self.assertIn("table_schedules", body)
            self.idle(manager)
            rows = {row["dataset_id"]: row["run_state"] for row in browser.get("/ops/state").json()["table_schedules"]}
            self.assertEqual((rows["daily"], rows["weekly"], rows["monthly"]), ("success", "failed", "never"))

            runner.hold = {"monthly"}
            browser.post(path, json={"dataset_ids": ["monthly"]})
            self.assertTrue(runner.started("monthly"))
            conflict = browser.post(path, json={"dataset_ids": ["monthly"]})
            self.assertEqual(conflict.status_code, 409)
            runner.release.set()
            self.idle(manager)

    def test_operations_page_ships_the_filter_controls(self):
        app = create_app(f"sqlite:///{self.directory / 'page.sqlite3'}", job_manager=self.manager(ScriptedRunner()),
                         accounts_path=self.directory / "accounts.sqlite3")
        with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}, client=("127.0.0.1", 49000)) as browser:
            browser.post("/auth/register", json={"username": "filter-admin", "password": "fixture-admin-pass"})
            page = browser.get("/operations?tables_status=failed").text
            script = browser.get("/assets/table-schedule-filter.js")
            app_script = browser.get("/assets/app.js").text
        self.assertEqual(script.status_code, 200)
        for marker in ('id="table-schedule-states"', 'id="table-schedule-run-all"', 'id="table-schedule-confirm"',
                       '<script src="/assets/table-schedule-filter.js" defer></script>'):
            self.assertIn(marker, page)
        self.assertLess(page.index("table-schedule-filter.js"), page.index("/assets/app.js"))
        for marker in ('"/ops/table-jobs/batch"', "showModal()", "history.replaceState", "tableScheduleFilter.apply"):
            self.assertIn(marker, app_script)
        self.assertNotIn("tushare", script.text.lower())


NODE = shutil.which("node")
FILTER_SCRIPT = r"""
const assert = require("node:assert/strict");
const filter = require(process.argv[1]);
const rows = [
  {dataset_id: "daily", title: "日线行情", category: "股票数据", kind: "daily", run_state: "success"},
  {dataset_id: "weekly", title: "周线行情", category: "股票数据", kind: "daily", run_state: "failed"},
  {dataset_id: "monthly", title: "月线行情", category: "股票数据", kind: "history", run_state: "stopped",
   active_job_id: null},
  {dataset_id: "fund_nav", title: "基金净值", category: "基金数据", kind: "daily", run_state: "failed",
   active_job_id: "job-1"},
  {dataset_id: "fx_daily", title: "外汇日线", category: "外汇数据", kind: "daily", run_state: "partial",
   start_blocked: true},
  {dataset_id: "hk_basic", title: "港股列表", category: "港股数据", kind: "current"},
];
const all = {category: "", kind: "", search: "", states: []};

assert.deepEqual(filter.states.map((state) => state.id),
  ["success", "partial", "failed", "stopped", "running", "queued", "never"]);
assert.equal(filter.stateOf(rows[5]), "never");
assert.equal(filter.stateOf({run_state: "mystery"}), "never");

let result = filter.apply(rows, all);
assert.equal(result.visible.length, 6);
assert.deepEqual(result.counts, {success: 1, partial: 1, failed: 2, stopped: 1, running: 0, queued: 0, never: 1});

result = filter.apply(rows, {...all, category: "股票数据", states: ["failed"]});
assert.deepEqual(result.visible.map((row) => row.dataset_id), ["weekly"]);
assert.equal(result.base.length, 3);
assert.deepEqual(result.counts, {success: 1, partial: 0, failed: 1, stopped: 1, running: 0, queued: 0, never: 0});

result = filter.apply(rows, {...all, search: "WEEK", states: ["failed", "stopped"]});
assert.deepEqual(result.visible.map((row) => row.dataset_id), ["weekly"]);
result = filter.apply(rows, {...all, kind: "history", states: ["failed", "stopped"]});
assert.deepEqual(result.visible.map((row) => row.dataset_id), ["monthly"]);
result = filter.apply(rows, {...all, states: ["failed", "stopped", "partial"]});
assert.deepEqual(filter.runnable(result.visible).map((row) => row.dataset_id), ["weekly", "monthly"]);

let chosen = filter.toggle(all, "stopped");
chosen = filter.toggle(chosen, "failed");
assert.deepEqual(chosen.states, ["failed", "stopped"]);
assert.deepEqual(filter.toggle(chosen, "failed").states, ["stopped"]);
assert.deepEqual(filter.toggle(chosen, null).states, []);

const saved = {category: "股票数据", kind: "daily", search: "日线", states: ["failed", "stopped"]};
const query = filter.serialize(saved, "?keep=1&tables_status=success");
assert.ok(query.startsWith("?keep=1&"));
assert.deepEqual(filter.parse(query), saved);
assert.deepEqual(filter.parse(filter.serialize({...all, category: ""})), {...all, category: ""});
assert.deepEqual(filter.parse(""), {category: null, kind: "", search: "", states: []});
assert.deepEqual(filter.parse("?tables_status=failed,bogus,never&tables_kind=weird"),
  {category: null, kind: "", search: "", states: ["failed", "never"]});
assert.equal(filter.serialize({...all, category: null}), "");
process.stdout.write("ok");
"""


@unittest.skipUnless(NODE, "node is not installed")
class FilterScriptTest(unittest.TestCase):
    def test_filter_counts_combination_and_url_round_trip(self):
        result = subprocess.run([NODE, "-e", FILTER_SCRIPT, str(STATIC / "table-schedule-filter.js")],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual((result.returncode, result.stdout), (0, "ok"), result.stderr)


if __name__ == "__main__":
    unittest.main()
