"""Separate read-only HTTPS data service authenticated by API keys."""

from collections import Counter, deque
from contextlib import ExitStack, asynccontextmanager, closing
import hmac
import os
from pathlib import Path
from secrets import token_bytes
import sqlite3
from threading import Lock
from time import monotonic
from types import SimpleNamespace
from typing import Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Query, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

from .accounts import Accounts, QuotaExceeded
from .api_reference import API_KEY_HEADER
from .catalog import load_profiles
from .ingest import RateLimiter, TushareClient
from .inspect_logs import LOG_LIMIT, configured_snapshot_path, read_inspect_logs
from .live_headlines import HeadlinesUnavailable, LiveHeadlines
from .ops_inspect import INSPECT_ENV, INSPECT_HEADER, parse_inspect_key
from .public_query import PublicQuery, PublicQueryError
from .public_transport import matches_public_origin, public_authority
from .realtime import (
    REALTIME_DATASETS, RESTRICTED_REALTIME, parse_realtime_codes, realtime_catalog, restricted_realtime_catalog,
)
from .realtime_internet import InternetQuotes
from .realtime_query import PLATFORM_REFRESH_SECONDS, RealtimeQuery, RealtimeUnavailable
from .realtime_tencent import UsQuotes, tencent_enabled
from .storage import Store
from .web import parse_account_rate_limit


API_KEY = APIKeyHeader(name=API_KEY_HEADER, scheme_name="ApiKey", auto_error=False)
DIRECT_REALTIME_REQUESTS_PER_MINUTE = 20
ATTEMPT_TABLE_LIMIT = 4096
LIMIT_ERROR_CODES = {
    "rate_limited": "分钟请求频率超限，按 Retry-After 等待后重试",
    "daily_quota_exceeded": "今日查询额度已用完，等到北京时间次日 00:00",
    "concurrency_limited": "此账户的并发请求已达上限，按 Retry-After 等待后重试",
    "limiter_saturated": "账号限流表已满，按 Retry-After 等待后重试",
}
STABLE_ERROR_CODES = (
    "invalid_api_key", "dataset_forbidden", "dataset_not_found", "not_found",
    "invalid_query", "invalid_cursor", "cursor_expired", "csv_forbidden",
    "rate_limited", "daily_quota_exceeded", "concurrency_limited", "limiter_saturated",
    "query_timeout", "query_busy", "database_unavailable", "auth_unavailable",
    "realtime_unavailable", "headlines_unavailable", "invalid_transport",
    "invalid_target", "headers_too_large", "unexpected_body", "method_not_allowed",
    "request_error",
)


class PublicLimitError(Exception):
    def __init__(self, error_code, message, retry_after):
        super().__init__(message)
        self.error_code = error_code
        self.retry_after = retry_after


class RealtimeQuoteResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    ts_code: str
    source: str = Field(description="实际行情来源，例如 tencent 或 platform")
    source_layer: Literal["internet", "tushare", "platform"] = Field(
        description="取数层级，默认取值为 internet 或 platform")
    source_time: str | None = Field(description="上游行情时间，未提供时为 null")
    collected_at: str = Field(description="采集时间，UTC")
    age_seconds: int = Field(description="按行情时间计算的秒数，无行情时间时使用采集时间")
    stale: bool = Field(description="行情已超过两个平台采集周期，或上游时间异常")


class RealtimeResponse(BaseModel):
    dataset_id: str
    status: Literal["complete", "partial"]
    rows: list[RealtimeQuoteResponse]
    missing_codes: list[str]
    platform_refresh_seconds: int
    last_failure: dict[str, str] | None = None


class FlashHeadline(BaseModel):
    news_id: str
    pub_date: str
    pub_time: str = Field(description="新浪发布时间，北京时间")
    title: str
    url: str | None = Field(description="新浪原文链接，不可用时为 null")


