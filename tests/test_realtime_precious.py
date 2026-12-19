from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from financedb.accounts import Accounts
from financedb.catalog import load_profiles
from financedb.public_api import create_public_api
from financedb.realtime import initialize_realtime, read_realtime, realtime_catalog, write_realtime
from financedb.realtime_flow_health import record_attempt
from financedb.realtime_precious import (
    cross_spread_row, daily_fallbacks, parse_tencent_fx, precious_enabled, precious_open, precious_rows, update_precious,
)
from financedb.storage import Store
from financedb.web import grantable_datasets


ORIGIN = "https://api.example.test"
OBSERVED = datetime(2026, 12, 8, 7, 30, tzinfo=timezone.utc)
# jin.js layout (sampled 2026-12-09): 0 current, 1 unused, 2 bid, 3 ask, 4 high, 5 low, 6 time,
# 7 previous close, 8 open, 12 date. hf_XAG keeps the reversed high/low seen on the live feed.
JIN = "\n".join((
    'var hq_str_hf_XAU="2650.50,2640.000,2650.50,2650.80,2655.00,2638.20,15:29:58,2640.00,2641.00,0,0,0,2026-12-08,伦敦金（现货黄金）";',
    'var hq_str_hf_XAG="30.125,,30.120,30.130,29.900,30.300,15:29:58,30.000,30.010,0,0,0,2026-12-08,伦敦银（现货白银）";',
    'var hq_str_hf_GC="2665.300,,2665.200,2665.400,2670.000,2650.000,15:29:57,2660.300,2661.000,0,1,1,2026-12-08,纽约黄金,0";',
    'var hq_str_gds_AUTD="618.90,0,618.80,618.95,620.50,614.10,15:29:59,616.00,616.50,30990,4.00,2.00,2026-12-08,黄金延期";',
    'var hq_str_SGE_AU9999="AU9999,黄金9999,0,618.20,0,615.00,616.00,619.00,615.50,0,0,0,0,0,0,0,'
    '2026-12-08 15:29:50,0.52%";',
))
EASTMONEY = {"rc": 0, "data": {"diff": [{"f2": 61850, "f3": 57, "f12": "AU9999", "f14": "黄金9999",
                                         "f17": 61600, "f18": 61500}]}}
TENCENT = ('v_whUSDCNY="310~美元人民币~USDCNY~7.2000~0~20261208152955~7.1950~7.1960~7.2050~7.1900~'
           '7.2010~7.2020~0.0050~0.07~0.12~0.12~-0.11~-0.59~-4.52~7.3~7.0~2026-12-08";')


