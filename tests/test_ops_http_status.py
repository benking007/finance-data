"""HTTP contracts for the operations page. All accounts and stores are temporary."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from financedb.storage import Store
from financedb.web import create_app


ORIGIN = "http://127.0.0.1:8765"
MINIMAL = {"Prefer": "return=minimal"}


class OperationsHttpTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.jobs = Mock()
        self.jobs.state.return_value = {"ops_target_id": "local", "history": [], "database": [], "has_token": True}
        self.jobs.progress.return_value = {"ops_target_id": "local", "active_jobs": [{"id": "running"}]}

    def browser(self, *, demo=False):
        name = "demo.sqlite3" if demo else "private.sqlite3"
        app = create_app(f"sqlite:///{self.root / name}", job_manager=self.jobs,
                         accounts_path=str(self.root / "accounts.sqlite3"))
        return self.enterContext(TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 49000),
                                            headers={"Origin": ORIGIN}))

    def register(self, browser, username="ops-admin"):
        result = browser.post("/auth/register", json={"username": username, "password": "ops-test-password"})
        self.assertEqual(result.status_code, 200, result.text)

    def test_progress_is_admin_only_and_never_builds_full_state(self):
        browser = self.browser()
        self.assertEqual(browser.get("/ops/progress").status_code, 401)
        self.register(browser)
        progress = browser.get("/ops/progress")
        self.assertEqual(progress.status_code, 200)
        self.assertEqual(progress.headers["cache-control"], "no-store")
        self.assertEqual(progress.json(), self.jobs.progress.return_value)
        self.jobs.state.assert_not_called()
        state = browser.get("/ops/state")
        self.assertEqual(state.headers["cache-control"], "no-store")
        self.assertIn("catalog_coverage", state.json())
        self.assertEqual(state.json()["ops_target_id"], progress.json()["ops_target_id"])
        self.register(browser, "ops-reader")
        self.assertEqual(browser.get("/ops/progress").status_code, 403)
        self.assertEqual(browser.post("/ops/jobs/dashboard-check", headers=MINIMAL).status_code, 403)
        self.jobs.progress.assert_called_once_with()
        self.jobs.start_dashboard_check.assert_not_called()

    def test_minimal_starts_return_only_the_accepted_job_without_reading_state(self):
        browser = self.browser()
        self.register(browser)
        table = {"dataset_id": "daily"}
        backfill = {**table, "start": "2026-12-01", "end": "2026-12-02"}
        fix = {"check_id": "a" * 32}
        category = {"category": "股票数据"}
        for path, method, body, expected in (
            ("/ops/realtime/refresh", "refresh_realtime", None, {}),
            ("/ops/data-audits", "start_data_audit", category, category),
            ("/ops/jobs", "start_job", {"mode": "history"},
             {"mode": "history", "datasets": None, "start": None, "end": None}),
            ("/ops/jobs/history-backfill", "start_history_backfill", backfill, {**backfill, "group": None, "codes": None}),
            ("/ops/jobs/dashboard-repair", "start_dashboard_repair", None, {}),
            ("/ops/jobs/dashboard-check", "start_dashboard_check", None, {}),
            ("/ops/jobs/dashboard-fix", "start_dashboard_check", fix, fix),
            ("/ops/jobs/table-refresh", "start_table_refresh", table, table),
            ("/ops/category-jobs", "start_category_job", category, category),
            ("/ops/table-jobs", "start_table_job", table, table),
        ):
            with self.subTest(path=path):
                launch = getattr(self.jobs, method)
                launch.reset_mock()
                launch.return_value = {"id": "submitted", "message": "internal job details"}
                result = browser.post(path, json=body, headers=MINIMAL)
                self.assertEqual(result.status_code, 202, result.text)
                self.assertEqual(result.json(), {"accepted": True, "job_id": "submitted"})
                launch.assert_called_once_with(**expected)
        self.jobs.start_data_repair.return_value = {"id": "audit-id"}
        repair = browser.post("/ops/data-audits/audit-id/repair", headers=MINIMAL)
        self.assertEqual(repair.json(), {"accepted": True, "job_id": "audit-id"})
        self.jobs.start_data_repair.assert_called_once_with("audit-id")
        self.jobs.start_code_migration.return_value = [{"id": "other"}, {"id": "m", "run": {"id": "run"}}]
        migration = browser.post("/ops/code-migrations/m/start", json={"preview_id": "p"}, headers=MINIMAL)
        self.assertEqual(migration.json(), {"accepted": True, "job_id": "run"})
        self.jobs.start_code_migration.assert_called_once_with(migration="m", preview_id="p")
        self.jobs.state.assert_not_called()
        self.jobs.progress.assert_not_called()

    def test_batch_returns_all_ids_and_skips_with_or_without_the_full_state(self):
        browser = self.browser()
        self.register(browser)
        path = "/ops/table-jobs/batch"
        data = {"dataset_ids": ["daily", "us_daily", "trade_cal"]}
        skipped = [{"dataset_id": "trade_cal", "reason": "busy"}]
        self.jobs.start_table_jobs.return_value = {"jobs": [{"id": "one"}, {"id": "two"}],
                                                   "started": ["daily", "us_daily"], "skipped": skipped}
        batch = {"job_ids": ["one", "two"], "started": ["daily", "us_daily"], "skipped": skipped}
        result = browser.post(path, json=data, headers={"Prefer": "respond-async, return=minimal"})
        self.assertEqual(result.status_code, 202)
        self.assertEqual(result.json(), {"accepted": True, "job_id": "one", "batch": batch})
        self.jobs.state.assert_not_called()
        result = browser.post(path, json=data)
        self.assertEqual(result.status_code, 202)
        self.assertEqual(result.json()["batch"], batch)
        self.assertIn("history", result.json())
        self.assertNotIn("accepted", result.json())
        self.jobs.state.assert_called_once_with()

    def test_launch_errors_stop_and_legacy_responses_keep_their_contracts(self):
        browser = self.browser()
        self.register(browser)
        path = "/ops/jobs/dashboard-check"
        invalid = browser.post(path, headers={**MINIMAL, "Origin": "https://other.example"})
        self.assertEqual(invalid.status_code, 403)
        self.jobs.start_dashboard_check.assert_not_called()
        self.jobs.start_dashboard_check.side_effect = [ValueError("invalid"), RuntimeError("busy"), {"id": "one"}]
        self.assertEqual(browser.post(path, headers=MINIMAL).status_code, 422)
        self.assertEqual(browser.post(path, headers=MINIMAL).status_code, 409)
        self.jobs.state.assert_not_called()
        result = browser.post(path)
        self.assertEqual(result.status_code, 202)
        self.assertIn("catalog_coverage", result.json())
        stopped = browser.post("/ops/jobs/stop?job_id=one", headers=MINIMAL)
        self.assertEqual(stopped.status_code, 200)
        self.assertEqual(stopped.json(), result.json())
        self.jobs.stop_job.assert_called_once_with(expected_job_id="one")

    def test_demo_uses_only_coverage_counts_for_full_state_and_keeps_progress_read_only(self):
        browser = self.browser(demo=True)
        self.register(browser)
        row = {"dataset_id": "daily", "row_count": 5}
        with patch.object(Store, "list_stats", side_effect=AssertionError("partition scan")), \
                patch.object(Store, "dataset_count_summaries", return_value={"daily": row}) as counts:
            progress = browser.get("/ops/progress").json()
            self.assertEqual(progress["active_jobs"], [])
            counts.assert_not_called()
            state = browser.get("/ops/state").json()
            self.assertEqual(state["ops_target_id"], progress["ops_target_id"])
            self.assertTrue(state["target"]["read_only"])
            self.assertEqual(state["database"], [row])
            counts.assert_called_once_with()
        self.assertEqual(browser.post("/ops/jobs/dashboard-repair", headers=MINIMAL).status_code, 403)

    def test_slow_poll_logs_only_timings_and_limits_warnings_per_endpoint(self):
        browser = self.browser()
        self.register(browser)
        with patch("financedb.web.time") as clock:
            for path, start, duration in (("state", 0, 1), ("state", 2, 3), ("state", 6, 3),
                                          ("progress", 10, 3), ("state", 70, 3)):
                clock.perf_counter.side_effect = [start, start + .1, start + .2, start + .8, start + duration]
                result = browser.get(f"/ops/{path}?private=do-not-log")
                self.assertEqual(result.status_code, 200)
        emit = self.jobs.ops_log.emit
        self.assertEqual(emit.call_count, 3)
        self.assertEqual([call.kwargs["detail"]["path"] for call in emit.call_args_list],
                         ["/ops/state", "/ops/progress", "/ops/state"])
        self.assertNotIn("do-not-log", repr(emit.call_args_list))
        self.assertEqual(emit.call_args.kwargs["kind"], "system")
        self.assertEqual(emit.call_args.kwargs["target_id"], "local")
        self.assertEqual(emit.call_args.kwargs["duration_ms"], 3000)
        self.assertEqual(emit.call_args.kwargs["detail"], {"path": "/ops/state", "dispatch_ms": 100,
                         "auth_ms": 100, "snapshot_ms": 600, "encode_dispatch_ms": 2200})

    def test_monitoring_failure_does_not_fail_the_poll(self):
        browser = self.browser()
        self.register(browser)
        self.jobs.ops_log.emit.side_effect = RuntimeError("offline")
        with patch("financedb.web.time") as clock, self.assertLogs("uvicorn.error.financedb_api", level="WARNING"):
            clock.perf_counter.side_effect = [0, .1, .2, .8, 3]
            result = browser.get("/ops/progress")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), self.jobs.progress.return_value)
