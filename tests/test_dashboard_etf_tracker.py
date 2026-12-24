"""Small public-API fixtures only. No access to business databases or external quotes."""
from contextlib import closing
from datetime import date, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

import httpx
from fastapi.testclient import TestClient

from financedb.dashboard import DashboardService, TRACKER_CODES, create_dashboard
from financedb.dashboard_calendars import PREFIX
from financedb.dashboard_data import SeriesCache
from financedb.dashboard_etf_tracker import tracker_history, tracker_specs


TODAY = date(2026, 12, 16)
SH = "510300.SH"
SZ = "159919.SZ"


class TrackerHistoryTest(unittest.TestCase):
    def setUp(self):
        self.cache = self.enterContext(closing(SeriesCache(":memory:")))
        self.client = Mock()
        self.epoch = 1_800_000_000
        self.service = DashboardService(self.client, self.cache, today=lambda: TODAY, clock=lambda: self.epoch)
        self.service.catalog = {
            "fund_daily": {"max_date": "2026-12-15"},
            "etf_share_size": {"max_date": "2026-12-15"},
            "index_daily": {"max_date": "2026-12-15"},
        }

    def put(self, key, items):
        self.cache.replace_rows(key, [(day, str(i), row) for i, (day, row) in enumerate(items)],
                                since="2000-01-01", keep_from="2000-01-01")

    def test_bounded_per_code_specs_and_no_requests_for_unchanged_catalog(self):
        def public_rows(dataset, *, code, fields, start, end):
            self.assertIn(code, (SH, SZ))
            self.assertIn("trade_date", fields)
            self.assertEqual(start, "20251115")
            if dataset == "fund_daily":
                data = {"amount": 3_927_040, "close": 4.071, "pct_chg": 0.15}
            else:
                self.assertEqual(dataset, "etf_share_size")
                self.assertIn("nav", fields.split(","))
                data = {"total_share": "5993239", "nav": "4.074", "exchange": "SSE" if code == SH else "SZSE"}
            return [dict(data, trade_date="20261215", ts_code=c) for c in (SH, SZ, "000000.SZ")]

        self.client.rows.side_effect = public_rows
        specs = tracker_specs((SH, SZ, SH))
        self.assertEqual(len(specs), 4)
        for spec in specs:
            self.service._sync(spec)
        self.assertEqual(self.client.rows.call_count, 4)
        self.epoch += 600
        for spec in specs:
            self.service._sync(spec)
        self.assertEqual(self.client.rows.call_count, 4)
        history = tracker_history(self.service, (SH, SZ))
        self.assertEqual(self.client.rows.call_count, 4)
        self.assertEqual(history["daily"]["510300"],
                         [{"date": "20261215", "close": 4.071, "pct": 0.15, "amount_yi": 39.2704}])
        self.assertEqual(history["shares_history"], {"20261215": {"510300": 599.3239, "159919": 599.3239}})
        self.assertEqual(history["nav_history"], {"20261215": {"510300": 4.074, "159919": 4.074}})
        self.assertFalse(history["warnings"])
        self.assertEqual(history["latest_daily_date"], "20261215")
        self.assertEqual(history["latest_share_date"], "20261215")
        self.assertEqual(history["permissions"], {"fund_daily": True, "etf_share_size": True})

    def test_existing_cache_loads_nav_and_older_turnover_without_a_new_trade_date(self):
        daily, shares = tracker_specs((SH,))
        day = "2026-12-15"
        self.put(daily.key, [(day, {"ts_code": SH, "amount": 3904000})])
        self.put(shares.key, [(day, {"ts_code": SH, "total_share": 12000})])

        def fetch(dataset, **kwargs):
            self.assertEqual(kwargs["start"], "20251115")
            if dataset == "fund_daily":
                return [{"ts_code": SH, "trade_date": "20260210", "amount": 520000}]
            return [{"ts_code": SH, "trade_date": "20261215", "total_share": 12000, "nav": "3.75"}]

        self.client.rows.side_effect = fetch
        for spec in (daily, shares):
            self.service._sync(spec)
        enriched = tracker_history(self.service, [SH])
        self.assertEqual(enriched["shares_history"], {"20261215": {"510300": 1.2}})
        self.assertEqual(enriched["nav_history"], {"20261215": {"510300": 3.75}})
        self.assertEqual([b["date"] for b in enriched["daily"]["510300"]], ["20260210", "20261215"])
        self.assertEqual(self.client.rows.call_count, 2)

    def test_fractional_coverage_missing_day_and_overlap_with_live_etf_cache(self):
        self.put("tracker:shares:" + SH, [
            ("2026-12-11", {"ts_code": SH, "total_share": 12000}),
            ("2026-12-15", {"ts_code": SH, "total_share": 9000, "nav": 4.00}),
        ])
        self.put("flow:etf", [
            ("2026-12-11", {"ts_code": "510000.SH", "total_share": 1230000}),
            ("2026-12-15", {"ts_code": SH, "total_share": 15000, "exchange": "SSE"}),
            ("2026-12-15", {"ts_code": SZ, "total_share": 10800, "exchange": "SSE"}),
        ])
        self.put("close:sse", [("2026-12-14", {"close": 3480})])
        result = tracker_history(self.service, [SH, SZ])
        self.assertFalse(result["calendar_verified"])
        self.assertEqual(result["sessions"], ["20261211", "20261214", "20261215"])
        self.assertEqual(result["shares_history"], {"20261211": {"510300": 1.2}, "20261215": {"510300": 1.5}})
        self.assertEqual(result["nav_history"], {})
        self.assertTrue(any("1/2" in m for m in result["warnings"]))

    def test_older_shared_cache_cannot_overwrite_a_later_correction(self):
        day = "2026-12-15"
        self.put("flow:etf", [(day, {"ts_code": SH, "total_share": 12000, "nav": 3.12})])
        self.put("tracker:shares:" + SH, [(day, {"ts_code": SH, "total_share": 14500, "nav": 3.21})])
        self.cache.set_state("flow:etf", attempted_at=10, seen_max=day)
        self.cache.set_state("tracker:shares:" + SH, attempted_at=20, seen_max=day)
        result = tracker_history(self.service, [SH])
        self.assertEqual(result["shares_history"]["20261215"]["510300"], 1.45)
        self.assertEqual(result["nav_history"]["20261215"]["510300"], 3.21)
        self.cache.set_state("flow:etf", attempted_at=30, seen_max=day)
        result = tracker_history(self.service, [SH])
        self.assertEqual(result["shares_history"]["20261215"]["510300"], 1.2)
        self.assertEqual(result["nav_history"]["20261215"]["510300"], 3.12)

    def test_benchmark_uses_only_authorized_hs300_closes_in_the_tracker_window(self):
        self.put("close:hs300", [
            ("2025-11-14", {"close": 4000}),
            ("2026-10-07", {"close": "4095.9", "ts_code": "000300.SH"}),
            ("2026-12-14", {"close": 4098, "ts_code": "000001.SH"}),
            ("2026-12-15", {"close": "NaN"}),
            ("2026-12-16", {"close": 4100}),
            ("2026-12-17", {"close": 4104}),
        ])
        result = tracker_history(self.service, [SH])
        self.assertEqual(result["hs300"], {"20261007": 4095.9, "20261216": 4100})
        self.assertEqual(result["sessions"], ["20261007", "20261216"])
        self.service.catalog["index_daily"]["visible_fields"] = ["ts_code", "trade_date"]
        self.assertFalse(tracker_history(self.service, [SH])["hs300"])
        del self.service.catalog["index_daily"]
        self.assertFalse(tracker_history(self.service, [SH])["hs300"])
        self.client.rows.assert_not_called()

    def test_share_revocation_hides_both_caches_even_with_index_still_granted(self):
        self.put("tracker:shares:" + SH, [("2026-12-15", {"ts_code": SH, "total_share": 9000})])
        self.put("flow:etf", [("2026-12-15", {"ts_code": SH, "total_share": 9000})])
        self.put("tracker:daily:" + SH, [("2026-12-15", {"ts_code": SH, "amount": 150000})])
        del self.service.catalog["etf_share_size"]
        self.service.catalog["fund_daily"]["code_field"] = None
        result = tracker_history(self.service, (SH,))
        self.assertFalse(result["daily"] or result["shares_history"])
        self.assertFalse(any(result["permissions"].values()))
        self.assertIsNone(result["latest_share_date"])
        self.assertIsNone(result["latest_daily_date"])

    def test_numeric_guardrails_and_valid_zero(self):
        rows = [
            ("2025-11-14", {"ts_code": SH, "amount": 990}),
            ("2026-01-05", {"ts_code": SH, "amount": 360}),
            ("2026-12-09", {"ts_code": SH, "amount": "NaN"}),
            ("2026-12-10", {"ts_code": SH, "amount": True}),
            ("2026-12-11", {"ts_code": SH, "amount": -1}),
            ("2026-12-14", {"ts_code": SZ, "amount": 150_000}),
            ("2026-12-15", {"ts_code": SH, "amount": "0", "pct_chg": "0.0", "close": "Inf"}),
            ("2026-12-17", {"ts_code": SH, "amount": 400_000}),
        ]
        self.put("tracker:daily:" + SH, rows)
        self.put("tracker:shares:" + SH, [
            ("2026-12-14", {"ts_code": SH, "total_share": -860}),
            ("2026-12-15", {"ts_code": SH, "total_share": "Infinity"}),
        ])
        result = tracker_history(self.service, [SH])
        self.assertEqual(result["daily"], {"510300": [
            {"date": "20260105", "amount_yi": .0036, "pct": None, "close": None},
            {"date": "20261215", "amount_yi": 0, "pct": 0, "close": None},
        ]})
        self.assertFalse(result["shares_history"])
        json.dumps(result, allow_nan=False)

    def test_official_calendar_includes_intervening_holes_and_excludes_holidays(self):
        calendar = {(TODAY - timedelta(days=i)).isoformat(): (TODAY - timedelta(days=i)).weekday() < 5
                    for i in range(400)}
        calendar["2026-10-01"] = False
        self.put("tracker:daily:" + SH, [("2026-10-01", {"ts_code": SH, "amount": 400})])
        self.cache.save_snapshot(PREFIX + "SSE", calendar)
        self.service.catalog["trade_cal"] = {"max_date": TODAY.isoformat()}
        result = tracker_history(self.service, [SH])
        self.assertTrue(result["calendar_verified"])
        self.assertFalse(result["daily"])
        self.assertNotIn("20261001", result["sessions"])
        self.assertEqual(result["sessions"][-4:], ["20261211", "20261214", "20261215", "20261216"])
        del self.service.catalog["trade_cal"]
        self.assertFalse(tracker_history(self.service, [SH])["calendar_verified"])

    def test_rejects_wildcards_and_ambiguous_short_codes(self):
        for codes in (("*.SZ",), ("510300.SH", "510300.SZ"), ("123456.BJ",)):
            with self.subTest(codes=codes), self.assertRaises(ValueError):
                tracker_specs(codes)