class PreciousParsingTest(unittest.TestCase):
    def test_jin_and_eastmoney_rows(self):
        rows = precious_rows(JIN, EASTMONEY, observed=OBSERVED)
        self.assertEqual(sorted(rows), ["AU9999", "AUTD", "GC", "XAGUSD", "XAUUSD"])
        xau = rows["XAUUSD"]
        self.assertEqual((xau["current_price"], xau["last_close"], xau["change"], xau["change_percent"]),
                         (2650.5, 2640.0, 10.5, 0.4))
        self.assertEqual((xau["open"], xau["high"], xau["low"]), (2641.0, 2655.0, 2638.2))
        self.assertEqual((xau["date"], xau["update_time"]), ("2026-12-08", "15:29:58"))
        self.assertEqual(xau["source_time"], "2026-12-08T07:29:58.000000Z")
        silver = rows["XAGUSD"]
        self.assertEqual((silver["high"], silver["low"]), (30.3, 29.9))
        au = rows["AU9999"]
        self.assertEqual((au["current_price"], au["last_close"], au["change"], au["change_percent"]),
                         (618.5, 615.0, 3.5, 0.57))
        self.assertEqual(au["source"], "东方财富 push2")
        self.assertEqual(au["update_time"], "15:30:00")

    def test_autd_reuses_the_jin_layout_against_previous_close(self):
        autd = precious_rows(JIN, EASTMONEY, observed=OBSERVED)["AUTD"]
        self.assertEqual((autd["current_price"], autd["last_close"], autd["change"], autd["change_percent"]),
                         (618.9, 616.0, 2.9, 0.47))
        # Field 1 is 0 for gds_ entries; the open is field 8.
        self.assertEqual((autd["open"], autd["high"], autd["low"]), (616.5, 620.5, 614.1))
        self.assertEqual((autd["date"], autd["update_time"], autd["source"]),
                         ("2026-12-08", "15:29:59", "黄金价格网 jin.js"))
        self.assertEqual(autd["source_time"], "2026-12-08T07:29:59.000000Z")
        # The current price widens a stale range instead of falling outside it.
        live = 'var hq_str_gds_AUTD="621.00,0,620.90,621.10,620.50,614.10,15:30:01,616.00,0,0,0,0,2026-12-08,黄金延期";'
        autd = precious_rows(live, None, observed=OBSERVED)["AUTD"]
        self.assertEqual((autd["open"], autd["high"], autd["low"]), (None, 621.0, 614.1))

    def test_au9999_falls_back_to_jin_and_overlays_missing_previous_close(self):
        rows = precious_rows(JIN, None, observed=OBSERVED)
        self.assertEqual(rows["AU9999"]["current_price"], 618.2)
        self.assertEqual(rows["AU9999"]["source_time"], "2026-12-08T07:29:50.000000Z")
        no_previous = json.loads(json.dumps(EASTMONEY))
        no_previous["data"]["diff"][0]["f18"] = "-"
        rows = precious_rows(JIN, no_previous, observed=OBSERVED)
        self.assertEqual((rows["AU9999"]["last_close"], rows["AU9999"]["change"]), (615.0, 3.5))
        self.assertEqual(precious_rows("", {"rc": 102}, observed=OBSERVED), {})

    def test_tencent_rate(self):
        self.assertEqual(parse_tencent_fx(TENCENT), 7.2)
        self.assertIsNone(parse_tencent_fx('v_whUSDCNY="";'))

    def test_cross_spread_matches_fin_data_rounding(self):
        precious = precious_rows(JIN, EASTMONEY, observed=OBSERVED)
        daily = {"usdcnh": 7.25, "au_main": "AU2702.SHF", "au_close": 620.0, "au_trade_date": "20261207"}
        row = cross_spread_row(precious, 7.2, daily, observed=OBSERVED)
        equivalent = round(618.5 * 31.1034768 / 7.2, 2)
        self.assertEqual(row["spread_usd_per_oz"], round(equivalent - 2650.5, 2))
        self.assertEqual(row["spread_pct"], round(row["spread_usd_per_oz"] / 2650.5 * 100, 3))
        self.assertEqual(row["fut_spread_usd_per_oz"], round(round(620.0 * 31.1034768 / 7.2, 2) - 2665.3, 2))
        self.assertEqual((row["fx_source"], row["available"], row["fut_available"]), ("tencent:whUSDCNY", True, True))
        self.assertEqual(row["source_time"], "2026-12-08T07:29:57.000000Z")

        fallback = cross_spread_row(precious, None, daily, observed=OBSERVED)
        self.assertEqual((fallback["fx_rate"], fallback["fx_source"]), (7.25, "fx_daily:USDCNH.FXCM"))
        missing = cross_spread_row({"XAUUSD": precious["XAUUSD"]}, 7.2, {}, observed=OBSERVED)
        self.assertFalse(missing["available"])
        self.assertIsNone(missing["spread_pct"])
        self.assertIsNone(missing["source_time"])

    def test_trading_window_and_switch(self):
        cases = {
            datetime(2026, 12, 6, 21, 59, tzinfo=timezone.utc): False,  # Monday 05:59 Beijing
            datetime(2026, 12, 6, 22, 0, tzinfo=timezone.utc): True,
            datetime(2026, 12, 11, 21, 59, tzinfo=timezone.utc): True,  # Saturday 05:59
            datetime(2026, 12, 11, 22, 0, tzinfo=timezone.utc): False,
        }
        for moment, expected in cases.items():
            self.assertEqual(precious_open(moment), expected, moment)
        with patch.dict(os.environ, {"FINANCEDB_PRECIOUS_REALTIME": ""}):
            self.assertFalse(precious_enabled())
        with patch.dict(os.environ, {"FINANCEDB_PRECIOUS_REALTIME": "1"}):
            self.assertTrue(precious_enabled())


class PreciousStoreTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database_url = f"sqlite:///{directory / 'db.sqlite3'}"
        self.store = Store(self.database_url)
        self.addCleanup(self.store.close)
        self.store.initialize()
        initialize_realtime(self.store)
        profiles = load_profiles()
        self.store.apply_business_rows(profiles["fx_daily"], [
            {"ts_code": "USDCNH.FXCM", "trade_date": "20261204", "bid_close": 7.21},
            {"ts_code": "USDCNH.FXCM", "trade_date": "20261207", "bid_close": 7.23},
        ])
        self.store.apply_business_rows(profiles["fut_mapping"], [
            {"ts_code": "AU.SHF", "trade_date": "20261207", "mapping_ts_code": "AU2702.SHF"},
        ])
        self.store.apply_business_rows(profiles["fut_daily"], [
            {"ts_code": "AU2702.SHF", "trade_date": "20261207", "close": 621.5},
        ])

    def test_daily_fallbacks_read_latest_rows(self):
        self.assertEqual(daily_fallbacks(self.store), {"usdcnh": 7.23, "au_main": "AU2702.SHF",
                                                       "au_close": 621.5, "au_trade_date": "20261207"})

    def test_update_writes_both_tables_from_fixtures(self):
        requested = []

        def respond(request):
            requested.append(request.url.host)
            if request.url.host == "res.huangjinjiage.com.cn":
                if request.url.scheme == "http":
                    return httpx.Response(301, headers={"Location": "https://res.huangjinjiage.com.cn/jin.js"})
                return httpx.Response(200, content=JIN.encode("gbk"))
            if request.url.host == "push2.eastmoney.com":
                self.assertEqual(request.url.params["secids"], "118.AU9999")
                return httpx.Response(200, json=EASTMONEY)
            if request.url.host == "qt.gtimg.cn":
                return httpx.Response(200, content=TENCENT.encode("gbk"))
            raise AssertionError(request.url)

        reports = update_precious(self.store, transport=httpx.MockTransport(respond), now=OBSERVED)
        self.assertEqual([(item["id"], item["status"], item["rows"]) for item in reports],
                         [("rt_precious", "complete", 5), ("gold_cross_spread", "complete", 1)])
        self.assertEqual(sorted(requested), ["push2.eastmoney.com", "qt.gtimg.cn", "res.huangjinjiage.com.cn"])
        stored = read_realtime(self.store, "rt_precious", ("XAUUSD", "AU9999", "AUTD"))
        self.assertEqual(stored["XAUUSD"]["change_percent"], 0.4)
        self.assertEqual(stored["XAUUSD"]["source"], "黄金价格网 jin.js")
        self.assertEqual((stored["AUTD"]["current_price"], stored["AUTD"]["change_percent"]), (618.9, 0.47))
        spread = read_realtime(self.store, "gold_cross_spread", ("AU9999-XAU",))["AU9999-XAU"]
        self.assertTrue(spread["available"])
        self.assertEqual(spread["au_main_contract"], "AU2702.SHF")
        self.assertEqual(spread["fx_source"], "tencent:whUSDCNY")

    def test_upstream_outage_keeps_spread_unavailable(self):
        with self.assertLogs("financedb.realtime_precious", "WARNING"):
            reports = update_precious(self.store, transport=httpx.MockTransport(lambda request: httpx.Response(502)),
                                      now=OBSERVED)
        self.assertEqual([(item["status"], item["rows"]) for item in reports], [("failed", 0), ("partial", 1)])
        spread = read_realtime(self.store, "gold_cross_spread", ("AU9999-XAU",))["AU9999-XAU"]
        self.assertFalse(spread["available"])
        self.assertEqual(spread["fx_source"], "fx_daily:USDCNH.FXCM")
        self.assertEqual(reports[0]["message"],
                         "缺少 AU9999, AUTD, GC, XAGUSD, XAUUSD；jin.js HTTP 502；东方财富 HTTP 502；腾讯汇率 HTTP 502")
        self.assertNotIn("ut=", reports[1]["message"])

    def test_failure_reasons_reach_the_report(self):
        def respond(request):
            if request.url.host == "res.huangjinjiage.com.cn":
                return httpx.Response(200, content=b"<html>challenge</html>")
            if request.url.host == "push2.eastmoney.com":
                return httpx.Response(200, json=EASTMONEY)
            raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]", request=request)

        with self.assertLogs("financedb.realtime_precious", "WARNING"):
            reports = update_precious(self.store, transport=httpx.MockTransport(respond), now=OBSERVED)
        self.assertEqual([(item["status"], item["rows"]) for item in reports], [("partial", 1), ("partial", 1)])
        self.assertEqual(reports[0]["message"],
                         "缺少 AUTD, GC, XAGUSD, XAUUSD；腾讯汇率 ConnectError: [SSL: CERTIFICATE_VERIFY_FAILED]；"
                         "jin.js 未解析到 hf_XAU、hf_XAG、hf_GC、gds_AUTD（22 字节）")
        self.assertTrue(reports[1]["message"].startswith("现货价差的输入不全，available=false；腾讯汇率"))


class RestrictedRealtimeApiTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database_url = f"sqlite:///{directory / 'realtime.sqlite3'}"
        accounts_path = directory / "accounts.sqlite3"
        self.accounts = Accounts(accounts_path)
        user, _ = self.accounts.register("lingwu", "fixture-only-password")
        key, _ = self.accounts.generate_api_key(user["id"])
        self.header = {"X-API-Key": key}
        with closing(Store(self.database_url)) as store:
            store.initialize()
            initialize_realtime(store)
            now = datetime.now(timezone.utc).isoformat()
            write_realtime(store, "rt_precious", {"XAUUSD": {
                "ts_code": "XAUUSD", "current_price": 2650.5, "last_close": 2640.0, "change": 10.5,
                "change_percent": 0.4, "source": "黄金价格网 jin.js", "source_time": now, "collected_at": now}})
        self.enterContext(patch.dict(os.environ, {"FINANCEDB_REALTIME_PUBLISHED_DATASETS": "",
                                                  "FINANCEDB_REALTIME_DATABASE_URL": "", "TUSHARE_TOKEN": ""}))
        self.app = create_public_api(origin=ORIGIN, database_url=self.database_url, accounts_path=accounts_path)

    def test_grant_gates_restricted_tables_only(self):
        with TestClient(self.app, base_url=ORIGIN) as browser:
            denied = browser.get("/v1/realtime/rt_precious", headers=self.header, params={"codes": "XAUUSD"})
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.json()["error_code"], "dataset_forbidden")
            self.assertEqual(browser.get("/v1/realtime", headers=self.header).json()["datasets"], [])
            unpublished = browser.get("/v1/realtime/rt_k", headers=self.header, params={"codes": "600000.SH"})
            self.assertEqual(unpublished.status_code, 404)

            self.accounts.change_dataset_grants(["lingwu"], ["rt_precious", "gold_cross_spread"])
            allowed = browser.get("/v1/realtime/rt_precious", headers=self.header, params={"codes": "XAUUSD,GC"})
            self.assertEqual(allowed.status_code, 200, allowed.text)
            payload = allowed.json()
            self.assertEqual(payload["missing_codes"], ["GC"])
            row, = payload["rows"]
            self.assertEqual((row["current_price"], row["source_layer"], row["stale"]), (2650.5, "platform", False))
            catalog = browser.get("/v1/realtime", headers=self.header).json()["datasets"]
            self.assertEqual([item["id"] for item in catalog], ["rt_precious", "gold_cross_spread"])
            # The 11 published tables still follow FINANCEDB_REALTIME_PUBLISHED_DATASETS only.
            self.assertEqual(browser.get("/v1/realtime/rt_k", headers=self.header,
                                         params={"codes": "600000.SH"}).status_code, 404)

    def test_market_flow_does_not_inherit_sector_or_public_grants(self):
        with closing(Store(self.database_url)) as store:
            now = datetime.now(timezone.utc).isoformat()
            write_realtime(store, "rt_market_flow", {"SHSZ": {
                "ts_code": "SHSZ", "net_amount": 42, "buy_lg_amount": 50, "buy_elg_amount": -8,
                "source_time": now, "collected_at": now}})
        with TestClient(self.app, base_url=ORIGIN, headers=self.header) as browser:
            self.accounts.set_dataset_grants("lingwu", ["rt_sector_flow"])
            endpoint = "/v1/realtime/rt_market_flow?codes=SHSZ"
            self.assertEqual(browser.get(endpoint).status_code, 403)
            self.accounts.set_dataset_grants("lingwu", ["rt_market_flow"])
            row, = browser.get(endpoint).json()["rows"]
            self.assertEqual((row["ts_code"], row["net_amount"], row["source_layer"]), ("SHSZ", 42, "platform"))
            self.assertEqual(browser.get("/v1/realtime/rt_sector_flow?codes=BK0001.DC").status_code, 403)
            self.accounts.set_dataset_grants("lingwu", [])
            self.assertEqual(browser.get(endpoint).status_code, 403)

    def test_failure_category_is_scoped_redacted_and_cleared_on_success(self):
        endpoint = "/v1/realtime/rt_sector_flow?codes=BK0001.DC"
        with closing(Store(self.database_url)) as store, TestClient(self.app, base_url=ORIGIN,
                                                                    headers=self.header) as browser:
            now = datetime.now(timezone.utc).isoformat()
            write_realtime(store, "rt_sector_flow", {"BK0001.DC": {"ts_code": "BK0001.DC", "net_amount": 42,
                           "source_time": now, "collected_at": now}})
            record_attempt(store, {"id": "rt_sector_flow", "status": "failed",
                                   "message": "东方财富 HTTP 502 https://example.test/?secret=private"})
            self.assertNotIn("private", str(store.read_operation("flow_attempt:rt_sector_flow")))
            self.assertEqual(browser.get(endpoint).status_code, 403)
            self.accounts.set_dataset_grants("lingwu", ["rt_sector_flow", "rt_precious"])
            body = browser.get(endpoint).json()
            self.assertEqual(body["last_failure"]["reason"], "东财返回 HTTP 502")
            self.assertEqual(body["rows"][0]["net_amount"], 42)
            self.assertNotIn("private", str(body))
            self.assertNotIn("last_failure", browser.get("/v1/realtime/rt_precious?codes=XAUUSD").json())
            record_attempt(store, {"id": "rt_sector_flow", "status": "complete"})
            self.assertNotIn("last_failure", browser.get(endpoint).json())

    def test_catalogs(self):
        self.assertNotIn("rt_precious", {item["id"] for item in realtime_catalog()})
        restricted = {item["id"]: item for item in grantable_datasets(load_profiles()) if item.get("restricted")}
        self.assertEqual(sorted(restricted), ["gold_cross_spread", "rt_global_idx", "rt_global_quote", "rt_market_flow",
                                              "rt_precious", "rt_sector_flow", "rt_sw_participation", "rt_us_k"])


if __name__ == "__main__":
    unittest.main()
