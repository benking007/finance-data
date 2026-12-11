import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb import ops_settings
from financedb.catalog import load_profiles
from financedb.ingest import HIGH_TIER_REQUESTS_PER_MINUTE, table_size
from financedb.ops import JobManager
from financedb.storage import Store
from financedb.web import create_app


ORIGIN = "http://127.0.0.1:8765"
ADMIN = {"username": "settings-admin", "password": "fixture-settings-password"}
MEMBER = {"username": "settings-reader", "password": "fixture-reader-password"}
TABLES = ("daily", "weekly", "monthly")
ROOMY = {"cpu_count": 64, "memory_bytes": 256 * 1024 ** 3}
ENV_NAMES = [name for setting in ops_settings.SETTINGS for name in setting.env]


class CleanEnvironment(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}))
        for name in ENV_NAMES:
            os.environ.pop(name, None)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def store(self, name="private"):
        store = Store(f"sqlite:///{self.directory / (name + '.sqlite3')}")
        store.initialize()
        self.addCleanup(store.close)
        return store


class ResolutionTest(CleanEnvironment):
    def test_ui_beats_environment_beats_default(self):
        environ = {"FINANCEDB_INGEST_WORKERS": "5", "FINANCEDB_MAX_CONCURRENT_JOBS": "3"}
        values = ops_settings.resolve({"max_concurrent_jobs": 4}, environ)
        self.assertEqual((values["max_concurrent_jobs"], values["incremental_fetch_workers"],
                          values["incremental_category_workers"]), (4, 5, 6))
        settings = ops_settings.CollectionSettings(self.store(), environ)
        settings.save(settings.plan({"max_concurrent_jobs": 4}))
        rows = {row["key"]: row for row in settings.view()}
        self.assertEqual((rows["max_concurrent_jobs"]["source"], rows["max_concurrent_jobs"]["value"]), ("ui", 4))
        self.assertEqual(rows["max_concurrent_jobs"]["env_value"], 3)
        self.assertEqual((rows["incremental_fetch_workers"]["source"], rows["incremental_fetch_workers"]["source_env"]),
                         ("env", "FINANCEDB_INGEST_WORKERS"))
        self.assertEqual(rows["incremental_category_workers"]["source"], "default")

    def test_every_setting_documents_its_range_and_default(self):
        for setting in ops_settings.SETTINGS:
            with self.subTest(setting.key):
                self.assertLessEqual(setting.minimum, setting.default)
                self.assertLessEqual(setting.default, setting.maximum)
                self.assertTrue(setting.description and setting.label and setting.env)
        self.assertEqual(ops_settings.BY_KEY["tushare_requests_per_minute"].default, HIGH_TIER_REQUESTS_PER_MINUTE)
        self.assertEqual({setting.key for setting in ops_settings.SETTINGS if setting.restart},
                         {"tushare_requests_per_minute", "mysql_pool_size", "mysql_max_overflow",
                          "mysql_control_pool_size"})

    def test_legacy_rate_limit_variable_is_still_read(self):
        values = ops_settings.resolve(environ={"FINANCEDB_TUSHARE_REQUESTS_PER_MINUTE": "200"})
        self.assertEqual(values["tushare_requests_per_minute"], 200)
        values = ops_settings.resolve(environ={"FINANCEDB_TUSHARE_REQUESTS_PER_MINUTE": "200",
                                               "FINANCEDB_TUSHARE_ENDPOINT_REQUESTS_PER_MINUTE": "300"})
        self.assertEqual(values["tushare_requests_per_minute"], 300)

    def test_values_outside_the_range_are_rejected(self):
        for key, value in (("max_concurrent_jobs", 0), ("max_concurrent_jobs", 17), ("wide_table_slots", 5),
                           ("mysql_max_overflow", -1), ("max_concurrent_jobs", True), ("max_concurrent_jobs", "2"),
                           ("max_concurrent_jobs", 2.0)):
            with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, "必须为"):
                ops_settings.validate(key, value)
        with self.assertRaisesRegex(ValueError, "未知参数"):
            ops_settings.validate("threads", 2)
        self.assertEqual(ops_settings.validate("mysql_max_overflow", 0), 0)
        with self.assertRaisesRegex(ValueError, "FINANCEDB_INGEST_WORKERS"):
            ops_settings.resolve(environ={"FINANCEDB_INGEST_WORKERS": "many"})

    def test_restore_default_falls_back_to_the_environment(self):
        store = self.store()
        settings = ops_settings.CollectionSettings(store, {"FINANCEDB_INGEST_WORKERS": "5"})
        settings.save(settings.plan({"incremental_fetch_workers": 8, "max_concurrent_jobs": 3}))
        reopened = ops_settings.CollectionSettings(store, {"FINANCEDB_INGEST_WORKERS": "5"})
        self.assertEqual(reopened.value("incremental_fetch_workers"), 8)
        reopened.save(reopened.plan({"incremental_fetch_workers": None}))
        self.assertEqual(reopened.value("incremental_fetch_workers"), 5)
        self.assertEqual(reopened.value("max_concurrent_jobs"), 3)
        self.assertEqual(store.read_operation(ops_settings.OPERATION)["values"], {"max_concurrent_jobs": 3})
        with self.assertRaisesRegex(ValueError, "至少修改"):
            reopened.plan({})

    def test_invalid_saved_values_are_ignored(self):
        store = self.store()
        store.write_operation(ops_settings.OPERATION, {"version": 1, "values": {"max_concurrent_jobs": 99,
                                                                                  "wide_table_slots": 2}})
        settings = ops_settings.CollectionSettings(store, {})
        self.assertEqual(settings.discarded, ["max_concurrent_jobs"])
        self.assertEqual((settings.value("max_concurrent_jobs"), settings.value("wide_table_slots")), (2, 2))

    def test_restart_settings_wait_for_the_next_process(self):
        store = self.store()
        settings = ops_settings.CollectionSettings(store, {})
        settings.save(settings.plan({"mysql_pool_size": 20, "tushare_requests_per_minute": 300,
                                     "max_concurrent_jobs": 3}))
        self.assertEqual(settings.pool_options()["pool_size"], 8)
        self.assertEqual(settings.active()["tushare_requests_per_minute"], 500)
        self.assertEqual(settings.active()["max_concurrent_jobs"], 3)
        row = next(row for row in settings.view() if row["key"] == "mysql_pool_size")
        self.assertEqual((row["value"], row["source"], row["saved_value"], row["saved_source"], row["pending"]),
                         (8, "default", 20, "ui", True))
        restarted = ops_settings.CollectionSettings(store, {})
        self.assertEqual(restarted.pool_options(), {"pool_size": 20, "max_overflow": 8, "control_pool_size": 2})
        self.assertFalse(any(row["pending"] for row in restarted.view()))

    def test_environment_is_read_once_at_startup(self):
        environ = {"FINANCEDB_MAX_CONCURRENT_JOBS": "3"}
        settings = ops_settings.CollectionSettings(self.store(), environ)
        environ["FINANCEDB_MAX_CONCURRENT_JOBS"] = "9"
        self.assertEqual(settings.value("max_concurrent_jobs"), 3)


