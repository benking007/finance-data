import unittest

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import Store


DATASET = "ccass_hold_detail"
DAY = "2026-12-09"
STAMP = "20261209"


def holding(code, participant, stamp=STAMP):
    return {"trade_date": stamp, "ts_code": code, "name": f"名称{code[:5]}",
            "col_participant_id": participant, "col_participant_name": f"参与者{participant}",
            "col_shareholding": "1000", "col_shareholding_percent": "0.01"}


def summary(code, stamp=STAMP):
    return {"trade_date": stamp, "ts_code": code, "name": f"名称{code[:5]}",
            "shareholding": "1000000", "hold_nums": "3", "hold_ratio": "1.00"}


class CcassClient:
    def __init__(self, holdings, summaries, *, cap):
        self.holdings = holdings
        self.summaries = summaries
        self.cap = cap
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        dataset = profile["id"]
        self.calls.append((dataset, params.copy()))
        if dataset == "hk_tradecal":
            return [{"cal_date": STAMP, "is_open": "1", "pretrade_date": "20261208"}]
        if dataset == "ccass_hold":
            return [row for row in self.summaries if row["trade_date"] == params["trade_date"]]
        rows = [row for row in self.holdings if row["trade_date"] == params["trade_date"]]
        if "ts_code" in params:
            rows = [row for row in rows if row["ts_code"] == params["ts_code"]]
        return rows[:self.cap]

    def detail_calls(self):
        return [params for dataset, params in self.calls if dataset == DATASET]


class CcassHoldDetailCapTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        profiles = load_profiles()
        self.profiles = {key: profiles[key] for key in ("hk_tradecal", "ccass_hold", DATASET)}
        self.profiles[DATASET] = self.profiles[DATASET] | {"row_limit": 3}
        self.holdings = [
            holding("00700.HK", "A00003"),
            holding("00700.HK", "B01777"),
            holding("00960.HK", "A00003"),
            holding("300302.SZ", "A00003"),
            holding("300302.SZ", "C00019"),
        ]
        self.summaries = [summary("00700.HK"), summary("00960.HK"), summary("300302.SZ")]

    def collect(self, client):
        result = run_ingestion(self.store, self.profiles, [DATASET], client=client, mode="history",
                               start=DAY, end=DAY, today="2026-12-10")
        return next(report for report in result["datasets"] if report["dataset_id"] == DATASET)

    def parent(self):
        return next(checkpoint for checkpoint in self.store.list_partitions(DATASET)
                    if checkpoint["params"] == {"trade_date": STAMP})

    def stored(self):
        rows = self.store.query_rows(self.profiles[DATASET], fields=["ts_code", "col_participant_id"], limit=100)["rows"]
        return sorted((row["ts_code"], row["col_participant_id"]) for row in rows)

    def test_profile_splits_capped_days_by_the_same_day_summary(self):
        profile = load_profiles()[DATASET]
        request = profile["request"]
        self.assertEqual(request["cap_split"], ["ts_code"])
        self.assertEqual(request["code_param"], "ts_code")
        self.assertEqual(request["date_cap_code_source"], "ccass_hold")
        self.assertEqual(profile["quota"]["per_minute"], 300)
        self.assertEqual(profile["row_limit"], 6000)
        self.assertFalse(request.get("cap_include_observed") or request.get("cap_outside_optional")
                         or request.get("retain_capped_rows") or request.get("verify_capped_pagination"))

    def test_capped_day_completes_by_fetching_every_summary_code(self):
        client = CcassClient(self.holdings, self.summaries, cap=3)
        report = self.collect(client)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.parent()["status"], "complete")
        self.assertEqual(self.stored(), sorted((row["ts_code"], row["col_participant_id"]) for row in self.holdings))
        calls = client.detail_calls()
        self.assertEqual(calls[0], {"trade_date": STAMP})
        self.assertCountEqual([params["ts_code"] for params in calls[1:]], ["00700.HK", "00960.HK", "300302.SZ"])
        self.assertTrue(all(params["trade_date"] == STAMP for params in calls))

    def test_uncapped_day_uses_one_request(self):
        client = CcassClient(self.holdings[:2], self.summaries, cap=3)
        report = self.collect(client)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(client.detail_calls(), [{"trade_date": STAMP}])

    def test_capped_code_still_rejects_the_day(self):
        crowded = [holding("00700.HK", f"B0{index:04d}") for index in range(4)]
        client = CcassClient([*crowded, holding("00960.HK", "A00003")], self.summaries, cap=3)
        report = self.collect(client)
        self.assertNotEqual(report["status"], "complete", report)
        self.assertEqual(self.parent()["status"], "failed")
        child = next(checkpoint for checkpoint in self.store.list_partitions(DATASET)
                     if checkpoint["params"].get("ts_code") == "00700.HK")
        self.assertEqual(child["status"], "failed")
        self.assertIn("达到单次行数上限 3", child["message"])
        self.assertNotIn(("00700.HK", "B00003"), self.stored())

    def test_sample_code_missing_from_summary_rejects_the_day(self):
        client = CcassClient(self.holdings, self.summaries[1:], cap=3)
        report = self.collect(client)
        self.assertNotEqual(report["status"], "complete", report)
        failed = self.parent()
        self.assertEqual(failed["status"], "failed")
        self.assertIn("名录外 ts_code 共 1 个（00700.HK）", failed["message"])
        self.assertEqual(self.stored(), [])

    def test_empty_summary_does_not_complete_a_capped_day(self):
        client = CcassClient(self.holdings, [], cap=3)
        report = self.collect(client)
        self.assertNotEqual(report["status"], "complete", report)
        self.assertNotEqual(self.parent()["status"], "complete")
        self.assertEqual(self.stored(), [])

    def test_code_dropped_from_the_summary_is_outside_the_detail_roster(self):
        # Two securities under one code: the summary day completes without that code,
        # so a capped detail sample that shows it cannot be certified.
        conflict = summary("00700.HK") | {"shareholding": "8000000", "hold_nums": "9"}
        client = CcassClient(self.holdings, [*self.summaries, conflict], cap=3)
        report = self.collect(client)
        self.assertNotEqual(report["status"], "complete", report)
        summary_day = self.store.list_partitions("ccass_hold")[0]
        self.assertEqual(summary_day["status"], "complete")
        self.assertIn("ts_code=00700.HK", summary_day["message"])
        failed = self.parent()
        self.assertEqual(failed["status"], "failed")
        self.assertIn("名录外 ts_code 共 1 个（00700.HK）", failed["message"])
        self.assertEqual(client.detail_calls(), [{"trade_date": STAMP}])
        self.assertEqual(self.stored(), [])

    def test_failed_summary_day_rejects_a_capped_day(self):
        client = CcassClient(self.holdings, self.summaries, cap=3)
        self.profiles["ccass_hold"] = {key: value for key, value in self.profiles["ccass_hold"].items()
                                       if key != "drop_conflicting_keys"}
        conflict = summary("00700.HK") | {"shareholding": "8000000", "hold_nums": "9"}
        client.summaries = [*self.summaries, conflict]
        report = self.collect(client)
        self.assertNotEqual(report["status"], "complete", report)
        failed = self.parent()
        self.assertEqual(failed["status"], "failed")
        self.assertIn("ccass_hold 的 2026-12-09 标的目录尚未完整采集", failed["message"])
        self.assertEqual(client.detail_calls(), [{"trade_date": STAMP}])
        self.assertEqual(self.stored(), [])

    def test_failed_day_is_retried_with_the_same_partition(self):
        crowded = [holding("00700.HK", f"B0{index:04d}") for index in range(4)]
        self.collect(CcassClient([*crowded, holding("00960.HK", "A00003")], self.summaries, cap=3))
        first = self.parent()["partition_id"]
        retry = CcassClient(self.holdings, self.summaries, cap=3)
        report = self.collect(retry)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.parent()["partition_id"], first)
        self.assertEqual(self.parent()["status"], "complete")


if __name__ == "__main__":
    unittest.main()
