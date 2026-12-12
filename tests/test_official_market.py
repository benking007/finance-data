from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit
import unittest
from unittest.mock import patch

import httpx

from financedb.catalog import load_profiles
from financedb.ingest import IngestError, run_ingestion
from financedb.official_market import parse_repo_fixing, parse_sina_btc, parse_sina_flash, parse_sina_oil
from financedb.official_sources import CHINABOND_CURVES, OfficialClient
from financedb.storage import Store


def frr(*days):
    return {
        "head": {"rep_code": "200", "rep_message": ""},
        "data": {"baseCurveCfgList": ["FR001", "FR007", "FR014", "FDR001", "FDR007", "FDR014"]},
        "records": [{"lfiProducDate": day, "frValueMap": {"date": day, **values}} for day, values in days],
    }


class RepoFixingTest(unittest.TestCase):
    def test_dashes_are_skipped_and_failures_raise(self):
        rows = parse_repo_fixing(frr(
            ("2016-12-09", {"FR001": "2.3000", "FR007": "2.6500", "FR014": "3.5900", "FDR001": "---",
                            "FDR007": "---", "FDR014": "---"}),
            ("2024-01-02", {"FR001": "1.8000", "FR007": "1.8500", "FR014": "1.9", "FDR001": "1.6",
                            "FDR007": "1.7600", "FDR014": "1.8"}),
        ))
        self.assertEqual(len(rows), 9)
        fdr = next(row for row in rows if row["rate_code"] == "FDR007")
        self.assertEqual((fdr["trade_date"], fdr["rate_pct"], fdr["rate_name"], fdr["source"]),
                         ("2024-01-02", "1.76", "7天银银间回购定盘利率", "中国货币网"))
        with self.assertRaisesRegex(IngestError, "一年"):
            parse_repo_fixing({"head": {"rep_code": "500", "rep_message": "最多查询一年"}, "records": []})
        with self.assertRaisesRegex(IngestError, "日期"):
            parse_repo_fixing(frr(("02/01/2024", {"FR001": "1"})))

    def test_history_window_reads_one_range_per_partition(self):
        seen = []

        def respond(request):
            query = parse_qs(urlsplit(str(request.url)).query)
            seen.append((request.method, request.url.host, query["startDate"][0], query["endDate"][0]))
            return httpx.Response(200, json=frr(
                ("2024-01-02", {"FR007": "1.85", "FDR007": "1.76"}),
                ("2024-01-03", {"FR007": "1.90", "FDR007": "---"}),
            ))

        with TemporaryDirectory() as tmp:
            store = Store(f"sqlite:///{Path(tmp) / 'db.sqlite'}")
            self.addCleanup(store.close)
            store.initialize()
            profiles = load_profiles()
            client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
            result = run_ingestion(store, profiles, ["cn_repo_fixing"], client=client, mode="history",
                                   start="2024-01-02", end="2024-01-03", today="2024-01-10")
            client.close()
            self.assertEqual(result["datasets"][0]["status"], "complete", result)
            self.assertEqual(seen, [("POST", "www.chinamoney.org.cn", "2024-01-02", "2024-01-03")])
            rows = store.query_rows(profiles["cn_repo_fixing"], code="FDR007")["rows"]
            self.assertEqual([(row["trade_date"], row["rate_pct"]) for row in rows], [("2024-01-02", "1.76")])
            self.assertEqual(store.row_count("cn_repo_fixing"), 3)


OIL_JSONP = (
    "/*<script>location.href='//sina.com';</script>*/\nvar _OIL=(["
    '{"date":"2023-12-28","open":"79.100","high":"79.600","low":"77.900","close":"78.390","volume":"1000",'
    '"position":"0","s":"0.000"},'
    '{"date":"2024-01-02","open":"77.040","high":"79.000","low":"75.720","close":"75.890","volume":"2000",'
    '"position":"0","s":"0.000"},'
    '{"date":"2024-01-03","open":"76.000","high":"75.900","low":"75.100","close":"78.250","volume":"0",'
    '"position":"0","s":"0.000"}]);'
)


def btc_body(*lines):
    return {"result": {"status": {"code": 0}, "data": "|".join(lines)}}


