import unittest

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store


DAY = "20261127"
BOARD = "880866.TDX"


class BoardClient:
    def __init__(self):
        self.rows = [{"ts_code": BOARD, "trade_date": DAY, "con_code": f"{code:06}.SZ"}
                     for code in range(1, 6)]
        self.accepts_range_offset = False
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        dataset_id = profile["id"]
        if dataset_id == "tdx_index":
            if params["idx_type"] == "概念板块":
                return [{"ts_code": BOARD, "trade_date": DAY, "idx_type": "概念板块"}]
            return []
        if dataset_id != "tdx_member":
            raise AssertionError(dataset_id)
        self.calls.append(params.copy())
        if (self.accepts_range_offset and "offset" in params
                and params.get("start_date") == params.get("end_date") == DAY):
            offset = params["offset"]
            return self.rows[offset:offset + params["limit"]]
        return self.rows[:profile["row_limit"]]


class TdxMemberTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        profiles = load_profiles()
        self.profile = profiles["tdx_member"] | {"row_limit": 3}
        self.profiles = {"tdx_index": profiles["tdx_index"], "tdx_member": self.profile}
        self.client = BoardClient()

    def collect(self):
        result = run_ingestion(self.store, self.profiles, ["tdx_member"], client=self.client,
                               mode="history", start=DAY, end=DAY)
        return next(report for report in result["datasets"] if report["dataset_id"] == "tdx_member")

    def checkpoint(self):
        checkpoint, = self.store.list_partitions("tdx_member")
        self.assertEqual(checkpoint["params"], {"trade_date": DAY, "ts_code": BOARD})
        return checkpoint

    def stored_codes(self):
        return [row["con_code"] for row in self.store.query_rows(self.profile, fields=["con_code"])["rows"]]

    def test_capped_board_accepts_verified_same_date_range_pagination(self):
        self.client.accepts_range_offset = True

        self.assertEqual(self.collect()["status"], "complete")
        partition = self.checkpoint()
        self.assertEqual(partition["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assertEqual(partition["source_count"], 5)
        self.assertCountEqual(self.stored_codes(), [row["con_code"] for row in self.client.rows])
        self.assertIn({"ts_code": BOARD, "start_date": DAY, "end_date": DAY, "offset": 5, "limit": 3},
                      self.client.calls)

    def test_ignored_offsets_save_partial_board_and_allow_retry(self):
        self.assertEqual(self.collect()["status"], "partial")
        partial = self.checkpoint()
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["source_count"], 3)
        self.assertIn("续页未通过验证", partial["message"])
        self.assertCountEqual(self.stored_codes(), [row["con_code"] for row in self.client.rows[:3]])

        self.client.accepts_range_offset = True
        self.assertEqual(self.collect()["status"], "complete")
        self.assertEqual(self.checkpoint()["partition_id"], partial["partition_id"])
        self.assertCountEqual(self.stored_codes(), [row["con_code"] for row in self.client.rows])
