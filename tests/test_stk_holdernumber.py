import unittest
from decimal import Decimal

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import Store


DAY = "2026-12-02"
NEXT_DAY = "2026-12-03"
ANN_DATE = "20261202"
NEXT_ANN_DATE = "20261203"


def holding(code, ann_date):
    return {"ts_code": code, "ann_date": ann_date, "end_date": "20261130", "holder_num": 1234}


class HolderNumberClient:
    def __init__(self, by_date):
        self.by_date = by_date
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        self.calls.append(params.copy())
        return self.by_date[params["ann_date"]]


class HolderNumberSourceDateTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.profile = load_profiles()["stk_holdernumber"]

    def ingest(self, client, *, end=DAY):
        return run_ingestion(
            self.store, {"stk_holdernumber": self.profile}, ["stk_holdernumber"], client=client,
            mode="history", start=DAY, end=end, today="2026-12-04",
        )

    def test_announcement_date_allows_clear_format_variants(self):
        client = HolderNumberClient({ANN_DATE: [
            holding("000001.SZ", ANN_DATE),
            holding("000002.SZ", f" {ANN_DATE} "),
            holding("000003.SZ", Decimal(f"{ANN_DATE}.0")),
            holding("000004.SZ", f" {DAY} "),
        ]})
        self.assertEqual(self.ingest(client)["status"], "complete")
        rows = self.store.query_rows(self.profile, start=DAY, end=DAY)["rows"]
        self.assertEqual({row["ts_code"]: row["ann_date"] for row in rows}, {
            "000001.SZ": ANN_DATE, "000002.SZ": ANN_DATE, "000003.SZ": ANN_DATE, "000004.SZ": DAY,
        })

    def test_partial_day_preserves_valid_rows_and_retries_only_unfinished_day(self):
        valid = holding("000001.SZ", ANN_DATE)
        rows = [valid, holding("000002.SZ", "20261232"), holding("000003.SZ", None)]
        neighbor = holding("000004.SZ", NEXT_ANN_DATE)
        client = HolderNumberClient({ANN_DATE: rows, NEXT_ANN_DATE: [neighbor]})

        self.assertEqual(self.ingest(client, end=NEXT_DAY)["status"], "partial")
        stored = self.store.query_rows(self.profile)["rows"]
        self.assertEqual({row["ts_code"] for row in stored}, {"000001.SZ", "000004.SZ"})
        partitions = {item["params"]["ann_date"]: item for item in self.store.list_partitions("stk_holdernumber")}
        partial = partitions[ANN_DATE]
        self.assertEqual((partial["status"], partial["source_count"], partial["row_count"]), ("partial", 3, 1))
        self.assertIn(f"ann_date={ANN_DATE}", partial["message"])
        self.assertIn("2 条", partial["message"])
        self.assertEqual(partitions[NEXT_ANN_DATE]["status"], "complete")

        recovered = HolderNumberClient({ANN_DATE: [
            valid, holding("000002.SZ", ANN_DATE), holding("000003.SZ", ANN_DATE),
        ]})
        self.assertEqual(self.ingest(recovered, end=NEXT_DAY)["status"], "complete")
        self.assertEqual(recovered.calls, [{"ann_date": ANN_DATE}])
        self.assertEqual(self.store.row_count("stk_holdernumber"), 4)

    def test_row_limit_is_based_on_raw_response(self):
        self.profile = self.profile | {"row_limit": 2}
        client = HolderNumberClient({ANN_DATE: [
            holding("000001.SZ", ANN_DATE), holding("000002.SZ", "00000000"),
        ]})

        self.assertEqual(self.ingest(client)["status"], "partial")
        partition, = self.store.list_partitions("stk_holdernumber")
        self.assertEqual((partition["status"], partition["source_count"], partition["row_count"]), ("partial", 2, 1))
        self.assertIn("单次行数上限 2", partition["message"])

    def test_missing_announcement_date_is_not_filled_with_statistics_cutoff(self):
        record = holding("000001.SZ", None) | {"end_date": ANN_DATE}
        month_only = holding("000002.SZ", "202612")
        self.assertEqual(self.ingest(HolderNumberClient({ANN_DATE: [record, month_only]}))["status"], "failed")
        self.assertEqual(self.store.row_count("stk_holdernumber"), 0)
        partition, = self.store.list_partitions("stk_holdernumber")
        self.assertEqual((partition["status"], partition["source_count"], partition["row_count"]), ("partial", 2, 0))

    def test_recovered_date_still_has_to_match_requested_day(self):
        record = holding("000001.SZ", f" {NEXT_ANN_DATE} ")
        self.assertEqual(self.ingest(HolderNumberClient({ANN_DATE: [record]}))["status"], "failed")
        self.assertEqual(self.store.row_count("stk_holdernumber"), 0)
        partition, = self.store.list_partitions("stk_holdernumber")
        self.assertEqual(partition["status"], "failed")
        self.assertIn("分片日期以外", partition["message"])
