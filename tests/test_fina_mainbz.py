import unittest

from financedb.catalog import load_profiles
from financedb.ingest import RequestError, run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store, split_scope_message


DAY = "2026-09-30"
PERIOD = "20260930"
TODAY = "2026-12-04"


def business_row(code, item):
    return {"ts_code": code, "end_date": PERIOD, "bz_item": item,
            "bz_code": "P", "curr_type": "CNY", "bz_sales": "100"}


class MainBusinessClient:
    def __init__(self, rows, *, accepts_offset=False, range_offset_only=False, sample_size=None, individual_rows=None):
        self.rows = rows
        self.individual_rows = rows if individual_rows is None else individual_rows
        self.accepts_offset = accepts_offset
        self.range_offset_only = range_offset_only
        self.sample_size = sample_size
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
            return [row for row in self.individual_rows if row["ts_code"] == params["ts_code"]]
        if self.accepts_offset and "offset" in params:
            if self.range_offset_only:
                if "period" in params:
                    raise RequestError("报告期参数不支持分页", status="failed", stop_dataset=True)
                if params.get("start_date") != PERIOD or params.get("end_date") != PERIOD:
                    raise AssertionError(f"日期范围必须对应原报告期，收到 {params}")
            offset = params["offset"]
            return self.rows[offset:offset + params["limit"]]
        return self.rows[:self.sample_size or profile["row_limit"]]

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

    def collect(self, client, *, profile=None, day=DAY):
        profiles = self.profiles | {"fina_mainbz": profile or self.profile}
        result = run_ingestion(self.store, profiles, ["stock_basic", "fina_mainbz"], client=client,
                               mode="history", start=day, end=day, today=TODAY)
        return next(report for report in result["datasets"] if report["dataset_id"] == "fina_mainbz")

    def parent(self, period=PERIOD):
        return next(item for item in self.store.list_partitions("fina_mainbz")
                    if item["params"] == {"period": period, "type": "P"})

    def assert_stored(self, expected):
        rows = self.store.query_rows(
            self.profile, limit=len(expected) + 1, fields=["ts_code", "bz_item", "scope_type"],
        )["rows"]
        self.assertCountEqual(rows, [
            {"ts_code": row["ts_code"], "bz_item": row["bz_item"], "scope_type": "P"} for row in expected
        ])

    @staticmethod
    def oversized_sample(row_count=170, period=PERIOD):
        codes = ["831474.BJ", "832010.BJ", "834044.BJ", "837291.BJ", "872709.BJ"]
        codes.extend(f"873{index:03}.BJ" for index in range(28))
        rows = [business_row(codes[index % len(codes)], f"主营业务 {index}") | {"end_date": period}
                for index in range(row_count)]
        return codes, rows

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
        message = self.parent()["message"]
        self.assertIn("831474.BJ", message)
        self.assertRegex(message, rf"{PERIOD}[^。（]*P")
        self.assertIn("分页", message)
        self.assertIn("未接上前页边界", message)
        self.assert_stored(self.rows[:-1])
        code_calls = [params["ts_code"] for api, params in client.calls_for_business() if api == "fina_mainbz"]
        self.assertCountEqual(code_calls, ["000001.SZ", "600000.SH", "920163.BJ", "838163.BJ", "831474.BJ"])

        client.calls.clear()
        self.assertEqual(self.collect(client)["status"], "partial")
        self.assertFalse(any(api == "fina_mainbz" for api, _ in client.calls_for_business()))
        self.assert_stored(self.rows[:-1])

    def test_explicit_range_recovers_unseen_codes_when_period_rejects_offsets(self):
        client = MainBusinessClient(self.rows, accepts_offset=True, range_offset_only=True)
        report = self.collect(client)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.parent()["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assert_stored(self.rows)
        calls = client.calls_for_business()
        self.assertTrue(any(params.get("period") == PERIOD and "offset" in params for _, params in calls))
        self.assertTrue(any(params.get("start_date") == params.get("end_date") == PERIOD
                            and "offset" in params for _, params in calls))
        self.assertFalse(any(api == "fina_mainbz" for api, _ in calls))

    def test_missing_source_fields_stop_pagination_without_scanning_every_symbol(self):
        class MissingFieldsClient(MainBusinessClient):
            def query(self, profile, params, *, cancelled=None):
                if "offset" in params:
                    self.calls.append((profile["api_name"], params.copy()))
                    raise RequestError("Tushare 响应缺少已请求字段 bz_profit", stop_dataset=True)
                return super().query(profile, params, cancelled=cancelled)

        client = MissingFieldsClient(self.rows)
        report = self.collect(client)
        self.assertEqual(report["status"], "partial", report)
        self.assertIn("缺少已请求字段", self.parent()["message"])
        self.assert_stored(self.rows[:self.profile["row_limit"]])
        calls = client.calls_for_business()
        self.assertEqual(sum("offset" in params for _, params in calls), 1)
        self.assertFalse(any(api == "fina_mainbz" or "start_date" in params for api, params in calls))

    def test_verified_offsets_allow_stable_identical_source_rows(self):
        rows = [*self.rows[:4], dict(self.rows[0]), *self.rows[4:]]
        client = MainBusinessClient(rows, accepts_offset=True)
        report = self.collect(client)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.parent()["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assertEqual(self.parent()["source_count"], len(rows))
        self.assert_stored(self.rows)
        self.assertFalse(any(api == "fina_mainbz" for api, _ in client.calls_for_business()))

    def test_verified_offsets_continue_past_the_generic_page_budget(self):
        rows = self.rows + [business_row("837291.BJ", f"主营业务 {index}") for index in range(220)]
        client = MainBusinessClient(rows, accepts_offset=True)
        report = self.collect(client)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.parent()["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assert_stored(rows)
        calls = client.calls_for_business()
        self.assertTrue(any(params.get("offset", 0) > 200 for _, params in calls))
        self.assertFalse(any(api == "fina_mainbz" for api, _ in calls))

    def test_verified_oversized_sample_and_single_code_queries_complete_the_report_period(self):
        codes, rows = self.oversized_sample()
        profile = self.profile | {"row_limit": 100}
        client = MainBusinessClient(rows, accepts_offset=True, sample_size=len(rows))
        report = self.collect(client, profile=profile)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(report["failed"], 0)
        parent = self.parent()
        self.assertEqual(parent["status"], "complete")
        self.assertEqual(parent["source_count"], 170)
        self.assertEqual(parent["row_count"], 170)
        self.assertIn("已按 ts_code 复核样本代码及名录", parent["message"])
        self.assertIn("33", parent["message"])
        for code in codes:
            self.assertIn(code, parent["message"])
        self.assert_stored(rows)

        calls = client.calls_for_business()
        self.assertTrue(any(params.get("offset") == len(rows) for _, params in calls))
        individual_codes = [params["ts_code"] for api, params in calls if api == "fina_mainbz"]
        self.assertCountEqual(individual_codes, [*codes, "000001.SZ", "600000.SH", "920163.BJ", "838163.BJ"])

        client.calls.clear()
        self.assertEqual(self.collect(client, profile=profile)["status"], "complete")
        self.assertEqual(client.calls_for_business(), [])
        self.assertEqual(self.parent()["partition_id"], parent["partition_id"])

    def test_ignored_offsets_remain_partial_until_same_range_pagination_is_verified(self):
        _, rows = self.oversized_sample()
        profile = self.profile | {"row_limit": 100}
        client = MainBusinessClient(rows, sample_size=len(rows))
        report = self.collect(client, profile=profile)
        self.assertEqual(report["status"], "partial", report)
        partial = self.parent()
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["source_count"], 170)
        self.assert_stored(rows)

        client.calls.clear()
        client.accepts_offset = True
        report = self.collect(client, profile=profile)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(report["failed"], 0)
        self.assertEqual(self.parent()["partition_id"], partial["partition_id"])
        self.assertEqual(self.parent()["source_count"], 170)
        self.assertFalse(any(api == "fina_mainbz" for api, _ in client.calls_for_business()))
        self.assert_stored(rows)

    def test_verified_oversized_sample_stays_partial_if_a_code_loses_sampled_data(self):
        _, rows = self.oversized_sample()
        profile = self.profile | {"row_limit": 100}
        client = MainBusinessClient(rows, accepts_offset=True, sample_size=len(rows), individual_rows=rows[1:])
        report = self.collect(client, profile=profile)
        self.assertEqual(report["status"], "partial", report)
        self.assertEqual(self.parent()["status"], "partial")
        self.assertEqual(self.parent()["source_count"], 170)
        self.assert_stored(rows)

    def test_same_completion_rule_applies_to_another_report_period(self):
        _, rows = self.oversized_sample(row_count=524, period="20260331")
        client = MainBusinessClient(rows, accepts_offset=True, sample_size=len(rows))
        report = self.collect(client, profile=self.profile | {"row_limit": 100}, day="2026-03-31")
        self.assertEqual(report["status"], "complete", report)
        parent = self.parent("20260331")
        self.assertEqual(parent["status"], "complete")
        self.assertEqual(parent["source_count"], 524)
        self.assert_stored(rows)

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
