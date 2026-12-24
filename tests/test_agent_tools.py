"""Read boundaries, time alignment and result attribution for the assistant's finance API tools."""
import json
from types import SimpleNamespace
import unittest

import httpx

from financedb.agent_tools import Tools, calculate


class FinanceToolsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.response = {}
        self.rows = {"A": [("20260102", 3), ("20260103", 4), ("20260104", 6)],
                     "B": [("20260102", 2), ("20260104", 8)]}

        def dispatch(req):
            path = req.url.path
            self.calls.append(req.url)
            if path == "/v1/datasets":
                return httpx.Response(200, json={"datasets": [
                    {"id": "daily", "date_field": "trade_date", "code_field": "ts_code",
                     "visible_fields": ["trade_date", "ts_code", "close"]},
                    {"id": "private"}, {"id": "sina_flash_news"}]})
            if path == "/v1/realtime":
                return httpx.Response(200, json={"datasets": [{"id": "rt_k"}]})
            if path == "/v1/datasets/daily":
                return httpx.Response(200, json={"fields": [{"name": "open"}, {"name": "close"}]})
            if path == "/v1/datasets/daily/rows" and req.url.params.get("code") in self.rows:
                items = self.rows[req.url.params["code"]]
                return httpx.Response(200, json={"rows": [{"trade_date": k, "close": v} for k, v in items]})
            if path in self.response:
                return self.response[path]
            return httpx.Response(403)

        self.client = httpx.AsyncClient(base_url="https://fake.test", transport=httpx.MockTransport(dispatch))
        self.addAsyncCleanup(self.client.aclose)
        self.tools = Tools(SimpleNamespace(summary={}), self.client, {
            "daily": ["trade_date", "ts_code", "open", "close"], "missing": ["ts_code"],
            "rt_k": ["ts_code", "close"], "rt_precious": ["ts_code"],
            "sina_flash_news": ["title"]}, "")
        self.scope = await self.tools.catalog_scope()

    async def result(self, tool, **params):
        return json.loads(await self.tools.call(tool, json.dumps(params)))

    async def test_table_field_date_and_path_constraints(self):
        self.assertEqual(set(self.scope), {"daily", "rt_k", "sina_flash_news"})
        self.assertNotIn("open", self.scope["daily"])
        for p in ({"dataset": "private"}, {"dataset": "../internal/agent"}, {"dataset": "rt_precious"},
                  {"dataset": "daily", "fields": ["open"]}, {"dataset": "daily", "as_of": "2026-01-01"},
                  {"dataset": "daily", "page": 2}, {"dataset": "daily", "limit": 201},
                  {"dataset": "daily", "sql": "test"}, {"dataset": "rt_k", "codes": ["A"] * 21}):
            self.assertIn("error", await self.result("query_rows", **p))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual((await self.result("dataset_info", dataset="daily"))["definitions"], [{"name": "close"}])

    async def test_realtime_stale_and_headlines_project_only_approved_fields(self):
        self.response["/v1/realtime/rt_k"] = httpx.Response(200, json={"rows": [
            {"ts_code": "A", "stale": True, "close": 10, "open": 8}], "missing_codes": ["B"]})
        data = await self.result("query_rows", dataset="rt_k", codes=["A", "B"])
        self.assertTrue(data["contains_stale"])
        self.assertEqual(data["rows"], [{"ts_code": "A", "close": 10}])
        self.assertEqual(data["missing_codes"], ["B"])
        self.response["/v1/datasets/sina_flash_news/latest"] = httpx.Response(
            200, json={"rows": [{"title": "消息", "url": "not shared"}]})
        news = await self.result("query_rows", dataset="sina_flash_news", latest=True)
        self.assertEqual(news["rows"], [{"title": "消息"}])

    async def test_pagination_and_revocation(self):
        path = "/v1/datasets/daily/rows"
        self.response[path] = httpx.Response(200, json={"rows": [{"close": 8}], "next_cursor": "internal"})
        page = await self.result("query_rows", dataset="daily")
        self.assertTrue(page["more"])
        self.assertNotIn("internal", str(page))
        self.response[path] = httpx.Response(403)
        with self.assertRaises(PermissionError):
            await self.result("query_rows", dataset="daily", page=2)
        self.assertEqual(self.calls[-1].params["cursor"], "internal")
        self.assertEqual(self.tools.catalog, {})

    async def test_intersection_uses_real_dates_and_rejects_duplicates(self):
        opts = dict(dataset="daily", code="A", other_code="B", field="close",
                    start="2026-01-01", end="2026-01-04")
        result = await self.result("compare_series", **opts)
        self.assertEqual(result["common_dates"], 2)
        self.assertEqual(result["series"][0]["mean"], 4.5)
        self.assertEqual(result["series"][1]["pct_change"], 300)
        self.rows["A"].append(("20260102", 1))
        self.assertIn("error", await self.result("compare_series", **opts))

    async def test_calc(self):
        self.assertAlmostEqual(calculate("gold_cny", [31.1034768, 7.2]), 7.2)
        self.assertAlmostEqual(calculate("silver_cny", [31.1034768, 7.2]), 7200)
        self.assertEqual(calculate("percentile", [1, 2, 3, 2]), 75)
        self.assertIn("error", await self.result("calculate", operation="pct_change", values=[0, 1]))
