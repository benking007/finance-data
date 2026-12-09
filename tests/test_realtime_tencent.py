from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from financedb.accounts import Accounts
from financedb.public_api import create_public_api
from financedb.realtime import initialize_realtime, read_realtime, write_realtime, realtime_catalog, restricted_realtime_catalog
from financedb.realtime_tencent import (
    GLOBAL_INDEX_ALIASES, GLOBAL_INDEXES, UsQuotes, global_index_open, parse_quotes, quote_time, tencent_enabled, update_global_index,
)
from financedb.storage import Store


ORIGIN = "https://api.example.test"
OBSERVED = datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc)


def _line(symbol, name, echo, close, pre_close, open_, high, low, stamp, *, vol="0", amount="0"):
    fields = ["0"] * 40
    fields[:7] = ["100" if symbol.startswith("hk") else "200", name, echo, close, pre_close, open_, vol]
    fields[30], fields[33], fields[34], fields[37] = stamp, high, low, amount
    return f'v_{symbol}="{"~".join(fields)}";'


# Layout and clocks sampled from qt.gtimg.cn on 2026-12-09 14:06 Beijing time: Hong Kong quotes carry
# Hong Kong time with slashes, US quotes carry New York time with dashes.
HK_INDEXES = "\n".join((
    _line("hkHSI", "恒生指数", "HSI", "22406.060", "22552.780", "22408.600", "22453.090", "22294.890",
          "2026/12/09 13:50:58"),
    _line("hkHSTECH", "恒生科技指数", "HSTECH", "3517.380", "3548.750", "3512.870", "3539.940", "3493.880",
          "2026/12/09 13:50:58"),
    _line("hkHSCEI", "国企指数", "HSCEI", "7506.950", "7552.320", "7502.210", "7526.710", "7465.260",
          "2026/12/09 13:50:58"),
))
US_INDEXES = "\n".join((
    _line("usNDX", "纳斯达克100", ".NDX", "26691.38", "26454.18", "26560.38", "26785.72", "26456.17",
          "2026-12-08 17:15:59"),
    _line("usINX", "标普500", ".INX", "7257.08", "7222.54", "7235.29", "7270.10", "7204.89", "2026-12-08 16:27:48"),
    _line("usDJI", "道琼斯", ".DJI", "50738.80", "50420.61", "50448.94", "50771.34", "50262.12",
          "2026-12-08 16:30:37"),
    _line("usIXIC", "纳斯达克", ".IXIC", "24026.10", "23826.04", "23899.27", "24086.85", "23804.60",
          "2026-12-08 17:15:59"),
))
US_STOCKS = "\n".join((
    _line("usAAPL", "苹果", "AAPL.OQ", "354.05", "349.46", "350.63", "354.70", "348.16", "2026-12-08 16:00:01",
          vol="38083153", amount="13438777665"),
    _line("usBRK.B", "伯克希尔B", "BRK.B.N", "577.37", "576.28", "576.50", "578.50", "573.80", "2026-12-08 16:05:12",
          vol="2785499", amount="1606141055"),
))


