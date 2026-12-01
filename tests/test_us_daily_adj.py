import json
import unittest

from sqlalchemy import select

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store, revisions


DAY = "20261125"
PREVIOUS = "20261124"


def quote(code, exchange="NAS", day=DAY):
    return {"ts_code": code, "trade_date": day, "exchange": exchange, "close": "12.5", "adj_factor": "1"}


class AdjustedDailyClient:
    def __init__(self, rows, *, supports_paging=False):
        self.rows = rows
        self.supports_paging = supports_paging
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        self.calls.append(dict(params))
        day = params.get("trade_date") or params["start_date"]
        rows = [record for record in self.rows if record["trade_date"] == day and record["exchange"] == params["exchange"]]
        if self.supports_paging and "offset" in params:
            offset = params["offset"]
            return rows[offset:offset + params["limit"]]
        return list(reversed(rows[-profile["row_limit"]:]))


class AdjustedDailyTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.profile = load_profiles()["us_daily_adj"] | {"row_limit": 4}

    def ingest(self, client, *, start=DAY, profile=None):
        result = run_ingestion(self.store, {"us_daily_adj": profile or self.profile}, ["us_daily_adj"], client=client,
                               mode="history", start=start, end=DAY, today="20261129")
        return result["datasets"][0]

    def nas_checkpoint(self):
        return next(item for item in self.store.list_partitions("us_daily_adj")
                    if item["params"] == {"trade_date": DAY, "exchange": "NAS"})

    def archived_variants(self):
        with self.store.engine.connect() as connection:
            payloads = connection.scalars(select(revisions.c.payload).where(revisions.c.dataset_id == "us_daily_adj"))
            return [{key: value for key, value in json.loads(payload).items() if value is not None}
                    for payload in payloads]

    def test_preserves_distinct_exchanges_and_retries_only_legacy_failed_shard(self):
        first = quote("TEST")
        variant = first | {"adj_factor": "1.25", "open": "12.4"}
        other_exchange = quote("TEST", "NYS")
        prior = quote("PREVIOUS", day=PREVIOUS)
        client = AdjustedDailyClient([first, variant, other_exchange, prior])
        legacy = self.profile | {"retain_conflicting_rows": False}

        failed = self.ingest(client, start=PREVIOUS, profile=legacy)
        self.assertEqual(failed["status"], "partial", failed)
        original = self.nas_checkpoint()
        self.assertEqual(original["status"], "failed")
        self.assertIn("业务键相同", original["message"])

        client.calls.clear()
        retried = self.ingest(client, start=PREVIOUS)
        self.assertEqual(retried["status"], "complete", retried)
        self.assertEqual(client.calls, [{"trade_date": DAY, "exchange": "NAS"}])
        checkpoint = self.nas_checkpoint()
        self.assertEqual(checkpoint["partition_id"], original["partition_id"])
        self.assertEqual((checkpoint["status"], checkpoint["source_count"], checkpoint["row_count"]), ("complete", 2, 1))
        self.assertCountEqual(self.store.query_rows(self.profile, code="TEST")["rows"], [variant, other_exchange])
        self.assertCountEqual(self.archived_variants(), [first, variant])

    def test_capped_pagination_verifies_exact_repeats_and_archives_distinct_variants(self):
        first = quote("TEST")
        variant = first | {"adj_factor": "1.25", "open": "12.4"}
        rows = [quote("A"), first, quote("B"), quote("C"), quote("D"), first, quote("E"), variant]
        client = AdjustedDailyClient(rows, supports_paging=True)

        result = self.ingest(client)
        self.assertEqual(result["status"], "complete", result)
        checkpoint = self.nas_checkpoint()
        self.assertEqual(checkpoint["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assertEqual((checkpoint["source_count"], checkpoint["row_count"]), (8, 6))
        self.assertIn({"trade_date": DAY, "exchange": "NAS", "offset": 8, "limit": 4}, client.calls)
        self.assertEqual(client.calls.count({"trade_date": DAY, "exchange": "NAS", "offset": 0, "limit": 4}), 2)
        self.assertEqual(self.store.query_rows(self.profile, code="TEST")["rows"], [variant])
        self.assertCountEqual(self.archived_variants(), [first, variant])

    def test_unverified_capped_sample_remains_partial_and_keeps_conflicts(self):
        first = quote("TEST")
        variant = first | {"adj_factor": "1.25", "open": "12.4"}
        client = AdjustedDailyClient([quote("UNOBSERVED"), quote("A"), first, quote("B"), variant])

        result = self.ingest(client)
        self.assertEqual(result["status"], "partial", result)
        checkpoint = self.nas_checkpoint()
        self.assertEqual((checkpoint["status"], checkpoint["source_count"], checkpoint["row_count"]), ("partial", 4, 3))
        self.assertIn("续页未通过验证", checkpoint["message"])
        self.assertEqual(self.store.query_rows(self.profile, code="TEST")["rows"], [variant])
        self.assertCountEqual(self.archived_variants(), [first, variant])
