"""Synthetic metal prices through the local public API and dashboard, with no external feeds."""

from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb.accounts import Accounts
from financedb.catalog import load_profiles
from financedb.dashboard import create_dashboard
from financedb.dashboard_metals import _link, _series
from financedb.public_api import create_public_api
from financedb.storage import Store


API = "https://api.example.test"
DASHBOARD = "https://dashboard.example.test"


def days(count):
    return [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(count)]


class MetalIndicatorTest(unittest.TestCase):
    def test_rank_requires_244_points_and_uses_more_history_than_the_chart(self):
        dates = days(243)
        points = list(zip(dates, [100] * 121 + [200] * 121 + [100]))
        self.assertIsNone(_series(points)["rank"])
        # The first point is too old for either window. The second counts only in the 10-year rank.
        item = _series([("2015-12-01", 99), ("2017-01-02", 99), *points])
        self.assertEqual(item["points"], points)
        self.assertEqual((item["rankStart"], item["rankCount"], item["rank"]), ("2017-01-02", 244, 50.4))

    def test_correlation_uses_common_return_intervals_and_yield_differences(self):
        dates = days(63)
        prices, index, rates = [], [], []
        price, value, rate = 2000, 100, -0.5
        # Both levels rise. Their simple returns are exactly anti-correlated.
        for i, day in enumerate(dates):
            price *= 1.01 if i % 2 else 1.02
            value *= 1.04 if i % 2 else 1.01
            rate += 0.01 if i % 2 else 0.02
            prices.append((day, price))
            index.append((day, value))
            rates.append((day, rate))
        # Neither unmatched extreme belongs in the 60 changes.
        prices.insert(0, ("2025-12-31", 1))
        index.append(("2026-04-01", 9999))
        span = {"start": dates[2], "end": dates[-1]}
        self.assertEqual(_link(prices, {"unit": "点", "points": index}), {**span, "value": -1.0})
        self.assertEqual(_link(prices, {"unit": "%", "points": rates}), {**span, "value": 1.0})

    def test_correlation_omits_short_flat_invalid_and_discontinuous_pairs(self):
        dates = days(72)
        prices = [(day, 100 + i) for i, day in enumerate(dates)]
        for invalid in (prices[:60], [(d, 7) for d in dates], [*prices[:-1], (dates[-1], 0)],
                        prices[:30] + prices[41:]):
            with self.subTest(length=len(invalid), last=invalid[-1][1]):
                self.assertIsNone(_link(prices, {"unit": "元", "points": invalid}))


def sge(code, day, close, avg, amount):
    return {"ts_code": code, "trade_date": day, "close": str(close), "price_avg": str(avg),
            "vol": "10", "amount": str(amount)}


class MetalDashboardTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.database = f"sqlite:///{root / 'prices.sqlite3'}"
        self.accounts_path = root / "accounts.sqlite3"
        self.cache = root / "dashboard.sqlite3"
        self.enterContext(patch.dict("os.environ", {"FINANCEDB_REALTIME_DATABASE_URL": "", "TUSHARE_TOKEN": "",
                                                    "FINANCEDB_UNLIMITED_MINUTE_USERS": "metals"}))
        self.enterContext(patch("financedb.public_api.InternetQuotes"))
        self.accounts = Accounts(self.accounts_path)
        user, _ = self.accounts.register("metals", "fixture-only-password")
        self.key, _ = self.accounts.generate_api_key(user["id"])
        self.accounts.set_dataset_grants("metals", ["fx_daily", "sge_daily"])
        self.profiles = load_profiles()
        fx = [
            ("20261210", 3000, 30, 7),
            ("20261211", 3100, 0, None),  # Nonpositive silver is not a denominator.
            ("20261212", None, 31, 0),   # Do not shift a Saturday observation onto Friday.
            ("20261214", 3040, 32, None),
            ("20261215", 2835, 31.5, 7.1),
        ]
        with closing(Store(self.database)) as store:
            store.initialize()
            store.commit_partition(self.profiles["fx_daily"], "fx", {}, [
                {"trade_date": day, "ts_code": code, "bid_close": str(value), "ask_close": "9999"}
                for day, gold, silver, cnh in fx
                for code, value in (("XAUUSD.FXCM", gold), ("XAGUSD.FXCM", silver), ("USDCNH.FXCM", cnh))
                if value is not None])
            store.commit_partition(self.profiles["sge_daily"], "sge", {}, [
                sge("Au(T+D)", "20261210", 700, 699, 6990000), sge("Ag(T+D)", "20261210", 6.5, 6.4, 64000),
                sge("Au99.99", "20261210", 680, 680, 6800000), sge("Ag99.99", "20261210", 6.6, 6.6, 66000),
                sge("Ag99.99", "20261214", 6500, 6.5, 65000),  # Only the close is off by a factor of 1,000.
                sge("mAu(T+D)", "20261210", 999, 999, 9990000), sge("Au(T+D)", "20261214", 689, 689, 6890000),
                sge("Ag(T+D)", "20261215", 7000, 7000, 70000),  # Already per kg, inconsistent with the schema.
            ])
        self.api = self.enterContext(self.public_client())

    def public_client(self):
        app = create_public_api(origin=API, database_url=self.database, accounts_path=self.accounts_path)
        return TestClient(app, base_url=API)

    def dashboard(self):
        app = create_dashboard(origin=DASHBOARD, api_url=API, api_key=self.key, cache_path=self.cache,
                               client=self.api, refresh_seconds=0, request_interval=0)
        return TestClient(app, base_url=DASHBOARD)

    def test_contract_codes_units_and_exact_date_intersections(self):
        rows = self.api.get("/v1/datasets/sge_daily/rows", params={"code": "Ag(T+D)"},
                            headers={"X-API-Key": self.key})
        self.assertEqual(rows.status_code, 200)
        self.assertEqual([row["ts_code"] for row in rows.json()["rows"]], ["Ag(T+D)"] * 2)
        with self.dashboard() as browser:
            self.assertTrue(browser.app.state.service.refresh())
            response = browser.get("/api/metals")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertNotIn(self.key, response.text)
            data = response.json()
            self.assertTrue(data["updatedAt"])
            series = data["series"]
            self.assertEqual(series["ratio"]["points"], [["2026-12-10", 100], ["2026-12-14", 95], ["2026-12-15", 90]])
            self.assertIsNone(series["ratio"]["rank"])
            self.assertEqual(series["autd"]["points"], [["2026-12-10", 700], ["2026-12-14", 689]])
            self.assertEqual(series["agtd"]["points"], [["2026-12-10", 6500]])
            self.assertIn("单位", series["agtd"]["warning"])
            self.assertEqual(series["au9999"]["points"], [["2026-12-10", 680]])
            self.assertEqual(series["ag9999"]["points"], [["2026-12-10", 6600]])
            self.assertIn("单位", series["ag9999"]["warning"])
            self.assertEqual(series["goldCnh"]["points"], [["2026-12-10", 675.165678], ["2026-12-15", 647.146302]])
            self.assertEqual(series["silverCnh"]["points"], [["2026-12-10", 6751.656779], ["2026-12-15", 7190.51447]])
            self.assertEqual(series["goldSpread"]["points"], [["2026-12-10", 3.678256]])
            self.assertEqual(series["silverSpread"]["points"], [["2026-12-10", -3.727334]])
            cnh = next(item for item in data["drivers"] if item["id"] == "usdcnh")
            self.assertEqual(cnh["links"], {"gold": None, "silver": None})
            status = browser.get("/api/status").json()
            self.assertTrue(status["metalDatasets"]["sge_daily"]["granted"])
            self.assertNotIn("sge_daily", status["datasets"])

    def test_refresh_reuses_cache_and_only_refetches_changed_table_tail(self):
        with self.dashboard() as browser:
            service = browser.app.state.service
            self.assertTrue(service.refresh())
            before = service.client.requests
            self.assertTrue(service.refresh())
            self.assertEqual(service.client.requests - before, 1)
            with closing(Store(self.database)) as store:
                store.commit_partition(self.profiles["sge_daily"], "next", {}, [
                    sge("Ag(T+D)", "20261215", 7, 7, 70000), sge("Ag(T+D)", "20261216", 7.1, 7.1, 71000)])
            with self.public_client() as fresh, patch.object(service.client, "rows", wraps=service.client.rows) as read:
                service.client.client = fresh
                self.assertTrue(service.refresh())
                self.assertEqual({call.args[0] for call in read.call_args_list}, {"sge_daily"})
                calls = [call.kwargs for call in read.call_args_list if call.kwargs["code"] == "Ag(T+D)"]
                self.assertEqual([call["start"] for call in calls], ["20261205"])
            series = browser.get("/api/metals").json()["series"]
            self.assertEqual(series["agtd"]["points"],
                             [["2026-12-10", 6500], ["2026-12-15", 7000], ["2026-12-16", 7100]])
            self.assertFalse(series["agtd"].get("warning"))
            self.assertEqual(series["silverSpread"]["points"][-1], ["2026-12-15", -2.649525])

    def test_revoked_grants_hide_raw_and_derived_observations_across_restart(self):
        with self.dashboard() as browser:
            service = browser.app.state.service
            self.assertTrue(service.refresh())
            self.assertTrue(browser.get("/api/metals").json()["series"]["silverSpread"]["points"])
            self.accounts.set_dataset_grants("metals", ["fx_daily"])
            self.assertTrue(service.refresh())
            restricted = browser.get("/api/metals").json()["series"]
            self.assertTrue(restricted["silverCnh"]["points"])
            for key in ("autd", "agtd", "au9999", "ag9999", "goldSpread", "silverSpread"):
                self.assertEqual(restricted[key]["points"], [])
                self.assertIn("授权", restricted[key]["reason"])
        with self.dashboard() as browser:
            self.assertEqual(browser.get("/api/metals").json()["series"], restricted)
            self.accounts.set_dataset_grants("metals", [])
            self.assertTrue(browser.app.state.service.refresh())
            self.assertFalse(any(item["points"] for item in browser.get("/api/metals").json()["series"].values()))
        with self.dashboard() as restarted:
            data = restarted.get("/api/metals").json()
            self.assertFalse(any(item["points"] for item in [*data["series"].values(), *data["drivers"]]))
            self.assertIn("授权", data["series"]["silver"]["reason"])

    def test_metals_failure_does_not_disable_other_tabs(self):
        with self.dashboard() as browser:
            service = browser.app.state.service
            self.assertTrue(service.refresh())
            with patch("financedb.dashboard.build_metals", side_effect=ValueError("fixture")), \
                    self.assertLogs("financedb.dashboard", level="ERROR"):
                service.rebuild()
            self.assertTrue(browser.get("/api/metals").json()["placeholder"])
            assets = browser.get("/api/assets").json()["assets"]
            self.assertEqual(next(item for item in assets if item["id"] == "gold")["price"], 2835)
            cards = browser.get("/api/macro").json()["cards"]
            self.assertEqual(next(item for item in cards if item["id"] == "usdcnh")["v"], 7.1)
            self.assertIn("items", browser.get("/api/industry").json())
            self.assertIn("month", browser.get("/api/flow").json())

    def test_optional_history_sync_starts_after_main_prices_are_available(self):
        with self.dashboard() as browser:
            service = browser.app.state.service
            sync = service._sync
            seen = []

            def record(spec):
                if spec.key.startswith("metal:"):
                    assets = service.payloads["assets"]["assets"]
                    seen.append(next(item for item in assets if item["id"] == "gold")["price"])
                return sync(spec)

            with patch.object(service, "_sync", side_effect=record):
                self.assertTrue(service.refresh())
            self.assertEqual(seen, [2835] * 5)
            for path in ("/assets/metals.css", "/assets/metals.js"):
                self.assertEqual(browser.get(path).status_code, 200)
