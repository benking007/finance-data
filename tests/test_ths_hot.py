import unittest

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store


DAY = "2025-06-28"
ETF = {"trade_date": "20250628", "market": "ETF", "is_new": "N"}
LATEST = ETF | {"is_new": "Y"}


def ranking(code, time, rank):
    return {"trade_date": ETF["trade_date"], "ts_code": code, "rank": rank, "rank_time": f"{DAY} {time}"}


class RankingsClient:
    def __init__(self, rows, *, offset_base=None, ignore_code=False):
        self.rows = rows
        self.offset_base = offset_base
        self.ignore_code = ignore_code
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        self.calls.append(params.copy())
        scope = {key: value for key, value in params.items() if key not in {"offset", "limit", "ts_code"}}
        if scope != ETF:
            return []
        code = params.get("ts_code")
        rows = [row for row in self.rows if not code or self.ignore_code or row["ts_code"] == code]
        position = params.get("offset", 0)
        start = max(0, position - self.offset_base) if self.offset_base is not None else 0
        return rows[start:start + params.get("limit", profile["row_limit"])]


class THSHotCapTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.profile = load_profiles()["ths_hot"] | {"row_limit": 4}
        self.rows = [ranking("510300.SH", "10:00:00", 1), ranking("510500.SH", "10:00:00", 2),
                     ranking("159915.SZ", "10:00:00", 3), ranking("159919.SZ", "10:00:00", 4),
                     ranking("510300.SH", "12:00:00", 2), ranking("159901.SZ", "12:00:00", 1)]

    def ingest(self, client, profile=None):
        return run_ingestion(self.store, {"ths_hot": profile or self.profile}, ["ths_hot"], client=client,
                             mode="history", start=DAY, end=DAY, today="2026-12-04")["datasets"][0]

    def history_checkpoint(self):
        return next(item for item in self.store.list_partitions("ths_hot") if item["params"] == ETF)

    def test_verified_offsets_finish_the_existing_checkpoint(self):
        before = self.profile | {"request": {key: value for key, value in self.profile["request"].items()
                                            if key not in {"verify_capped_pagination", "retain_capped_rows",
                                                           "cap_observed_dimensions"}}}
        self.assertEqual(self.ingest(RankingsClient(self.rows), before)["status"], "partial")
        old = self.history_checkpoint()
        self.assertEqual(old["status"], "failed")

        client = RankingsClient(self.rows, offset_base=1)
        self.assertEqual(self.ingest(client)["status"], "complete")
        new = self.history_checkpoint()
        self.assertEqual(new["partition_id"], old["partition_id"])
        self.assertEqual(new["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assertEqual(new["source_count"], len(self.rows))
        self.assertTrue(all(ETF.items() <= call.items() and "ts_code" not in call for call in client.calls))
        self.assertFalse(any(LATEST.items() <= call.items() for call in client.calls))
        self.assertEqual(self.store.row_count("ths_hot"), len(self.rows))

    def test_ignored_offsets_salvage_sample_and_documented_code_scopes(self):
        client = RankingsClient(self.rows)
        self.assertEqual(self.ingest(client)["status"], "partial")
        checkpoint = self.history_checkpoint()
        self.assertEqual((checkpoint["status"], checkpoint["source_count"]), ("partial", 4))
        self.assertIn("续页未通过验证", checkpoint["message"])
        self.assertIn("整日覆盖仍待核验", checkpoint["message"])
        self.assertEqual(self.store.row_count("ths_hot"), 5)
        self.assertEqual({call["ts_code"] for call in client.calls if "ts_code" in call},
                         {row["ts_code"] for row in self.rows[:4]})
        self.assertFalse(any({"start_date", "end_date", "rank_time"} & call.keys() for call in client.calls))
        saved = self.store.query_rows(self.profile, code="510300.SH")["rows"]
        self.assertEqual({row["rank"] for row in saved}, {1, 2})
        self.assertTrue(all(row["requested_market"] == "ETF" for row in saved))

    def test_ignored_code_selector_cannot_write_out_of_scope_rows(self):
        result = self.ingest(RankingsClient(self.rows, ignore_code=True))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(self.store.row_count("ths_hot"), self.profile["row_limit"])
        self.assertEqual(self.history_checkpoint()["status"], "partial")
