"""Exercise actual HTTP/SSE, workbench, storage and model exchange with no network."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
import httpx

from financedb.agent_service import create_agent, COOKIE
from financedb.agent_context import PAGES
from financedb.agent_loop import ANSWER_REVIEW
from financedb.web import create_app


HQ = "https://hq.test"
ADMIN_TOKEN = "a" * 36
AUTH = {"Authorization": "Bearer " + ADMIN_TOKEN}
KEY = "synthetic-private-test-secret"
API = "https://finance.test"
MODEL = "https://model.test/v1"
OPS = "http://127.0.0.1:8765"


def completion(text="", tool=None):
    if tool:
        name, args = tool
        raw = json.dumps(args)
        parts = [{"reasoning_content": "hidden", "tool_calls": [
            {"index": 0, "id": "call_0", "type": "function", "function": {"name": name, "arguments": raw[:3]}}]},
                 {"tool_calls": [{"index": 0, "function": {"arguments": raw[3:]}}]}]
    else:
        parts = [{"content": text[:2]}, {"content": text[2:]}]
    result = [{"choices": [{"delta": p}]} for p in parts]
    result += [{"choices": [{"delta": {}, "finish_reason": "tool_calls" if tool else "stop"}]},
               {"choices": [], "usage": {"total_tokens": 101}}]
    return httpx.Response(200, text="".join("data: " + json.dumps(p) + "\n\n" for p in result) + "data: [DONE]\n\n",
                          headers={"content-type": "text/event-stream"})


class AgentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.requests, self.answers = [], []
        self.model_url = MODEL
        self.grants = [{"id": "daily", "date_field": "trade_date", "code_field": "ts_code", "title": "日线"}]
        self.scope = "grants-1"
        self.app = create_agent(origin=HQ, api_url=API, api_key="private-data-key",
                                path=self.tmp / "private.db", admin_token=ADMIN_TOKEN,
                                transport=httpx.MockTransport(self.mock), custom_urls=[MODEL])
        self.browser = self.enterContext(TestClient(self.app, base_url=HQ, headers={"origin": HQ}))
        self.admin = "/internal/agent"
        self.guest = "/api/agent/"
        self.rev = 0

    def mock(self, req):
        self.assertNotIn(ADMIN_TOKEN, repr(req.headers.raw))
        if req.url.host == "hq.test":
            self.assertNotIn("authorization", req.headers)
            self.assertNotIn("x-api-key", req.headers)
            if req.url.path.endswith("readings-version"):
                return httpx.Response(200, json={"scope": self.scope, "version": "one"})
            if req.url.path == "/api/industry":
                return httpx.Response(200, json={"asOf": "2026-12-22", "items": [{"name": "电子", "pe": 29.5}]})
            return httpx.Response(200, json={})
        if req.url.host == "finance.test":
            self.assertEqual(req.headers["x-api-key"], "private-data-key")
            if req.url.path == "/v1/datasets":
                return httpx.Response(200, json={"datasets": self.grants})
            self.assertEqual(req.url.path, "/v1/datasets/daily/rows")
            self.assertEqual(req.url.params["fields"], "trade_date,close")
            return httpx.Response(200, json={"rows": [{"trade_date": "20261222", "close": 12, "private": 99}]})
        self.assertEqual(str(req.url), self.model_url + "/chat/completions")
        self.assertEqual(req.headers["authorization"], "Bearer " + KEY)
        self.assertNotIn("x-api-key", req.headers)
        self.requests.append(json.loads(req.content))
        return self.answers.pop(0) if self.answers else completion("这是模拟回答")

    def send(self, action, **body):
        response = self.browser.post(self.admin + "/" + action, headers=AUTH,
                                     json={"revision": self.rev, **body})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(KEY, response.text)
        data = response.json()
        self.rev = data.get("revision", self.rev)
        return data

    def configure(self, **changes):
        cfg = dict(provider="custom", model="offline", base_url=MODEL, api_key=KEY,
                   mode="public", hard_prompt="每一轮都要核对口径", work_prompt="按日期比较", persona="行情研究员")
        self.send("save", config={**cfg, **changes})
        return self.send("publish")

    def chat(self, session="", message="为什么？"):
        response = self.browser.post(self.guest + "chat", json={"session_id": session, "message": message,
            "selection": "整体法", "context": {"page": "#industry", "filters": "近5年", "as_of": "2026-12-22"}})
        self.assertEqual(200, response.status_code, response.text)
        self.assertIn("text/event-stream", response.headers["content-type"])
        self.assertNotIn(KEY, response.text)
        self.assertNotIn("hidden", response.text)
        return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]

    def test_draft_probe_publish_rollback_and_scoping(self):
        self.assertEqual(self.browser.get(self.guest + "status").json(), {"enabled": False})
        state = self.configure(mode="preview")
        self.assertEqual(state["version"], 1)
        self.assertTrue(state["draft"]["api_key_set"])
        self.assertNotIn(KEY.encode(), (self.tmp / "private.db").read_bytes())
        self.assertEqual(self.browser.post(self.guest + "chat", json={"message": "A"}).status_code, 404)
        self.answers = [completion(tool=("calculate", {"operation": "sum", "values": [1, 2]})), completion("3")]
        self.assertIn("正常", self.send("test")["text"])
        self.assertEqual(self.send("preview", message="最近一个交易日")["text"], "这是模拟回答")
        self.send("save", config={**state["draft"], "name": "问行情", "mode": "public"})
        self.assertFalse(self.browser.get(self.guest + "status").json()["enabled"])
        self.assertEqual(self.send("publish")["version"], 2)
        self.assertEqual(self.browser.get(self.guest + "status").json(),
                         {"enabled": True, "name": "问行情", "avatar": "blue"})
        self.assertEqual(self.browser.post(self.admin + "/publish", headers=AUTH, json={"revision": 1}).status_code, 409)
        self.assertEqual(self.send("rollback")["published"]["mode"], "preview")
        self.assertFalse(self.browser.get(self.guest + "status").json()["enabled"])

    def test_stream_real_tool_loop_context_and_history(self):
        self.configure(datasets="daily:trade_date,close", max_tools=1, max_tokens=1900)
        self.answers = [completion(tool=("query_rows", {"dataset": "daily", "code": "600000.SH"})),
                        completion("成交放量")]
        events = self.chat(message="电子和大盘")
        self.assertEqual(events[-1]["type"], "done", events)
        self.assertEqual("".join(x["text"] for x in events if x["type"] == "delta"), "成交放量")
        self.assertEqual(events[-1]["sources"][0]["href"], "#industry")
        self.assertIn("daily", events[-1]["sources"][1]["detail"])
        first, second = self.requests
        for body in self.requests:
            self.assertEqual(body["max_tokens"], 1900)
            self.assertEqual(body["temperature"], 0.2)
            self.assertIn("每一轮都要核对口径", body["messages"][0]["content"])
        data = json.loads(first["messages"][-1]["content"])
        self.assertEqual(set(data["全站读数"]), set(PAGES))
        self.assertEqual(data["全站读数"]["#industry"]["items"][0][:2], ["电子", 29.5])
        self.assertEqual(data["selection"], "整体法")
        self.assertEqual(data["context"]["filters"], "近5年")
        self.assertNotIn("tools", second)
        self.assertNotIn("private", second["messages"][-1]["content"])
        self.assertIn("20261222", second["messages"][-1]["content"])
        usage = self.browser.get(self.admin, headers=AUTH).json()["usage"]
        self.assertEqual((usage["tokens"], usage["successes"], usage["logs"][0]["datasets"]), (202, 1, ["daily"]))
        session = events[0]["session_id"]
        self.chat(session)
        self.assertIn("成交放量", str(self.requests[-1]))
        self.grants = []
        self.chat(session)
        self.assertNotIn("成交放量", str(self.requests[-1]))
        self.assertNotIn("query_rows", str(self.requests[-1]["tools"]))

    def test_answer_review_follows_each_config_and_tool_call_but_not_connection_probe(self):
        state = self.configure()
        draft = {**state["draft"], "persona": "宏观研究员", "work_prompt": "先讲利率变化", "hard_prompt": "标注基点"}
        self.send("save", config=draft)
        self.send("preview", message="利率如何变化？")
        self.send("preview", published=True, message="利率如何变化？")
        reply = "截至 12 月 23 日，估算净申购 **+171.39 亿元**。"
        self.answers = [completion(tool=("calculate", {"operation": "sum", "values": [1, 2]})),
                        completion(reply), completion("较前日增加。")]
        events = self.chat()
        self.assertEqual("".join(e["text"] for e in events if e["type"] == "delta"), reply)
        self.chat(events[0]["session_id"], "跟前一天比呢？")
        self.assertEqual(len(self.requests), 5)
        for i, request in enumerate(self.requests):
            config = draft if i == 0 else state["published"]
            system = request["messages"][0]
            self.assertEqual(system["role"], "system")
            for field in ("persona", "work_prompt", "hard_prompt"):
                self.assertIn(config[field], system["content"])
            self.assertEqual(system["content"].count(ANSWER_REVIEW), 1)
            for message in request["messages"][1:]:
                self.assertNotIn(ANSWER_REVIEW, message.get("content") or "")
        self.assertIn("humanizer-zh", ANSWER_REVIEW)
        self.assertIn("百分比与百分点", ANSWER_REVIEW)
        self.assertIn("套话收尾", ANSWER_REVIEW)
        self.assertIn("有没有把“可能”写成“确定”", ANSWER_REVIEW)
        self.assertNotIn("改写前", ANSWER_REVIEW)
        self.assertNotIn("allowed-tools", ANSWER_REVIEW)

        self.answers = [completion(tool=("calculate", {"operation": "sum", "values": [1, 2]})), completion("3")]
        self.send("test")
        self.assertEqual(len(self.requests), 7)
        for probe in self.requests[5:]:
            self.assertEqual(probe["messages"][0], {"role": "system", "content": draft["hard_prompt"]})

    def test_tracker_screen_stays_usable_without_a_published_summary(self):
        self.configure()
        screen = "收盘复盘 12 月 24 日 20 只重点 ETF 合计成交额为近 20 日均额的 0.88 倍"
        result = self.browser.post(self.guest + "chat", json={
            "message": "这个倍数是什么意思？", "context": {"page": "#tracker", "screen": screen}})
        self.assertEqual(result.status_code, 200)
        system, question = self.requests[0]["messages"]
        self.assertIn("Markdown", system["content"])
        self.assertIn("当前页有答案就直接解释", system["content"])
        self.assertIn("不要向用户描述内部快照状态", system["content"])
        self.assertIn("不能据此认定买方", system["content"])
        data = json.loads(question["content"])
        self.assertEqual(data["context"]["screen"], screen)
        self.assertEqual(data["全站读数"]["#tracker"]["title"], "汪汪队跟踪器")
        self.assertFalse(any("available" in item for item in data["全站读数"].values()))

    def test_clear_visitor_isolation_and_revocation(self):
        self.configure()
        session = self.chat(message="属于甲")[0]["session_id"]
        self.scope = "changed"
        self.chat(session, "甲2")
        self.assertNotIn("属于甲", str(self.requests[-1]))
        self.browser.cookies.clear()
        session2 = self.chat(session, "属于乙")[0]["session_id"]
        self.assertNotEqual(session, session2)
        self.assertNotIn("甲2", str(self.requests[-1]))
        self.assertTrue(self.browser.cookies.get(COOKIE))
        self.assertTrue(self.browser.post(self.guest + "clear", json={"session_id": session2}).json()["ok"])
        self.chat(session2)
        self.assertNotIn("属于乙", str(self.requests[-1]))

    def test_no_leaks_when_model_fails_and_visitor_quota(self):
        self.configure(visitor_limit=1)
        self.answers = [httpx.Response(502, text=KEY)]
        result = self.chat()
        self.assertEqual(result[-1]["type"], "error")
        self.assertNotIn("502", str(result))
        self.assertIn("额度", self.chat()[-1]["text"])
        usage = self.browser.get(self.admin, headers=AUTH).json()["usage"]
        self.assertEqual(usage["errors"], 1)
        self.assertEqual(usage["logs"][0]["error"], "model_502")
        self.assertNotIn("为什么", str(usage))

    def test_new_provider_does_not_receive_previous_dialog(self):
        self.configure()
        session = self.chat(message="旧服务专用上下文")[0]["session_id"]
        self.send("save", config={"mode": "public", "provider": "deepseek", "model": "fixture", "api_key": KEY})
        self.send("publish")
        self.model_url = "https://api.deepseek.com/v1"
        events = self.chat(session)
        self.assertEqual(events[-1]["type"], "done")
        self.assertNotIn("旧服务专用上下文", str(self.requests[-1]))

    def test_output_reservation_limits_usage_before_contacting_model(self):
        self.configure(daily_tokens=1)
        self.assertIn("额度", self.chat()[-1]["text"])
        self.assertEqual(self.requests, [])

    def test_disabling_after_publish_clears_sessions(self):
        self.configure()
        session = self.chat()[0]["session_id"]
        self.assertIn(session, self.app.state.agent.sessions)
        self.send("save", config={"mode": "off"})
        self.send("publish")
        self.assertEqual(self.app.state.agent.sessions, {})
        self.assertEqual(self.browser.get(self.guest + "status").json(), {"enabled": False})

    def test_boundaries_and_endpoint_key_change(self):
        self.assertEqual(self.browser.get(self.admin).status_code, 403)
        self.assertEqual(self.browser.post(self.guest + "chat", json={"message": "A"},
                                           headers={"origin": "https://third.test"}).status_code, 403)
        self.assertEqual(self.browser.post(self.guest + "chat", json={"message": "A","history": []}).status_code, 422)
        state = self.configure()
        for fields in ({"base_url": "https://unlisted.test"}, {"datasets": "daily:*"}, {"max_tools": 0}):
            result = self.browser.post(self.admin + "/save", headers=AUTH,
                json={"revision": self.rev, "config": {**state["draft"], **fields, "api_key": KEY}})
            self.assertEqual(422, result.status_code)
            self.assertNotIn(KEY, result.text)
        changed = self.send("save", config={"provider": "deepseek", "api_key_set": True, "model": "other"})
        self.assertFalse(changed["draft"]["api_key_set"])
        self.assertEqual(self.browser.post(self.admin + "/publish", headers=AUTH,
                                          json={"revision": self.rev}).status_code, 422)

    def test_ops_authentication_and_private_bridge(self):
        app = create_app(f"sqlite:///{self.tmp / 'ops.db'}", job_manager=Mock(), accounts_path=self.tmp / "users.db")
        browser = self.enterContext(TestClient(app, base_url=OPS, client=("127.0.0.1", 45555), headers={"origin": OPS}))
        self.assertEqual(browser.get("/ops/agent").status_code, 401)
        result = browser.post("/auth/register", json={"username": "operator", "password": "test-admin-password"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(browser.post("/ops/agent/save", headers={"origin": HQ}, json={}).status_code, 403)
        with patch.dict("os.environ", FINANCEDB_AGENT_ADMIN_TOKEN=ADMIN_TOKEN):
            real = httpx.AsyncClient
            with patch("financedb.agent_admin.httpx.AsyncClient", side_effect=lambda **kw: real(
                    transport=httpx.ASGITransport(app=self.app), **kw)):
                self.assertEqual(browser.get("/ops/agent").json()["revision"], 0)
                result = browser.post("/ops/agent/save", json={"revision": 0, "config": {"name": "运营草稿"}})
                self.assertEqual(result.json()["draft"]["name"], "运营草稿")
                self.assertEqual(result.headers["cache-control"], "no-store")
                self.assertEqual(browser.post("/ops/agent/unknown", json={}).status_code, 404)
