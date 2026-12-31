from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

from financedb.accounts import Accounts
from financedb.catalog import load_profiles
from financedb.dashboard import create_dashboard, dashboard_settings, flow_block
from financedb.dashboard_data import (
    OFFLINE_DATASETS, PublicApiClient, UpstreamError, annual_vol, crowding_block, deviation_block, holding_block,
    iso_day, max_drawdown, months_before, pct_rank, portfolio, position_block, spark, trend_block, volatility_block,
    window_label, years_before,
)
from financedb.public_api import create_public_api
from financedb.public_cli import ROLE_PORTS
from financedb.realtime_sector_flow import update_sector_flow
from financedb.storage import Store
from financedb.web import grantable_datasets
from tests.dashboard_fixture import DASHBOARD_GRANTS, compact, seed_dashboard


API = "https://api.example.test"
DASHBOARD = "https://hangqing.example.test"


def daily(values, start=date(2020, 1, 1)):
    return [((start + timedelta(days=index)).isoformat(), value) for index, value in enumerate(values)]


class IndicatorTest(unittest.TestCase):
    def test_pct_rank_counts_values_at_or_below(self):
        self.assertEqual(pct_rank([1, 2, 3, 4], 3), 75.0)
        self.assertEqual(pct_rank([1, 2, 3, 4], 0), 0.0)
        self.assertIsNone(pct_rank([], 1))

    def test_volatility_uses_sample_std_and_244_days(self):
        self.assertAlmostEqual(annual_vol([100, 101, 100, 101]), 18.0, delta=0.5)
        self.assertIsNone(annual_vol([100, 101]))

    def test_position_trend_and_holding(self):
        points = daily([100 + index * 0.1 for index in range(800)])
        position = position_block(points)
        self.assertEqual(position["pct"], 100.0)
        self.assertEqual(position["window"], "2020年以来")
        self.assertEqual(position["fromHigh52w"], 0.0)
        trend = trend_block(points)
        self.assertGreater(trend["r12m"], 0)
        self.assertEqual(holding_block(points)["winProb1y"], 100.0)
        self.assertIsNone(trend_block(points[:100]))

    def test_window_labels_name_the_real_window(self):
        self.assertEqual(months_before("2026-12-11", 120), "2016-12-11")
        self.assertEqual(months_before("2026-03-31", 1), "2026-02-28")
        self.assertEqual(years_before("2024-02-29", 1), "2023-02-28")
        ten = daily([1.0] * 3700, start=date(2016, 12, 20))
        self.assertEqual(window_label(ten, 120), "近10年")
        self.assertEqual(window_label(ten[200:], 120), "2017年以来")
        self.assertEqual(window_label(ten), "2016年以来")
        quarter = daily([1.0] * 95, start=date(2026, 9, 10))
        self.assertEqual(window_label(quarter, 3), "近3月")
        self.assertEqual(window_label(quarter[40:], 3), "2026-10-20以来")

    def test_position_uses_ten_years_and_volatility_and_momentum_every_day(self):
        # Twelve years: high closes in the first two, so they only count toward full-history statistics.
        points = daily([500 + index * 0.01 for index in range(700)] + [100 + index * 0.01 for index in range(3683)],
                       start=date(2014, 1, 1))
        position = position_block(points)
        self.assertEqual((position["pct"], position["window"]), (100.0, "近10年"))
        self.assertGreaterEqual(position["start"], months_before(points[-1][0], 120))
        volatility = volatility_block(points)
        self.assertEqual((volatility["window"], volatility["start"], volatility["perYear"]),
                         ("2014年以来", "2014-01-01", 244))
        trend = trend_block(points)
        self.assertEqual((trend["window"], trend["start"]), ("2015年以来", "2015-01-01"))

    def test_crowding_reads_month_ends_and_leaves_the_open_month_out(self):
        points = [("2026-09-29", 30.0), ("2026-09-30", 32.0), ("2026-10-30", 40.0), ("2026-11-27", 36.0),
                  ("2026-11-30", 34.0), ("2026-12-11", 50.0)]
        block = crowding_block(points, sessions=2)
        self.assertEqual((block["share"], block["month"], block["monthDay"]), (34.0, "2026年11月", "2026-11-30"))
        self.assertEqual((block["pct"], block["mean"], block["months"], block["window"]),
                         (round(200 / 3, 1), round((32 + 40 + 34) / 3, 2), 3, "2026年以来"))
        self.assertEqual(block["daily"], {"share": 50.0, "date": "2026-12-11", "avg20": 42.0, "chg20": 14.0})
        self.assertIsNone(crowding_block(points[-1:])["share"])

    def test_flow_total_adds_only_the_top_inflows_and_outflows(self):
        entries = [{"net": net} for net in (5, 4, 3, -1, -2, -6)]
        self.assertEqual(flow_block(entries, top=2)["totalNet"], 5 + 4 - 6 - 2)
        self.assertEqual(flow_block(entries)["totalNet"], 3)

    def test_deviation_needs_three_years_of_closes(self):
        self.assertIsNone(deviation_block(daily([100] * 500)))
        block = deviation_block(daily([100] * 732 + [110]))
        self.assertGreater(block["dev"], 9)
        self.assertIsNone(block["devPct"])  # One deviation cannot establish an extreme.
        self.assertEqual(deviation_block(daily([100] * 733 + [110]))["devPct"], 100.0)
        # Only days from ``since`` count toward the percentile; earlier ones are warm-up.
        points = daily([100] * 732 + [130] * 20 + [95] * 50)
        self.assertLess(deviation_block(points)["devPct"], 100.0)
        self.assertEqual(deviation_block(points, since=points[-50][0])["devPct"], 100.0)

    def test_spark_keeps_first_and_last_points(self):
        points = daily(list(range(2000)))
        values, days = spark(points, size=180)
        self.assertEqual(len(values), 180)
        self.assertEqual((days[0], days[-1]), (points[0][0], points[-1][0]))

    def test_portfolio_rebalances_daily_on_common_days(self):
        bond = daily([100, 101, 102] * 20)
        stock = daily([100, 90, 99] * 20)
        result = portfolio({"bond": bond, "stock": stock}, {"bond": 0.5, "stock": 0.5})
        self.assertEqual(result["nav"][0], 100.0)
        self.assertEqual(result["members"], ["bond", "stock"])
        self.assertAlmostEqual(result["nav"][1], 100 * (1 + 0.5 * 0.01 + 0.5 * -0.1), places=2)
        self.assertLess(result["stats"]["maxDD"], 0)
        self.assertAlmostEqual(max_drawdown([100, 120, 90, 130]), -25.0)

    def test_portfolio_carries_the_previous_quote_on_a_one_sided_holiday(self):
        days = daily([100] * 40)
        bond = [(day, 100 + index) for index, (day, _) in enumerate(days)]
        stock = [(day, 200) for day, _ in days]
        holiday = days[20][0]
        stock = [point for point in stock if point[0] != holiday]
        original_stock_days = [day for day, _ in stock]
        result = portfolio({"bond": bond, "stock": stock}, {"bond": 0.5, "stock": 0.5})
        self.assertIn(holiday, result["d"])
        self.assertEqual([day for day, _ in stock], original_stock_days)
        previous, current = result["d"].index(holiday) - 1, result["d"].index(holiday)
        bond_prev = dict(bond)[result["d"][previous]]
        bond_now = dict(bond)[holiday]
        expected = result["nav"][previous] * (1 + 0.5 * (bond_now / bond_prev - 1) + 0.5 * 0)
        self.assertAlmostEqual(result["nav"][current], expected, places=2)

    def test_portfolio_uses_same_day_prices_when_every_member_quoted(self):
        bond = daily([100 + index for index in range(40)])
        stock = daily([200 + 2 * index for index in range(40)])
        result = portfolio({"bond": bond, "stock": stock}, {"bond": 0.5, "stock": 0.5})
        day = bond[10][0]
        previous = bond[9][0]
        index = result["d"].index(day)
        expected = result["nav"][index - 1] * (
            1 + 0.5 * (dict(bond)[day] / dict(bond)[previous] - 1)
            + 0.5 * (dict(stock)[day] / dict(stock)[previous] - 1))
        self.assertAlmostEqual(result["nav"][index], expected, places=2)

    def test_portfolio_does_not_invent_prices_before_a_member_starts(self):
        bond = daily([100] * 40)
        stock = daily([200] * 40)[8:]
        result = portfolio({"bond": bond, "stock": stock}, {"bond": 0.5, "stock": 0.5})
        self.assertEqual(result["d"][0], stock[0][0])
        self.assertNotIn(bond[0][0], result["d"])
        self.assertTrue(all(day >= stock[0][0] for day in result["d"]))
        self.assertEqual(result["nav"][0], 100.0)

    def test_portfolio_still_prints_when_the_latest_day_is_only_partly_updated(self):
        days = daily([100] * 40)
        bond = list(days)
        stock = [(day, 200 + index) for index, (day, _) in enumerate(days)]
        latest = days[-1][0]
        bond = bond[:-1]
        result = portfolio({"bond": bond, "stock": stock}, {"bond": 0.5, "stock": 0.5})
        self.assertEqual(result["stats"]["date"], latest)
        self.assertIn(latest, result["d"])
        self.assertNotIn(latest, dict(bond))
        previous = result["d"][-2]
        stock_prev, stock_now = dict(stock)[previous], dict(stock)[latest]
        expected = result["nav"][-2] * (1 + 0.5 * 0 + 0.5 * (stock_now / stock_prev - 1))
        self.assertAlmostEqual(result["nav"][-1], expected, places=2)

    def test_client_requires_key_and_honours_retry_after(self):
        with self.assertRaises(ValueError):
            PublicApiClient(API, "")
        transport = Mock()
        limited = Mock(status_code=429, headers={"Retry-After": "2"})
        ok = Mock(status_code=200, headers={})
        ok.json.return_value = {"datasets": []}
        transport.get.side_effect = [limited, ok]
        sleeps = []
        client = PublicApiClient(API, "key", client=transport, min_interval=0, sleep=sleeps.append)
        self.assertEqual(client.datasets(), {})
        self.assertEqual(sleeps, [2.0])


