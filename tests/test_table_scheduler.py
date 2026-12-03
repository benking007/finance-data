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
