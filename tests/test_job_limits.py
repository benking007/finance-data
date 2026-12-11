from contextlib import ExitStack
from datetime import date, datetime
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from financedb.catalog import load_profiles
from financedb.ingest import (
    TushareClient, _DatasetPull, category_worker_count, fetch_worker_count, run_ingestion, table_fetch_workers,
    wide_table,
)
from financedb.ops import CATEGORY_OPERATION, DEPENDENCY_REUSE_SECONDS, LOCAL_ZONE, JobManager, _CollectionRun
from financedb.storage import Store, mysql_pool_options


CATEGORY = "股票数据"
TABLES = ("daily", "weekly", "monthly")


class Clock(datetime):
    current = datetime(2026, 11, 28, 12, 0, tzinfo=LOCAL_ZONE)

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


class TableRunner:
    """Hold each single-table job until the test releases that table."""

    def __init__(self):
        self.entered = {key: Event() for key in TABLES}
        self.release = {key: Event() for key in TABLES}
        self.order = []

    def __call__(self, store, profiles, datasets, *, progress, cancelled, **kwargs):
        dataset, = datasets
        self.order.append(dataset)
        progress({"event": "dataset_started", "dataset_id": dataset})
        self.entered[dataset].set()
        while not cancelled() and not self.release[dataset].wait(0.02):
            pass
        status = "cancelled" if cancelled() else "complete"
        progress({"event": "dataset_finished", "dataset_id": dataset, "status": status})
        return {"status": status}

    def release_all(self):
        for event in self.release.values():
            event.set()


def complete(store, profiles, datasets, *, progress, **kwargs):
    for dataset in datasets:
        progress({"event": "dataset_started", "dataset_id": dataset})
        progress({"event": "dataset_finished", "dataset_id": dataset, "status": "complete", "planned": 1, "completed": 1})
    return {"status": "complete"}


class JobLimitTestCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        registry = load_profiles()
        request = {"strategy": "date", "date_param": "trade_date"}
        self.profiles = {key: registry[key] | {"request": request} for key in TABLES}
        self.enterContext(patch.dict(os.environ, {"TUSHARE_TOKEN": ""}))
        self.enterContext(patch("financedb.ops.load_profiles", return_value=self.profiles))
        self.enterContext(patch.object(JobManager, "_watch_schedule", return_value=None))

    def manager(self, runner=None, name="limits", *, client_factory=None):
        manager = JobManager(f"sqlite:///{self.directory / (name + '.sqlite3')}",
                             client_factory=client_factory or (lambda _: object()), runner=runner)
        self.addCleanup(manager.close)
        if hasattr(runner, "release_all"):
            self.addCleanup(runner.release_all)
        manager.set_token("fixture-limit-token")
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
    def job(manager, job_id):
        state = manager.state()
        return next(job for job in (*state["active_jobs"], *state["history"]) if job["id"] == job_id)


