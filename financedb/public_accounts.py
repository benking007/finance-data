"""Account and API key management on the public website."""

from collections import deque
import os
import sqlite3
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, ValidationError

from .accounts import (
    SESSION_SECONDS, AccountConflict, AccountForbidden, AccountNotFound, Accounts, InvalidCredentials,
    public_accounts_path,
)
from .public_transport import matches_public_origin, public_authority
from .public_license import REGISTER_CONSENT_ERROR
from .web import AUDIT, AccountInput, DailyLimitInput, STATIC, grantable_datasets, parse_trusted_proxies, resolve_client_ip


SESSION_COOKIE = "financedb_public_session"
ACCOUNT_PAGES = {"/login", "/register", "/account", "/admin/users"}


class DatasetGrantsInput(BaseModel):
    datasets: list[str] = Field(max_length=2000)


class TushareRealtimeInput(BaseModel):
    allowed: bool


class RegisterInput(AccountInput):
    accepted_license: bool = Field(default=False, strict=True)


async def _read_form(request, model, limit=4096):
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "请提交 JSON 数据")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, "请求内容过大")
        body.extend(chunk)
    try:
        return model.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "表单参数格式有误") from None


async def _credentials(request: Request) -> AccountInput:
    return await _read_form(request, AccountInput)


async def _register_form(request: Request) -> RegisterInput:
    return await _read_form(request, RegisterInput)


async def _quota(request: Request) -> DailyLimitInput:
    return await _read_form(request, DailyLimitInput)


async def _dataset_grants(request: Request) -> DatasetGrantsInput:
    return await _read_form(request, DatasetGrantsInput, limit=65536)


async def _tushare_realtime(request: Request) -> TushareRealtimeInput:
    return await _read_form(request, TushareRealtimeInput)


