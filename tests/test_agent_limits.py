"""Dashboard assistant limits, using the in-process agent and a mock model."""
import asyncio
import json
import math
from pathlib import Path
import re
import unittest
from unittest.mock import patch

import httpx

from financedb import agent_admin
from financedb.agent_config import MAX_TOOL_CALLS, MAX_TURN_SECONDS, Settings
from financedb.agent_loop import compact
from tests import test_agent_service as fixture


ROOT = Path(__file__).resolve().parents[1]
SUM = ("calculate", {"operation": "sum", "values": [1, 2]})


class AgentLimitsTest(unittest.TestCase):
    def setUp(self):
        self.service = fixture.AgentTest()
        self.addCleanup(self.service.doCleanups)
        self.service.setUp()
        self.store = self.service.app.state.agent.store

    def test_form_and_service_limits(self):
        self.assertEqual((MAX_TOOL_CALLS, MAX_TURN_SECONDS), (128, 1800))
        html = (ROOT / "financedb/static/index.html").read_text()
        form = html.split('id="agent-form"')[1].split("</form>")[0]
        state = self.store.state()
        for name, default, low, high in (("max_tools", 16, 1, MAX_TOOL_CALLS), ("timeout", 180, 5, MAX_TURN_SECONDS)):
            self.assertEqual(state["draft"][name], default)
            field = re.search(fr'<input\b[^>]*name="{name}"[^>]*>', form).group()
            bounds = dict(re.findall(r'(min|max)="(\d+)"', field))
            self.assertEqual(bounds, {"min": str(low), "max": str(high)})
            for invalid in (low - 1, high + 1):
                result = self.service.browser.post("/internal/agent/save", headers=fixture.AUTH,
                                                   json={"revision": 0, "config": {name: invalid}})
                self.assertEqual(result.status_code, 422)
        live = self.service.configure(max_tools=MAX_TOOL_CALLS, timeout=MAX_TURN_SECONDS)["published"]
        self.assertEqual((live["max_tools"], live["timeout"]), (MAX_TOOL_CALLS, MAX_TURN_SECONDS))

    def test_admin_and_chat_proxies_allow_long_turns(self):
        service = self.service
        service.configure(timeout=MAX_TURN_SECONDS)
        service.answers = [fixture.completion(tool=SUM), fixture.completion("3"), fixture.completion("3")]
        body = json.dumps({"revision": service.rev, "message": "1 + 2"}).encode()
        client = httpx.AsyncClient
        transport = httpx.ASGITransport(app=service.app)
        with (
            patch.object(agent_admin, "os", environ={"FINANCEDB_AGENT_ADMIN_TOKEN": fixture.ADMIN_TOKEN}),
            patch.object(httpx, "AsyncClient", side_effect=lambda **kw: client(transport=transport, **kw)) as bridge,
        ):
            for action in ("test", "preview"):
                result = asyncio.run(agent_admin.forward(action, body))
                self.assertTrue(result["text"])
                self.assertGreater(bridge.call_args.kwargs["timeout"], MAX_TURN_SECONDS)
        nginx = (ROOT / "deploy/dashboard/nginx.conf.example").read_text()
        chat = nginx.split("location = /api/agent/chat")[1].split("proxy_pass")[1].split("}")[0]
        self.assertGreater(int(re.search(r"proxy_read_timeout\s+(\d+)s;", chat)[1]), MAX_TURN_SECONDS)

    def test_large_batch_executes_only_remaining_calls_then_summarizes(self):
        service = self.service
        service.configure(max_tools=34)
        calls = [{"index": i, "id": f"batch_{i}", "type": "function",
                  "function": {"name": SUM[0], "arguments": json.dumps(SUM[1])}} for i in range(34)]
        batch = {"choices": [{"message": {"tool_calls": calls}, "finish_reason": "tool_calls"}]}
        service.answers = [fixture.completion(tool=SUM), httpx.Response(200, json=batch), fixture.completion("3")]
        self.assertEqual(service.chat()[-1]["type"], "done")
        first, second, final = service.requests
        self.assertIn("tools", first)
        self.assertIn("tools", second)
        self.assertNotIn("tools", final)
        results = [json.loads(m["content"]) for m in final["messages"] if m["role"] == "tool"]
        self.assertEqual([r.get("value") for r in results], [3] * 34 + [None])
        self.assertIn("error", results[-1])

    def test_repeated_model_requests_replace_only_this_turns_reservation(self):
        service = self.service
        budget = 30000
        service.configure(max_tools=17, daily_tokens=budget)
        self.store.begin(Settings(), "other", "parallel", 1)
        self.store.reserve("parallel", 1000, budget)
        service.answers = [fixture.completion(tool=SUM) for _ in range(17)] + [fixture.completion("3")]
        with patch.object(self.store, "reserve", wraps=self.store.reserve) as reserve:
            self.assertEqual(service.chat()[-1]["type"], "done")
        self.assertEqual(len(service.requests), 18)
        for i, (call, body) in enumerate(zip(reserve.call_args_list, service.requests, strict=True)):
            estimate = math.ceil(len(compact(body)) / 2) + body["max_tokens"]
            self.assertEqual(call.args[1], 101 * i + estimate)
        self.assertEqual(self.store.state()["usage"]["tokens"], 1000 + 18 * 101)
        self.store.reserve("parallel", budget - 18 * 101 - 1, budget)
        self.assertIn("额度", service.chat()[-1]["text"])
        self.assertEqual(len(service.requests), 18)