class DashboardSettingsTest(unittest.TestCase):
    def test_settings(self):
        with self.assertRaises(ValueError):
            dashboard_settings({})
        settings = dashboard_settings({"FINANCEDB_DASHBOARD_API_KEY": " k ", "FINANCEDB_DASHBOARD_REFRESH_SECONDS": "900"})
        self.assertEqual(settings["api_key"], "k")
        self.assertEqual(settings["refresh_seconds"], 900)
        self.assertEqual(settings["cache_path"], "data/dashboard-cache.sqlite3")
        with self.assertRaises(ValueError):
            dashboard_settings({"FINANCEDB_DASHBOARD_API_KEY": "k", "FINANCEDB_DASHBOARD_REFRESH_SECONDS": "5"})
        self.assertIsNone(settings["history_start"])
        self.assertEqual(dashboard_settings({"FINANCEDB_DASHBOARD_API_KEY": "k",
                                             "FINANCEDB_DASHBOARD_HISTORY_START": "2018-06-01"})["history_start"],
                         "2018-06-01")
        for bad in ("2015/01/01", "1980-01-01", "2999-01-01"):
            with self.assertRaises(ValueError):
                dashboard_settings({"FINANCEDB_DASHBOARD_API_KEY": "k", "FINANCEDB_DASHBOARD_HISTORY_START": bad})
        self.assertEqual(ROLE_PORTS["dashboard"], 8773)

    def test_required_datasets_are_grantable(self):
        grantable = {item["id"] for item in grantable_datasets(load_profiles())}
        self.assertLessEqual(set(DASHBOARD_GRANTS), grantable)


class DashboardServiceTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database_url = f"sqlite:///{directory / 'business.sqlite3'}"
        self.accounts_path = directory / "accounts.sqlite3"
        self.cache_path = directory / "dashboard-cache.sqlite3"
        self.end = date(2026, 12, 10)
        # Shanghai 10:30 on a trading day, independent of when CI runs.
        self.sector_time = datetime(2026, 12, 10, 2, 30, 0, 500000, tzinfo=timezone.utc)
        self.days = seed_dashboard(self.database_url, end=self.end, sector_time=self.sector_time)
        accounts = Accounts(self.accounts_path)
        user, _ = accounts.register("hangqing", "fixture-only-password")
        self.key, _ = accounts.generate_api_key(user["id"])
        accounts.set_daily_limit(user["id"], user["id"], 100000)
        self.accounts = accounts
        accounts.set_dataset_grants("hangqing", DASHBOARD_GRANTS)
        internet = Mock()
        internet.fetch.return_value = {}
        self.enterContext(patch("financedb.public_api.InternetQuotes", return_value=internet))
        self.enterContext(patch.dict("os.environ", {"FINANCEDB_REALTIME_PUBLISHED_DATASETS": "rt_idx_k",
                                                    "FINANCEDB_REALTIME_DATABASE_URL": "", "TUSHARE_TOKEN": "",
                                                    "FINANCEDB_TENCENT_REALTIME": "",
                                                    "FINANCEDB_UNLIMITED_MINUTE_USERS": "hangqing"}))
        self.api = self.enterContext(TestClient(self.api_app(), base_url=API))

    def api_app(self):
        return create_public_api(origin=API, database_url=self.database_url, accounts_path=self.accounts_path)

    def dashboard(self, **options):
        app = create_dashboard(origin=DASHBOARD, api_url=API, api_key=self.key, cache_path=self.cache_path,
                               client=self.api, refresh_seconds=0, request_interval=0, **options)
        return TestClient(app, base_url=DASHBOARD)

    def backfill_index(self, code, start, days):
        """Write older closes the way a workbench backfill would, then drop the API's catalog cache."""
        rows = [{"ts_code": code, "trade_date": compact(start + timedelta(days=index)), "close": str(2000 + index)}
                for index in range(days) if (start + timedelta(days=index)).weekday() < 5]
        with closing(Store(self.database_url)) as store:
            store.commit_partition(load_profiles()["index_daily"], f"backfill-{code}", {}, rows)
        return TestClient(self.api_app(), base_url=API)

    @staticmethod
    def record_reads(service):
        reads, rows = [], service.client.rows

        def recording(dataset, **options):
            reads.append(options.get("code"))
            return rows(dataset, **options)

        service.client.rows = recording
        return reads

    def test_refresh_builds_every_tab_from_the_public_api(self):
        with self.dashboard() as browser:
            service = browser.app.state.service
            service.today = lambda: self.end
            self.assertTrue(service.refresh())
            assets = browser.get("/api/assets").json()
            by_id = {item["id"]: item for item in assets["assets"]}
            self.assertEqual(list(by_id), ["sse", "hs300", "cyb", "nasdaq", "spx", "gold", "bond", "oil", "btc"])
            self.assertEqual(assets["asOf"], self.days[-1].isoformat())
            oil, btc = by_id["oil"], by_id["btc"]
            self.assertEqual((oil["source"], oil["val"]["type"], btc["val"]["type"]),
                             ("global_asset_daily", "exp", "exp"))
            self.assertEqual(oil["pos"]["window"], f"{max(2016, self.days[0].year)}年以来")
            self.assertGreater(btc["vol"]["ann20"], by_id["oil"]["vol"]["ann20"])
            sse = by_id["sse"]
            self.assertEqual(sse["date"], self.days[-1].isoformat())
            self.assertEqual(sse["val"]["type"], "pe")
            self.assertEqual(len(sse["spark"]), 240)
            self.assertEqual(sse["sparkD"][0], sse["pos"]["window"][:4] + sse["sparkD"][0][4:])
            self.assertIsNotNone(sse["pos"]["pct"])
            self.assertEqual(by_id["nasdaq"]["val"]["type"], "dev")
            self.assertEqual(by_id["gold"]["val"]["type"], "exp")
            # The SSE card shows the CSI 300 equal-weight PE, marked as a proxy.
            hs300_val = by_id["hs300"]["val"]
            self.assertEqual((sse["val"]["source"], sse["val"]["label"], sse["val"]["proxy"]),
                             ("index_ew_pe", "等权市盈率 · TTM（沪深300代理）", "沪深300"))
            self.assertEqual((sse["val"]["pe"], sse["val"]["pePct"]), (hs300_val["pe"], hs300_val["pePct"]))
            self.assertEqual((hs300_val["label"], hs300_val["proxy"]), ("等权市盈率 · TTM", None))
            self.assertIn("不是乐咕", hs300_val["note"])
            self.assertEqual(hs300_val["window"], f"{self.days[0].year}年以来")
            self.assertEqual(by_id["cyb"]["val"]["source"], "index_dailybasic")
            self.assertNotIn("ewpe:sse", service.status()["series"])
            top5 = by_id["hs300"]["top5"]
            last_month = (self.days[-1].replace(day=1) - timedelta(days=1))
            self.assertEqual(top5["month"], f"{last_month.year}年{last_month.month}月")
            self.assertEqual(top5["monthDay"][:7], last_month.isoformat()[:7])
            self.assertEqual(top5["window"], f"{self.days[0].year}年以来")
            self.assertIsNotNone(top5["pct"])
            self.assertIsNotNone(top5["mean"])
            self.assertEqual(top5["daily"]["date"], self.days[-1].isoformat())
            self.assertIsNotNone(top5["daily"]["chg20"])
            self.assertNotIn("top5", by_id["sse"])
            # Volatility, momentum and position cover the whole fixture (shorter than 10 years).
            self.assertEqual((sse["pos"]["window"], sse["vol"]["window"]), (f"{self.days[0].year}年以来",) * 2)
            bond = by_id["bond"]["val"]
            self.assertEqual(bond["type"], "bondsuite")
            self.assertAlmostEqual(bond["temp"], 100 - bond["yieldPct"], places=1)
            self.assertIsNotNone(bond["credit"])
            self.assertEqual(len(assets["portfolio"]["members"]), 7)
            self.assertIn(assets["banner"], by_id)

            headlines = {asset: [item["title"][:6] for item in by_id[asset]["news"]["items"]] for asset in by_id}
            # Newest first, three per asset; 上证报 and 黄金周 do not count, and the 20-day-old OPEC story is gone.
            self.assertEqual(headlines["sse"], ["沪指午前震荡"])
            self.assertEqual(headlines["gold"], ["现货黄金站上", "黄金ETF持", "金价隔夜小幅"])
            self.assertEqual(headlines["oil"], ["国际油价走低"])
            self.assertEqual(headlines["bond"], ["央行开展 2"])
            self.assertEqual(headlines["btc"], ["比特币一度跌"])
            self.assertEqual(headlines["nasdaq"], headlines["spx"])
            first = by_id["sse"]["news"]["items"][0]
            self.assertEqual(first["time"], f"{self.end.isoformat()[5:]} 10:05")
            self.assertTrue(first["url"].startswith("https://finance.sina.cn/"))
            self.assertIsNone(by_id["cyb"]["news"]["reason"])
            self.assertEqual(service.cache.first_day("news"), (self.end - timedelta(days=2)).isoformat())

            macro = {card["id"]: card for card in browser.get("/api/macro").json()["cards"]}
            self.assertEqual(list(macro), ["y10", "spread", "credit", "dr007", "dxy", "usdcnh", "cpi", "ppi", "pmi", "m2"])
            repo = macro["dr007"]
            self.assertEqual((repo["dataset"], repo["window"]), ("cn_repo_fixing", "近3月"))
            self.assertGreaterEqual(repo["start"], months_before(repo["date"], 3))
            self.assertIsNotNone(repo["prev"])
            self.assertEqual(macro["credit"]["name"], "信用利差 3Y AAA中票−国债")
            self.assertEqual(bond["creditLabel"], "3Y AAA中票−国债")
            # The fixture has ~800 days of curves: the bond cards, and the bond temperature, use 2 years.
            for card in ("y10", "spread", "credit"):
                self.assertEqual(macro[card]["window"], "近2年", card)
                self.assertGreaterEqual(macro[card]["start"], months_before(macro[card]["date"], 24), card)
            self.assertEqual((bond["window"], bond["yieldPct"]), ("近2年", macro["y10"]["pct"]))
            self.assertEqual(macro["cpi"]["window"], f"{self.days[0].year}年以来")
            self.assertIn("年", macro["cpi"]["date"])
            self.assertIsNotNone(macro["cpi"]["prev"])
            dxy = macro["dxy"]
            self.assertEqual(dxy["chg"], round(100 * (dxy["v"] / dxy["prev"] - 1), 2))
            # Only curve_type 0 rows are used: type 1 is shifted by 5bp in the fixture.
            raw = {float(row["curve_term"]): float(row["yield"]) for row in
                   self.api.get("/v1/datasets/yc_cb/rows", headers={"X-API-Key": self.key},
                                params={"start": compact(self.days[-1]), "end": compact(self.days[-1])}).json()["rows"]
                   if row["curve_type"] == "0"}
            self.assertAlmostEqual(macro["y10"]["v"], round(raw[10.0], 2))

            industry = browser.get("/api/industry").json()
            self.assertEqual(len(industry["items"]), 6)
            self.assertNotIn("801081.SI", {item["code"] for item in industry["items"]})
            pcts = [item["pct"] for item in industry["items"]]
            self.assertEqual(pcts, sorted(pcts, reverse=True))
            median_pcts = [item["windows"]["10y"]["median"]["pct"] for item in industry["items"]]
            self.assertNotEqual(pcts, median_pcts)
            self.assertNotEqual(median_pcts, sorted(median_pcts, reverse=True))
            self.assertEqual({item["window"] for item in industry["items"]}, {f"{self.days[0].year}年以来"})
            self.assertIn("整体法 PE-TTM", industry["method"])
            self.assertEqual((industry["defaultWindow"], industry["ranked"]), ("10y", 6))
            bank = next(item for item in industry["items"] if item["code"] == "801780.SI")
            self.assertEqual((bank["constituents"], bank["count"]), (44, 42))
            self.assertEqual(set(bank["windows"]), {"5y", "10y", "all"})
            reads = bank["windows"]["10y"]
            self.assertEqual([reads[k]["count"] for k in ("pe", "median", "pb")], [37, 38, 41])
            self.assertEqual(bank["pe"], reads["pe"]["value"])
            self.assertNotEqual(bank["pe"], reads["median"]["value"])
            self.assertEqual(bank["pct"], reads["pe"]["pct"])
            self.assertEqual(reads["pe"]["days"], len(self.days))
            self.assertEqual(reads["pb"]["end"], industry["asOf"])

            service.clock = self.sector_time.timestamp
            with patch("financedb.dashboard.FLOW_LIVE_BATCH", 4):
                before = service.client.requests
                flow = browser.get("/api/flow").json()
                self.assertEqual(service.client.requests - before, 4)  # 3 sector batches and 1 market request
                browser.get("/api/flow")
                self.assertEqual(service.client.requests - before, 4)
            live = flow["live"]
            self.assertEqual((live["total"], live["missing"], live["stale"]), (9, 1, False))
            self.assertEqual([item["code"] for item in live["inflow"][:2]], ["BK0428.DC", "BK0427.DC"])
            self.assertEqual((live["inflow"][0]["chg"], live["totalTop"]), (2.1, 100))
            self.assertEqual(live["outflow"][0]["code"], "BK1207.DC")
            self.assertEqual(flow["latest"]["asOf"], self.days[-1].isoformat())
            self.assertEqual((flow["latest"]["total"], flow["latest"]["totalTop"]), (10, 100))
            self.assertEqual({item["chg"] for item in flow["latest"]["inflow"] + flow["latest"]["outflow"]}, {1.0})
            self.assertNotIn("close", flow["latest"]["inflow"][0])
            self.assertEqual((flow["month"]["days"], flow["month"]["totalTop"]), (30, None))
            # Thirty sessions of +1% from the close before the window.
            self.assertEqual({item["chg"] for item in flow["month"]["inflow"] + flow["month"]["outflow"]},
                             {round((1.01 ** 30 - 1) * 100, 2)})
            codes = {item["code"] for item in flow["month"]["inflow"] + flow["month"]["outflow"]}
            self.assertNotIn("BK9999", codes)

            status = browser.get("/api/status").json()
            self.assertTrue(all(item["granted"] for item in status["datasets"].values()))

    def test_second_refresh_only_reads_the_catalog_and_new_days(self):
        with self.dashboard() as browser:
            service = browser.app.state.service
            service.refresh()
            before = service.client.requests
            service.refresh()
            self.assertEqual(service.client.requests - before, 1)

            next_day = self.days[-1] + timedelta(days=3)
            with closing(Store(self.database_url)) as store:
                store.commit_partition(load_profiles()["index_daily"], "next", {}, [
                    {"ts_code": "000001.SH", "trade_date": compact(next_day), "close": "3333"}])
            with TestClient(self.api_app(), base_url=API) as fresh:
                service.client.client = fresh
                before = service.client.requests
                service.refresh()
                self.assertLessEqual(service.client.requests - before, 6)
            assets = browser.get("/api/assets").json()
            sse = next(item for item in assets["assets"] if item["id"] == "sse")
            self.assertEqual((sse["date"], sse["price"]), (next_day.isoformat(), 3333.0))
            self.assertEqual(assets["asOf"], next_day.isoformat())

        with self.dashboard() as restarted:
            cached = restarted.get("/api/assets").json()
            self.assertEqual(cached["asOf"], next_day.isoformat())

    def test_backfilled_history_is_read_without_clearing_the_cache(self):
        with self.dashboard() as browser:
            service = browser.app.state.service
            service.refresh()
            first = service.cache.first_day("close:sse")
            self.assertEqual(first[:4], str(self.days[0].year))
            before = service.client.requests
            service.refresh()
            self.assertEqual(service.client.requests - before, 1)

            with self.backfill_index("000001.SH", date(2022, 1, 3), 300) as fresh:
                service.client.client = fresh
                service.refresh()
            self.assertEqual(service.cache.first_day("close:sse"), "2022-01-03")
            self.assertEqual(service.cache.first_day("close:hs300"), first)
            sse = next(item for item in browser.get("/api/assets").json()["assets"] if item["id"] == "sse")
            self.assertEqual((sse["pos"]["window"], sse["vol"]["window"]), ("2022年以来", "2022年以来"))
            self.assertEqual(sse["sparkD"][0], "2022-01-03")
            status = browser.get("/api/status").json()
            self.assertEqual(status["series"]["close:sse"]["first_day"], "2022-01-03")
            self.assertEqual(status["series"]["close:sse"]["keep"], "full")
            self.assertEqual((status["history_start"], status["windows"]["position"]), (None, 120))

            # Other index codes found nothing older: they are not probed again within a day.
            before = service.client.requests
            service.refresh()
            self.assertEqual(service.client.requests - before, 1)

    def test_an_earlier_history_start_extends_the_cache(self):
        start = self.days[-1] - timedelta(days=400)
        with self.dashboard(history_start=start.isoformat()) as browser:
            service = browser.app.state.service
            service.refresh()
            self.assertGreaterEqual(service.cache.first_day("close:sse"), start.isoformat())
            self.assertGreaterEqual(service.cache.first_day("yield:cn"), start.isoformat())
        with self.dashboard() as browser:
            service = browser.app.state.service
            service.refresh()
            for key in ("close:sse", "yield:cn", "macro:cpi", "pe:hs300"):
                self.assertLess(service.cache.first_day(key), start.isoformat(), key)
            self.assertEqual(service.cache.first_day("close:sse")[:4], str(self.days[0].year))
        with self.dashboard(history_start=start.isoformat()) as browser:
            service = browser.app.state.service
            service.refresh()
            self.assertGreaterEqual(service.cache.first_day("close:sse"), start.isoformat())

    def test_a_hole_backfilled_after_the_cache_was_filled_is_read(self):
        # Production on 2026-12-12: the gold cache ran 2015 → 2021-01-12, then 2025-12-01 onwards, because
        # fx_daily was still being backfilled when the dashboard first read it.
        hole = (date(2022, 3, 1), date(2025, 11, 30))
        self.database_url = self.database_url.replace("business.sqlite3", "gapped.sqlite3")
        seed_dashboard(self.database_url, end=self.end, years=6.3, fx_gaps={"XAUUSD.FXCM": hole})
        clock = [1_000_000.0]
        with TestClient(self.api_app(), base_url=API) as api, self.dashboard() as browser:
            service = browser.app.state.service
            service.client.client = api
            service.clock = lambda: clock[0]
            service.refresh()
            self.assertEqual(service.gaps("close:gold"), [("2022-03-01", "2025-11-30")])
            gold_days = {day for day, _ in service._points("close:gold", "bid_close")}
            self.assertFalse([day for day in gold_days if "2023" <= day < "2025"])
            portfolio_days = browser.get("/api/assets").json()["portfolio"]["d"]
            self.assertTrue(portfolio_days)
            self.assertEqual(service.gaps("fx:usdcnh"), [])

            # Nothing new upstream: gold is not read again within a day.
            reads = self.record_reads(service)
            clock[0] += 7200
            service.refresh()
            self.assertNotIn("XAUUSD.FXCM", reads)

        rows = [{"ts_code": "XAUUSD.FXCM", "trade_date": compact(day), "bid_close": "1900"}
                for day in (hole[0] + timedelta(days=index) for index in range((hole[1] - hole[0]).days + 1))
                if day.weekday() < 5]
        with closing(Store(self.database_url)) as store:
            store.commit_partition(load_profiles()["fx_daily"], "backfill-gold", {}, rows)
        with TestClient(self.api_app(), base_url=API) as api, self.dashboard() as browser:
            service = browser.app.state.service
            service.client.client = api
            service.clock = lambda: clock[0]
            # max_date and min_date did not move; the catalog row_count did.
            clock[0] += 3601
            service.refresh()
            self.assertEqual(service.gaps("close:gold"), [])
            portfolio_days = browser.get("/api/assets").json()["portfolio"]["d"]
            self.assertLessEqual({"2023", "2024"}, {day[:4] for day in portfolio_days})
            status = browser.get("/api/status").json()["series"]["close:gold"]
            self.assertEqual((status["gaps"], status["gap_checked_at"]), ([], clock[0]))

    def test_each_series_keeps_what_its_cards_need(self):
        self.database_url = self.database_url.replace("business.sqlite3", "long.sqlite3")
        days = seed_dashboard(self.database_url, end=self.end, years=11.3)
        with TestClient(self.api_app(), base_url=API) as api, self.dashboard() as browser:
            service = browser.app.state.service
            service.client.client = api
            service.today = lambda: self.end
            service.refresh()
            start = days[0].isoformat()
            # Closes, equal-weight PE, crowding and industry PE keep the table's whole history.
            for key in ("close:sse", "close:nasdaq", "close:gold", "close:btc", "ewpe:hs300", "pe:cyb", "crowding",
                        "industry:801780.SI"):
                self.assertEqual(service.cache.first_day(key), start, key)
            self.assertEqual(service.cache.first_day("close:oil"), "2016-12-13")
            # The others keep their window, counted back from the series' own latest day (months for macro).
            for key, months in (("dxy", 60), ("fx:usdcnh", 60), ("macro:cpi", 60), ("yield:cn", 24),
                                ("credit:aaa", 24), ("repo", 3)):
                first, last = service.cache.first_day(key), service.cache.last_day(key)
                self.assertGreaterEqual(first, months_before(last, months), key)
                self.assertLessEqual(first, (date.fromisoformat(months_before(last, months))
                                             + timedelta(days=7)).isoformat(), key)
            self.assertEqual(service.cache.first_day("macro:cpi"), months_before(service.cache.last_day("macro:cpi"), 60))
            # Short rolling windows keep their own lookback.
            self.assertEqual(service.cache.first_day("news"), (self.end - timedelta(days=2)).isoformat())
            self.assertGreater(service.cache.first_day("flow:industry"), (self.end - timedelta(days=60)).isoformat())

            assets = {item["id"]: item for item in browser.get("/api/assets").json()["assets"]}
            chart_start = months_before(days[-1].isoformat(), 60)
            for asset in ("sse", "gold", "btc", "nasdaq"):
                item = assets[asset]
                self.assertGreaterEqual(item["sparkD"][0], chart_start, asset)
                self.assertEqual(item["pos"]["window"], "近10年", asset)
                self.assertGreaterEqual(item["pos"]["start"], months_before(item["date"], 120), asset)
                self.assertEqual((item["vol"]["window"], item["vol"]["start"]), (f"{start[:4]}年以来", start), asset)
                self.assertEqual(item["trend"]["start"][:4], str(days[0].year + 1), asset)
            # Brent starts on 2016-12-13, three days after the 10-year start: still within the grace.
            self.assertEqual((assets["oil"]["pos"]["window"], assets["oil"]["vol"]["window"]),
                             ("近10年", "2016年以来"))
            self.assertGreaterEqual(browser.get("/api/assets").json()["portfolio"]["d"][0], chart_start)
            # The US deviation percentile counts every day after the 3-year warm-up.
            deviation = assets["nasdaq"]["val"]
            self.assertEqual(deviation["window"], f"{deviation['start'][:4]}年以来")
            self.assertLess(deviation["start"], months_before(days[-1].isoformat(), 84))
            self.assertEqual(assets["hs300"]["val"]["window"], f"{start[:4]}年以来")
            self.assertEqual(assets["hs300"]["top5"]["window"], f"{start[:4]}年以来")
            macro = {card["id"]: card for card in browser.get("/api/macro").json()["cards"]}
            self.assertEqual((macro["cpi"]["window"], macro["dxy"]["window"], macro["usdcnh"]["window"]),
                             ("近5年", "近5年", "近5年"))
            self.assertEqual(macro["dr007"]["window"], "近3月")
            industry = browser.get("/api/industry").json()
            self.assertEqual({item["window"] for item in industry["items"]}, {"近10年"})
            for item in industry["items"]:
                self.assertEqual(item["windows"]["all"]["pe"]["start"], start)
                self.assertEqual(item["windows"]["5y"]["pe"]["window"], "近5年")
            status = browser.get("/api/status").json()["series"]
            self.assertEqual((status["close:sse"]["keep"], status["yield:cn"]["keep"], status["news"]["keep"]),
                             ("full", "24 months", "rolling 0.02 years"))

    def test_a_series_whose_fields_changed_is_read_again(self):
        import json
        import sqlite3
        with self.dashboard() as browser:
            service = browser.app.state.service
            service.today = lambda: self.end
            service.refresh()
        # A cache written before flow rows carried close: the month's price change cannot be computed.
        with closing(sqlite3.connect(self.cache_path)) as db, db:
            for day, ident, payload in db.execute(
                    "SELECT day, ident, payload FROM series_rows WHERE series = 'flow:industry'").fetchall():
                row = json.loads(payload)
                row.pop("close")
                db.execute("UPDATE series_rows SET payload = ? WHERE series = 'flow:industry' AND day = ? AND ident = ?",
                           (json.dumps(row), day, ident))
            db.execute("UPDATE series_state SET version = NULL WHERE series = 'flow:industry'")
        with self.dashboard() as browser:
            service = browser.app.state.service
            service.today = lambda: self.end
            service.refresh()
            month = browser.get("/api/flow").json()["month"]
            self.assertIsNotNone(month["inflow"][0]["chg"])
            self.assertEqual(service.cache.state("flow:industry")["version"], 2)
            # Series whose spec did not change keep their rows and are not read again.
            before = service.client.requests
            service.refresh()
            self.assertEqual(service.client.requests - before, 1)

    def test_unfillable_hole_is_probed_once_a_day(self):
        self.database_url = self.database_url.replace("business.sqlite3", "gapped.sqlite3")
        seed_dashboard(self.database_url, end=self.end, fx_gaps={"XAUUSD.FXCM": (date(2024, 3, 1), date(2024, 6, 30))})
        clock = [1_000_000.0]
        with TestClient(self.api_app(), base_url=API) as api, self.dashboard() as browser:
            service = browser.app.state.service
            service.client.client = api
            service.clock = lambda: clock[0]
            service.refresh()
            reads = self.record_reads(service)
            for step, expected in ((3600 * 23, 0), (3601, 1)):
                clock[0] += step
                service.refresh()
                self.assertEqual(reads.count("XAUUSD.FXCM"), expected)
            self.assertEqual(service.gaps("close:gold"), [("2024-03-01", "2024-06-30")])

    @staticmethod
    def slow_wide_reads(service, *, unreadable_before=None, max_days=31, dataset="yc_cb"):
        """Answer ``dataset`` like production yc_cb: a read spanning more than ``max_days`` times out with a 503."""
        reads, rows = [], service.client.rows

        def reading(name, **options):
            if name == dataset:
                first = date.fromisoformat(iso_day(options["start"]))
                last = date.fromisoformat(iso_day(options["end"])) if options.get("end") else service.today()
                reads.append((first, last))
                if (last - first).days >= max_days or (unreadable_before and first < unreadable_before):
                    raise UpstreamError(503, "query_timeout", "数据库查询超时，请稍后重试")
            return rows(name, **options)

        service.client.rows = reading
        return reads

    def test_curve_history_is_read_a_month_at_a_time(self):
        # Production on 2026-12-14: yield:cn still started 2025-11-27; even #65's yearly windows timed out.
        recent = (self.end - timedelta(days=300)).isoformat()
        with self.dashboard(history_start=recent) as browser:
            browser.app.state.service.refresh()
        with self.dashboard() as browser:
            service = browser.app.state.service
            service.today = lambda: self.end
            reads = self.slow_wide_reads(service)
            service.refresh()
            state = service.cache.state("yield:cn")
            self.assertIsNone(state["head_error"])
            self.assertIsNotNone(state["head_checked_at"])
            last = service.cache.last_day("yield:cn")
            self.assertLessEqual(service.cache.first_day("yield:cn"),
                                 (date.fromisoformat(months_before(last, 24)) + timedelta(days=7)).isoformat())
            self.assertGreaterEqual(service.cache.first_day("yield:cn"), months_before(last, 24))
            self.assertEqual(service.gaps("yield:cn"), [])
            # Every read was a window of at most 31 days; none was tried whole and refused first.
            self.assertTrue(reads)
            self.assertTrue(all((last - first).days < 31 for first, last in reads))
            macro = {card["id"]: card for card in browser.get("/api/macro").json()["cards"]}
            self.assertEqual(macro["y10"]["window"], "近2年")

    def test_windows_that_still_time_out_are_halved(self):
        with self.dashboard() as browser:
            service = browser.app.state.service
            service.today = lambda: self.end
            reads = self.slow_wide_reads(service, max_days=10)
            service.refresh()
            self.assertIsNone(service.cache.state("yield:cn")["head_error"])
            self.assertEqual(service.gaps("yield:cn"), [])
            self.assertLess(service.cache.first_day("yield:cn"),
                            (date.fromisoformat(months_before(service.cache.last_day("yield:cn"), 24))
                             + timedelta(days=10)).isoformat())
            answered = [(first, last) for first, last in reads if (last - first).days < 10]
            self.assertTrue(answered)
            # 31-day windows time out, then 15-day ones; the 7-day halves answer.
            self.assertTrue(all((last - first).days <= 6 for first, last in answered))

    def test_other_wide_ranges_are_tried_whole_then_split(self):
        with self.dashboard() as browser:
            service = browser.app.state.service
            service.today = lambda: self.end
            reads = self.slow_wide_reads(service, max_days=366, dataset="index_daily")
            service.refresh()
            sse_first = service.cache.first_day("close:sse")
            self.assertEqual(sse_first, self.days[0].isoformat())
            # One whole read per index_daily code is refused, then the yearly windows answer.
            self.assertEqual(len([read for read in reads if (read[1] - read[0]).days >= 366]), 4)

    def test_failed_head_fill_waits_a_day_and_keeps_its_error(self):
        recent = (self.end - timedelta(days=300)).isoformat()
        with self.dashboard(history_start=recent) as browser:
            browser.app.state.service.refresh()
        clock = [1_000_000.0]
        with self.dashboard() as browser:
            service = browser.app.state.service
            service.today = lambda: self.end
            service.clock = lambda: clock[0]
            reads = self.slow_wide_reads(service, unreadable_before=self.end - timedelta(days=700))
            service.refresh()
            # The newest window still landed, so the next attempt starts from there.
            first = service.cache.first_day("yield:cn")
            self.assertLess(first, (self.end - timedelta(days=600)).isoformat())
            status = browser.get("/api/status").json()["series"]["yield:cn"]
            self.assertEqual((status["error"], status["head_error"]), (None, "数据库查询超时，请稍后重试"))

            older = [read for read in reads if read[0].isoformat() < recent]
            clock[0] += 600
            service.refresh()
            self.assertEqual(len([read for read in reads if read[0].isoformat() < recent]), len(older))
            clock[0] += 86400
            service.refresh()
            self.assertGreater(len([read for read in reads if read[0].isoformat() < recent]), len(older))

    def test_cache_created_before_the_upgrade_is_migrated(self):
        import sqlite3
        with closing(sqlite3.connect(self.cache_path)) as db, db:
            db.execute("CREATE TABLE series_state (series TEXT PRIMARY KEY, attempted_at REAL, seen_max TEXT, error TEXT)")
            db.execute("INSERT INTO series_state VALUES ('close:sse', 1, '2026-01-01', NULL)")
        with self.dashboard() as browser:
            service = browser.app.state.service
            self.assertEqual(service.cache.state("close:sse")["seen_max"], "2026-01-01")
            self.assertTrue(service.refresh())
            self.assertIsNotNone(service.cache.state("close:sse")["head_checked_at"])

    def test_missing_grant_becomes_a_placeholder(self):
        self.accounts.set_dataset_grants("hangqing", [item for item in DASHBOARD_GRANTS if item != "index_global"])
        with self.dashboard() as browser:
            browser.app.state.service.refresh()
            by_id = {item["id"]: item for item in browser.get("/api/assets").json()["assets"]}
            self.assertTrue(by_id["nasdaq"]["placeholder"])
            self.assertIn("用户管理", by_id["nasdaq"]["reason"])
            self.assertIsNone(browser.get("/api/assets").json()["portfolio"])
            self.assertFalse(browser.get("/api/status").json()["datasets"]["index_global"]["granted"])

    def test_news_without_a_grant_says_so(self):
        self.accounts.set_dataset_grants("hangqing", [item for item in DASHBOARD_GRANTS if item != "sina_flash_news"])
        with self.dashboard() as browser:
            browser.app.state.service.refresh()
            gold = next(item for item in browser.get("/api/assets").json()["assets"] if item["id"] == "gold")
            self.assertEqual(gold["news"]["items"], [])
            self.assertIn("sina_flash_news", gold["news"]["reason"])

    def test_weekend_bitcoin_close_does_not_move_the_as_of_day(self):
        saturday = self.end + timedelta(days=(5 - self.end.weekday()) % 7)
        with closing(Store(self.database_url)) as store:
            store.commit_partition(load_profiles()["global_asset_daily"], "weekend", {}, [
                {"ts_code": "BTCUSD", "name": "BTCUSD", "trade_date": (saturday - timedelta(days=1)).isoformat(),
                 "close": "970000", "source": "fixture"},
                {"ts_code": "BTCUSD", "name": "BTCUSD", "trade_date": saturday.isoformat(), "close": "999999",
                 "source": "fixture"}])
        self.api = self.enterContext(TestClient(self.api_app(), base_url=API))
        with self.dashboard() as browser:
            self.assertTrue(browser.app.state.service.refresh())
            assets = browser.get("/api/assets").json()
        btc = next(item for item in assets["assets"] if item["id"] == "btc")
        self.assertEqual((btc["date"], btc["vol"]["perYear"]), (saturday.isoformat(), 244))
        self.assertEqual(assets["asOf"], self.days[-1].isoformat())
        self.assertNotEqual(assets["banner"], "btc")

    def test_live_quotes_are_shared_between_visitors(self):
        with self.dashboard() as browser:
            service = browser.app.state.service
            live = browser.get("/api/live").json()
            self.assertEqual(live["quotes"]["sse"]["p"], 3100.5)
            self.assertAlmostEqual(live["quotes"]["sse"]["c"], (3100.5 / 3080 - 1) * 100, places=2)
            self.assertEqual(live["quotes"]["nasdaq"]["p"], 15000.0)
            self.assertEqual(live["quotes"]["gold"]["c"], 0.42)
            self.assertEqual(live["errors"], [])
            self.assertEqual((live["quotes"]["oil"]["c"], live["quotes"]["btc"]["c"]), (0.73, -1.84))
            self.assertNotIn("pending", live)
            before = service.client.requests
            browser.get("/api/live")
            self.assertEqual(service.client.requests, before)

    def test_flow_optional_datasets_pass_through_public_api_and_cache(self):
        profiles = load_profiles()
        dates = [compact(d) for d in self.days[-2:]]
        data = {
            "moneyflow_mkt_dc": [dict(trade_date=dates[-1], net_amount=-30, buy_lg_amount=20, buy_elg_amount=-50)],
            "sw_industry_rotation": [
                dict(trade_date=dates[-1], ind_code=f"{801000+i}.SI", ind_name=f"行业{i}",
                     n_members=30, amount_share=100/31, hhi=0.1, rotation_speed=2, above_ma20=50, coverage_pct=98)
                for i in range(31)],
            "etf_share_size": [dict(trade_date=d, ts_code=c, etf_name="示例", exchange=ex,
                                    total_share=1000+10*i, nav=2)
                               for i,d in enumerate(dates) for c,ex in (("510300.SH","SSE"),("159919.SZ","SZSE"))],
            "fund_adj": [dict(trade_date=d, ts_code=c, adj_factor=1)
                         for d in dates for c in ("510300.SH", "159919.SZ")],
        }
        with closing(Store(self.database_url)) as store:
            for dataset, rows in data.items():
                store.commit_partition(profiles[dataset], "funds", {}, rows)
        self.accounts.set_dataset_grants("hangqing", [*DASHBOARD_GRANTS, *data])
        with self.dashboard() as browser:
            service = browser.app.state.service
            service.today = lambda: self.end
            service.clock = self.sector_time.timestamp
            service.refresh()
            body = browser.get("/api/flow?part=daily").json()
            self.assertEqual(body["market"], {"net": -30, "large": 20, "extraLarge": -50, "asOf": self.end.isoformat(),
                                               "source": "东财"})
            self.assertEqual(len(body["rotation"]["items"]), 31)
            self.assertEqual(body["etf"]["checked"], 2)
            self.assertEqual(body["etf"]["totals"]["net"], 40)
            granted = browser.get("/api/status").json()["flowDatasets"]
            self.assertEqual(set(granted), set(data))
            self.assertTrue(all(entry["granted"] for entry in granted.values()))

    def test_restricted_realtime_needs_a_grant(self):
        self.accounts.set_dataset_grants("hangqing", list(OFFLINE_DATASETS))
        with self.dashboard() as browser:
            live = browser.get("/api/live").json()
            self.assertIn("sse", live["quotes"])
            self.assertNotIn("gold", live["quotes"])
            self.assertEqual({item["dataset"] for item in live["errors"]}, {"rt_global_idx", "rt_precious", "rt_global_quote"})
            browser.app.state.service.refresh()
            live = browser.get("/api/flow").json()["live"]
            self.assertTrue(live["placeholder"])
            self.assertEqual(live["reason"], "看板账号未授权 rt_sector_flow")
            self.assertEqual(live["market"], {"reason": "看板账号未授权 rt_market_flow"})

    def test_live_flow_uses_only_one_persisted_round_not_old_boards_or_their_price_change(self):
        # The fixture's quote has microseconds, f124 is in whole seconds.
        now = self.sector_time.replace(microsecond=0) + timedelta(seconds=1)
        items = [{"f12": "BK0428", "f14": "电力", "f62": -1e8, "f184": -2, "f3": 8,
                  "f124": int(now.timestamp())},
                 {"f12": "BK0427", "f14": "板块甲", "f62": 3e8, "f184": 5, "f3": -4,
                  "f124": int(now.timestamp())}]
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"rc": 0, "data": {
            "total": 2, "diff": items}}))
        with closing(Store(self.database_url)) as store:
            self.assertEqual(update_sector_flow(store, transport=transport, now=now)["rows"], 2)
        with self.dashboard() as browser:
            service = browser.app.state.service
            service.refresh()
            service.clock = now.timestamp
            live = browser.get("/api/flow").json()["live"]
            self.assertEqual((live["total"], live["missing"], live["totalNet"]), (2, 8, 2e8))
            self.assertEqual(len(live["missingBoards"]), 8)
            self.assertEqual(live["rosterAsOf"], self.days[-1].isoformat())
            self.assertTrue(all(item["name"] for item in live["missingBoards"]))
            self.assertEqual(live["inflow"][0]["pct"], 5)
            self.assertEqual(live["outflow"][0]["net"], -1e8)
            self.assertFalse(live["timeIsCollection"])
            self.assertFalse(live["stale"])

    def test_missing_snapshots_and_other_503s_have_distinct_messages(self):
        with self.dashboard() as browser:
            service = browser.app.state.service
            service._flow_codes = ("BK9999.DC",)
            missing = service._read_flow_live()
            self.assertIn("1 个行业均未读到", missing["reason"])
            with patch.object(service.client, "realtime", side_effect=UpstreamError(503, "query_busy", "服务繁忙")):
                self.assertIn("服务繁忙", service._read_flow_live()["reason"])

    def test_pages_headers_and_transport(self):
        with self.dashboard() as browser:
            page = browser.get("/")
            self.assertEqual(page.status_code, 200)
            self.assertIn("/assets/dashboard.js", page.text)
            self.assertIn('href="/license"', page.text)
            self.assertIn("许可与使用说明", page.text)
            self.assertIn('href="/mit"', page.text)
            self.assertIn("script-src 'self'", page.headers["Content-Security-Policy"])
            self.assertEqual(browser.get("/assets/dashboard.css").status_code, 200)
            self.assertEqual(browser.get("/assets/license.css").status_code, 200)
            license_page = browser.get("/license")
            self.assertEqual(license_page.status_code, 200)
            self.assertIn("本站数据不可再分发", license_page.text)
            self.assertIn("页面或接口如已标明来源，请保留", license_page.text)
            self.assertNotIn("Tushare", license_page.text)
            self.assertNotIn("穿透", license_page.text)
            mit_page = browser.get("/mit")
            self.assertEqual(mit_page.status_code, 200)
            self.assertIn("MIT License", mit_page.text)
            self.assertIn("Copyright (c) 2026 benwang", mit_page.text)
            self.assertEqual(browser.get("/assets/../dashboard.py").status_code, 404)
            self.assertEqual(browser.get("/assets/other.js").status_code, 404)
            self.assertEqual(browser.get("/api/assets").headers["Cache-Control"], "no-store")
            self.assertEqual(browser.post("/api/live").status_code, 405)
            self.assertEqual(browser.get("http://hangqing.example.test/api/live").status_code, 400)
            self.assertEqual(browser.get("https://evil.example.test/").status_code, 400)
            self.assertNotIn(self.key, browser.get("/api/status").text)


if __name__ == "__main__":
    unittest.main()
