"""Dashboard tests use a mock public API and an isolated SQLite cache."""

from datetime import date, datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

import httpx
from fastapi.testclient import TestClient

from financedb.dashboard import create_dashboard
from financedb.dashboard_calendars import PREFIX
from financedb.dashboard_tracker_backfill import BEIJING, DATASET, FIELDS, KEY, LIVE_KEY
from financedb.tracker_curves import HISTORY, WORKING
from financedb.tracker_grid import TUSHARE_SOURCE


DAY = "20261217"
SH, SZ = "510300.SH", "159919.SZ"
FIRST = [round(i / 48, 7) for i in range(1, 49)]
SECOND = [round((i / 48) ** 2, 7) for i in range(1, 49)]
NOW = datetime(2026, 12, 17, 16, tzinfo=BEIJING)


def curve(code=SH, day=DAY, points=FIRST, **extra):
    return dict(ts_code=code, trade_date=day, progress=json.dumps(points), amount_1500="1250000",
                source="tencent", collected_at=NOW.isoformat()) | extra


def partial(code=SH, slots=24, day=DAY, **extra):
    return curve(code, day, {"amounts_yuan": list(range(1, slots + 1))},
                 amount_1500=None, source="tencent_live", collected_at="2026-12-17T11:31:00+08:00") | extra


