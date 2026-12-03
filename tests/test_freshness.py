from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb.catalog import load_profiles
from financedb.freshness import inspect_freshness
from financedb.ingest import _partition_id, incremental_date_range, plan_partitions, profile_for_mode, run_ingestion
from financedb.ops import LOCAL_ZONE, JobManager
from financedb.web import create_app


ORIGIN = "http://127.0.0.1:8765"
ADMIN = {"username": "freshness-admin", "password": "fixture-admin-password"}
MEMBER = {"username": "freshness-reader", "password": "fixture-reader-password"}
FRESHNESS = "/ops/freshness"
REFRESH = "/ops/jobs/table-refresh"
CATEGORY = "股票数据"
SNAPSHOT_DATES = {
    "index_basic": "2026-11-30",
    "fund_basic": "2026-12-20",
    "opt_basic": "2026-12-02",
}


class BeforeMondayRelease(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 7, 12, tzinfo=tz)


class AfterDailyCutoff(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 7, 22, tzinfo=tz)


class FreshnessTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database_url = f"sqlite:///{directory / 'finance.sqlite3'}"
        self.accounts_path = str(directory / "accounts.sqlite3")
        profiles = load_profiles()
        self.profiles = {name: profiles[name] for name in (
            "daily", "daily_basic", "adj_factor", "trade_cal", "stock_basic", "block_trade", "hk_daily",
        )}
        for name in ("daily", "daily_basic"):
            request = self.profiles[name]["request"].copy()
            request.pop("cap_code_source")
            self.profiles[name] = self.profiles[name] | {"request": request}
        self.enterContext(patch("financedb.ops.datetime", BeforeMondayRelease))
        self.enterContext(patch("financedb.ops.load_profiles", return_value=self.profiles))
        self.enterContext(patch.dict("os.environ", {"TUSHARE_TOKEN": ""}))

    def manager(self, *, client=None):
        def unexpected_client(_):
            self.fail("检测新鲜度时不应访问上游")

        manager = JobManager(self.database_url, client_factory=(lambda _: client) if client else unexpected_client)
        self.addCleanup(manager.close)
        return manager

    def browser(self, manager):
        return self.enterContext(TestClient(
            create_app(self.database_url, job_manager=manager, accounts_path=self.accounts_path),
            base_url=ORIGIN, headers={"Origin": ORIGIN}, client=("127.0.0.1", 49000),
        ))

    def register(self, browser, account=ADMIN):
        response = browser.post("/auth/register", json=account)
        self.assertEqual(response.status_code, 200, response.text)

    def write_date(self, manager, dataset_id, day):
        profile = self.profiles[dataset_id]
        manager.store.apply_business_rows(profile, [{"ts_code": "000001.SZ", profile["date_field"]: day}])

    def seed_calendar(self, manager):
        monday = BeforeMondayRelease.now().date()
        days = [monday - timedelta(days=offset) for offset in range(90)]
        manager.store.apply_business_rows(self.profiles["trade_cal"], [
            {"exchange": "SSE", "cal_date": day.isoformat(), "is_open": str(int(day.weekday() < 5))}
            for day in days
        ])

    def use_snapshot_profiles(self, *names):
        profiles = load_profiles()
        self.profiles.clear()
        self.profiles.update({name: profiles[name] for name in names or SNAPSHOT_DATES})

    @staticmethod
    def snapshot_row(name, params):
        return {
            "ts_code": ".".join((name, *params.values())),
            "list_date": SNAPSHOT_DATES[name],
            **params,
        }

    def seed_snapshot(self, manager, name, day, *, omit_last=False, empty=False, receipt_time="21:45:00"):
        profile = profile_for_mode(self.profiles[name], "incremental")
        partitions = list(plan_partitions(manager.store, profile, mode="incremental", today=day))
        if omit_last:
            partitions = partitions[:-1]
        with patch("financedb.storage.timestamp", return_value=f"{day.isoformat()}T{receipt_time}+08:00"):
            for partition in partitions:
                partition_id = _partition_id(profile, partition, f"snapshot:{day.isoformat()}")
                rows = [] if empty else [self.snapshot_row(name, partition.params)]
                manager.store.commit_partition(profile, partition_id, partition.params, rows,
                                               status="empty" if empty else "complete")

    def refresh_jobs(self, browser):
        response = browser.get("/ops/state")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertFalse(data["incremental_jobs"])
        return {job["dataset_id"]: job for job in data["table_refresh_jobs"]}

    def wait_for_refresh(self, browser, name, status):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            jobs = self.refresh_jobs(browser)
            if jobs[name]["status"] == status:
                return jobs
            sleep(0.02)
        self.fail(f"{name} did not reach {status}: {self.refresh_jobs(browser)}")

    def test_detection_uses_local_sessions_and_initialized_scope_without_a_token(self):
        manager = self.manager()
        browser = self.browser(manager)
        self.register(browser)
        self.seed_calendar(manager)
        self.write_date(manager, "daily", "20261202")
        self.write_date(manager, "daily_basic", "20261204")
        self.write_date(manager, "block_trade", "20261201")
        self.write_date(manager, "stock_basic", "19910403")
        self.write_date(manager, "hk_daily", "20261202")

        report = browser.get(FRESHNESS)
        self.assertEqual(report.status_code, 200, report.text)
        self.assertEqual({row["dataset_id"] for row in report.json()["stale_tables"]}, {"stock_basic"})
        manager.mark_initialized_categories(categories=[CATEGORY])
        report = browser.get(FRESHNESS).json()

        self.assertGreaterEqual(report["checked"], 2)
        self.assertGreaterEqual(report["unknown"], 1)
        stale = {row["dataset_id"]: row for row in report["stale_tables"]}
        self.assertEqual(set(stale), {"daily", "adj_factor", "stock_basic"})
        self.assertEqual(stale["daily"]["max_date"], "2026-12-02")
        self.assertEqual(stale["daily"]["expected_date"], "2026-12-04")
        self.assertIsNone(stale["adj_factor"]["max_date"])
        self.assertTrue(stale["daily"]["reason"])
        directory = stale["stock_basic"]
        self.assertEqual((directory["retention"], directory["basis"], directory["max_date"]),
                         ("current_entity", "snapshot", "1991-04-03"))
        self.assertIsNone(directory["last_snapshot_date"])
        self.assertFalse(browser.get("/ops/state").json()["has_token"])

    def test_incomplete_calendar_does_not_prove_a_newer_session(self):
        manager = self.manager()
        manager.mark_initialized_categories(categories=[CATEGORY])
        self.write_date(manager, "daily", "20261202")
        browser = self.browser(manager)
        self.register(browser)

        report = browser.get(FRESHNESS).json()
        self.assertNotIn("daily", {row["dataset_id"] for row in report["stale_tables"]})
        self.assertIn("daily", {row["dataset_id"] for row in report["unknown_tables"]})

    def test_friday_margin_data_becomes_due_on_monday_morning(self):
        manager = self.manager()
        self.seed_calendar(manager)
        profile = load_profiles()["margin"]
        manager.store.apply_business_rows(profile, [{"exchange_id": "SSE", "trade_date": "20261203"}])
        for now in (datetime(2026, 12, 5, 12, tzinfo=LOCAL_ZONE),
                    datetime(2026, 12, 7, 9, 14, tzinfo=LOCAL_ZONE)):
            with self.subTest(now=now):
                report = inspect_freshness(manager.store, {"margin": profile}, now)
                self.assertEqual(report["fresh"], 1, report)
        report = inspect_freshness(manager.store, {"margin": profile},
                                   datetime(2026, 12, 7, 9, 15, tzinfo=LOCAL_ZONE))
        stale, = report["stale_tables"]
        self.assertEqual(stale["expected_date"], "2026-12-04")

    def test_us_daily_freshness_waits_for_the_morning_publication(self):
        manager = self.manager()
        profiles = load_profiles()
        us_daily = profiles["us_daily"]
        manager.store.apply_business_rows(us_daily, [{"ts_code": "AAPL", "trade_date": "20261201"}])
        manager.store.apply_business_rows(profiles["us_tradecal"], [{"cal_date": "20261202", "is_open": "1"}])
        inspected = {"us_daily": us_daily}
        before = inspect_freshness(manager.store, inspected, datetime(2026, 12, 3, 9, 29, tzinfo=LOCAL_ZONE))
        self.assertEqual(before["fresh"], 1, before)
        after = inspect_freshness(manager.store, inspected, datetime(2026, 12, 3, 9, 30, tzinfo=LOCAL_ZONE))
        stale, = after["stale_tables"]
        self.assertEqual(stale["expected_date"], "2026-12-02")

    def test_next_day_publication_limits_only_implicit_end_dates(self):
        profile = load_profiles()["etf_share_size"]
        before = datetime(2026, 12, 3, 8, 59, tzinfo=LOCAL_ZONE)
        after = datetime(2026, 12, 3, 9, 0, tzinfo=LOCAL_ZONE)
        yesterday = date(2026, 12, 2)
        self.assertEqual(incremental_date_range(profile, before)[1], date(2026, 12, 1))
        self.assertEqual(incremental_date_range(profile, after)[1], yesterday)
        self.assertEqual(incremental_date_range(profile, before, end=yesterday)[1], yesterday)

    def test_snapshot_freshness_uses_the_last_complete_snapshot_for_each_table(self):
        self.use_snapshot_profiles()
        manager = self.manager()
        manager.mark_initialized_categories(categories=[self.profiles[name]["category"] for name in SNAPSHOT_DATES])
        previous_complete = date(2026, 12, 2)
        current = BeforeMondayRelease.now().date()
        due_day = current - timedelta(days=1)
        for name in SNAPSHOT_DATES:
            self.seed_snapshot(manager, name, previous_complete)
            self.seed_snapshot(manager, name, due_day, omit_last=True)
            self.seed_snapshot(manager, name, current, empty=True, receipt_time="11:00:00")

        browser = self.browser(manager)
        self.register(browser)
        response = browser.get(FRESHNESS)
        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        stale = {row["dataset_id"]: row for row in report["stale_tables"]}
        self.assertEqual(set(stale), set(SNAPSHOT_DATES))
        for name, business_date in SNAPSHOT_DATES.items():
            with self.subTest(dataset=name):
                self.assertEqual(stale[name]["basis"], "snapshot")
                self.assertEqual(stale[name]["max_date"], business_date)
                self.assertEqual(stale[name]["last_snapshot_date"], previous_complete.isoformat())
                self.assertEqual(stale[name]["expected_date"], due_day.isoformat())

        for name in SNAPSHOT_DATES:
            self.seed_snapshot(manager, name, due_day)
        report = browser.get(FRESHNESS).json()
        self.assertEqual(report["fresh"], len(SNAPSHOT_DATES))
        self.assertFalse(report["stale_tables"])
        self.assertFalse(report["unknown_tables"])
        snapshots = {row["dataset_id"]: row for row in report["snapshot_tables"]}
        for name in SNAPSHOT_DATES:
            self.assertEqual(snapshots[name]["last_snapshot_date"], due_day.isoformat())

    def test_current_membership_refresh_replaces_the_board_and_confirms_current_coverage(self):
        profiles = load_profiles()
        name, directory = "ths_member", "ths_index"
        self.profiles.update({key: profiles[key] for key in (name, directory)})
        board = "885800.TI"
        calls = []

        class Client:
            def query(self, profile, params, *, cancelled):
                calls.append((profile["id"], params))
                if profile["id"] == directory:
                    return [{"ts_code": board, "exchange": "A", "type": "N"}]
                return [{"ts_code": board, "con_code": "000002.SZ", "con_name": "新成分"}]

        manager = self.manager(client=Client())
        manager.set_token("fixture-job-token")
        manager.store.apply_business_rows(profiles[name], [{"ts_code": board, "con_code": "000001.SZ", "in_date": None}])
        browser = self.browser(manager)
        self.register(browser)
        stale = {row["dataset_id"]: row for row in browser.get(FRESHNESS).json()["stale_tables"]}
        self.assertEqual((stale[name]["retention"], stale[name]["basis"], stale[name]["last_snapshot_date"]),
                         ("current_membership", "snapshot", None))
        with self.assertRaisesRegex(ValueError, "同步以下当前名录或名单"):
            manager.start_job(mode="history", datasets=[name], start="2026-12-01", end="2026-12-04")

        with (patch("financedb.ingest.datetime", BeforeMondayRelease),
              patch("financedb.storage.timestamp", return_value="2026-12-07T04:00:00Z")):
            started = browser.post(REFRESH, json={"dataset_id": name})
            self.assertEqual(started.status_code, 202, started.text)
            result = self.wait_for_refresh(browser, name, "complete")

        self.assertIsNone(result[name]["start"])
        self.assertIsNone(result[name]["end"])
        self.assertEqual(result[name]["retention"], "current_membership")
        self.assertEqual(calls, [(directory, {}), (name, {"ts_code": board})])
        rows = manager.store.query_rows(profiles[name], code=board)["rows"]
        self.assertEqual([row["con_code"] for row in rows], ["000002.SZ"])
        snapshots = {row["dataset_id"]: row for row in browser.get(FRESHNESS).json()["snapshot_tables"]}
        self.assertEqual((snapshots[name]["status"], snapshots[name]["last_snapshot_date"]), ("fresh", "2026-12-07"))

    def test_snapshot_expected_date_uses_enabled_category_schedule(self):
        name = "fund_basic"
        self.use_snapshot_profiles(name)
        manager = self.manager()
        category = self.profiles[name]["category"]
        manager.mark_initialized_categories(categories=[category])
        self.seed_snapshot(manager, name, date(2026, 12, 2))
        browser = self.browser(manager)
        self.register(browser)

        class BeforeCategoryRelease(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 7, 8, tzinfo=tz)

        with (patch("financedb.ops.datetime", BeforeCategoryRelease),
              patch("financedb.ops.timestamp", return_value="2026-12-07T00:00:00Z")):
            response = browser.put("/ops/category-schedules", json={
                "category": category, "enabled": True, "time": "10:00",
            })
            self.assertEqual(response.status_code, 200, response.text)
            stale, = browser.get(FRESHNESS).json()["stale_tables"]
            self.assertEqual(stale["expected_date"], "2026-12-06")

        stale, = browser.get(FRESHNESS).json()["stale_tables"]
        self.assertEqual(stale["expected_date"], "2026-12-07")

    def test_index_snapshot_must_be_synced_after_the_due_days_release(self):
        name = "index_basic"
        self.use_snapshot_profiles(name)
        manager = self.manager()
        manager.mark_initialized_categories(categories=[self.profiles[name]["category"]])
        browser = self.browser(manager)
        self.register(browser)
        day = date(2026, 12, 7)
        calls = []

        class Client:
            def query(client, profile, params, *, cancelled):
                calls.append(params["market"])
                return [] if params["market"] == "SW" else [self.snapshot_row(name, params)]

        class BeforeIndexPublication(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 7, 17, 59, tzinfo=tz)

        with patch("financedb.ops.datetime", AfterDailyCutoff):
            with (patch("financedb.ingest.datetime", BeforeIndexPublication),
                  patch("financedb.storage.timestamp", return_value="2026-12-07T18:01:00+08:00")):
                original = run_ingestion(manager.store, self.profiles, [name], client=Client(),
                                         today=day, mode="incremental")
            self.assertEqual(original["status"], "complete")
            self.assertCountEqual(calls, ["CSI", "SSE", "SZSE", "SW"])
            calls.clear()
            self.seed_snapshot(manager, name, day, omit_last=True, receipt_time="18:15:00")
            stale, = browser.get(FRESHNESS).json()["stale_tables"]
            self.assertEqual(stale["expected_date"], day.isoformat())
            self.assertEqual(stale["last_snapshot_date"], day.isoformat())
            self.assertEqual(stale["last_snapshot_at"], "2026-12-07T17:59:00+08:00")

            with (patch("financedb.ingest.datetime", AfterDailyCutoff),
                  patch("financedb.storage.timestamp", return_value="2026-12-07T22:00:00+08:00")):
                result = run_ingestion(manager.store, self.profiles, [name], client=Client(),
                                       today=day, mode="incremental")
            self.assertEqual(result["status"], "complete")
            self.assertEqual(calls, ["SW"])
            report = browser.get(FRESHNESS).json()
            self.assertEqual(report["fresh"], 1)
            self.assertFalse(report["stale_tables"])

    def test_empty_index_refresh_does_not_certify_previous_release(self):
        name = "index_basic"
        self.use_snapshot_profiles(name)

        class Client:
            def query(self, profile, params, *, cancelled):
                return []

        manager = self.manager(client=Client())
        manager.set_token("fixture-job-token")
        manager.mark_initialized_categories(categories=[self.profiles[name]["category"]])
        self.seed_snapshot(manager, name, date(2026, 12, 7), receipt_time="17:59:00")
        browser = self.browser(manager)
        self.register(browser)
        with (patch("financedb.ops.datetime", AfterDailyCutoff),
              patch("financedb.storage.timestamp", return_value="2026-12-07T22:00:00+08:00")):
            response = browser.post(REFRESH, json={"dataset_id": name})
            self.assertEqual(response.status_code, 202, response.text)
            self.wait_for_refresh(browser, name, "partial")
            stale, = browser.get(FRESHNESS).json()["stale_tables"]
        self.assertEqual(stale["last_snapshot_at"], "2026-12-07T17:59:00+08:00")

    def test_table_refresh_completes_snapshot_when_business_date_does_not_change(self):
        name = "fund_basic"
        self.use_snapshot_profiles(name)
        calls = []

        class Client:
            def query(client, profile, params, *, cancelled):
                self.assertEqual(profile["id"], name)
                calls.append(tuple(sorted(params.items())))
                return [self.snapshot_row(name, params)]

        manager = self.manager(client=Client())
        manager.set_token("fixture-job-token")
        manager.mark_initialized_categories(categories=[self.profiles[name]["category"]])
        self.seed_snapshot(manager, name, date(2026, 12, 2))
        browser = self.browser(manager)
        self.register(browser)
        previous, = browser.get(FRESHNESS).json()["stale_tables"]
        self.assertEqual(previous["dataset_id"], name)
        self.assertEqual(previous["max_date"], SNAPSHOT_DATES[name])

        current = BeforeMondayRelease.now().date()
        with patch("financedb.storage.timestamp", return_value=f"{current.isoformat()}T12:00:00+08:00"):
            started = browser.post(REFRESH, json={"dataset_id": name})
            self.assertEqual(started.status_code, 202, started.text)
            self.wait_for_refresh(browser, name, "complete")

        expected = list(plan_partitions(manager.store, self.profiles[name], mode="incremental", today=current))
        self.assertCountEqual(calls, [tuple(sorted(partition.params.items())) for partition in expected])
        report = browser.get(FRESHNESS).json()
        self.assertFalse(report["stale_tables"])
        latest, = report["snapshot_tables"]
        self.assertEqual(latest["last_snapshot_date"], current.isoformat())
        self.assertEqual(latest["max_date"], previous["max_date"])

    def test_detection_and_refresh_require_admin_and_refresh_checks_origin(self):
        manager = self.manager()
        browser = self.browser(manager)
        payload = {"dataset_id": "daily"}
        self.assertEqual(browser.get(FRESHNESS).status_code, 401)
        self.assertEqual(browser.post(REFRESH, json=payload).status_code, 401)
        self.register(browser)
        rejected = browser.post(REFRESH, headers={"Origin": "https://elsewhere.test"}, json=payload)
        self.assertEqual(rejected.status_code, 403, rejected.text)
        self.register(browser, MEMBER)
        self.assertEqual(browser.get(FRESHNESS).status_code, 403)
        self.assertEqual(browser.post(REFRESH, json=payload).status_code, 403)

    def test_different_table_refreshes_run_together_and_keep_their_own_progress(self):
        names = ("daily", "daily_basic")
        entered = {name: Event() for name in names}
        release = {name: Event() for name in names}
        calls = []

        class Client:
            def query(self, profile, params, *, cancelled):
                name = profile["id"]
                calls.append((name, params["trade_date"]))
                entered[name].set()
                deadline = monotonic() + 10
                while not cancelled() and not release[name].wait(0.02):
                    if monotonic() >= deadline:
                        raise AssertionError(f"test did not release {name}")
                return [{"ts_code": "000001.SZ", "trade_date": params["trade_date"]}]

        manager = self.manager(client=Client())
        for gate in release.values():
            self.addCleanup(gate.set)
        manager.set_token("fixture-job-token")
        manager.mark_initialized_categories(categories=[CATEGORY])
        self.seed_calendar(manager)
        for name in names:
            self.write_date(manager, name, "20261202")
        browser = self.browser(manager)
        self.register(browser)

        rejected = browser.post(REFRESH, json={"dataset_id": "hk_daily"})
        self.assertEqual(rejected.status_code, 422, rejected.text)
        for name in names:
            started = browser.post(REFRESH, json={"dataset_id": name})
            self.assertEqual(started.status_code, 202, started.text)
            self.assertTrue(entered[name].wait(3), name)
        active = self.refresh_jobs(browser)
        self.assertEqual(set(active), set(names))
        self.assertTrue(all(job["status"] == "running" for job in active.values()))
        self.assertNotEqual(active["daily"]["id"], active["daily_basic"]["id"])
        for name in names:
            self.assertEqual(active[name]["mode"], "incremental")
            self.assertEqual([entry["dataset_id"] for entry in active[name]["datasets"]], [name])
        duplicate = browser.post(REFRESH, json={"dataset_id": "daily"})
        self.assertEqual(duplicate.status_code, 409, duplicate.text)

        stopped = browser.post("/ops/jobs/stop", params={"job_id": active["daily"]["id"]})
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertEqual(self.wait_for_refresh(browser, "daily", "cancelled")["daily_basic"]["status"], "running")
        release["daily_basic"].set()
        completed = self.wait_for_refresh(browser, "daily_basic", "complete")
        self.assertGreater(completed["daily_basic"]["datasets"][0]["rows"], 0)
        self.assertEqual(manager.store.dataset_date_coverage("daily_basic")["max_date"], "2026-12-04")
        self.assertEqual(max(day for name, day in calls if name == "daily_basic"), "20261204")
        stale = {row["dataset_id"] for row in browser.get(FRESHNESS).json()["stale_tables"]}
        self.assertIn("daily", stale)
        self.assertNotIn("daily_basic", stale)
        fresh = browser.post(REFRESH, json={"dataset_id": "daily_basic"})
        self.assertEqual(fresh.status_code, 409, fresh.text)

    def test_empty_latest_response_remains_stale_and_can_be_retried_the_same_day(self):
        name = "daily"
        self.profiles[name]["request"]["incremental_days"] = 1
        calls = []

        class Client:
            def query(self, profile, params, *, cancelled):
                calls.append(params["trade_date"])
                if len(calls) == 1:
                    return []
                return [{"ts_code": "000001.SZ", "trade_date": params["trade_date"]}]

        manager = self.manager(client=Client())
        manager.set_token("fixture-job-token")
        manager.mark_initialized_categories(categories=[CATEGORY])
        self.seed_calendar(manager)
        self.write_date(manager, name, "20261203")
        browser = self.browser(manager)
        self.register(browser)
        for status in ("partial", "complete"):
            started = browser.post(REFRESH, json={"dataset_id": name})
            self.assertEqual(started.status_code, 202, started.text)
            self.wait_for_refresh(browser, name, status)

        self.assertEqual(calls, ["20261204", "20261204"])
        self.assertEqual(manager.store.dataset_date_coverage(name)["max_date"], "2026-12-04")
