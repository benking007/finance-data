"""Independent dashboard assistant. Operates exclusively on published HTTP data."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import hmac
import logging
import os
import re
import secrets
import time
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
import httpx
from pydantic import BaseModel, ConfigDict, Field

from .agent_config import AgentStore, Settings
from .agent_context import DashboardContext
from .agent_loop import AgentLoop, ModelError, compact, messages_for
from .agent_tools import Tools
from .public_transport import matches_public_origin, public_authority

LOG = logging.getLogger(__name__)
COOKIE = "hq_visitor"
TTL = 86400


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Session(Input):
    session_id: str = Field("", pattern=r"^(?:[a-f0-9]{32})?$")


class Question(Session):
    message: str = Field(min_length=1, max_length=2000)
    selection: str = Field("", max_length=500)
    context: dict[str, str] = Field(default_factory=dict, max_length=16)


class Change(Input):
    revision: int = Field(ge=0)
    config: Settings | None = None
    published: bool = False
    message: str = Field("", max_length=2000)


@dataclass
class Conversation:
    owner: str
    epoch: int
    expires: float = field(default_factory=lambda: time.monotonic() + TTL)
    busy: bool = False
    scope: tuple = ()
    turns: list = field(default_factory=list)


def _event(data):
    return "data: " + compact(data) + "\n\n"


def _failure(error):
    if isinstance(error, HTTPException) and error.status_code == 429:
        return "quota", error.detail
    if isinstance(error, TimeoutError) or isinstance(error, httpx.TimeoutException):
        return "timeout", "这次查询超时了，请稍后再试。"
    if isinstance(error, PermissionError):
        return "scope_changed", "数据范围已更新，请重新提问。"
    code = str(error) if isinstance(error, ModelError) else type(error).__name__
    return code, "暂时无法回答，请稍后再试。"


class Assistant:
    def __init__(self, store):
        self.store = store
        self.sessions = {}
        self.policy_epoch = 0

    def publish(self, change, rollback):
        _, old = self.store.active()
        state = self.store.publish(change.revision, rollback)
        new = state["published"]
        if not old or new["mode"] != "public" or new["datasets"] != old["datasets"]:
            self.policy_epoch += 1
            self.sessions.clear()
        return state

    def prune(self):
        stamp = time.monotonic()
        for key, item in list(self.sessions.items()):
            if item.expires <= stamp:
                del self.sessions[key]

    def open(self, owner, key):
        self.prune()
        session = self.sessions.get(key)
        if not session or session.owner != owner:
            if len(self.sessions) >= 2048:
                oldest = next((k for k, v in self.sessions.items() if not v.busy), None)
                if not oldest:
                    raise HTTPException(429, "请稍后再试")
                del self.sessions[oldest]
            key = uuid4().hex
            self.sessions[key] = session = Conversation(owner, self.policy_epoch)
        if session.busy:
            raise HTTPException(409, "上一条问题正在回答中")
        session.busy = True
        return key, session

    async def run(self, runtime, question, session=None, *, probe=False):
        version, cfg, key = runtime
        trace, started = uuid4().hex, time.monotonic()
        visitor = session.owner if session else ""
        store = self.store
        store.begin(cfg, visitor, trace, version)
        failure = ""
        tools = None

        def check():
            if session and session.epoch != self.policy_epoch:
                raise PermissionError

        loop = AgentLoop(self.llm, cfg, key, lambda n: store.reserve(trace, n, cfg.daily_tokens), check)
        try:
            async with asyncio.timeout(cfg.timeout):
                if not probe:
                    yield {"type": "status", "text": "正在核对看板读数"}
                snapshot = None if probe else await self.dashboard.snapshot()
                page = question.context.get("page", "")
                tools = Tools(snapshot, self.api, cfg.fields(), page)
                scope = (cfg.provider, cfg.base_url, snapshot.scope, await tools.catalog_scope()) if not probe else ()
                prior = session.turns if session and snapshot and snapshot.scope and session.scope == scope else []
                payload = question.model_dump(exclude={"session_id"})
                if probe:
                    messages = [{"role": "system", "content": cfg.hard_prompt},
                                {"role": "user", "content": "调用 calculate 的 sum 计算 1 加 2，只回复结果。"}]
                else:
                    messages = messages_for(cfg, tools, payload, prior)
                answer = []
                async for event in loop.run(messages, tools, probe=probe):
                    if event["type"] == "delta":
                        answer.append(event["text"])
                    yield event
                check()
                if session:
                    session.scope = scope
                    session.turns = prior[-5:] + [{"question": payload, "answer": "".join(answer)[:6000]}]
                    session.expires = time.monotonic() + TTL
                yield {"type": "done", "sources": list(tools.sources.values()), "tokens": loop.tokens,
                       "ms": round(1000 * (time.monotonic() - started))}
        except (asyncio.CancelledError, GeneratorExit):
            failure = "cancelled"
            raise
        except Exception as exc:
            failure, message = _failure(exc)
            LOG.warning("agent turn %s failed: %s", trace, failure)
            if session is None:
                if failure == "quota":
                    raise
                raise HTTPException(502, f"助手调用未完成（{failure}），追踪编号 {trace}") from None
            yield {"type": "error", "text": message}
        finally:
            store.finish(trace, round(1000 * (time.monotonic() - started)), loop.tokens,
                         tools.datasets if tools else (), failure, tools.errors[0] if tools and tools.errors else "")


def create_agent(*, origin, api_url, admin_token, path, api_key="", custom_urls=(), preview=False, transport=None):
    authority = public_authority(origin, preview)
    public_authority(api_url, preview)
    if len(admin_token) < 32 or not admin_token.isascii() or not admin_token.isprintable():
        raise ValueError("请给行情助手配置至少 32 位的内部管理令牌")
    agent = Assistant(AgentStore(path, custom_urls))

    @asynccontextmanager
    async def lifespan(app):
        opts = dict(transport=transport, trust_env=False, follow_redirects=False, timeout=8.0)
        async with (httpx.AsyncClient(base_url=origin, **opts) as dashboard,
                    httpx.AsyncClient(base_url=api_url, headers={"X-API-Key": api_key}, **opts) as api,
                    httpx.AsyncClient(**opts) as llm):
            agent.dashboard = DashboardContext(dashboard)
            agent.api = api if api_key else None
            agent.llm = llm
            async def cleanup():
                while True:
                    await asyncio.sleep(60)
                    agent.prune()

            task = asyncio.create_task(cleanup())
            try:
                yield
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                agent.sessions.clear()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan, redirect_slashes=False)
    app.state.agent = agent

    @app.middleware("http")
    async def boundary(request, call_next):
        private = request.url.path.startswith("/internal/")
        if private:
            if not hmac.compare_digest(request.headers.get("authorization", "").encode(), ("Bearer " + admin_token).encode()):
                return JSONResponse({"detail": "助手管理凭据无效"}, status_code=403)
        elif (not matches_public_origin(request, origin, authority)
              or (request.method == "POST" and request.headers.getlist("origin") != [origin])):
            return JSONResponse({"detail": "请从行情看板发起请求"}, status_code=403)
        if request.method == "POST":
            size = request.headers.get("content-length", "")
            if not size.isdecimal() or len(size) > 8 or int(size) > (131072 if private else 49152):
                return JSONResponse({"detail": "请求内容过长"}, status_code=413)
            if request.headers.get("content-type", "").split(";")[0] != "application/json":
                return JSONResponse({"detail": "请求格式不正确"}, status_code=415)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        # Never serialize validation inputs; the draft may include a key.
        return JSONResponse({"detail": "请检查输入内容和参数范围"}, status_code=422)

    def visitor(request, response):
        token = request.cookies.get(COOKIE, "")
        if not re.fullmatch("[a-f0-9]{64}", token):
            token = secrets.token_hex(32)
            response.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=not preview,
                                max_age=TTL, path="/api/agent/")
        return hmac.digest(admin_token.encode(), token.encode(), "sha256").hex()

    @app.get("/api/agent/status")
    async def status(request: Request):
        _, active = agent.store.active()
        if not active or active["mode"] != "public":
            return {"enabled": False}
        response = JSONResponse({"enabled": True, "name": active["name"], "avatar": active["avatar"]})
        visitor(request, response)
        return response

    @app.post("/api/agent/clear")
    async def clear(request: Request, data: Session):
        session = agent.sessions.get(data.session_id)
        response = JSONResponse({"ok": True})
        if session and session.owner == visitor(request, response):
            agent.sessions.pop(data.session_id, None)
        return response

    @app.post("/api/agent/chat")
    async def chat(request: Request, data: Question):
        _, active = agent.store.active()
        if not active or active["mode"] != "public":
            raise HTTPException(404, "助手暂未开放")
        if len(compact(data.context)) > 6000:
            raise HTTPException(422, "页面摘录过长")
        runtime = agent.store.runtime()

        async def stream():
            try:
                yield _event({"type": "session", "session_id": session_id})
                async for event in agent.run(runtime, data, session):
                    if event["type"] == "done":
                        event = {"type": "done", "sources": event["sources"]}
                    yield _event(event)
            except HTTPException as exc:
                yield _event({"type": "error", "text": _failure(exc)[1]})
            finally:
                session.busy = False

        response = StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})
        session_id, session = agent.open(visitor(request, response), data.session_id)
        return response

    @app.get("/internal/agent")
    async def state():
        return agent.store.state()

    @app.post("/internal/agent/{action}")
    async def configure(action: str, change: Change):
        if action == "save" and change.config:
            change.config.fields()
            if change.config.datasets and not agent.api:
                raise HTTPException(422, "请先为助手服务配置独立的金融 API 密钥")
            return agent.store.save(change.revision, change.config)
        if action in {"publish", "rollback"}:
            return agent.publish(change, action == "rollback")
        if action not in {"test", "preview"}:
            raise HTTPException(404, "操作不存在")
        if action == "preview" and not change.message:
            raise HTTPException(422, "请输入试问内容")
        runtime = agent.store.runtime(published=change.published, revision=change.revision)
        answer = []
        async for event in agent.run(runtime, Question(message=change.message or "连接测试"), probe=action == "test"):
            if event["type"] == "delta":
                answer.append(event["text"])
            elif event["type"] == "done":
                result = {**event, "text": "".join(answer) if action == "preview" else "模型连接和工具调用正常"}
        return result

    return app


def agent_settings(env=os.environ):
    return dict(admin_token=env.get("FINANCEDB_AGENT_ADMIN_TOKEN", "").strip(),
                path=env.get("FINANCEDB_AGENT_PATH", "data/agent.sqlite3"),
                custom_urls=env.get("FINANCEDB_AGENT_MODEL_URLS", "").split(","),
                api_key=env.get("FINANCEDB_AGENT_API_KEY", "").strip())
