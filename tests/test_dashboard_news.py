"""Offline coverage of the metals headline poller, its shared cache and the archive."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timezone
from threading import Event
import unittest
from unittest.mock import Mock

from fastapi.testclient import TestClient
import httpx

from financedb.dashboard import DashboardService, create_dashboard
from financedb.dashboard_data import SeriesCache, UpstreamError, series_specs
from financedb.dashboard_news import SOURCE


DAY = "2026-12-16"
API = "https://api.example.test"
ORIGIN = "https://dashboard.example.test"


def item(n, when, title, *, link=None):
    return {"news_id": str(n), "pub_date": DAY, "pub_time": f"{DAY} {when}", "title": title, "url": link}


def page(now, *rows):
    return {"dataset_id": SOURCE, "checked_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
            "rows": list(rows)}


class NewsTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime.fromisoformat(DAY + "T12:00:00+08:00").timestamp()
        self.cache = self.enterContext(closing(SeriesCache(":memory:")))
        self.client = Mock()
        self.service = DashboardService(self.client, self.cache, clock=lambda: self.now,
                                        today=lambda: date.fromisoformat(DAY))
        self.service.catalog = {SOURCE: {"max_date": DAY, "row_count": 1}}
        self.archived = item(1, "09:00:00", "俄乌停火谈判")
        self.client.rows.return_value = [self.archived]
        self.spec = next(s for s in series_specs() if s.key == "news")
        self.service._sync(self.spec)
        self.client.rows.reset_mock()
        self.read = self.service.metal_news.read
        self.fetch = self.client.latest_headlines

    def test_same_day_archival_additions_and_corrections_even_when_date_is_unchanged(self):
        self.service._sync(self.spec)
        self.client.rows.assert_not_called()
        self.service.catalog[SOURCE]["row_count"] = 2
        self.client.rows.return_value = [self.archived, item(2, "10:00:00", "黄金交易")]
        self.service._sync(self.spec)
        self.assertEqual(len(self.cache.rows("news")), 2)
        self.assertEqual(self.client.rows.call_args.kwargs["start"], "20261215")
        self.client.rows.return_value = [self.archived, item(2, "10:00:00", "黄金交易更正")]
        self.now += 600
        self.service._sync(self.spec)
        self.assertEqual(self.cache.rows("news")[1][1]["title"], "黄金交易更正")
        self.client.rows.return_value = []
        self.now += 600
        with self.assertLogs("financedb.dashboard", "WARNING"):
            self.service._sync(self.spec)
        self.assertEqual(len(self.cache.rows("news")), 2)
        self.fetch.assert_not_called()

    def test_updates_within_one_day_show_source_time_and_keep_history_separate(self):
        self.fetch.return_value = page(self.now, item(2, "11:42:51", "黄金期货上行"))
        first = self.read()
        self.assertEqual(first["status"], "ok")
        self.assertEqual(first["sourceLatest"], DAY + " 11:42:51")
        self.assertEqual([r["topic"] for r in first["news"]], ["金银", "地缘"])
        self.now += 29
        self.assertEqual(self.read(), first)
        self.fetch.assert_called_once()
        self.now += 1
        self.fetch.return_value = page(self.now, item(3, "12:00:12", "无关信息"),
                                     item(2, "11:42:51", "白银交易"), item(1, "09:00:00", "更正后无关"),
                                     item(4, "10:00:10", "白银 交易"))
        latest = self.read()
        self.assertEqual(latest["sourceLatest"], DAY + " 12:00:12")
        self.assertEqual([r["title"] for r in latest["news"]], ["白银交易"])
        self.assertEqual(self.cache.rows("news"), [(DAY, self.archived)])
        self.assertEqual(self.fetch.call_count, 2)

    def test_errors_empty_and_older_pages_preserve_last_success_and_never_echo_private_data(self):
        gold = item(2, "11:00:00", "黄金交易")
        self.fetch.return_value = page(self.now, gold)
        first = self.read()
        for reply in (httpx.ReadTimeout("private exception"), UpstreamError(503, "bad", "private message"),
                      page(self.now), None, page(self.now, item(3, "09:01:20", "陈旧的金价"))):
            self.now += 30
            if isinstance(reply, dict):
                reply["checked_at"] = page(self.now)["checked_at"]
            self.fetch.side_effect = [reply]
            stale = self.read()
            self.assertEqual(stale["status"], "stale")
            for key in ("checkedAt", "sourceLatest", "news"):
                self.assertEqual(stale[key], first[key])
            self.assertNotIn("private", str(stale))
        self.now += 30
        self.fetch.side_effect = [page(self.now, item(4, "12:02:51", "美联储会议"))]
        self.assertEqual(self.read()["news"][0]["topic"], "美联储")

    def test_hot_cache_revocation_and_api_denial_suppress_history_until_authorized(self):
        self.fetch.return_value = page(self.now, item(2, "11:00:00", "银价上行"))
        self.assertTrue(self.read()["news"])
        self.service.catalog = {"fx_daily": {}}
        self.assertEqual(self.read()["news"], [])
        self.fetch.assert_called_once()
        self.service.catalog[SOURCE] = {}
        for reply in (UpstreamError(403, "forbidden", ""), UpstreamError(401, "auth", ""), httpx.ReadTimeout("x")):
            self.now += 30
            self.fetch.side_effect = [reply]
            result = self.read()
            self.assertEqual((result["status"], result["news"], result["checkedAt"]), ("forbidden", [], None))
        self.now += 30
        self.fetch.side_effect = [page(self.now, item(3, "11:59:00", "白银上行"))]
        self.assertEqual(self.read()["status"], "ok")

    def test_concurrent_readers_share_one_fetch(self):
        entered, finish = Event(), Event()

        def blocking_read():
            entered.set()
            self.assertTrue(finish.wait(3))
            return page(self.now, item(2, "11:59:59", "金价走高"))

        self.fetch.side_effect = blocking_read
        with ThreadPoolExecutor(5) as pool:
            pending = [pool.submit(self.read, "assets" if i % 2 else "metals") for i in range(5)]
            self.assertTrue(entered.wait(2))
            finish.set()
            for i, f in enumerate(pending):
                rows = f.result()["assets"]["gold"]["items"] if i % 2 else f.result()["news"]
                self.assertEqual(rows[0]["title"], "金价走高")
        self.fetch.assert_called_once()

    def test_asset_and_metal_views_share_revisions_grants_and_retry_cache(self):
        archive = item(9, "10:00:00", "黄金旧标题")
        self.cache.replace_rows("news", [(DAY, "9", archive)], since=DAY, keep_from=DAY)
        self.fetch.return_value = page(
            self.now, item(1, "11:59:55", "与资产无关"), item(2, "11:58:32", "黄金期货反弹", link="https://sina.cn.invalid"),
            item(3, "11:58:20", "黄金期货 反弹"), item(4, "11:42:00", "资金价格变动"),
            item(5, "11:40:00", "黄金周出游"), item(6, "11:35:00", "美股午盘") | {"content": "private"},
            item(7, "11:34:00", "btc上涨"), item(9, "10:00:00", "原油新标题"),
            {"news_id": "10", "pub_time": "2026-12-09 09:40:00", "pub_date": "2026-12-09", "title": "黄金七天前"})
        data = self.read("assets")
        self.assertEqual(data["sourceLatest"], DAY + " 11:59:55")
        self.assertEqual(data["checkedAt"], self.read()["checkedAt"])
        assets = data["assets"]
        self.assertEqual(assets["gold"]["items"], [{"title": "黄金期货反弹", "time": "12-16 11:58", "url": None}])
        self.assertEqual(assets["nasdaq"]["items"], assets["spx"]["items"])
        self.assertEqual(assets["oil"]["items"][0]["title"], "原油新标题")
        self.assertEqual(assets["btc"]["items"][0]["title"], "btc上涨")
        self.assertEqual(assets["bond"]["items"], [])
        self.assertNotIn("private", str(data))
        self.fetch.assert_called_once()
        self.now += 30
        self.fetch.side_effect = httpx.ReadTimeout("private")
        with self.assertLogs("financedb.dashboard_news", "WARNING") as entries:
            stale = self.read("assets")
        self.assertIn("error=ReadTimeout", entries.output[0])
        self.assertNotIn("private", entries.output[0])
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["assets"], assets)
        self.assertEqual(self.read()["status"], "stale")
        self.assertEqual(self.fetch.call_count, 2)
        self.service.catalog = {"index_daily": {}}
        self.assertEqual(self.read("assets")["assets"], {})
        self.assertEqual(self.read()["news"], [])
        self.assertEqual(self.fetch.call_count, 2)

    def test_dashboard_endpoint_obeys_retry_after_and_does_not_rebuild_daily_cards(self):
        replies = [httpx.Response(429, headers={"Retry-After": "90"}),
                   httpx.Response(200, json=page(self.now + 90, item(2, "11:59:00", "金价走高"))),
                   httpx.Response(403)]
        calls = []

        def server(req):
            calls.append(req.url.path)
            return replies.pop(0)

        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(server), base_url=API))
        app = create_dashboard(origin=ORIGIN, api_url=API, api_key="fixture", cache_path=":memory:",
                               client=client, refresh_seconds=0)
        browser = self.enterContext(TestClient(app, base_url=ORIGIN))
        service = app.state.service
        service.catalog = {SOURCE: {}}
        service.clock = lambda: self.now
        service.today = lambda: date.fromisoformat(DAY)
        service.cache.replace_rows("news", [(DAY, "1", self.archived)], since=DAY, keep_from=DAY)
        service.rebuild()
        daily = service.payloads["metals"]
        self.assertEqual(calls, [])
        path = "/api/metals/news"
        with self.assertLogs("financedb.dashboard_news", "WARNING") as entries:
            response = browser.get(path)
        self.assertIn("http_status=429", entries.output[0])
        self.assertIn("retry_seconds=90", entries.output[0])
        self.assertNotIn(API, entries.output[0])
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.json()["news"][0]["title"], self.archived["title"])
        self.assertIsNone(response.json()["checkedAt"])
        self.now += 89
        self.assertEqual(browser.get(path).json()["status"], "stale")
        assets = browser.get("/api/assets/news")
        self.assertEqual(assets.headers["cache-control"], "no-store")
        self.assertEqual(assets.json()["status"], "stale")
        self.assertEqual(len(calls), 1)
        self.now += 1
        news = browser.get("/api/assets/news").json()
        self.assertEqual(news["assets"]["gold"]["items"][0]["title"], "金价走高")
        self.assertEqual(browser.get(path).json()["news"][0]["title"], "金价走高")
        self.assertIs(service.payloads["metals"], daily)
        self.now += 30
        self.assertEqual(browser.get(path).json()["status"], "forbidden")
        self.assertEqual(browser.get("/api/assets/news").json()["assets"], {})
        self.assertEqual(browser.get("/api/metals").json()["news"], [])
        self.assertEqual(calls, ["/v1/datasets/sina_flash_news/latest"] * 3)
