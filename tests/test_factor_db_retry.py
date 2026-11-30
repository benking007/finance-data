import json
import sqlite3
import unittest
from threading import Event
from unittest.mock import patch

from sqlalchemy import event, func, select
from sqlalchemy.exc import OperationalError

from financedb.business_tables import business_tables
from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import Store, storage_error_details


def sqlite_error(code):
    driver_error = sqlite3.OperationalError("private driver details")
    driver_error.sqlite_errorcode = code
    return OperationalError("private statement", {"password": "private parameter"}, driver_error)


class FactorDatabaseRetryTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        profile = load_profiles()["factor_value"]
        self.profile = profile | {"request": profile["request"] | {"window_days": 1}}
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        day = params["start_date"]
        self.calls.append(day)
        return [{"factor_name": "test_factor", "ts_code": params["ts_code"], "trade_date": day, "factor_value": "1.25"}]

    def collect(self, *, end="20261124", cancelled=None):
        return run_ingestion(self.store, {"factor_value": self.profile}, ["factor_value"], client=self, mode="history",
                             start="20261124", end=end, today="2026-11-27", codes=["600000.SH"], cancelled=cancelled)

    def test_transient_write_rolls_back_and_reuses_same_response(self):
        save = self.store._save_partition
        attempts = []
        table = business_tables["factor_value"]

        def write(conn, values, **kwargs):
            # Writes and the checkpoint must both roll back before the retry.
            attempts.append(conn.scalar(select(func.count()).select_from(table)))
            save(conn, values, **kwargs)
            if len(attempts) == 1:
                raise sqlite_error(sqlite3.SQLITE_BUSY)

        with patch.object(self.store, "_save_partition", side_effect=write), patch("financedb.ingest._wait") as wait:
            result = self.collect()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(attempts, [1, 1])
        self.assertEqual(self.calls, ["20261124"])
        self.assertEqual(self.store.row_count("factor_value"), 1)
        self.assertEqual([item["status"] for item in self.store.list_partitions("factor_value")], ["complete"])
        wait.assert_called_once()
        self.assertEqual(self.collect()["datasets"][0]["skipped"], 1)
        self.assertEqual(self.calls, ["20261124"])

    def test_disk_full_keeps_prior_checkpoint_without_retry_and_hides_driver_details(self):
        save = self.store._save_partition
        attempts = []

        def write(conn, values, **kwargs):
            attempts.append(values["params"])
            if len(attempts) > 1:
                raise sqlite_error(sqlite3.SQLITE_FULL)
            save(conn, values, **kwargs)

        with patch.object(self.store, "_save_partition", side_effect=write), patch("financedb.ingest._wait") as wait:
            result = self.collect(end="20261125")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(attempts), 2)
        wait.assert_not_called()
        self.assertEqual(result["datasets"][0]["failed"], 1)
        self.assertIn("SQLite 13 · 存储空间不足", result["datasets"][0]["message"])
        self.assertNotIn("private", repr(result))
        self.assertEqual(self.store.row_count("factor_value"), 1)
        self.assertEqual(len(self.store.list_partitions("factor_value")), 1)

    def test_transient_retry_stops_on_cancellation(self):
        stopped = Event()

        def write(*args, **kwargs):
            stopped.set()
            raise sqlite_error(sqlite3.SQLITE_LOCKED_SHAREDCACHE)

        with patch.object(self.store, "_save_partition", side_effect=write) as save:
            result = self.collect(cancelled=stopped.is_set)
        save.assert_called_once()
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self.store.row_count("factor_value"), 0)

    def test_transient_retry_is_bounded(self):
        with patch.object(self.store, "_save_partition", side_effect=sqlite_error(sqlite3.SQLITE_BUSY)) as save, \
             patch("financedb.ingest._wait") as wait:
            result = self.collect()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.calls, ["20261124"])
        self.assertEqual(save.call_count, 3)
        self.assertEqual(wait.call_count, 2)
        self.assertEqual(result["datasets"][0]["failed"], 1)
        self.assertEqual(self.store.row_count("factor_value"), 0)
        self.assertEqual(self.store.list_partitions("factor_value"), [])

    def test_exhausted_mysql_disconnect_only_replays_its_missing_checkpoint(self):
        save = self.store._save_partition
        attempts = []
        disconnected = OperationalError("private statement", {}, Exception(2013, "private driver"),
                                        connection_invalidated=True)

        def write(conn, values, **kwargs):
            day = json.loads(values["params"])["start_date"]
            attempts.append(day)
            save(conn, values, **kwargs)
            if day == "20261125":
                raise disconnected

        with patch.object(self.store, "_save_partition", side_effect=write), patch("financedb.ingest._wait"), \
             patch("financedb.ingest.storage_error_details",
                   side_effect=lambda error, _: storage_error_details(error, "mysql")):
            result = self.collect(end="20261126")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["datasets"][0]["failed"], 1)
        self.assertIn("MySQL 2013", result["datasets"][0]["message"])
        self.assertEqual(attempts, ["20261124", "20261125", "20261125", "20261125", "20261126"])
        self.assertEqual(self.calls, ["20261124", "20261125", "20261126"])
        self.assertEqual(self.store.row_count("factor_value"), 2)
        self.assertEqual({item["params"]["start_date"] for item in self.store.list_partitions("factor_value")},
                         {"20261124", "20261126"})

        self.calls.clear()
        rerun = self.collect(end="20261126")
        self.assertEqual(rerun["status"], "complete")
        self.assertEqual(rerun["datasets"][0]["skipped"], 2)
        self.assertEqual(self.calls, ["20261125"])
        self.assertEqual(self.store.row_count("factor_value"), 3)

    def test_consecutive_exhausted_writes_stop_a_persistent_failure(self):
        with patch.object(self.store, "_save_partition", side_effect=sqlite_error(sqlite3.SQLITE_BUSY)) as save, \
             patch("financedb.ingest._wait"):
            result = run_ingestion(self.store, {"factor_value": self.profile}, ["factor_value"], client=self,
                                   mode="history", start="20261123", end="20261126",
                                   today="2026-11-27", codes=["600000.SH"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["datasets"][0]["failed"], 3)
        self.assertEqual(save.call_count, 9)
        self.assertEqual(self.calls, ["20261123", "20261124", "20261125"])
        self.assertEqual(self.store.row_count("factor_value"), 0)

    def test_factor_lookup_uses_code_date_scope_and_exact_factor_keys(self):
        self.store.initialize()
        base = {"ts_code": "600000.SH", "trade_date": "20261124", "factor_value": "1.25"}
        self.store.apply_business_rows(self.profile, [
            base | {"factor_name": "target"}, base | {"factor_name": "another"},
            base | {"factor_name": "target", "ts_code": "600001.SH"},
        ])
        lookups = []

        def observe(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith("SELECT") and "FROM factor_value" in statement:
                lookups.append(statement)

        event.listen(self.store.engine, "before_cursor_execute", observe)
        try:
            target = base | {"factor_name": "target", "factor_value": "2.5"}
            self.store.apply_business_rows(self.profile, [target])
        finally:
            event.remove(self.store.engine, "before_cursor_execute", observe)
        self.assertEqual(len(lookups), 1)
        self.assertIn("WHERE factor_value.ts_code = ? AND factor_value.trade_date IN (?)", lookups[0])
        self.assertCountEqual(self.store.query_rows(self.profile)["rows"], [
            target, base | {"factor_name": "another"},
            base | {"factor_name": "target", "ts_code": "600001.SH"},
        ])

    def test_mysql_error_codes_distinguish_transient_and_permanent_failures(self):
        cases = {1205: ("锁等待超时", True), 1213: ("事务死锁", True), 2006: ("连接已断开", True),
                 2013: ("查询时连接中断", True), 1114: ("表空间不足", False), 1153: ("数据包超出服务器限制", False),
                 1146: ("业务表不存在", False)}
        for code, (reason, retryable) in cases.items():
            with self.subTest(code=code):
                error = OperationalError("private statement", {"token": "private parameter"}, Exception(code, "private driver"))
                self.assertEqual(storage_error_details(error, "mysql"),
                                 (f"目标数据库操作失败（MySQL {code} · {reason}）", retryable))


if __name__ == "__main__":
    unittest.main()
