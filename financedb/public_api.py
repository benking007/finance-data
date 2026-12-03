"""Separate read-only HTTPS data service authenticated by API keys."""

from collections import Counter, deque
from contextlib import asynccontextmanager, closing
import os
from pathlib import Path
from secrets import token_bytes
import sqlite3
from threading import Lock
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

from fastapi import Depends, FastAPI, Query, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from starlette.exceptions import HTTPException

from .accounts import Accounts, QuotaExceeded
from .api_reference import API_KEY_HEADER
from .catalog import load_profiles
from .public_query import PublicQuery, PublicQueryError
from .public_transport import matches_public_origin, public_authority
from .storage import Store
from .web import parse_account_rate_limit


API_KEY = APIKeyHeader(name=API_KEY_HEADER, scheme_name="ApiKey", auto_error=False)
QUERY_POLICY = SimpleNamespace(scopes=None, csv=True)


def _problem(request, status, code, message, retry_after=None):
    headers = {"WWW-Authenticate": API_KEY_HEADER} if status == 401 else {}
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return JSONResponse({"error_code": code, "message": message, "request_id": request.state.request_id},
                        status_code=status, headers=headers)


def _query_params(request, allowed):
    names = [name for name, _ in request.query_params.multi_items()]
    if len(set(names)) != len(names) or set(names) - allowed:
        raise HTTPException(422, "查询参数重复或未登记")


def _routes(app):
    active = Counter()
    attempts = {}
    guard = Lock()

    def authenticated(request: Request, key: str | None = Security(API_KEY)):
        if len(request.headers.getlist(API_KEY_HEADER)) != 1:
            raise HTTPException(401, "请求需要有效的 API Key")
        accounts = request.app.state.accounts
        account = accounts.api_user(key)
        if account is None:
            raise HTTPException(401, "请求需要有效的 API Key")
        user_id = account["id"]
        with guard:
            if active[user_id] >= 8:
                raise HTTPException(429, "此账户的并发请求已达上限", headers={"Retry-After": "1"})
            if account["username"] not in request.app.state.unlimited_minute_users:
                now = monotonic()
                if len(attempts) >= 4096:
                    for label, recent in list(attempts.items()):
                        if now - recent[-1] >= 60:
                            del attempts[label]
                    if user_id not in attempts and len(attempts) >= 4096:
                        raise HTTPException(429, "请求过多，请稍后重试", headers={"Retry-After": "60"})
                history = attempts.setdefault(user_id, deque())
                while history and now - history[0] >= 60:
                    history.popleft()
                if len(history) >= request.app.state.requests_per_minute:
                    retry_after = max(1, int(61 - (now - history[0])))
                    raise HTTPException(429, "请求频率超限", headers={"Retry-After": str(retry_after)})
                history.append(now)
            active[user_id] += 1
        try:
            if accounts.api_user(key, consume=True) is None:
                raise HTTPException(401, "请求需要有效的 API Key")
            yield QUERY_POLICY
        finally:
            with guard:
                active[user_id] -= 1
                if not active[user_id]:
                    del active[user_id]

    @app.get("/healthz", include_in_schema=False)
    def health():
        return {"status": "ok"}

    @app.get("/v1/datasets", summary="可读取的数据目录")
    def datasets(request: Request, policy=Depends(authenticated)):
        _query_params(request, set())
        return request.app.state.query.datasets(policy)

    @app.get("/v1/datasets/{dataset_id}", summary="数据集定义和覆盖范围")
    def dataset(dataset_id: str, request: Request, policy=Depends(authenticated)):
        _query_params(request, set())
        return request.app.state.query.dataset(dataset_id, policy)

    @app.get("/v1/datasets/{dataset_id}/rows", summary="筛选并分页读取业务记录")
    def rows(
        dataset_id: str, request: Request,
        code: str | None = Query(None, max_length=128),
        start: str | None = Query(None, max_length=10),
        end: str | None = Query(None, max_length=10),
        fields: str | None = Query(None, max_length=4000),
        cursor: str | None = Query(None, max_length=1800),
        limit: int = Query(100, ge=1, le=1000),
        file_format: str = Query("json", alias="format", pattern="^(json|csv)$"),
        policy=Depends(authenticated),
    ):
        _query_params(request, {"code", "start", "end", "fields", "cursor", "limit", "format"})
        return request.app.state.query.rows(dataset_id, policy, code=code, start=start, end=end,
                                           fields=fields, cursor=cursor, limit=limit, file_format=file_format)


