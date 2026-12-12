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
    def __init__(self, rows, *, offset_base=None, ignore_code=False):
        self.rows = rows
        self.offset_base = offset_base
        self.ignore_code = ignore_code
        self.calls = []

    def ordered(self, params, limit):
        return self.rows

    def query(self, profile, params, *, cancelled=None):
        self.calls.append(params.copy())
        scope = {key: value for key, value in params.items() if key not in {"offset", "limit", "ts_code"}}
        if scope != HISTORY:
            return []
        limit = params.get("limit", profile["row_limit"])
        code = params.get("ts_code")
        rows = [row for row in self.ordered(params, limit)
                if not code or self.ignore_code or row["ts_code"] == code]
        position = params.get("offset", 0)
        start = max(0, position - self.offset_base) if self.offset_base is not None else 0
        return rows[start:start + limit]


class TiedRankClient(RankingsClient):
    """Sorts by rank only; tied rows come back in a different order for short limits."""

    def ordered(self, params, limit):
        by_time = sorted(self.rows, key=lambda row: row["rank_time"], reverse=limit <= 2)
        return sorted(by_time, key=lambda row: row["rank"])


class DCHotCapTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.profile = load_profiles()["dc_hot"] | {"row_limit": 4}
        self.rows = [ranking("AAPL", "10:00:00", 1), ranking("MSFT", "10:00:00", 2),
                     ranking("AAPL", "12:00:00", 2), ranking("NVDA", "12:00:00", 1),
                     ranking("AAPL", "14:00:00", 3), ranking("TSLA", "14:00:00", 1),
                     ranking("NVDA", "14:00:00", 2)]

    def without(self, *names):
        return self.profile | {"request": {key: value for key, value in self.profile["request"].items()
                                           if key not in names}}

    def ingest(self, client, profile=None):
        return run_ingestion(self.store, {"dc_hot": profile or self.profile}, ["dc_hot"], client=client,
                             mode="history", start=DAY, end=DAY, today="2026-12-01")["datasets"][0]

    def history_checkpoint(self):
        return next(item for item in self.store.list_partitions("dc_hot") if item["params"] == HISTORY)

    def test_verified_pages_recover_old_failed_scope_and_leave_latest_checkpoint_intact(self):
        previous_profile = self.without("verify_capped_pagination", "retain_capped_rows", "cap_observed_dimensions")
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
        self.assertFalse(any("ts_code" in call for call in client.calls))
        rows = self.store.query_rows(self.profile, code="AAPL")["rows"]
        self.assertEqual({(row["rank_time"], row["rank"]) for row in rows},
                         {(row["rank_time"], row["rank"]) for row in self.rows if row["ts_code"] == "AAPL"})
        retry = RankingsClient(self.rows, offset_base=1)
        self.assertEqual(self.ingest(retry)["status"], "complete")
        self.assertFalse(retry.calls)

    def test_short_head_probe_misses_limit_dependent_tie_order(self):
        # 20261205 in production: a two-row probe and the 2000-row page disagree on tied ranks.
        legacy = self.without("capped_pagination_full_page_probe", "cap_observed_dimensions")
        self.assertEqual(self.ingest(TiedRankClient(self.rows, offset_base=0), legacy)["status"], "partial")
        checkpoint = self.history_checkpoint()
        self.assertIn(f"续页未通过验证 · {HISTORY['trade_date']}（首批 4 行，分页首批没有复现已核验的起始记录）",
                      checkpoint["message"])

        client = TiedRankClient(self.rows, offset_base=0)
        self.assertEqual(self.ingest(client)["status"], "complete")
        recovered = self.history_checkpoint()
        self.assertEqual((recovered["partition_id"], recovered["status"], recovered["message"]),
                         (checkpoint["partition_id"], "complete", PAGINATION_VERIFIED_MESSAGE))
        self.assertEqual(recovered["source_count"], len(self.rows))
        self.assertEqual(self.store.row_count("dc_hot"), len(self.rows))
        self.assertTrue(all(call.get("limit", 4) == 4 for call in client.calls))
        self.assertFalse(any("ts_code" in call for call in client.calls))

    def test_unverifiable_paging_recovers_sampled_codes_and_stays_partial(self):
        client = RankingsClient(self.rows)
        result = self.ingest(client)
        self.assertEqual(result["status"], "partial")
        checkpoint = self.history_checkpoint()
        self.assertEqual((checkpoint["status"], checkpoint["source_count"]), ("partial", 4))
        self.assertIn("续页未通过验证", checkpoint["message"])
        self.assertIn("触顶样本只能确认已出现的 ts_code 范围", checkpoint["message"])
        self.assertIn("整日覆盖仍待核验", checkpoint["message"])
        self.assertTrue(any("offset" in call for call in client.calls))
        self.assertEqual({call["ts_code"] for call in client.calls if "ts_code" in call},
                         {row["ts_code"] for row in self.rows[:4]})
        self.assertFalse(any({"start_date", "end_date", "rank_time"} & call.keys() for call in client.calls))
        # NVDA 14:00 and AAPL 14:00 come back through the per-code requests; TSLA never appeared in the sample.
        self.assertEqual(self.store.row_count("dc_hot"), len(self.rows) - 1)
        saved = self.store.query_rows(self.profile, code="AAPL")["rows"]
        self.assertEqual({row["rank"] for row in saved}, {1, 2, 3})
        self.assertTrue(all((row["requested_market"], row["requested_hot_type"]) == ("美股市场", "人气榜")
                            for row in saved))

    def test_ignored_code_selector_cannot_write_out_of_scope_rows(self):
        self.assertEqual(self.ingest(RankingsClient(self.rows, ignore_code=True))["status"], "partial")
        self.assertEqual(self.store.row_count("dc_hot"), self.profile["row_limit"])
        self.assertEqual(self.history_checkpoint()["status"], "partial")

    def test_offsets_over_only_the_capped_sample_cannot_certify_coverage(self):
        client = RankingsClient(self.rows[:4], offset_base=0)
        self.assertEqual(self.ingest(client)["status"], "partial")
        checkpoint = self.history_checkpoint()
        self.assertEqual(checkpoint["status"], "partial")
        self.assertIn("分页未返回触顶样本以外的记录", checkpoint["message"])

    def test_cross_date_paging_cannot_write_out_of_scope_rows(self):
        supplied = self.rows[:4] + [self.rows[4] | {"trade_date": "20260818"}, *self.rows[5:]]
        self.assertEqual(self.ingest(RankingsClient(supplied, offset_base=0))["status"], "partial")
        self.assertIn("分片日期以外", self.history_checkpoint()["message"])
        rows = [row for code in ("AAPL", "MSFT", "NVDA", "TSLA")
                for row in self.store.query_rows(self.profile, code=code)["rows"]]
        self.assertEqual({row["trade_date"] for row in rows}, {HISTORY["trade_date"]})
        self.assertNotIn((DAY + " 14:00:00", 3), {(row["rank_time"], row["rank"]) for row in rows
                                                 if row["ts_code"] == "AAPL"})
