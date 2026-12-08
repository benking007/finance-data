from datetime import date
import unittest

from financedb.catalog import load_profiles
from financedb.ingest import plan_partitions, run_ingestion
from financedb.schedule_policy import table_schedule_policy
from financedb.storage import Store


# National Day 2025: Shanghai is closed from 1 to 8 October. Hong Kong closes
# on 1 October and trades on 2 and 3 October.
SSE_DAYS = {"20251001": "0", "20251002": "0", "20251003": "0"}
HK_DAYS = {"20251001": "0", "20251002": "1", "20251003": "1"}
CCASS_TABLES = ("ccass_hold", "ccass_hold_detail")


def summary(day):
    return {
        "trade_date": day, "ts_code": "00700.HK", "name": "騰訊控股",
        "shareholding": "6000000000", "hold_nums": "800", "hold_ratio": "65.10",
    }


def detail(day):
    return {
        "trade_date": day, "ts_code": "00700.HK", "name": "騰訊控股",
        "col_participant_id": "A00003", "col_participant_name": "香港上海滙豐銀行有限公司",
        "col_shareholding": "1500000000", "col_shareholding_percent": "16.20",
    }


class HkCalendarClient:
    """Serve the Hong Kong calendar and CCASS rows only for days that publish."""

    def __init__(self, published):
        self.published = published
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        dataset = profile["id"]
        self.calls.append((dataset, params.copy()))
        if dataset == "hk_tradecal":
            return [{"cal_date": day, "is_open": status, "pretrade_date": None}
                    for day, status in HK_DAYS.items()
                    if params["start_date"] <= day <= params["end_date"]]
        day = params["trade_date"]
        if day not in self.published:
            return []
        return [(summary if dataset == "ccass_hold" else detail)(day)]


class CcassHkCalendarTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profiles = load_profiles()

    def setUp(self):
        self.reset_store()

    def reset_store(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()

    def load_calendars(self):
        self.store.commit_partition(self.profiles["trade_cal"], "trade_cal", {}, [
            {"exchange": "SSE", "cal_date": day, "is_open": status} for day, status in SSE_DAYS.items()
        ])
        self.store.commit_partition(self.profiles["hk_tradecal"], "hk_tradecal", {}, [
            {"cal_date": day, "is_open": status} for day, status in HK_DAYS.items()
        ])

    def collect(self, client, dataset_id, *, mode="history"):
        profiles = {key: self.profiles[key] for key in ("hk_tradecal", dataset_id)}
        return run_ingestion(
            self.store, profiles, ["hk_tradecal", dataset_id], client=client,
            mode=mode, start="2025-10-01", end="2025-10-03", today="2025-10-04",
        )

    def ccass_calls(self, client, dataset_id):
        return [params["trade_date"] for dataset, params in client.calls if dataset == dataset_id]

    def test_profiles_follow_the_hong_kong_calendar_and_keep_their_keys(self):
        for dataset_id, key in (("ccass_hold", ["trade_date", "ts_code"]),
                                ("ccass_hold_detail", ["trade_date", "ts_code", "col_participant_id"])):
            with self.subTest(dataset_id=dataset_id):
                profile = self.profiles[dataset_id]
                request = profile["request"]
                self.assertEqual(request["calendar_dataset"], "hk_tradecal")
                self.assertNotIn("exchange", request)
                self.assertEqual(profile["key"], key)
                policy = table_schedule_policy(profile)
                self.assertEqual((policy["calendar"], policy["exchange"]), ("hk_tradecal", None))

    def test_days_open_in_hong_kong_but_closed_in_shanghai_are_planned(self):
        self.load_calendars()
        for dataset_id in CCASS_TABLES:
            with self.subTest(dataset_id=dataset_id):
                partitions = plan_partitions(
                    self.store, self.profiles[dataset_id], mode="history", today=date(2025, 10, 4),
                    start=date(2025, 10, 1), end=date(2025, 10, 3),
                )
                self.assertEqual([p.params["trade_date"] for p in partitions], ["20251002", "20251003"])

    def test_hong_kong_only_days_are_collected_after_the_calendar(self):
        for dataset_id in CCASS_TABLES:
            with self.subTest(dataset_id=dataset_id):
                self.reset_store()
                client = HkCalendarClient({"20251002", "20251003"})
                report = self.collect(client, dataset_id)
                self.assertEqual(report["status"], "complete", report)
                self.assertEqual(client.calls[0][0], "hk_tradecal")
                self.assertEqual(self.ccass_calls(client, dataset_id), ["20251002", "20251003"])
                rows = self.store.query_rows(self.profiles[dataset_id], limit=10)["rows"]
                self.assertEqual(sorted(row["trade_date"] for row in rows), ["20251002", "20251003"])

    def test_unpublished_open_day_is_saved_empty_and_not_retried(self):
        for dataset_id in CCASS_TABLES:
            with self.subTest(dataset_id=dataset_id):
                self.reset_store()
                report = self.collect(HkCalendarClient({"20251002"}), dataset_id)
                self.assertEqual(report["status"], "complete", report)
                states = {item["params"]["trade_date"]: item["status"]
                          for item in self.store.list_partitions(dataset_id)}
                self.assertEqual(states, {"20251002": "complete", "20251003": "empty"})

                retry = HkCalendarClient({"20251002"})
                report = self.collect(retry, dataset_id)
                self.assertEqual(report["status"], "complete", report)
                self.assertEqual(self.ccass_calls(retry, dataset_id), [])


if __name__ == "__main__":
    unittest.main()
