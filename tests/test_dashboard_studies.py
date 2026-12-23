"""Dashboard studies use public API fixtures, dated references and disposable local caches only."""
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from financedb.dashboard import create_dashboard
from financedb.dashboard_studies import crowding
from financedb.official_sources import NYFED_NOTICE


STATIC = Path(__file__).resolve().parents[1] / "financedb" / "dashboard_static"
TOPICS = ("fedscope", "reserves", "dividend", "crowding")
TODAY = date(2026, 12, 16)


def weekdays(n):
    result = []
    day = date(2022, 1, 3)
    while len(result) < n:
        if day.weekday() < 5:
            result.append(day.isoformat())
        day += timedelta(days=1)
    return result


class CrowdingWindowTest(unittest.TestCase):
    def test_trailing_ranks_threshold_interpolation_ties_and_no_lookahead(self):
        days = weekdays(752)
        series = [(day, 20 + i / 100) for i, day in enumerate(days[:750])]
        incomplete = crowding(series[:-1], {}, {}, {})
        self.assertIsNone(incomplete["threshold"])
        self.assertTrue(all(row[2] is None for row in incomplete["rows"]))
        full = crowding(series, {}, {}, {})
        self.assertEqual(full["window"], 750)
        self.assertEqual(full["threshold"], 26.741)
        self.assertEqual(full["rows"][-1][2], 100)
        series += [(days[750], 5.0), (days[751], 5.0)]
        extended = crowding(series[::-1], {}, {}, {})
        self.assertEqual(extended["rows"][:-2], full["rows"])
        self.assertEqual([r[2] for r in extended["rows"][-2:]], [.1, .3])
        self.assertEqual(extended["asOf"], days[-1])
        self.assertEqual(crowding([(d, 44) for d in days], {}, {}, {})["threshold"], 44)

    def test_known_gap_breaks_window_until_all_750_days_are_valid_again(self):
        days = weekdays(761)
        series = [(d, 30) for d in days if d != days[10]]
        missing = days[10]
        for calendar, closes, amounts in [
            ({missing: True}, {}, {}), ({missing: "1"}, {}, {}), ({}, {missing: 3500}, {}), ({}, {}, {missing: 8500}),
        ]:
            with self.subTest(calendar=calendar, closes=closes, amounts=amounts):
                partial = crowding(series[:-1], amounts, closes, calendar)
                self.assertEqual(partial["rows"][10], [missing, None, None, amounts.get(missing), closes.get(missing)])
                self.assertIsNone(partial["threshold"])
                self.assertIsNone(partial["rows"][-1][2])
                full = crowding(series, amounts, closes, calendar)
                self.assertEqual(full["rows"][-1][2], 100)
                self.assertEqual(full["threshold"], 30)

    def test_non_trading_and_invalid_rows_never_shift_other_indicators(self):
        days = weekdays(5)
        series = list(zip(days, [10, 20, 30, 40, 50]))
        series.extend([("2022-01-08", 90), ("2022-01-09", 43), ("2022-02-30", 45),
                       ("2022-01-10", float("nan")), ("2022-01-11", 110), ("2022-01-12", 0)])
        result = crowding(series, {days[1]: 7000, days[3]: -1}, {days[2]: 3290, days[4]: 0},
                          {days[0]: False, days[4]: "0"})
        self.assertEqual(result["asOf"], days[3])
        self.assertEqual(result["rows"], [
            [days[1], 20, None, 7000, None], [days[2], 30, None, None, 3290], [days[3], 40, None, None, None],
        ])
        self.assertEqual(crowding([], {}, {}, {}), {})