class TencentParsingTest(unittest.TestCase):
    def test_quote_times_use_each_market_clock(self):
        self.assertEqual(quote_time("hkHSI", "2026/12/09 13:50:58").astimezone(timezone.utc),
                         datetime(2026, 12, 9, 5, 50, 58, tzinfo=timezone.utc))
        # Eastern standard time in December, daylight time in July.
        self.assertEqual(quote_time("usAAPL", "2026-12-08 16:00:01").astimezone(timezone.utc),
                         datetime(2026, 12, 8, 21, 0, 1, tzinfo=timezone.utc))
        self.assertEqual(quote_time("usAAPL", "2026-07-08 16:00:00").astimezone(timezone.utc),
                         datetime(2026, 7, 8, 20, 0, tzinfo=timezone.utc))
        self.assertIsNone(quote_time("sh000001", "2026-12-08 15:00:00"))
        self.assertIsNone(quote_time("usAAPL", "not a time"))

    def test_index_rows(self):
        symbols = {symbol: code for code, symbol in GLOBAL_INDEXES.items()}
        rows = parse_quotes(HK_INDEXES + "\n" + US_INDEXES, symbols, observed=OBSERVED, name=True)
        self.assertEqual(sorted(rows), sorted(GLOBAL_INDEXES))
        hsi = rows["HSI"]
        self.assertEqual((hsi["name"], hsi["close"], hsi["pre_close"], hsi["open"], hsi["high"], hsi["low"]),
                         ("恒生指数", 22406.06, 22552.78, 22408.6, 22453.09, 22294.89))
        self.assertEqual(hsi["source_time"], "2026-12-09T05:50:58.000000Z")
        self.assertEqual((rows["SPX"]["name"], rows["SPX"]["close"]), ("标普500", 7257.08))
        self.assertEqual(rows["NDX"]["source_time"], "2026-12-08T22:15:59.000000Z")
        self.assertEqual((rows["NDX"]["collected_at"], rows["NDX"]["source"]), ("2026-12-09T06:00:00.000000Z", "tencent"))
        self.assertNotIn("vol", hsi)

    def test_stock_rows_and_rejections(self):
        rows = parse_quotes(US_STOCKS, {"usAAPL": "AAPL", "usBRK.B": "BRK.B"}, observed=OBSERVED, volume=True)
        aapl = rows["AAPL"]
        self.assertEqual((aapl["close"], aapl["pre_close"], aapl["open"], aapl["high"], aapl["low"]),
                         (354.05, 349.46, 350.63, 354.7, 348.16))
        self.assertEqual((aapl["vol"], aapl["amount"]), (38083153.0, 13438777665.0))
        self.assertEqual(aapl["source_time"], "2026-12-08T21:00:01.000000Z")
        self.assertEqual(rows["BRK.B"]["source_time"], "2026-12-08T21:05:12.000000Z")
        self.assertNotIn("name", aapl)

        rejected = "\n".join((
            _line("usMSFT", "苹果", "AAPL.OQ", "354.05", "1", "1", "1", "1", "2026-12-08 16:00:01"),
            _line("usTSLA", "特斯拉", "TSLA.OQ", "0", "1", "1", "1", "1", "2026-12-08 16:00:01"),
            _line("usNVDA", "英伟达", "NVDA.OQ", "180", "1", "1", "1", "1", "2026-12-09 02:00:00"),
            _line("usAMD", "AMD", "AMD.OQ", "180", "1", "1", "1", "1", ""),
            'v_usGOOG="1~谷歌~GOOG.OQ~180";',
            'v_pv_none_match="1";',
        ))
        symbols = {f"us{code}": code for code in ("MSFT", "TSLA", "NVDA", "AMD", "GOOG")}
        # Wrong echo, zero price, a time an hour ahead (New York 02:00 = 07:00Z), no time, short line.
        self.assertEqual(parse_quotes(rejected, symbols, observed=OBSERVED), {})

    def test_session_window_and_switch(self):
        cases = {
            datetime(2026, 12, 6, 21, 59, tzinfo=timezone.utc): False,  # Monday 05:59 Beijing
            datetime(2026, 12, 6, 22, 0, tzinfo=timezone.utc): True,
            datetime(2026, 12, 11, 23, 59, tzinfo=timezone.utc): True,  # Saturday 07:59
            datetime(2026, 12, 12, 0, 0, tzinfo=timezone.utc): False,
        }
        for moment, expected in cases.items():
            self.assertEqual(global_index_open(moment), expected, moment)
        with patch.dict(os.environ, {"FINANCEDB_TENCENT_REALTIME": ""}):
            self.assertFalse(tencent_enabled())
        with patch.dict(os.environ, {"FINANCEDB_TENCENT_REALTIME": "1"}):
            self.assertTrue(tencent_enabled())


class GlobalIndexStoreTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.store = Store(f"sqlite:///{directory / 'db.sqlite3'}")
        self.addCleanup(self.store.close)
        self.store.initialize()
        initialize_realtime(self.store)

    def test_update_writes_the_fixed_list(self):
        requested = []

        def respond(request):
            requested.append(str(request.url))
            return httpx.Response(200, content=(HK_INDEXES + "\n" + US_INDEXES).encode("gbk"))

        report = update_global_index(self.store, transport=httpx.MockTransport(respond), now=OBSERVED)
        self.assertEqual((report["id"], report["status"], report["rows"], report["message"]),
                         ("rt_global_idx", "complete", 7, None))
        self.assertEqual(requested, ["https://qt.gtimg.cn/q=hkHSI,hkHSTECH,hkHSCEI,usNDX,usINX,usDJI,usIXIC"])
        self.assertFalse(set(GLOBAL_INDEX_ALIASES) & set(GLOBAL_INDEXES))
        stored = read_realtime(self.store, "rt_global_idx", ("HSI", "SPX"))
        self.assertEqual((stored["SPX"]["close"], stored["SPX"]["source_time"]), (7257.08, "2026-12-08T21:27:48.000000Z"))
        self.assertEqual(stored["HSI"]["name"], "恒生指数")

    def test_partial_and_failed_reports(self):
        partial = update_global_index(self.store, now=OBSERVED, transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=HK_INDEXES.encode("gbk"))))
        self.assertEqual((partial["status"], partial["rows"], partial["message"]),
                         ("partial", 3, "缺少 NDX, SPX, DJI, IXIC"))
        with self.assertLogs("financedb.realtime_tencent", "WARNING"):
            failed = update_global_index(self.store, now=OBSERVED, transport=httpx.MockTransport(
                lambda request: httpx.Response(502)))
        self.assertEqual((failed["status"], failed["rows"]), ("failed", 0))
        self.assertEqual(failed["message"], "缺少 HSI, HSTECH, HSCEI, NDX, SPX, DJI, IXIC；腾讯行情 HTTP 502")
        # The failed cycle leaves the last good snapshot in place.
        self.assertEqual(read_realtime(self.store, "rt_global_idx", ("HSI",))["HSI"]["close"], 22406.06)


