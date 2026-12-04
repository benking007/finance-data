import unittest

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store, split_scope_message


DAY = "2026-09-30"
PERIOD = "20260930"
TODAY = "2026-12-04"


def business_row(code, item):
    return {"ts_code": code, "end_date": PERIOD, "bz_item": item,
            "bz_code": "P", "curr_type": "CNY", "bz_sales": "100"}


class MainBusinessClient:
    def __init__(self, rows, *, accepts_offset=False):
        self.rows = rows
        self.accepts_offset = accepts_offset
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        api_name = profile["api_name"]
        self.calls.append((api_name, params.copy()))
        if api_name == "stock_basic":
            return [{"ts_code": code} for code in ("000001.SZ", "600000.SH", "920163.BJ")]
        if api_name == "bse_mapping":
            return [{"o_code": "838163.BJ", "n_code": "920163.BJ"}]
        if params["type"] != "P":
            return []
        if api_name == "fina_mainbz":
            return [row for row in self.rows if row["ts_code"] == params["ts_code"]]
        if self.accepts_offset and "offset" in params:
            offset = params["offset"]
            return self.rows[offset:offset + params["limit"]]
        return self.rows[:profile["row_limit"]]

    def calls_for_business(self):
        return [(api, params) for api, params in self.calls if api.startswith("fina_mainbz")]


class MainBusinessIngestionTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        profiles = load_profiles()
        self.profile = profiles["fina_mainbz"] | {"row_limit": 4}
        self.profiles = {
            "fina_mainbz": self.profile,
            "stock_basic": profiles["stock_basic"] | {"request": {"strategy": "snapshot"}},
            "bse_mapping": profiles["bse_mapping"],
        }
        self.rows = [
            business_row("000001.SZ", "普通标的"),
            business_row("831474.BJ", "名录外样本"),
            business_row("600000.SH", "其他普通标的"),
            business_row("920163.BJ", "北交所新代码"),
            business_row("838163.BJ", "北交所旧代码"),
            business_row("831474.BJ", "单代码补采"),
            business_row("837291.BJ", "仅续页可见"),
        ]

    def collect(self, client, *, profile=None):
        profiles = self.profiles | {"fina_mainbz": profile or self.profile}
        result = run_ingestion(self.store, profiles, ["stock_basic", "fina_mainbz"], client=client,
                               mode="history", start=DAY, end=DAY, today=TODAY)
        return next(report for report in result["datasets"] if report["dataset_id"] == "fina_mainbz")

    def parent(self):
        return next(item for item in self.store.list_partitions("fina_mainbz")
                    if item["params"] == {"period": PERIOD, "type": "P"})

    def assert_stored(self, expected):
        rows = self.store.query_rows(self.profile, fields=["ts_code", "bz_item", "scope_type"])["rows"]
        self.assertCountEqual(rows, [
            {"ts_code": row["ts_code"], "bz_item": row["bz_item"], "scope_type": "P"} for row in expected
        ])

    def test_verified_pagination_repairs_failed_period_with_unseen_neeq_codes(self):
        legacy_options = {"verify_capped_pagination", "verify_explicit_capped_pagination",
                          "cap_code_supplement", "cap_code_supplement_field",
                          "cap_include_observed", "retain_capped_rows"}
        legacy_request = {key: value for key, value in self.profile["request"].items()
                          if key not in legacy_options}
        legacy = self.profile | {"request": legacy_request}
        client = MainBusinessClient(self.rows, accepts_offset=True)
        self.collect(client, profile=legacy)
        failed = self.parent()
        self.assertEqual(failed["status"], "failed")
        self.assertIn("名录外", failed["message"])
        self.assert_stored([])

        client.calls.clear()
        report = self.collect(client)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.parent()["partition_id"], failed["partition_id"])
        self.assertEqual(self.parent()["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assert_stored(self.rows)
        calls = client.calls_for_business()
        self.assertTrue(any("offset" in params for _, params in calls))
        self.assertFalse(any(api == "fina_mainbz" for api, _ in calls))

    def test_ignored_offset_recovers_old_and_observed_codes_without_certifying_period(self):
        client = MainBusinessClient(self.rows)
        report = self.collect(client)
        self.assertEqual(report["status"], "partial", report)
        self.assertEqual(self.parent()["status"], "partial")
        self.assertEqual(self.parent()["source_count"], 4)
        self.assertIn("831474.BJ", self.parent()["message"])
        self.assert_stored(self.rows[:-1])
        code_calls = [params["ts_code"] for api, params in client.calls_for_business() if api == "fina_mainbz"]
        self.assertCountEqual(code_calls, ["000001.SZ", "600000.SH", "920163.BJ", "838163.BJ", "831474.BJ"])

        client.calls.clear()
        self.assertEqual(self.collect(client)["status"], "partial")
        self.assertFalse(any(api == "fina_mainbz" for api, _ in client.calls_for_business()))
        self.assert_stored(self.rows[:-1])

    def test_ignored_offset_can_complete_when_supplemented_roster_covers_sample(self):
        rows = [row for row in self.rows if row["ts_code"] not in {"831474.BJ", "837291.BJ"}]
        rows.insert(-1, business_row("600000.SH", "名录内同一代码的另一条记录"))
        client = MainBusinessClient(rows)
        report = self.collect(client)
        self.assertEqual(report["status"], "complete", report)
        parent = self.parent()
        self.assertEqual(parent["message"], split_scope_message(self.profile, parent["params"]))
        self.assert_stored(rows)
        self.assertIn(("fina_mainbz", {"period": PERIOD, "type": "P", "ts_code": "838163.BJ"}),
                      client.calls_for_business())

        client.calls.clear()
        self.assertEqual(self.collect(client)["status"], "complete")
        self.assertEqual(client.calls_for_business(), [])


if __name__ == "__main__":
    unittest.main()
