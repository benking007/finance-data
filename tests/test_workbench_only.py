from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from financedb.__main__ import main
from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.ops import LOCAL_ZONE, JobManager, history_backfill_tree
from financedb.storage import Store
from financedb.targets import TARGET_OPERATION, WORKBENCH_JOB, WorkbenchOnly, workbench_owner
from financedb.web import HistoryBackfillInput


COMPUTED = [
    "equity_tech_indicator", "metal_indicator_daily", "gold_factor_daily", "bullion_holding_change", "usd_index_daily",
    "eps_consensus", "industry_peer_valuation", "index_ew_pe", "a_turnover_concentration",
    "sw_industry_rotation", "fund_premium_daily",
]
SAVED_MYSQL = {"kind": "mysql", "encrypted_password": None,
               "mysql": {"host": "db.internal", "port": 3306, "database": "finance", "username": "finance", "tls": False}}


class NoUpstream:
    def query(self, *_args, **_kwargs):
        raise AssertionError("computed datasets must not call an upstream")


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with patch("sys.argv", ["financedb", *argv]), redirect_stdout(out), redirect_stderr(err):
        code = main()
    return code, out.getvalue(), err.getvalue()


class CliRefusesWorkbenchDatabaseTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.enterContext(patch.dict("os.environ", {"TUSHARE_TOKEN": ""}))

    def database(self, name, **operations):
        path = self.directory / f"{name}.sqlite3"
        store = Store(f"sqlite:///{path}")
        store.initialize()
        for key, value in operations.items():
            store.write_operation(key, value)
        store.close()
        return f"sqlite:///{path}", path

    def assert_untouched(self, url):
        store = Store(url)
        self.addCleanup(store.close)
        self.assertEqual(store.list_partitions(), [])
        self.assertEqual(store.row_count("equity_tech_indicator"), 0)

    def test_ingest_into_the_private_database_is_refused(self):
        url, _ = self.database("private-v2", **{TARGET_OPERATION: SAVED_MYSQL})
        self.assertIn("目标数据库设置", workbench_owner(url))
        code, out, err = run_cli("--database-url", url, "ingest", "history", "--dataset", "equity_tech_indicator")
        self.assertEqual(code, 1, out)
        self.assertIn("数据运营工作台", err)
        self.assertIn("/operations", err)
        self.assert_untouched(url)

    def test_every_write_command_is_refused_on_a_workbench_database(self):
        url, _ = self.database("business", job_history=[])
        source = self.directory / "fin-data.sqlite3"
        source.touch()
        fields = self.directory / "fields.json"
        fields.write_text('{"daily": ["ts_code"]}', encoding="utf-8")
        empty = f"sqlite:///{self.directory / 'copy.sqlite3'}"
        commands = [
            ["init"], ["demo"], ["ingest", "incremental", "--dataset", "metal_indicator_daily"],
            ["import-tick", str(source)], ["import-fin-data-history", "--source", str(source)],
            ["migrate", "--target-url", empty], ["build-release", "--target-url", empty, "--fields", str(fields)],
        ]
        for command in commands:
            with self.subTest(command=command[0]):
                code, _, err = run_cli("--database-url", url, *command)
                self.assertEqual(code, 1)
                self.assertIn("任务或计划记录", err)
        self.assertFalse((self.directory / "copy.sqlite3").exists())
        self.assert_untouched(url)

    def test_credentials_key_marks_the_workbench_database(self):
        url, path = self.database("private-v2")
        Path(f"{path}.credentials.key").touch()
        code, _, err = run_cli("--database-url", url, "init")
        self.assertEqual(code, 1)
        self.assertIn("凭据密钥", err)

    def test_migrate_into_a_workbench_database_is_refused(self):
        source, _ = self.database("dev")
        target, _ = self.database("business", schedule={"enabled": False})
        code, _, err = run_cli("--database-url", source, "migrate", "--target-url", target)
        self.assertEqual(code, 1)
        self.assertIn("数据运营工作台", err)

    def test_status_reads_a_workbench_database_without_writing(self):
        url, path = self.database("private-v2", **{TARGET_OPERATION: SAVED_MYSQL})
        before = path.stat().st_mtime_ns
        code, out, _ = run_cli("--database-url", url, "status")
        self.assertEqual(code, 0)
        self.assertIn("recent_partitions", out)
        self.assertEqual(path.stat().st_mtime_ns, before)

    def test_development_database_still_works(self):
        url = f"sqlite:///{self.directory / 'dev.sqlite3'}"
        self.assertIsNone(workbench_owner(url))
        self.assertEqual(run_cli("--database-url", url, "init")[0], 0)
        code, out, err = run_cli("--database-url", url, "ingest", "history", "--dataset", "bullion_holding_change",
                                 "--start", "2026-01-01", "--end", "2026-01-31")
        self.assertIn(code, {0, 2}, err)
        self.assertNotIn("工作台", err)
        self.assertIn("bullion_holding_change", out)


