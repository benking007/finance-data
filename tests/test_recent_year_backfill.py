from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb.business_tables import business_tables
from financedb.catalog import load_profiles
from financedb.ingest import RequestError, run_ingestion
from financedb.ops import ACTIVE, FULL_JOB_OPERATION, JobManager
from financedb.storage import Store
from financedb.web import create_app


ORIGIN = "http://127.0.0.1:8765"
HEADERS = {"Origin": ORIGIN}
ADMIN = {"username": "history-operator", "password": "fixture-history-password"}
MEMBER = {"username": "history-reader", "password": "fixture-reader-password"}
BACKFILL_ENDPOINT = "/ops/jobs/history-backfill"
CATALOG_ENDPOINT = "/ops/history-datasets"
DAILY_COVERAGE_ENDPOINT = f"{CATALOG_ENDPOINT}/daily/coverage"


def table_paths(nodes, parents=()):
    for node in nodes:
        path = (*parents, node["title"])
        if "children" in node:
            yield from table_paths(node["children"], path)
        else:
            yield node["dataset_id"], path


class LeapDay(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2028, 2, 29, 12, tzinfo=tz)


class FollowingDay(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2028, 3, 1, 12, tzinfo=tz)


class RecentYearBackfillTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database_url = f"sqlite:///{Path(directory.name, 'finance.sqlite3')}"
        self.accounts_path = str(Path(directory.name, "accounts.sqlite3"))
        self.profiles = load_profiles()
        daily = self.profiles["daily"]
        stock = self.profiles["stock_basic"]
        self.daily = daily | {"request": {"strategy": "date", "date_param": "trade_date"}}
        self.stock = stock | {"request": {"strategy": "snapshot"}}

    def manager(self, query, *, profiles=None, runner=None):
        class Client:
            def query(self, profile, params, *, cancelled=None):
                return query(profile["id"], params)

        with patch("financedb.ops.load_profiles", return_value=self.profiles if profiles is None else profiles):
            manager = JobManager(self.database_url, client_factory=lambda _: Client(), runner=runner)
        self.addCleanup(manager.close)
        manager.set_token("fixture-history-token")
        return manager

    def browser(self, manager):
        return TestClient(create_app(self.database_url, job_manager=manager, accounts_path=self.accounts_path),
                          base_url=ORIGIN, client=("127.0.0.1", 49000))

    def register(self, browser, account=ADMIN):
        response = browser.post("/auth/register", headers=HEADERS, json=account)
        self.assertEqual(response.status_code, 200, response.text)

    def completed_job(self, browser, started, *, status="complete"):
        self.assertEqual(started.status_code, 202, started.text)
        job_id = started.json()["job"]["id"]
        deadline = monotonic() + 7
        while monotonic() < deadline:
            state = browser.get("/ops/state").json()
            job = state["job"]
            if job and job["id"] == job_id and job["status"] not in ACTIVE:
                self.assertEqual(job["status"], status, job)
                return state
            sleep(0.03)
        self.fail("历史任务未结束")

    def test_default_job_uses_calendar_year_and_keeps_old_rows_and_snapshots(self):
        requests = []
        runner_options = {}
        factor = self.profiles["factor_value"]
        factor_list = self.profiles["factor_list"]

        def query(dataset_id, params):
            requests.append((dataset_id, params))
            if dataset_id == "stock_basic":
                return [{"ts_code": "000001.SZ", "list_date": "19910403"}]
            if dataset_id == "factor_list":
                return [{"factor_name": "test_factor", "asset_type": "STK"}]
            if dataset_id == "factor_value":
                return [{"ts_code": "000001.SZ", "factor_name": "test_factor",
                         "trade_date": "20280228", "factor_value": "0.5"}]
            if params["trade_date"] == "20280228":
                return [{"ts_code": "000001.SZ", "trade_date": "20280228", "close": "16"}]
            return []

        def runner(store, profiles, datasets, **options):
            runner_options.update(options)
            return run_ingestion(store, profiles, datasets, **options)

        with patch("financedb.ops.datetime", LeapDay):
            manager = self.manager(query, profiles={
                "daily": self.daily, "stock_basic": self.stock, "factor_list": factor_list, "factor_value": factor,
            }, runner=runner)
            old_row = {"ts_code": "000001.SZ", "trade_date": "20110104", "close": "10"}
            old_factor = {"ts_code": "000001.SZ", "factor_name": "test_factor",
                          "trade_date": "20110104", "factor_value": "0.25"}
            manager.store.apply_business_rows(self.daily, [old_row])
            manager.store.apply_business_rows(factor, [old_factor])
            with self.browser(manager) as browser:
                self.register(browser)
                state = self.completed_job(browser, browser.post("/ops/jobs", headers=HEADERS, json={"mode": "history"}))
                full_job = state["full_job"]
                self.assertTrue(full_job["is_full"])
                self.assertEqual((full_job["start"], full_job["end"]), ("2027-02-28", "2028-02-28"))
                self.assertEqual({item["dataset_id"] for item in full_job["datasets"]},
                                 {"stock_basic", "daily", "factor_list", "factor_value"})
                self.assertEqual((runner_options["start"], runner_options["end"]), (date(2027, 2, 28), date(2028, 2, 28)))
                self.assertTrue(runner_options["recent_history"])
                dates = {params["trade_date"] for dataset_id, params in requests if dataset_id == "daily"}
                self.assertEqual((min(dates), max(dates)), ("20270228", "20280228"))
                self.assertIn(("stock_basic", {}), requests)
                self.assertIn(("factor_list", {"asset_type": "STK"}), requests)
                self.assertEqual([params for dataset_id, params in requests if dataset_id == "factor_value"], [{
                    "ts_code": "000001.SZ", "start_date": "20280130", "end_date": "20280228",
                }])
                self.assertEqual(manager.store.query_rows(self.daily, start="2011-01-04", end="2011-01-04",
                                                          fields=list(old_row))["rows"], [old_row])
                self.assertEqual(manager.store.query_rows(factor, start="2011-01-04", end="2011-01-04",
                                                          fields=list(old_factor))["rows"], [old_factor])
                self.assertEqual(manager.store.row_count("factor_value"), 2)
                self.assertEqual(manager.store.query_rows(self.stock, fields=["ts_code", "list_date"])["rows"],
                                 [{"ts_code": "000001.SZ", "list_date": "19910403"}])

    def test_resuming_full_job_keeps_saved_range_and_rolls_factor_value_window_forward(self):
        store = Store(self.database_url)
        try:
            store.initialize()
            store.write_operation(FULL_JOB_OPERATION, {
                "status": "interrupted", "recent_history": True, "start": "2027-02-21", "end": "2028-02-20",
            })
        finally:
            store.close()
        calls = {}

        def query(dataset_id, params):
            calls.setdefault(dataset_id, []).append(params)
            return [{"ts_code": "000001.SZ"}] if dataset_id == "stock_basic" else []

        with patch("financedb.ops.datetime", LeapDay):
            manager = self.manager(query, profiles={
                "daily": self.daily, "stock_basic": self.stock, "factor_value": self.profiles["factor_value"],
            })
            with self.browser(manager) as browser:
                self.register(browser)
                state = self.completed_job(browser, browser.post("/ops/jobs", headers=HEADERS, json={"mode": "history"}))
                job = state["full_job"]
                self.assertEqual((job["start"], job["end"]), ("2027-02-21", "2028-02-20"))
                daily = [params["trade_date"] for params in calls["daily"]]
                self.assertEqual((min(daily), max(daily)), ("20270221", "20280220"))
                self.assertEqual(calls["factor_value"], [{
                    "ts_code": "000001.SZ", "start_date": "20280130", "end_date": "20280220",
                }])

    def test_partial_full_job_replays_only_missing_partitions_after_restart(self):
        calls = []
        selected = []
        daily = self.daily | {"history_start": "2028-02-26"}
        fx_daily = self.profiles["fx_daily"] | {"history_start": "2028-02-26", "request": self.daily["request"]}
        profiles = {"daily": daily, "stock_basic": self.stock, "fx_daily": fx_daily}
        failed = {"20280227"}

        def query(dataset_id, params):
            if dataset_id == "stock_basic":
                return [{"ts_code": "000001.SZ"}]
            stamp = params["trade_date"]
            if dataset_id == "fx_daily":
                return [{"ts_code": "EURUSD", "trade_date": stamp, "close": "1.2"}]
            calls.append(stamp)
            if stamp in failed:
                raise RequestError("Tushare HTTP 502")
            if stamp == "20280228":
                return []  # A successfully verified empty shard also survives a retry.
            return [{"ts_code": "000001.SZ", "trade_date": stamp, "close": "12"}]

        def runner(store, current_profiles, datasets, **options):
            selected.append(set(datasets))
            return run_ingestion(store, current_profiles, datasets, **options)

        with patch("financedb.ops.datetime", LeapDay):
            manager = self.manager(query, profiles=profiles, runner=runner)
            with self.browser(manager) as browser:
                self.register(browser)
                started = browser.post("/ops/jobs", headers=HEADERS, json={"mode": "history"})
                state = self.completed_job(browser, started, status="partial")
                initial = state["full_job"]
                self.assertEqual(state["initialized_categories"], ["外汇数据"])
        self.assertEqual(calls, ["20280226", "20280227", "20280228"])
        manager.close()
        failed.clear()
        calls.clear()

        with patch("financedb.ops.datetime", FollowingDay):
            manager = self.manager(query, profiles=profiles, runner=runner)
            with self.browser(manager) as browser:
                self.assertEqual(browser.post("/auth/login", headers=HEADERS, json=ADMIN).status_code, 200)
                self.assertEqual(browser.get("/ops/state").json()["initialized_categories"], ["外汇数据"])
                started = browser.post("/ops/jobs", headers=HEADERS, json={"mode": "history"})
                state = self.completed_job(browser, started)
                retried = state["full_job"]
                self.assertEqual((retried["start"], retried["end"]), (initial["start"], initial["end"]))
                daily_entry = next(item for item in retried["datasets"] if item["dataset_id"] == "daily")
                self.assertEqual(daily_entry["skipped"], 2)
                fx_group = next(item for item in retried["categories"] if item["name"] == "外汇数据")
                self.assertEqual((fx_group["status"], fx_group["datasets_finished"], fx_group["partitions_done"]),
                                 ("initialized", 1, 0))
                self.assertCountEqual(state["initialized_categories"], ["股票数据", "外汇数据"])
                self.assertEqual(manager.store.row_count("daily"), 2)

                next_full = self.completed_job(browser, browser.post("/ops/jobs", headers=HEADERS, json={"mode": "history"}))
                self.assertTrue(all(group["status"] == "initialized" for group in next_full["full_job"]["categories"]))
        self.assertEqual(selected, [{"daily", "stock_basic", "fx_daily"}, {"daily", "stock_basic"}])
        self.assertEqual(calls, ["20280227"])

    def test_completed_category_is_saved_while_another_category_is_running(self):
        factor = self.profiles["factor_list"]
        daily = self.daily | {"history_start": "2028-02-28"}
        collecting_daily = Event()
        release_daily = Event()

        def query(dataset_id, params):
            if dataset_id == "factor_list":
                return [{"factor_name": "test_factor", "asset_type": "STK"}]
            collecting_daily.set()
            release_daily.wait(6)
            return []

        with patch("financedb.ops.datetime", LeapDay):
            manager = self.manager(query, profiles={"factor_list": factor, "daily": daily}, runner=run_ingestion)
            try:
                with self.browser(manager) as browser:
                    self.register(browser)
                    started = browser.post("/ops/jobs", headers=HEADERS, json={"mode": "history"})
                    self.assertTrue(collecting_daily.wait(4))
                    state = browser.get("/ops/state").json()
                    self.assertEqual(state["initialized_categories"], ["量化因子库"])
                    stop = browser.post("/ops/jobs/stop", headers=HEADERS)
                    self.assertEqual(stop.status_code, 200, stop.text)
                    release_daily.set()
                    state = self.completed_job(browser, started, status="cancelled")
                    self.assertEqual(state["initialized_categories"], ["量化因子库"])
            finally:
                release_daily.set()
        manager.close()
        restored = self.manager(query, profiles={"factor_list": factor, "daily": daily})
        self.assertEqual(restored.state()["initialized_categories"], ["量化因子库"])

    def test_legacy_completed_categories_and_manual_markers_stay_with_current_database(self):
        completed_groups = [{"name": name, "status": "complete", "datasets_total": 1, "datasets_finished": 1,
                             "partitions_done": 1, "partitions_failed": 0}
                            for name in ("外汇数据", "股票数据")]
        incomplete_group = {"name": "债券专题", "status": "partial", "datasets_total": 1, "datasets_finished": 0,
                            "partitions_done": 0, "partitions_failed": 1}
        legacy = {"id": "legacy-full", "is_full": True, "recent_history": True, "mode": "history", "status": "partial",
                  "start": "2027-02-28", "end": "2028-02-28", "categories": [*completed_groups, incomplete_group]}
        store = Store(self.database_url)
        try:
            store.initialize()
            store.write_operation(FULL_JOB_OPERATION, legacy)
        finally:
            store.close()

        requests = []
        def query(dataset_id, params):
            requests.append((dataset_id, params))
            return []

        fx_daily = self.profiles["fx_daily"] | {"request": self.daily["request"] | {"incremental_days": 1}}
        profiles = {"daily": self.daily, "fx_daily": fx_daily, "cb_daily": self.profiles["cb_daily"]}
        simulated_target = self.database_url.rsplit("/", 1)[0] + "/simulated_category_mysql.sqlite3"
        mysql_config = {"host": "127.0.0.1", "port": 3306, "database": "finance", "username": "collector",
                        "password": "fixture-category-db-password"}

        def open_simulated_target(*args, **kwargs):
            store = Store(simulated_target)
            store.initialize()
            return store

        with patch("financedb.ops.datetime", LeapDay), patch("financedb.targets.open_mysql_store", side_effect=open_simulated_target):
            manager = self.manager(query, profiles=profiles)
            with self.browser(manager) as browser:
                self.register(browser)
                self.assertEqual(browser.get("/ops/state").json()["initialized_categories"], ["外汇数据"])
                marked = browser.put("/ops/full-history/initialized-categories", headers=HEADERS,
                                     json={"categories": ["债券专题"]})
                self.assertEqual(marked.status_code, 200, marked.text)
                self.assertCountEqual(browser.get("/ops/state").json()["initialized_categories"], ["外汇数据", "债券专题"])
                self.assertEqual(requests, [])

                target_endpoint = "/ops/database-target"
                switched = browser.post(target_endpoint, headers=HEADERS, json={"kind": "mysql", "mysql": mysql_config})
                self.assertEqual(switched.status_code, 200, switched.text)
                self.assertEqual(browser.get("/ops/state").json()["initialized_categories"], [])
                switched = browser.post(target_endpoint, headers=HEADERS, json={"kind": "sqlite"})
                self.assertEqual(switched.status_code, 200, switched.text)
                self.assertCountEqual(browser.get("/ops/state").json()["initialized_categories"], ["外汇数据", "债券专题"])

                started = browser.post("/ops/category-jobs", headers=HEADERS, json={"category": "外汇数据"})
                incremental = self.completed_job(browser, started)["incremental_job"]
                self.assertEqual((incremental["category"], incremental["categories"][0]["status"]), ("外汇数据", "complete"))
                body = {"dataset_id": "fx_daily", "start": "2028-02-15", "end": "2028-02-15"}
                started = browser.post(BACKFILL_ENDPOINT, headers=HEADERS, json=body)
                self.assertEqual(self.completed_job(browser, started)["history_backfill"]["dataset_id"], "fx_daily")
                self.assertIn(("fx_daily", {"trade_date": "20280215"}), requests)
                self.assertGreaterEqual(len(requests), 2)

    def test_table_catalog_and_backfill_validate_permissions_and_parameters(self):
        def query(dataset_id, params):
            self.fail(f"无效操作触发采集 {dataset_id} {params}")

        manager = self.manager(query)
        body = {"dataset_id": "daily", "start": "2020-01-02", "end": "2020-01-03"}
        with self.browser(manager) as browser:
            self.assertEqual(browser.get(CATALOG_ENDPOINT).status_code, 401)
            self.assertEqual(browser.get(DAILY_COVERAGE_ENDPOINT).status_code, 401)
            self.assertEqual(browser.post(BACKFILL_ENDPOINT, headers=HEADERS, json=body).status_code, 401)
            self.register(browser)
            result = browser.get(CATALOG_ENDPOINT)
            self.assertEqual(result.status_code, 200, result.text)
            paths = dict(table_paths(result.json()["tree"]))
            self.assertEqual(paths["daily"], ("股票数据", "行情数据", "历史日线"))
            self.assertEqual(paths["factor_value"], ("量化因子库", "因子数据"))
            self.assertTrue({"stock_basic", "factor_list", "stk_mins", "fut_tick"}.isdisjoint(paths))
            for dataset_id in ("stock_basic", "factor_list", "stk_mins", "fut_tick", "unknown_fixture"):
                with self.subTest(coverage=dataset_id):
                    self.assertEqual(browser.get(f"{CATALOG_ENDPOINT}/{dataset_id}/coverage").status_code, 422)

            wrong_origin = browser.post(BACKFILL_ENDPOINT, headers={"Origin": "https://elsewhere.test"}, json=body)
            self.assertEqual(wrong_origin.status_code, 403)
            for invalid in ({"dataset_id": "daily", "start": "2020-01-02"},
                            body | {"start": "2020-01-04"}, body | {"end": "2099-01-01"},
                            body | {"start": "2020-02-30"}, body | {"dataset_id": "stock_basic"},
                            body | {"dataset_id": "fut_tick"}, body | {"dataset_id": "stk_mins"},
                            body | {"dataset_id": "unknown_fixture"}):
                with self.subTest(body=invalid):
                    result = browser.post(BACKFILL_ENDPOINT, headers=HEADERS, json=invalid)
                    self.assertEqual(result.status_code, 422, result.text)
            self.assertIsNone(browser.get("/ops/state").json()["job"])

            self.register(browser, MEMBER)
            self.assertEqual(browser.get(CATALOG_ENDPOINT).status_code, 403)
            self.assertEqual(browser.get(DAILY_COVERAGE_ENDPOINT).status_code, 403)
            self.assertEqual(browser.post(BACKFILL_ENDPOINT, headers=HEADERS, json=body).status_code, 403)

    def test_daily_coverage_reads_committed_date_range_with_no_upstream_request(self):
        manager = self.manager(lambda *_: self.fail("覆盖日期查询不应访问 Tushare"))
        with self.browser(manager) as browser:
            self.register(browser)
            empty = browser.get(DAILY_COVERAGE_ENDPOINT)
            self.assertEqual(empty.status_code, 200, empty.text)
            self.assertEqual(empty.json(), {"dataset_id": "daily", "min_date": None, "max_date": None, "has_rows": False})

            manager.store.apply_business_rows(self.daily, [
                {"ts_code": "000001.SZ", "trade_date": "20260714"},
                {"ts_code": "000001.SZ", "trade_date": "2025-06-12"},
            ])
            with patch.object(manager.store, "business_summary", side_effect=AssertionError("expected stored summary")):
                self.assertEqual(browser.get(DAILY_COVERAGE_ENDPOINT).json(), {
                    "dataset_id": "daily", "min_date": "2025-06-12", "max_date": "2026-07-14", "has_rows": True,
                })
            browser.get("/ops/state")
            manager.store.apply_business_rows(self.daily, [
                {"ts_code": "000001.SZ", "trade_date": "20240110"},
                {"ts_code": "000001.SZ", "trade_date": "20261128"},
            ])
            self.assertEqual(browser.get(DAILY_COVERAGE_ENDPOINT).json(), {
                "dataset_id": "daily", "min_date": "2024-01-10", "max_date": "2026-11-28", "has_rows": True,
            })

    def test_daily_coverage_falls_back_to_business_rows_and_tracks_target_switches(self):
        manager = self.manager(lambda *_: self.fail("覆盖日期查询不应访问 Tushare"))
        with manager.store.engine.begin() as conn:
            conn.execute(business_tables["daily"].insert(), {"ts_code": "000001.SZ"})

        simulated_target = self.database_url.rsplit("/", 1)[0] + "/simulated_mysql.sqlite3"
        mysql_config = {"host": "127.0.0.1", "port": 3306, "database": "finance", "username": "collector",
                        "password": "fixture-coverage-db-password"}

        def open_simulated_target(*args, **kwargs):
            store = Store(simulated_target)
            store.initialize()
            store.apply_business_rows(self.daily, [{"ts_code": "000001.SZ", "trade_date": "20150316"}])
            return store

        with patch("financedb.targets.open_mysql_store", side_effect=open_simulated_target):
            with self.browser(manager) as browser:
                self.register(browser)
                self.assertEqual(browser.get(DAILY_COVERAGE_ENDPOINT).json(), {
                    "dataset_id": "daily", "min_date": None, "max_date": None, "has_rows": True,
                })
                with manager.store.engine.begin() as conn:
                    conn.execute(business_tables["daily"].insert(), [
                        {"ts_code": "000001.SZ", "trade_date": "2024-04-08"},
                        {"ts_code": "000001.SZ", "trade_date": "20240102"},
                    ])
                imported = {"dataset_id": "daily", "min_date": "2024-01-02", "max_date": "2024-04-08", "has_rows": True}
                self.assertEqual(browser.get(DAILY_COVERAGE_ENDPOINT).json(), imported)

                target_endpoint = "/ops/database-target"
                switched = browser.post(target_endpoint, headers=HEADERS, json={"kind": "mysql", "mysql": mysql_config})
                self.assertEqual(switched.status_code, 200, switched.text)
                self.assertEqual(browser.get(DAILY_COVERAGE_ENDPOINT).json(), {
                    "dataset_id": "daily", "min_date": "2015-03-16", "max_date": "2015-03-16", "has_rows": True,
                })
                switched = browser.post(target_endpoint, headers=HEADERS, json={"kind": "sqlite"})
                self.assertEqual(switched.status_code, 200, switched.text)
                self.assertEqual(browser.get(DAILY_COVERAGE_ENDPOINT).json(), imported)

    def test_factor_backfill_rejects_old_dates_and_records_the_clipped_window(self):
        requests = []

        def query(dataset_id, params):
            requests.append((dataset_id, params))
            return [{"ts_code": "000001.SZ"}] if dataset_id == "stock_basic" else []

        with patch("financedb.ops.datetime", LeapDay):
            manager = self.manager(query, profiles={
                "stock_basic": self.stock, "factor_value": self.profiles["factor_value"],
            })
            with self.browser(manager) as browser:
                self.register(browser)
                body = {"dataset_id": "factor_value", "start": "2020-01-01", "end": "2028-01-29"}
                denied = browser.post(BACKFILL_ENDPOINT, headers=HEADERS, json=body)
                self.assertEqual(denied.status_code, 422, denied.text)
                self.assertIn("最近 30 天", denied.json()["detail"])
                self.assertEqual(requests, [])

                started = browser.post(BACKFILL_ENDPOINT, headers=HEADERS, json=body | {"end": "2028-02-29"})
                job = self.completed_job(browser, started)["history_backfill"]
                self.assertEqual((job["start"], job["end"]), ("2028-01-30", "2028-02-28"))
                self.assertEqual(requests, [("stock_basic", {}), ("factor_value", {
                    "ts_code": "000001.SZ", "start_date": "20280130", "end_date": "20280228",
                })])

    def test_single_table_backfill_reuses_checkpoints_and_keeps_progress_after_restart(self):
        calls = []
        profiles = {"daily": self.daily, "stock_basic": self.stock, "cyq_chips": self.profiles["cyq_chips"]}

        def query(dataset_id, params):
            calls.append((dataset_id, params))
            if dataset_id == "stock_basic":
                return [{"ts_code": "000001.SZ"}]
            if dataset_id == "cyq_chips":
                return [{"ts_code": "000001.SZ", "trade_date": "20200103", "price": "10", "percent": "0.5"}]
            return []

        manager = self.manager(query, profiles=profiles)
        body = {"dataset_id": "cyq_chips", "start": "2020-01-02", "end": "2020-01-06"}
        with self.browser(manager) as browser:
            self.register(browser)
            state = self.completed_job(browser, browser.post(BACKFILL_ENDPOINT, headers=HEADERS, json=body))
            job = state["history_backfill"]
            self.assertEqual(job["id"], state["job"]["id"])
            self.assertEqual(job["trigger"], "history_backfill")
            for key, value in body.items():
                self.assertEqual(job[key], value)
            self.assertEqual(job["datasets_total"], 1)
            self.assertEqual([dataset["dataset_id"] for dataset in job["datasets"]], ["cyq_chips"])
            self.assertEqual(calls, [("stock_basic", {}), ("cyq_chips", {
                "ts_code": "000001.SZ", "start_date": "20200102", "end_date": "20200106",
            })])
            self.assertEqual(manager.store.row_count("cyq_chips"), 1)
            second = self.completed_job(browser, browser.post(BACKFILL_ENDPOINT, headers=HEADERS, json=body))
            self.assertEqual(second["history_backfill"]["datasets"][0]["skipped"], 1)
            self.assertEqual(len(calls), 2)

            latest_id = second["history_backfill"]["id"]
            unrelated = browser.post("/ops/jobs", headers=HEADERS, json={"mode": "sample", "datasets": ["daily"],
                                                                        "start": "2020-01-03", "end": "2020-01-03"})
            self.assertEqual(self.completed_job(browser, unrelated)["history_backfill"]["id"], latest_id)

        restored = self.manager(query, profiles=profiles)
        with self.browser(restored) as browser:
            self.assertEqual(browser.post("/auth/login", headers=HEADERS, json=ADMIN).status_code, 200)
            state = browser.get("/ops/state").json()
            self.assertEqual(state["history_backfill"]["id"], latest_id)
            self.assertEqual(state["history_backfill"]["datasets"][0]["skipped"], 1)
