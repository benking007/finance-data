import unittest
from datetime import date, timedelta

from financedb.audit import compare_category
from financedb.catalog import load_profiles
from financedb.ingest import plan_partitions, run_ingestion
from financedb.storage import Store


TODAY = date(2026, 12, 2)
FINANCIALS = ("us_income", "us_balancesheet", "us_cashflow", "us_fina_indicator")


def listing(code, classification, exchange):
    return {"ts_code": code, "classify": classification, "exchange": exchange,
            "list_status": "L", "list_date": "20100101"}


LISTINGS = [
    listing("NASDAQ_EQ", "EQ", "NASDAQ"),
    listing("NYSE_EQ", "EQ", "NYSE"),
    listing("AMEX_EQ", "EQ", "AMEX"),
    listing("OTC_EQ", "EQ", "OTC"),
    listing("NYSE_ADR", "ADR", "NYSE"),
    listing("NYSE_PF", "PF", "NYSE"),
    listing("OTHER_EQ", "EQ", "OTHER"),
    listing("REUSED", "EQ", "OTC"),
    listing("REUSED", "PF", "NASDAQ"),
]
ELIGIBLE = {"NASDAQ_EQ", "NYSE_EQ", "AMEX_EQ"}


class ListAndFinancialsClient:
    workers = 1

    def __init__(self, listings):
        self.listings = listings
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        dataset = profile["id"]
        self.calls.append((dataset, dict(params)))
        if dataset == "us_basic":
            start = params["offset"] - 1
            return self.listings[start:start + params["limit"]]
        return []


class UsIncrementalTest(unittest.TestCase):
    def setUp(self):
        self.profiles = load_profiles()
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()

    def test_daily_and_weekly_financial_windows_use_exchange_and_class_from_same_row(self):
        self.store.commit_partition(self.profiles["us_basic"], "seed", {}, LISTINGS)
        yesterday = TODAY - timedelta(days=1)
        for dataset in FINANCIALS:
            with self.subTest(dataset=dataset):
                profile = self.profiles[dataset]
                daily = list(plan_partitions(self.store, profile, mode="incremental", today=TODAY))
                self.assertEqual({part.code for part in daily}, ELIGIBLE)
                self.assertEqual(len(daily), len(ELIGIBLE))
                self.assertTrue(all(part.start.date() == TODAY - timedelta(days=120)
                                    and part.end.date() == yesterday for part in daily))

                weekly = list(plan_partitions(self.store, profile, mode="incremental", today=TODAY,
                                             start=TODAY - timedelta(days=430), end=yesterday))
                self.assertEqual({part.code for part in weekly}, ELIGIBLE)
                self.assertEqual(len(weekly), 2 * len(ELIGIBLE))
                for code in ELIGIBLE:
                    first, second = [part for part in weekly if part.code == code]
                    self.assertEqual(first.start.date(), TODAY - timedelta(days=430))
                    self.assertEqual(second.start.date(), first.end.date() + timedelta(days=1))
                    self.assertEqual(second.end.date(), yesterday)

                history = list(plan_partitions(self.store, profile, mode="history", today=TODAY,
                                              start=yesterday, end=yesterday))
                self.assertEqual({part.code for part in history}, {row["ts_code"] for row in LISTINGS})

    def test_verified_incremental_and_audit_rosters_use_their_own_verified_data(self):
        profiles = {name: self.profiles[name] for name in ("us_basic", "us_income")}
        self.store.commit_partition(profiles["us_basic"], "local", {}, [listing("ONLY_LOCAL", "EQ", "NYSE")])

        audit_client = ListAndFinancialsClient(LISTINGS)
        status, plan = compare_category(self.store, profiles, profiles, ["us_income"], client=audit_client,
                                        cancelled=lambda: False, notify=lambda event: None)
        self.assertEqual((status, plan), ("complete", []))
        self.assertEqual({params["ts_code"] for name, params in audit_client.calls if name == "us_income"}, ELIGIBLE)

        ingest_client = ListAndFinancialsClient(LISTINGS)
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        result = run_ingestion(self.store, profiles, profiles, client=ingest_client, mode="incremental", today=TODAY)
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual({params["ts_code"] for name, params in ingest_client.calls if name == "us_income"}, ELIGIBLE)

    def test_adjusted_daily_incremental_skips_a_confirmed_closed_us_trading_day(self):
        start = date(2026, 11, 27)
        end = date(2026, 11, 28)
        self.store.commit_partition(self.profiles["us_tradecal"], "calendar", {}, [
            {"cal_date": "20261127", "is_open": "1"},
            {"cal_date": "20261128", "is_open": "0"},
        ])
        profile = self.profiles["us_daily_adj"]
        incremental = list(plan_partitions(self.store, profile, mode="incremental", today=TODAY, start=start, end=end))
        self.assertEqual({part.params["trade_date"] for part in incremental}, {"20261127"})
        self.assertEqual({part.params["exchange"] for part in incremental}, {"NAS", "NYS", "OTC"})


if __name__ == "__main__":
    unittest.main()
