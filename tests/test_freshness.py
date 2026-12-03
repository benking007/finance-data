from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb.catalog import load_profiles
from financedb.freshness import inspect_freshness
from financedb.ops import LOCAL_ZONE, JobManager
from financedb.web import create_app


ORIGIN = "http://127.0.0.1:8765"
ADMIN = {"username": "freshness-admin", "password": "fixture-admin-password"}
MEMBER = {"username": "freshness-reader", "password": "fixture-reader-password"}
FRESHNESS = "/ops/freshness"
REFRESH = "/ops/jobs/table-refresh"
CATEGORY = "股票数据"


class BeforeMondayRelease(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 7, 12, tzinfo=tz)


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
        self.assertFalse(report.json()["stale_tables"])
        manager.mark_initialized_categories(categories=[CATEGORY])
        report = browser.get(FRESHNESS).json()

        self.assertGreaterEqual(report["checked"], 2)
        self.assertGreaterEqual(report["unknown"], 2)
        stale = {row["dataset_id"]: row for row in report["stale_tables"]}
        self.assertEqual(set(stale), {"daily", "adj_factor"})
        self.assertEqual(stale["daily"]["max_date"], "2026-12-02")
        self.assertEqual(stale["daily"]["expected_date"], "2026-12-04")
        self.assertIsNone(stale["adj_factor"]["max_date"])
        self.assertTrue(stale["daily"]["reason"])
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
