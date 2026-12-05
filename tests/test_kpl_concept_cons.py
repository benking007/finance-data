from contextlib import closing
from threading import Event
import unittest

from financedb.catalog import load_profiles
from financedb.ingest import Partition, _partition_id, run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store, split_scope_message


DATASET = "kpl_concept_cons"
DAY = "2026-11-02"
STAMP = "20261102"
NEXT_DAY = "2026-11-03"
NEXT_STAMP = "20261103"
ACTIVE = "000001.SZ"
RETIRED_CURRENT = "000016.SZ"
RETIRED_HISTORY = "300114.SZ"
OLD_BEIJING = "839167.BJ"
NEW_BEIJING = "920167.BJ"
UNKNOWN = "834999.BJ"


def constituent(code, topic="000111.KP", stamp=STAMP):
    return {"ts_code": topic, "con_code": code, "trade_date": stamp}


class ConceptClient:
    def __init__(self, rows, *, offsets=False, on_code=None, individual_rows=None):
        self.rows = rows
        self.offsets = offsets
        self.on_code = on_code
        self.individual_rows = rows if individual_rows is None else individual_rows
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        dataset = profile["id"]
        self.calls.append((dataset, params.copy()))
        if dataset == "stock_basic":
            stocks = {
                ("SZSE", "L"): [ACTIVE],
                ("SZSE", "D"): [RETIRED_CURRENT],
                ("BSE", "L"): [NEW_BEIJING],
            }
            return [{"ts_code": code} for code in stocks.get((params["exchange"], params["list_status"]), ())]
        if dataset == "stock_basic_history":
            return [{"ts_code": code, "trade_date": params["trade_date"]} for code in (ACTIVE, NEW_BEIJING)]
        if dataset == "bse_mapping":
            return [{"o_code": OLD_BEIJING, "n_code": NEW_BEIJING}]
        stamp = params["trade_date"]
        if "con_code" in params:
            if self.on_code:
                self.on_code()
            return [row for row in self.individual_rows
                    if row["trade_date"] == stamp and row["con_code"] == params["con_code"]]
        rows = [row for row in self.rows if row["trade_date"] == stamp]
        if self.offsets and "offset" in params:
            offset = params["offset"]
            return rows[offset:offset + params["limit"]]
        return rows[:profile["row_limit"]]

    def concept_calls(self):
        return [params for dataset, params in self.calls if dataset == DATASET]


class KplConceptScopeTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        profiles = load_profiles()
        self.profiles = {key: profiles[key] for key in (DATASET, "stock_basic", "stock_basic_history", "bse_mapping")}
        self.profile = self.profiles[DATASET] | {"row_limit": 3}
        request = self.profile["request"]
        legacy_fields = ("strategy", "date_param", "code_param", "cap_split", "date_cap_code_source",
                         "trading_days", "exchange")
        self.legacy = self.profile | {"request": {field: request[field] for field in legacy_fields}}
        self.seed_retired_history()
        self.rows = [
            constituent(ACTIVE),
            constituent(RETIRED_HISTORY),
            constituent(OLD_BEIJING),
            constituent(NEW_BEIJING),
            constituent(RETIRED_CURRENT),
            constituent(RETIRED_HISTORY, "000229.KP"),
        ]

    def seed_retired_history(self):
        self.store.commit_partition(self.profiles["stock_basic_history"], "older-stock-history",
                                    {"trade_date": "20250214"}, [{"ts_code": RETIRED_HISTORY, "trade_date": "20250214"}])

    def collect(self, client, *, legacy=False, end=DAY, cancelled=None):
        profile = self.legacy if legacy else self.profile
        result = run_ingestion(self.store, self.profiles | {DATASET: profile}, [DATASET], client=client,
                               mode="history", start=DAY, end=end, today="2026-12-05", cancelled=cancelled)
        return next(report for report in result["datasets"] if report["dataset_id"] == DATASET)

    def parent(self, stamp=STAMP):
        return next(checkpoint for checkpoint in self.store.list_partitions(DATASET)
                    if checkpoint["params"] == {"trade_date": stamp})

    def stored(self):
        return self.store.query_rows(self.profile, fields=["ts_code", "con_code", "trade_date"])["rows"]

    def test_retries_failed_date_with_delisted_securities_and_original_beijing_aliases(self):
        client = ConceptClient(self.rows)
        self.assertEqual(self.collect(client, legacy=True)["status"], "failed")
        failed = self.parent()
        self.assertEqual(failed["status"], "failed")
        self.assertIn(RETIRED_HISTORY, failed["message"])
        self.assertIn(OLD_BEIJING, failed["message"])
        self.assertEqual(self.stored(), [])

        client.calls.clear()
        report = self.collect(client)
        self.assertEqual(report["status"], "complete", report)
        repaired = self.parent()
        self.assertEqual(repaired["partition_id"], failed["partition_id"])
        self.assertEqual(repaired["message"], split_scope_message(self.profile, repaired["params"]))
        self.assertCountEqual(self.stored(), self.rows)
        self.assertCountEqual([params["con_code"] for params in client.concept_calls() if "con_code" in params],
                              [ACTIVE, RETIRED_CURRENT, RETIRED_HISTORY, OLD_BEIJING, NEW_BEIJING])

    def test_revalidates_synthetic_parents_and_reuses_verified_children_and_normal_dates(self):
        next_row = constituent(ACTIVE, stamp=NEXT_STAMP)
        rows = [constituent(ACTIVE), constituent(NEW_BEIJING), constituent(ACTIVE, "000229.KP"),
                constituent(RETIRED_HISTORY), constituent(OLD_BEIJING), constituent(RETIRED_CURRENT), next_row]
        client = ConceptClient(rows)
        report = self.collect(client, legacy=True, end=NEXT_DAY)
        self.assertEqual(report["status"], "complete", report)
        legacy_parent, uncapped = self.parent(), self.parent(NEXT_STAMP)
        self.assertEqual(legacy_parent["source_count"], 0)
        self.assertEqual(uncapped["source_count"], 1)
        self.assertCountEqual(self.stored(), [*rows[:3], next_row])

        client.calls.clear()
        report = self.collect(client, end=NEXT_DAY)
        self.assertEqual(report["status"], "complete", report)
        parent = self.parent()
        self.assertEqual(parent["partition_id"], legacy_parent["partition_id"])
        self.assertEqual(parent["message"], split_scope_message(self.profile, parent["params"]))
        self.assertEqual(self.parent(NEXT_STAMP), uncapped)
        requested = client.concept_calls()
        self.assertTrue(all(params["trade_date"] == STAMP for params in requested))
        self.assertCountEqual([params["con_code"] for params in requested if "con_code" in params],
                              [RETIRED_CURRENT, RETIRED_HISTORY, OLD_BEIJING])
        self.assertCountEqual(self.stored(), rows)

        client.calls.clear()
        self.assertEqual(self.collect(client, end=NEXT_DAY)["status"], "complete")
        self.assertEqual(client.concept_calls(), [])

    def test_unmapped_code_is_retained_and_recovers_its_children_but_leaves_date_partial(self):
        rows = [constituent(UNKNOWN), *self.rows, constituent(UNKNOWN, "000229.KP")]
        client = ConceptClient(rows)
        report = self.collect(client)
        self.assertEqual(report["status"], "partial", report)
        checkpoint = self.parent()
        self.assertEqual(checkpoint["status"], "partial")
        self.assertEqual(checkpoint["source_count"], self.profile["row_limit"])
        self.assertIn(UNKNOWN, checkpoint["message"])
        self.assertIn({"trade_date": STAMP, "con_code": UNKNOWN}, client.concept_calls())
        self.assertCountEqual(self.stored(), rows)

        client.calls.clear()
        client.offsets = True
        self.assertEqual(self.collect(client)["status"], "complete")
        verified = self.parent()
        self.assertEqual(verified["partition_id"], checkpoint["partition_id"])
        self.assertEqual(verified["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assertFalse(any("con_code" in params for params in client.concept_calls()))
        self.assertCountEqual(self.stored(), rows)

    def test_missing_witness_keeps_source_sample_without_certifying_the_date(self):
        client = ConceptClient(self.rows, individual_rows=[self.rows[0], *self.rows[2:]])
        report = self.collect(client)
        self.assertEqual(report["status"], "partial", report)
        self.assertEqual(self.parent()["status"], "partial")
        checkpoint = next(item for item in self.store.list_partitions(DATASET)
                          if item["params"].get("con_code") == RETIRED_HISTORY)
        self.assertEqual(checkpoint["status"], "failed")
        self.assertIn("子分片缺少", checkpoint["message"])
        self.assertCountEqual(self.stored(), self.rows[:-1])

    def test_new_parent_witness_cannot_satisfy_an_existing_child_checkpoint(self):
        def save_child(code, rows):
            params = {"trade_date": STAMP, "con_code": code}
            partition_id = _partition_id(self.profile, Partition(params), "history")
            self.store.commit_partition(self.profile, partition_id, params, rows, status="complete" if rows else "empty")

        for previous_rows in ([], [self.rows[-1]]):
            with self.subTest(previous_rows=previous_rows), closing(Store("sqlite://")) as store:
                self.store = store
                self.store.initialize()
                self.seed_retired_history()
                save_child(ACTIVE, [self.rows[0]])
                save_child(RETIRED_HISTORY, previous_rows)
                client = ConceptClient(self.rows, individual_rows=[self.rows[0], *self.rows[2:]])

                report = self.collect(client)

                self.assertEqual(report["status"], "partial", report)
                self.assertEqual(self.parent()["status"], "partial")
                self.assertIn(self.rows[1], self.stored())
                queried_codes = [params["con_code"] for params in client.concept_calls() if "con_code" in params]
                self.assertIn(RETIRED_HISTORY, queried_codes)
                self.assertNotIn(ACTIVE, queried_codes)

    def test_capped_sample_exists_after_cancelling_first_code_request(self):
        stop = Event()
        client = ConceptClient(self.rows, on_code=stop.set)
        report = self.collect(client, cancelled=stop.is_set)
        self.assertEqual(report["status"], "cancelled", report)
        self.assertEqual(self.parent()["status"], "partial")
        self.assertCountEqual(self.stored(), self.rows[:self.profile["row_limit"]])


if __name__ == "__main__":
    unittest.main()
