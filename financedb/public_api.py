"""Separate HTTPS data service for signed personal clients."""

from collections import Counter
from contextlib import asynccontextmanager, ExitStack
import ipaddress
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from .catalog import load_profiles
from .public_auth import PublicAuth, PublicAuthError, normalize_authority
from .public_query import PublicQuery, PublicQueryError, cursor_release
from .public_release import open_release


LOOPBACK = {"localhost", "127.0.0.1", "::1"}
SIGNING_HEADERS = [
    {"in": "header", "name": "Signature-Input", "required": True, "schema": {"type": "string"},
     "description": "按 RFC 9421 生成的签名参数，包含凭证 ID、时间窗及 nonce。"},
    {"in": "header", "name": "Signature", "required": True, "schema": {"type": "string"},
     "description": "由内部签发的 Ed25519 凭证在调用端计算。"},
]


def public_authority(origin, preview=False):
    try:
        value = urlsplit(origin)
        if (not value.hostname or value.username is not None or value.path not in ("", "/")
                or value.query or value.fragment):
            raise ValueError
        if value.scheme != "https" and not (preview and value.scheme == "http" and value.hostname in LOOPBACK):
            raise ValueError
        return normalize_authority(value.netloc, scheme=value.scheme)
    except (ValueError, TypeError):
        raise ValueError("请配置 HTTPS API 源地址，HTTP 只用于显式启用的环回预览") from None


def _problem(request, status, code, message, retry_after=None):
    headers = {"WWW-Authenticate": 'Signature realm="financedb"'} if status == 401 else {}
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
    guard = Lock()

    def authenticated(request: Request):
        headers = [request.headers.getlist(name) for name in ("signature-input", "signature")]
        if any(len(values) != 1 for values in headers):
            raise HTTPException(401, "请求需要有效签名")
        policy = request.app.state.auth.authenticate(
            request.method, request.app.state.authority, request.scope["raw_path"],
            request.scope["query_string"], headers[0][0], headers[1][0],
            scheme=request.scope["scheme"],
        )
        with guard:
            if active[policy.key_id] >= 8:
                raise PublicAuthError(429, "quota_exceeded", "此凭证的并发请求已达上限", retry_after=1)
            active[policy.key_id] += 1
        try:
            yield policy
        finally:
            with guard:
                active[policy.key_id] -= 1
                if not active[policy.key_id]:
                    del active[policy.key_id]

    def mark_release(request, query):
        request.state.release_id = query.release_id
        return query

    @app.get("/healthz", include_in_schema=False)
    def health():
        return {"status": "ok"}

    @app.get("/v1/datasets", summary="可读取的数据目录", openapi_extra={"parameters": SIGNING_HEADERS})
    def datasets(request: Request, policy=Depends(authenticated)):
        _query_params(request, set())
        return mark_release(request, request.app.state.current).datasets(policy)

    @app.get("/v1/datasets/{dataset_id}", summary="数据集定义和覆盖范围", openapi_extra={"parameters": SIGNING_HEADERS})
    def dataset(dataset_id: str, request: Request, policy=Depends(authenticated)):
        _query_params(request, set())
        return mark_release(request, request.app.state.current).dataset(dataset_id, policy)

    @app.get("/v1/datasets/{dataset_id}/rows", summary="筛选并分页读取业务记录", openapi_extra={"parameters": SIGNING_HEADERS})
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
        current = request.app.state.current
        query = current
        if cursor is not None:
            version = cursor_release(cursor, request.app.state.cursor_secret)
            query = request.app.state.releases.get(version, current)
        return mark_release(request, query).rows(dataset_id, policy, code=code, start=start, end=end,
                                                 fields=fields, cursor=cursor, limit=limit, file_format=file_format)