class JobAdmissionTest(JobLimitTestCase):
    def test_third_job_queues_until_a_slot_frees(self):
        runner = TableRunner()
        manager = self.manager(runner)
        first = manager.start_table_job(dataset_id="daily")
        manager.start_table_job(dataset_id="weekly")
        self.assertTrue(runner.entered["daily"].wait(3))
        self.assertTrue(runner.entered["weekly"].wait(3))

        queued = manager.start_table_job(dataset_id="monthly")
        state = self.until(manager.state, lambda value: value["job_slots"]["queued"] == 1)
        self.assertEqual(state["job_slots"], {"limit": 2, "running": 2, "queued": 1})
        waiting = next(job for job in state["active_jobs"] if job["id"] == queued["id"])
        self.assertEqual(waiting["status"], "queued")
        self.assertFalse(runner.entered["monthly"].wait(0.3))

        runner.release["daily"].set()
        self.assertTrue(runner.entered["monthly"].wait(3))
        self.assertEqual(self.until(lambda: self.job(manager, first["id"]), lambda job: job["status"] == "complete")
                         ["status"], "complete")
        admitted = self.until(lambda: self.job(manager, queued["id"]), lambda job: job["status"] == "running")
        self.assertTrue(admitted["queued_at"])
        runner.release_all()
        final = self.until(manager.state, lambda value: not value["active_jobs"])
        self.assertEqual({job["status"] for job in final["history"]}, {"complete"})
        self.assertEqual(final["job_slots"], {"limit": 2, "running": 0, "queued": 0})

    def test_queued_jobs_start_in_launch_order(self):
        runner = TableRunner()
        with patch.dict(os.environ, {"FINANCEDB_MAX_CONCURRENT_JOBS": "1"}):
            manager = self.manager(runner)
        manager.start_table_job(dataset_id="daily")
        self.assertTrue(runner.entered["daily"].wait(3))
        manager.start_table_job(dataset_id="weekly")
        manager.start_table_job(dataset_id="monthly")
        self.until(manager.state, lambda value: value["job_slots"]["queued"] == 2)

        runner.release["daily"].set()
        self.assertTrue(runner.entered["weekly"].wait(3))
        self.assertFalse(runner.entered["monthly"].is_set())
        runner.release["weekly"].set()
        self.assertTrue(runner.entered["monthly"].wait(3))
        runner.release["monthly"].set()
        self.until(manager.state, lambda value: not value["active_jobs"])
        self.assertEqual(runner.order, list(TABLES))

    def test_stopping_a_queued_job_never_runs_it(self):
        runner = TableRunner()
        with patch.dict(os.environ, {"FINANCEDB_MAX_CONCURRENT_JOBS": "1"}):
            manager = self.manager(runner)
        manager.start_table_job(dataset_id="daily")
        self.assertTrue(runner.entered["daily"].wait(3))
        queued = manager.start_table_job(dataset_id="weekly")
        self.until(lambda: self.job(manager, queued["id"]), lambda job: job["status"] == "queued")

        manager.stop_job(expected_job_id=queued["id"])
        stopped = self.until(lambda: self.job(manager, queued["id"]), lambda job: job["status"] == "cancelled")
        self.assertEqual([entry["status"] for entry in stopped["datasets"]], ["unstarted"])
        self.assertFalse(runner.entered["weekly"].is_set())
        runner.release["daily"].set()
        self.until(manager.state, lambda value: not value["active_jobs"])
        self.assertEqual(runner.order, ["daily"])

    def test_job_limit_must_be_a_small_positive_integer(self):
        for value in ("0", "17", "two"):
            with self.subTest(value=value), patch.dict(os.environ, {"FINANCEDB_MAX_CONCURRENT_JOBS": value}):
                with self.assertRaisesRegex(ValueError, "FINANCEDB_MAX_CONCURRENT_JOBS"):
                    JobManager(f"sqlite:///{self.directory / 'invalid.sqlite3'}", client_factory=lambda _: object(),
                               runner=complete)


