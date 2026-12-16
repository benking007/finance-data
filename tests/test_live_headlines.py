"""Authenticated, read-only news endpoint. The HTTP transport never reaches Sina."""

import asyncio
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from financedb.accounts import Accounts
from financedb.dashboard import create_dashboard
from financedb.ingest import SHANGHAI
from financedb.live_headlines import HeadlinesUnavailable, LiveHeadlines
from financedb.public_api import create_public_api
from financedb.storage import Store
from tests.test_official_market import flash


ORIGIN = "https://api.example.test"
PATH = "/v1/datasets/sina_flash_news/latest"
STAMP = "2024-01-03 09:30:00"


class HeadlineApiTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        database = f"sqlite:///{root / 'source.sqlite3'}"
        with closing(Store(database)) as store:
            store.initialize()
        accounts_path = root / "accounts.sqlite3"
        self.accounts = Accounts(accounts_path)
        user, _ = self.accounts.register("reader", "fixture-only-password")
        self.key, _ = self.accounts.generate_api_key(user["id"])
        self.headers = {"X-API-Key": self.key, "Cookie": "session=test-only"}
        self.requests = []
        self.response = flash((1, STAMP, "【黄金消息】不输出正文"), (2, "2024-01-03 09:31:00", "白银消息"))
        self.response["result"]["data"]["feed"]["list"][1]["docurl"] = "https://sina.cn.bad.test/a"

        def respond(request):
            self.requests.append(request)
            return httpx.Response(200, json=self.response)

        app = create_public_api(origin=ORIGIN, database_url=database, accounts_path=accounts_path)
        self.browser = self.enterContext(TestClient(app, base_url=ORIGIN))
        app.state.live_headlines = LiveHeadlines(transport=httpx.MockTransport(respond))

    def test_grants_and_quota_checked_before_serving_even_a_hot_page(self):
        self.assertEqual(self.browser.get(PATH).status_code, 401)
        forbidden = self.browser.get(PATH, headers=self.headers)
        self.assertEqual((forbidden.status_code, forbidden.json()["error_code"]), (403, "dataset_forbidden"))
        self.accounts.set_dataset_grants("reader", ["sina_flash_news"])
        self.assertEqual(self.browser.get(PATH + "?page=2", headers=self.headers).status_code, 422)
        self.assertEqual(self.requests, [])
        before = datetime.now(timezone.utc).replace(microsecond=0)
        first = self.browser.get(PATH, headers=self.headers)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.headers["cache-control"], "private, no-store")
        payload = first.json()
        self.assertEqual(payload["dataset_id"], "sina_flash_news")
        checked = datetime.fromisoformat(payload["checked_at"])
        self.assertEqual(checked.tzinfo, timezone.utc)
        self.assertLessEqual(before, checked)
        self.assertLessEqual(checked, datetime.now(timezone.utc))
        self.assertEqual(payload["rows"], [
            {"news_id": "2", "pub_date": STAMP[:10], "pub_time": "2024-01-03 09:31:00", "title": "白银消息",
             "url": None},
            {"news_id": "1", "pub_date": STAMP[:10], "pub_time": STAMP, "title": "黄金消息",
             "url": "https://finance.sina.cn/7x24/2024-01-03/detail-1.d.html"},
        ])
        self.assertEqual(self.browser.get(PATH, headers=self.headers).json(), payload)
        self.accounts.set_dataset_grants("reader", [])
        denied = self.browser.get(PATH, headers=self.headers)
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn("rows", denied.json())
        self.assertEqual(self.accounts.api_user(self.key)["used_today"], 5)
        self.assertEqual(len(self.requests), 1)
        req = self.requests[0]
        self.assertEqual(req.url.host, "zhibo.sina.com.cn")
        self.assertEqual(dict(req.url.params), {"page": "1", "page_size": "100", "zhibo_id": "152",
                                                "tag_id": "9", "dire": "f", "dpc": "1", "type": "0"})
        for header in ("Cookie", "Authorization", "X-API-Key"):
            self.assertNotIn(header, req.headers)

    def test_empty_page_returns_sanitized_503_and_throttles_failures(self):
        self.accounts.set_dataset_grants("reader", ["sina_flash_news"])
        self.response = flash()
        with self.assertLogs("financedb.live_headlines", level="WARNING"):
            for _ in range(2):
                response = self.browser.get(PATH, headers=self.headers)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["error_code"], "headlines_unavailable")
                self.assertNotIn("rows", response.json())
                self.assertNotIn("checked_at", response.json())
        self.assertEqual(len(self.requests), 1)

    def test_dashboard_reads_live_focus_despite_empty_archive_and_stops_on_revocation(self):
        self.accounts.set_dataset_grants("reader", ["sina_flash_news"])
        stamp = datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
        self.response = flash((11, stamp, "【白银交易活跃】不输出正文"), (12, stamp, "无关主题"))
        site = "https://dashboard.example.test"
        app = create_dashboard(origin=site, api_url=ORIGIN, api_key=self.key, client=self.browser,
                               cache_path=":memory:", refresh_seconds=0, request_interval=0)
        with TestClient(app, base_url=site) as dashboard:
            service = app.state.service
            self.assertTrue(service.refresh())
            self.assertEqual(self.requests, [])
            self.assertFalse(dashboard.get("/api/metals").json()["news"])
            response = dashboard.get("/api/metals/news")
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("不输出正文", response.text)
            self.assertNotIn(self.key, response.text)
            self.assertEqual(response.json()["status"], "ok")
            self.assertEqual([row["title"] for row in response.json()["news"]], ["白银交易活跃"])
            self.accounts.set_dataset_grants("reader", [])
            now = service.clock()
            service.clock = lambda: now + 31
            denied = dashboard.get("/api/metals/news").json()
            self.assertEqual((denied["news"], denied["status"]), ([], "forbidden"))
            self.assertEqual(len(self.requests), 1)


