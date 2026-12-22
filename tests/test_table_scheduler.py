from datetime import datetime
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.ops import CATEGORY_OPERATION, DEFAULT_SCHEDULE, LOCAL_ZONE, JobManager
from financedb.storage import Store
from financedb.web import create_app


ORIGIN = "http://127.0.0.1:8765"
TOKEN = "fixture-scheduling-token"


class Clock(datetime):
    current = datetime(2026, 12, 3, 15, tzinfo=LOCAL_ZONE)

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


class TableSchedulerTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.url = f"sqlite:///{directory}/schedule.sqlite3"
        self.accounts_path = f"{directory}/accounts.sqlite3"
        all_profiles = load_profiles()
        self.profiles = {key: all_profiles[key] for key in ("daily", "ths_hot", "weekly", "index_basic")}
        Clock.current = datetime(2026, 12, 3, 15, tzinfo=LOCAL_ZONE)
        self.enterContext(patch("financedb.ops.datetime", Clock))
        self.enterContext(patch("financedb.ops.timestamp", side_effect=lambda: Clock.now(LOCAL_ZONE).isoformat()))
        self.enterContext(patch("financedb.ops.load_profiles", return_value=self.profiles))
        self.enterContext(patch.object(JobManager, "_watch_schedule", return_value=None))
        self.enterContext(patch.dict("os.environ", {"TUSHARE_TOKEN": ""}))

    def manager(self, runner):
        manager = JobManager(self.url, client_factory=lambda _: object(), runner=runner)
        self.addCleanup(manager.close)
        return manager

    @staticmethod
    def finish(datasets, kwargs, status="complete"):
        for key in datasets:
            kwargs["progress"]({"event": "dataset_finished", "dataset_id": key, "status": status})
        return {"status": status}

    @staticmethod
    def row(manager, dataset):
        return next(row for row in manager.state()["table_schedules"] if row["dataset_id"] == dataset)

    def wait_for_table(self, manager, name, status):
        until = monotonic() + 5
        while monotonic() < until:
            row = self.row(manager, name)
            if row.get("last_status") == status and not row.get("active_job_id"):
                return row
            sleep(0.02)
        self.fail(str(self.row(manager, name)))

    def test_speech_schedule_persists_slots_and_keeps_manual_runs_complete(self):
        key = "fed_official_speeches"
        self.profiles[key] = load_profiles()[key]
        calls = []

        def runner(store, profiles, datasets, **options):
            calls.append(bool(profiles[key].get("_rss_only")))
            return self.finish(datasets, options)

        manager = self.manager(runner)
        manager.set_token(TOKEN)
        manager.set_table_schedule(dataset_id=key, enabled=True, time="00:03")
        for minute in (3, 18):
            Clock.current = Clock.current.replace(minute=minute)
            manager._check_schedule()
            row = self.wait_for_table(manager, key, "complete")
            self.assertEqual(row["last_target"], f"2026-12-03T15:{minute:02d}")
            manager._check_schedule()
        manager.start_table_job(dataset_id=key)
        self.wait_for_table(manager, key, "complete")
        self.assertEqual(calls, [False, True, False])
        self.assertNotIn("_rss_only", manager.profiles[key])

    def test_independent_times_run_without_waiting_for_another_stock_table(self):
        entered, release, hot = Event(), Event(), Event()
        self.addCleanup(release.set)
        runs = []

        def runner(store, profiles, datasets, **options):
            runs.append(datasets)
            if datasets == ["daily"]:
                entered.set()
                release.wait(5)
            if "ths_hot" in datasets:
                hot.set()
            return self.finish(datasets, options)

        manager = self.manager(runner)
        manager.set_token(TOKEN)
        for key in ("daily", "ths_hot", "weekly"):
            manager.set_table_schedule(dataset_id=key, enabled=True)
        self.assertEqual(self.row(manager, "weekly")["cadence"], "weekly")

        Clock.current = Clock.current.replace(hour=16, minute=15)
        manager._check_schedule()
        self.assertTrue(entered.wait(3))
        self.assertEqual(runs, [["daily"]])

        Clock.current = Clock.current.replace(hour=22, minute=40)
        manager._check_schedule()
        self.assertTrue(hot.wait(3))
        self.assertEqual(runs, [["daily"], ["ths_hot"]])
        release.set()
        self.wait_for_table(manager, "daily", "complete")
        self.wait_for_table(manager, "ths_hot", "complete")
        self.assertEqual(self.row(manager, "weekly")["next_run"], "2026-12-04T21:30:00+08:00")

    def test_saved_legacy_controls_migrate_on_startup_and_table_overrides_survive(self):
        store = Store(self.url)
        self.addCleanup(store.close)
        store.initialize()
        store.write_operation(CATEGORY_OPERATION, {
            "plans": {"股票数据": DEFAULT_SCHEDULE | {"enabled": True, "datasets": ["daily"]}},
            "runs": {"股票数据": {"last_target": "2026-12-02", "last_status": "complete"}},
        })
        runner = lambda store, profiles, datasets, **options: self.finish(datasets, options)
        manager = self.manager(runner)
        inherited = self.row(manager, "daily")
        self.assertEqual((inherited["enabled"], inherited["time"], inherited["last_target"]),
                         (True, "16:15", "2026-12-02"))
        self.assertFalse(self.row(manager, "ths_hot")["enabled"])

        manager.set_table_schedule(dataset_id="daily", enabled=True, time="18:45")
        manager.set_category_schedule(category="股票数据", enabled=False, time="21:30")
        manager.close()
        restored = self.row(self.manager(runner), "daily")
        self.assertEqual((restored["enabled"], restored["configured_time"], restored["time"]),
                         (True, "18:45", "18:45"))

    def test_batch_reports_each_tables_actual_start_and_latest_progress(self):
        planned, release, progress, finish = Event(), Event(), Event(), Event()

        def runner(store, profiles, datasets, **options):
            emit = options["progress"]
            emit({"event": "dataset_started", "dataset_id": "daily"})
            emit({"event": "plan_ready", "dataset_id": "daily", "planned": 12})
            planned.set()
            if not release.wait(5):
                raise AssertionError("test did not release the first partition")
            emit({"event": "partition_progress", "dataset_id": "daily", "partition_status": "complete",
                  "planned": 12, "completed": 1, "rows": 5})
            progress.set()
            if not finish.wait(5):
                raise AssertionError("test did not release the second table")
            emit({"event": "dataset_started", "dataset_id": "ths_hot"})
            return self.finish(datasets, options)

        manager = self.manager(runner)
        self.addCleanup(release.set)
        self.addCleanup(finish.set)
        manager.set_token(TOKEN)
        manager.set_table_schedule(dataset_id="daily", enabled=True)
        manager.set_table_schedule(dataset_id="ths_hot", enabled=True)
        Clock.current = Clock.current.replace(hour=22, minute=40)
        manager._check_schedule()
        self.assertTrue(planned.wait(3))
        start = Clock.current.isoformat()
        row = self.row(manager, "daily")
        queuing = self.row(manager, "ths_hot")
        self.assertEqual((row["last_started_at"], row["last_progress_at"]), (start, start))
        self.assertEqual(queuing["last_status"], "queued")
        self.assertIsNone(queuing["last_started_at"])
        self.assertIsNone(queuing["last_progress_at"])

        Clock.current = Clock.current.replace(minute=43)
        release.set()
        self.assertTrue(progress.wait(3))
        updated = self.row(manager, "daily")
        self.assertEqual(updated["last_started_at"], start)
        self.assertEqual(updated["last_progress_at"], Clock.current.isoformat())
        data = {item["dataset_id"]: item for item in manager.state()["job"]["datasets"]}
        self.assertEqual((data["daily"]["planned"], data["daily"]["completed"], data["daily"]["rows"]), (12, 1, 5))

        finish.set()
        self.assertEqual(self.wait_for_table(manager, "daily", "complete")["last_started_at"], start)
        self.assertEqual(self.wait_for_table(manager, "ths_hot", "complete")["last_started_at"], Clock.current.isoformat())

    def test_failed_table_retries_same_slot_once_after_cooldown(self):
        runs = []

        def runner(store, profiles, datasets, **options):
            runs.extend(datasets)
            return self.finish(datasets, options, "failed")

        manager = self.manager(runner)
        manager.set_token(TOKEN)
        manager.set_table_schedule(dataset_id="daily", enabled=True)
        Clock.current = Clock.current.replace(hour=16, minute=15)
        manager._check_schedule()
        first = self.wait_for_table(manager, "daily", "failed")
        self.assertEqual((first["attempts"], first["next_run"]), (1, "2026-12-03T16:45:00+08:00"))
        Clock.current = Clock.current.replace(minute=44)
        manager._check_schedule()
        self.assertEqual(runs, ["daily"])
        Clock.current = Clock.current.replace(minute=45)
        manager._check_schedule()
        self.assertEqual(self.wait_for_table(manager, "daily", "failed")["attempts"], 2)
        Clock.current = Clock.current.replace(hour=17, minute=15)
        manager._check_schedule()
        self.assertEqual(runs, ["daily", "daily"])

    def test_fund_table_data_issues_defer_to_next_day_but_network_failures_retry(self):
        keys = ["fund_report_index", "fund_report_flow"]
        profiles = load_profiles()
        for key in [*keys, "fund_basic"]:
            self.profiles[key] = profiles[key]
        runs = []

        def runner(store, profiles, datasets, **options):
            for key in datasets:
                if key not in keys:
                    options["progress"]({"event": "dataset_finished", "dataset_id": key, "status": "complete"})
                    continue
                runs.append((key, profiles[key]["_fund_target_day"]))
                transient = int(key == keys[1])
                options["progress"]({"event": "dataset_finished", "dataset_id": key, "status": "partial",
                                     "planned": 2, "completed": 1, "failed": transient, "skipped": 0,
                                     "metrics": {"pending_partitions": 1 - transient, "transient_failures": transient}})
            return {"status": "partial"}

        manager = self.manager(runner)
        manager.set_token(TOKEN)
        for key in keys:
            manager.set_table_schedule(dataset_id=key, time="23:45", enabled=True)
        Clock.current = Clock.current.replace(hour=23, minute=45)
        target = Clock.current.date()
        manager._check_schedule()
        for key in keys:
            self.assertEqual(self.wait_for_table(manager, key, "partial")["attempts"], 1)
        self.assertTrue(self.row(manager, keys[0])["await_new_data"])
        Clock.current = Clock.current.replace(day=4, hour=0, minute=16)
        manager._check_schedule()
        self.assertEqual(self.wait_for_table(manager, keys[1], "partial")["attempts"], 2)
        self.assertCountEqual(runs, [(keys[0], target), (keys[1], target), (keys[1], target)])
        self.assertNotIn("_fund_target_day", self.profiles[keys[1]])
        Clock.current = Clock.current.replace(hour=23, minute=45)
        manager._check_schedule()
        for key in keys:
            self.wait_for_table(manager, key, "partial")
            self.assertIn((key, Clock.current.date()), runs)

    def test_http_plan_accepts_default_clock_and_manual_run(self):
        manager = self.manager(lambda store, profiles, datasets, **options: self.finish(datasets, options))
        app = create_app(self.url, job_manager=manager, accounts_path=self.accounts_path)
        with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}, client=("127.0.0.1", 49000)) as browser:
            path = "/ops/table-schedules"
            payload = {"dataset_id": "daily", "enabled": True, "time": None}
            self.assertEqual(browser.put(path, json=payload).status_code, 401)
            registered = browser.post("/auth/register", json={"username": "table-admin", "password": "fixture-admin-pass"})
            self.assertEqual(registered.status_code, 200, registered.text)
            saved = browser.put(path, json=payload)
            self.assertEqual(saved.status_code, 200, saved.text)
            table = next(row for row in saved.json()["table_schedules"] if row["dataset_id"] == "daily")
            self.assertEqual((table["time"], table["configured_time"]), ("16:15", None))
            manager.set_token(TOKEN)
            start = browser.post("/ops/table-jobs", json={"dataset_id": "daily"})
            self.assertEqual(start.status_code, 202, start.text)
            self.assertEqual(self.wait_for_table(manager, "daily", "complete")["last_trigger"], "table_manual")

    def test_snapshot_fetched_before_schedule_is_refetched_at_the_schedule(self):
        profile = self.profiles["index_basic"]
        date = Clock.current.date()
        calls = []

        class Client:
            def query(self, profile, params, *, cancelled):
                calls.append(params["market"])
                return [{"ts_code": f"1.{params['market']}", "market": params["market"]}]

        store = Store(self.url)
        self.addCleanup(store.close)
        with patch("financedb.ingest.datetime", Clock):
            run_ingestion(store, self.profiles, ["index_basic"], client=Client(), mode="incremental", today=date)
            self.assertEqual(len(calls), 4)
            Clock.current = Clock.current.replace(hour=20)
            options = {"scheduled_snapshot_after": {"index_basic": Clock.current}}
            run_ingestion(store, self.profiles, ["index_basic"], client=Client(), mode="incremental", today=date, **options)
            self.assertEqual(len(calls), 8)
            run_ingestion(store, self.profiles, ["index_basic"], client=Client(), mode="incremental", today=date, **options)
            self.assertEqual(len(calls), 8)
