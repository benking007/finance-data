from datetime import date, datetime, time
from types import SimpleNamespace
import unittest

from financedb.catalog import load_profiles
from financedb.ingest import SHANGHAI, incremental_date_range, plan_partitions, run_ingestion
from financedb.schedule_policy import table_schedule_policy
from financedb.storage import Store


INDUSTRY = "moneyflow_ind_dc"
MARKET = "moneyflow_mkt_dc"
FRIDAY = date(2026, 12, 18)


class FlowIncrementalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profiles = load_profiles()

    def test_cutoff_and_explicit_end(self):
        before = datetime.combine(FRIDAY, time(21, 29, 59), SHANGHAI)
        after = datetime.combine(FRIDAY, time(21, 30), SHANGHAI)
        yesterday = date(2026, 12, 17)
        for key in (INDUSTRY, MARKET):
            with self.subTest(table=key):
                profile = self.profiles[key]
                policy = table_schedule_policy(profile)
                self.assertEqual((policy["earliest_time"], policy["default_time"]), ("21:30", "21:30"))
                self.assertEqual((policy["cadence"], policy["exchange"], policy["calendar_offset"]),
                                 ("trading_day", "SSE", 0))
                self.assertEqual(incremental_date_range(profile, before)[1], yesterday)
                self.assertEqual(incremental_date_range(profile, after)[1], FRIDAY)
                self.assertEqual(incremental_date_range(profile, after, end=yesterday)[1], yesterday)

    def test_incremental_skips_closures_and_history_keeps_its_window(self):
        store = Store("sqlite://")
        self.addCleanup(store.close)
        store.initialize()
        store.commit_partition(self.profiles["trade_cal"], "closed", {}, [
            {"cal_date": "20261217", "exchange": "SSE", "is_open": 0},
        ])
        for key in (INDUSTRY, MARKET):
            parts = plan_partitions(store, self.profiles[key], mode="incremental",
                                    today=date(2026, 12, 19), current_time=time(22), start=date(2026, 12, 17))
            self.assertEqual({part.params["trade_date"] for part in parts}, {"20261218"})
        history, = plan_partitions(store, self.profiles[MARKET], mode="history",
                                   today=FRIDAY, start=date(2026, 1, 1), current_time=time(22))
        self.assertEqual(history.params, {"start_date": "20260101", "end_date": "20261217"})

    def test_late_publication_retries_only_missing_dates_and_categories(self):
        store = Store("sqlite://")
        self.addCleanup(store.close)
        calls = []
        published = False

        class Client:
            def query(self, profile, params, *, cancelled=None):
                if profile["id"] == "dc_index":
                    return [dict(params, ts_code="BK0001.DC")]
                day, kind = params["trade_date"], params.get("content_type")
                calls.append((day, kind))
                if not published and day == "20261218" and kind in (None, "行业"):
                    return []
                row = {"trade_date": day, "net_amount": 0}
                if kind:
                    row.update(ts_code="BK0001.DC", content_type=kind)
                return [row]

        def collect():
            return run_ingestion(store, self.profiles, [MARKET, INDUSTRY], client=Client(),
                                 mode="incremental", today=FRIDAY, start="20261217", end="20261218")

        initial = collect()
        states = {item["dataset_id"]: item["status"] for item in initial["datasets"]}
        self.assertEqual((states[MARKET], states[INDUSTRY]), ("partial", "partial"), initial)
        self.assertEqual(len(calls), 8)
        calls.clear()
        published = True
        result = collect()
        self.assertEqual(result["status"], "complete", result)
        self.assertCountEqual(calls, [("20261218", None), ("20261218", "行业")])
        for key in (INDUSTRY, MARKET):
            self.assertTrue(all(item["status"] == "complete" for item in store.list_partitions(key)))

    def test_null_market_amount_can_be_retried_and_zero_is_valid(self):
        store = Store("sqlite://")
        self.addCleanup(store.close)

        def collect(value):
            client = SimpleNamespace(query=lambda profile, params, **kwargs: [dict(params, net_amount=value)])
            return run_ingestion(store, self.profiles, [MARKET], client=client, mode="incremental",
                                 today=FRIDAY, start=FRIDAY, end=FRIDAY)

        self.assertEqual(collect(None)["datasets"][0]["status"], "failed")
        self.assertEqual(collect(0)["datasets"][0]["rows"], 1)

    def test_one_board_code_may_be_absent_from_the_other_categories(self):
        store = Store("sqlite://")
        self.addCleanup(store.close)

        def query(profile, params, **kwargs):
            if profile["id"] == "dc_index":
                return [dict(params, ts_code="BK0001.DC")]
            return [dict(params, net_amount=1)] if params["content_type"] == "行业" else []

        report = run_ingestion(store, self.profiles, [INDUSTRY], client=SimpleNamespace(query=query),
                               mode="incremental", today=FRIDAY, start=FRIDAY, end=FRIDAY, codes=["BK0001.DC"])
        self.assertEqual(report["status"], "complete", report)
        self.assertCountEqual([item["status"] for item in store.list_partitions(INDUSTRY)],
                              ["complete", "empty", "empty"])
