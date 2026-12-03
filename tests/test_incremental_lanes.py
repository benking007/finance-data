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


class BlockingIncrementalRunner:
    def __init__(self, *keys):
        self.entered = {key: Event() for key in keys}
        self.release = {key: Event() for key in keys}

    def __call__(self, store, profiles, datasets, *, start, progress, cancelled, **kwargs):
        dataset, = datasets
        key = (dataset, start is not None)
        progress({"event": "dataset_started", "dataset_id": dataset})
        progress({"event": "partition_progress", "dataset_id": dataset, "completed": 1,
                  "rows": 30 if dataset == "hk_daily" else 70})
        self.entered[key].set()
        deadline = monotonic() + 8
        while not cancelled() and monotonic() < deadline and not self.release[key].wait(0.02):
            pass
        status = "cancelled" if cancelled() else "complete" if self.release[key].is_set() else "failed"
        progress({"event": "dataset_finished", "dataset_id": dataset, "status": status})
        return {"status": status}

    def release_all(self):
        for event in self.release.values():
            event.set()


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

    def manager(self, runner, *, configure_token=True, use_default_client=False):
        manager = JobManager(self.url, runner=runner, client_factory=None if use_default_client else lambda _: object())
        self.addCleanup(manager.close)
        if configure_token:
            manager.set_token("fixture-scheduler-token")
        return manager

    def browser(self, manager):
        browser = self.enterContext(TestClient(
            create_app(self.url, job_manager=manager, accounts_path=str(self.directory / "accounts.sqlite3")),
            base_url=ORIGIN, headers={"Origin": ORIGIN}, client=("127.0.0.1", 49000),
        ))
        registered = browser.post("/auth/register", json={"username": "lanes-admin", "password": "fixture-lanes-password"})
        self.assertEqual(registered.status_code, 200, registered.text)
        return browser

    def state_when(self, get_state, predicate):
        deadline = monotonic() + 4
        while monotonic() < deadline:
            state = get_state()
            if predicate(state):
                return state
            sleep(0.01)
        self.fail(f"Expected job state was not reached: {get_state()}")

    def test_scheduled_us_daily_runs_while_slow_hk_is_active_and_stops_are_independent(self):
        Clock.current = datetime(2026, 12, 2, 9, 20, tzinfo=LOCAL_ZONE)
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
        browser = self.browser(manager)

        manager.set_category_schedule(category=US_DAILY, enabled=True, time="09:30")
        slow = manager.start_category_job(category=HK)
        self.assertEqual(slow["lane"], SLOW_INCREMENTAL)
        self.assertTrue(slow_entered.wait(2))
        Clock.current = datetime(2026, 12, 2, 9, 31, tzinfo=LOCAL_ZONE)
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

    def test_manual_slow_jobs_run_together_and_share_quota(self):
        Clock.current = datetime(2026, 12, 2, 6, 30, tzinfo=LOCAL_ZONE)
        hk_key, us_key = ("hk_daily", False), ("us_income", False)
        runner = BlockingIncrementalRunner(hk_key, us_key)
        client_factory = self.enterContext(patch("financedb.ops.TushareClient", side_effect=lambda *args, **kwargs: object()))
        manager = self.manager(runner, use_default_client=True)
        self.addCleanup(runner.release_all)
        browser = self.browser(manager)

        for category, key in ((HK, hk_key), (US_FINANCIAL, us_key)):
            response = browser.post("/ops/category-jobs", json={"category": category})
            self.assertEqual(response.status_code, 202, response.text)
            self.assertTrue(runner.entered[key].wait(2), category)

        concurrent = browser.get("/ops/state").json()
        jobs = {job["category"]: job for job in concurrent["incremental_jobs"] if job["status"] in ACTIVE}
        self.assertEqual(set(jobs), {HK, US_FINANCIAL})
        self.assertEqual({job["id"] for job in concurrent["active_jobs"]}, {job["id"] for job in jobs.values()})
        self.assertEqual({job["lane"] for job in jobs.values()}, {SLOW_INCREMENTAL})
        self.assertEqual({category: job["categories"][0]["rows"] for category, job in jobs.items()},
                         {HK: 30, US_FINANCIAL: 70})
        cards = {plan["category"]: plan for plan in concurrent["category_schedules"]}
        self.assertEqual(cards[HK]["active_job_id"], jobs[HK]["id"])
        self.assertEqual(cards[US_FINANCIAL]["active_job_id"], jobs[US_FINANCIAL]["id"])
        self.assertTrue(cards[US_FINANCIAL_WEEKLY]["start_blocked"])
        self.assertFalse(cards[FUNDAMENTALS]["start_blocked"])
        for category in (HK, US_FINANCIAL_WEEKLY):
            response = browser.post("/ops/category-jobs", json={"category": category})
            self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(browser.post("/ops/jobs/stop").status_code, 409)

        first, second = client_factory.call_args_list
        self.assertIs(first.kwargs["limiter"], second.kwargs["limiter"])
        self.assertEqual([call.kwargs["quota_lane"] for call in (first, second)], ["incremental_slow"] * 2)

        stopped = browser.post("/ops/jobs/stop", params={"job_id": jobs[HK]["id"]})
        self.assertEqual(stopped.status_code, 200, stopped.text)
        after = self.state_when(manager.state, lambda state: len(state["active_jobs"]) == 1)
        self.assertEqual(after["active_jobs"][0]["id"], jobs[US_FINANCIAL]["id"])
        runner.release[us_key].set()
        final = self.state_when(manager.state, lambda state: not state["active_jobs"])
        self.assertEqual({job["id"]: job["status"] for job in final["history"]},
                         {jobs[HK]["id"]: "cancelled", jobs[US_FINANCIAL]["id"]: "complete"})

    def test_due_slow_categories_skip_busy_scopes_without_blocking_others(self):
        Clock.current = datetime(2026, 12, 5, 6, 30, tzinfo=LOCAL_ZONE)
        hk_key, us_key, weekly_key = ("hk_daily", False), ("us_income", False), ("us_income", True)
        runner = BlockingIncrementalRunner(hk_key, us_key, weekly_key)
        manager = self.manager(runner)
        self.addCleanup(runner.release_all)
        for category in (HK, US_FINANCIAL_WEEKLY):
            manager.set_category_schedule(category=category, enabled=True, time="06:40")
        daily = manager.start_category_job(category=US_FINANCIAL)
        self.assertTrue(runner.entered[us_key].wait(2))

        Clock.current = datetime(2026, 12, 5, 6, 41, tzinfo=LOCAL_ZONE)
        manager._check_schedule()
        self.assertTrue(runner.entered[hk_key].wait(2))
        concurrent = manager.state()
        jobs = {job["category"]: job for job in concurrent["active_jobs"]}
        self.assertEqual(set(jobs), {US_FINANCIAL, HK})
        self.assertEqual(jobs[HK]["scheduled_categories"], {HK: "2026-12-05"})
        plans = {plan["category"]: plan for plan in concurrent["category_schedules"]}
        self.assertTrue(plans[US_FINANCIAL_WEEKLY]["queued"])
        self.assertTrue(plans[US_FINANCIAL_WEEKLY]["start_blocked"])
        self.assertFalse(runner.entered[weekly_key].is_set())

        manager.stop_job(expected_job_id=daily["id"])
        self.state_when(manager.state, lambda state: daily["id"] not in {job["id"] for job in state["active_jobs"]})
        manager._check_schedule()
        self.assertTrue(runner.entered[weekly_key].wait(2))
        concurrent = manager.state()
        jobs = {job["category"]: job for job in concurrent["active_jobs"]}
        self.assertEqual(set(jobs), {HK, US_FINANCIAL_WEEKLY})
        self.assertEqual(jobs[US_FINANCIAL_WEEKLY]["scheduled_categories"], {US_FINANCIAL_WEEKLY: "2026-12-05"})
        runner.release_all()
        final = self.state_when(manager.state, lambda state: not state["active_jobs"])
        plans = {plan["category"]: plan for plan in final["category_schedules"]}
        self.assertEqual(plans[HK]["last_target"], "2026-12-05")
        self.assertEqual(plans[US_FINANCIAL_WEEKLY]["last_target"], "2026-12-05")

    def test_restart_recovers_each_slow_category(self):
        Clock.current = datetime(2026, 12, 2, 6, 30, tzinfo=LOCAL_ZONE)
        runner = BlockingIncrementalRunner()
        original = self.manager(runner, configure_token=False)
        latest = {"id": "running-hk", "mode": "incremental", "lane": SLOW_INCREMENTAL, "status": "running",
                  "trigger": "category_schedule", "category": HK, "scheduled_categories": {HK: "2026-12-02"},
                  "started_at": "2026-12-02T05:30:00+08:00", "finished_at": None, "message": None}
        older = latest | {"id": "running-us", "category": US_FINANCIAL,
                          "scheduled_categories": {US_FINANCIAL: "2026-12-02"}, "started_at": "2026-12-02T05:20:00+08:00"}
        original.store.write_operation("job_history", [latest, older])
        original.close()

        restored = self.manager(runner, configure_token=False)
        state = restored.state()
        self.assertEqual(state["active_jobs"], [])
        self.assertEqual({job["id"]: job["status"] for job in state["history"]},
                         {latest["id"]: "interrupted", older["id"]: "interrupted"})
        plans = {plan["category"]: plan for plan in state["category_schedules"]}
        for job in (latest, older):
            plan = plans[job["category"]]
            self.assertEqual(plan["last_status"], "interrupted")
            self.assertEqual(plan["last_started_at"], job["started_at"])
            self.assertIsNone(plan["last_target"])

    def test_saved_us_daily_schedule_obeys_the_publication_cutoff(self):
        Clock.current = datetime(2026, 12, 2, 9, 29, tzinfo=LOCAL_ZONE)
        runner = BlockingIncrementalRunner(("us_daily", False))
        self.addCleanup(runner.release_all)
        initial = self.manager(runner, configure_token=False)
        initial.store.write_operation(CATEGORY_OPERATION, {"plans": {
            US_DAILY: DEFAULT_SCHEDULE | {"enabled": True, "time": "06:40", "enabled_since": "2026-12-02T05:00:00+08:00"},
        }, "runs": {}})
        initial.close()

        restored = self.manager(runner)
        plan = next(plan for plan in restored.state()["category_schedules"] if plan["category"] == US_DAILY)
        self.assertEqual((plan["time"], plan["next_run"]), ("09:30", "2026-12-02T09:30:00+08:00"))
        restored._check_schedule()
        self.assertFalse(runner.entered[("us_daily", False)].is_set())
        with self.assertRaisesRegex(ValueError, "09:30"):
            restored.set_category_schedule(category=US_DAILY, enabled=True, time="09:29")

        Clock.current = datetime(2026, 12, 2, 9, 30, tzinfo=LOCAL_ZONE)
        restored._check_schedule()
        self.assertTrue(runner.entered[("us_daily", False)].wait(2))
        runner.release_all()
        self.state_when(restored.state, lambda state: not state["active_jobs"])
        self.assertEqual(restored.store.read_operation(CATEGORY_OPERATION)["plans"][US_DAILY]["time"], "06:40")
        later = restored.set_category_schedule(category=US_DAILY, enabled=True, time="10:15")
        self.assertEqual(later["time"], "10:15")

    def test_category_schedule_waits_for_publication_of_selected_datasets(self):
        Clock.current = datetime(2026, 12, 2, 22, 39, tzinfo=LOCAL_ZONE)
        profiles = load_profiles()
        stock = profiles["ths_hot"]["category"]
        self.profiles["ths_hot"] = profiles["ths_hot"]
        self.profiles["daily_basic"] = profiles["daily_basic"] | {"request": {
            "strategy": "date", "incremental_include_today": True, "incremental_release_time": "23:00",
        }}
        key = ("ths_hot", False)
        runner = BlockingIncrementalRunner(key)
        self.addCleanup(runner.release_all)
        initial = self.manager(runner, configure_token=False)
        initial.store.write_operation(CATEGORY_OPERATION, {"plans": {
            stock: DEFAULT_SCHEDULE | {"enabled": True, "time": "21:30", "datasets": ["ths_hot"],
                                       "enabled_since": "2026-12-02T21:00:00+08:00"},
        }, "runs": {}})
        initial.close()

        restored = self.manager(runner)
        plan = next(plan for plan in restored.state()["category_schedules"] if plan["category"] == stock)
        self.assertEqual((plan["time"], plan["next_run"]), ("22:40", "2026-12-02T22:40:00+08:00"))
        restored._check_schedule()
        self.assertFalse(runner.entered[key].is_set())

        Clock.current = datetime(2026, 12, 2, 22, 40, tzinfo=LOCAL_ZONE)
        restored._check_schedule()
        self.assertTrue(runner.entered[key].wait(2))
        runner.release_all()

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
        for key, time, lane in ((US_DAILY, "09:30", FAST_INCREMENTAL), (US_FINANCIAL, "07:00", SLOW_INCREMENTAL),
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