class UsQuotesCacheTest(unittest.TestCase):
    def test_short_cache_and_misses(self):
        requested = []
        clock = [100.0]

        def respond(request):
            requested.append(str(request.url).removeprefix("https://qt.gtimg.cn/"))
            return httpx.Response(200, content=US_STOCKS.encode("gbk"))

        quotes = UsQuotes(transport=httpx.MockTransport(respond), clock=lambda: clock[0])
        self.addCleanup(quotes.close)
        first = quotes.fetch(("AAPL", "ZZZZ", "bad code"))
        self.assertEqual(sorted(first), ["AAPL"])
        self.assertEqual(requested, ["q=usAAPL,usZZZZ"])
        clock[0] += 29
        self.assertEqual(sorted(quotes.fetch(("AAPL", "ZZZZ"))), ["AAPL"])
        self.assertEqual(len(requested), 1)
        self.assertEqual(sorted(quotes.fetch(("AAPL", "BRK.B"))), ["AAPL", "BRK.B"])
        self.assertEqual(requested[1], "q=usBRK.B")
        clock[0] += 2
        quotes.fetch(("AAPL",))
        self.assertEqual(requested[2], "q=usAAPL")

    def test_upstream_failure_is_not_cached(self):
        responses = [httpx.Response(503), httpx.Response(200, content=US_STOCKS.encode("gbk"))]
        quotes = UsQuotes(transport=httpx.MockTransport(lambda request: responses.pop(0)), clock=lambda: 0.0)
        self.addCleanup(quotes.close)
        with self.assertLogs("financedb.realtime_tencent", "WARNING"):
            self.assertEqual(quotes.fetch(("AAPL",)), {})
        self.assertEqual(sorted(quotes.fetch(("AAPL",))), ["AAPL"])