def _new_app(origin, lifespan=None):
    app = FastAPI(title="金融数据库 API", version="1.0", docs_url=None, redoc_url=None, openapi_url=None,
                  description="只读数据接口。登录官网生成 API Key，通过 X-API-Key 请求头提交。",
                  servers=[{"url": origin.rstrip("/")}], lifespan=lifespan, redirect_slashes=False)
    _routes(app)
    return app


def personal_openapi(origin):
    schema = _new_app(origin).openapi()
    error = {"type": "object", "required": ["error_code", "message", "request_id"],
             "properties": {name: {"type": "string"} for name in ("error_code", "message", "request_id")}}
    for path, methods in schema["paths"].items():
        responses = methods["get"]["responses"]
        responses["200"]["headers"] = {
            "X-Request-ID": {"schema": {"type": "string"}, "description": "请求编号"},
        }
        if path.endswith("/rows"):
            responses["200"]["content"]["text/csv"] = {"schema": {"type": "string"}}
        for code, description in ((401, "API Key 缺失、无效或已撤销"), (403, "操作未授权"),
                                  (404, "数据集未开放"), (409, "分页游标已失效"),
                                  (422, "查询参数无效"), (429, "达到请求额度"), (503, "服务暂不可用")):
            responses[str(code)] = {"description": description, "content": {"application/json": {"schema": error}}}
    return schema


def create_public_api(*, origin, database_url, accounts_path, preview=False):
    authority = public_authority(origin, preview)
    requests_per_minute = parse_account_rate_limit(os.getenv("FINANCEDB_ACCOUNT_REQUESTS_PER_MINUTE"))
    unlimited_minute_users = {
        username
        for item in os.getenv("FINANCEDB_UNLIMITED_MINUTE_USERS", "").split(",")
        if (username := item.strip().lower())
    }

    @asynccontextmanager
    async def lifespan(app):
        with closing(Store(database_url, read_only=True)) as store:
            store.validate_schema()
            if store.backend == "sqlite":
                state_path = Path(accounts_path).expanduser().resolve()
                data_path = store.identity[1]
                if state_path == data_path or state_path.exists() and state_path.samefile(data_path):
                    raise ValueError("账号库必须与业务库分开")
            app.state.accounts = Accounts(accounts_path)
            app.state.requests_per_minute = requests_per_minute
            app.state.unlimited_minute_users = unlimited_minute_users
            with closing(PublicQuery(store, load_profiles(), token_bytes(32))) as query:
                app.state.query = query
                yield

    app = _new_app(origin, lifespan)

    @app.middleware("http")
    async def protocol(request: Request, call_next):
        request.state.request_id = uuid4().hex
        scope = request.scope
        if not matches_public_origin(request, origin, authority):
            response = _problem(request, 400, "invalid_transport", "请使用配置的 HTTPS API 地址")
        elif not scope.get("raw_path") or len(scope["raw_path"]) + len(scope["query_string"]) > 8192:
            response = _problem(request, 414, "invalid_target", "请求路径或参数长度无效")
        elif sum(len(name) + len(value) for name, value in scope["headers"]) > 16384:
            response = _problem(request, 431, "headers_too_large", "请求头过大")
        elif request.headers.getlist("content-length") not in ([], ["0"]) or "transfer-encoding" in request.headers:
            response = _problem(request, 400, "unexpected_body", "此 API 接受无请求体的查询")
        else:
            response = await call_next(request)
        response.headers.update({"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                                 "X-Request-ID": request.state.request_id})
        return response

    @app.exception_handler(QuotaExceeded)
    async def daily_quota_error(request, exc):
        return _problem(request, 429, "quota_exceeded", str(exc), exc.retry_after)

    @app.exception_handler(sqlite3.Error)
    async def account_error(request, exc):
        return _problem(request, 503, "auth_unavailable", "账号库暂时不可用", 2)

    @app.exception_handler(PublicQueryError)
    async def query_error(request, exc):
        return _problem(request, exc.status, exc.error_code, str(exc))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return _problem(request, 422, "invalid_query", "查询参数格式有误")

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        codes = {401: "invalid_api_key", 404: "not_found", 405: "method_not_allowed",
                 422: "invalid_query", 429: "quota_exceeded"}
        response = _problem(request, exc.status_code, codes.get(exc.status_code, "request_error"), str(exc.detail))
        if exc.headers:
            response.headers.update(exc.headers)
        return response

    return app
