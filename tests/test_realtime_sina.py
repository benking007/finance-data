from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest
from unittest.mock import patch

import httpx

from financedb.realtime import RESTRICTED_REALTIME, initialize_realtime, read_realtime
from financedb.realtime_sina import global_quote_enabled, global_quote_rows, update_global_quote
from financedb.storage import Store


OBSERVED = datetime(2026, 12, 8, 7, 30, tzinfo=timezone.utc)
# hq.sinajs.cn layouts (sampled 2026-12-12). hf_ is the jin.js layout; btc_ is 0 time, 3 previous
# close, 5 open, 6 high, 7 low, 8 current, 9 name, 11 date.
SINA = "\n".join((
    'var hq_str_hf_OIL="84.433,,84.460,84.510,89.510,83.740,15:29:49,90.180,89.500,0,3,3,2026-12-08,布伦特原油,426418";',
    'var hq_str_btc_btcbtcusd="15:29:36,0.0000,0.0000,46962.8800,0,46962.8800,47743.3700,46941.8100,47569.3400,'
    '比特币美元指数(BTC/USD),5486.5200,2026-12-08,260222584.9160,20119925.0000,USD,,0";',
))
JIN_OIL = 'var hq_str_hf_OIL="85.000,,84.900,85.100,86.000,84.000,15:29:00,84.500,84.600,0,3,3,2026-12-08,布伦特原油";'


class GlobalQuoteParsingTest(unittest.TestCase):
    def test_sina_rows(self):
        rows = global_quote_rows(SINA, "", observed=OBSERVED)
        oil, btc = rows["OIL"], rows["BTCUSD"]
        self.assertEqual((oil["current_price"], oil["last_close"], oil["change_percent"], oil["source"]),
                         (84.433, 90.18, -6.37, "新浪财经"))
        self.assertEqual(oil["source_time"], "2026-12-08T07:29:49.000000Z")
        self.assertEqual((btc["current_price"], btc["last_close"], btc["open"], btc["high"], btc["low"]),
                         (47569.34, 46962.88, 46962.88, 47743.37, 46941.81))
        self.assertEqual((btc["change_percent"], btc["date"], btc["update_time"]), (1.29, "2026-12-08", "15:29:36"))
        self.assertEqual(btc["source_time"], "2026-12-08T07:29:36.000000Z")

    def test_brent_falls_back_to_jin(self):
        rows = global_quote_rows('var hq_str_hf_OIL="";', JIN_OIL, observed=OBSERVED)
        self.assertEqual(list(rows), ["OIL"])
        self.assertEqual((rows["OIL"]["current_price"], rows["OIL"]["source"]), (85.0, "黄金价格网 jin.js（新浪回退）"))

    def test_switch(self):
        with patch.dict(os.environ, {"FINANCEDB_GLOBAL_QUOTE_REALTIME": "1"}):
            self.assertTrue(global_quote_enabled())
        with patch.dict(os.environ, {"FINANCEDB_GLOBAL_QUOTE_REALTIME": ""}):
            self.assertFalse(global_quote_enabled())


class GlobalQuoteUpdateTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.url = f"sqlite:///{Path(tmp.name) / 'db.sqlite'}"
        with closing(Store(self.url)) as store:
            store.initialize()
            initialize_realtime(store)

    def run_update(self, respond):
        with closing(Store(self.url)) as store:
            report = update_global_quote(store, transport=httpx.MockTransport(respond), now=OBSERVED)
            rows = read_realtime(store, "rt_global_quote", ["OIL", "BTCUSD"])
        return report, rows

    def test_one_sina_request_fills_both_codes(self):
        seen = []

        def respond(request):
            seen.append((request.url.host, request.headers.get("referer")))
            return httpx.Response(200, content=SINA.encode("gbk"))

        report, rows = self.run_update(respond)
        self.assertEqual(report, {"id": "rt_global_quote", "title": RESTRICTED_REALTIME["rt_global_quote"],
                                  "status": "complete", "rows": 2, "message": None})
        self.assertEqual(seen, [("hq.sinajs.cn", "https://finance.sina.com.cn/")])
        self.assertEqual({code: row["current_price"] for code, row in rows.items()}, {"OIL": 84.433, "BTCUSD": 47569.34})

    def test_sina_failure_keeps_brent_from_jin(self):
        def respond(request):
            if request.url.host == "hq.sinajs.cn":
                return httpx.Response(403)
            return httpx.Response(200, content=JIN_OIL.encode("gbk"))

        report, rows = self.run_update(respond)
        self.assertEqual((report["status"], report["rows"]), ("partial", 1))
        self.assertIn("缺少 BTCUSD", report["message"])
        self.assertIn("新浪财经 HTTP 403", report["message"])
        self.assertEqual(list(rows), ["OIL"])


if __name__ == "__main__":
    unittest.main()
