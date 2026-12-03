import unittest

from financedb.catalog import load_profiles
from financedb.ingest import Partition, _partition_id, plan_partitions, run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store


PREVIOUS, DAY, TODAY = "2026-05-14", "2026-05-15", "2026-12-03"
PREVIOUS_STAMP, STAMP = "20260514", "20260515"
CAP, BATCH = 5, 4
POSITIVES = ("159001.SZ", "159002.SZ", "510001.SH", "510002.SH", "510003.SH")
HIDDEN_FUND = "000009.OF"
LEGACY_EMPTY = "000003.OF"


def factor(code, day=STAMP):
    return {"ts_code": code, "trade_date": day, "adj_factor": "1.25"}


class FundAdjustmentClient:
    def __init__(self, *, supports_range_paging=False, truncate_codes=False):
        self.rows = [factor(code) for code in (*POSITIVES, HIDDEN_FUND)]
        self.supports_range_paging = supports_range_paging
        self.truncate_codes = truncate_codes
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        if profile["id"] != "fund_adj":
            raise AssertionError(f"unexpected upstream dataset {profile['id']}")
        self.calls.append(params.copy())
        day = params.get("trade_date") or params["start_date"]
        rows = [row for row in self.rows if row["trade_date"] == day]
        if "ts_code" in params:
            codes = params["ts_code"].split(",")
            if self.truncate_codes:
                codes = codes[:1]
            accepted = set(codes)
            return [row for row in rows if row["ts_code"] in accepted][:CAP]
        if self.supports_range_paging and "start_date" in params and "offset" in params:
            if params["end_date"] != STAMP:
                raise AssertionError(f"unexpected range {params}")
            offset = params["offset"]
            return rows[offset:offset + params["limit"]]
        return list(reversed(rows[:CAP]))

    def batch_codes(self):
        return [params["ts_code"].split(",") for params in self.calls if "ts_code" in params]


class FundAdjustmentBatchesTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        profiles = load_profiles()
        original = profiles["fund_adj"]
        self.profile = original | {
            "row_limit": CAP,
            "request": original["request"] | {"cap_code_batch_size": BATCH},
        }
        self.profiles = {"fund_adj": self.profile, "fund_basic": profiles["fund_basic"]}

    def roster(self):
        profile = self.profiles["fund_basic"]
        all_codes = [*POSITIVES, *(f"{code:06}.OF" for code in range(1, 13))]
        for segment in plan_partitions(self.store, profile, mode="history", today=TODAY):
            params = segment.params
            market = params["market"]
            rows = [
                {"ts_code": code, **params} for code in all_codes
                if params["status"] == "L" and (code.endswith(".OF") == (market == "O"))
            ]
            checkpoint = _partition_id(profile, segment, f"snapshot:{TODAY}")
            self.store.commit_partition(profile, checkpoint, params, rows,
                                        status="complete" if rows else "empty")
        return all_codes

    def collect(self, client, *, start=DAY):
        return run_ingestion(self.store, self.profiles, ["fund_adj"], client=client,
                             mode="history", start=start, end=DAY, today=TODAY)["datasets"][0]

    def checkpoint(self, day, **selectors):
        params = {"trade_date": day, **selectors}
        return next(row for row in self.store.list_partitions("fund_adj") if row["params"] == params)

    def test_batch_fallback_recovers_sparse_codes_and_reuses_existing_checkpoints(self):
        roster = self.roster()
        previous = {"trade_date": PREVIOUS_STAMP}
        previous_id = _partition_id(self.profile, Partition(previous), "history")
        self.store.commit_partition(self.profile, previous_id, previous, [factor(POSITIVES[0], PREVIOUS_STAMP)])
        old_single = {"trade_date": STAMP, "ts_code": LEGACY_EMPTY}
        single_id = _partition_id(self.profile, Partition(old_single, code=LEGACY_EMPTY), "history")
        self.store.commit_partition(self.profile, single_id, old_single, [], status="empty")
        current = {"trade_date": STAMP}
        current_id = _partition_id(self.profile, Partition(current), "history")
        self.store.record_failure(self.profile, current_id, current, "old capped day")

        client = FundAdjustmentClient()
        result = self.collect(client, start=PREVIOUS)

        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(self.checkpoint(PREVIOUS_STAMP)["partition_id"], previous_id)
        self.assertEqual(self.checkpoint(STAMP, ts_code=LEGACY_EMPTY)["partition_id"], single_id)
        checkpoint = self.checkpoint(STAMP)
        self.assertEqual((checkpoint["partition_id"], checkpoint["status"]), (current_id, "complete"))
        self.assertEqual(self.store.row_count("fund_adj"), 1 + len(client.rows))
        self.assertEqual(result["rows"], len(client.rows), result)
        self.assertEqual(self.store.query_rows(self.profile, code=HIDDEN_FUND)["rows"], [factor(HIDDEN_FUND)])
        batches = client.batch_codes()
        self.assertGreater(len(batches), 1)
        self.assertLess(len(batches), len(roster) - 1)
        for batch in batches:
            self.assertTrue(2 <= len(batch) <= BATCH, batch)
            self.assertIn(batch[0], POSITIVES)
            self.assertIn(batch[-1], POSITIVES)
            self.assertNotEqual(batch[0], batch[-1])
        self.assertEqual({code for batch in batches for code in batch}, set(roster) - {LEGACY_EMPTY})
        self.assertTrue(all(params.get("trade_date", params.get("start_date")) == STAMP for params in client.calls))

        client.calls.clear()
        self.assertEqual(self.collect(client, start=PREVIOUS)["skipped"], 2)
        self.assertEqual(client.calls, [])

    def test_untrusted_multi_code_responses_keep_sample_and_do_not_certify_day(self):
        self.roster()
        client = FundAdjustmentClient(truncate_codes=True)
        result = self.collect(client)

        self.assertEqual(result["status"], "partial", result)
        self.assertEqual(self.checkpoint(STAMP)["status"], "partial")
        stored = self.store.query_rows(self.profile)["rows"]
        self.assertEqual({row["ts_code"] for row in stored}, set(POSITIVES))
        batch, = client.batch_codes()
        self.assertTrue(2 <= len(batch) <= BATCH, batch)

    def test_verified_same_day_range_pagination_avoids_code_batches(self):
        client = FundAdjustmentClient(supports_range_paging=True)
        result = self.collect(client)

        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(self.checkpoint(STAMP)["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assertEqual(self.store.row_count("fund_adj"), len(client.rows))
        self.assertIn({"start_date": STAMP, "end_date": STAMP, "offset": 0, "limit": 2}, client.calls)
        self.assertFalse(client.batch_codes())
