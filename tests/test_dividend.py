import unittest
from decimal import Decimal

from financedb.catalog import load_profiles
from financedb.ingest import Partition, _partition_id, run_ingestion
from financedb.storage import Store


FIRST_DAY = "20261126"
SECOND_DAY = "20261127"
TODAY = "2026-12-04"
FIRST_CODE = "600848.SH"
SECOND_CODE = "000001.SZ"
OLD_KEY = ["ts_code", "end_date", "ann_date", "div_proc"]


def distribution(code=FIRST_CODE, *, day=SECOND_DAY, cash="0.50", pay_date="20261209"):
    return {"ts_code": code, "end_date": "20260930", "ann_date": day, "div_proc": "实施",
            "cash_div_tax": Decimal(cash), "pay_date": pay_date}


class DividendClient:
    def __init__(self, by_day, *, incomplete_code=None):
        self.by_day = by_day
        self.incomplete_code = incomplete_code
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        self.calls.append(params.copy())
        rows = self.by_day[params["ann_date"]]
        if code := params.get("ts_code"):
            rows = [row for row in rows if row["ts_code"] == code]
            if code == self.incomplete_code:
                rows = rows[:1]
        return rows[:profile["row_limit"]]


class DividendIngestionTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        profiles = load_profiles()
        self.profile = profiles["dividend"]
        self.directory = profiles["stock_basic"] | {"request": {"strategy": "snapshot"}}

    def collect(self, client, *, profile=None, start=SECOND_DAY, mode="history"):
        profiles = {"dividend": profile or self.profile, "stock_basic": self.directory}
        return run_ingestion(self.store, profiles, ["dividend"], client=client, mode=mode,
                             start=start, end=SECOND_DAY, today=TODAY)["datasets"][0]

    def seed_directory(self, *codes):
        self.store.initialize()
        params = {}
        checkpoint = _partition_id(self.directory, Partition(params), f"snapshot:{TODAY}")
        self.store.commit_partition(self.directory, checkpoint, params, [{"ts_code": code} for code in codes])

    def checkpoint(self, *, code=None):
        return next(item for item in self.store.list_partitions("dividend")
                    if item["params"].get("ann_date") == SECOND_DAY and item["params"].get("ts_code") == code)

    def test_distinct_distributions_are_queryable_and_only_old_failed_day_retries(self):
        rows = {
            FIRST_DAY: [distribution(day=FIRST_DAY)],
            SECOND_DAY: [distribution(), distribution(cash="0.5000"),
                         distribution(pay_date="20261210"), distribution(cash="0.55")],
        }
        legacy = self.profile | {"key": OLD_KEY}
        old = self.collect(DividendClient(rows), profile=legacy, start=FIRST_DAY)
        self.assertEqual((old["status"], old["completed"], old["failed"]), ("partial", 1, 1))
        failed = self.checkpoint()
        self.assertIn("业务键相同", failed["message"])

        client = DividendClient(rows)
        new = self.collect(client, start=FIRST_DAY)
        self.assertEqual((new["status"], new["completed"], new["skipped"]), ("complete", 1, 1))
        self.assertEqual(client.calls, [{"ann_date": SECOND_DAY}])
        complete = self.checkpoint()
        self.assertEqual(complete["partition_id"], failed["partition_id"])
        self.assertEqual((complete["status"], complete["source_count"], complete["row_count"]), ("complete", 4, 3))
        stored = self.store.query_rows(self.profile, code=FIRST_CODE, start=SECOND_DAY, end=SECOND_DAY)["rows"]
        self.assertCountEqual([(row["pay_date"], row["cash_div_tax"]) for row in stored],
                              [("20261209", "0.5"), ("20261210", "0.5"), ("20261209", "0.55")])

        incremental = DividendClient(rows)
        self.assertEqual(self.collect(incremental, mode="incremental")["status"], "complete")
        self.assertEqual(incremental.calls, [{"ann_date": SECOND_DAY}])
        self.assertEqual(self.store.row_count("dividend"), 4)

    def test_capped_day_checks_each_distinct_sample_row_in_code_splits(self):
        self.seed_directory(FIRST_CODE, SECOND_CODE)
        profile = self.profile | {"row_limit": 3}
        rows = {SECOND_DAY: [distribution(), distribution(pay_date="20261210"), distribution(SECOND_CODE)]}
        client = DividendClient(rows, incomplete_code=FIRST_CODE)
        report = self.collect(client, profile=profile)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(self.checkpoint(code=FIRST_CODE)["status"], "failed")
        self.assertIn("缺少上限响应中已出现的记录", report["message"])
        self.assertEqual(self.store.row_count("dividend"), 1)

        retry = DividendClient(rows)
        self.assertEqual(self.collect(retry, profile=profile)["status"], "complete")
        self.assertEqual(retry.calls, [{"ann_date": SECOND_DAY}, {"ann_date": SECOND_DAY, "ts_code": FIRST_CODE}])
        self.assertEqual(self.store.row_count("dividend"), 3)

    def test_original_required_fields_are_still_validated(self):
        for name in OLD_KEY:
            with self.subTest(field=name):
                client = DividendClient({SECOND_DAY: [distribution() | {name: None}]})
                report = self.collect(client)
                self.assertEqual(report["status"], "failed")
                self.assertIn(f"缺少有效字段 {name}", report["message"])
        self.assertEqual(self.store.row_count("dividend"), 0)
