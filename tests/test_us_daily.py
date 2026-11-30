import unittest

from financedb.catalog import load_profiles
from financedb.ingest import Partition, RequestError, _partition_id, run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store


DAY, PREVIOUS = "20261125", "20261124"


def quotation(code, day=DAY):
    return {"ts_code": code, "trade_date": day, "close": "12.5"}


class DailyClient:
    def __init__(self, rows, *, supports_paging):
        self.rows = rows
        self.supports_paging = supports_paging
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        dataset = profile["id"]
        self.calls.append((dataset, params.copy()))
        if dataset == "us_basic":
            return [{"ts_code": "AAPL"}, {"ts_code": "UNSEEN_STOCK"}]
        if dataset == "us_etf_basic":
            if params == {"exchange": "NYSEARCA", "list_status": "L"}:
                return [{"ts_code": "UNSEEN_ETF", **params, "list_date": "20190101"}]
            return []
        offset = params.get("offset", 0) if self.supports_paging else 0
        day = params.get("trade_date") or params["start_date"]
        rows = [row for row in self.rows if row["trade_date"] == day
                and ("ts_code" not in params or row["ts_code"] == params["ts_code"])]
        return rows[offset:offset + profile["row_limit"]]

    def daily_calls(self):
        return [params for dataset, params in self.calls if dataset == "us_daily"]


class ExplicitDailyClient(DailyClient):
    def __init__(self, rows, *, offset_base=0, page_size=3, reject_zero=False):
        super().__init__(rows, supports_paging=False)
        self.offset_base = offset_base
        self.page_size = page_size
        self.reject_zero = reject_zero
        self.explicit_rows = rows
        self.day_pagination = True
        self.trailing_row = None

    def query(self, profile, params, *, cancelled=None):
        if profile["id"] != "us_daily" or "ts_code" in params:
            return super().query(profile, params, cancelled=cancelled)
        self.calls.append((profile["id"], params.copy()))
        if "offset" not in params or ("trade_date" in params and not self.day_pagination):
            return list(reversed(self.rows[-profile["row_limit"]:]))
        if params["offset"] < self.offset_base and self.reject_zero:
            raise RequestError("offset 从 1 开始")
        offset = max(0, params["offset"] - self.offset_base)
        size = min(self.page_size, params["limit"])
        if self.trailing_row and offset == len(self.explicit_rows):
            return [self.trailing_row]
        return self.explicit_rows[offset:offset + size]


class USDailyCapTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        registry = load_profiles()
        self.profiles = {name: registry[name] for name in ("us_basic", "us_etf_basic", "us_daily")}
        self.profile = registry["us_daily"] | {"row_limit": 4}
        self.profiles["us_daily"] = self.profile
        self.rows = [quotation(code) for code in (
            "AAC.U", "AACIU", "AAPL", "AACOW", "UNSEEN_STOCK", "UNSEEN_ETF", "OTC_OUTSIDE",
        )]

    def collect(self, client, profiles=None, *, start=DAY, end=DAY):
        result = run_ingestion(self.store, profiles or self.profiles, self.profiles, client=client,
                               mode="history", start=start, end=end, today="20261129")
        return next(item for item in result["datasets"] if item["dataset_id"] == "us_daily")

    def day_checkpoint(self):
        return next(item for item in self.store.list_partitions("us_daily") if item["params"] == {"trade_date": DAY})

    def test_verified_pagination_repairs_legacy_failure_and_skips_completed_day(self):
        client = DailyClient([quotation("AAPL", PREVIOUS), *self.rows], supports_paging=True)
        request = {name: value for name, value in self.profile["request"].items() if name not in {
            "cap_candidate_code_sources", "verify_capped_pagination", "verify_explicit_capped_pagination", "retain_capped_rows",
        }}
        legacy = self.profile | {"request": request | {"cap_code_source": "us_basic"}}
        report = self.collect(client, self.profiles | {"us_daily": legacy}, start=PREVIOUS)
        self.assertIn("名录外", report["message"])
        original = self.day_checkpoint()
        self.assertEqual(original["status"], "failed")
        self.assertEqual(self.store.row_count("us_daily"), 1)

        client.calls.clear()
        new = self.collect(client, start=PREVIOUS)
        self.assertEqual((new["status"], new["skipped"]), ("complete", 1), new)
        recovered = self.day_checkpoint()
        self.assertEqual(recovered["partition_id"], original["partition_id"])
        self.assertEqual(recovered["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assertEqual(self.store.row_count("us_daily"), len(self.rows) + 1)
        self.assertTrue(any("offset" in params for params in client.daily_calls()))
        self.assertTrue(all(params["trade_date"] == DAY for params in client.daily_calls()))

    def test_ignored_pagination_keeps_capped_rows_and_probes_unseen_directory_codes(self):
        client = DailyClient(self.rows, supports_paging=False)
        report = self.collect(client)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(self.day_checkpoint()["status"], "partial")
        self.assertIn("名录外", self.day_checkpoint()["message"])
        self.assertIn("续页未通过验证", self.day_checkpoint()["message"])
        self.assertCountEqual([params["ts_code"] for params in client.daily_calls() if "ts_code" in params],
                              ["UNSEEN_STOCK", "UNSEEN_ETF"])
        stored = self.store.query_rows(self.profile)["rows"]
        self.assertCountEqual([row["ts_code"] for row in stored], [row["ts_code"] for row in self.rows[:-1]])

        client.calls.clear()
        self.assertEqual(self.collect(client)["status"], "partial")
        self.assertFalse(any("ts_code" in params for params in client.daily_calls()))

    def test_explicit_pagination_accepts_different_order_and_detects_offset_base(self):
        for base, reject_zero in ((0, False), (1, False), (1, True)):
            with self.subTest(base=base, reject_zero=reject_zero):
                self.store.close()
                self.store = Store("sqlite://")
                self.addCleanup(self.store.close)
                client = ExplicitDailyClient(self.rows, offset_base=base, reject_zero=reject_zero)
                result = self.collect(client)
                self.assertEqual(result["status"], "complete", result)
                self.assertEqual(self.day_checkpoint()["message"], PAGINATION_VERIFIED_MESSAGE)
                self.assertEqual(self.store.row_count("us_daily"), len(self.rows))
                self.assertIn({"trade_date": DAY, "offset": base + len(self.rows), "limit": 3},
                              client.daily_calls())
                self.assertFalse(any("ts_code" in params for params in client.daily_calls()))

    def test_same_day_date_range_proves_coverage_when_trade_date_ignores_offset(self):
        client = ExplicitDailyClient(self.rows)
        client.day_pagination = False
        result = self.collect(client)
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(self.day_checkpoint()["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assertEqual(self.store.row_count("us_daily"), len(self.rows))
        self.assertIn({"start_date": DAY, "end_date": DAY, "offset": len(self.rows), "limit": 3},
                      client.daily_calls())

    def test_explicit_pagination_must_contain_original_sample(self):
        client = ExplicitDailyClient(self.rows)
        client.explicit_rows = self.rows[:-1] + [quotation("DIFFERENT"), quotation("NEW")]
        result = self.collect(client)
        self.assertEqual(result["status"], "partial", result)
        self.assertIn("分页缺少触顶样本中的已知记录", self.day_checkpoint()["message"])
        self.assertNotIn("DIFFERENT", {row["ts_code"] for row in self.store.query_rows(self.profile)["rows"]})

    def test_explicit_pagination_over_only_capped_sample_is_not_complete(self):
        client = ExplicitDailyClient(self.rows)
        client.explicit_rows = self.rows[-self.profile["row_limit"]:]
        result = self.collect(client)
        self.assertEqual(result["status"], "partial", result)
        self.assertIn("分页未返回触顶样本以外的记录", self.day_checkpoint()["message"])

    def test_short_page_does_not_finish_when_terminal_probe_still_returns_data(self):
        client = ExplicitDailyClient(self.rows)
        client.trailing_row = quotation("EXTRA")
        result = self.collect(client)
        self.assertEqual(result["status"], "partial", result)
        self.assertIn("短页之后仍有记录", self.day_checkpoint()["message"])

    def test_repeated_business_key_outside_overlap_keeps_partition_partial(self):
        client = ExplicitDailyClient(self.rows, page_size=4)
        client.explicit_rows = self.rows[:4] + [self.rows[1]] + self.rows[4:]
        result = self.collect(client)
        self.assertEqual(result["status"], "partial", result)
        self.assertIn("分页含重复业务键", self.day_checkpoint()["message"])

    def test_early_history_probe_rechecks_unverified_split_marker_but_skips_normal_day(self):
        complete, unchecked = "20180102", "20180103"
        self.store.initialize()
        for stamp, rows in ((complete, [quotation("AAPL", complete)]), (unchecked, [])):
            params = {"trade_date": stamp}
            partition = _partition_id(self.profile, Partition(params), "history")
            self.store.commit_partition(self.profile, partition, params, rows)

        corrected = quotation("AAC.U", unchecked)
        client = DailyClient([corrected], supports_paging=True)
        result = self.collect(client, start=complete, end=unchecked)
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(client.daily_calls(), [{"trade_date": unchecked}])
        self.assertIn(corrected, self.store.query_rows(self.profile)["rows"])
