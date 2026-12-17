"""Workstation-only repair of selected ETF days, with no external connections."""

from datetime import date, datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from financedb.dashboard import TRACKER_CODES
from financedb.ingest import TushareClient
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
        self.enterContext(patch("financedb.tracker_history.datetime", Clock))
        self.minute_calls = []
        self.gaps = set()
        self.denied = False
        self.manager = JobManager(url, client_factory=lambda token: TushareClient(
            token, transport=httpx.MockTransport(self.minutes), attempts=1), realtime_enabled=False)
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

    def minutes(self, request):
        payload = json.loads(request.content)
        self.assertEqual(payload["api_name"], "etf_mins")
        params = payload["params"]
        self.assertEqual(params["freq"], "1min")
        self.minute_calls.append(params)
        if self.denied:
            return httpx.Response(200, json={"code": 2002, "msg": "没有接口权限"})
        fields = payload["fields"].split(",")
        self.assertNotIn("freq", fields)
        code = params["ts_code"]
        first = date.fromisoformat(params["start_date"][:10])
        last = date.fromisoformat(params["end_date"][:10])
        self.assertLess((last - first).days, 31)
        items = []
        for offset in range((last - first).days + 1):
            day = first + timedelta(days=offset)
            if day.weekday() >= 5:
                continue
            for m in (*range(570, 691), *range(781, 901)):
                if (code, day.isoformat()) in self.gaps and m == 574:
                    continue
                row = dict(ts_code=code, trade_time=f"{day} {m // 60:02d}:{m % 60:02d}:00",
                           open=2, high=2, low=2, close=2, vol=100, amount=200)
                items.append([row[k] for k in fields])
        return httpx.Response(200, json={"code": 0, "data": {"fields": fields, "items": items[::-1]}})

    def post_range(self, first, last, codes=None):
        response = self.client.post(URL, json=BODY | {"start": first, "end": last, "codes": codes or []})
        self.assertEqual(response.status_code, 202, response.text)
        return self.finish()

    def finish(self):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            state = self.manager.state()
            job = state["history_backfill"]
            if job and job["status"] not in ACTIVE and not state["active_jobs"]:
                return job
            sleep(.02)
        self.fail("ETF backfill did not finish")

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
        self.assertEqual(leaf["tracker_range"], {"after": "15:05", "codes": 24})
        self.assertFalse(leaf["needs_token"])
        self.assertEqual(leaf["code_list"], {"param": "ts_code"})

    def test_reject_invalid_dates_premarket_and_nonmember_before_scheduling(self):
        Clock.current = Clock.current.replace(minute=4, second=59)
        for delta, msg in (({}, "15:05"), ({"start": "2026-12-16", "end": "2026-12-17"}, "15:05"),
                           ({"start": "2026-12-10", "end": "2026-12-15"}, "Tushare Token"),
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

    def test_december_seventh_uses_minutes_only_on_tencent_date_miss(self):
        self.manager.set_token("fixture")
        job = self.post_range("2026-12-07", "2026-12-07", ["159339.SZ"])
        self.assertEqual(job["status"], "complete", job)
        self.assertEqual(self.requests, ["sz159339"])
        self.assertEqual(self.minute_calls, [{"ts_code": "159339.SZ", "freq": "1min",
                                             "start_date": "2026-12-07 09:00:00", "end_date": "2026-12-07 15:05:00"}])
        row = self.manager.store.query_rows(self.manager.profiles[DATASET])["rows"][0]
        self.assertEqual(row["trade_date"], "20261207")
        self.assertEqual(row["source"], "tushare_etf_mins")
        self.assertEqual(float(row["amount_1500"]), 48200)
        self.assertEqual(len(json.loads(row["progress"])), 48)
        self.assertEqual(self.manager.store.row_count("etf_mins"), 0)
        # A Tencent response for a covered day must not spend minute quota.
        self.assertEqual(self.post_range("2026-12-17", "2026-12-17", ["159339.SZ"])["status"], "complete")
        self.assertEqual(len(self.minute_calls), 1)

    def test_range_reuses_calls_skips_holidays_and_retries_only_one_failed_day(self):
        self.manager.set_token("fixture")
        store = self.manager.store
        store.apply_business_rows(self.manager.profiles["trade_cal"],
                                  [{"exchange": "SSE", "cal_date": "20261209", "is_open": "0"}])
        gap = ("510300.SH", "2026-12-07")
        self.gaps.add(gap)
        args = "2026-12-04", "2026-12-14", ["510300.SH", "159339.SZ"]
        first = self.post_range(*args)
        self.assertEqual(first["status"], "partial", first)
        self.assertEqual(len(self.minute_calls), 2)
        self.assertFalse(self.requests)
        self.assertEqual(store.row_count(DATASET), 11)
        self.gaps.clear()
        self.minute_calls.clear()
        second = self.post_range(*args)
        self.assertEqual(second["status"], "complete", second)
        self.assertEqual(self.minute_calls, [{"ts_code": gap[0], "freq": "1min",
                                             "start_date": "2026-12-07 09:00:00", "end_date": "2026-12-07 15:05:00"}])
        self.assertEqual(store.row_count(DATASET), 12)
        self.assertEqual(self.post_range(*args)["status"], "complete")
        self.assertEqual(len(self.minute_calls), 1)

    def test_large_range_preserves_complete_tencent_rows_and_does_not_store_raw_minutes(self):
        self.manager.set_token("fixture")
        funds = ["510300.SH"]
        self.assertEqual(self.post_range("2026-12-17", "2026-12-17", funds)["status"], "complete")
        job = self.post_range("2026-11-02", "2026-12-17", funds)
        self.assertEqual(job["status"], "complete", job)
        self.assertEqual(len(self.minute_calls), 2)
        self.assertEqual(self.minute_calls[-1]["end_date"], "2026-12-16 15:05:00")
        self.assertEqual(self.requests, ["sh510300"])
        store = self.manager.store
        self.assertEqual(store.row_count(DATASET), 34)
        self.assertEqual(store.row_count("etf_mins"), 0)
        self.assertEqual(store.query_rows(self.manager.profiles[DATASET])["rows"][0]["source"], "tencent")

    def test_permission_error_does_not_mark_empty_days_complete(self):
        self.manager.set_token("fixture")
        self.denied = True
        job = self.post_range("2026-12-03", "2026-12-07", ["510300.SH"])
        self.assertEqual(job["status"], "failed", job)
        self.assertEqual(len(self.minute_calls), 1)
        self.assertEqual(self.manager.store.row_count(DATASET), 0)
        self.assertFalse(self.requests)
