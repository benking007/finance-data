from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb import ops_log
from financedb.catalog import load_profiles
from financedb.ops import LOCAL_ZONE, JobManager
from financedb.ops_alerts import OpsAlerts
from financedb.web import create_app


ORIGIN = "http://127.0.0.1:8765"
ADMIN = {"username": "alert-admin", "password": "fixture-alert-password"}
MEMBER = {"username": "alert-reader", "password": "fixture-reader-password"}
TARGET = "target-one"


class AlertRulesTest(unittest.TestCase):
    def setUp(self):
        self.log = ops_log.OpsLog(None, interval=0.02)
        self.addCleanup(self.log.close)
        self.alerts = OpsAlerts(self.log)

    def emit(self, event, level="INFO", **fields):
        self.log.emit(event, level, target_id=fields.pop("target_id", TARGET), **fields)

    def settle(self):
        self.assertTrue(self.log.flush(5))

    def open_alerts(self, rule=None):
        self.settle()
        return self.alerts.list(target_id=TARGET, rule=rule)

    def test_three_failed_partitions_raise_one_alert_until_the_table_completes(self):
        self.emit("partition.failed", "WARN", dataset_id="daily", message="HTTP 502")
        self.emit("partition.failed", "WARN", dataset_id="daily", message="HTTP 502")
        self.emit("partition.finished", "DEBUG", dataset_id="daily")
        self.emit("partition.failed", "WARN", dataset_id="daily", message="HTTP 502")
        self.emit("partition.failed", "WARN", dataset_id="daily", message="HTTP 502")
        self.assertEqual(self.open_alerts(), [])

        self.emit("partition.write_failed", "ERROR", dataset_id="daily", message="写库失败")
        self.emit("partition.failed", "WARN", dataset_id="daily", message="HTTP 502")
        alert, = self.open_alerts()
        self.assertEqual((alert["rule"], alert["subject"], alert["level"], alert["count"]),
                         ("dataset_failing", "daily", "ERROR", 2))
        self.assertEqual(alert["filters"], {"dataset_id": "daily"})
        self.assertTrue(self.log.query({"event": "alert.raised"})["events"])

        self.emit("dataset.finished", dataset_id="daily", status="complete")
        self.assertEqual(self.open_alerts(), [])
        closed, = self.alerts.list(target_id=TARGET, include_closed=True)
        self.assertIsNotNone(closed["resolved_at"])

    def test_two_failed_dataset_runs_raise_an_alert(self):
        self.emit("dataset.finished", "ERROR", dataset_id="income", status="failed")
        self.assertEqual(self.open_alerts(), [])
        self.emit("dataset.finished", "ERROR", dataset_id="income", status="failed", message="income 失败")
        alert, = self.open_alerts("dataset_failing")
        self.assertIn("连续 2 次任务失败", alert["message"])

    def test_token_quota_and_target_alerts_are_immediate_and_resolve(self):
        self.emit("request.failed", "WARN", error_code="token_invalid", message="Token 无效")
        self.emit("request.failed", "WARN", error_code="quota", message="每分钟最多访问 200 次")
        self.emit("target.unreachable", "ERROR", kind="target", message="MySQL 连不上")
        rules = {alert["rule"]: alert for alert in self.open_alerts()}
        self.assertEqual(set(rules), {"token_invalid", "quota", "target_unreachable"})
        self.assertEqual(rules["token_invalid"]["level"], "ERROR")
        self.assertEqual(rules["quota"]["level"], "WARN")

        self.emit("token.changed", kind="system")
        self.emit("target.connected", kind="target")
        self.assertEqual(self.open_alerts(), [])

    def test_realtime_cycles_and_sources(self):
        for _ in range(2):
            self.emit("realtime.cycle_finished", "ERROR", kind="realtime", status="failed")
        self.assertEqual(self.open_alerts(), [])
        self.emit("realtime.cycle_crashed", "ERROR", kind="realtime", message="循环异常")
        self.assertEqual([alert["rule"] for alert in self.open_alerts()], ["realtime_failing"])

        for _ in range(5):
            self.emit("realtime.source_failed", "WARN", kind="realtime", dataset_id="rt_precious", source="jin.js",
                      message="jin.js 请求失败")
        self.emit("realtime.cycle_finished", "WARN", kind="realtime", status="partial",
                  detail={"reports": [{"id": "rt_precious", "status": "partial"}]})
        self.assertEqual([alert["rule"] for alert in self.open_alerts()], ["realtime_source"])

        self.emit("realtime.cycle_finished", kind="realtime", status="complete",
                  detail={"reports": [{"id": "rt_precious", "status": "complete"}]})
        self.assertEqual(self.open_alerts(), [])

    def test_flow_streak_and_recovery_are_scoped_to_source_dataset_and_target(self):
        def failed(dataset, source):
            self.emit("realtime.source_failed", "WARN", kind="realtime", dataset_id=dataset, source=source)

        def finish(dataset, status="complete", target=TARGET):
            self.emit("realtime.cycle_finished", kind="realtime", status="complete", target_id=target,
                      detail={"reports": [{"id": dataset, "status": status}]})

        for _ in range(3):
            failed("rt_sector_flow", "东方财富")
            failed("rt_precious", "东方财富")
        self.assertEqual(self.open_alerts(), [])
        finish("rt_precious")
        for _ in range(2):
            failed("rt_sector_flow", "东方财富")
            finish("rt_precious")
        alert, = self.open_alerts("realtime_source")
        self.assertEqual(alert["filters"], {"event": "realtime.source_failed", "source": "东方财富",
                                            "dataset_id": "rt_sector_flow"})
        self.assertEqual(len(self.log.query(alert["filters"])["events"]), 5)
        for _ in range(5):
            failed("rt_market_flow", "东方财富大盘")
            failed("rt_precious", "东方财富")
        finish("rt_sector_flow", target="other")
        for status in ("quota_wait", "closed", "empty", "partial", "skipped", "failed"):
            finish("rt_sector_flow", status)
        self.assertEqual(len(self.open_alerts("realtime_source")), 3)
        finish("rt_market_flow")
        finish("rt_precious")
        alert, = self.open_alerts("realtime_source")
        self.assertEqual(alert["filters"]["dataset_id"], "rt_sector_flow")
        finish("rt_sector_flow")
        self.assertEqual(self.open_alerts(), [])

    def test_fallback_cannot_resolve_the_source_that_failed_this_cycle(self):
        for i in range(5):
            self.emit("realtime.source_failed", "WARN", kind="realtime", dataset_id="rt_precious",
                      source="腾讯汇率", run_id=str(i))
            self.emit("realtime.cycle_finished", kind="realtime", status="complete", run_id=str(i),
                      detail={"reports": [{"id": "rt_precious", "status": "complete"}]})
        self.assertEqual(len(self.open_alerts("realtime_source")), 1)
        self.emit("realtime.cycle_finished", kind="realtime", status="complete", run_id="recovered",
                  detail={"reports": [{"id": "rt_precious", "status": "complete"}]})
        self.assertEqual(self.open_alerts(), [])

    def test_open_source_alerts_can_recover_after_restart(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "log.sqlite"
            log = ops_log.OpsLog(path, interval=0.02)
            try:
                alerts = OpsAlerts(log)
                event_id = log.emit("realtime.source_failed", "WARN", kind="realtime", dataset_id="rt_sector_flow",
                                    source="东方财富", target_id=TARGET)
                self.assertTrue(log.flush())
                alerts.raise_alert("realtime_source", "东方财富", "WARN", "旧版告警", target_id=TARGET,
                                   filters={"event": "realtime.source_failed", "source": "东方财富"}, event_id=event_id)
            finally:
                log.close()
            log = ops_log.OpsLog(path, interval=0.02)
            try:
                alerts = OpsAlerts(log)
                self.assertEqual(len(alerts.list()), 1)
                log.emit("realtime.cycle_finished", kind="realtime", status="complete", target_id=TARGET,
                         detail={"reports": [{"id": "rt_sector_flow", "status": "complete"}]})
                self.assertTrue(log.flush())
                self.assertEqual(alerts.list(), [])
            finally:
                log.close()

    def test_log_health_and_other_targets_are_separate(self):
        self.emit("log.dropped", "WARN", kind="system", message="丢弃 3 条")
        self.emit("target.unreachable", "ERROR", kind="target", target_id="target-two")
        self.assertEqual([alert["rule"] for alert in self.open_alerts()], ["log_health"])
        self.assertEqual([alert["rule"] for alert in self.alerts.list(target_id="target-two")], ["target_unreachable"])
        self.assertEqual(len(self.alerts.list()), 2)

    def test_acknowledged_alert_stays_quiet_for_an_hour(self):
        now = datetime.now(timezone.utc)
        first = self.alerts.raise_alert("quota", "tushare", "WARN", "频次", target_id=TARGET, now=now)
        self.assertEqual(self.alerts.acknowledge(first, user="admin", target_id=TARGET, now=now), 1)
        self.assertEqual(self.alerts.acknowledge(first, user="admin", target_id=TARGET, now=now), 0)
        self.assertIsNone(self.alerts.raise_alert("quota", "tushare", "WARN", "频次", target_id=TARGET,
                                                  now=now + timedelta(minutes=59)))
        second = self.alerts.raise_alert("quota", "tushare", "WARN", "频次", target_id=TARGET,
                                         now=now + timedelta(minutes=61))
        self.assertNotEqual(second, first)
        self.assertEqual(self.alerts.summary(TARGET)["open"], 1)
        self.assertEqual(self.alerts.acknowledge(user="admin", target_id=TARGET), 1)
        self.assertEqual(self.alerts.summary(TARGET), {"open": 0, "error": 0, "warn": 0, "latest": []})

    def test_alert_text_is_redacted(self):
        self.log.add_secret("fixture-secret-token-xyz")
        self.alerts.raise_alert("token_invalid", "tushare", "ERROR",
                                "fixture-secret-token-xyz 调用 http://api.tushare.pro 失败", target_id=TARGET)
        alert, = self.alerts.list(target_id=TARGET)
        self.assertNotIn("fixture-secret-token-xyz", alert["message"])
        self.assertNotIn("tushare.pro", alert["message"])

    def test_periodic_check_for_missed_schedules_and_long_stale_tables(self):
        now = datetime(2026, 12, 9, 9, tzinfo=timezone.utc)
        recent = now - timedelta(minutes=20)
        late = now - timedelta(minutes=45)
        self.alerts.check(target_id=TARGET, now=now, overdue=[
            ("daily", late, "未设置 Tushare Token。", {"dataset_id": "daily"}),
            ("weekly", recent, "", {"dataset_id": "weekly"}),
        ], stale_since={"income": now - timedelta(hours=3), "cashflow": now - timedelta(minutes=50)})
        alerts = {alert["rule"]: alert for alert in self.alerts.list(target_id=TARGET)}
        self.assertEqual(set(alerts), {"schedule_missed", "freshness_stale"})
        self.assertEqual(alerts["schedule_missed"]["subject"], "daily")
        self.assertIn("16:15（北京时间）", alerts["schedule_missed"]["message"])
        self.assertIn("未设置 Tushare Token", alerts["schedule_missed"]["message"])
        self.assertEqual(alerts["freshness_stale"]["subject"], "income")

        self.alerts.check(target_id=TARGET, now=now + timedelta(minutes=1), overdue=[], stale_since={})
        self.assertEqual([alert["rule"] for alert in self.alerts.list(target_id=TARGET)], ["freshness_stale"])
        self.emit("freshness.recovered", kind="freshness", dataset_id="income")
        self.assertEqual(self.open_alerts(), [])

    def test_closed_alerts_are_pruned_after_seven_days(self):
        old = datetime.now(timezone.utc) - timedelta(days=8)
        alert_id = self.alerts.raise_alert("log_health", "log.dropped", "WARN", "x", target_id=TARGET, now=old)
        self.alerts.acknowledge(alert_id, user="admin", target_id=TARGET, now=old)
        self.alerts.raise_alert("quota", "tushare", "WARN", "still open", target_id=TARGET, now=old)
        self.assertEqual(self.alerts.prune(), 1)
        self.assertEqual([alert["rule"] for alert in self.alerts.list(include_closed=True)], ["quota"])

    def test_broken_rows_never_stop_the_writer(self):
        self.alerts.observe([{"event": "partition.failed"}, {"kind": "alert", "event": "alert.raised"}])
        self.emit("log.dropped", "WARN", kind="system", message="仍然工作")
        self.assertEqual(len(self.open_alerts()), 1)


class Clock(datetime):
    current = datetime(2026, 12, 3, 16, 45, tzinfo=LOCAL_ZONE)

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


class JobManagerAlertTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        all_profiles = load_profiles()
        self.profiles = {key: all_profiles[key] for key in ("daily", "ths_hot", "weekly", "index_basic")}
        self.enterContext(patch.dict("os.environ", {"TUSHARE_TOKEN": ""}))
        self.enterContext(patch("financedb.ops.load_profiles", return_value=self.profiles))
        self.enterContext(patch.object(JobManager, "_watch_schedule", return_value=None))
        self.url = f"sqlite:///{self.directory / 'target.sqlite3'}"

    def manager(self):
        manager = JobManager(self.url, client_factory=lambda _: object(),
                             runner=lambda *args, **kwargs: {"status": "complete"})
        self.addCleanup(manager.close)
        return manager

    def test_due_table_schedule_without_token_becomes_an_overdue_alert(self):
        manager = self.manager()
        with patch("financedb.ops.datetime", Clock), patch(
                "financedb.ops.timestamp", side_effect=lambda: Clock.now(LOCAL_ZONE).isoformat()):
            Clock.current = datetime(2026, 12, 3, 15, tzinfo=LOCAL_ZONE)
            manager.set_table_schedule(dataset_id="daily", enabled=True)
            Clock.current = datetime(2026, 12, 3, 16, 50, tzinfo=LOCAL_ZONE)
            overdue = manager._overdue_schedules(Clock.current)
        subjects = {subject: (due, reason) for subject, due, reason, _ in overdue}
        self.assertIn("daily", subjects)
        due, reason = subjects["daily"]
        self.assertLess(due, Clock.current)
        self.assertEqual(reason, "未设置 Tushare Token。")
        manager.alerts.check(target_id=manager.target_id(), overdue=overdue, now=Clock.current)
        alert, = manager.alerts.list(target_id=manager.target_id(), rule="schedule_missed")
        self.assertEqual(alert["subject"], "daily")

    def test_freshness_transitions_track_how_long_tables_stay_stale(self):
        manager = self.manager()
        stale = {"stale_tables": [{"dataset_id": "daily", "title": "日线", "reason": "缺 12-08"}],
                 "snapshot_tables": [], "unknown_tables": []}
        manager._log_freshness(stale)
        first = manager._stale_since[manager.target_id()]["daily"]
        manager._log_freshness(stale)
        self.assertEqual(manager._stale_since[manager.target_id()]["daily"], first)
        manager._stale_since[manager.target_id()]["daily"] = first - timedelta(hours=3)
        manager._check_alerts()
        alert, = manager.alerts.list(target_id=manager.target_id(), rule="freshness_stale")
        self.assertEqual(alert["subject"], "daily")
        manager._log_freshness({"stale_tables": [], "snapshot_tables": [], "unknown_tables": []})
        deadline = monotonic() + 5
        while monotonic() < deadline and manager.alerts.list(target_id=manager.target_id()):
            sleep(0.02)
        self.assertEqual(manager.alerts.list(target_id=manager.target_id()), [])

    def test_alert_endpoints_are_admin_only_and_feed_the_state_banner(self):
        manager = self.manager()
        target = manager.target_id()
        first = manager.alerts.raise_alert("quota", "tushare", "WARN", "频次不足", target_id=target)
        manager.alerts.raise_alert("target_unreachable", "target", "ERROR", "连不上", target_id=target)
        manager.alerts.raise_alert("quota", "tushare", "WARN", "别的库", target_id="elsewhere")
        browser = self.enterContext(TestClient(
            create_app(self.url, job_manager=manager, accounts_path=str(self.directory / "accounts.sqlite3")),
            base_url=ORIGIN, client=("127.0.0.1", 49000),
        ))
        headers = {"Origin": ORIGIN}
        self.assertEqual(browser.get("/ops/alerts").status_code, 401)
        self.assertEqual(browser.post("/auth/register", headers=headers, json=ADMIN).status_code, 200)

        state = browser.get("/ops/state").json()
        self.assertEqual((state["alerts"]["open"], state["alerts"]["error"], state["alerts"]["warn"]), (2, 1, 1))
        listed = browser.get("/ops/alerts").json()
        self.assertEqual(len(listed["alerts"]), 2)
        self.assertEqual(len(browser.get("/ops/alerts", params={"target": "all"}).json()["alerts"]), 3)

        self.assertEqual(browser.post(f"/ops/alerts/{first}/acknowledge",
                                      headers={"Origin": "https://example.net"}).status_code, 403)
        acknowledged = browser.post(f"/ops/alerts/{first}/acknowledge", headers=headers)
        self.assertEqual(acknowledged.status_code, 200, acknowledged.text)
        self.assertEqual(acknowledged.json()["summary"]["open"], 1)
        self.assertEqual(browser.post(f"/ops/alerts/{first}/acknowledge", headers=headers).status_code, 404)
        closed = browser.get("/ops/alerts", params={"include_closed": "true"}).json()["alerts"]
        self.assertEqual({alert["acknowledged_by"] for alert in closed}, {None, ADMIN["username"]})
        self.assertEqual(browser.post("/ops/alerts/acknowledge", headers=headers).json()["acknowledged"], 1)
        self.assertEqual(browser.get("/ops/state").json()["alerts"]["open"], 0)
        self.assertEqual(len(manager.alerts.list(target_id="elsewhere")), 1)

        page = browser.get("/operations").text
        self.assertIn('id="ops-alert-banner"', page)
        self.assertIn('id="ops-alerts-list"', page)

        browser.post("/auth/logout", headers=headers)
        self.assertEqual(browser.post("/auth/register", headers=headers, json=MEMBER).status_code, 200)
        self.assertEqual(browser.get("/ops/alerts").status_code, 403)
        self.assertEqual(browser.post("/ops/alerts/acknowledge", headers=headers).status_code, 403)


if __name__ == "__main__":
    unittest.main()