class LiveHeadlinesTest(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_refresh_expiry_failure_and_recovery(self):
        now, calls = 0, []

        async def respond(request):
            calls.append(request)
            await asyncio.sleep(0)
            if len(calls) == 2:
                return httpx.Response(302, headers={"Location": "https://redirect.example.test"})
            return httpx.Response(200, json=flash((len(calls), STAMP, "【焦点】正文")))

        feed = LiveHeadlines(transport=httpx.MockTransport(respond), clock=lambda: now)
        pages = await asyncio.gather(*(feed.latest() for _ in range(10)))
        self.assertTrue(all(p == pages[0] for p in pages))
        now = 19
        self.assertEqual(await feed.latest(), pages[0])
        self.assertEqual(len(calls), 1)
        now = 20
        with self.assertLogs("financedb.live_headlines", level="WARNING"):
            for _ in range(2):
                with self.assertRaises(HeadlinesUnavailable):
                    await feed.latest()
        self.assertEqual(len(calls), 2)
        now = 40
        self.assertEqual((await feed.latest())["rows"][0]["news_id"], "3")

    async def test_invalid_or_oversized_snapshots_do_not_succeed(self):
        for response in (httpx.Response(500), httpx.Response(200, text="bad json"),
                         httpx.Response(200, json={"result": {"status": {"code": 0}, "data": [1]}}),
                         httpx.Response(200, json=flash((3, "2024-02-31 09:30:00", "x"))),
                         httpx.Response(200, json=flash((3, "2999-01-01 00:00:00", "x"))),
                         httpx.Response(200, json=flash((3, STAMP, "x" * 1100000)))):
            feed = LiveHeadlines(transport=httpx.MockTransport(lambda request: response))
            with self.assertLogs("financedb.live_headlines", level="WARNING"), self.assertRaises(HeadlinesUnavailable):
                await feed.latest()

    async def test_deadline_does_not_retry(self):
        calls = []

        async def wait(request):
            calls.append(request)
            await asyncio.sleep(10)

        feed = LiveHeadlines(transport=httpx.MockTransport(wait))
        with patch("financedb.live_headlines.TIMEOUT", 0.05), self.assertLogs("financedb.live_headlines"):
            with self.assertRaises(HeadlinesUnavailable):
                await feed.latest()
        self.assertEqual(len(calls), 1)