class DatasetOwnershipTest(JobLimitTestCase):
    def run_for(self, manager, mode, datasets, dependencies=()):
        self.created = getattr(self, "created", 0) + 1
        job = {"id": f"fixture-{self.created}", "mode": mode, "lane": mode, "status": "running",
               "trigger": "manual", "is_full": mode == "history", "category": None}
        entries = {key: {"dataset_id": key, "dependency": key in dependencies, "status": "queued", "category": CATEGORY}
                   for key in (*datasets, *dependencies)}
        return _CollectionRun(job, entries)

    def hold(self, manager, run, dataset_id, stop=lambda: False):
        return manager._hold_dataset(run, dataset_id, stop)

    def test_one_job_at_a_time_collects_a_table(self):
        manager = self.manager(complete)
        first = self.run_for(manager, "incremental", ["daily"])
        second = self.run_for(manager, "incremental", ["daily"])
        decisions = []
        holding = self.hold(manager, first, "daily")
        self.assertIsNone(holding.__enter__())

        def contend():
            with self.hold(manager, second, "daily") as decision:
                decisions.append(decision)

        worker = Thread(target=contend)
        worker.start()
        sleep(0.3)
        self.assertEqual(decisions, [])
        holding.__exit__(None, None, None)
        worker.join(3)
        self.assertEqual(decisions, [None])

    def test_table_held_by_history_job_is_skipped_or_reused(self):
        manager = self.manager(complete)
        backfill = self.run_for(manager, "history", ["daily"])
        backfill.job.update(lane="backfill", trigger="history_backfill", is_full=False, dataset_id="daily")
        incremental = self.run_for(manager, "incremental", ["daily"])
        dependent = self.run_for(manager, "incremental", ["weekly"], dependencies=["daily"])
        with self.hold(manager, backfill, "daily") as decision:
            self.assertIsNone(decision)
            with self.hold(manager, incremental, "daily") as skipped:
                self.assertEqual(skipped[0], "blocked")
                self.assertIn("单表历史回刷", skipped[1])
            with self.hold(manager, dependent, "daily") as reused:
                self.assertEqual(reused[0], "complete")
                self.assertIn("沿用库里已有数据", reused[1])
        with self.hold(manager, incremental, "daily") as decision:
            self.assertIsNone(decision)

    def test_dependency_refreshed_by_another_job_is_reused_for_ten_minutes(self):
        manager = self.manager(complete)
        first = self.run_for(manager, "incremental", ["daily"], dependencies=["weekly"])
        second = self.run_for(manager, "incremental", ["monthly"], dependencies=["weekly"])
        visible = self.run_for(manager, "incremental", ["weekly"])
        with self.hold(manager, first, "weekly") as decision:
            self.assertIsNone(decision)
            first.datasets["weekly"]["status"] = "complete"
        with self.hold(manager, second, "weekly") as decision:
            self.assertEqual(decision, ("complete", "依赖表刚由其他任务更新，本次沿用"))
        with self.hold(manager, visible, "weekly") as decision:
            self.assertIsNone(decision)
        later = monotonic() + DEPENDENCY_REUSE_SECONDS + 1
        with patch("financedb.ops.monotonic", return_value=later), self.hold(manager, second, "weekly") as decision:
            self.assertIsNone(decision)

    def test_waiting_for_a_table_stops_with_the_job(self):
        manager = self.manager(complete)
        owner = self.run_for(manager, "incremental", ["daily"])
        waiter = self.run_for(manager, "incremental", ["daily"])
        stop = Event()
        decisions = []
        with self.hold(manager, owner, "daily"):
            worker = Thread(target=lambda: decisions.append(self.hold(manager, waiter, "daily", stop.is_set).__enter__()))
            worker.start()
            stop.set()
            worker.join(3)
        self.assertEqual(decisions, [("cancelled", "任务已停止")])

    def test_run_ingestion_records_a_gated_table_without_collecting_it(self):
        store = Store(f"sqlite:///{self.directory / 'gate.sqlite3'}")
        self.addCleanup(store.close)
        requested = []

        class Client:
            workers = 1

            def query(self, profile, params, *, cancelled):
                requested.append(profile["id"])
                return []

        class Gate:
            def __init__(self, decision):
                self.decision = decision

            def __enter__(self):
                return self.decision

            def __exit__(self, *exc):
                return False

        events = []
        result = run_ingestion(store, self.profiles, ["daily"], client=Client(), mode="incremental",
                               start="2026-10-12", end="2026-10-12", progress=events.append,
                               dataset_gate=lambda dataset_id, stop: Gate(("blocked", "该表正在其他任务中采集")))
        report, = result["datasets"]
        self.assertEqual((report["status"], report["message"]), ("blocked", "该表正在其他任务中采集"))
        self.assertEqual(requested, [])
        self.assertEqual([event["event"] for event in events], ["dataset_started", "dataset_finished"])


