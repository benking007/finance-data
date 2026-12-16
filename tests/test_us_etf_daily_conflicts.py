"""US ETF duplicate quarantine. All prices and amounts are synthetic."""

from unittest import TestCase
from unittest.mock import patch

from financedb.catalog import load_profiles
from financedb.ingest import Partition, _split, run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store


DATASET = "us_etf_daily"
DAY = "2026-12-15"
FIRST = {"ts_code": "STXV", "trade_date": "20261215", "close": 10, "open": 11, "high": 12, "low": 9,
         "pre_close": 10, "change": 0, "pct_change": 0, "vol": 123, "amount": 1230, "vwap": 10,
         "turnover_ratio": 5.5, "total_mv": 123400}
SECOND = FIRST | {"pre_close": 11, "change": -1, "pct_change": -9.09, "turnover_ratio": 6.5, "total_mv": 234500}
SPY = FIRST | {"ts_code": "SPY"}


class Source:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        self.calls.append(dict(params))
        if "ts_code" in params:
            return [row for row in self.rows if row["ts_code"] == params["ts_code"]]
        start = params.get("offset", 0)
        return self.rows[start:start + params.get("limit", profile["row_limit"])]


class UsEtfDailyConflictTests(TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.profile = load_profiles()[DATASET]

    def collect(self, rows, mode="incremental", **overrides):
        self.client = Source(rows)
        result = run_ingestion(self.store, {DATASET: self.profile | overrides}, [DATASET], client=self.client,
                               mode=mode, start=DAY, end=DAY, today="2026-12-16")
        return result["datasets"][0]

    def stored(self):
        return {row["ts_code"]: row for row in self.store.query_rows(self.profile)["rows"]}

    def test_failed_partition_retries_without_selecting_a_conflicting_bar(self):
        rows = [FIRST, SPY, SECOND]
        failed = self.collect(rows, drop_conflicting_keys=False)
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(self.stored())
        with patch("financedb.ingest.ops_log.emit") as emit:
            result = self.collect(rows)
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(set(self.stored()), {"SPY"})
        checkpoint, = self.store.list_partitions(DATASET)
        self.assertEqual((checkpoint["source_count"], checkpoint["row_count"]), (3, 1))
        self.assertIn("ts_code=STXV", checkpoint["message"])
        self.assertIn("change, pct_change, pre_close, total_mv, turnover_ratio", checkpoint["message"])
        self.assertNotIn("123400", checkpoint["message"])
        event, = [call for call in emit.call_args_list if call.args[0] == "data.key_conflict_dropped"]
        self.assertEqual(event.args[1], "WARN")
        self.assertEqual(event.kwargs["detail"]["rows"], [FIRST, SECOND])
        self.collect(rows)
        self.assertFalse(self.client.calls)

    def test_preserves_previous_stored_bar_regardless_of_response_order(self):
        self.store.apply_business_rows(self.profile, [FIRST | {"total_mv": 555555}])
        before = self.stored()["STXV"]
        result = self.collect([SECOND, SPY, FIRST, FIRST], "history")
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(set(self.stored()), {"SPY", "STXV"})
        self.assertEqual(self.stored()["STXV"], before)

    def test_essential_difference_on_third_row_fails_whole_response(self):
        for field in ("open", "close", "high", "low", "amount", "vol", "vwap", "new_field"):
            with self.subTest(field=field):
                result = self.collect([SPY, FIRST, SECOND, SECOND | {field: 4}])
                self.assertEqual(result["status"], "failed", result)
                self.assertIn(field, result["message"])
                self.assertFalse(self.stored())

    def test_excess_conflicts_reject_whole_response(self):
        limit = self.profile["max_conflicting_keys"]
        self.assertEqual(limit, 1)
        rows = [SPY] + [base | {"ts_code": f"TEST{i}"} for i in range(limit + 1) for base in (FIRST, SECOND)]
        with patch("financedb.ingest.ops_log.emit") as emit:
            result = self.collect(rows)
        self.assertEqual(result["status"], "failed", result)
        self.assertFalse(self.stored())
        event, = [call for call in emit.call_args_list if call.args[0] == "data.key_conflicts_rejected"]
        self.assertEqual(event.kwargs["detail"]["count"], limit + 1)

    def test_conflict_across_verified_pages_preserves_completion_receipt(self):
        rows = [FIRST, SPY, SPY | {"ts_code": "IWM"}, SPY | {"ts_code": "QQQ"}, SECOND]
        result = self.collect(rows, row_limit=4)
        self.assertEqual(result["status"], "complete", result)
        self.assertIn("STXV", result["message"])
        self.assertEqual(set(self.stored()), {"SPY", "IWM", "QQQ"})
        checkpoint, = self.store.list_partitions(DATASET)
        self.assertEqual(checkpoint["message"], PAGINATION_VERIFIED_MESSAGE)

    def test_a_later_page_with_a_price_conflict_must_fail_before_requerying_by_code(self):
        rows = [FIRST, SPY, SPY | {"ts_code": "IWM"}, SPY | {"ts_code": "QQQ"}, SECOND | {"close": 9}]
        result = self.collect(rows, row_limit=4)
        self.assertEqual(result["status"], "failed", result)
        self.assertIn("close", result["message"])
        self.assertFalse(self.stored())
        self.assertTrue(all("ts_code" not in call for call in self.client.calls))

    def test_a_code_quarantined_in_capped_sample_cannot_be_reintroduced_by_a_child(self):
        day = Partition(params={"trade_date": "20261215"})
        children = list(_split(self.profile, day, lambda *_: ["STXV", "SPY", "IWM"], raw=[FIRST, SECOND, SPY]))
        self.assertCountEqual([child.code for child in children], ["SPY", "IWM"])
