from datetime import date, datetime, time
import unittest
from unittest.mock import patch

from sqlalchemy import event

from financedb.catalog import load_profiles
from financedb.ingest import SHANGHAI, plan_partitions, probe_factor_cross_section, run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store


class FactorIncrementalTest(unittest.TestCase):
    def setUp(self):
        self.profiles = load_profiles()
        self.profiles["factor_value"] = self.profiles["factor_value"] | {"row_limit": 4}
        self.today = date(2026, 12, 2)
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)

    def run_factor(self, query):
        class Client:
            def query(self, profile, params, *, cancelled=None):
                return query(profile["id"], params)

        evening = datetime.combine(self.today, time(20), SHANGHAI)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return evening.astimezone(tz) if tz else evening.replace(tzinfo=None)

        with patch("financedb.ingest.datetime", Clock):
            return run_ingestion(self.store, self.profiles, ["factor_value"], client=Client(), mode="incremental")

    def test_planner_preserves_stock_selector_for_explicit_incremental_and_history(self):
        profile = self.profiles["factor_value"]
        options = {"today": self.today, "codes": ["600000.SH"]}
        before, = plan_partitions(object(), profile, mode="incremental", current_time=time(19, 44), **options)
        self.assertEqual(before.params, {"ts_code": "600000.SH", "start_date": "20261130", "end_date": "20261201"})
        after, = plan_partitions(object(), profile, mode="incremental", current_time=time(19, 45), **options)
        self.assertEqual(after.params, {"ts_code": "600000.SH", "start_date": "20261201", "end_date": "20261202"})
        history, = plan_partitions(object(), profile, mode="history", **options)
        self.assertEqual(history.params, {"ts_code": "600000.SH", "start_date": "20261102", "end_date": "20261201"})

    def test_one_shot_probe_reports_the_cap_without_pagination(self):
        calls = []

        class Client:
            def query(self, profile, params):
                calls.append(params.copy())
                return [{"ts_code": f"600{index:03d}.SH", "trade_date": "20261201",
                         "factor_name": "MACD", "factor_value": 1} for index in range(4)]

        result = probe_factor_cross_section(Client(), self.profiles["factor_value"], "MACD", "20261201")
        self.assertEqual(calls, [{"factor_name": "MACD", "trade_date": "20261201"}])
        self.assertEqual((result["rows"], result["stocks"], result["capped"]), (4, 4, True))

    def test_two_daily_cross_sections_use_stock_factor_catalog_and_verify_capped_pages(self):
        calls = []

        def query(dataset, params):
            calls.append((dataset, params.copy()))
            if dataset == "factor_list":
                return [{"factor_name": "MACD", "asset_type": "STK"},
                        {"factor_name": "VOL", "asset_type": "STK"},
                        {"factor_name": "ETF_ONLY", "asset_type": "ETF"}]
            self.assertEqual(dataset, "factor_value")
            self.assertNotIn("ts_code", params)
            name, stamp = params["factor_name"], params["trade_date"]
            count = 5 if (name, stamp) == ("MACD", "20261201") else 2
            rows = [{"ts_code": f"600{index:03d}.SH", "trade_date": stamp,
                     "factor_name": name, "factor_value": "0.1"} for index in range(count)]
            offset = params.get("offset", 0)
            return rows[offset:offset + params.get("limit", 4)]

        result = self.run_factor(query)
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(calls[0], ("factor_list", {"asset_type": "STK"}))
        daily = [(params["factor_name"], params["trade_date"])
                 for dataset, params in calls if dataset == "factor_value" and "offset" not in params]
        self.assertCountEqual(daily, [(name, stamp) for name in ("MACD", "VOL")
                                      for stamp in ("20261201", "20261202")])
        self.assertEqual(self.store.row_count("factor_value"), 11)
        partition = next(partition for partition in self.store.list_partitions("factor_value")
                         if partition["params"] == {"factor_name": "MACD", "trade_date": "20261201"})
        self.assertEqual(partition["message"], PAGINATION_VERIFIED_MESSAGE)

    def test_cap_keeps_verified_sample_without_switching_to_stock_requests(self):
        def query(dataset, params):
            if dataset == "factor_list":
                return [{"factor_name": "MACD", "asset_type": "STK"}]
            self.assertEqual(dataset, "factor_value")
            self.assertNotIn("ts_code", params)
            stamp = params.get("trade_date") or params["start_date"]
            return [{"ts_code": f"600{index:03d}.SH", "trade_date": stamp,
                     "factor_name": "MACD", "factor_value": 1} for index in range(4)]

        result = self.run_factor(query)
        self.assertEqual(result["status"], "partial", result)
        self.assertEqual(self.store.row_count("factor_value"), 8)
        self.assertEqual({part["status"] for part in self.store.list_partitions("factor_value")}, {"partial"})

    def test_cross_section_writes_batch_existing_row_lookups(self):
        profile = self.profiles["factor_value"]
        self.store.initialize()
        rows = [{"ts_code": f"600{index:03d}.SH", "trade_date": "20261201",
                 "factor_name": "MACD", "factor_value": "0.1"} for index in range(301)]
        other = rows[0] | {"factor_name": "VOL"}
        self.store.apply_business_rows(profile, [*rows, other])
        lookups = []

        def observe(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith("SELECT") and "FROM factor_value" in statement:
                lookups.append(statement)

        event.listen(self.store.engine, "before_cursor_execute", observe)
        try:
            self.store.apply_business_rows(profile, [row | {"factor_value": "0.2"} for row in rows])
        finally:
            event.remove(self.store.engine, "before_cursor_execute", observe)
        self.assertEqual(len(lookups), 2)
        self.assertEqual(self.store.row_count("factor_value"), 302)
        self.assertIn(other, self.store.query_rows(profile, code=other["ts_code"])["rows"])


if __name__ == "__main__":
    unittest.main()
