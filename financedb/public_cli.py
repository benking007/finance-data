"""Administrative and client commands for the personal API deployment."""

from contextlib import closing
import json
import os
from pathlib import Path
import sys


PUBLIC_COMMANDS = {"serve-public", "public-manifest", "api-key", "api-sign", "api-get"}
ROLE_PORTS = {"website": 8770, "docs": 8771, "api": 8772}


def add_public_commands(commands):
    serve = commands.add_parser("serve-public", help="Serve one independent website, documentation or signed data API")
    serve.add_argument("role", choices=ROLE_PORTS)
    serve.add_argument("--port", type=int)
    serve.add_argument("--api-url", default=os.getenv("FINANCEDB_PUBLIC_API_URL"))
    serve.add_argument("--website-url", default=os.getenv("FINANCEDB_PUBLIC_WEBSITE_URL"))
    serve.add_argument("--docs-url", default=os.getenv("FINANCEDB_PUBLIC_DOCS_URL"))
    serve.add_argument("--release-url", default=os.getenv("FINANCEDB_PUBLISH_DATABASE_URL"))
    serve.add_argument("--previous-release-url", default=os.getenv("FINANCEDB_PREVIOUS_RELEASE_URL"))
    serve.add_argument("--manifest", type=Path, default=os.getenv("FINANCEDB_PUBLIC_MANIFEST"))
    serve.add_argument("--preview", action="store_true", help="Allow HTTP requests from loopback for local preview")

    manifest = commands.add_parser("public-manifest", help="Export field metadata for the website and documentation")
    manifest.add_argument("--release-url", default=os.getenv("FINANCEDB_PUBLISH_DATABASE_URL"))

    keys = commands.add_parser("api-key", help="Manage signing credentials locally")
    actions = keys.add_subparsers(dest="key_action", required=True)
    issue = actions.add_parser("issue", help="Generate a private signing key into a new owner-only file")
    issue.add_argument("--output", type=Path, required=True)
    issue.add_argument("--scopes", type=Path, help="Optional JSON dataset-to-fields map, with null for all fields")
    issue.add_argument("--csv", action="store_true")
    issue.add_argument("--per-minute", type=int, default=60)
    issue.add_argument("--per-day", type=int, default=3000)
    issue.add_argument("--valid-days", type=int, default=90)
    actions.add_parser("list", help="List credential IDs, scopes and validity")
    revoke = actions.add_parser("revoke", help="Revoke a credential by ID")
    revoke.add_argument("key_id")
    for command, help_text in (("api-sign", "Calculate short-lived headers"), ("api-get", "Send a signed GET request")):
        client = commands.add_parser(command, help=help_text)
        client.add_argument("--key-file", type=Path, required=True)
        client.add_argument("url")


def _auth_path():
    return Path(os.getenv("FINANCEDB_PUBLIC_AUTH_DB", "data/personal-api-auth.sqlite3"))


def _serve(args):
    import uvicorn
    from .public_api import create_public_api, personal_openapi, public_authority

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
        app = create_public_api(origin=api_url, release_url=args.release_url, previous_url=args.previous_release_url,
                                auth_path=_auth_path(), source_url=args.database_url, preview=args.preview)
    else:
        from .public_release import public_manifest
        from .public_site import create_public_site

        website_url = origin("website", args.website_url)
        docs_url = origin("docs", args.docs_url)
        if len({website_url, docs_url, api_url}) != 3:
            raise ValueError("官网、在线文档和个人 API 需要使用独立入口")
        if not args.manifest:
            raise ValueError("请用 public-manifest 导出发布清单并指定 --manifest")
        manifest = public_manifest(json.loads(args.manifest.read_text(encoding="utf-8")))
        app = create_public_site(args.role, manifest=manifest, website_url=website_url, docs_url=docs_url,
                                 api_url=api_url, openapi=personal_openapi(api_url))
    uvicorn.run(app, host="127.0.0.1", port=port, workers=1, proxy_headers=True,
                forwarded_allow_ips="127.0.0.1,::1", access_log=False,
                limit_concurrency=128 if args.role == "api" else None)
    return 0


def run_public_command(args):
    if args.command == "serve-public":
        return _serve(args)
    if args.command == "public-manifest":
        from .public_release import read_release
        from .storage import Store

        if not args.release_url:
            raise ValueError("请指定 --release-url 对应的发布快照")
        with closing(Store(args.release_url, read_only=True)) as store:
            data = read_release(store)
    elif args.command == "api-key":
        from .public_auth import PublicAuth

        auth = PublicAuth(_auth_path())
        auth.initialize()
        if args.key_action == "issue":
            scopes = json.loads(args.scopes.read_text(encoding="utf-8")) if args.scopes else None
            if args.scopes and not isinstance(scopes, dict):
                raise ValueError("指定的权限文件必须为数据集和字段映射")
            if scopes:
                from .business_tables import business_tables

                for dataset, columns in scopes.items():
                    if (dataset not in business_tables or columns is not None and (not isinstance(columns, list)
                            or not all(isinstance(column, str) and column in business_tables[dataset].c for column in columns))):
                        raise ValueError("权限文件包含未登记的业务数据集或字段")
            data = auth.issue(args.output, scopes=scopes, csv=args.csv, per_minute=args.per_minute,
                              per_day=args.per_day, valid_days=args.valid_days)
        elif args.key_action == "list":
            data = auth.list_keys()
        else:
            data = auth.revoke(args.key_id)
    else:
        import httpx
        from .public_auth import sign_headers

        if args.command == "api-sign":
            data = sign_headers(args.key_file, args.url)
        else:
            with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
                request = client.build_request("GET", args.url)
                request.headers.update(sign_headers(args.key_file, str(request.url)))
                try:
                    response = client.send(request)
                except httpx.HTTPError:
                    raise RuntimeError("个人 API 请求失败，请检查服务地址和连接") from None
                if not response.is_success:
                    print(f"个人 API 返回 HTTP {response.status_code} · {response.headers.get('X-Request-ID', '无请求编号')}",
                          file=sys.stderr)
                    return 1
                sys.stdout.buffer.write(response.content)
                sys.stdout.buffer.write(b"\n")
                return 0
    print(json.dumps(data, ensure_ascii=False, default=str, indent=2))
    return 0
