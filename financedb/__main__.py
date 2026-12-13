"""Local service and database utilities for python -m financedb."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sys

from .public_cli import PUBLIC_COMMANDS, add_public_commands, run_public_command
from .storage import DEFAULT_DATABASE_URL, SCHEMA_VERSION, Store


WRITE_COMMANDS = {"init", "demo", "ingest", "import-tick", "import-fin-data-history", "migrate", "build-release"}


def refuse_workbench_database(database_url):
    from .targets import WorkbenchOnly, workbench_owner

    reason = workbench_owner(database_url)
    if reason:
        raise WorkbenchOnly(reason)


def main():
    parser = argparse.ArgumentParser(prog="financedb")
    parser.add_argument("--database-url", default=os.environ.get("FINANCEDB_DATABASE_URL", DEFAULT_DATABASE_URL))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Initialize or upgrade the configured business database")
    commands.add_parser("catalog", help="Print the official document snapshot")
    commands.add_parser("status", help="Print database coverage")
    commands.add_parser("demo", help="Load synthetic data into a separate SQLite database")
    runs = commands.add_parser("ingest", help="Run one authenticated ingestion job")
    runs.add_argument("mode", choices=["sample", "history", "incremental"])
    runs.add_argument("--dataset", action="append", dest="datasets")
    runs.add_argument("--start")
    runs.add_argument("--end")
    runs.add_argument("--code", action="append", dest="codes")
    runs.add_argument("--max-partitions", type=int)
    probe = commands.add_parser("probe-factor-cross-section", help="Fetch one upstream factor-day cross-section without writing data")
    probe.add_argument("--factor-name", required=True)
    probe.add_argument("--trade-date", required=True, help="Completed trading date in YYYYMMDD format")
    tick = commands.add_parser("import-tick", help="Import authorized futures Tick CSV files")
    tick.add_argument("files", nargs="+", type=Path)
    history = commands.add_parser(
        "import-fin-data-history",
        help="Copy one local fin-data SQLite export into empty business tables",
    )
    history.add_argument("--source", required=True, type=Path, help="SQLite file with the four fin-data tables")
    web = commands.add_parser("serve", help="Run the local dashboard and versioned API")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", default=8765, type=int)
    transfer = commands.add_parser("migrate", help="Copy and verify a business-table database into an empty target")
    transfer.add_argument("--target-url", default=os.getenv("FINANCEDB_TARGET_DATABASE_URL"))
    publish = commands.add_parser("build-release", help="Copy approved dataset fields into an empty release database")
    publish.add_argument("--target-url", default=os.getenv("FINANCEDB_PUBLISH_DATABASE_URL"))
    publish.add_argument("--fields", required=True, type=Path)
    add_public_commands(commands)
    args = parser.parse_args()

    try:
        if args.command in PUBLIC_COMMANDS:
            return run_public_command(args)
        if args.command in WRITE_COMMANDS:
            refuse_workbench_database(args.database_url)
            if getattr(args, "target_url", None):
                refuse_workbench_database(args.target_url)
        if args.command == "serve":
            import uvicorn
            from .web import create_app
            if os.getenv("FINANCEDB_WEB_MODE", "local") == "local" and args.host not in {"127.0.0.1", "::1", "localhost"}:
                parser.error("本地管理服务只绑定回环地址")
            uvicorn.run(create_app(args.database_url), host=args.host, port=args.port, workers=1)
            return 0
        if args.command == "catalog":
            from .catalog import catalog_snapshot
            result = catalog_snapshot()
        elif args.command == "probe-factor-cross-section":
            from .catalog import load_profiles
            from .ingest import IngestError, TushareClient, probe_factor_cross_section

            token = os.getenv("TUSHARE_TOKEN")
            if not token:
                parser.error("请通过安全环境变量设置 TUSHARE_TOKEN 后试取")
            try:
                with TushareClient(token, attempts=1, workers=1) as client:
                    result = probe_factor_cross_section(client, load_profiles()["factor_value"],
                                                        args.factor_name, args.trade_date)
            except IngestError as exc:
                raise ValueError(str(exc)) from exc
        elif args.command in {"migrate", "build-release"}:
            from .transfer import build_release, migrate
            if not args.target_url:
                parser.error("请使用目标数据库环境变量或 --target-url")
            if args.command == "migrate":
                result = migrate(args.database_url, args.target_url)
            else:
                allowed = json.loads(args.fields.read_text(encoding="utf-8"))
                result = build_release(args.database_url, args.target_url, allowed)
        else:
            result = database_command(args, parser)
        print(json.dumps(result, ensure_ascii=False, default=str, indent=2))
        if args.command == "probe-factor-cross-section" and result["capped"]:
            return 2
        if args.command in {"ingest", "import-tick"} and isinstance(result, dict):
            reports = result.get("datasets", {})
            outcomes = reports.values() if isinstance(reports, dict) else reports
            if any(item.get("status") not in {"complete", "done"} for item in outcomes):
                return 2
        return 0
    except KeyboardInterrupt:
        print("任务已中断。已完成分片可用于续跑。", file=sys.stderr)
        return 130
    except (RuntimeError, ValueError, OSError) as exc:
        message = str(exc)
        token = os.getenv("TUSHARE_TOKEN")
        if token:
            message = message.replace(token, "[已隐藏]")
        print(message, file=sys.stderr)
        return 1


def database_command(args, parser):
    if args.command == "status":
        from .targets import workbench_owner

        managed = workbench_owner(args.database_url) is not None
        store = Store(args.database_url, read_only=managed and args.database_url.startswith("sqlite"))
        try:
            if managed:
                store.validate_schema()
            else:
                store.initialize()
            return {"datasets": store.list_stats(), "recent_partitions": store.list_partitions()}
        finally:
            store.close()
    store = Store(args.database_url)
    try:
        store.initialize(upgrade=args.command == "init")
        if args.command == "init":
            return {"backend": store.backend, "schema_version": SCHEMA_VERSION}
        from .catalog import load_profiles
        profiles = load_profiles()
        if args.command == "demo":
            from .demo import seed_demo
            return seed_demo(store, profiles)
        if args.command == "import-tick":
            from .ingest import import_tick_csv
            return import_tick_csv(store, profiles["fut_tick"], args.files)
        if args.command == "import-fin-data-history":
            from .fin_data_import import import_fin_data_history
            return import_fin_data_history(store, args.source, profiles)
        from .ingest import (
            SHANGHAI, TushareClient, category_worker_count, fetch_worker_count, recent_history_range, run_ingestion,
        )
        from .catalog import needs_tushare as tushare_profile
        from .official_sources import RoutingClient
        from .ops import dataset_order, full_offline_member, runnable
        token = os.getenv("TUSHARE_TOKEN")
        available = [key for key, profile in profiles.items() if runnable(profile, args.mode)]
        defaults = [key for key in ("trade_cal", "stock_basic", "daily", "daily_basic", "adj_factor", "income") if key in available]
        if args.mode == "history":
            defaults = [key for key in available if full_offline_member(profiles[key])]
        selected = dataset_order(args.datasets or (defaults if args.mode in {"sample", "history"} else available))
        excluded = [key for key in selected if not profiles.get(key, {}).get("offline_enabled", True)]
        if excluded:
            parser.error(f"以下数据集已停止离线采集：{', '.join(excluded)}")
        if set(selected) - set(available):
            parser.error("存在尚未配置的自动采集数据集，请先查看 catalog")
        needs_tushare = any(tushare_profile(profiles[key]) for key in selected)
        if needs_tushare and not token:
            parser.error("请在本地安全环境变量或管理面板中设置 TUSHARE_TOKEN")
        date_options = {"start": args.start, "end": args.end}
        if args.mode == "history" and not (args.datasets or args.start or args.end or args.codes):
            today = datetime.now(SHANGHAI).date()
            start, end = recent_history_range(today)
            date_options.update(start=start, end=end, today=today, recent_history=True)
        tushare = TushareClient(token, workers=fetch_worker_count(args.mode)) if needs_tushare else None
        with RoutingClient(tushare) as client:
            return run_ingestion(store, profiles, selected, client=client, mode=args.mode,
                                 codes=args.codes, max_partitions=args.max_partitions,
                                 category_workers=category_worker_count(args.mode), **date_options)
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
