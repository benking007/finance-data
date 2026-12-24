"""Dashboard assistant uses only the published GET payloads. No upstream access."""
import asyncio
from collections import Counter
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from financedb.agent_context import DashboardContext, PAGES
from financedb.dashboard import create_dashboard
from financedb.dashboard_data import UpstreamError


class ContextTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = Counter()
        self.bodies = {
            "/api/readings-version": {"version": "a", "scope": "one", "recent": {
                "sector": {"asOf": "2026-12-23", "stale": True, "totalNet": -500},
                "market": {"asOf": "2026-12-22", "net": 11, "stale": False}}},
            "/api/assets": {"asOf": "2026-12-22", "assets": [{"name": "债券", "price": 123}]},
            "/api/macro": {"asOf": "2026-12-21", "cards": [{"name": "美元指数", "v": 99}]},
            "/api/industry": {"asOf": "2026-12-21", "items": [
                {"name": "电子", "pe": 26, "windows": {"5y": {"pe": {"pct": 8.5}}}}]},
            "/api/flow?part=daily": {"rotation": {"asOf": "2026-12-21", "items": [
                {"name": "电子", "excess_share": 2, "amount_share_pct": 92}]},
                "etf": {"asOf": "2026-12-21", "totals": {"net": 88}, "items": [
                    {"name": str(i), "amount": i * 2} for i in range(100)]}},
            "/api/metals": {"series": {"gold": {"points": [["2026-12-19", 4410]]}}},
        }
        for topic in ("reserves", "dividend", "crowding", "fedscope"):
            ref = Path("financedb/dashboard_static") / (topic + ".json")
            self.bodies["/api/studies/" + topic + "/reference"] = json.loads(ref.read_text(encoding="utf-8"))
        reference = json.loads(Path("financedb/dashboard_static/tracker-snapshot.json").read_text(encoding="utf-8"))
        days = ["20261215", "20261216", "20261217", "20261218", "20261221", "20261222"]
        self.history = {"latest_daily_date": days[-1], "latest_share_date": days[-1],
                        "daily": {r["code"]: [{"date": days[-1], "amount_yi": 1}] for r in reference["items"]},
                        "shares_history": {d: {r["code"]: i + 1 for r in reference["items"]} for i, d in enumerate(days)},
                        "nav_history": {d: {r["code"]: 1.1 for r in reference["items"]} for d in days}}
        self.bodies["/api/tracker"] = {"reference": reference, "history": self.history}
        self.client = httpx.AsyncClient(base_url="https://board.test", transport=httpx.MockTransport(self.mock))
        self.addAsyncCleanup(self.client.aclose)
        self.board = DashboardContext(self.client)

    def mock(self, request):
        self.assertEqual(request.url.host, "board.test")
        self.assertEqual(request.method, "GET")
        path = request.url.raw_path.decode()
        self.calls[path] += 1
        value = self.bodies.get(path, {})
        if callable(value):
            return value()
        return httpx.Response(200, json=value)

    async def test_all_destinations_dates_units_and_page_boundaries(self):
        snapshot = await self.board.snapshot()
        s = snapshot.summary
        self.assertEqual(set(s), set(PAGES))
        self.assertEqual(len(s), 13)
        self.assertEqual([k for k, v in s.items() if not v["available"]], [])
        self.assertLess(len(json.dumps(s, ensure_ascii=False)), 12000)
        self.assertEqual(s["#flow"]["liveMarket"]["net"], 11)
        self.assertTrue(s["#flow"]["live"]["stale"])
        self.assertNotIn("totalNet", s["#flow"]["live"])
        self.assertEqual(s["#industry"]["items"][0], ["电子", 26, 8.5, None, None])
        self.assertEqual(s["#metals"]["series"]["gold"][1], 4410)
        self.assertEqual(s["#flow/etf"]["totals"]["net"], 88)
        self.assertEqual(s["#tracker"]["turnoverYi"], 20)
        self.assertEqual(s["#tracker"]["netYi"], {"1": 22, "5": 110})
        self.assertAlmostEqual(sum(s["#tracker"]["byIndex5dYi"].values()), 110)
        self.assertTrue(s["#metals/reserves"]["reference"])
        self.assertIn("参考快照", snapshot.source("#industry/dividend")["detail"])
        self.assertEqual(snapshot.source("#macro")["href"], "#macro")
        self.assertNotIn("/api/live", self.calls)
        self.assertNotIn("/api/status", self.calls)
        self.assertNotIn("/api/flow?part=live", self.calls)
        self.assertNotIn("/api/assets/news", self.calls)

    async def test_paged_tool_reads_keep_snapshot_and_never_request_model_paths(self):
        snapshot = await self.board.snapshot()
        page = "#flow/etf"
        rows = snapshot.read(page, "items", offset=2, limit=5)
        self.assertEqual((rows["offset"], rows["next"], rows["total"]), (2, 7, 100))
        self.assertEqual(rows["items"][0]["amount"], 4)
        self.assertEqual(snapshot.read(page, "items.2.amount")["value"], 4)
        self.assertLess(len(json.dumps(snapshot.read("#tracker", "reference.items", limit=50))), 12000)
        self.assertEqual(snapshot.read("#metals", "series.gold.points")["items"], [["2026-12-19", 4410]])
        calls = self.calls.copy()
        for args in (("http://other.test",), (page, "items.-1"), (page, "items.500"),
                     (page, "../api/status"), (page, "items", 0, 51)):
            with self.assertRaises(ValueError):
                snapshot.read(*args)
        self.assertEqual(self.calls, calls)

    async def test_single_download_version_change_and_revocation(self):
        a, b = await asyncio.gather(self.board.snapshot(), self.board.snapshot())
        self.assertEqual(self.calls["/api/tracker"], 1)
        self.assertEqual(a.scope, b.scope)
        self.bodies["/api/readings-version"]["recent"]["market"]["net"] = 12
        self.assertEqual((await self.board.snapshot()).summary["#flow"]["liveMarket"]["net"], 12)
        self.assertEqual(a.summary["#flow"]["liveMarket"]["net"], 11)
        self.assertEqual(self.calls["/api/tracker"], 1)
        self.bodies["/api/readings-version"] = {"version": "b", "scope": "two"}
        self.bodies["/api/industry"] = lambda: httpx.Response(403, text="do not propagate")
        self.history["shares_history"]["20261222"].pop("510300")
        c = await self.board.snapshot()
        self.assertEqual(self.calls["/api/tracker"], 2)
        self.assertNotEqual(c.scope, a.scope)
        self.assertNotIn("5", c.summary["#tracker"]["netYi"])
        self.assertEqual(c.summary["#tracker"]["netAsOf"], "20261221")
        self.assertFalse(c.summary["#industry"]["available"])
        self.assertTrue(a.summary["#industry"]["available"])
        self.assertNotIn("do not propagate", str(c.summary))
        self.assertEqual(c.read("#industry")["items"], {})
        self.assertNotIn("net", c.summary["#flow"]["liveMarket"])
        self.bodies["/api/readings-version"] = lambda: httpx.Response(503)
        d = await self.board.snapshot()
        self.assertFalse(d.scope)
        self.assertFalse(d.summary["#market"]["available"])

    async def test_revocation_while_fetching_payloads(self):
        def midflight():
            self.bodies["/api/readings-version"] = {"version": "c", "scope": "reset"}
            return httpx.Response(200, json={"asOf": "2026-12-21", "assets": [{"name": "secret"}]})

        self.bodies["/api/assets"] = midflight
        snap = await self.board.snapshot()
        self.assertFalse(snap.scope)
        self.assertNotIn("secret", str(snap.summary))

    async def test_unrelated_outage_keeps_follow_ups_and_does_not_repeat_slow_fetch(self):
        self.bodies["/api/industry"] = lambda: httpx.Response(503)
        first, second = await self.board.snapshot(), await self.board.snapshot()
        self.assertTrue(first.scope)
        self.assertEqual(first.scope, second.scope)
        self.assertEqual(self.calls["/api/industry"], 1)
        self.assertFalse(second.summary["#industry"]["available"])
        self.assertTrue(second.summary["#metals"]["available"])
        self.bodies["/api/readings-version"]["version"] = "restored"
        self.bodies["/api/industry"] = {"asOf": "2026-12-22", "items": []}
        self.assertNotEqual(first.scope, (await self.board.snapshot()).scope)