class StudyEndpointTest(unittest.TestCase):
    def setUp(self):
        self.cache = Path(self.enterContext(TemporaryDirectory())) / "test-study.sqlite3"
        self.requests = []
        self.errors = {}
        self.api = self.enterContext(httpx.Client(base_url="https://public.example.test",
                                                 transport=httpx.MockTransport(self.reply)))
        self.catalog = {}
        self.rows = {}

    def add(self, key, day, data, code=None):
        rows = [dict(row) for row in data]
        self.rows[key] = rows
        days = sorted(str(row[day]) for row in rows)
        self.catalog[key] = {"id": key, "date_field": day, "code_field": code, "row_count": len(rows),
                             "min_date": days[0], "max_date": days[-1]}

    def reply(self, request):
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.headers["X-API-Key"], "private-study-key")
        self.requests.append(request.url)
        params = request.url.params
        if request.url.path == "/v1/datasets":
            return httpx.Response(self.errors.get("catalog", 200), json={"datasets": list(self.catalog.values())})
        key = request.url.path.split("/")[3]
        self.assertEqual(request.url.path, f"/v1/datasets/{key}/rows")
        self.assertIn(key, self.catalog)
        meta = self.catalog[key]
        columns = params["fields"].split(",")
        if key in self.errors:
            return httpx.Response(self.errors[key], json={"message": "fields 包含未开放字段"})
        rows = []
        for row in self.rows[key]:
            day = str(row[meta["date_field"]]).replace("-", "")
            if len(day) == 6:
                day += "01"
            if not params.get("start", "") <= day <= params.get("end", "99999999"):
                continue
            if params.get("code") and meta["code_field"] and row[meta["code_field"]] != params["code"]:
                continue
            rows.append({col: row.get(col) for col in columns})
        # Exercise multi-page aggregation, including different series on the same date.
        if key == "fred_us_macro" and len(rows) > 2:
            if not params.get("cursor"):
                return httpx.Response(200, json={"rows": rows[:2], "next_cursor": "macros-p2"})
            self.assertEqual(params["cursor"], "macros-p2")
            rows = rows[2:]
        return httpx.Response(200, json={"rows": rows})

    def dashboard(self):
        host = "https://dashboard.example.test"
        app = create_dashboard(origin=host, api_url=str(self.api.base_url), api_key="private-study-key",
                               cache_path=self.cache, client=self.api, refresh_seconds=0, request_interval=0)
        return TestClient(app, base_url=host)

    def read(self, browser, topic):
        n = len(self.requests)
        response = browser.get("/api/studies/" + topic)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("private-study-key", response.text)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertTrue(response.headers["Content-Type"].startswith("application/json"))
        self.assertEqual(len(self.requests), n)
        return response.json()

    def sync(self, browser):
        service = browser.app.state.service
        service.today = lambda: TODAY
        self.assertTrue(service.refresh())
        return service

    def test_exports_only_advance_on_sync_and_do_not_replace_public_feeds(self):
        root = self.cache.parent
        self.add("fred_us_macro", "obs_date", [
            dict(obs_date="2026-11-01", series_id="CPIAUCSL", transform="yoy", value="3.7"),
        ], "series_id")
        with patch.dict(os.environ, {"FINANCEDB_DASHBOARD_STUDY_DIR": str(root)}), self.dashboard() as browser:
            service = browser.app.state.service
            service.today = lambda: date(2026, 12, 21)
            service.clock = lambda: datetime(2026, 12, 21, 3, tzinfo=timezone.utc).timestamp()
            reference = self.read(browser, "dividend/reference")
            rows = [{"name": r["name"], "gross": 4.2, "percentile": 12} for r in reference["indices"]]
            (root / "dividend-2026-12-21.json").write_text(json.dumps({
                "asOf": "2026-12-21", "source": "Wind", "metric": "index_gross_yield_pct_5y_percentile",
                "indices": rows,
            }), encoding="utf8")
            self.assertEqual(self.read(browser, "dividend"), {})
            self.assertTrue(service.refresh())
            self.assertEqual(self.read(browser, "dividend")["dividend"]["asOf"], "2026-12-21")
            self.assertEqual(self.read(browser, "dividend/reference"), reference)
            before = self.read(browser, "fedscope")["observed"]
            self.assertEqual(before[0]["value"], 3.7)
            (root / "fedwatch-2026-12-21.json").write_text(json.dumps({
                "asOf": "2026-12-21", "source": "CME FedWatch", "metric": "target_range_probability_pct",
                "meeting": "2027-01-27", "ranges": [{"lowerBp": 350, "upperBp": 375, "probability": 100}],
            }), encoding="utf8")
            with self.assertLogs("financedb.dashboard_study_exports", "WARNING"):
                self.assertTrue(service.refresh())
            self.assertNotIn("fedwatch", self.read(browser, "fedscope"))  # still Dec 20 in New York
            service.clock = lambda: datetime(2026, 12, 21, 7, tzinfo=timezone.utc).timestamp()
            self.assertTrue(service.refresh())
            payload = self.read(browser, "fedscope")
            self.assertEqual(payload["observed"], before)
            self.assertEqual(payload["fedwatch"]["asOf"], "2026-12-21")

    def test_reference_endpoints_never_trigger_fetches_or_serve_unlisted_files(self):
        with self.dashboard() as browser:
            for key in TOPICS:
                self.assertEqual(self.read(browser, key), {})
                archive = self.read(browser, key + "/reference")
                self.assertEqual(archive, json.loads((STATIC / f"{key}.json").read_text(encoding="utf8")))
                self.assertEqual(browser.get("/assets/" + key + ".json").status_code, 404)
            self.assertEqual(len(self.read(browser, "dividend/reference")["indices"]), 46)
            self.assertEqual(len(self.read(browser, "dividend/reference")["funds"]), 351)
            self.assertEqual(len(self.read(browser, "reserves/reference")["bars"]), 15)
            self.assertEqual(len(self.read(browser, "crowding/reference")["rows"]), 2454)
            self.assertEqual(self.read(browser, "fedscope/reference")["asOf"], "2026-12-16")
            for key in ("unknown", "tracker-snapshot", "index.html", "dashboard.py", "reserves.json"):
                for suffix in ("", "/reference"):
                    self.assertEqual(browser.get(f"/api/studies/{key}{suffix}").status_code, 404)
            self.assertFalse(self.requests)

    def test_shared_and_study_assets_are_whitelisted_without_unsafe_scripts(self):
        with self.dashboard() as browser:
            page = browser.get("/")
            self.assertIn("script-src 'self'", page.headers["Content-Security-Policy"])
            self.assertIn("/assets/studies.js", page.text)
            self.assertIn("/assets/studies.css", page.text)
            for key in TOPICS:
                field = "data-fund" if key == "crowding" else "data-study"
                self.assertIn(f'{field}="{key}"', page.text)
                self.assertEqual(browser.get(f"/assets/{key}.html").status_code, 404)
            for name in (*TOPICS, "studies"):
                for ext, mime in [("js", "text/javascript"), ("css", "text/css")]:
                    asset = browser.get(f"/assets/{name}.{ext}")
                    self.assertEqual(asset.status_code, 200, name)
                    self.assertTrue(asset.headers["Content-Type"].startswith(mime))
                    self.assertNotIn("private-study-key", asset.text)
            self.assertFalse(self.requests)

    def test_issuer_feeds_replacements_revoke_permissions_before_ttl_and_keep_last_good(self):
        event = dict(event_id="one", release_date="2026-12-17", release_time_et="08:30",
                     event_name="初请失业金人数", category="就业", status="scheduled", source="NYFed",
                     source_url="https://www.newyorkfed.org/research/calendars/i-dec26", retrieved_on="2026-12-16")
        self.add("us_event_calendar", "release_date", [event])
        self.add("fed_official_speeches", "speech_date", [
            dict(speech_id="one", speech_date="2026-12-15", speaker="Bowman", title="Testimony", kind="证词",
                 source_url="https://www.federalreserve.gov/newsevents/testimony/bowman20261215a.htm"),
            dict(speech_id="two", speech_date="2026-12-15", speaker="Fake", title="Ignore", source_url="javascript:1"),
        ])
        self.add("eco_cal", "date", [
            dict(date="20261216", event="美国零售", country="美国", currency="USD", value="0.1%"),
            dict(date="20261216", event="其他指标", country="法国", currency="EUR", value="0.1%")])
        with self.dashboard() as browser:
            service = self.sync(browser)
            original = self.read(browser, "fedscope")
            self.assertEqual([e["off"] for e in original["calendar"]], [13])
            self.assertEqual([e["speaker"] for e in original["speeches"]], ["Bowman"])
            self.assertEqual([e["name"] for e in original["announcements"]], ["美国零售"])
            self.catalog["fed_official_speeches"]["visible_fields"] = ["speech_date", "speech_id"]
            self.sync(browser)
            self.assertFalse(self.read(browser, "fedscope")["speeches"])
            self.assertIsNone(service.cache.first_day("study:fed_official_speeches"))
            now = service.clock()
            service.clock = lambda: now + 1900
            self.rows["us_event_calendar"][0]["release_time_et"] = "09:45"
            self.sync(browser)
            revised = self.read(browser, "fedscope")
            self.assertEqual([e["t"] for e in revised["calendar"]], ["09:45"])
            service.clock = lambda: now + 3900
            self.errors["us_event_calendar"] = 503
            with self.assertLogs("financedb.dashboard_feeds", "WARNING") as logs:
                self.sync(browser)
            self.assertIn("dataset=us_event_calendar type=UpstreamError status=503", logs.output[0])
            self.assertNotIn("private-study-key", logs.output[0])
            previous = self.read(browser, "fedscope")
            self.assertNotIn("status=503", str(previous))
            self.assertEqual(previous["calendar"], revised["calendar"])
            self.assertEqual(previous["synced"]["us_event_calendar"], revised["synced"]["us_event_calendar"])
            self.assertEqual(previous["feedWarnings"], ["us_event_calendar"])
            service.clock = lambda: now + 4400
            self.errors["us_event_calendar"] = 422
            self.sync(browser)
            self.assertFalse(self.read(browser, "fedscope")["calendar"])

    def test_global_gold_monthly_history_expansion_and_rights(self):
        from financedb.official_gold_reserves import REPORTERS
        def month(period):
            return [dict(month=period, country_code=code, country_name=name, tonnes=100+i,
                         source="IL", sector="", retrieved_on="2026-12-16")
                    for i, (code, name) in enumerate(REPORTERS.items())]
        self.add("imf_gold_reserves", "month", month("202610")+month("202609"), "country_code")
        with self.dashboard() as browser:
            service = self.sync(browser)
            first = self.read(browser, "reserves")["global"]
            self.assertEqual((first["latest_month"], first["reported_net"]), ("2026-10", 0))
            self.add("imf_gold_reserves", "month", self.rows["imf_gold_reserves"] + month("201506"), "country_code")
            self.sync(browser)
            self.assertEqual(service.cache.first_day("study:imf_gold_reserves"), "2015-06-01")
            self.assertTrue(any(p.params.get("start") == "20150601" for p in self.requests))
            self.catalog["imf_gold_reserves"]["visible_fields"] = ["month", "country_code"]
            self.sync(browser)
            self.assertNotIn("global", self.read(browser, "reserves"))
            self.assertIsNone(service.cache.first_day("study:imf_gold_reserves"))

    def financial_data(self):
        self.add("nyfed_reference_rate", "effective_date", [
            dict(effective_date="2026-12-09", rate_code="EFFR", percent_rate="3.82",
                 target_rate_from="3.75", target_rate_to="4"),
            dict(effective_date="2026-12-10", rate_code="EFFR", percent_rate="4.1",
                 target_rate_from=4, target_rate_to=4.25),
            dict(effective_date="2026-12-11", rate_code="EFFR", percent_rate=4.11,
                 target_rate_from=4.25, target_rate_to=4.0),
            dict(effective_date="2026-12-14", rate_code="EFFR", percent_rate=4.13, target_rate_to=4.75),
            dict(effective_date="2026-12-15", rate_code="EFFR", percent_rate=4.14, target_rate_from=4.5),
            dict(effective_date="2026-12-15", rate_code="SOFR", percent_rate=9.99,
                 target_rate_from=8, target_rate_to=9),
        ], "rate_code")
        self.add("fred_us_macro", "obs_date", [
            dict(obs_date="2026-11-01", series_id="CPIAUCSL", transform="yoy", value="3.7"),
            dict(obs_date="2026-11-01", series_id="CPILFESL", transform="yoy", value="2.9"),
            dict(obs_date="2026-11-30", series_id="WALCL", transform="month_end", value="6345234"),
            dict(obs_date="2026-12-01", series_id="CPIAUCSL", transform="raw", value=316.9),
            dict(obs_date="2026-12-01", series_id="CPILFESL", transform="yoy", value="nan"),
            dict(obs_date="2026-12-01", series_id="WALCL", transform="raw", value=999999),
        ], "series_id")
        self.add("bls_u6", "obs_date", [
            dict(obs_date="2026-11-01", series_id="LNS13327709", value="7.8"),
            dict(obs_date="2026-12-01", series_id="UNRATE", value=3.9),
        ], "series_id")
        self.add("us_tycr", "date", [dict(date="20261215", y2="4.12", y10=4.08)])
        self.add("us_trycr", "date", [dict(date="20261214", y10=1.73)])

    def test_pair_targets_and_keep_distinct_observation_dates_units_and_transforms(self):
        self.financial_data()
        with self.dashboard() as browser:
            self.sync(browser)
            payload = self.read(browser, "fedscope")
            self.assertEqual(payload["nyfedNotice"], NYFED_NOTICE)
            by_id = {p["id"]: p for p in payload["observed"]}
            self.assertEqual(by_id["targetLow"]["points"], [["2026-12-09", 3.75], ["2026-12-10", 4]])
            self.assertEqual(by_id["targetHigh"]["points"], [["2026-12-09", 4], ["2026-12-10", 4.25]])
            self.assertEqual(by_id["effr"]["date"], "2026-12-15")
            self.assertEqual(by_id["effr"]["value"], 4.14)
            self.assertEqual(by_id["balance"]["unit"], "亿美元")
            self.assertEqual(by_id["balance"]["points"], [["2026-11-30", 63452.34]])
            for key, expected in {"u6": 7.8, "cpi": 3.7, "coreCpi": 2.9}.items():
                self.assertEqual(by_id[key]["unit"], "%")
                self.assertEqual(by_id[key]["points"], [["2026-11-01", expected]])
            self.assertEqual(by_id["us2"]["value"], 4.12)
            self.assertEqual(by_id["us10"]["value"], 4.08)
            self.assertEqual(by_id["real10"]["points"], [["2026-12-14", 1.73]])
            self.assertEqual(self.read(browser, "dividend"), {})
            self.assertTrue(any(url.params.get("cursor") for url in self.requests))

    def test_date_alignment_crowding_and_chinese_gold_use_existing_series(self):
        self.add("gold_reserves", "month", [dict(month="202609", gold_oz=0), dict(month="202610", gold_oz="7010")])
        self.add("a_turnover_concentration", "trade_date", [
            dict(trade_date="20261210", top_share="36.1", total_amount=15000),
            dict(trade_date="20261214", top_share=42, total_amount=0),
            dict(trade_date="20261215", top_share=41, total_amount=23000),
        ])
        self.add("trade_cal", "cal_date", [dict(exchange="SSE", cal_date="2026-12-11", is_open=1)], "exchange")
        self.add("index_daily", "trade_date", [
            dict(ts_code="000001.SH", trade_date="20261210", close=3610),
            dict(ts_code="000001.SH", trade_date="20261214", close=3518),
            dict(ts_code="000300.SH", trade_date="20261215", close=4012),
        ], "ts_code")
        with self.dashboard() as browser:
            self.sync(browser)
            self.assertEqual(self.read(browser, "reserves")["drivers"][0]["points"], [["2026-10-01", 2180.353724]])
            self.assertEqual(self.read(browser, "crowding")["rows"], [
                ["2026-12-10", 36.1, None, 15000, 3610], ["2026-12-11", None, None, None, None],
                ["2026-12-14", 42, None, None, 3518], ["2026-12-15", 41, None, 23000, None],
            ])

    def test_transient_error_revocation_restart_and_regrant(self):
        self.financial_data()
        with self.dashboard() as browser:
            service = self.sync(browser)
            before = self.read(browser, "fedscope")
            self.assertTrue(before["observed"])
            self.errors["catalog"] = 503
            self.assertFalse(service.refresh())
            self.assertEqual(self.read(browser, "fedscope"), before)
            self.errors["catalog"] = 401
            self.assertFalse(service.refresh())
            self.assertFalse(self.read(browser, "fedscope").get("observed"))
            self.errors.clear()
            self.catalog.pop("nyfed_reference_rate")
            self.sync(browser)
            partial = self.read(browser, "fedscope")
            self.assertFalse(partial.get("nyfedNotice"))
            self.assertTrue(partial["observed"])
            self.assertNotIn("targetLow", [r["id"] for r in partial["observed"]])
            self.catalog.clear()
            self.sync(browser)
            self.assertFalse(self.read(browser, "fedscope").get("observed"))
        with self.dashboard() as browser:
            self.assertFalse(self.read(browser, "fedscope").get("observed"))
            self.sync(browser)
            self.assertFalse(self.read(browser, "fedscope").get("observed"))
            self.financial_data()
            self.sync(browser)
            self.assertEqual(self.read(browser, "fedscope"), before)

    def test_field_denial_separate_from_dataset_failure_and_recovery(self):
        self.financial_data()
        with self.dashboard() as browser:
            self.sync(browser)
            current = self.read(browser, "fedscope")
            self.catalog["fred_us_macro"]["max_date"] = "2026-12-02"
            self.errors["fred_us_macro"] = 503
            self.sync(browser)
            self.assertEqual(self.read(browser, "fedscope"), current)
            self.errors["fred_us_macro"] = 422
            self.sync(browser)
            keys = [row["id"] for row in self.read(browser, "fedscope")["observed"]]
            self.assertIn("u6", keys)
            self.assertFalse(set(keys) & {"balance", "cpi", "coreCpi"})
            self.assertFalse(browser.get("/api/status").json()["studyDatasets"]["fred_us_macro"]["granted"])
            self.errors.clear()
            self.sync(browser)
            self.assertEqual(self.read(browser, "fedscope"), current)

    def test_visible_datasets_with_redacted_dates_or_series_ids_cannot_republish_cache(self):
        self.financial_data()
        self.add("gold_reserves", "month", [dict(month="202610", gold_oz=7100)])
        with self.dashboard() as browser:
            self.sync(browser)
            before = self.read(browser, "fedscope")
            self.assertTrue(self.read(browser, "reserves")["drivers"][0]["points"])
            for key in ("us_tycr", "gold_reserves"):
                self.catalog[key].update(date_field=None, min_date=None, max_date=None)
            for key in ("fred_us_macro", "bls_u6"):
                self.catalog[key].update(code_field=None)
            self.sync(browser)
            self.assertFalse(self.read(browser, "reserves")["drivers"][0]["points"])
            keys = {row["id"] for row in self.read(browser, "fedscope")["observed"]}
            self.assertTrue({"targetLow", "targetHigh", "effr", "real10"} <= keys)
            self.assertFalse({"us2", "us10", "u6", "balance", "cpi", "coreCpi"} & keys)
            self.financial_data()
            self.sync(browser)
            self.assertEqual(self.read(browser, "fedscope"), before)

    def test_same_tail_revision_refreshes_fred(self):
        self.financial_data()
        with self.dashboard() as browser:
            self.sync(browser)
            self.rows["fred_us_macro"][0]["value"] = "3.6"
            self.catalog["fred_us_macro"]["row_count"] += 1
            self.sync(browser)
            by_id = {r["id"]: r for r in self.read(browser, "fedscope")["observed"]}
            self.assertEqual(by_id["cpi"]["value"], 3.6)
            self.assertEqual(by_id["coreCpi"]["value"], 2.9)

    def test_empty_fred_tail_and_single_series_correction_keep_other_observations(self):
        key = "fred_us_macro"
        cpi = dict(obs_date="2026-11-01", series_id="CPIAUCSL", transform="yoy", value="3.7")
        self.add(key, "obs_date", [
            cpi, dict(obs_date="2026-11-01", series_id="CPILFESL", transform="yoy", value="2.9"),
            dict(obs_date="2026-11-30", series_id="WALCL", transform="month_end", value="6345234"),
        ], "series_id")
        with self.dashboard() as browser:
            service = self.sync(browser)
            initial = self.read(browser, "fedscope")
            self.assertEqual(len(initial["observed"]), 3)
            # A successful HTTP response can contain no matching rows. Preserve the previous observations.
            self.rows[key] = []
            self.catalog[key]["row_count"] += 1
            self.sync(browser)
            self.assertEqual(self.read(browser, "fedscope"), initial)
            # A correction for headline CPI must not overwrite the core CPI on that day or later WALCL.
            self.rows[key] = [dict(cpi, value="3.6")]
            self.catalog[key]["row_count"] += 1
            self.sync(browser)
            items = {r["id"]: r["points"] for r in self.read(browser, "fedscope")["observed"]}
            self.assertEqual(items, {"cpi": [["2026-11-01", 3.6]], "coreCpi": [["2026-11-01", 2.9]],
                                     "balance": [["2026-11-30", 63452.34]]})
            self.assertEqual(service.cache.last_day("study:fred"), "2026-11-30")
