import os
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from financedb.catalog import load_profiles
from financedb.ops import ACTIVE, JobManager, full_offline_member, historical_table, runnable


DATASETS = ("hk_tradecal", "hk_basic", "ccass_hold", "ccass_hold_detail")


class FullOfflineExclusionTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.url = f"sqlite:///{tmp.name}/full_offline.sqlite3"
        environment = patch.dict(os.environ, {"TUSHARE_TOKEN": ""})
        environment.start()
        self.addCleanup(environment.stop)
        registry = load_profiles()
        self.profiles = {key: registry[key] for key in DATASETS}
        patched = patch("financedb.ops.load_profiles", return_value=self.profiles)
        patched.start()
        self.addCleanup(patched.stop)
        self.calls = []
        self.lock = Lock()

    def runner(self, store, profiles, datasets, *, progress, mode=None, **kwargs):
        with self.lock:
            self.calls.append((mode, tuple(datasets)))
        for dataset in datasets:
            progress({"event": "dataset_started", "dataset_id": dataset})
            progress({"event": "dataset_finished", "dataset_id": dataset, "status": "complete",
                      "planned": 1, "completed": 1})
        return {"status": "complete"}

    def manager(self):
        manager = JobManager(self.url, client_factory=lambda token: object(), runner=self.runner)
        self.addCleanup(manager.close)
        manager.set_token("synthetic-full-offline-token")
        return manager

    def finish(self, manager, job_id):
        deadline = monotonic() + 4
        while monotonic() < deadline:
            record = next((item for item in manager.state()["history"] if item["id"] == job_id), None)
            if record and record["status"] not in ACTIVE:
                return record
            sleep(0.02)
        self.fail(f"job {job_id} did not finish: {manager.state()['history']}")

    def test_ccass_hold_detail_keeps_backfill_and_incremental_but_leaves_full_offline(self):
        profile = self.profiles["ccass_hold_detail"]
        self.assertIs(profile["full_offline_enabled"], False)
        self.assertTrue(profile.get("offline_enabled", True))
        self.assertFalse(full_offline_member(profile))
        self.assertTrue(historical_table(profile))
        self.assertTrue(runnable(profile, "incremental"))
        self.assertTrue(full_offline_member(self.profiles["ccass_hold"]))

        manager = self.manager()
        self.assertIn("股票数据", manager.state()["full_history_categories"])
        full = manager.start_job(mode="history")
        self.assertTrue(self.finish(manager, full["id"])["is_full"])
        mode, datasets = self.calls[-1]
        self.assertEqual(mode, "history")
        self.assertIn("ccass_hold", datasets)
        self.assertNotIn("ccass_hold_detail", datasets)

        backfill = manager.start_history_backfill(dataset_id="ccass_hold_detail", start="2026-12-01", end="2026-12-02")
        self.finish(manager, backfill["id"])
        self.assertEqual(self.calls[-1][0], "history")
        self.assertIn("ccass_hold_detail", self.calls[-1][1])

        table = manager.start_table_job(dataset_id="ccass_hold_detail")
        self.finish(manager, table["id"])
        self.assertEqual(self.calls[-1][0], "incremental")
        self.assertIn("ccass_hold_detail", self.calls[-1][1])

    def test_full_offline_leaves_out_ccass_detail_fund_gap_and_study_feeds(self):
        profiles = load_profiles()
        excluded = sorted(key for key, profile in profiles.items()
                          if profile.get("full_offline_enabled") is False)
        fund = sorted(key for key, profile in profiles.items() if profile.get("fund_review"))
        self.assertTrue(fund)
        self.assertEqual(excluded, sorted(["ccass_hold_detail", *fund, "etf_tracker_curve", "imf_gold_reserves",
                                           "us_event_calendar", "fed_official_speeches"]))


if __name__ == "__main__":
    unittest.main()