class FinishPersistenceTest(JobLimitTestCase):
    def setUp(self):
        super().setUp()
        Clock.current = datetime(2026, 11, 28, 12, 0, tzinfo=LOCAL_ZONE)
        self.enterContext(patch("financedb.ops.datetime", Clock))
        self.enterContext(patch("financedb.ops.timestamp", new=lambda: Clock.current.isoformat()))

    def test_failed_finish_write_keeps_last_target_and_retries_outside_the_lock(self):
        manager = self.manager(complete, "finish")
        manager.set_category_schedule(category=CATEGORY, enabled=True, time="12:10")
        original = manager.store.write_operation
        failing = Event()
        failing.set()
        lock_free = []

        def write_operation(name, payload):
            if failing.is_set():
                probe = []

                def acquire():
                    acquired = manager._lock.acquire(timeout=1)
                    if acquired:
                        manager._lock.release()
                    probe.append(acquired)

                worker = Thread(target=acquire)
                worker.start()
                worker.join(2)
                lock_free.append(probe == [True])
                raise PoolTimeoutError("QueuePool limit reached")
            return original(name, payload)

        Clock.current = datetime(2026, 11, 28, 12, 11, tzinfo=LOCAL_ZONE)
        with ExitStack() as stack:
            stack.enter_context(patch.object(manager.store, "write_operation", side_effect=write_operation))
            with manager._deferred_writes():
                manager._check_schedule()
            state = self.until(manager.state, lambda value: value["history"]
                               and value["history"][0]["status"] == "complete"
                               and {"job_history", CATEGORY_OPERATION} <= set(value["pending_writes"]))
            job_id = state["history"][0]["id"]
            plan = next(item for item in state["category_schedules"] if item["category"] == CATEGORY)
            self.assertEqual(plan["last_target"], "2026-11-28")
            self.assertIn("job_history", state["pending_writes"])
            self.assertIn(CATEGORY_OPERATION, state["pending_writes"])
            self.assertTrue(lock_free)
            self.assertTrue(all(lock_free))

            with manager._deferred_writes():
                manager._check_schedule()
            self.assertEqual([job["id"] for job in manager.state()["history"]], [job_id])
            manager.ops_log.flush()
            failures = manager.ops_log.query({"event": ["job.persist_failed"]})["events"]
            self.assertTrue(failures)
            self.assertEqual(failures[0]["level"], "ERROR")

        failing.clear()
        self.assertTrue(manager._flush_operations(attempts=1))
        self.assertEqual(manager.state()["pending_writes"], [])
        saved = manager.store.read_operation("job_history")
        self.assertEqual((saved[0]["id"], saved[0]["status"]), (job_id, "complete"))
        runs = manager.store.read_operation(CATEGORY_OPERATION)["runs"]
        self.assertEqual(runs[CATEGORY]["last_target"], "2026-11-28")

    def test_finish_retries_transient_write_failures(self):
        manager = self.manager(complete, "retry")
        original = manager.store.write_operation
        attempts = []

        def flaky(name, payload):
            if name == "job_history" and len(attempts) < 2:
                attempts.append(name)
                raise PoolTimeoutError("QueuePool limit reached")
            return original(name, payload)

        with patch("financedb.ops.PERSIST_RETRY_SECONDS", 0.01):
            job = manager.start_table_job(dataset_id="daily")
            with patch.object(manager.store, "write_operation", side_effect=flaky):
                self.until(lambda: manager.store.read_operation("job_history")[0],
                           lambda record: record["id"] == job["id"] and record["status"] == "complete")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(manager.state()["pending_writes"], [])

    def test_user_requests_still_fail_when_their_write_fails(self):
        manager = self.manager(complete, "sync")
        with patch.object(manager.store, "write_operation", side_effect=PoolTimeoutError("QueuePool limit reached")):
            with self.assertRaises(PoolTimeoutError):
                manager.set_category_schedule(category=CATEGORY, enabled=True, time="12:10")
        plan = next(item for item in manager.state()["category_schedules"] if item["category"] == CATEGORY)
        self.assertFalse(plan["enabled"])
        self.assertEqual(manager.state()["pending_writes"], [])


    def test_user_request_does_not_wait_out_a_retrying_flush(self):
        manager = self.manager(complete, "busy")
        holding, done = Event(), Event()

        def hold_flush():
            with manager._flush_lock:
                holding.set()
                done.wait(5)

        worker = Thread(target=hold_flush)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(done.set)
        self.assertTrue(holding.wait(2))
        started = monotonic()
        with patch("financedb.ops.SYNC_WRITE_WAIT_SECONDS", 0.2), \
                self.assertRaisesRegex(RuntimeError, "正在补写工作台状态"):
            manager.set_category_schedule(category=CATEGORY, enabled=True, time="12:10")
        self.assertLess(monotonic() - started, 2)
        self.assertEqual(manager.state()["pending_writes"], [])


