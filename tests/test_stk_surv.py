import unittest

from financedb.catalog import load_profiles
from financedb.ingest import Partition, _partition_id, run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store


PRIOR = "2026-11-26"
DAY = "2026-11-27"
STAMP = "20261127"
TODAY = "2026-12-04"
KNOWN = "000001.SZ"
HIDDEN = "600000.SH"
OUTSIDE = "832978.SZ"


def visit(code, content, stamp=STAMP):
    return {"ts_code": code, "surv_date": stamp, "content": content}


class SurveyClient:
    def __init__(self, rows, *, paginate_range=False, by_code=None):
        self.rows = rows
        self.paginate_range = paginate_range
        self.by_code = by_code or {}
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        self.calls.append(params.copy())
        stamp = params.get("trade_date", params.get("start_date"))
        if "start_date" in params and ("trade_date" in params or params.get("end_date") != stamp):
            raise AssertionError(f"错误的同日范围参数 {params}")
        code = params.get("ts_code")
        rows = self.by_code.get(code, [row for row in self.rows if row["surv_date"] == stamp
                                     and (code is None or row["ts_code"] == code)])
        if self.paginate_range and "start_date" in params and "offset" in params:
            return rows[params["offset"]:params["offset"] + params["limit"]]
        return rows[:profile["row_limit"]]


class StockSurveyCapTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        registry = load_profiles()
        self.profile = registry["stk_surv"] | {"row_limit": 4}
        stock = registry["stock_basic"] | {"request": {"strategy": "snapshot"}}
        self.profiles = {"stk_surv": self.profile, "stock_basic": stock}
        self.rows = [visit(KNOWN, "接待甲"), visit(OUTSIDE, "调研甲"), visit(OUTSIDE, "调研乙"),
                     visit(KNOWN, "接待乙"), visit(OUTSIDE, "调研丙"), visit(HIDDEN, "接待丙")]

    def seed_stock_directory(self):
        self.store.initialize()
        stock = self.profiles["stock_basic"]
        checkpoint = _partition_id(stock, Partition({}), f"snapshot:{TODAY}")
        self.store.commit_partition(stock, checkpoint, {}, [{"ts_code": KNOWN}, {"ts_code": HIDDEN}])

    def collect(self, client, *, start=DAY, profile=None):
        return run_ingestion(self.store, self.profiles | {"stk_surv": profile or self.profile}, ["stk_surv"],
                             client=client, mode="history", start=start, end=DAY, today=TODAY)["datasets"][0]

    def checkpoint(self, code=None):
        return next(item for item in self.store.list_partitions("stk_surv")
                    if item["params"].get("trade_date") == STAMP and item["params"].get("ts_code") == code)

    def test_verified_range_pagination_repairs_old_failed_day_without_rescanning_neighbor(self):
        self.seed_stock_directory()
        prior = visit(KNOWN, "昨日调研", "20261126")
        rows = [prior, *self.rows]
        old_settings = {name: self.profile["request"][name] for name in
                        ("strategy", "date_param", "cap_split", "cap_code_source", "code_param")}
        legacy = SurveyClient(rows)
        self.assertEqual(self.collect(legacy, start=PRIOR, profile=self.profile | {"request": old_settings})["status"],
                         "partial")
        failed = self.checkpoint()
        self.assertEqual(failed["status"], "failed")
        self.assertIn(OUTSIDE, failed["message"])

        client = SurveyClient(rows, paginate_range=True)
        report = self.collect(client, start=PRIOR)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(report["skipped"], 1)
        done = self.checkpoint()
        self.assertEqual(done["partition_id"], failed["partition_id"])
        self.assertEqual(done["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assertTrue(any("start_date" in call and "offset" in call for call in client.calls))
        self.assertTrue(all("ts_code" not in call and call.get("trade_date", call.get("start_date")) == STAMP
                            for call in client.calls))
        self.assertEqual(self.store.row_count("stk_surv"), len(rows))

    def test_ignored_paging_recovers_outside_code_and_leaves_parent_partial(self):
        self.seed_stock_directory()
        outside_codes = ["833171.SZ", "835185.SZ", "837212.SZ", "838262.SZ"]
        rows = [visit(code, "调研记录") for code in [*outside_codes, KNOWN, HIDDEN]]
        client = SurveyClient(rows)

        self.assertEqual(self.collect(client)["status"], "partial")
        day = self.checkpoint()
        self.assertEqual((day["status"], day["source_count"]), ("partial", 4))
        for code in outside_codes:
            self.assertIn(code, day["message"])
        self.assertIn("整日覆盖仍待核验", day["message"])
        self.assertCountEqual([call["ts_code"] for call in client.calls if "ts_code" in call],
                              [*outside_codes, KNOWN, HIDDEN])
        self.assertEqual(self.store.row_count("stk_surv"), len(rows))

        client.calls.clear()
        self.assertEqual(self.collect(client)["status"], "partial")
        self.assertFalse(any("ts_code" in call for call in client.calls))
        self.assertEqual(self.store.row_count("stk_surv"), len(rows))

    def test_missing_witness_retries_only_incomplete_code_child(self):
        self.seed_stock_directory()
        client = SurveyClient(self.rows, by_code={OUTSIDE: [self.rows[1]]})

        self.assertEqual(self.collect(client)["status"], "partial")
        child = self.checkpoint(OUTSIDE)
        self.assertEqual(child["status"], "failed")
        self.assertIn("子分片缺少上限响应中已出现的记录", child["message"])
        stored = self.store.query_rows(self.profile, code=OUTSIDE)["rows"]
        self.assertCountEqual([row["content"] for row in stored], ["调研甲", "调研乙"])

        client = SurveyClient(self.rows)
        self.assertEqual(self.collect(client)["status"], "partial")
        self.assertEqual([call["ts_code"] for call in client.calls if "ts_code" in call], [OUTSIDE])
        self.assertEqual(self.checkpoint(OUTSIDE)["status"], "complete")
        self.assertEqual(self.store.row_count("stk_surv"), len(self.rows))

    def test_below_cap_needs_only_the_date_request(self):
        client = SurveyClient(self.rows[1:3])
        self.assertEqual(self.collect(client)["status"], "complete")
        self.assertEqual(client.calls, [{"trade_date": STAMP}])
        self.assertEqual(self.store.row_count("stk_surv"), 2)
