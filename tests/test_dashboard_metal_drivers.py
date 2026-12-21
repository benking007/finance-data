"""Local, synthetic API rows for the gold and silver drivers."""

from contextlib import closing
from datetime import date
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from financedb.catalog import load_profiles
from financedb.dashboard import DashboardService
from financedb.dashboard_data import SeriesCache
from financedb.dashboard_metal_drivers import build_drivers, driver_specs
from financedb.official_remaining import parse_cftc_other
from financedb.official_sources import NYFED_NOTICE
from financedb.public_query import PublicQuery
from financedb.storage import Store


DAY = "2026-12-15"


class MetalDriversTest(unittest.TestCase):
    def setUp(self):
        self.cache = self.enterContext(closing(SeriesCache(":memory:")))
        self.service = DashboardService(Mock(), self.cache, today=lambda: date.fromisoformat(DAY))

    def seed(self, key, rows):
        items = [(day, str(i), row) for i, (day, row) in enumerate(rows)]
        self.cache.replace_rows(key, items, since="", keep_from="")

    def cards(self):
        return {item["id"]: item for item in build_drivers(self.service)["drivers"]}

    def test_public_query_projections_and_code_filters(self):
        """Exercise the real ingestion parser and public API with other contracts on the same dates."""
        store = self.enterContext(closing(Store("sqlite://")))
        store.initialize()
        profiles = load_profiles()
        other_futures = parse_cftc_other([
            {"cftc_contract_market_code": code, "contract_market_name": name,
             "report_date_as_yyyy_mm_dd": DAY, "noncomm_positions_long_all": count,
             "noncomm_positions_short_all": "35", "open_interest_all": "200"}
            for code, name, count in [("084691", "SILVER", "29"), ("067651", "CRUDE OIL", "80")]
        ])
        fixture = {
            "us_tycr": [{"date": "20261215", "y2": "4.07", "y10": "4.25"}],
            "us_trycr": [{"date": "20261215", "y10": "1.98"}],
            "nyfed_reference_rate": [{"effective_date": DAY, "rate_code": code, "percent_rate": value}
                                     for code, value in (("EFFR", "3.70"), ("SOFR", "3.76"))],
            "issuer_bullion_holding": [{"as_of": DAY, "ticker": code, "tons": value}
                                       for code, value in (("GLD", "95"), ("SLV", "67.4"), ("IAU", "120"))],
            "cftc_comex_gold": [{"report_date": DAY, "noncomm_net": "0"}],
            "cftc_futures_cot": other_futures,
            "gold_reserves": [{"month": "202611", "gold_oz": "7000", "gold_usd": "2600", "ann_date": "20261207"}],
            "cn_retail": [{"period_end": "2026-02-28", "indicator_code": code, "value": value}
                          for code, value in (("110232460", "2.1"), ("110232468", "1.8"))],
        }
        for dataset, rows in fixture.items():
            store.commit_partition(profiles[dataset], dataset, {}, rows)
        scope = SimpleNamespace(scopes=dict.fromkeys(fixture), csv=False)
        api = self.enterContext(closing(PublicQuery(store, profiles, b"x" * 32)))
        self.service.client.rows.side_effect = lambda dataset, **kw: api.rows(dataset, scope, **kw)["rows"]
        self.service.catalog = {item["id"]: item for item in api.datasets(scope)["datasets"]}
        for spec in driver_specs():
            self.service._sync(spec)
        result = build_drivers(self.service)
        cards = {item["id"]: item for item in result["drivers"]}
        for key, expected in {"effr": 3.70, "us2": 4.07, "real10": 1.98, "breakeven": 2.27,
                              "silverCOT": -6, "comex": 0, "gld": 95, "slv": 67.4}.items():
            self.assertEqual(cards[key]["points"], [[DAY, expected]], key)
        self.assertEqual(cards["reserves"]["points"], [["2026-11-01", 2177.243376]])
        self.assertEqual(cards["reserves"]["unit"], "吨")
        self.assertEqual(cards["retail"]["points"], [["2026-02-28", 2.1]])
        self.assertEqual(result["nyfedNotice"], NYFED_NOTICE)
        self.assertEqual([call.kwargs["code"] for call in self.service.client.rows.call_args_list
                          if call.args[0] == "cftc_futures_cot"], ["084691"])
        self.service.client.rows.reset_mock()
        for spec in driver_specs():
            self.service._sync(spec)
        self.service.client.rows.assert_not_called()

    def test_rates_require_the_same_day_and_retain_negative_real_rates(self):
        self.service.catalog = {"us_tycr": {}, "us_trycr": {}}
        self.seed("metal:nominal", [(DAY, {"y10": 4.10, "y2": 0})])
        self.seed("metal:real", [("2026-12-14", {"y10": 1.2})])
        cards = self.cards()
        self.assertIn("同日", cards["breakeven"]["reason"])
        self.assertEqual(cards["us2"]["points"], [[DAY, 0]])
        self.seed("metal:real", [(DAY, {"y10": -0.23})])
        self.assertEqual(self.cards()["breakeven"]["points"], [[DAY, 4.33]])

    def test_existing_series_trimmed_to_five_years_and_failed_reads_redacted(self):
        self.service.catalog = {"global_asset_daily": {}, "usd_index_daily": {}, "fx_daily": {},
                                "issuer_bullion_holding": {}}
        self.seed("close:oil", [("2021-12-14", {"close": 2}), ("2021-12-15", {"close": 3}), (DAY, {"close": 4})])
        self.seed("dxy", [(DAY, {"dxy": "NaN"})])
        self.seed("fx:usdcnh", [("2026-12-14", {"bid_close": 7}), (DAY, {"bid_close": -1})])
        self.cache.set_state("metal:gld", attempted_at=9, seen_max=DAY, error="access-token-private")
        cards = self.cards()
        self.assertEqual(cards["oil"]["points"], [["2021-12-15", 3], [DAY, 4]])
        self.assertEqual(cards["usdcnh"]["points"], [["2026-12-14", 7]])
        self.assertIn("暂无", cards["dxy"]["reason"])
        self.assertIn("同步失败", cards["gld"]["reason"])
        self.assertNotIn("access-token-private", json.dumps(cards, allow_nan=False))

    def test_grant_revocation_hides_cached_values_and_news(self):
        self.seed("metal:effr", [(DAY, {"percent_rate": 3.25})])
        self.seed("metal:nominal", [(DAY, {"y10": 4.1})])
        self.seed("metal:real", [(DAY, {"y10": 2.1})])
        self.seed("news", [(DAY, {"pub_time": DAY + " 12:00:00", "title": "美联储会议纪要"})])
        self.service.catalog = {"us_tycr": {}}
        cards = self.cards()
        for key in ("real10", "effr", "breakeven"):
            self.assertEqual(cards[key]["points"], [])
            self.assertIn("未获授权", cards[key]["reason"])
        result = build_drivers(self.service)
        self.assertIsNone(result["nyfedNotice"])
        self.assertEqual(result["news"], [])
        self.assertIn("未获授权", result["newsReason"])

    def test_sina_headlines_only_recent_relevant_deduplicated_safe_links(self):
        self.service.catalog = {"sina_flash_news": {}}
        good = "https://finance.sina.cn/7x24/detail-10.d.html"
        self.seed("news", [
            (day, {"pub_time": f"{day} {hour}:00:00", "title": title, "url": link, "content": "body"})
            for day, hour, title, link in [
                (DAY, "17", "黄金周出游", None),
                (DAY, "16", "美联储议息会议", good),
                (DAY, "15", "美联储 议息会议", None),
                (DAY, "14", "白银有色铜冶炼项目", None),
                (DAY, "13", "央行购金", "https://sina.cn.bad.test/"),
                (DAY, "12", "白银库存下行", "javascript:alert(1)"),
                (DAY, "11", "俄乌停火谈判", None),
                (DAY, "10", "地缘政治风险", good),
                ("2026-12-01", "10", "黄金涨价", None),
            ]
        ])
        news = build_drivers(self.service)["news"]
        self.assertEqual([item["topic"] for item in news], ["美联储", "金银", "金银", "地缘"])
        self.assertEqual([item["url"] for item in news], [good, None, None, None])
        self.assertEqual(news[0]["time"], "2026-12-15 16:00")
        self.assertNotIn("body", json.dumps(news))

    def test_news_filters_retain_metal_markets_and_limit_each_topic(self):
        self.service.catalog = {"sina_flash_news": {}}
        titles = ["黄金期货走高", "银行间资金价格回落", "白银市场成交量上升", "黄金库存", "白银市公告", "黄金饰品"]
        self.seed("news", [(DAY, {"pub_time": f"{DAY} 14:{40 - i}:00", "title": title})
                           for i, title in enumerate(titles)])
        news = build_drivers(self.service)["news"]
        self.assertEqual([item["title"] for item in news], [titles[0], titles[2], titles[3]])