class WideTableSlotTest(DatasetOwnershipTest):
    def setUp(self):
        super().setUp()
        registry = load_profiles()
        for key in ("stk_factor_pro", "cb_factor_pro"):
            self.profiles[key] = registry[key]

    def test_incremental_jobs_collect_one_wide_table_at_a_time(self):
        manager = self.manager(complete)
        first = self.run_for(manager, "incremental", ["stk_factor_pro"])
        second = self.run_for(manager, "incremental", ["cb_factor_pro", "daily"])
        decisions = []
        holding = self.hold(manager, first, "stk_factor_pro")
        self.assertIsNone(holding.__enter__())
        with self.hold(manager, second, "daily") as decision:
            self.assertIsNone(decision)

        def contend():
            with self.hold(manager, second, "cb_factor_pro") as decision:
                decisions.append(decision)

        worker = Thread(target=contend)
        worker.start()
        sleep(0.3)
        self.assertEqual(decisions, [])
        holding.__exit__(None, None, None)
        worker.join(3)
        self.assertEqual(decisions, [None])

    def test_history_and_incremental_jobs_have_separate_wide_slots(self):
        manager = self.manager(complete)
        backfill = self.run_for(manager, "history", ["stk_factor_pro"])
        backfill.job.update(lane="backfill", trigger="history_backfill", is_full=False, dataset_id="stk_factor_pro")
        incremental = self.run_for(manager, "incremental", ["cb_factor_pro"])
        full = self.run_for(manager, "history", ["cb_factor_pro"])
        with self.hold(manager, backfill, "stk_factor_pro") as decision:
            self.assertIsNone(decision)
            with self.hold(manager, incremental, "cb_factor_pro") as decision:
                self.assertIsNone(decision)
            stop = Event()
            decisions = []
            worker = Thread(target=lambda: decisions.append(
                self.hold(manager, full, "cb_factor_pro", stop.is_set).__enter__()))
            worker.start()
            sleep(0.3)
            self.assertEqual(decisions, [])
            stop.set()
            worker.join(3)
        self.assertEqual(decisions, [("cancelled", "任务已停止")])


