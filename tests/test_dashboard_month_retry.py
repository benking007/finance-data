"""Resume the pre-upgrade November M2 gap through the real workbench and SQLite checkpoints."""

from contextlib import closing
from datetime import date, datetime
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from financedb import dashboard_check, dashboard_repair as repair
from financedb.catalog import load_profiles
from financedb.dashboard_data import GOLD_CODE
from financedb.ops import JobManager
from financedb.storage import Store
from tests.test_dashboard_repair_checks import DATES, END, OPEN, fixture


SINGLE = {"m": "202611"}
RANGE = {"start_m": "202611", "end_m": "202611"}
GOLD = "五只股票指数均有收盘，黄金 GMT 日期未对齐（共 126 天，最近为 2026-11-06，含 125 个周五）。"
MISSING = "M2 同比 缺 1 个月的数据，最近缺少 2026-11。"
WAITING = {"dataset": "cn_m", "month": "2026-11"}


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 15, 20, 44, tzinfo=tz)


class MoneySource:
    def __init__(self):
        self.requests = []
        self.single = []
        self.history = []

    def query(self, profile, params, *, cancelled):
        self.requests.append(dict(params))
        if profile["id"] != "cn_m":
            raise AssertionError(f"Unexpected source request for {profile['id']}")
        if params == SINGLE:
            return self.single
        return [] if params else self.history


