"""Commands for the public site, account administration, and data API."""

import json
import os


PUBLIC_COMMANDS = {"serve-public", "public-admin"}
ROLE_PORTS = {"website": 8770, "docs": 8771, "api": 8772}


def add_public_commands(commands):
    serve = commands.add_parser("serve-public", help="Serve the independent website, documentation, or data API")
    serve.add_argument("role", choices=ROLE_PORTS)
    serve.add_argument("--port", type=int)
    serve.add_argument("--api-url", default=os.getenv("FINANCEDB_PUBLIC_API_URL"))
    serve.add_argument("--website-url", default=os.getenv("FINANCEDB_PUBLIC_WEBSITE_URL"))
    serve.add_argument("--docs-url", default=os.getenv("FINANCEDB_PUBLIC_DOCS_URL"))
    serve.add_argument("--preview", action="store_true", help="Allow HTTP requests from loopback for local preview")

    admin = commands.add_parser("public-admin", help="Grant account management to an existing public account")
    admin.add_argument("username")


def _serve(args):
    import uvicorn
    from .accounts import public_accounts_path
    from .public_api import create_public_api, personal_openapi
    from .public_transport import public_authority

    port = ROLE_PORTS[args.role] if args.port is None else args.port
    if not 1 <= port <= 65535:
        raise ValueError("端口必须在 1 到 65535 之间")

    def origin(role, value):
        if not value and args.preview:
            value = f"http://127.0.0.1:{port if args.role == role else ROLE_PORTS[role]}"
        if not value:
            raise ValueError(f"请设置 --{role}-url 对应的站点地址")
        public_authority(value, args.preview)
        return value.rstrip("/")

    api_url = origin("api", args.api_url)
    if args.role == "api":
        app = create_public_api(origin=api_url, database_url=args.database_url, accounts_path=public_accounts_path(),
                                preview=args.preview)
    else:
        from .public_site import create_public_site

        website_url = origin("website", args.website_url)
        docs_url = origin("docs", args.docs_url)
        if len({website_url, docs_url, api_url}) != 3:
            raise ValueError("官网、在线文档和数据 API 需要使用独立入口")
        app = create_public_site(args.role, website_url=website_url, docs_url=docs_url,
                                 api_url=api_url, openapi=personal_openapi(api_url),
                                 accounts_path=public_accounts_path(), preview=args.preview)
    uvicorn.run(app, host="127.0.0.1", port=port, workers=1, proxy_headers=True,
                forwarded_allow_ips="127.0.0.1,::1", access_log=False,
                limit_concurrency=128 if args.role in {"api", "website"} else None)
    return 0


def run_public_command(args):
    if args.command == "serve-public":
        return _serve(args)
    from .accounts import AccountNotFound, Accounts, public_accounts_path

    try:
        user = Accounts(public_accounts_path()).promote_user(args.username)
    except AccountNotFound:
        raise ValueError("请先在官网注册该账户") from None
    print(json.dumps({"username": user["username"], "is_admin": user["is_admin"]}, ensure_ascii=False))
    return 0
