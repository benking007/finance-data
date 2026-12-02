from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb.catalog import load_profiles
from financedb.ops import (
    ACTIVE, CATEGORY_OPERATION, DEFAULT_SCHEDULE, FAST_INCREMENTAL, LOCAL_ZONE, SLOW_INCREMENTAL,
    US_CATEGORY, US_DAILY, US_FINANCIAL, US_FINANCIAL_WEEKLY, JobManager,
)
from financedb.web import create_app


ORIGIN = "http://127.0.0.1:8765"
FUNDAMENTALS = "量化因子库"
HK = "港股数据"


class Clock(datetime):
    current = datetime(2026, 12, 2, 6, 30, tzinfo=LOCAL_ZONE)

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


class IncrementalLanesTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.directory = Path(directory)
        self.url = f"sqlite:///{self.directory / 'lanes.sqlite3'}"
        profiles = load_profiles()
        selected = ("us_daily", "us_income", "hk_daily", "factor_list", "factor_value")
        self.profiles = {name: profiles[name] | {"request": {"strategy": "date"}} for name in selected}
        self.enterContext(patch.dict("os.environ", {"TUSHARE_TOKEN": ""}))
        self.enterContext(patch("financedb.ops.load_profiles", return_value=self.profiles))
        self.enterContext(patch("financedb.ops.datetime", Clock))
        self.enterContext(patch("financedb.ops.timestamp", side_effect=lambda: Clock.current.isoformat()))

    def manager(self, runner, *, configure_token=True):
        manager = JobManager(self.url, runner=runner, client_factory=lambda _: object())
        self.addCleanup(manager.close)
        if configure_token:
            manager.set_token("fixture-scheduler-token")
        return manager

    def state_when(self, get_state, predicate):
        deadline = monotonic() + 4
        while monotonic() < deadline:
            state = get_state()
            if predicate(state):
                return state
            sleep(0.01)
        self.fail(f"Expected job state was not reached: {get_state()}")

    def test_scheduled_us_daily_runs_while_slow_hk_is_active_and_stops_are_independent(self):
        Clock.current = datetime(2026, 12, 2, 6, 30, tzinfo=LOCAL_ZONE)
        slow_entered, factor_entered = Event(), Event()
        release = Event()

        def runner(store, profiles, datasets, *, progress, cancelled, **kwargs):
            for dataset in datasets:
                progress({"event": "dataset_started", "dataset_id": dataset})
            entered = slow_entered if "hk_daily" in datasets else factor_entered if "factor_value" in datasets else None
            if entered:
                entered.set()
                deadline = monotonic() + 4
                while not cancelled() and monotonic() < deadline and not release.wait(0.01):
                    pass
            status = "cancelled" if cancelled() else "complete"
            for dataset in datasets:
                progress({"event": "dataset_finished", "dataset_id": dataset, "status": status})
            return {"status": status}

        manager = self.manager(runner)
        self.addCleanup(release.set)
        browser = self.enterContext(TestClient(
            create_app(self.url, job_manager=manager, accounts_path=str(self.directory / "accounts.sqlite3")),
            base_url=ORIGIN, headers={"Origin": ORIGIN}, client=("127.0.0.1", 49000),
        ))
        response = browser.post("/auth/register", json={"username": "lanes-admin", "password": "fixture-lanes-password"})
        self.assertEqual(response.status_code, 200, response.text)

        manager.set_category_schedule(category=US_DAILY, enabled=True, time="06:40")
        slow = manager.start_category_job(category=HK)
        self.assertEqual(slow["lane"], SLOW_INCREMENTAL)
        self.assertTrue(slow_entered.wait(2))
        Clock.current = datetime(2026, 12, 2, 6, 41, tzinfo=LOCAL_ZONE)
        manager._check_schedule()

        def state():
            response = browser.get("/ops/state")
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        concurrent = self.state_when(state, lambda value: any(
            job["lane"] == FAST_INCREMENTAL and job["status"] == "complete" for job in value["incremental_jobs"]
        ))
        jobs = {job["lane"]: job for job in concurrent["incremental_jobs"]}
        daily = jobs[FAST_INCREMENTAL]
        self.assertEqual(daily["scheduled_categories"], {US_DAILY: "2026-12-02"})
        self.assertEqual([group["name"] for group in daily["categories"]], [US_DAILY])
        self.assertEqual(jobs[SLOW_INCREMENTAL]["id"], slow["id"])
        self.assertIn(jobs[SLOW_INCREMENTAL]["status"], ACTIVE)

        factor = manager.start_category_job(category=FUNDAMENTALS)
        self.assertTrue(factor_entered.wait(2))
        response = browser.post("/ops/jobs/stop", params={"job_id": slow["id"]})
        self.assertEqual(response.status_code, 200, response.text)
        after = self.state_when(state, lambda value: [entry["id"] for entry in value["active_jobs"]] == [factor["id"]])
        self.assertEqual({entry["id"]: entry["status"] for entry in after["history"]}[slow["id"]], "cancelled")
        self.assertEqual(after["incremental_job"]["id"], factor["id"])
        release.set()
        self.state_when(state, lambda value: not value["active_jobs"])

    def test_legacy_us_schedule_persists_three_plans_and_weekly_window_runs_once(self):
        Clock.current = datetime(2026, 12, 4, 6, 30, tzinfo=LOCAL_ZONE)
        calls = []

        def runner(store, profiles, datasets, *, start, end, progress, **kwargs):
            calls.append((tuple(datasets), start, end))
            for dataset in datasets:
                progress({"event": "dataset_finished", "dataset_id": dataset, "status": "complete"})
            return {"status": "complete"}

        legacy = self.manager(runner, configure_token=False)
        legacy.store.write_operation(CATEGORY_OPERATION, {"plans": {
            US_CATEGORY: DEFAULT_SCHEDULE | {"enabled": True, "time": "03:30",
                                             "enabled_since": Clock.current.isoformat()},
        }, "runs": {}})
        legacy.close()
        restored = self.manager(runner)

        def schedules(manager):
            return {plan["category"]: plan for plan in manager.state()["category_schedules"]}

        plans = schedules(restored)
        self.assertNotIn(US_CATEGORY, plans)
        for key, time, lane in ((US_DAILY, "06:40", FAST_INCREMENTAL), (US_FINANCIAL, "07:00", SLOW_INCREMENTAL),
                                (US_FINANCIAL_WEEKLY, "07:00", SLOW_INCREMENTAL)):
            self.assertEqual((plans[key]["enabled"], plans[key]["time"], plans[key]["lane"]), (True, time, lane))
        weekly = plans[US_FINANCIAL_WEEKLY]
        self.assertEqual((weekly["cadence"], weekly["weekdays"], weekly["next_run"]),
                         ("weekly", [5], "2026-12-05T07:00:00+08:00"))
        for key in (US_DAILY, US_FINANCIAL):
            restored.set_category_schedule(category=key, enabled=False, time=plans[key]["time"])
        Clock.current = datetime(2026, 12, 4, 7, 1, tzinfo=LOCAL_ZONE)
        restored._check_schedule()
        self.assertEqual(calls, [])
        Clock.current = datetime(2026, 12, 5, 7, 1, tzinfo=LOCAL_ZONE)
        restored._check_schedule()
        self.state_when(restored.state, lambda state: any(job["status"] == "complete" for job in state["incremental_jobs"]))
        datasets, first, last = calls[0]
        self.assertEqual(datasets, ("us_income",))
        self.assertEqual(last, date(2026, 12, 4))
        self.assertEqual((last - first).days + 1, 430)
        self.assertEqual(schedules(restored)[US_FINANCIAL_WEEKLY]["last_target"], "2026-12-05")
        restored.close()

        restarted = self.manager(runner)
        restarted._check_schedule()
        self.assertEqual(len(calls), 1)
        self.assertEqual(schedules(restarted)[US_FINANCIAL_WEEKLY]["next_run"], "2026-12-12T07:00:00+08:00")


if __name__ == "__main__":
    unittest.main()