class TencentRealtimeApiTest(unittest.TestCase):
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
            update_global_index(store, now=datetime.now(timezone.utc), transport=httpx.MockTransport(
                lambda request: httpx.Response(200, content=(HK_INDEXES + "\n" + US_INDEXES).encode("gbk"))))
        self.requests = []

        def respond(request):
            self.requests.append(str(request.url))
            return httpx.Response(200, content=US_STOCKS.encode("gbk"))

        self.enterContext(patch("financedb.public_api.UsQuotes",
                                lambda: UsQuotes(transport=httpx.MockTransport(respond))))
        self.environment = {"FINANCEDB_REALTIME_PUBLISHED_DATASETS": "", "FINANCEDB_REALTIME_DATABASE_URL": "",
                            "TUSHARE_TOKEN": "", "FINANCEDB_TENCENT_REALTIME": "1"}
        self.accounts_path = accounts_path

    def client(self, **environment):
        self.enterContext(patch.dict(os.environ, self.environment | environment))
        app = create_public_api(origin=ORIGIN, database_url=self.database_url, accounts_path=self.accounts_path)
        return self.enterContext(TestClient(app, base_url=ORIGIN))

    def test_grants_gate_both_tables(self):
        browser = self.client()
        for path, codes in (("rt_global_idx", "HSI"), ("rt_us_k", "AAPL")):
            denied = browser.get(f"/v1/realtime/{path}", headers=self.header, params={"codes": codes})
            self.assertEqual((denied.status_code, denied.json()["error_code"]), (403, "dataset_forbidden"))
        self.assertEqual(self.requests, [])

        self.accounts.change_dataset_grants(["lingwu"], ["rt_global_idx", "rt_us_k"])
        catalog = {item["id"]: item for item in browser.get("/v1/realtime", headers=self.header).json()["datasets"]}
        self.assertEqual(sorted(catalog), ["rt_global_idx", "rt_us_k"])
        self.assertEqual(catalog["rt_us_k"]["fields"], ["ts_code", "close", "pre_close", "open", "high", "low",
                                                        "vol", "amount", "source_time", "collected_at"])
        self.assertIn("name", catalog["rt_global_idx"]["fields"])

        indexes = browser.get("/v1/realtime/rt_global_idx", headers=self.header, params={"codes": "HSI,SPX"}).json()
        self.assertEqual(indexes["missing_codes"], [])
        self.assertEqual([(row["ts_code"], row["close"], row["source_layer"], row["name"]) for row in indexes["rows"]],
                         [("HSI", 22406.06, "platform", "恒生指数"), ("SPX", 7257.08, "platform", "标普500")])

        # Aliases answer from the stored row under the requested code; codes Tencent lacks stay missing.
        aliased = browser.get("/v1/realtime/rt_global_idx", headers=self.header,
                              params={"codes": "DJIA,INDU,COMP,GSPC,INX,DJI,RUT,VIX"}).json()
        self.assertEqual([(row["ts_code"], row["close"]) for row in aliased["rows"]],
                         [("DJIA", 50738.8), ("INDU", 50738.8), ("COMP", 24026.1), ("GSPC", 7257.08),
                          ("INX", 7257.08), ("DJI", 50738.8)])
        self.assertEqual(aliased["missing_codes"], ["RUT", "VIX"])

        stocks = browser.get("/v1/realtime/rt_us_k", headers=self.header, params={"codes": "AAPL,BRK.B,MSFT"})
        self.assertEqual(stocks.status_code, 200, stocks.text)
        payload = stocks.json()
        self.assertEqual((payload["status"], payload["missing_codes"]), ("partial", ["MSFT"]))
        aapl = payload["rows"][0]
        # The last print from the previous US session is still served, flagged stale.
        self.assertEqual((aapl["ts_code"], aapl["close"], aapl["source"], aapl["source_layer"], aapl["stale"]),
                         ("AAPL", 354.05, "tencent", "internet", True))
        self.assertEqual(aapl["source_time"], "2026-12-08T21:00:01.000000Z")
        browser.get("/v1/realtime/rt_us_k", headers=self.header, params={"codes": "AAPL"})
        self.assertEqual(self.requests, ["https://qt.gtimg.cn/q=usAAPL,usBRK.B,usMSFT"])

    def test_hong_kong_indices_allow_the_tencent_delay(self):
        now = datetime.now(timezone.utc)

        def row(code, minutes):
            stamp = (now - timedelta(minutes=minutes)).isoformat()
            return {"ts_code": code, "close": 1.0, "source_time": stamp, "collected_at": now.isoformat()}

        ages = {"HSI": 15, "HSCEI": 19.5, "HSTECH": 21, "NDX": 5, "SPX": 3.5}
        with closing(Store(self.database_url)) as store:
            write_realtime(store, "rt_global_idx", {code: row(code, minutes) for code, minutes in ages.items()})
        self.accounts.change_dataset_grants(["lingwu"], ["rt_global_idx"])
        browser = self.client()
        payload = browser.get("/v1/realtime/rt_global_idx", headers=self.header,
                              params={"codes": "HSI,HSCEI,HSTECH,NDX,SPX,INX"}).json()
        stale = {item["ts_code"]: item["stale"] for item in payload["rows"]}
        # 20 minutes for the Hong Kong indices, the usual 240 seconds for US indices and their aliases.
        self.assertEqual(stale, {"HSI": False, "HSCEI": False, "HSTECH": True, "NDX": True, "SPX": False,
                                 "INX": False})
        self.assertGreaterEqual(payload["rows"][0]["age_seconds"], 15 * 60)

    def test_us_quotes_need_the_switch(self):
        self.accounts.change_dataset_grants(["lingwu"], ["rt_us_k"])
        browser = self.client(FINANCEDB_TENCENT_REALTIME="")
        response = browser.get("/v1/realtime/rt_us_k", headers=self.header, params={"codes": "AAPL"})
        self.assertEqual((response.status_code, response.json()["error_code"]), (503, "realtime_unavailable"))
        self.assertEqual(self.requests, [])

    def test_not_in_public_realtime_docs(self):
        public = {item["id"] for item in realtime_catalog()}
        self.assertFalse({"rt_global_idx", "rt_us_k"} & public)
        self.assertEqual([item["id"] for item in restricted_realtime_catalog()][-2:], ["rt_global_idx", "rt_us_k"])


if __name__ == "__main__":
    unittest.main()
