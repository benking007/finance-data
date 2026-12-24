"""Commands for the public site, account administration, and data API."""

import json
import os


PUBLIC_COMMANDS = {"serve-public", "public-admin", "public-grant"}
ROLE_PORTS = {"website": 8770, "docs": 8771, "api": 8772, "dashboard": 8773, "agent": 8774}


def add_public_commands(commands):
    serve = commands.add_parser("serve-public", help="Serve the independent website, documentation, or data API")
    serve.add_argument("role", choices=ROLE_PORTS)
    serve.add_argument("--port", type=int)
    serve.add_argument("--api-url", default=os.getenv("FINANCEDB_PUBLIC_API_URL"))
    serve.add_argument("--website-url", default=os.getenv("FINANCEDB_PUBLIC_WEBSITE_URL"))
    serve.add_argument("--docs-url", default=os.getenv("FINANCEDB_PUBLIC_DOCS_URL"))
    serve.add_argument("--dashboard-url", default=os.getenv("FINANCEDB_PUBLIC_DASHBOARD_URL"))
    serve.add_argument("--preview", action="store_true", help="Allow HTTP requests from loopback for local preview")

    admin = commands.add_parser("public-admin", help="Grant account management to an existing public account")
    admin.add_argument("username")

    grant = commands.add_parser("public-grant", help="Grant or revoke public API datasets for public accounts")
    grant.add_argument("usernames", nargs="*", metavar="USERNAME")
    grant.add_argument("--all-users", action="store_true", help="Apply to every registered public account")
    grant.add_argument("--dataset", action="append", default=[], dest="datasets")
    grant.add_argument("--category", action="append", default=[], dest="categories")
    grant.add_argument("--all-datasets", action="store_true")
    grant.add_argument("--revoke", action="store_true")
    grant.add_argument("--list", action="store_true", help="Only print current grants")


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
    if args.role == "agent":
        from .agent_service import agent_settings, create_agent

        dashboard_url = origin("dashboard", args.dashboard_url)
        if dashboard_url == api_url:
            raise ValueError("行情看板和数据 API 需要使用独立入口")
        app = create_agent(origin=dashboard_url, api_url=api_url, preview=args.preview, **agent_settings())
    elif args.role == "dashboard":
        from .dashboard import create_dashboard, dashboard_settings

        dashboard_url = origin("dashboard", args.dashboard_url)
        if dashboard_url == api_url:
            raise ValueError("行情看板和数据 API 需要使用独立入口")
        app = create_dashboard(origin=dashboard_url, api_url=api_url, preview=args.preview,
                               **dashboard_settings(os.environ))
    elif args.role == "api":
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
                limit_concurrency=128 if args.role in {"api", "website", "dashboard", "agent"} else None)
    return 0


def _grant(args, accounts):
    from .accounts import AccountNotFound
    from .catalog import load_profiles
    from .web import grantable_datasets

    usernames = [item["username"] for item in accounts.grant_summaries()] if args.all_users else args.usernames
    if not usernames or args.all_users and args.usernames:
        raise ValueError("请列出用户名，或单独使用 --all-users")
    catalog = grantable_datasets(load_profiles())
    known = {item["id"] for item in catalog}
    categories = {item["category"] for item in catalog}
    if unknown := set(args.datasets) - known:
        raise ValueError("未登记或不可对外读取的数据集：" + "、".join(sorted(unknown)))
    if unknown := set(args.categories) - categories:
        raise ValueError("未知分类：" + "、".join(sorted(unknown)))
    # --all-datasets grants offline tables only; restricted realtime tables must be named.
    chosen = {item["id"] for item in catalog
              if (args.all_datasets and (args.revoke or not item.get("restricted")))
              or item["id"] in args.datasets or item["category"] in args.categories}
    try:
        if args.list:
            if chosen or args.revoke:
                raise ValueError("--list 不能与授权选项同时使用")
            result = {username: accounts.dataset_grants(username) for username in usernames}
        elif not chosen:
            raise ValueError("请用 --dataset、--category 或 --all-datasets 选择数据集")
        else:
            result = accounts.change_dataset_grants(usernames, chosen, revoke=args.revoke)
    except AccountNotFound:
        raise ValueError("请先在官网注册该账户") from None
    print(json.dumps({username: {"dataset_count": len(datasets), "datasets": datasets}
                      for username, datasets in result.items()}, ensure_ascii=False))
    return 0


def run_public_command(args):
    if args.command == "serve-public":
        return _serve(args)
    from .accounts import AccountNotFound, Accounts, public_accounts_path

    if args.command == "public-grant":
        return _grant(args, Accounts(public_accounts_path()))
    try:
        user = Accounts(public_accounts_path()).promote_user(args.username)
    except AccountNotFound:
        raise ValueError("请先在官网注册该账户") from None
    print(json.dumps({"username": user["username"], "is_admin": user["is_admin"]}, ensure_ascii=False))
    return 0