class ModeWorkerOptionsTest(JobLimitTestCase):
    def recording_manager(self, name, environment=None):
        calls = []

        def runner(store, profiles, datasets, *, progress, **kwargs):
            calls.append(kwargs)
            return complete(store, profiles, datasets, progress=progress)

        with patch("financedb.ops.run_ingestion", runner), patch.dict(os.environ, environment or {}):
            manager = JobManager(f"sqlite:///{self.directory / (name + '.sqlite3')}",
                                 client_factory=lambda _: object())
        self.addCleanup(manager.close)
        manager.set_token("fixture-limit-token")
        return manager, calls

    def test_incremental_jobs_run_wider_than_history_jobs(self):
        self.enterContext(patch.dict(os.environ, {}))
        for name in DefaultLimitsTest.NAMES:
            os.environ.pop(name, None)
        manager, calls = self.recording_manager("modes")
        manager.start_table_job(dataset_id="daily")
        self.until(lambda: calls, lambda value: len(value) == 1)
        self.until(manager.state, lambda value: not value["active_jobs"])
        manager.start_history_backfill(dataset_id="weekly", start="2026-01-01", end="2026-01-31")
        self.until(lambda: calls, lambda value: len(value) == 2)
        incremental, history = calls
        self.assertEqual((incremental["category_workers"], incremental["workers"]), (6, 4))
        self.assertEqual((history["category_workers"], history["workers"]), (3, 2))

    def test_undersized_pool_is_reported_at_startup(self):
        manager, _ = self.recording_manager("pool-ok")
        manager.ops_log.flush()
        self.assertEqual(manager.ops_log.query({"event": ["config.pool_undersized"]})["events"], [])
        small = {"FINANCEDB_MYSQL_POOL_SIZE": "4", "FINANCEDB_MYSQL_MAX_OVERFLOW": "2"}
        manager, _ = self.recording_manager("pool-small", small)
        manager.ops_log.flush()
        warning, = manager.ops_log.query({"event": ["config.pool_undersized"]})["events"]
        self.assertEqual(warning["level"], "WARN")
        self.assertEqual(warning["detail"], {"capacity": 6, "demand": 16})


class TableFetchWorkersTest(unittest.TestCase):
    def test_only_the_factor_pro_tables_are_wide(self):
        profiles = load_profiles()
        self.assertEqual(sorted(key for key, profile in profiles.items() if wide_table(profile)),
                         ["cb_factor_pro", "fund_factor_pro", "idx_factor_pro", "stk_factor_pro"])

    def test_wide_and_non_tushare_tables_fetch_conservatively(self):
        profiles = load_profiles()
        official = next(profile for profile in profiles.values() if profile.get("provider") == "official")
        computed = next(profile for profile in profiles.values() if profile.get("provider") == "computed")
        with patch.dict(os.environ, {}):
            os.environ.pop("FINANCEDB_HISTORY_WORKERS", None)
            os.environ.pop("FINANCEDB_INGEST_WORKERS", None)
            self.assertEqual(table_fetch_workers(profiles["stk_factor_pro"], 4), 1)
            self.assertEqual(table_fetch_workers(profiles["daily"], 4), 4)
            self.assertEqual(table_fetch_workers(official, 4), 2)
            self.assertEqual(table_fetch_workers(computed, 4), 2)
            self.assertEqual(table_fetch_workers(official, 1), 1)

    def test_run_ingestion_fetches_wide_pages_one_at_a_time(self):
        registry = load_profiles()
        request = {"strategy": "date", "date_param": "trade_date"}
        profiles = {key: registry[key] | {"request": request} for key in ("daily", "stk_factor_pro")}
        used = {}
        original = _DatasetPull.pull_all

        def pull_all(runner, partitions, workers):
            used[runner.profile["id"]] = workers
            return original(runner, partitions, workers)

        class Client:
            workers = 4

            def query(self, profile, params, *, cancelled):
                return []

        with TemporaryDirectory() as directory, patch.object(_DatasetPull, "pull_all", pull_all):
            store = Store(f"sqlite:///{directory}/wide.sqlite3")
            try:
                run_ingestion(store, profiles, ["daily", "stk_factor_pro"], client=Client(), mode="incremental",
                              start="2026-10-12", end="2026-10-12", category_workers=6)
            finally:
                store.close()
        self.assertEqual(used, {"daily": 4, "stk_factor_pro": 1})


