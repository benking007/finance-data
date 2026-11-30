import unittest

from financedb.audit import repair_category
from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import Store


CODE = "001753.OF"
START, END = "20260301", "20260530"
QUARTER, OUTSIDE = "20260331", "20251231"


def holding(day, symbol="600845.SH"):
    return {"ts_code": CODE, "end_date": day, "ann_date": "20260425", "symbol": symbol, "mkv": "1000"}


class HoldingsClient:
    def __init__(self, wide, exact=None, announced=None, *, history=None, offset_base=0, days=None, hidden_cap=None):
        self.wide = wide
        self.exact = exact or {}
        self.announced = announced or {}
        self.history = history
        self.offset_base = offset_base
        self.days = days
        self.hidden_cap = hidden_cap
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        self.calls.append(params.copy())
        if "offset" in params and self.history is not None:
            first = params["offset"] - self.offset_base
            if first < 0:
                return []
            count = min(params["limit"], self.hidden_cap or params["limit"])
            return self.history[first:first + count]
        if self.history is not None and params == {"ts_code": CODE}:
            return self.history[: self.hidden_cap]
        if self.days is not None and params.get("start_date") == params.get("end_date") and "start_date" in params:
            return self.days.get(params["start_date"], [])
        if "ann_date" in params:
            return self.announced.get(params["ann_date"], [])
        return self.exact.get(params["period"], []) if "period" in params else self.wide


class FundHoldingsRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.profile = load_profiles()["fund_portfolio"]

    def collect(self, client, *, profile=None, start=START, end=END):
        profile = profile or self.profile
        result = run_ingestion(self.store, {"fund_portfolio": profile}, ["fund_portfolio"],
                               client=client, mode="history", start=start, end=end, codes=[CODE], today="20261128")
        return result["datasets"][0]

    def test_healthy_window_keeps_one_request(self):
        client = HoldingsClient([holding(QUARTER)])
        self.assertEqual(self.collect(client)["status"], "complete")
        self.assertEqual(client.calls, [{"ts_code": CODE, "start_date": START, "end_date": END}])

    def test_recovers_same_checkpoint_and_fetches_every_quarter_in_window(self):
        second = "20260630"
        request = self.profile["request"] | {"window_days": 185}
        profile = self.profile | {"request": request}
        legacy = profile | {"request": {name: value for name, value in request.items() if name != "fallback_report_period"}}
        client = HoldingsClient([holding(OUTSIDE), holding(QUARTER)], {
            QUARTER: [holding(QUARTER), holding(QUARTER, "600596.SH")], second: [holding(second)],
        })
        failed = self.collect(client, profile=legacy, end=second)
        self.assertIn("分片日期以外", failed["message"])
        before, = self.store.list_partitions("fund_portfolio")
        self.assertEqual(before["status"], "failed")
        self.assertEqual(self.store.row_count("fund_portfolio"), 0)

        client.calls.clear()
        completed = self.collect(client, profile=profile, end=second)
        self.assertEqual((completed["status"], completed["rows"]), ("complete", 3))
        self.assertEqual(client.calls, [{"ts_code": CODE, "start_date": START, "end_date": second},
                                        {"ts_code": CODE, "period": QUARTER}, {"ts_code": CODE, "period": second}])
        after, = self.store.list_partitions("fund_portfolio")
        self.assertEqual((after["partition_id"], after["status"]), (before["partition_id"], "complete"))
        self.assertCountEqual(self.store.query_rows(profile)["rows"],
                              [holding(QUARTER), holding(QUARTER, "600596.SH"), holding(second)])

    def test_period_request_must_respect_date_and_keep_observed_holdings(self):
        for rows, message in (([holding(OUTSIDE)], "仍返回了分片日期以外"),
                              ([holding(QUARTER, "600596.SH")], "缺少原分片已返回的记录")):
            with self.subTest(rows=rows):
                client = HoldingsClient([holding(OUTSIDE), holding(QUARTER)], {QUARTER: rows})
                report = self.collect(client)
                self.assertEqual(report["status"], "failed")
                self.assertIn(message, report["message"])
                self.assertEqual(self.store.row_count("fund_portfolio"), 0)

    def test_empty_quarter_needs_positive_control(self):
        outside = holding(OUTSIDE)
        rejected = self.collect(HoldingsClient([outside]))
        self.assertEqual(rejected["status"], "failed")
        self.assertIn("缺少原分片已返回的记录", rejected["message"])

        client = HoldingsClient([outside], {OUTSIDE: [outside]})
        accepted = self.collect(client)
        self.assertEqual((accepted["status"], accepted["rows"]), ("complete", 0))
        self.assertEqual(client.calls[1:], [{"ts_code": CODE, "period": QUARTER}, {"ts_code": CODE, "period": OUTSIDE}])
        checkpoint, = self.store.list_partitions("fund_portfolio")
        self.assertEqual(checkpoint["status"], "empty")

    def test_nonquarter_source_dates_do_not_certify_an_empty_window(self):
        client = HoldingsClient([holding("20260330")])
        report = self.collect(client, start="20260401", end="20260530")
        self.assertEqual(report["status"], "failed")
        self.assertIn("非季度末的报告日期", report["message"])
        self.assertFalse(any("period" in call or "ann_date" in call for call in client.calls))
        self.assertEqual(self.store.row_count("fund_portfolio"), 0)

    def test_mixed_periods_keep_only_verified_rows_and_leave_window_partial(self):
        irregular, announcement = "20260330", "20260425"
        known = holding(irregular)
        extra = holding(irregular, "600596.SH")
        client = HoldingsClient(
            [known, holding(OUTSIDE), holding(QUARTER)],
            {QUARTER: [holding(QUARTER)]},
            {announcement: [known, extra, holding(OUTSIDE)]},
        )
        report = self.collect(client)
        self.assertEqual(report["status"], "partial", report)
        self.assertIn("非季度末", report["message"])
        self.assertEqual([call for call in client.calls if "period" in call or "ann_date" in call], [
            {"ts_code": CODE, "period": QUARTER},
            {"ts_code": CODE, "ann_date": announcement},
        ])
        self.assertCountEqual(self.store.query_rows(self.profile)["rows"], [known, extra, holding(QUARTER)])
        checkpoint, = self.store.list_partitions("fund_portfolio")
        self.assertEqual(checkpoint["status"], "partial")

    def test_verified_fund_history_recovers_nonquarter_rows_and_completes_checkpoint(self):
        known = holding("20260330")
        extra = holding("20260408", "600596.SH")
        outside = holding(OUTSIDE)
        client = HoldingsClient([known, outside], history=[outside, known, extra], offset_base=1)

        report = self.collect(client)
        self.assertEqual((report["status"], report["rows"]), ("complete", 2))
        self.assertCountEqual(self.store.query_rows(self.profile)["rows"], [known, extra])
        self.assertIn({"ts_code": CODE, "offset": 4, "limit": 1}, client.calls)

        client.calls.clear()
        self.assertEqual(self.collect(client)["skipped"], 1)
        self.assertEqual(client.calls, [])

    def test_truncated_fund_history_retains_partial_after_positive_pagination_probes(self):
        known = holding("20260330")
        extra = holding("20260408", "600596.SH")
        outside = holding(OUTSIDE)
        client = HoldingsClient([known, outside], history=[outside, known, extra], hidden_cap=2)

        report = self.collect(client)
        self.assertEqual(report["status"], "partial", report)
        self.assertEqual(self.store.query_rows(self.profile)["rows"], [known])

    def test_exact_report_days_complete_after_verified_nonquarter_control(self):
        known = holding("20260330")
        extra = holding("20260329", "600596.SH")
        outside = holding(OUTSIDE)
        client = HoldingsClient([known, outside], days={OUTSIDE: [outside], "20260330": [known], "20260329": [extra]})

        report = self.collect(client, start="20260329", end=QUARTER)
        self.assertEqual((report["status"], report["rows"]), ("complete", 2))
        self.assertCountEqual(self.store.query_rows(self.profile)["rows"], [known, extra])
        self.assertEqual([call["start_date"] for call in client.calls[1:] if "start_date" in call],
                         [OUTSIDE, "20260330", "20260329", QUARTER])

    def test_ignored_announcement_filter_does_not_store_unverified_holdings(self):
        known = holding("20260330")
        suspect = holding("20260330", "600596.SH") | {"ann_date": "20260426"}
        client = HoldingsClient([known, holding(OUTSIDE)], announced={"20260425": [suspect]})
        self.assertEqual(self.collect(client)["status"], "partial")
        self.assertEqual(self.store.query_rows(self.profile)["rows"], [known])

    def test_incomplete_report_window_cannot_write_an_approved_audit_repair(self):
        self.store.initialize()
        client = HoldingsClient([holding(OUTSIDE), holding("20260330")])
        plan = {
            "dataset_id": "fund_portfolio",
            "params": {"ts_code": CODE, "start_date": START, "end_date": END},
            "start": "2026-03-01T00:00:00", "end": "2026-05-30T23:59:59", "code": CODE, "api_name": None,
        }
        outcome = repair_category(self.store, {"fund_portfolio": self.profile}, [plan], client=client,
                                  cancelled=lambda: False, notify=lambda _: None)
        self.assertEqual((outcome["written"], outcome["failed"]), (0, 1))
        self.assertIn("完整覆盖待核验", outcome["message"])
        self.assertEqual(self.store.row_count("fund_portfolio"), 0)
