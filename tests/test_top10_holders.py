import unittest

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import Store


DATASETS = ("top10_holders", "top10_floatholders")
CODE = "600000.SH"
DAY = "2026-09-30"
HOLDER = {"ts_code": CODE, "ann_date": "20261030", "end_date": "20260930", "holder_name": "同名股东"}


class HolderClient:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        self.calls.append((profile["api_name"], params))
        return self.rows


class Top10HolderTest(unittest.TestCase):
    def setUp(self):
        self.profiles = load_profiles()
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)

    def collect(self, profile, client, *, mode="history"):
        dataset = profile["id"]
        result = run_ingestion(self.store, {dataset: profile}, [dataset], client=client, mode=mode,
                               start=DAY, end=DAY, today="2026-12-04", codes=[CODE])
        return result["datasets"][0]

    def test_conflicting_holdings_repair_old_shard_without_discarding_rows(self):
        self.store.initialize()
        legacy_row = HOLDER | {"hold_amount": "7", "holder_type": "证券投资基金"}
        first = HOLDER | {"hold_amount": "20", "holder_type": "证券投资基金"}
        second = first | {"hold_amount": "10"}
        third = first | {"holder_type": "一般法人"}

        for dataset in DATASETS:
            with self.subTest(dataset=dataset):
                profile = self.profiles[dataset]
                request = {key: value for key, value in profile["request"].items() if key != "required_row_fields"}
                legacy = profile | {"key": list(HOLDER), "request": request}
                self.store.commit_partition(legacy, "existing", {}, [legacy_row])
                source = HolderClient([first, second, third, first])

                self.assertEqual(self.collect(legacy, source)["status"], "failed")
                failed = next(item for item in self.store.list_partitions(dataset) if item["status"] == "failed")
                self.assertIn("业务键相同", failed["message"])

                source.calls.clear()
                result = self.collect(profile, source)
                self.assertEqual(result["status"], "complete", result)
                self.assertEqual(source.calls, [(dataset, {"ts_code": CODE, "start_date": "20260930",
                                                          "end_date": "20260930"})])
                repaired = next(item for item in self.store.list_partitions(dataset)
                                if item["partition_id"] == failed["partition_id"])
                self.assertEqual((repaired["status"], repaired["source_count"], repaired["row_count"]),
                                 ("complete", 4, 3))
                expected = [legacy_row, first, second, third]
                rows = self.store.query_rows(profile, code=CODE, start=DAY, end=DAY)["rows"]
                self.assertCountEqual(rows, expected)

                # A following run can return the same content in a different order.
                source.rows = [third, second, first | {"hold_amount": "20.0"}, first]
                self.assertEqual(self.collect(profile, source, mode="incremental")["status"], "complete")
                self.assertEqual(self.store.query_rows(profile, code=CODE, start=DAY, end=DAY)["rows"], rows)

    def test_holder_name_remains_required(self):
        incomplete = {name: value for name, value in HOLDER.items() if name != "holder_name"}
        for dataset in DATASETS:
            with self.subTest(dataset=dataset):
                report = self.collect(self.profiles[dataset], HolderClient([incomplete]))
                self.assertEqual(report["status"], "failed")
                self.assertIn("holder_name", report["message"])
                self.assertEqual(self.store.row_count(dataset), 0)


if __name__ == "__main__":
    unittest.main()