class RiskTest(unittest.TestCase):
    def risks(self, changes=None, *, running=None, resources=ROOMY, table_sizes=None):
        values = ops_settings.resolve(changes or {}, {})
        found = ops_settings.risks(values, running=running or ops_settings.resolve(environ={}),
                                   resources=resources, table_sizes=table_sizes or {})
        return {risk["code"]: risk for risk in found}

    def test_defaults_have_no_warnings(self):
        self.assertFalse([risk for risk in self.risks().values() if risk["level"] == "warning"])
        self.assertEqual(ops_settings.pool_demand(ops_settings.resolve(environ={})), 16)
        self.assertEqual(ops_settings.pool_capacity(ops_settings.resolve(environ={})), 16)

    def test_pool_smaller_than_demand_is_flagged(self):
        risk = self.risks({"max_concurrent_jobs": 3})["pool_undersized"]
        self.assertEqual(risk["level"], "warning")
        self.assertIn("22", risk["message"])
        self.assertNotIn("pool_undersized", self.risks({"max_concurrent_jobs": 3, "mysql_pool_size": 14}))
        running = ops_settings.resolve(environ={})
        pending = self.risks({"max_concurrent_jobs": 3, "mysql_pool_size": 14}, running=running)
        self.assertEqual(pending["pool_restart_needed"]["level"], "warning")

    def test_small_machines_get_cpu_and_memory_warnings(self):
        small = {"cpu_count": 1, "memory_bytes": 2 * 1024 ** 3}
        risks = self.risks({"max_concurrent_jobs": 4, "incremental_category_workers": 8, "incremental_fetch_workers": 8,
                            "mysql_pool_size": 40}, resources=small)
        self.assertTrue({"cpu_tables", "cpu_fetch", "memory"} <= set(risks))
        self.assertNotIn("memory", self.risks(resources=ROOMY))

    def test_raising_the_wide_threshold_names_the_released_tables(self):
        sizes = {key: table_size(profile) for key, profile in load_profiles().items()}
        risk = self.risks({"wide_table_values": 1_000_000}, table_sizes=sizes)["wide_threshold"]
        self.assertIn("cb_factor_pro", risk["message"])
        self.assertNotIn("stk_factor_pro", risk["message"])
        self.assertIn("wide_slots", self.risks({"wide_table_slots": 2}))

    def test_history_wider_than_incremental_is_explained(self):
        risks = self.risks({"history_category_workers": 8})
        self.assertEqual(risks["history_category"]["level"], "info")