class TrackerBackfillTest(unittest.TestCase):
    def setUp(self):
        self.cache = Path(self.enterContext(TemporaryDirectory())) / "fixture.sqlite3"
        self.catalog = {DATASET: dict(id=DATASET, code_field="ts_code", date_field="trade_date",
                                      max_date="2026-12-17", row_count=1)}
        self.pages = [[curve()]]
        self.today = NOW.date()
        self.status = 200
        self.requests = []
        self.http = self.enterContext(httpx.Client(base_url="https://api.example.test",
                                                  transport=httpx.MockTransport(self.respond)))

    def respond(self, request):
        self.requests.append(request.url)
        self.assertEqual(request.headers["X-API-Key"], "dummy-key")
        if request.url.path == "/v1/datasets":
            return httpx.Response(self.status, json={"datasets": list(self.catalog.values())})
        self.assertEqual(request.url.path, f"/v1/datasets/{DATASET}/rows")
        params = request.url.params
        self.assertNotIn("code", params)
        self.assertEqual(params["fields"], FIELDS)
        self.assertEqual(params["end"], self.today.strftime("%Y%m%d"))
        self.assertLessEqual(date.fromisoformat(params["start"]), self.today - timedelta(days=45))
        page = int(params.get("cursor", "0"))
        reply = self.pages[page]
        if isinstance(reply, int):
            return httpx.Response(reply, json={"message": "internal-error"})
        cursor = str(page + 1) if page + 1 < len(self.pages) else None
        return httpx.Response(200, json={"rows": reply, "next_cursor": cursor})

    def dashboard(self):
        origin = "https://dashboard.example.test"
        app = create_dashboard(origin=origin, api_url=str(self.http.base_url), api_key="dummy-key",
                               cache_path=self.cache, refresh_seconds=0, request_interval=0, client=self.http)
        return TestClient(app, base_url=origin)

    def read(self, browser):
        calls = len(self.requests)
        payload = browser.get("/api/tracker")
        self.assertEqual(payload.status_code, 200)
        self.assertNotIn("dummy-key", payload.text)
        self.assertNotIn("internal-error", payload.text)
        self.assertEqual(len(self.requests), calls)
        return payload.json()

    def sync(self, browser, now=NOW):
        service = browser.app.state.service
        service.today = lambda: self.today
        service.clock = lambda: datetime.combine(self.today, now.timetz()).timestamp()
        self.assertEqual(service.refresh(), self.status == 200)
        return self.read(browser)

    def test_live_rows_show_only_today_at_the_latest_confirmed_grid(self):
        self.pages = [[partial(), partial(SZ, 23), partial(day="20261216", collected_at="2026-12-16T12:10:00+08:00")]]
        noon = NOW.replace(hour=12)
        with self.dashboard() as browser:
            service = browser.app.state.service
            result = self.sync(browser, noon)
            self.assertEqual(result["intraday"], dict(day=DAY, through="11:30", slots=24, count=1,
                                                       total=24, closed=False, stale=False))
            self.assertNotIn("amounts_yuan", json.dumps(result))
            self.assertNotIn("curveWarning", result)
            self.assertFalse(result["curves"])
            self.assertFalse(service.cache.rows(KEY))
            status = browser.get("/api/status").json()
            info = status["trackerDatasets"][DATASET]
            self.assertFalse(status["trackerIntraday"])
            self.assertEqual(info["intraday"], result["intraday"])
            self.assertIsNone(info["last_day"])
            self.pages = [[partial(SZ)]]
            self.assertEqual(self.sync(browser, noon)["intraday"]["count"], 2)
            self.pages = [[partial(slots=23)]]
            self.assertEqual(self.sync(browser, noon)["intraday"]["count"], 2)
            self.pages = [[partial(slots=25, collected_at="2026-12-17T13:06:00+08:00")], 503]
            failed = self.sync(browser, NOW.replace(hour=13, minute=20))
            self.assertTrue(failed["curveWarning"])
            self.assertTrue(failed["intraday"]["stale"])
            self.assertEqual(failed["intraday"]["through"], "11:30")
        with self.dashboard() as browser:
            self.assertNotIn("intraday", self.read(browser))
            self.assertEqual(self.sync(browser)["intraday"]["count"], 2)
            self.today += timedelta(days=1)
            self.assertNotIn("intraday", self.read(browser))
            self.pages = [[partial()]]
            updated = self.sync(browser)
            self.assertNotIn("intraday", updated)
            self.assertNotIn("curveWarning", updated)
            self.assertFalse(updated["curves"])
            self.assertFalse(browser.app.state.service.cache.snapshot(LIVE_KEY))

    def test_live_close_is_not_a_backfill_and_local_complete_still_wins(self):
        with self.dashboard() as browser:
            self.pages = [[partial(), partial(SZ)]]
            self.sync(browser, NOW.replace(hour=12))
            self.pages = [[curve(source="tencent_live"), curve(SZ, source="tencent_live"),
                           curve(SZ, day="20261216")]]
            result = self.sync(browser)
            self.assertEqual(result["intraday"], dict(day=DAY, through="15:00", slots=48, count=2,
                                                       total=24, closed=True, stale=False))
            self.assertEqual(result["automatic"], {DAY: ["159919", "510300"]})
            self.assertEqual(result["backfilled"], {"20261216": ["159919"]})
            browser.app.state.service.tracker_curves = Mock()
            browser.app.state.service.tracker_curves.data.return_value = {DAY: {"510300": SECOND}}
            merged = self.read(browser)
            self.assertEqual(merged["curves"][DAY], {"510300": SECOND, "159919": FIRST})
            self.assertEqual(merged["automatic"], {DAY: ["159919"]})
            self.assertEqual(merged["intraday"]["count"], 2)
            self.pages = [[curve(SZ, points=SECOND)]]
            repaired = self.sync(browser)
            self.assertEqual(repaired["intraday"]["count"], 1)
            self.assertNotIn("automatic", repaired)
            self.assertEqual(repaired["backfilled"][DAY], ["159919"])

    def test_invalid_partial_or_revoked_access_cannot_publish_live_coverage(self):
        bad = [partial(slots=0), partial(slots=48), partial(source="tencent"), partial(amount_1500=1),
               partial(collected_at="2026-12-17T11:29:00+08:00"), partial(collected_at="2026-12-17T11:31:00"),
               partial(day="20261216"), partial(progress='{"amounts_yuan":[2,1]}'),
               curve(source="tencent_live", collected_at="2026-12-17T15:04:00+08:00"),
               curve(day="20261216", source="tencent_live"), partial(SZ, 3), partial(SZ, 4)]
        with self.dashboard() as browser:
            self.pages = [bad]
            invalid = self.sync(browser)
            self.assertNotIn("intraday", invalid)
            self.assertFalse(invalid["curves"])
            self.assertTrue(invalid["curveWarning"])
            for status in (403, 422):
                self.pages = [[partial(), curve(SZ, day="20261216")]]
                self.assertIn("intraday", self.sync(browser))
                self.pages = [[partial()], status]
                denied = self.sync(browser)
                self.assertNotIn("intraday", denied)
                self.assertFalse(denied["curves"])
                self.assertFalse(browser.app.state.service.cache.snapshot(LIVE_KEY))
            self.pages = [[partial()]]
            self.assertIn("intraday", self.sync(browser))
            self.catalog[DATASET]["visible_fields"] = ["ts_code", "trade_date"]
            self.assertNotIn("intraday", self.sync(browser))

    def test_whole_curves_merge_without_modifying_live_samples_or_working_day(self):
        self.pages = [[curve(), curve(SZ)], [curve(SH, "20261216")]]
        with self.dashboard() as browser:
            service = browser.app.state.service
            service.tracker_curves = Mock()
            local = {DAY: {"510300": SECOND}}
            service.tracker_curves.data.return_value = local
            service.cache.save_snapshot(HISTORY, local)
            service.cache.save_snapshot(WORKING, {"day": DAY, SZ: {"points": [None, 1, 2]}})
            self.assertFalse(self.read(browser)["curves"])
            payload = self.sync(browser)
            self.assertEqual(len(self.requests), 3)
            self.assertEqual(payload["curves"][DAY], {"510300": SECOND, "159919": FIRST})
            self.assertEqual(payload["backfilled"], {DAY: ["159919"], "20261216": ["510300"]})
            self.assertEqual(service.cache.snapshot(HISTORY), local)
            self.assertEqual(service.cache.snapshot(WORKING)[SZ]["points"], [None, 1, 2])
            self.assertNotIn("159919", local[DAY])
            service.tracker_curves.data.return_value = {DAY: {"510300": SECOND, "159919": SECOND}}
            updated = self.read(browser)
            self.assertNotIn(DAY, updated["backfilled"])
            self.assertEqual(updated["curves"][DAY]["159919"], SECOND)

    def test_tushare_fills_older_days_and_counts_as_a_manual_repair(self):
        prior = "20261207"
        self.pages = [[curve(day=prior, source=TUSHARE_SOURCE), curve(SZ, day=prior, source=TUSHARE_SOURCE)],
                      [curve(source="tencent_live")]]
        with self.dashboard() as browser:
            service = browser.app.state.service
            service.tracker_curves = Mock()
            service.tracker_curves.data.return_value = {prior: {"510300": SECOND}}
            result = self.sync(browser)
            self.assertNotIn("curveWarning", result)
            self.assertEqual(result["curves"][prior], {"510300": SECOND, "159919": FIRST})
            self.assertEqual(result["backfilled"], {prior: ["159919"]})
            self.assertEqual(result["automatic"], {DAY: ["510300"]})
            self.assertEqual(result["intraday"]["count"], 1)
            self.catalog[DATASET]["visible_fields"] = ["ts_code", "trade_date"]
            denied = self.sync(browser)
            self.assertNotIn("backfilled", denied)
            self.assertNotIn("159919", denied["curves"].get(prior, {}))
            self.assertFalse(service.cache.rows(KEY))

    def test_tushare_rows_cannot_publish_intraday_or_early_close_data(self):
        self.pages = [[partial(source=TUSHARE_SOURCE),
                       curve(source=TUSHARE_SOURCE, collected_at="2026-12-17T15:05:00+08:00"),
                       curve(day="20261216", points=FIRST[:-1], source=TUSHARE_SOURCE),
                       curve(day="20261213", source=TUSHARE_SOURCE)]]
        with self.dashboard() as browser:
            invalid = self.sync(browser, NOW.replace(hour=15, minute=4, second=59))
            self.assertTrue(invalid["curveWarning"])
            self.assertFalse(invalid["curves"])
            self.assertNotIn("intraday", invalid)
            self.pages = [[curve(source=TUSHARE_SOURCE, collected_at="2026-12-17T15:05:00+08:00")]]
            closed = self.sync(browser, NOW.replace(hour=15, minute=5))
            self.assertNotIn("intraday", closed)
            self.assertEqual(closed["backfilled"], {DAY: ["510300"]})

    def test_same_max_date_correction_retries_and_recovered_history(self):
        with self.dashboard() as browser:
            self.assertEqual(self.sync(browser)["curves"][DAY], {"510300": FIRST})
            self.pages = [[curve(points=SECOND), curve(SZ, "20261215")]]
            expected = self.sync(browser)
            self.assertEqual(expected["curves"], {DAY: {"510300": SECOND}, "20261215": {"159919": FIRST}})
            self.pages = [[curve()], 503]
            failed = self.sync(browser)
            self.assertEqual(failed["curves"], expected["curves"])
            self.assertTrue(failed["curveWarning"])
            self.assertFalse(browser.get("/api/status").json()["trackerIntraday"])
        with self.dashboard() as browser:
            self.assertFalse(self.read(browser)["curves"])
            self.pages = [[]]
            retried = self.sync(browser)
            self.assertEqual(retried["curves"], expected["curves"])
            self.assertTrue(retried["curveWarning"])
            self.pages = [[curve(SZ)]]
            self.assertNotIn("curveWarning", self.sync(browser))
            info = browser.get("/api/status").json()["trackerDatasets"][DATASET]
            self.assertTrue(info["granted"])
            self.assertEqual(info["last_day"], "2026-12-17")
            self.assertIsNone(info["error"])
            self.today += timedelta(days=65)
            self.pages = [[]]
            self.assertFalse(self.sync(browser)["curves"])

    def test_rejects_unknown_codes_bad_clocks_holidays_malformed_and_conflicting_days(self):
        invalid = [
            curve("999999.SH"), curve("510300.SZ"), curve(day="20261218"), curve(day="20261213"),
            curve(day="20260230"), curve(day="20261214"), curve(source="other"),
            curve(collected_at="2026-12-17T14:59:00+08:00"), curve(collected_at="2026-12-17T16:00:00"),
            curve(collected_at="2026-12-17T19:00:00+08:00"), curve(day="2026-W51-4"),
            curve(amount_1500="NaN"), curve(amount_1500=False), curve(amount_1500=0),
            curve(points=FIRST[:47]), curve(points=[0.5] * 48), curve(points=[0.5, 0.3] + FIRST[2:]),
            curve(points=[None] + FIRST[1:]), curve(points=[True] * 48), curve(progress="not json"),
            curve(points=[-0.001] + FIRST[1:]), curve(points=[1.01] * 47 + [1]), curve(points=["0"] * 47 + [1]),
        ]
        with self.dashboard() as browser:
            service = browser.app.state.service
            service.cache.save_snapshot(PREFIX + "SSE", {"2026-12-14": False})
            self.pages = [invalid + [curve(SZ)]]
            result = self.sync(browser)
            self.assertEqual(result["curves"], {DAY: {"159919": FIRST}})
            self.assertTrue(result["curveWarning"])
            self.pages = [[curve(), curve(SZ, points=SECOND)], [curve(), curve(SZ)]]
            refreshed = self.sync(browser)
            self.assertEqual(refreshed["curves"][DAY], {"510300": FIRST, "159919": FIRST})
            self.assertTrue(refreshed["curveWarning"])
            self.pages = [[curve(points=SECOND), curve(points=SECOND, amount_1500=120)]]
            self.assertEqual(self.sync(browser)["curves"][DAY]["510300"], FIRST)

    def test_grant_and_field_removal_clear_the_backfill_before_another_read(self):
        with self.dashboard() as browser:
            service = browser.app.state.service
            info = self.catalog[DATASET]
            for updates in ({"visible_fields": ["ts_code", "trade_date"]}, {"code_field": None}, {"date_field": None}, None):
                self.catalog[DATASET] = info
                self.assertTrue(self.sync(browser)["curves"])
                self.catalog = {DATASET: info | updates} if updates else {}
                self.requests.clear()
                result = self.sync(browser)
                self.assertEqual(len(self.requests), 1)
                self.assertFalse(result["curves"])
                self.assertNotIn("backfilled", result)
                self.assertFalse(service.cache.rows(KEY))
                self.assertFalse(browser.get("/api/status").json()["trackerDatasets"][DATASET]["granted"])

    def test_rows_and_catalog_authorization_failures_cannot_reveal_cached_curves(self):
        with self.dashboard() as browser:
            for code in (401, 403, 404, 422):
                self.pages = [[curve()]]
                self.assertTrue(self.sync(browser)["curves"])
                self.pages = [[curve(SZ)], code]
                self.assertFalse(self.sync(browser)["curves"])
                self.assertFalse(browser.app.state.service.cache.rows(KEY))
            self.pages = [[curve()]]
            self.assertTrue(self.sync(browser)["curves"])
            self.status = 503
            self.assertTrue(self.sync(browser)["curves"])
            for status in (401, 403, 422):
                self.status = 200
                self.assertTrue(self.sync(browser)["curves"])
                self.status = status
                self.assertFalse(self.sync(browser)["curves"])
        with self.dashboard() as browser:
            self.status = 200
            self.pages = [[curve(), curve(points=SECOND)]]
            self.assertFalse(self.sync(browser)["curves"])
