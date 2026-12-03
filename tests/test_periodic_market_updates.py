import unittest
from datetime import datetime
from unittest.mock import patch

from financedb.catalog import load_profiles
from financedb.ingest import IngestError, SHANGHAI, run_ingestion
from financedb.storage import Store


class Clock(datetime):
    current = None

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


class PeriodicMarketUpdateTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.calls = []
        self.fail_once = None
        profiles = load_profiles()
        self.profiles = {}
        for dataset, code in (("weekly", "000001.SZ"), ("monthly", "000001.SZ"),
                              ("index_monthly", "000001.SH")):
            profile = profiles[dataset]
            request = dict(profile["request"], fixed_codes=[code])
            request.pop("code_source")
            self.profiles[dataset] = dict(profile, request=request)

    def query(self, profile, params, *, cancelled=None):
        dataset = profile["id"]
        self.calls.append((dataset, dict(params)))
        if self.fail_once == dataset:
            self.fail_once = None
            raise IngestError("fixture failure")
        return [{"ts_code": params["ts_code"], "trade_date": params["end_date"], "close": "10"}]

    def run_at(self, dataset, when, **kwargs):
        Clock.current = datetime.fromisoformat(when).replace(tzinfo=SHANGHAI)
        options = {"client": self, "mode": "incremental"} | kwargs
        with patch("financedb.ingest.datetime", Clock):
            return run_ingestion(self.store, self.profiles, [dataset], **options)["datasets"][0]

    def test_monthly_reuses_completed_calendar_month_after_cutoff(self):
        first = self.run_at("monthly", "2026-11-30T21:29:59")
        self.assertEqual(first["status"], "complete", first)
        self.assertEqual(self.calls[-1][1]["end_date"], "20261031")

        second = self.run_at("monthly", "2026-11-30T21:30:00")
        self.assertEqual(second["status"], "complete", second)
        self.assertEqual(self.calls[-1][1]["end_date"], "20261130")

        repeated = self.run_at("monthly", "2026-12-02T22:00:00")
        self.assertEqual(repeated["status"], "complete", repeated)
        self.assertEqual(repeated["skipped"], 1)
        self.assertEqual(len(self.calls), 2)

    def test_weekly_uses_closed_friday_and_retries_failed_partition(self):
        self.fail_once = "weekly"
        first = self.run_at("weekly", "2026-12-04T21:29:59")
        self.assertEqual(first["status"], "failed", first)
        self.assertEqual(self.calls[-1][1]["end_date"], "20261127")

        retry = self.run_at("weekly", "2026-12-04T21:29:59")
        self.assertEqual(retry["status"], "complete", retry)
        self.assertEqual(self.calls[0], self.calls[1])

        second = self.run_at("weekly", "2026-12-04T21:30:00")
        self.assertEqual(second["status"], "complete", second)
        self.assertEqual(self.calls[-1][1]["end_date"], "20261204")

        repeated = self.run_at("weekly", "2026-12-06T12:00:00")
        self.assertEqual(repeated["skipped"], 1)
        self.assertEqual(len(self.calls), 3)

    def test_index_monthly_window_covers_last_trading_day_before_weekend_month_end(self):
        result = self.run_at("index_monthly", "2026-06-01T21:30:00")
        self.assertEqual(result["status"], "complete", result)
        _, params = self.calls[-1]
        self.assertEqual(params["end_date"], "20260531")
        self.assertLessEqual(params["start_date"], "20260529")

    def test_explicit_ranges_and_table_refresh_use_original_window(self):
        first = self.run_at("monthly", "2026-12-03T22:00:00",
                            start="2026-12-01", end="2026-12-02")
        self.assertEqual(first["status"], "complete", first)
        self.assertEqual(self.calls[-1][1]["end_date"], "20261202")

        history = self.run_at("monthly", "2026-12-03T22:00:00", mode="history",
                              start="2026-12-01", end="2026-12-03")
        self.assertEqual(history["status"], "complete", history)
        self.assertEqual(self.calls[-1][1]["end_date"], "20261203")

        refresh = self.run_at("monthly", "2026-12-03T22:00:00", refresh_dataset="monthly",
                              start="2026-12-01", end="2026-12-02")
        self.assertEqual(refresh["status"], "complete", refresh)
        self.assertEqual(self.calls[-1][1]["end_date"], "20261202")
        self.assertEqual(len(self.calls), 3)


if __name__ == "__main__":
    unittest.main()