class DefaultLimitsTest(unittest.TestCase):
    NAMES = ("FINANCEDB_INGEST_CATEGORY_WORKERS", "FINANCEDB_INGEST_WORKERS",
             "FINANCEDB_HISTORY_CATEGORY_WORKERS", "FINANCEDB_HISTORY_WORKERS")

    def test_collection_concurrency_defaults_and_overrides(self):
        with patch.dict(os.environ, {}, clear=False):
            for name in self.NAMES:
                os.environ.pop(name, None)
            self.assertEqual((category_worker_count(), fetch_worker_count()), (6, 4))
            self.assertEqual((category_worker_count("history"), fetch_worker_count("history")), (3, 2))
            self.assertEqual(TushareClient("fixture-token").workers, 4)
        with patch.dict(os.environ, {"FINANCEDB_INGEST_CATEGORY_WORKERS": "8", "FINANCEDB_INGEST_WORKERS": "5",
                                     "FINANCEDB_HISTORY_CATEGORY_WORKERS": "4", "FINANCEDB_HISTORY_WORKERS": "3"}):
            self.assertEqual((category_worker_count(), fetch_worker_count()), (8, 5))
            self.assertEqual((category_worker_count("history"), fetch_worker_count("history")), (4, 3))
            self.assertEqual(TushareClient("fixture-token").workers, 5)

    def test_history_limits_never_exceed_incremental_limits(self):
        with patch.dict(os.environ, {"FINANCEDB_INGEST_CATEGORY_WORKERS": "2", "FINANCEDB_INGEST_WORKERS": "1"}):
            os.environ.pop("FINANCEDB_HISTORY_CATEGORY_WORKERS", None)
            os.environ.pop("FINANCEDB_HISTORY_WORKERS", None)
            self.assertEqual((category_worker_count("history"), fetch_worker_count("history")), (2, 1))

    def test_history_limits_are_validated(self):
        for name in self.NAMES[2:]:
            with self.subTest(name=name), patch.dict(os.environ, {name: "17"}), self.assertRaisesRegex(ValueError, name):
                category_worker_count("history") if "CATEGORY" in name else fetch_worker_count("history")

    def test_mysql_pools_default_to_eight_plus_eight_and_a_separate_state_pool(self):
        names = ("FINANCEDB_MYSQL_POOL_SIZE", "FINANCEDB_MYSQL_MAX_OVERFLOW", "FINANCEDB_MYSQL_CONTROL_POOL_SIZE")
        with patch.dict(os.environ, {}, clear=False):
            for name in names:
                os.environ.pop(name, None)
            self.assertEqual(mysql_pool_options(), {"pool_size": 8, "max_overflow": 8, "control_pool_size": 2})
            store = Store("mysql+pymysql://fixture:fixture@127.0.0.1:9/fixture")
            self.addCleanup(store.close)
            main, control = store.engines
            self.assertEqual((main.pool.size(), main.pool._max_overflow), (8, 8))
            self.assertEqual((control.pool.size(), control.pool._max_overflow), (2, 0))
            with patch.object(control, "connect", side_effect=RuntimeError("control read")), \
                    self.assertRaisesRegex(RuntimeError, "control read"):
                store.read_operation("job_history")
            with patch.object(control, "begin", side_effect=RuntimeError("control write")), \
                    self.assertRaisesRegex(RuntimeError, "control write"):
                store.write_operation("job_history", [])
        with patch.dict(os.environ, dict(zip(names, ("8", "0", "3")))):
            self.assertEqual(mysql_pool_options(), {"pool_size": 8, "max_overflow": 0, "control_pool_size": 3})
        for name, value in ((names[0], "0"), (names[1], "-1"), (names[2], "0")):
            with self.subTest(name=name), patch.dict(os.environ, {name: value}), self.assertRaisesRegex(ValueError, name):
                mysql_pool_options()

    def test_sqlite_keeps_a_single_engine(self):
        with TemporaryDirectory() as directory:
            store = Store(f"sqlite:///{directory}/single.sqlite3")
            try:
                self.assertEqual(store.engines, (store.engine,))
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
