"""The workbench must show and control jobs even when SQL is stalled."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeoutError

from financedb.catalog import load_profiles
from financedb.ops import JobManager, LOCAL_ZONE
from financedb.ops_status import CalendarCache


class Clock(datetime):
    current = None

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


def counts(size):
    return {"daily": {"dataset_id": "daily", "row_count": size, "min_date": None, "max_date": None}}


class OpsStatusTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        Clock.current = datetime(2026, 12, 15, 15, tzinfo=LOCAL_ZONE)
        profiles = load_profiles()
        self.enterContext(patch("financedb.ops.datetime", Clock))
        self.enterContext(patch("financedb.ops.timestamp", side_effect=lambda: Clock.current.isoformat()))
        self.enterContext(patch("financedb.ops.load_profiles", return_value={
            key: profiles[key] for key in ("daily", "trade_cal", "us_daily")
        }))
        self.enterContext(patch.object(JobManager, "_watch_schedule", return_value=None))
        self.enterContext(patch.dict("os.environ", {"TUSHARE_TOKEN": ""}))
        self.manager = JobManager(f"sqlite:///{directory}/ops.sqlite3", client_factory=lambda _: object())
        self.addCleanup(self.manager.close)
        self.store = self.manager.store
        self.scan = self.enterContext(patch.object(self.store, "list_stats", side_effect=AssertionError("full scan")))

    def wait_refresh(self, cache=None):
        worker = (cache or self.manager._status_cache).worker
        if worker:
            worker.join(4)
            self.assertFalse(worker.is_alive())

    def pause(self):
        entered, release = Event(), Event()
        self.addCleanup(release.set)

        def wait(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release the blocked query")
            return counts(10)

        return entered, release, wait

    def test_hung_summary_neither_blocks_progress_and_stop_nor_starts_duplicate_reads(self):
        m = self.manager
        m.set_token("synthetic-token")
        started, stopped = Event(), Event()

        def runner(*args, **kwargs):
            started.set()
            stopped.wait(5)
            return {"status": "complete"}

        self.addCleanup(stopped.set)
        m._runner = runner
        job = m.start_job(mode="sample", datasets=["daily"])
        self.assertTrue(started.wait(3))
        entered, release, wait = self.pause()
        with patch.object(self.store, "dataset_count_summaries", side_effect=wait) as read:
            with ThreadPoolExecutor(max_workers=3) as pool:
                first = pool.submit(m.state)
                try:
                    self.assertTrue(entered.wait(3))
                    state = first.result(timeout=2)
                    self.assertEqual(state["history"][0]["status"], "running")
                    self.assertTrue(state["status_refresh"]["refreshing"])
                    self.assertIsNone(state["status_refresh"]["updated_at"])
                    for _ in range(3):
                        pending = pool.submit(m.state)
                        progress = pool.submit(m.progress).result(timeout=2)
                        self.assertEqual(progress["active_jobs"][0]["id"], job["id"])
                        self.assertNotIn("database", progress)
                        self.assertNotIn("table_schedules", progress)
                        self.assertEqual(pending.result(timeout=2)["ops_target_id"], progress["ops_target_id"])
                    pool.submit(m.stop_job, expected_job_id=job["id"]).result(timeout=2)
                    self.assertEqual(m.progress()["job"]["status"], "stopping")
                    self.assertEqual(m.state()["history"][0]["status"], "stopping")
                    read.assert_called_once_with()
                finally:
                    release.set()
                self.wait_refresh()
                complete = m.state()
                self.assertEqual(complete["database"], list(counts(10).values()))
                self.assertFalse(complete["status_refresh"]["stale"])
                self.assertIsNotNone(complete["status_refresh"]["updated_at"])
                read.assert_called_once_with()
                self.scan.assert_not_called()

    def test_cache_preserves_last_statistics_on_failure_and_recovers(self):
        m = self.manager
        cache = m._status_cache
        errors = [PoolTimeoutError("pool busy"), OperationalError(None, None, ValueError("unreachable"))]
        with patch.object(self.store, "dataset_count_summaries", side_effect=[counts(2), *errors, counts(3)]) as read:
            m.state()
            self.wait_refresh()
            old = m.state()["status_refresh"]["updated_at"]
            for index, status in enumerate(("ready", "unavailable"), 2):
                cache.invalidate()
                m.state()
                self.wait_refresh()
                state = m.state()
                self.assertEqual(state["database"], list(counts(2).values()))
                self.assertEqual(state["target"]["status"], status)
                self.assertEqual(state["status_refresh"], {"stale": True, "refreshing": False, "updated_at": old})
                self.assertEqual(read.call_count, index)
                cache.retry_after = 0
            m.state()
            self.wait_refresh()
            recovered = m.state()
            self.assertEqual(recovered["database"], list(counts(3).values()))
            self.assertEqual(recovered["target"]["status"], "ready")
            self.assertFalse(recovered["status_refresh"]["stale"])

    def test_late_refresh_cannot_overwrite_a_reconnected_workspace(self):
        m = self.manager
        old = m._status_cache
        entered, release, wait = self.pause()
        with patch.object(self.store, "dataset_count_summaries", side_effect=wait):
            m.state()
            self.assertTrue(entered.wait(2))
            m.initialize_target(kind="sqlite")
            self.assertIsNot(m._status_cache, old)
        with patch.object(self.store, "dataset_count_summaries", return_value=counts(99)):
            m.state()
            self.wait_refresh()
        release.set()
        self.wait_refresh(old)
        self.assertEqual(m.state()["database"], list(counts(99).values()))
        self.assertEqual(old.counts, [])

    def test_invalidation_during_query_causes_a_new_read(self):
        m = self.manager
        entered, release, wait = self.pause()
        with patch.object(self.store, "dataset_count_summaries", side_effect=wait):
            m.state()
            self.assertTrue(entered.wait(2))
            with m._lock:
                m._status_cache.invalidate()
            release.set()
            self.wait_refresh()
        with patch.object(self.store, "dataset_count_summaries", return_value=counts(12)) as read:
            self.assertTrue(m.state()["status_refresh"]["stale"])
            self.wait_refresh()
            self.assertEqual(m.state()["database"], list(counts(12).values()))
            read.assert_called_once_with()

    def test_calendar_is_shared_without_holding_the_manager_lock_or_guessing_holiday(self):
        m = self.manager
        m.set_token("local-test")
        m.set_table_schedule(dataset_id="daily", enabled=True)
        Clock.current = Clock.current.replace(hour=17)
        entered, release, wait = self.pause()

        def holiday(*args, **kwargs):
            wait()
            return {Clock.current.date(): False}

        with patch.object(self.store, "calendar_sessions", side_effect=holiday) as read, \
                patch.object(m, "_launch_table_jobs") as launch, ThreadPoolExecutor(max_workers=3) as pool:
            check = pool.submit(m._check_schedule)
            try:
                self.assertTrue(entered.wait(2))
                initial = pool.submit(m.state).result(timeout=2)
                row = next(item for item in initial["table_schedules"] if item["dataset_id"] == "daily")
                self.assertTrue(row["calendar_pending"])
                self.assertIsNone(row["next_run"])
                self.assertFalse(row["queued"])
                self.assertTrue(pool.submit(m.progress).result(timeout=2)["has_token"])
            finally:
                release.set()
            check.result(timeout=2)
            self.wait_refresh()
            row = next(item for item in m.state()["table_schedules"] if item["dataset_id"] == "daily")
            self.assertFalse(row["calendar_pending"])
            self.assertEqual(row["next_run"], "2026-12-16T16:15:00+08:00")
            self.assertEqual(m._overdue_schedules(Clock.current), [])
            m._check_schedule()
            launch.assert_not_called()
            self.assertEqual(read.call_count, 1)

    def test_schedule_rechecks_current_plan_after_a_slow_calendar_read(self):
        m = self.manager
        m.set_token("local-test")
        m.set_table_schedule(dataset_id="daily", enabled=True)
        Clock.current = Clock.current.replace(hour=17)
        entered, release, wait = self.pause()
        with patch.object(self.store, "calendar_sessions", side_effect=wait), \
                patch.object(m, "_launch_table_jobs") as launch, ThreadPoolExecutor(max_workers=2) as pool:
            check = pool.submit(m._check_schedule)
            try:
                self.assertTrue(entered.wait(2))
                pool.submit(m.set_table_schedule, dataset_id="daily", enabled=False).result(timeout=2)
            finally:
                release.set()
            check.result(timeout=2)
            launch.assert_not_called()

    def test_calendar_separates_market_day_and_expiration(self):
        cache = CalendarCache()
        today = date(2026, 12, 15)
        tomorrow = date(2026, 12, 16)
        cn, us = ("trade_cal", "SSE"), ("us_tradecal", None)
        with patch.object(self.store, "calendar_sessions", return_value={today: True}) as read, \
                patch("financedb.ops_status.monotonic", return_value=0) as clock:
            cache.ensure(self.store, today, {cn})
            cache.ensure(self.store, today, {cn, us})
            self.assertEqual(read.call_count, 2)
            self.assertTrue(cache.current.is_open(*cn, today))
            cache.ensure(self.store, tomorrow, {cn})
            self.assertFalse(cache.current.covers(tomorrow, {us}))
            self.assertEqual(read.call_count, 3)
            clock.return_value = 400
            cache.ensure(self.store, tomorrow, {cn})
            self.assertEqual(read.call_count, 4)

    def test_stale_calendar_or_switched_workspace_does_not_resolve_overdue_alerts(self):
        m = self.manager
        m.set_table_schedule(dataset_id="daily", enabled=True)
        with patch.object(m.alerts, "check") as check:
            with patch.object(m, "_schedule_calendars", return_value=CalendarCache()):
                m._check_alerts()
                check.assert_not_called()

            def reconnect(now):
                m.initialize_target(kind="sqlite")
                return []

            with patch.object(m, "_overdue_schedules", side_effect=reconnect):
                m._check_alerts()
                check.assert_not_called()
            m._check_alerts()
            check.assert_called_once()

    def test_slow_status_reads_report_connection_and_query_time_without_values(self):
        m = self.manager
        with patch("financedb.ops.monotonic", side_effect=[1, 3]), patch.object(m.ops_log, "emit") as emit:
            with m._time_status_reads("statistics", m.target_id()):
                self.store.dataset_count_summaries("private-table-name")
        event = emit.call_args
        self.assertEqual(event.args[0], "ops.read_slow")
        self.assertEqual(event.kwargs["duration_ms"], 2000)
        self.assertEqual(set(event.kwargs["detail"]), {"queries", "source", "connect_ms", "query_ms"})
        self.assertEqual(event.kwargs["detail"]["queries"], 1)
        self.assertNotIn("private-table-name", repr(event))

    def test_progress_never_repeats_the_completed_check_report(self):
        m = self.manager
        m._dashboard_check = {"id": "done", "status": "complete", "recent": {
            "check_id": "done", "can_fix": True, "gaps": [{"reason": "gap"}],
            "freshness": {"stale_tables": [{"dataset_id": "daily"}]}}}
        with patch.object(self.store.engine, "connect", side_effect=AssertionError("unexpected SQL")):
            self.assertEqual(m.progress()["dashboard_check"], {"id": "done", "status": "complete"})
        report = m.state()["dashboard_check"]
        self.assertTrue(report["can_fix"])
        self.assertEqual(report["gaps"], [{"reason": "gap"}])