class LatestHeadlines(BaseModel):
    dataset_id: Literal["sina_flash_news"]
    checked_at: str = Field(description="最近一次成功读取上游的时间，UTC")
    rows: list[FlashHeadline]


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
                raise PublicLimitError("concurrency_limited", "此账户的并发请求已达上限", 1)
            if account["username"] not in request.app.state.unlimited_minute_users:
                now = monotonic()
                if len(attempts) >= ATTEMPT_TABLE_LIMIT:
                    for label, recent in list(attempts.items()):
                        if now - recent[-1] >= 60:
                            del attempts[label]
                    if user_id not in attempts and len(attempts) >= ATTEMPT_TABLE_LIMIT:
                        raise PublicLimitError("limiter_saturated", "请求过多，请稍后重试", 60)
                history = attempts.setdefault(user_id, deque())
                while history and now - history[0] >= 60:
                    history.popleft()
                if len(history) >= request.app.state.requests_per_minute:
                    retry_after = max(1, int(61 - (now - history[0])))
                    raise PublicLimitError("rate_limited", "请求频率超限", retry_after)
                history.append(now)
            active[user_id] += 1
        try:
            if accounts.api_user(key, consume=True) is None:
                raise HTTPException(401, "请求需要有效的 API Key")
            yield SimpleNamespace(scopes=dict.fromkeys(accounts.granted_datasets(user_id)), csv=True,
                                 tushare_realtime=accounts.tushare_realtime_allowed(user_id),
                                 user_id=user_id)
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
        code: str | None = Query(None, max_length=128,
                                 description="按数据集 code_field 精确匹配。大表应带代码或日期窗口，不要无筛选扫全表。"),
        start: str | None = Query(None, max_length=10,
                                  description="日期窗口起点。大表应带代码或日期窗口。两端都给出时跨度上限见说明书。"),
        end: str | None = Query(None, max_length=10,
                                description="日期窗口终点。大表应带代码或日期窗口。"),
        as_of: str | None = Query(None, max_length=10, description="只返回公告日不晚于该日的记录"),
        fields: str | None = Query(None, max_length=4000),
        cursor: str | None = Query(None, max_length=1800),
        limit: int = Query(100, ge=1, le=1000),
        file_format: str = Query("json", alias="format", pattern="^(json|csv)$"),
        policy=Depends(authenticated),
    ):
        _query_params(request, {"code", "start", "end", "as_of", "fields", "cursor", "limit", "format"})
        return request.app.state.query.rows(dataset_id, policy, code=code, start=start, end=end, as_of=as_of,
                                           fields=fields, cursor=cursor, limit=limit, file_format=file_format)

    @app.get("/v1/datasets/sina_flash_news/latest", summary="新浪财经 7×24 最新焦点快讯",
             response_model=LatestHeadlines,
             description="需有 sina_flash_news 读取权限。按发布时间倒序返回最新一页，最多 100 条。"
                         "每条包含编号、日期、发布时间、标题和原文链接。"
                         "服务端缓存 20 秒，每次调用均计入账号额度。")
    async def latest_headlines(request: Request, policy=Depends(authenticated)):
        _query_params(request, set())
        if "sina_flash_news" not in policy.scopes:
            raise PublicQueryError("dataset_forbidden", "此账号未获授权读取该数据集", 403)
        try:
            return await request.app.state.live_headlines.latest()
        except HeadlinesUnavailable:
            raise PublicQueryError("headlines_unavailable", "新浪焦点快讯暂时不可用，请稍后重试", 503) from None

    @app.get("/v1/realtime", summary="已开放的实时行情目录", tags=["实时行情"])
    def realtime_datasets(request: Request, policy=Depends(authenticated)):
        _query_params(request, set())
        allowed = request.app.state.realtime_datasets
        granted = [item for item in restricted_realtime_catalog() if item["id"] in policy.scopes]
        return {"datasets": [item for item in realtime_catalog() if item["id"] in allowed] + granted,
                "platform_refresh_seconds": PLATFORM_REFRESH_SECONDS}

    @app.get("/v1/realtime/{dataset_id}", summary="按代码批量获取最新行情", tags=["实时行情"],
             response_model=RealtimeResponse, response_model_exclude_unset=True,
             description="先看 /v1/realtime，按代码最多 20 个，必须读 stale。"
                         "默认读取互联网行情和本库平台快照。"
                         "未取得新行情时保留平台旧快照，过期状态见 stale。"
                         "只返回最新值和实际来源，部分缺失时列出相应代码。")
    def realtime_rows(dataset_id: str, request: Request,
                      codes: str = Query(..., min_length=1, max_length=720,
                                         description="逗号分隔的证券代码，最多 20 个，例如 600000.SH,000001.SZ"),
                      policy=Depends(authenticated)):
        _query_params(request, {"codes"})
        if dataset_id in RESTRICTED_REALTIME:
            if dataset_id not in policy.scopes:
                raise PublicQueryError("dataset_forbidden", "当前账号未获授权读取该实时数据集", 403)
        elif dataset_id not in request.app.state.realtime_datasets:
            raise HTTPException(404, "实时数据集不存在或未开放")
        try:
            parsed = parse_realtime_codes(codes)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        try:
            return request.app.state.realtime_query.quotes(
                dataset_id, parsed, allow_tushare=bool(getattr(policy, "tushare_realtime", False)))
        except RealtimeUnavailable as exc:
            raise PublicQueryError("realtime_unavailable", str(exc), 503) from None