def _new_app(origin, lifespan=None):
    app = FastAPI(title="金融数据库个人 API", version="1.0", docs_url=None, redoc_url=None, openapi_url=None,
                  description="只读数据接口。使用内部签发凭证按 RFC 9421 计算逐请求签名。",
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
            "X-Data-Version": {"schema": {"type": "string"}, "description": "响应所用发布版本"},
            "X-Request-ID": {"schema": {"type": "string"}, "description": "请求编号"},
        }
        if path.endswith("/rows"):
            responses["200"]["content"]["text/csv"] = {"schema": {"type": "string"}}
        for code, description in ((401, "凭证缺失、无效或已过期"), (403, "操作未授权"),
                                  (404, "数据集未开放"), (409, "分页版本或游标已失效"),
                                  (422, "查询参数无效"), (429, "达到请求额度"), (503, "服务暂不可用")):
            responses[str(code)] = {"description": description, "content": {"application/json": {"schema": error}}}
    return schema


def create_public_api(*, origin, release_url, auth_path, source_url=None, previous_url=None, preview=False):
    authority = public_authority(origin, preview)
    scheme = urlsplit(origin).scheme
    http_preview = scheme == "http"

    @asynccontextmanager
    async def lifespan(app):
        with ExitStack() as cleanup:
            stores = []
            for url in (release_url, previous_url):
                if not url:
                    continue
                store, manifest = open_release(url, source_url)
                cleanup.callback(store.close)
                if store.backend == "sqlite":
                    state_path = Path(auth_path).resolve()
                    if state_path == store.identity[1] or state_path.exists() and state_path.samefile(store.identity[1]):
                        raise ValueError("鉴权状态库必须与发布库分开")
                stores.append((store, manifest))
            current_fields = stores[0][1]["fields"]
            profiles = load_profiles()
            auth = PublicAuth(auth_path)
            auth.initialize()
            secret = auth.cursor_secret()
            releases = {}
            for store, manifest in stores:
                release_id = manifest["release_id"]
                if release_id in releases:
                    raise ValueError("当前发布版本与上一版必须不同")
                fields = {dataset: [name for name in columns if name in current_fields.get(dataset, ())]
                          for dataset, columns in manifest["fields"].items() if dataset in current_fields}
                fields = {dataset: columns for dataset, columns in fields.items() if columns}
                query = PublicQuery(store, profiles, fields, release_id, secret,
                                    cache_bytes=(256 * 1024 * 1024) // len(stores), max_db_queries=8 // len(stores))
                cleanup.callback(query.close)
                releases[release_id] = query
            app.state.auth = auth
            app.state.authority = authority
            app.state.cursor_secret = secret
            app.state.releases = releases
            app.state.current = next(iter(releases.values()))
            yield

    if not release_url:
        raise ValueError("请指定独立发布库")
    app = _new_app(origin, lifespan)

    @app.middleware("http")
    async def protocol(request: Request, call_next):
        request.state.request_id = uuid4().hex
        hosts = request.headers.getlist("host")
        try:
            host_ok = len(hosts) == 1 and normalize_authority(hosts[0], scheme=scheme) == authority
            peer_local = http_preview and request.client is not None and ipaddress.ip_address(request.client.host).is_loopback
        except ValueError:
            host_ok, peer_local = False, False
        scope = request.scope
        if not host_ok or scope["scheme"] != scheme or (http_preview and not peer_local):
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
        if response.status_code < 400 and hasattr(request.state, "release_id"):
            response.headers["X-Data-Version"] = request.state.release_id
        return response

    @app.exception_handler(PublicAuthError)
    async def auth_error(request, exc):
        return _problem(request, exc.status, exc.code, str(exc), exc.retry_after)

    @app.exception_handler(PublicQueryError)
    async def query_error(request, exc):
        return _problem(request, exc.status, exc.error_code, str(exc))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return _problem(request, 422, "invalid_query", "查询参数格式有误")

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        codes = {401: "invalid_signature", 404: "not_found", 405: "method_not_allowed", 422: "invalid_query"}
        response = _problem(request, exc.status_code, codes.get(exc.status_code, "request_error"), str(exc.detail))
        if exc.headers:
            response.headers.update(exc.headers)
        return response

    return app