class PublishedVersionTest(unittest.TestCase):
    def test_assistant_assets_are_shared_without_exposing_workbench_scripts(self):
        host = "https://board.test"
        with TemporaryDirectory() as tmp:
            app = create_dashboard(origin=host, api_url="https://api.test", api_key="private",
                                   cache_path=Path(tmp) / "cache.sqlite3", client=object(), refresh_seconds=0)
            with TestClient(app, base_url=host) as client:
                html = client.get("/").text
                for name in ("agent-markdown.js", "agent-markdown.css", "marked-18.4.4.umd.js"):
                    self.assertIn("/assets/" + name, html)
                    self.assertEqual(client.get("/assets/" + name).content,
                                     (Path("financedb/static") / name).read_bytes())
                self.assertEqual(client.get("/assets/agent-settings.js").status_code, 404)

    def test_dashboard_read_only_opaque_validators(self):
        host = "https://board.test"
        with TemporaryDirectory() as tmp:
            app = create_dashboard(origin=host, api_url="https://api.test", api_key="private",
                                   cache_path=Path(tmp) / "cache.sqlite3", client=object(), refresh_seconds=0)
            with TestClient(app, base_url=host) as client:
                def state():
                    response = client.get("/api/readings-version")
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    result = response.json()
                    self.assertEqual(set(result), {"scope", "version", "recent"})
                    return result

                first = state()
                self.assertEqual(first, state())
                service = app.state.service
                service.payloads["assets"] = {"assets": []}
                newer = state()
                self.assertEqual(first["scope"], newer["scope"])
                self.assertNotEqual(first["version"], newer["version"])
                service._last_grants = ["private"]
                policy = state()
                self.assertNotEqual(newer["scope"], policy["scope"])
                self.assertNotIn("private", str(policy))
                service._last_grants = []
                self.assertNotEqual(state()["scope"], policy["scope"])
                service._last_grants = ["sina_flash_news"]
                service.metal_news._cached = {"metals": {"news": [{"title": "test headline"}]}}
                self.assertIn("test headline", str(state()["recent"]))
                service.metal_news._blocked = True
                self.assertNotIn("test headline", str(state()["recent"]))
                self.assertEqual(client.post("/api/readings-version").status_code, 405)
                with patch.object(service.client, "datasets", side_effect=UpstreamError(403, "denied", "revoked")):
                    with self.assertLogs("financedb.dashboard", "WARNING"):
                        self.assertFalse(service.refresh())
                self.assertEqual(client.get("/api/readings-version").status_code, 503)