def _new_app(origin, lifespan=None):
    app = FastAPI(title="金融数据库 API", version="1.0", docs_url=None, redoc_url=None, openapi_url=None,
                  description="只读数据接口。登录官网生成 API Key，通过 X-API-Key 请求头提交。",
                  servers=[{"url": origin.rstrip("/")}], lifespan=lifespan, redirect_slashes=False)
    _routes(app)
    return app


def personal_openapi(origin):
    schema = _new_app(origin).openapi()
    error = {"type": "object", "required": ["error_code", "message", "request_id"],
             "properties": {
                 "error_code": {"type": "string", "enum": list(STABLE_ERROR_CODES),
                                "description": "稳定错误码。HTTP 429 按码区分分钟限流、日额度、并发上限和限流表打满。"},
                 "message": {"type": "string"},
                 "request_id": {"type": "string"},
             }}
    for path, methods in schema["paths"].items():
        responses = methods["get"]["responses"]
        responses["200"]["headers"] = {
            "X-Request-ID": {"schema": {"type": "string"}, "description": "请求编号"},
        }
        if path.endswith("/rows"):
            responses["200"]["content"]["text/csv"] = {"schema": {"type": "string"}}
            responses["200"]["description"] = (
                "分页记录。大表须带 code 或 start/end 日期窗口，用 next_cursor 翻页；"
                "CSV 只下载当前页。名录、日历等小表可以不带窗口。"
            )
        for code, description in (
            (401, "API Key 缺失、无效或已撤销。error_code 为 invalid_api_key。"),
            (403, "账号未获授权读取该数据集。error_code 为 dataset_forbidden。目录不列出未授权表。"),
            (404, "数据集未登记或未开放。error_code 为 dataset_not_found 或 not_found。"),
            (409, "分页游标已失效。error_code 为 cursor_expired。"),
            (422, "查询参数无效。error_code 为 invalid_query 或 invalid_cursor。"),
            (429, "调用受限。error_code 为 rate_limited（分钟频率）、daily_quota_exceeded（日额度）、"
                  "concurrency_limited（并发上限）或 limiter_saturated（限流表打满）。"
                  "响应头带 Retry-After。旧调用方若写死 quota_exceeded，应把这四个码都视为 429 限流。"),
            (503, "服务暂不可用。error_code 可能为 query_timeout、query_busy、database_unavailable、"
                  "auth_unavailable、realtime_unavailable 或 headlines_unavailable。"),
        ):
            headers = {"X-Request-ID": {"schema": {"type": "string"}, "description": "请求编号"}}
            if code == 429:
                headers["Retry-After"] = {"schema": {"type": "integer"},
                                          "description": "建议等待的秒数。日额度等到北京时间次日 00:00。"}
            responses[str(code)] = {"description": description, "headers": headers,
                                    "content": {"application/json": {"schema": error}}}
    return schema