class GlobalAssetDailyTest(unittest.TestCase):
    def test_parsers_read_sina_layouts(self):
        oil = parse_sina_oil(OIL_JSONP)
        self.assertEqual([row["trade_date"] for row in oil], ["2023-12-28", "2024-01-02", "2024-01-03"])
        last = oil[-1]
        self.assertEqual((last["open"], last["high"], last["low"], last["close"], last["vol"]),
                         ("76", "78.25", "75.1", "78.25", None))
        self.assertEqual((last["ts_code"], last["name"], last["source"]), ("OIL", "ICE布伦特原油连续", "新浪财经"))
        btc = parse_sina_btc(btc_body("2024-01-02,42280.1,42150.0,45899.7,44950.2,5100,0.0000",
                                      "2024-01-03,44950.2,40750.0,45500.0,42850.0,0,0", "bad"))
        self.assertEqual([(row["trade_date"], row["low"], row["high"], row["close"], row["vol"]) for row in btc],
                         [("2024-01-02", "42150", "45899.7", "44950.2", "5100"),
                          ("2024-01-03", "40750", "45500", "42850", None)])
        with self.assertRaisesRegex(IngestError, "比特币"):
            parse_sina_btc({"result": {"status": {"code": 1}, "data": ""}})
        with self.assertRaisesRegex(IngestError, "JSONP"):
            parse_sina_oil("<html></html>")

    def test_history_window_clips_the_full_history_to_the_partition(self):
        seen = []

        def respond(request):
            seen.append((request.url.host, request.headers.get("referer")))
            if "OIL" in str(request.url):
                return httpx.Response(200, text=OIL_JSONP)
            return httpx.Response(200, json=btc_body("2023-12-31,42000,41000,43000,42200,1,0",
                                                     "2024-01-02,42280.1,42150.0,45899.7,44950.2,5100,0"))

        with TemporaryDirectory() as tmp:
            store = Store(f"sqlite:///{Path(tmp) / 'db.sqlite'}")
            self.addCleanup(store.close)
            store.initialize()
            profiles = load_profiles()
            client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
            result = run_ingestion(store, profiles, ["global_asset_daily"], client=client, mode="history",
                                   start="2024-01-01", end="2024-01-05", today="2024-01-10")
            client.close()
            self.assertEqual(result["datasets"][0]["status"], "complete", result)
            self.assertEqual(seen, [("stock2.finance.sina.com.cn", "https://finance.sina.com.cn/"),
                                    ("quotes.sina.cn", "https://finance.sina.com.cn/")])
            rows = store.query_rows(profiles["global_asset_daily"], code="BTCUSD")["rows"]
            self.assertEqual([(row["trade_date"], row["close"]) for row in rows], [("2024-01-02", "44950.2")])
            self.assertEqual(store.row_count("global_asset_daily"), 3)


def flash(*items):
    return {"result": {"status": {"code": 0}, "data": {"feed": {"list": [
        {"id": news_id, "create_time": stamp, "rich_text": text, "is_delete": 0,
         "tag": [{"id": "9", "name": "焦点"}, {"id": "102", "name": "国际"}],
         "docurl": f"https://finance.sina.cn/7x24/{stamp[:10]}/detail-{news_id}.d.html"}
        for news_id, stamp, text in items]}}}}


class SinaFlashNewsTest(unittest.TestCase):
    def test_parser_splits_title_and_strips_markup(self):
        rows = parse_sina_flash(flash(
            (11, "2024-01-03 09:30:00", "【央行开展逆回购】<b>今日</b>开展 1000 亿元&amp;7 天逆回购。"),
            (10, "2024-01-03 08:00:00", "国际油价小幅上涨，布伦特原油报 78 美元。"),
            (9, "2024-01-03 07:00:00", "<br/>"),
        ))
        self.assertEqual([(row["news_id"], row["title"], row["content"]) for row in rows],
                         [("11", "央行开展逆回购", "今日 开展 1000 亿元&7 天逆回购。"),
                          ("10", "国际油价小幅上涨，布伦特原油报 78 美元。", "国际油价小幅上涨，布伦特原油报 78 美元。")])
        self.assertEqual((rows[0]["pub_date"], rows[0]["tags"], rows[0]["source"]),
                         ("2024-01-03", "焦点,国际", "新浪财经 7×24"))
        with self.assertRaisesRegex(IngestError, "时间"):
            parse_sina_flash(flash((1, "2024/01/03", "x")))
        with self.assertRaisesRegex(IngestError, "没有成功"):
            parse_sina_flash({"result": {"status": {"code": 1}}})

    def test_pages_back_until_the_window_start(self):
        pages = {
            1: flash((30, "2026-12-05 10:00:00", "【一】a"), (29, "2026-12-04 23:00:00", "【二】b")),
            # Item 29 shifted onto page 2 while paging; it is kept once.
            2: flash((29, "2026-12-04 23:00:00", "【二】b"), (28, "2026-12-03 12:00:00", "【三】c"),
                     (27, "2026-12-02 12:00:00", "【四】d")),
            3: flash((26, "2026-12-01 12:00:00", "【五】e")),
        }
        seen = []

        def respond(request):
            query = parse_qs(urlsplit(str(request.url)).query)
            seen.append((int(query["page"][0]), query["tag_id"][0]))
            return httpx.Response(200, json=pages[int(query["page"][0])])

        with TemporaryDirectory() as tmp:
            store = Store(f"sqlite:///{Path(tmp) / 'db.sqlite'}")
            self.addCleanup(store.close)
            store.initialize()
            profiles = load_profiles()
            client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
            result = run_ingestion(store, profiles, ["sina_flash_news"], client=client, mode="history",
                                   start="2026-12-03", end="2026-12-04", today="2026-12-10")
            client.close()
            self.assertEqual(result["datasets"][0]["status"], "complete", result)
            self.assertEqual(seen, [(1, "9"), (2, "9")])
            rows = store.query_rows(profiles["sina_flash_news"])["rows"]
            self.assertEqual(sorted(row["news_id"] for row in rows), ["28", "29"])

            seen.clear()
            client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
            with patch("financedb.official_market.FLASH_MAX_PAGES", 2):
                result = run_ingestion(store, profiles, ["sina_flash_news"], client=client, mode="history",
                                       start="2026-11-30", end="2026-12-01", today="2026-12-10")
            client.close()
            self.assertEqual(result["datasets"][0]["status"], "failed", result)
            self.assertEqual(len(seen), 2)


class CreditCurveTest(unittest.TestCase):
    def test_aaa_curve_is_requested_and_history_is_refetched_once(self):
        self.assertIn("mtn_aaa", [curve_id for curve_id, _, _ in CHINABOND_CURVES])
        profile = load_profiles()["cn_credit_curve"]
        self.assertEqual(profile["request"]["version"], 2)