class DashboardMonthRetryTest(unittest.TestCase):
    def setUp(self):
        self.url = f"sqlite:///{self.enterContext(TemporaryDirectory())}/retry.sqlite3"
        self.enterContext(patch.dict("os.environ", {"TUSHARE_TOKEN": ""}))
        self.enterContext(patch.object(JobManager, "_watch_schedule", return_value=None))
        self.enterContext(patch("financedb.ops.datetime", Clock))
        self.source = MoneySource()
        self.enterContext(patch("financedb.official_sources.RoutingClient", return_value=self.source))
        rows = fixture()
        rows["cn_m"].pop()
        rows["fx_daily"] = [r for r in rows["fx_daily"]
                            if (r["ts_code"], r["trade_date"]) != (GOLD_CODE, "20261204")]
        rows["global_asset_daily"] = [
            {"trade_date": d.isoformat(), "ts_code": code, "close": 101}
            for d in DATES for code in ("OIL", "BTCUSD") if code == "BTCUSD" or d.weekday() < 5]
        rows["moneyflow_ind_dc"] = [
            {"trade_date": day, "ts_code": "BK0001", "content_type": "行业", "net_amount": 0} for day in OPEN]
        profiles = load_profiles()
        with closing(Store(self.url)) as store:
            store.initialize()
            for key, values in rows.items():
                store.apply_business_rows(profiles[key], values)
            self.seed_legacy_checkpoint(store)

    def seed_legacy_checkpoint(self, store):
        steps = {step.dataset: step for step in repair.plan(END)}
        self.done = sorted(steps.keys() - {"cn_m"})
        self.revisions = {key: f"{n:032x}" for n, key in enumerate(steps, 1)}
        internal = {"trade_cal", "us_tradecal", "stock_basic", "daily_basic", "index_weight", "index_member_all"}
        self.notified = sorted(set(self.done) - internal)
        self.notice = {"id": "b" * 32, "datasets": {
            key: {"id": self.revisions[key], "start": steps[key].start.isoformat(), "end": steps[key].end.isoformat()}
            for key in self.notified}}
        store.write_operation(repair.NOTICE, self.notice)
        # Old checkpoints have a combined issues list and no waiting_for_source field.
        store.write_operation(repair.OPERATION, {
            "id": "a" * 32, "lane": repair.LANE, "trigger": repair.LANE, "status": "partial",
            "start": steps["index_daily"].start.isoformat(), "end": END.isoformat(),
            "started_at": "2026-12-15T10:00:00Z", "finished_at": "2026-12-15T11:00:00Z",
            "repair": {"done": self.done, "generation": {"cn_m": 2}, "revisions": self.revisions,
                       "notified": self.notified, "total": 22, "checked": False, "current": "部分数据待补齐",
                       "issues": [GOLD, MISSING]}})

    def manager(self):
        manager = JobManager(self.url, client_factory=lambda _: self.source)
        manager.set_token("offline-fixture-token")
        return manager

    def finish(self, manager, lane=repair.LANE):
        worker = manager._runs[lane].worker
        worker.join(10)
        self.assertFalse(worker.is_alive())
        return manager.state()[lane]

    def assert_finished(self, manager, state):
        self.assertEqual((state["status"], state["completed"], state["total"]), ("complete", 22, 22), state)
        self.assertIsNone(state["waiting_for_source"])
        self.assertFalse(state["blockers"])
        self.assertTrue(any("黄金" in item for item in state["warnings"]))
        self.assertEqual(manager.store.row_count("cn_m"), 61)
        saved = manager.store.read_operation(repair.OPERATION)["repair"]
        notice = manager.store.read_operation(repair.NOTICE)
        self.assertTrue(saved["checked"])
        self.assertCountEqual(saved["done"], [*self.done, "cn_m"])
        self.assertCountEqual(saved["notified"], [*self.notified, "cn_m"])
        self.assertNotEqual(notice["id"], self.notice["id"])
        self.assertEqual(notice["datasets"]["cn_m"]["id"], saved["revisions"]["cn_m"])
        self.assertNotEqual(saved["revisions"]["cn_m"], self.revisions["cn_m"])
        for key in self.done:
            self.assertEqual(saved["revisions"][key], self.revisions[key])
        for key in self.notified:
            self.assertEqual(notice["datasets"][key], self.notice["datasets"][key])

    def test_only_november_retries_after_three_empty_answers_and_restart(self):
        with closing(self.manager()) as manager:
            old = manager.state()["dashboard_repair"]
            self.assertEqual((old["completed"], old["total"]), (20, 22))
            self.assertEqual((old["warnings"], old["blockers"]), ([GOLD], [MISSING]))
            with patch.object(manager, "_hold_dataset", wraps=manager._hold_dataset) as gate:
                manager.start_dashboard_repair()
                state = self.finish(manager)
                self.assertEqual([call.args[1] for call in gate.call_args_list], ["cn_m"])
            self.assertEqual(self.source.requests, [SINGLE, RANGE, {}])
            self.assertEqual((state["status"], state["completed"], state["total"]), ("partial", 20, 22), state)
            self.assertEqual(state["waiting_for_source"], WAITING)
            self.assertTrue(any("黄金" in item for item in state["warnings"]))
            self.assertFalse(any("黄金" in item for item in state["blockers"]))
            self.assertTrue(any("2026-11" in item for item in state["blockers"]))
            saved = manager.store.read_operation(repair.OPERATION)["repair"]
            self.assertEqual((saved["done"], saved["notified"]), (self.done, self.notified))
            self.assertGreater(saved["generation"]["cn_m"], 2)
            self.assertEqual(manager.store.row_count("cn_m"), 60)
            self.assertEqual(manager.store.read_operation(repair.NOTICE), self.notice)

        self.source.requests.clear()
        self.source.single = [{"month": "202611", "m2_yoy": 7.4}]
        with closing(self.manager()) as manager:
            self.assertEqual(manager.state()["dashboard_repair"]["waiting_for_source"], WAITING)
            manager.start_dashboard_repair()
            self.assert_finished(manager, self.finish(manager))
            self.assertEqual(self.source.requests, [SINGLE])
            with self.assertRaises(RuntimeError):
                manager.start_dashboard_repair()

    def test_incremental_fill_before_retry_needs_verification_but_no_source_request(self):
        with closing(self.manager()) as manager:
            manager.store.apply_business_rows(manager.profiles["cn_m"], [{"month": "202611", "m2_yoy": 0}])
            manager.start_dashboard_repair()
            self.assert_finished(manager, self.finish(manager))
            self.assertEqual(self.source.requests, [])

    def test_existing_invalid_record_is_not_treated_as_unpublished(self):
        with closing(self.manager()) as manager:
            manager.store.apply_business_rows(manager.profiles["cn_m"], [{"month": "202611", "m2_yoy": None}])
            manager.start_dashboard_repair()
            state = self.finish(manager)
            self.assertEqual(state["status"], "partial", state)
            self.assertIsNone(state["waiting_for_source"])
            self.assertTrue(any("M2" in item and "2026-11" in item for item in state["blockers"]))
            self.assertEqual(manager.store.read_operation(repair.NOTICE), self.notice)

    def test_latest_empty_month_must_not_hide_an_older_gap(self):
        with closing(self.manager()) as manager:
            manager.store.apply_business_rows(manager.profiles["cn_m"], [{"month": "202608", "m2_yoy": None}])
            manager.start_dashboard_repair()
            state = self.finish(manager)
            self.assertEqual(state["status"], "partial", state)
            self.assertIsNone(state["waiting_for_source"])
            self.assertCountEqual(self.source.requests, [
                {"m": "202608"}, {"start_m": "202608", "end_m": "202608"}, {}, SINGLE, RANGE])
            self.assertTrue(all(any(month in b for b in state["blockers"]) for month in ("2026-08", "2026-11")))
            self.assertEqual(manager.store.read_operation(repair.NOTICE), self.notice)

    def test_earlier_unusable_reading_does_not_prevent_repair_of_later_month(self):
        with closing(self.manager()) as manager:
            manager.store.apply_business_rows(manager.profiles["cn_m"], [{"month": "202608", "m2_yoy": None}])
            self.source.history = [{"month": "202608", "m2_yoy": None}, {"month": "202611", "m2_yoy": 7.4}]
            manager.start_dashboard_repair()
            result = self.finish(manager)
            self.assertEqual(result["status"], "partial", result)
            self.assertIsNone(result["waiting_for_source"])
            self.assertEqual(self.source.requests.count({}), 1)
            self.assertIn(SINGLE, self.source.requests)
            self.assertEqual(manager.store.row_count("cn_m"), 61)
            self.assertTrue(any("2026-08" in b for b in result["blockers"]))
            self.assertFalse(any("2026-11" in b for b in result["blockers"]))

    def test_resume_before_validation_rechecks_even_a_completed_monthly_step(self):
        with closing(Store(self.url)) as store:
            snapshot = store.read_operation(repair.OPERATION)
            snapshot["status"] = "interrupted"
            snapshot["repair"].update(done=[*self.done, "cn_m"], generation={}, issues=[])
            store.write_operation(repair.OPERATION, snapshot)
        self.source.single = [{"month": "202611", "m2_yoy": 7.4}]
        with closing(self.manager()) as manager:
            manager.start_dashboard_repair()
            self.assert_finished(manager, self.finish(manager))
            self.assertEqual(self.source.requests, [SINGLE])

    def test_recent_empty_month_stays_visible_without_a_refresh_notice(self):
        with closing(self.manager()) as manager:
            manager.start_dashboard_check()
            checked = self.finish(manager, dashboard_check.LANE)
            manager.start_dashboard_check(check_id=checked["check_id"])
            result = self.finish(manager, dashboard_check.LANE)
            self.assertEqual(result["status"], "partial", result)
            self.assertEqual(self.source.requests, [SINGLE, RANGE, {}])
            self.assertIn("未返回当月记录", result["gaps"][0]["reason"])
            self.assertEqual(manager.store.read_operation(repair.NOTICE), self.notice)

    def test_recent_fix_falls_back_to_history_and_writes_only_the_approved_month(self):
        with closing(self.manager()) as manager:
            manager.start_dashboard_check()
            checked = self.finish(manager, dashboard_check.LANE)
            self.assertEqual([(g["dataset_id"], g["date"]) for g in checked["gaps"]], [("cn_m", "2026-11")])
            self.assertEqual(self.source.requests, [])
            self.source.history = [{"month": "202610", "m2_yoy": 99}, {"month": "202611", "m2_yoy": 7.4}]
            manager.start_dashboard_check(check_id=checked["check_id"])
            fixed = self.finish(manager, dashboard_check.LANE)
            self.assertEqual((fixed["status"], fixed["gaps"]), ("complete", []), fixed)
            self.assertEqual(self.source.requests, [SINGLE, RANGE, {}])
            rows = manager.store.scan_rows("cn_m", ("month", "m2_yoy"), start=date(2026, 10, 1), end=END)
            self.assertEqual({r["month"]: float(r["m2_yoy"]) for r in rows}, {"202610": 7.1, "202611": 7.4})
            notice = manager.store.read_operation(repair.NOTICE)["datasets"]["cn_m"]
            self.assertEqual((notice["start"], notice["end"]), ("2026-11-01", "2026-11-30"))
            self.assertEqual(manager.state()["dashboard_repair"]["completed"], 20)