def create_public_api(*, origin, database_url, accounts_path, preview=False):
    authority = public_authority(origin, preview)
    requests_per_minute = parse_account_rate_limit(os.getenv("FINANCEDB_ACCOUNT_REQUESTS_PER_MINUTE"))
    unlimited_minute_users = {
        username
        for item in os.getenv("FINANCEDB_UNLIMITED_MINUTE_USERS", "").split(",")
        if (username := item.strip().lower())
    }
    realtime_datasets = frozenset(value.strip() for value in
                                  os.getenv("FINANCEDB_REALTIME_PUBLISHED_DATASETS", "").split(",") if value.strip())
    if not realtime_datasets <= REALTIME_DATASETS.keys():
        raise ValueError("FINANCEDB_REALTIME_PUBLISHED_DATASETS 包含未登记的实时数据集")
    realtime_database_url = os.getenv("FINANCEDB_REALTIME_DATABASE_URL", "").strip()
    tushare_token = os.getenv("TUSHARE_TOKEN", "").strip()
    inspect_key = parse_inspect_key(os.getenv(INSPECT_ENV))
    inspect_snapshot = configured_snapshot_path()

    @asynccontextmanager
    async def lifespan(app):
        with ExitStack() as resources:
            store = resources.enter_context(closing(Store(database_url, read_only=True)))
            store.validate_schema()
            cache_store = store
            if realtime_database_url and realtime_database_url != database_url:
                cache_store = resources.enter_context(closing(Store(realtime_database_url, read_only=True)))
            state_path = Path(accounts_path).expanduser().resolve()
            for data_store in (store, cache_store):
                if data_store.backend == "sqlite":
                    data_path = data_store.identity[1]
                    if state_path == data_path or (isinstance(data_path, Path) and state_path.exists() and data_path.exists()
                                                   and state_path.samefile(data_path)):
                        raise ValueError("账号库必须与业务库分开")
            app.state.accounts = Accounts(accounts_path)
            app.state.requests_per_minute = requests_per_minute
            app.state.unlimited_minute_users = unlimited_minute_users
            app.state.query = resources.enter_context(closing(PublicQuery(store, load_profiles(), token_bytes(32))))
            app.state.live_headlines = LiveHeadlines()
            app.state.realtime_datasets = realtime_datasets
            internet = tushare = None
            if realtime_datasets:
                internet = resources.enter_context(closing(InternetQuotes()))
                if tushare_token:
                    limiter = RateLimiter.from_environment()
                    limiter.endpoint_per_minute = min(limiter.endpoint_per_minute, DIRECT_REALTIME_REQUESTS_PER_MINUTE)
                    tushare = resources.enter_context(closing(TushareClient(tushare_token, attempts=1,
                                                                            timeout=2, workers=1, limiter=limiter)))
            us_quotes = resources.enter_context(closing(UsQuotes())) if tencent_enabled() else None
            app.state.realtime_query = RealtimeQuery(cache_store, internet, tushare, us_quotes)
            yield

    app = _new_app(origin, lifespan)

    def inspect_authorized(request: Request) -> bool:
        provided = request.headers.get(INSPECT_HEADER, "")
        return bool(
            inspect_key and provided and len(provided) == len(inspect_key)
            and hmac.compare_digest(provided, inspect_key)
        )

    @app.get("/inspect/logs", include_in_schema=False)
    def inspect_log_entries(request: Request):
        if not inspect_authorized(request):
            return JSONResponse(
                {"error_code": "invalid_inspect_key", "message": "巡检凭据无效",
                 "request_id": request.state.request_id},
                status_code=401,
            )
        names = [name for name, _ in request.query_params.multi_items()]
        if len(set(names)) != len(names) or set(names) - {"limit"}:
            raise HTTPException(422, "查询参数重复或未登记")
        raw_limit = request.query_params.get("limit")
        try:
            limit = LOG_LIMIT if raw_limit is None else int(raw_limit)
        except ValueError:
            raise HTTPException(422, "查询参数格式有误") from None
        if not 1 <= limit <= LOG_LIMIT:
            raise HTTPException(422, "查询参数格式有误")
        return read_inspect_logs(inspect_snapshot, limit=limit)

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
        return _problem(request, 429, "daily_quota_exceeded", str(exc), exc.retry_after)

    @app.exception_handler(PublicLimitError)
    async def limit_error(request, exc):
        return _problem(request, 429, exc.error_code, str(exc), exc.retry_after)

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
                 422: "invalid_query"}
        response = _problem(request, exc.status_code, codes.get(exc.status_code, "request_error"), str(exc.detail))
        if exc.headers:
            response.headers.update(exc.headers)
        return response

    return app