class RunIngestionRefusesWorkbenchDatabaseTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(f"sqlite:///{Path(directory.name, 'business.sqlite3')}")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.store.write_operation("job_history", [])
        self.profiles = load_profiles()

    def ingest(self):
        return run_ingestion(self.store, self.profiles, ["bullion_holding_change"], client=NoUpstream(), mode="history",
                             start="2026-01-01", end="2026-01-31", today="2026-02-01")

    def test_direct_call_outside_the_workbench_is_refused(self):
        with self.assertRaisesRegex(WorkbenchOnly, "数据运营工作台"):
            self.ingest()
        self.assertEqual(self.store.list_partitions(), [])

    def test_workbench_jobs_may_write(self):
        token = WORKBENCH_JOB.set(True)
        try:
            result = self.ingest()
        finally:
            WORKBENCH_JOB.reset(token)
        self.assertEqual(result["datasets"][0]["status"], "complete", result)


class ComputedGroupBackfillTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.url = f"sqlite:///{Path(directory.name, 'finance.sqlite3')}"
        self.calls = []
        self.enterContext(patch.dict("os.environ", {"TUSHARE_TOKEN": ""}))

    def runner(self, store, profiles, datasets, *, mode, progress, cancelled, start, end, **kwargs):
        self.calls.append((list(datasets), mode, start, end))
        for dataset_id in datasets:
            progress({"event": "dataset_started", "dataset_id": dataset_id})
            progress({"event": "dataset_finished", "dataset_id": dataset_id, "status": "complete"})
        return {"status": "complete"}

    def test_tree_marks_the_computed_group(self):
        profiles = load_profiles()
        node = next(item for item in history_backfill_tree(profiles, {"entries": [], "tree": []})
                    if item["title"] == "派生指标")
        self.assertEqual(node["group"], "computed")
        self.assertEqual(sorted(child["dataset_id"] for child in node["children"]), sorted(COMPUTED))

    def test_group_backfill_runs_all_computed_tables_in_one_job(self):
        manager = JobManager(self.url, client_factory=lambda _: object(), runner=self.runner)
        self.addCleanup(manager.close)
        yesterday = (datetime.now(LOCAL_ZONE).date() - timedelta(days=1)).isoformat()
        job = manager.start_history_backfill(**HistoryBackfillInput(group="computed", start="2026-01-01",
                                                                    end=yesterday).model_dump())
        self.assertEqual(job["group"], "computed")
        self.assertEqual(job["title"], "派生指标")
        self.assertEqual(sorted(job["group_datasets"]), sorted(COMPUTED))
        self.assertNotIn("dataset_id", job)
        deadline = monotonic() + 5
        while monotonic() < deadline:
            backfill = manager.state()["history_backfill"]
            if backfill and backfill["status"] == "complete":
                break
            sleep(0.02)
        self.assertEqual(backfill["status"], "complete", backfill)
        self.assertEqual(sorted(item["dataset_id"] for item in backfill["datasets"]), sorted(COMPUTED))
        (datasets, mode, start, end), = self.calls
        self.assertEqual((sorted(datasets), mode, start.isoformat(), end.isoformat()),
                         (sorted(COMPUTED), "history", "2026-01-01", yesterday))

    def test_group_backfill_validates_input(self):
        manager = JobManager(self.url, client_factory=lambda _: object(), runner=self.runner)
        self.addCleanup(manager.close)
        with self.assertRaisesRegex(ValueError, "分组"):
            manager.start_history_backfill(group="official", start="2026-01-01", end="2026-01-02")
        with self.assertRaisesRegex(ValueError, "只选择"):
            manager.start_history_backfill(dataset_id="daily", group="computed", start="2026-01-01", end="2026-01-02")
        with self.assertRaisesRegex(ValueError, "历史起点"):
            manager.start_history_backfill(group="computed", start="2000-01-01", end="2000-01-02")
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