def mount_public_accounts(app, *, origin, docs_url, profiles, accounts_path=None, preview=False):
    authority = public_authority(origin, preview)
    scheme = urlsplit(origin).scheme
    browser_origin = f"{scheme}://{authority}"
    trusted_proxies = parse_trusted_proxies(os.getenv("FINANCEDB_TRUSTED_PROXIES"), default_loopback=True)
    accounts = Accounts(accounts_path or public_accounts_path())
    grant_catalog = grantable_datasets(profiles)
    grantable = {item["id"] for item in grant_catalog}
    cookie_options = {"path": "/", "httponly": True, "secure": scheme == "https", "samesite": "strict"}
    credential_attempts = {}
    guard = Lock()

    @app.middleware("http")
    async def account_transport(request, call_next):
        path = request.url.path
        if path not in ACCOUNT_PAGES and not path.startswith(("/auth/", "/account/")):
            return await call_next(request)
        if not matches_public_origin(request, origin, authority):
            response = JSONResponse({"detail": "请使用配置的官网地址"}, status_code=403)
        elif request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.headers.getlist("origin") != [browser_origin]:
            response = JSONResponse({"detail": "请从本站页面提交操作"}, status_code=403)
        else:
            response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'self'"
        )
        return response

    @app.exception_handler(sqlite3.Error)
    async def account_database_unavailable(request, error):
        return JSONResponse({"detail": "账户服务暂不可用，请稍后重试"}, status_code=503)

    def limit_credentials(request, username, *, registering):
        peer, unattributed = resolve_client_ip(request, trusted_proxies)
        username = username.strip().lower()
        ip_bucket = f"proxy-login:{peer}:{username}" if unattributed and not registering else f"ip:{peer}"
        limits = [("all", 120), (ip_bucket, 12)]
        if not registering:
            limits.append((f"user:{username}", 24))
        now = monotonic()
        with guard:
            if len(credential_attempts) >= 4096 - len(limits):
                for bucket, attempts in list(credential_attempts.items()):
                    if not attempts or now - attempts[-1] >= 60:
                        del credential_attempts[bucket]
            if len(credential_attempts) + sum(bucket not in credential_attempts for bucket, _ in limits) > 4096:
                raise HTTPException(429, "请求过多，请稍后重试", headers={"Retry-After": "60"})
            for bucket, limit in limits:
                attempts = credential_attempts.get(bucket)
                if attempts is None:
                    continue
                while attempts and now - attempts[0] >= 60:
                    attempts.popleft()
                if len(attempts) >= limit:
                    wait = max(1, int(61 - (now - attempts[0])))
                    raise HTTPException(429, "登录或注册尝试过多，请稍后重试", headers={"Retry-After": str(wait)})
            for bucket, _ in limits:
                credential_attempts.setdefault(bucket, deque()).append(now)

    def session_token(request):
        return request.cookies.get(SESSION_COOKIE, "")

    def require_user(request, *, admin=False):
        user = accounts.session_user(session_token(request))
        if user is None:
            raise HTTPException(401, "请先登录")
        if admin and not user["is_admin"]:
            raise HTTPException(403, "仅管理员可以访问")
        return user

    def issue_session(request, form, *, registering):
        limit_credentials(request, form.username, registering=registering)
        password = form.password.get_secret_value()
        try:
            if registering:
                user, token = accounts.register(form.username, password, first_is_admin=False)
            else:
                user, token = accounts.login(form.username, password)
        except AccountConflict as error:
            raise HTTPException(409, str(error)) from None
        except InvalidCredentials as error:
            raise HTTPException(401, str(error)) from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        accounts.logout(session_token(request))
        response = JSONResponse({"user": user})
        response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_SECONDS, **cookie_options)
        return response

    @app.get("/assets/app.css", include_in_schema=False)
    def base_styles():
        return FileResponse(STATIC / "app.css", media_type="text/css")

    @app.get("/assets/account.css", include_in_schema=False)
    def account_styles():
        return FileResponse(STATIC / "account.css", media_type="text/css")

    @app.get("/assets/account.js", include_in_schema=False)
    def account_script():
        return FileResponse(STATIC / "account.js", media_type="text/javascript")

    @app.get("/docs", include_in_schema=False)
    def docs_redirect():
        return RedirectResponse(docs_url + "/", status_code=303)

    @app.get("/login", include_in_schema=False)
    @app.get("/register", include_in_schema=False)
    def credentials_page():
        return FileResponse(STATIC / "account.html")

    @app.get("/account", include_in_schema=False)
    @app.get("/admin/users", include_in_schema=False)
    def account_page(request: Request):
        admin_page = request.url.path == "/admin/users"
        user = accounts.session_user(session_token(request))
        if user is None:
            return RedirectResponse("/login?next=users" if admin_page else "/login", status_code=303)
        if admin_page and not user["is_admin"]:
            raise HTTPException(403, "仅管理员可以访问")
        return FileResponse(STATIC / "account.html")

    @app.get("/auth/session", include_in_schema=False)
    def session(request: Request):
        return {"user": accounts.session_user(session_token(request)), "registration_enabled": True,
                "can_revoke_api_key": True, "operations": False, "dataset_grants": True,
                "license_required": True}

    @app.post("/auth/register", include_in_schema=False)
    def register(request: Request, form: RegisterInput = Depends(_register_form)):
        if form.accepted_license is not True:
            raise HTTPException(422, REGISTER_CONSENT_ERROR)
        return issue_session(request, form, registering=True)

    @app.post("/auth/login", include_in_schema=False)
    def login(request: Request, form: AccountInput = Depends(_credentials)):
        return issue_session(request, form, registering=False)

    @app.post("/auth/logout", status_code=204, include_in_schema=False)
    def logout(request: Request):
        accounts.logout(session_token(request))
        response = Response(status_code=204)
        response.delete_cookie(SESSION_COOKIE, **cookie_options)
        return response

    @app.post("/account/api-key", include_in_schema=False)
    def generate_key(request: Request):
        user = require_user(request)
        key, updated = accounts.generate_api_key(user["id"])
        return {"api_key": key, "user": updated}

    @app.delete("/account/api-key", include_in_schema=False)
    def revoke_key(request: Request):
        user = require_user(request)
        return {"user": accounts.revoke_api_key(user["id"])}

    @app.get("/auth/admin/users", include_in_schema=False)
    def list_users(request: Request):
        user = require_user(request, admin=True)
        counts = accounts.grant_counts(user["id"])
        return {"users": [{**item, "dataset_count": counts.get(item["id"], 0)} for item in accounts.list_users(user["id"])]}

    @app.patch("/auth/admin/users/{user_id}", include_in_schema=False)
    def set_user_limit(user_id: int, request: Request, form: DailyLimitInput = Depends(_quota)):
        user = require_user(request, admin=True)
        try:
            updated = accounts.set_daily_limit(user["id"], user_id, form.daily_limit)
        except AccountNotFound as error:
            raise HTTPException(404, str(error)) from None
        except AccountForbidden as error:
            raise HTTPException(403, str(error)) from None
        return {"user": updated}

    def grant_operation(method, *args):
        try:
            return method(*args)
        except AccountNotFound as error:
            raise HTTPException(404, str(error)) from None
        except AccountForbidden as error:
            raise HTTPException(403, str(error)) from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @app.get("/auth/admin/datasets", include_in_schema=False)
    def list_grantable_datasets(request: Request):
        require_user(request, admin=True)
        return {"datasets": grant_catalog}

    @app.get("/auth/admin/users/{user_id}/datasets", include_in_schema=False)
    def user_grants(user_id: int, request: Request):
        user = require_user(request, admin=True)
        username, datasets = grant_operation(accounts.user_dataset_grants, user["id"], user_id)
        return {"user_id": user_id, "username": username, "datasets": datasets}

    @app.put("/auth/admin/users/{user_id}/datasets", include_in_schema=False)
    def set_user_grants(user_id: int, request: Request, form: DatasetGrantsInput = Depends(_dataset_grants)):
        user = require_user(request, admin=True)
        unknown = set(form.datasets) - grantable
        if unknown:
            raise HTTPException(422, "包含未登记或不可对外读取的数据集：" + "、".join(sorted(unknown)[:5]))
        username, datasets = grant_operation(accounts.set_user_dataset_grants, user["id"], user_id, form.datasets)
        AUDIT.info("Public dataset grants admin=%s user=%s datasets=%d", user["username"], username, len(datasets))
        return {"user_id": user_id, "username": username, "datasets": datasets}

    @app.put("/auth/admin/users/{user_id}/tushare-realtime", include_in_schema=False)
    def set_user_tushare_realtime(user_id: int, request: Request, form: TushareRealtimeInput = Depends(_tushare_realtime)):
        user = require_user(request, admin=True)
        try:
            username, allowed = accounts.set_user_tushare_realtime(user["id"], user_id, form.allowed)
        except AccountNotFound as error:
            raise HTTPException(404, str(error)) from None
        except AccountForbidden as error:
            raise HTTPException(403, str(error)) from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        AUDIT.info("Public tushare realtime admin=%s user=%s allowed=%s", user["username"], username, allowed)
        return {"user_id": user_id, "username": username, "allowed": allowed}
