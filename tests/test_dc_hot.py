import unittest

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store


DAY = "2026-08-17"
HISTORY = {"market": "美股市场", "hot_type": "人气榜", "is_new": "N", "trade_date": "20260817"}
LATEST = HISTORY | {"is_new": "Y"}


def ranking(code, time, rank):
    return {"trade_date": HISTORY["trade_date"], "ts_code": code, "rank": rank, "rank_time": f"{DAY} {time}"}


class RankingsClient:
    def __init__(self, rows, *, offset_base=None):
        self.rows = rows
        self.offset_base = offset_base
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        self.calls.append(params.copy())
        scope = {key: value for key, value in params.items() if key not in {"offset", "limit"}}
        if scope != HISTORY:
            return []
        position = params.get("offset", 0)
        start = max(0, position - self.offset_base) if self.offset_base is not None else 0
        return self.rows[start:start + params.get("limit", profile["row_limit"])]


class DCHotCapTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.profile = load_profiles()["dc_hot"] | {"row_limit": 4}
        self.rows = [ranking("AAPL", "10:00:00", 1), ranking("MSFT", "10:00:00", 2),
                     ranking("AAPL", "12:00:00", 2), ranking("NVDA", "12:00:00", 1),
                     ranking("AAPL", "14:00:00", 3), ranking("TSLA", "14:00:00", 1),
                     ranking("NVDA", "14:00:00", 2)]

    def ingest(self, client, profile=None):
        return run_ingestion(self.store, {"dc_hot": profile or self.profile}, ["dc_hot"], client=client,
                             mode="history", start=DAY, end=DAY, today="2026-12-01")["datasets"][0]

    def history_checkpoint(self):
        return next(item for item in self.store.list_partitions("dc_hot") if item["params"] == HISTORY)

    def test_verified_pages_recover_old_failed_scope_and_leave_latest_checkpoint_intact(self):
        previous_profile = self.profile | {"request": {key: value for key, value in self.profile["request"].items()
                                                       if key not in {"verify_capped_pagination", "retain_capped_rows"}}}
        self.assertEqual(self.ingest(RankingsClient(self.rows), previous_profile)["status"], "partial")
        checkpoint = self.history_checkpoint()
        self.assertEqual(checkpoint["status"], "failed")

        client = RankingsClient(self.rows, offset_base=1)
        self.assertEqual(self.ingest(client)["status"], "complete")
        recovered = self.history_checkpoint()
        self.assertEqual((recovered["partition_id"], recovered["message"], recovered["source_count"]),
                         (checkpoint["partition_id"], PAGINATION_VERIFIED_MESSAGE, len(self.rows)))
        self.assertTrue(client.calls)
        self.assertTrue(all(HISTORY.items() <= call.items() for call in client.calls))
        self.assertFalse(any(LATEST.items() <= call.items() for call in client.calls))
        rows = self.store.query_rows(self.profile, code="AAPL")["rows"]
        self.assertEqual({(row["rank_time"], row["rank"]) for row in rows},
                         {(row["rank_time"], row["rank"]) for row in self.rows if row["ts_code"] == "AAPL"})
        retry = RankingsClient(self.rows, offset_base=1)
        self.assertEqual(self.ingest(retry)["status"], "complete")
        self.assertFalse(retry.calls)

    def test_ignored_paging_keeps_sample_and_does_not_try_unsupported_selectors(self):
        client = RankingsClient(self.rows)
        result = self.ingest(client)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(self.store.row_count("dc_hot"), self.profile["row_limit"])
        checkpoint = self.history_checkpoint()
        self.assertEqual((checkpoint["status"], checkpoint["source_count"]), ("partial", 4))
        self.assertIn("续页未通过验证", checkpoint["message"])
        self.assertIn("整日覆盖仍待核验", checkpoint["message"])
        self.assertTrue(any("offset" in call for call in client.calls))
        self.assertFalse(any({"start_date", "end_date", "rank_time", "ts_code"} & call.keys() for call in client.calls))

    def test_offsets_over_only_the_capped_sample_cannot_certify_coverage(self):
        client = RankingsClient(self.rows[:4], offset_base=0)
        self.assertEqual(self.ingest(client)["status"], "partial")
        checkpoint = self.history_checkpoint()
        self.assertEqual(checkpoint["status"], "partial")
        self.assertIn("分页未返回触顶样本以外的记录", checkpoint["message"])

    def test_cross_date_paging_cannot_write_out_of_scope_rows(self):
        supplied = self.rows[:4] + [self.rows[4] | {"trade_date": "20260818"}, *self.rows[5:]]
        self.assertEqual(self.ingest(RankingsClient(supplied, offset_base=0))["status"], "partial")
        self.assertEqual(self.store.row_count("dc_hot"), self.profile["row_limit"])
        self.assertIn("分片日期以外", self.history_checkpoint()["message"])
