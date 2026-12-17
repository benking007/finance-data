"""Workstation-only repair of selected ETF days, with no external connections."""

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from financedb.dashboard import TRACKER_CODES
from financedb.ops import ACTIVE, LOCAL_ZONE, JobManager, full_offline_member, runnable
from financedb.tracker_grid import GRID_HHMM
from financedb.web import create_app


DATASET = "etf_tracker_curve"
URL = "/ops/jobs/history-backfill"
BODY = {"dataset_id": DATASET, "start": "2026-12-17", "end": "2026-12-17"}
ORIGIN = "http://127.0.0.1:8765"


class Clock(datetime):
    current = datetime(2026, 12, 17, 15, 5, tzinfo=LOCAL_ZONE)

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


class TrackerBackfillOpsTest(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict("os.environ", {"TUSHARE_TOKEN": ""}))
        Clock.current = datetime(2026, 12, 17, 15, 5, tzinfo=LOCAL_ZONE)
        self.enterContext(patch("financedb.ops.datetime", Clock))
        self.enterContext(patch("financedb.official_tracker_curve.datetime", Clock))
        self.enterContext(patch.object(JobManager, "_watch_schedule", return_value=None))
        self.requests = []
        self.missing = set()
        self.enterContext(patch("financedb.official_sources.OfficialClient._send", side_effect=self.respond))
        url = f"sqlite:///{folder}/temporary.sqlite"
        self.manager = JobManager(url)
        self.addCleanup(self.manager.close)
        app = create_app(url, job_manager=self.manager, accounts_path=str(folder / "users.sqlite"))
        self.client = self.enterContext(TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN},
                                                   client=("127.0.0.1", 49000)))
        self.assertEqual(200, self.client.post("/auth/register", json={
            "username": "test-curve-admin", "password": "local-curve-test-only"}).status_code)

    def respond(self, dataset, method, url, **kwargs):
        self.assertEqual((dataset, method), (DATASET, "GET"))
        code = kwargs["params"]["code"]
        self.requests.append(code)
        points = [f"{t} 2.0 {i} {i*200}" for i, t in enumerate(GRID_HHMM, 1)]
        if code in self.missing:
            del points[0]
        return httpx.Response(200, json={"code": 0, "data": {code: {"data": [{"date": "20261217", "data": points}]}}})

    def finish(self):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            state = self.manager.state()
            job = state["history_backfill"]
            if job and job["status"] not in ACTIVE and not state["active_jobs"]:
                return job
            sleep(.02)
        self.fail("single-day backfill did not finish")

    def test_visible_only_in_manual_backfill_and_matches_tracker_membership(self):
        profile = self.manager.profiles[DATASET]
        self.assertEqual(tuple(profile["request"]["fixed_codes"]), TRACKER_CODES)
        self.assertTrue(runnable(profile, "history"))
        self.assertFalse(full_offline_member(profile))
        self.assertFalse(runnable(profile, "incremental"))
        self.assertFalse(runnable(self.manager.profiles["etf_mins"], "history"))
        for mode in ("sample", "incremental", "history"):
            self.assertNotIn(DATASET, self.manager._selected(None, mode))
        tree = self.client.get("/ops/history-datasets").json()["tree"]
        group = next(entry for entry in tree if entry["title"] == "官方公开数据")
        leaf = next(child for child in group["children"] if child.get("dataset_id") == DATASET)
        self.assertEqual(leaf["single_day"], {"after": "15:05", "codes": 24})
        self.assertFalse(leaf["needs_token"])
        self.assertEqual(leaf["code_list"], {"param": "ts_code"})

    def test_reject_invalid_dates_premarket_and_nonmember_before_scheduling(self):
        Clock.current = Clock.current.replace(minute=4, second=59)
        for delta, msg in (({}, "15:05"), ({"start": "2026-12-16"}, "一个交易日"),
                           ({"start": "2026-12-12", "end": "2026-12-12"}, "周末"),
                           ({"end": "2026-12-18"}, "今天"), ({"codes": ["600000.SH"]}, "标的范围")):
            response = self.client.post(URL, json=BODY | delta)
            self.assertEqual(response.status_code, 422, response.text)
            self.assertIn(msg, response.json()["detail"])
        self.assertFalse(self.requests)

    def test_whole_watchlist_retry_only_missing_code_then_repeat_without_duplication(self):
        self.missing.add("sh510300")
        self.assertEqual(202, self.client.post(URL, json=BODY).status_code)
        first = self.finish()
        self.assertEqual(first["status"], "partial", first)
        self.assertEqual((len(self.requests), self.manager.store.row_count(DATASET)), (24, 23))
        self.requests.clear()
        self.missing.clear()
        self.assertEqual(202, self.client.post(URL, json=BODY).status_code)
        second = self.finish()
        self.assertEqual(second["status"], "complete", second)
        self.assertEqual(self.requests, ["sh510300"])
        self.assertEqual(self.manager.store.row_count(DATASET), 24)
        self.assertEqual(202, self.client.post(URL, json=BODY | {"codes": ["510300.SH"]}).status_code)
        self.assertEqual(self.finish()["status"], "complete")
        self.assertEqual(self.requests, ["sh510300"])
        self.assertEqual(self.manager.store.row_count(DATASET), 24)