class TableRunner:
    def __init__(self):
        self.entered = {key: Event() for key in TABLES}
        self.release = {key: Event() for key in TABLES}
        self.calls = []

    def __call__(self, store, profiles, datasets, *, progress, cancelled, **kwargs):
        dataset, = datasets
        self.calls.append((dataset, kwargs))
        progress({"event": "dataset_started", "dataset_id": dataset})
        self.entered[dataset].set()
        while not cancelled() and not self.release[dataset].wait(0.02):
            pass
        progress({"event": "dataset_finished", "dataset_id": dataset, "status": "complete"})
        return {"status": "complete"}

    def release_all(self):
        for event in self.release.values():
            event.set()


class ManagerSettingsTest(CleanEnvironment):
    def setUp(self):
        super().setUp()
        registry = load_profiles()
        request = {"strategy": "date", "date_param": "trade_date"}
        self.profiles = {key: registry[key] | {"request": request} for key in TABLES}
        os.environ["TUSHARE_TOKEN"] = ""
        self.enterContext(patch("financedb.ops.load_profiles", return_value=self.profiles))
        self.enterContext(patch.object(JobManager, "_watch_schedule", return_value=None))
        self.enterContext(patch("financedb.ops_settings.machine_resources", return_value=ROOMY))
        self.url = f"sqlite:///{self.directory / 'target.sqlite3'}"

    def manager(self, runner=None, *, patched=True):
        runner = runner or TableRunner()
        if patched:
            with patch("financedb.ops.run_ingestion", runner):
                manager = JobManager(self.url, client_factory=lambda _: object())
        else:
            manager = JobManager(self.url, client_factory=lambda _: object(), runner=runner)
        self.addCleanup(manager.close)
        self.addCleanup(runner.release_all)
        manager.set_token("fixture-settings-token")
        return manager, runner

    def until(self, read, predicate, timeout=5):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            value = read()
            if predicate(value):
                return value
            sleep(0.02)
        self.fail(f"Expected state was not reached: {read()}")

    def events(self, manager, name):
        manager.ops_log.flush()
        return manager.ops_log.query({"event": [name]})["events"]

    def test_running_jobs_keep_their_settings_and_new_jobs_use_new_ones(self):
        manager, runner = self.manager()
        manager.start_table_job(dataset_id="daily")
        self.assertTrue(runner.entered["daily"].wait(3))
        result = manager.update_settings({"incremental_fetch_workers": 7, "history_fetch_workers": 1},
                                         user="settings-admin")
        self.assertTrue(result["saved"])
        manager.start_history_backfill(dataset_id="weekly", start="2026-01-01", end="2026-01-31")
        self.assertTrue(runner.entered["weekly"].wait(3))
        (_, first), (_, second) = runner.calls
        self.assertEqual((first["workers"], first["settings"]["incremental_fetch_workers"]), (4, 4))
        self.assertEqual((second["workers"], second["settings"]["incremental_fetch_workers"]), (1, 7))
        runner.release_all()
        self.until(manager.state, lambda value: not value["active_jobs"])

    def test_job_limit_applies_to_queued_jobs_without_restart(self):
        manager, runner = self.manager(patched=False)
        manager.update_settings({"max_concurrent_jobs": 1}, user="settings-admin")
        self.assertEqual(manager.state()["job_slots"]["limit"], 1)
        manager.start_table_job(dataset_id="daily")
        self.assertTrue(runner.entered["daily"].wait(3))
        manager.start_table_job(dataset_id="weekly")
        self.until(manager.state, lambda value: value["job_slots"]["queued"] == 1)
        self.assertFalse(runner.entered["weekly"].wait(0.3))
        manager.update_settings({"max_concurrent_jobs": 2}, user="settings-admin")
        self.assertTrue(runner.entered["weekly"].wait(3))
        self.assertTrue(runner.entered["daily"].is_set())
        runner.release_all()
        self.until(manager.state, lambda value: not value["active_jobs"])

    def test_changes_are_logged_with_user_and_old_and_new_values(self):
        os.environ["FINANCEDB_INGEST_CATEGORY_WORKERS"] = "5"
        manager, _ = self.manager()
        manager.update_settings({"incremental_category_workers": 4, "wide_table_slots": 1}, user="settings-admin")
        event, = self.events(manager, "config.changed")
        self.assertEqual((event["level"], event["kind"]), ("INFO", "config"))
        self.assertIn("settings-admin", event["message"])
        self.assertEqual(event["detail"]["user"], "settings-admin")
        change, pinned = event["detail"]["changes"]
        self.assertEqual((pinned["key"], pinned["old"], pinned["old_source"], pinned["new"], pinned["new_source"]),
                         ("wide_table_slots", 1, "default", 1, "ui"))
        self.assertEqual({key: change[key] for key in ("key", "old", "old_source", "new", "new_source", "restart")},
                         {"key": "incremental_category_workers", "old": 5, "old_source": "env", "new": 4,
                          "new_source": "ui", "restart": False})
        manager.update_settings({"incremental_category_workers": None}, user="other-admin")
        restored = self.events(manager, "config.changed")[0]
        self.assertEqual(restored["detail"]["changes"][0]["new_source"], "env")
        self.assertEqual(restored["detail"]["user"], "other-admin")

    def test_risky_changes_need_confirmation(self):
        manager, _ = self.manager()
        pending = manager.update_settings({"mysql_pool_size": 2}, user="settings-admin")
        self.assertFalse(pending["saved"])
        self.assertIn("pool_undersized", {risk["code"] for risk in pending["risks"]})
        self.assertEqual(self.events(manager, "config.changed"), [])
        self.assertEqual(manager.settings.saved()["mysql_pool_size"], 8)
        saved = manager.update_settings({"mysql_pool_size": 2}, user="settings-admin", confirm=True)
        self.assertTrue(saved["saved"])
        self.assertTrue(saved["restart_pending"])
        row = next(row for row in saved["settings"] if row["key"] == "mysql_pool_size")
        self.assertEqual((row["value"], row["saved_value"], row["pending"]), (8, 2, True))
        self.assertEqual(self.events(manager, "config.changed")[0]["detail"]["warnings"], ["pool_undersized"])

    def test_saved_values_survive_a_restart(self):
        manager, _ = self.manager()
        manager.update_settings({"max_concurrent_jobs": 3, "mysql_pool_size": 16}, user="settings-admin", confirm=True)
        manager.close()
        restarted, _ = self.manager()
        state = restarted.settings_state()
        self.assertEqual(state["discarded"], [])
        self.assertFalse(state["restart_pending"])
        self.assertEqual(restarted.state()["job_slots"]["limit"], 3)
        self.assertEqual(restarted.settings.pool_options()["pool_size"], 16)
        self.assertEqual(self.events(restarted, "config.pool_undersized"), [])

    def test_history_rows_show_the_incremental_cap(self):
        manager, _ = self.manager()
        manager.update_settings({"history_category_workers": 8}, user="settings-admin")
        row = next(row for row in manager.settings_state()["settings"] if row["key"] == "history_category_workers")
        self.assertEqual((row["value"], row["applied_value"]), (8, 6))

    def test_settings_endpoints_are_admin_only(self):
        manager, _ = self.manager()
        browser = self.enterContext(TestClient(
            create_app(self.url, job_manager=manager, accounts_path=str(self.directory / "accounts.sqlite3")),
            base_url=ORIGIN, headers={"Origin": ORIGIN}, client=("127.0.0.1", 49000),
        ))
        self.assertEqual(browser.get("/ops/settings").status_code, 401)
        self.assertEqual(browser.post("/auth/register", json=ADMIN).status_code, 200)
        state = browser.get("/ops/settings").json()
        self.assertEqual([row["key"] for row in state["settings"]], [setting.key for setting in ops_settings.SETTINGS])
        self.assertEqual(state["resources"], ROOMY)

        for body in ({"values": {"max_concurrent_jobs": 17}}, {"values": {"max_concurrent_jobs": "3"}},
                     {"values": {"max_concurrent_jobs": True}}, {"values": {}}, {"values": {"nope": 2}}):
            with self.subTest(body=body):
                self.assertEqual(browser.put("/ops/settings", json=body).status_code, 422)
        risky = browser.put("/ops/settings", json={"values": {"max_concurrent_jobs": 4}}).json()
        self.assertFalse(risky["saved"])
        saved = browser.put("/ops/settings", json={"values": {"max_concurrent_jobs": 4}, "confirm": True}).json()
        self.assertTrue(saved["saved"])
        self.assertEqual(saved["changes"][0]["new"], 4)
        self.assertEqual(self.events(manager, "config.changed")[0]["detail"]["user"], ADMIN["username"])
        self.assertEqual(browser.put("/ops/settings", json={"values": {"max_concurrent_jobs": 2}},
                                     headers={"Origin": "https://elsewhere.example"}).status_code, 403)

        browser.post("/auth/logout")
        self.assertEqual(browser.post("/auth/register", json=MEMBER).status_code, 200)
        self.assertEqual(browser.get("/ops/settings").status_code, 403)
        self.assertEqual(browser.put("/ops/settings", json={"values": {"max_concurrent_jobs": 2}}).status_code, 403)


class StorePoolOptionsTest(unittest.TestCase):
    def test_explicit_pool_options_override_the_environment(self):
        with patch("financedb.storage.create_engine") as create_engine, \
                patch.dict(os.environ, {"FINANCEDB_MYSQL_POOL_SIZE": "3"}):
            Store("mysql+pymysql://user:secret@127.0.0.1:3306/finance",
                  pool_options={"pool_size": 12, "max_overflow": 6, "control_pool_size": 2})
        pools = [call.kwargs.get("pool_size") for call in create_engine.call_args_list]
        self.assertIn(12, pools)
        self.assertNotIn(3, pools)


if __name__ == "__main__":
    unittest.main()