class TrackerEndpointTest(unittest.TestCase):
    """Exercise the production dashboard route with a local HTTP transport and disposable cache."""

    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "tracker.sqlite"
        self.catalog = {k: {"id": k, "min_date": "2026-12-14", "max_date": "2026-12-15",
                            "code_field": "ts_code", "date_field": "trade_date"}
                        for k in ("fund_daily", "etf_share_size")}
        self.deny = {}
        self.requests = []
        self.api = self.enterContext(httpx.Client(base_url="https://api.example.test",
                                                 transport=httpx.MockTransport(self.reply)))

    def reply(self, request):
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.headers["X-API-Key"], "fixture-key")
        url = request.url
        self.requests.append(url)
        if url.path == "/v1/datasets":
            return httpx.Response(self.deny.get("catalog", 200), json={"datasets": list(self.catalog.values())})
        key = url.path.split("/")[3]
        self.assertIn(key, self.catalog)
        code = url.params.get("code")
        if code and key in self.deny:
            return httpx.Response(self.deny[key], json={"message": "fields 包含未开放字段"})
        day = self.catalog[key]["max_date"].replace("-", "")
        rows = []
        if url.params.get("start", "") <= day <= url.params.get("end", "99999999"):
            for symbol in [code] if code else (*TRACKER_CODES, "511999.SH"):
                rows.append({"trade_date": day, "ts_code": symbol,
                             "exchange": "SSE" if symbol.endswith(".SH") else "SZSE",
                             "amount": 2_550_000, "close": 3.51, "pct_chg": -1.2,
                             "nav": 3.52, "total_share": 1_720_000})
        fields = url.params["fields"].split(",")
        rows = [{k: v for k, v in row.items() if k in fields} for row in rows]
        return httpx.Response(200, json={"rows": rows})

    def browser(self):
        origin = "https://hangqing.example.test"
        app = create_dashboard(origin=origin, api_url=str(self.api.base_url), api_key="fixture-key",
                               cache_path=self.path, client=self.api, refresh_seconds=0, request_interval=0)
        return TestClient(app, base_url=origin)

    def history(self, browser):
        before = len(self.requests)
        result = browser.get("/api/tracker")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        self.assertNotIn("fixture-key", result.text)
        self.assertEqual(before, len(self.requests))
        return result.json()["history"]

    def seed(self, browser):
        service = browser.app.state.service
        service.today = lambda: TODAY
        self.assertTrue(service.refresh())
        self.assertEqual(self.history(browser)["shares_history"]["20261215"]["510300"], 172)
        return service

    def test_seed_and_history_are_separate_and_reads_do_not_trigger_refreshes(self):
        with self.browser() as browser:
            payload = browser.get("/api/tracker").json()
            self.assertEqual(len(payload["reference"]["items"]), 24)
            self.assertNotIn("huijin_basis", payload["reference"])
            self.assertFalse(payload["history"]["daily"])
            self.assertFalse(payload["curves"])
            self.assertFalse(self.requests)
            self.assertEqual(browser.get("/assets/tracker-snapshot.json").status_code, 404)
            service = self.seed(browser)
            history = self.history(browser)
            codes = {c[:6] for c in TRACKER_CODES}
            self.assertEqual(set(history["daily"]), codes)
            self.assertEqual(set(history["shares_history"]["20261215"]), codes)
            self.assertEqual(set(history["nav_history"]["20261215"]), codes)
            self.assertEqual(history["daily"]["510300"][0]["amount_yi"], 25.5)
            self.assertEqual(browser.get("/api/tracker").json()["reference"], payload["reference"])
            self.requests.clear()
            self.assertTrue(service.refresh())
            self.assertEqual([u.path for u in self.requests], ["/v1/datasets"])

    def test_tracker_tab_links_only_to_served_local_assets(self):
        with self.browser() as browser:
            page = browser.get("/")
            self.assertIn('data-view="tracker"', page.text)
            self.assertIn("script-src 'self'", page.headers["Content-Security-Policy"])
            for name in ("tracker.css", "tracker-charts.css", "tracker-model.js", "tracker-quotes.js",
                         "tracker-charts.js", "tracker-info.js", "tracker-flows.js", "tracker-insights.js",
                         "tracker.js"):
                path = f"/assets/{name}"
                self.assertIn(path, page.text)
                asset = browser.get(path)
                self.assertEqual(asset.status_code, 200, name)
                self.assertTrue(asset.headers["content-type"].startswith(
                    "text/css" if name.endswith(".css") else "text/javascript"))
                self.assertNotIn("fixture-key", asset.text)
            self.assertFalse(self.requests)

    def test_catalog_withdrawal_hides_history_and_survives_restart(self):
        with self.browser() as browser:
            service = self.seed(browser)
            self.catalog.clear()
            self.assertTrue(service.refresh())
            history = self.history(browser)
            self.assertFalse(history["daily"] or history["shares_history"])
        self.assert_no_cache_disclosure()

    def assert_no_cache_disclosure(self):
        with self.browser() as browser:
            service = browser.app.state.service
            service.today = lambda: TODAY
            service._publish_tracker()
            history = self.history(browser)
            self.assertFalse(history["daily"] or history["shares_history"])

    def test_code_level_denials_hide_all_slices_including_shared_etf_cache(self):
        with self.browser() as browser:
            service = self.seed(browser)
            for info in self.catalog.values():
                info["max_date"] = "2026-12-16"
            self.deny.update(fund_daily=403, etf_share_size=422)
            self.assertTrue(service.refresh())
            history = self.history(browser)
            self.assertFalse(history["daily"] or history["shares_history"])
            self.assertFalse(any(history["permissions"].values()))
            self.assertFalse(service.cache.rows("flow:etf"))
            self.assertFalse(browser.get("/api/flow?part=daily").json()["etf"].get("items"))
        self.assert_no_cache_disclosure()

    def test_hidden_share_column_preserves_other_sources_and_recovers_on_regrant(self):
        with self.browser() as browser:
            service = self.seed(browser)
            self.requests.clear()
            self.catalog["etf_share_size"]["code_field"] = None
            self.assertTrue(service.refresh())
            history = self.history(browser)
            self.assertFalse(history["shares_history"])
            self.assertEqual(history["daily"][SH[:6]][0]["amount_yi"], 25.5)
            self.assertFalse(any("etf_share_size" in u.path for u in self.requests))
            self.assertNotIn("etf_share_size", service.cache.snapshot("reading_grants"))
            self.catalog["etf_share_size"]["code_field"] = "ts_code"
            self.assertTrue(service.refresh())
            self.assertEqual(self.history(browser)["shares_history"]["20261215"]["510300"], 172)

    def test_nav_grant_changes_retain_share_chart_and_repopulate_nav_at_same_date(self):
        with self.browser() as browser:
            service = self.seed(browser)
            self.requests.clear()
            info = self.catalog["etf_share_size"]
            info["visible_fields"] = ["trade_date", "ts_code", "exchange", "total_share"]
            self.assertTrue(service.refresh())
            self.assertTrue(all("nav" not in u.params.get("fields", "") for u in self.requests))
            history = self.history(browser)
            self.assertEqual(history["shares_history"]["20261215"]["510300"], 172)
            self.assertFalse(history["nav_history"])
            del info["visible_fields"]
            self.assertTrue(service.refresh())
            self.assertEqual(self.history(browser)["nav_history"]["20261215"]["510300"], 3.52)
            info["visible_fields"] = ["trade_date", "ts_code", "exchange", "nav"]
            self.assertTrue(service.refresh())
            self.assertFalse(self.history(browser)["shares_history"])
            self.assertFalse(self.history(browser)["nav_history"])

    def test_transient_catalog_error_retains_history_but_authorization_failure_does_not(self):
        with self.browser() as browser:
            service = self.seed(browser)
            service.tracker_curves = Mock()
            service.tracker_curves.data.return_value = {"20261214": {"510300": [1]}}
            self.deny["catalog"] = 503
            self.assertFalse(service.refresh())
            self.assertTrue(self.history(browser)["daily"])
            self.assertTrue(browser.get("/api/tracker").json()["curves"])
            self.deny["catalog"] = 401
            self.assertFalse(service.refresh())
            history = self.history(browser)
            self.assertFalse(history.get("daily") or history.get("shares_history"))
            self.assertFalse(browser.get("/api/tracker").json()["curves"])
        self.assert_no_cache_disclosure()
