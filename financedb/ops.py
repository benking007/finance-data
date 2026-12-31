"""Private job control, resumable job history, and incremental scheduling."""

from collections import defaultdict
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime, time as clock_time, timedelta, timezone
from hashlib import sha256
import logging
import os
import re
from threading import Condition, Event, Lock, RLock, Thread, local
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy.exc import SQLAlchemyError, TimeoutError as PoolTimeoutError

from . import inspect_logs, ops_alerts, ops_log, ops_settings, ops_status
from . import code_migrations, dashboard_check, dashboard_repair, date_recheck, date_reset
from .audit import AUDIT_ACTIVE, AUDIT_SCOPE, compare_category, repair_category
from .catalog import catalog_snapshot, load_profiles, retention_policy
from .catalog import needs_tushare as needs_tushare_profile
from .freshness import DEFAULT_SNAPSHOT_CUTOFF, inspect_freshness, snapshot_observations, tracks_snapshot
from .ingest import (
    SNAPSHOT_RELEASE_TIMES, SNAPSHOT_STRATEGIES, US_DAILY_IDS, US_DAILY_RELEASE_TIME, CollectionRangeError, IngestCancelled,
    RateLimiter, TushareClient, category_worker_count, fetch_worker_count, incremental_date_range,
    incremental_release_times, limit_history_days, profile_for_mode, recent_history_range, request_dependencies,
    run_ingestion, table_size, wide_table,
)
from .realtime import REALTIME_DATASETS, REALTIME_INTERVAL, RESTRICTED_REALTIME, initialize_realtime, realtime_request_settings, update_realtime
from .realtime_flow_health import FLOW_TABLES
from .realtime_flow_poll import FlowPoll
from .realtime_market_flow import update_market_flow
from .realtime_participation import Participation, participation_enabled
from .realtime_precious import precious_enabled, precious_open, update_precious
from .realtime_sector_flow import sector_flow_enabled, sector_flow_open, update_sector_flow
from .realtime_sina import global_quote_enabled, update_global_quote
from .realtime_tencent import global_index_open, tencent_enabled, update_global_index
from .realtime_tracker_curve import DATASET as TRACKER_CURVE, TrackerCurveSync, target_slots, tracker_enabled
from .realtime_sessions import active_cash_dataset, mainland_trading_day, realtime_schedule
from .schedule_policy import table_schedule_policy, table_schedule_target, table_target_key
from .schedule_state import DEFAULT_TABLE_PLAN, TABLE_SCHEDULE_OPERATION, inherit_table_plans, normalize_table_schedule
from .storage import measure_ops_reads, timestamp
from .targets import WORKBENCH_JOB, DatabaseTargets

LOCAL_ZONE = ZoneInfo("Asia/Shanghai")
ACTIVE = {"starting", "queued", "running", "stopping"}
COMPLETE_DATASET = {"complete", "done", "empty", "skipped"}
INACTIVE_MODES = {"derived", "account", "account_read", "account_write", "write", "private", "file", "file_delivery", "realtime", "live", "pending", "unsupported"}
PREFERRED_ORDER = ("trade_cal", "stock_basic", "stock_basic_history", "index_basic", "fund_basic", "fut_basic", "opt_basic", "hk_basic", "us_basic", "factor_list")
LOGGER = logging.getLogger(__name__)
DEFAULT_SCHEDULE = {
    "enabled": False, "time": "21:30", "last_started_at": None, "last_status": None,
    "last_message": None, "last_target": None, "enabled_since": None, "datasets": None,
}
CATEGORY_OPERATION = "category_incremental"
FULL_JOB_OPERATION = "latest_full_history"
INITIALIZED_CATEGORIES_OPERATION = "full_history_initialized_categories"
INITIALIZATION_BATCH = ("期权数据", "港股数据", "量化因子库", "债券专题", "宏观经济", "外汇数据", "现货数据")
BACKFILL_OPERATION = "latest_history_backfill"
DATA_AUDIT_OPERATION = "latest_data_audit"
CODE_MIGRATION_OPERATION = "latest_code_migrations"
CODE_MIGRATION = "code_migration"
MIGRATION_ACTIVE = {"starting", "running", "stopping"}
DATE_RESET = "date_reset"
DATE_RECHECK = "date_recheck"
HISTORY_BACKFILL = "backfill"
HISTORY_BACKFILL_GROUPS = {"computed"}
BACKFILL_CODE_LIMIT = 200
BACKFILL_CODE_PATTERN = re.compile(r"[0-9A-Z][0-9A-Z._-]{0,31}")
BACKFILL_CODE_SEPARATORS = re.compile(r"[\s,，、;；]+")
TABLE_REFRESH = "table_refresh"
FAST_INCREMENTAL = "incremental_fast"
SLOW_INCREMENTAL = "incremental"
US_CATEGORY = "美股数据"
US_DAILY = "美股日线"
US_FINANCIAL = "美股财报"
US_FINANCIAL_WEEKLY = "美股财报周度回查"
US_FINANCIAL_IDS = {"us_income", "us_balancesheet", "us_cashflow", "us_fina_indicator"}
US_PLAN_TIMES = {
    US_DAILY: US_DAILY_RELEASE_TIME.strftime("%H:%M"), US_FINANCIAL: "07:00", US_FINANCIAL_WEEKLY: "07:00",
}
TABLE_RETRY_DELAY = timedelta(minutes=30)
TABLE_RETRY_STATUSES = {"partial", "failed", "blocked"}
TABLE_RUN_STATES = {
    "success": COMPLETE_DATASET | {"initialized"},
    "partial": {"partial"},
    "failed": {"failed", "blocked", "unsupported"},
    "stopped": {"cancelled", "interrupted", "stopped"},
    "running": {"running", "stopping"},
    "queued": {"queued", "starting", "unstarted"},
}
TABLE_BATCH_LIMIT = 2000
REALTIME_CALENDAR_RETRY = 1800
FRESHNESS_LOG_INTERVAL = 1800
FRESHNESS_LOG_DELAY = 600
ALERT_CHECK_INTERVAL = 60
QUIET = {"ops_log": False}
DEPENDENCY_REUSE_SECONDS = 600
PERSIST_ATTEMPTS = 3
PERSIST_RETRY_SECONDS = 1.0
SYNC_WRITE_WAIT_SECONDS = 10
SCHEDULED_TRIGGERS = {"schedule", "category_schedule", "table_schedule"}
JOB_LEVELS = {"complete": "INFO", "partial": "WARN", "cancelled": "WARN", "interrupted": "WARN", "failed": "ERROR"}
DATASET_LEVELS = {"partial": "WARN", "blocked": "WARN", "failed": "ERROR", "cancelled": "WARN", "interrupted": "WARN"}
REALTIME_LEVELS = {"partial": "WARN", "failed": "ERROR", "unavailable": "WARN"}


def runnable(profile, mode=None):
    if profile.get("manual_backfill_only") and mode != "history":
        return False
    if not profile.get("offline_enabled", True) or (mode == "incremental" and profile.get("archived_source")):
        return False
    strategy = profile.get("request", {}).get("strategy")
    return bool(profile.get("api_name") and strategy in SNAPSHOT_STRATEGIES | {"date", "window", "code_window"}
                and profile.get("mode") not in INACTIVE_MODES)


def full_offline_member(profile):
    return runnable(profile, "history") and profile.get("full_offline_enabled", True)


def historical_table(profile):
    return (
        retention_policy(profile) == "history" and runnable(profile, "history") and bool(profile.get("date_field"))
        and profile["request"]["strategy"] not in SNAPSHOT_STRATEGIES
    )


def backfill_code_param(profile):
    """Return the request parameter a single-table backfill can narrow by code, or None."""
    request = profile.get("request", {})
    if not historical_table(profile) or not (request.get("code_param") or profile.get("code_field")):
        return None
    if request["strategy"] == "code_window":
        return request.get("code_param", "ts_code")
    return request.get("code_param")


def backfill_code_list_reason(profile):
    """Explain why a table cannot take a code list, or return None when it can."""
    if backfill_code_param(profile):
        return None
    if not historical_table(profile):
        return "该数据表不支持单表历史回刷"
    if not (profile.get("request", {}).get("code_param") or profile.get("code_field")):
        return "该表没有证券代码字段，不能指定代码"
    return "该接口按日期整批返回、不接受代码参数，不能只回刷部分代码"


def parse_backfill_codes(profile, values):
    """Normalize a code list for a single-table backfill; raise ValueError when it is not usable."""
    codes = []
    for value in values or ():
        codes.extend(part for part in BACKFILL_CODE_SEPARATORS.split(str(value)) if part)
    codes = list(dict.fromkeys(code.upper() for code in codes))
    if not codes:
        return []
    reason = backfill_code_list_reason(profile)
    if reason:
        raise ValueError(f"{reason}，请清空代码清单")
    if len(codes) > BACKFILL_CODE_LIMIT:
        raise ValueError(f"代码清单最多 {BACKFILL_CODE_LIMIT} 个，本次 {len(codes)} 个")
    invalid = [code for code in codes if not BACKFILL_CODE_PATTERN.fullmatch(code)]
    if invalid:
        raise ValueError(f"代码格式不正确：{'、'.join(invalid[:5])}（只能含字母、数字和 . _ -，例如 000300.SH）")
    request = profile["request"]
    fixed = request.get("fixed_codes") or request.get("code_source_filters", {}).get("ts_code")
    pattern = request.get("code_pattern")
    outside = [code for code in codes if (fixed and code not in fixed)
               or (pattern and re.fullmatch(pattern, code) is None)]
    if outside:
        raise ValueError(f"以下代码不在该表已配置的标的范围内：{'、'.join(outside[:5])}")
    return codes


def history_backfill_tree(profiles, inventory):
    def leaf(dataset_id):
        item = {"title": profiles[dataset_id]["title"], "dataset_id": dataset_id}
        # Local calculations and public series without collector dependencies
        # can run directly. Keep the credential guard for upstream directories.
        if not needs_tushare_profile(profiles[dataset_id]) and not any(
                request_dependencies(profiles[dataset_id]["request"])):
            item["needs_token"] = False
        if profiles[dataset_id].get("manual_backfill_only"):
            request = profiles[dataset_id]["request"]
            item["needs_token"] = needs_tushare_profile(profiles[dataset_id])
            item["tracker_range"] = {"after": request["backfill_after"], "codes": len(request["fixed_codes"])}
        param = backfill_code_param(profiles[dataset_id])
        item["code_list"] = {"param": param} if param else {"reason": backfill_code_list_reason(profiles[dataset_id])}
        return item

    leaves = {
        entry["doc_id"]: [leaf(dataset_id) for dataset_id in entry["profile_ids"] if historical_table(profiles[dataset_id])]
        for entry in inventory["entries"]
    }

    def available(nodes):
        for node in nodes:
            if "doc_id" in node:
                yield from leaves[node["doc_id"]]
            else:
                children = list(available(node["children"]))
                if children:
                    yield {"title": node["title"], "children": children}

    tree = list(available(inventory["tree"]))
    groups = {"official": [], "computed": [], "fund_module": []}
    for dataset_id in dataset_order(profiles):
        profile = profiles[dataset_id]
        provider = "fund_module" if profile.get("fund_module") else profile.get("provider")
        if provider in groups and historical_table(profile):
            groups[provider].append(leaf(dataset_id))
    for provider, group in groups.items():
        if group:
            node = {"title": profiles[group[0]["dataset_id"]]["category"], "children": group}
            if provider in HISTORY_BACKFILL_GROUPS:
                node["group"] = provider
            tree.append(node)
    return tree


def history_group_datasets(profiles, group):
    if group not in HISTORY_BACKFILL_GROUPS:
        return []
    return [dataset_id for dataset_id in dataset_order(profiles)
            if profiles[dataset_id].get("provider") == group and not profiles[dataset_id].get("fund_module")
            and historical_table(profiles[dataset_id])]


def dataset_order(dataset_ids):
    order = {dataset_id: i for i, dataset_id in enumerate(PREFERRED_ORDER)}
    return sorted(dataset_ids, key=lambda dataset_id: (order.get(dataset_id, len(order)), dataset_id))


def _date_input(value):
    if not value:
        return None
    try:
        if re.fullmatch(r"[0-9]{8}", value):
            return datetime.strptime(value, "%Y%m%d").date()
        return date.fromisoformat(value)
    except (ValueError, TypeError) as exc:
        raise ValueError("日期需使用 YYYY-MM-DD 格式") from exc


def _job_kind(mode):
    return "incremental" if mode == "incremental" else "offline"


def _worker_mode(mode):
    return "incremental" if mode == "incremental" else "history"


def table_run_state(status):
    """Bucket a table's latest run status for the workbench filter; unknown statuses count as failed."""
    if not status:
        return "never"
    return next((state for state, members in TABLE_RUN_STATES.items() if status in members), "failed")


def _category_lane(category):
    return FAST_INCREMENTAL if category in {US_DAILY, "量化因子库"} else SLOW_INCREMENTAL


def _category_targets(job):
    category = job.get("category")
    return job.get("scheduled_categories") or ({category: job.get("scheduled_target")} if category else {})


@dataclass
class _CollectionRun:
    job: dict
    datasets: dict
    stop: Event = field(default_factory=Event)
    worker: Thread | None = None
    # Collection settings fixed when the job is admitted; later edits apply to new jobs only.
    settings: dict | None = None


class JobManager:
    def __init__(self, database_url, *, client_factory=None, runner=None, realtime_enabled=None):
        self.profiles = load_profiles()
        self._table_sizes = {key: table_size(profile) for key, profile in self.profiles.items()}
        self._client_factory = client_factory if client_factory is not None else (
            lambda token: TushareClient(token, limiter=self._limiter)
        )
        realtime_settings = realtime_request_settings()
        self._realtime_budget = realtime_settings.pop("cycle_budget")
        self._realtime_client_factory = (lambda token, deadline: client_factory(token)) if client_factory else (
            lambda token, deadline: TushareClient(token, limiter=self._limiter, deadline=deadline, **realtime_settings)
        )
        if realtime_enabled is None:
            realtime_enabled = (client_factory is None and runner is None
                                and os.getenv("FINANCEDB_REALTIME_SYNC", "1").strip() != "0")
        self._realtime_enabled = realtime_enabled
        self._runner = runner or run_ingestion
        self._custom_runner = runner is not None
        self._lock = RLock()
        # Admission and per-table ownership share the manager lock so job state stays consistent.
        self._slots = Condition(self._lock)
        self._admitted = set()
        self._waiting = []
        self._dataset_owners = {}
        self._dataset_fresh = {}
        self._ops_lock = Lock()
        self._flush_lock = Lock()
        self._pending_ops = {}
        self._persist_failing = set()
        self._write_mode = local()
        self._wake = Event()
        self._shutdown = Event()
        self._realtime_wake = Event()
        self._realtime_generation = 0
        self._realtime_state = {"status": "waiting" if realtime_enabled else "disabled", "datasets": []}
        self._realtime_worker = None
        self._audit_stop = Event()
        self._audit_worker = None
        self.code_migrations = code_migrations.load_migrations()
        self._migration_stop = Event()
        self._migration_worker = None
        self._category_datasets = {category: [] for category in catalog_snapshot(self.profiles)["categories"]}
        for dataset_id in dataset_order(self.profiles):
            profile = self.profiles[dataset_id]
            if runnable(profile, "incremental"):
                self._category_datasets.setdefault(profile.get("category", "其他"), []).append(dataset_id)
        self._category_datasets = {category: datasets for category, datasets in self._category_datasets.items() if datasets}
        self._table_policies = {key: table_schedule_policy(profile)
                                for key, profile in self._incremental_profiles().items()}
        self._targets = DatabaseTargets(database_url)
        self.settings = self._targets.collection
        self._limiter = RateLimiter(self.settings.startup["tushare_requests_per_minute"])
        try:
            saved_token = self._targets.saved_token()
        except Exception:
            self._targets.close()
            raise
        self._token_saved = saved_token is not None
        self._token = os.environ.get("TUSHARE_TOKEN", "").strip() or saved_token or ""
        self.ops_log = ops_log.OpsLog.beside(self._targets.local.engine.url.database, target_provider=self.target_id)
        self.ops_log.add_secret(self._token)
        ops_log.install(self.ops_log)
        self.alerts = ops_alerts.OpsAlerts(self.ops_log)
        self._inspect_log_snapshot = inspect_logs.snapshot_path_for_log(self.ops_log.path)
        self.ops_log.subscribe(self._refresh_inspect_log_snapshot)
        self._refresh_inspect_log_snapshot()
        self._check_pool_capacity()
        self._stale_since = {}
        self._freshness_cache = None
        self._freshness_cached_at = None
        self._alerts_checked_at = 0.0
        self._freshness_logged_at = monotonic() - FRESHNESS_LOG_INTERVAL + FRESHNESS_LOG_DELAY
        try:
            self.__dict__.update(self._read_workspace(self._targets.store))
            self._recover_latest_run()
        except SQLAlchemyError as error:
            if self._targets.kind != "mysql":
                self._targets.close()
                self._close_log()
                raise
            self.ops_log.exception("target.unreachable", error, message="启动时无法读取 MySQL 目标库")
            self._targets.store.close()
            self._targets.store = None
            self._targets.status = "unavailable"
            self.__dict__.update(self._read_workspace(None))
        self._scheduler = Thread(target=self._watch_schedule, name="finance-incremental-scheduler", daemon=True)
        self._scheduler.start()
        if self._realtime_enabled:
            self._realtime_worker = Thread(target=self._watch_realtime, name="finance-realtime-scheduler", daemon=True)
            self._realtime_worker.start()

    @staticmethod
    def _read_workspace(store):
        schedule = DEFAULT_SCHEDULE.copy()
        category_plans = {"plans": None, "runs": {}}
        full_job = None
        backfill_job = None
        repair_job = None
        recent_job = None
        history = []
        audit = {}
        migrations = {}
        initialized = None
        table_schedule = None
        if store is not None:
            migrations = store.read_operation(CODE_MIGRATION_OPERATION, {}) or {}
            for item in migrations.values():
                # A migration does not survive a restart; its finished codes stay moved.
                run = item.get("run") or {}
                if run.get("status") in MIGRATION_ACTIVE:
                    run.update(status="interrupted", finished_at=timestamp(),
                               message="服务重启，迁移已中断。已迁完的代码保留，重新预览后可继续。")
            schedule = store.read_operation("schedule", schedule)
            category_plans = store.read_operation(CATEGORY_OPERATION, category_plans)
            full_job = store.read_operation(FULL_JOB_OPERATION)
            backfill_job = store.read_operation(BACKFILL_OPERATION)
            history = store.read_operation("job_history", history)
            repair_job = store.read_operation(dashboard_repair.OPERATION)
            recent_job = store.read_operation(dashboard_check.OPERATION)
            latest = next((item for item in history if item.get("lane") == dashboard_repair.LANE), None)
            # The history record is created before the worker starts and survives a crash
            # before the first checkpoint. The dedicated record survives history rotation.
            if latest and (not repair_job or latest["started_at"] > repair_job["started_at"]
                           or (latest["id"] == repair_job["id"] and latest["status"] not in ACTIVE)):
                repair_job = deepcopy(latest)
            audit = store.read_operation(DATA_AUDIT_OPERATION, {}) or {}
            initialized = store.read_operation(INITIALIZED_CATEGORIES_OPERATION)
            table_schedule = store.read_operation(TABLE_SCHEDULE_OPERATION)
        return {"store": store, "_runs": {}, "_status_cache": ops_status.StatusCache(),
                "_schedule": schedule, "_category_plans": category_plans, "_full_job": full_job, "_backfill_job": backfill_job,
                "_initialized_categories": initialized, "_dashboard_repair": repair_job, "_dashboard_check": recent_job,
                "_table_schedule": table_schedule,
                "_history": history, "_target_reachable": store is not None,
                "_data_audit": audit.get("report"), "_audit_plan": audit.get("plan", []),
                "_code_migrations": migrations}

    def query_store(self):
        with self._lock:
            if self.store is None:
                raise RuntimeError("请先连接并初始化目标数据库")
            return self.store

    @contextmanager
    def borrow_store(self):
        with self._lock:
            if self.store is None:
                raise RuntimeError("请先连接并初始化目标数据库")
            store = self.store._acquire_borrow()
        try:
            yield store
        finally:
            store._release_ref(suppress_errors=True)

    def _active_runs(self):
        return [run for run in self._runs.values() if run.job["status"] in ACTIVE]

    def _conflicting_run(self, lane, categories, datasets, *, independent=False):
        for run in self._active_runs():
            separate_tables = independent or bool(run.job.get("table_targets"))
            if (separate_tables and lane in {FAST_INCREMENTAL, SLOW_INCREMENTAL, TABLE_REFRESH}
                    and run.job["mode"] == "incremental"):
                if any(key in datasets and not entry["dependency"] for key, entry in run.datasets.items()):
                    return run
                if lane == SLOW_INCREMENTAL and run.job["lane"] == SLOW_INCREMENTAL:
                    continue
            if run.job["lane"] != lane:
                continue
            if lane == TABLE_REFRESH:
                if run.job["dataset_id"] in datasets:
                    return run
                continue
            if lane != SLOW_INCREMENTAL or any(
                not entry["dependency"] and (key in datasets or entry["category"] in categories)
                for key, entry in run.datasets.items()
            ):
                return run
        return None

    def target_state(self):
        with self._lock:
            state = self._targets.state()
            if state["status"] == "ready" and not self._target_reachable:
                state["status"] = "unavailable"
                state["error"] = "目标数据库连接中断，请检查连接并在目标数据库卡片重新连接。"
            return state

    def initialize_target(self, *, kind, mysql=None):
        retired_to_close = None
        with self._lock:
            if self._audit_active():
                raise RuntimeError("请先停止当前走查或补齐再切换数据库")
            if self._migration_active():
                raise RuntimeError("请先停止当前代码迁移再切换数据库")
            if self._active_runs() or self._dataset_owners:
                raise RuntimeError("请先停止当前采集任务再切换数据库")
            store = None
            previous = None
            try:
                store, settings, encrypted = self._targets.prepare(kind, mysql)
                if store is not self.store:
                    workspace = self._read_workspace(store)
                    previous = {name: getattr(self, name) for name in workspace}
                    self.__dict__.update(workspace)
                    self._recover_latest_run()
                retired = self._targets.activate(kind, store, settings, encrypted)
            except Exception as error:
                if previous is not None:
                    self.__dict__.update(previous)
                if store is not None and store is not self.store and store is not self._targets.local:
                    store.close()
                self.ops_log.exception("target.connect_failed", error, kind="target",
                                       message=f"目标数据库（{kind}）初始化或连接失败：{error}")
                if isinstance(error, (SQLAlchemyError, OSError)):
                    raise RuntimeError("无法完成目标数据库初始化或保存，请检查数据库连接和权限") from None
                raise
            self.ops_log.emit("target.switched" if previous is not None else "target.connected", "INFO",
                              message=f"已连接目标数据库（{kind}）", detail={"kind": kind})
            self._target_reachable = True
            self._status_cache = ops_status.StatusCache()
            self._freshness_cache = None
            self._freshness_cached_at = None
            self._wake.set()
            if previous is not None:
                self._reset_realtime()
            if retired is not None and retired is not store and retired is not self._targets.local:
                retired_to_close = retired
            state = self.target_state()
        if retired_to_close is not None:
            try:
                retired_to_close.close()
            except SQLAlchemyError:
                LOGGER.warning("Former collection database pool could not be closed")
        return state

    def close(self):
        with self._lock:
            self._shutdown.set()
            for run in self._active_runs():
                run.stop.set()
            self._audit_stop.set()
            self._migration_stop.set()
            self._wake.set()
            self._realtime_wake.set()
            workers = [run.worker for run in self._runs.values() if run.worker is not None]
            if self._audit_worker is not None:
                workers.append(self._audit_worker)
            if self._migration_worker is not None:
                workers.append(self._migration_worker)
            if self._realtime_worker is not None:
                workers.append(self._realtime_worker)
            refresh = self._status_cache.worker
        self._scheduler.join(timeout=2)
        if refresh is not None:
            refresh.join(timeout=2)
        for worker in workers:
            if worker.is_alive():
                worker.join(timeout=3)
        try:
            self._flush_operations(attempts=1)
        except Exception:
            LOGGER.warning("Pending workbench state could not be saved before shutdown", extra=QUIET)
        if not any(worker.is_alive() for worker in workers):
            self._targets.close()
        self._close_log()

    def _refresh_inspect_log_snapshot(self, _rows=None):
        path = getattr(self, "_inspect_log_snapshot", None)
        log = getattr(self, "ops_log", None)
        if path is None or log is None or getattr(log, "_closed", False):
            return
        try:
            events = log.query(limit=inspect_logs.LOG_LIMIT)["events"]
            if not inspect_logs.write_log_snapshot(path, events):
                LOGGER.warning("Inspect log snapshot could not be written", extra=QUIET)
        except Exception:
            if getattr(log, "_closed", False):
                return
            LOGGER.warning("Inspect log snapshot could not be written", extra=QUIET)

    def _close_log(self):
        try:
            self.ops_log.flush(timeout=1.0)
        except Exception:
            pass
        self._refresh_inspect_log_snapshot()
        ops_log.uninstall(self.ops_log)
        self.ops_log.close()

    def target_id(self):
        targets = self._targets
        settings = targets.settings
        if targets.kind == "mysql" and settings is not None:
            identity = f"mysql:{settings.host}:{settings.port}/{settings.database}/{settings.username}"
        else:
            identity = f"sqlite:{targets.local.engine.url.database}"
        return sha256(identity.encode("utf-8")).hexdigest()[:16]

    def _log_bind(self, **fields):
        return ops_log.bind(log=self.ops_log, **fields)

    def set_token(self, token, *, remember=False):
        token = token.strip()
        if not token or len(token) > 512 or any(ch.isspace() or not ch.isprintable() for ch in token):
            raise ValueError("请输入有效的 Tushare Token")
        with self._lock:
            if self._audit_active():
                raise RuntimeError("请先停止当前走查或补齐")
            if self._active_runs():
                raise RuntimeError("请先停止当前采集任务")
            self._remember_token(token if remember else None)
            token_changed = token != self._token
            self.ops_log.add_secret(token)
            self._token = token
            self._wake.set()
            if token_changed:
                self.ops_log.emit("token.changed", "INFO", kind="system", message="Tushare Token 已更换")
                self._reset_realtime()
        return {"has_token": True}

    def clear_token(self):
        with self._lock:
            if self._audit_active():
                raise RuntimeError("请先停止当前走查或补齐")
            if self._active_runs():
                raise RuntimeError("请先停止当前采集任务")
            self._remember_token(None)
            self._token = ""
            self.ops_log.emit("token.cleared", "INFO", kind="system", message="Tushare Token 已清除")
            self._reset_realtime()
        return {"has_token": False}

    def _remember_token(self, token):
        try:
            self._targets.save_token(token)
        except (OSError, SQLAlchemyError):
            raise RuntimeError("无法保存凭证，请检查本地配置库及文件权限") from None
        self._token_saved = token is not None

    def _selected(self, datasets, mode=None):
        available = {key for key, profile in self.profiles.items()
                     if runnable(profile, mode) and not profile.get("manual_backfill_only")}
        if datasets is None:
            defaults = available
            if mode == "sample":
                smoke = {"trade_cal", "stock_basic", "daily", "daily_basic", "adj_factor", "income", "index_daily",
                         "fund_nav", "hk_daily", "us_daily", "cn_cpi", "factor_value"}
                defaults = available & smoke or available
            result = defaults
        else:
            invalid = sorted(set(datasets) - available)
            if invalid:
                raise ValueError(f"以下数据集暂不可自动采集：{', '.join(invalid[:10])}")
            result = set(datasets)
        if not result:
            raise ValueError("请选择至少一个可采集的数据集")
        return dataset_order(result)

    def _full_history_categories(self):
        categories = defaultdict(list)
        for key, profile in self.profiles.items():
            if full_offline_member(profile):
                categories[profile.get("category", "其他")].append(key)
        return categories

    def _remember_initialized_categories(self, categories):
        previous = self._initialized_categories or {}
        updated = previous | {name: day for name, day in categories.items()
                              if name not in previous or (previous[name] is None and day is not None)}
        if updated != previous:
            self._write_op(INITIALIZED_CATEGORIES_OPERATION, updated)
            self._initialized_categories = updated

    def mark_initialized_categories(self, *, categories):
        with self._lock:
            self.query_store()
            if not categories or set(categories) - self._full_history_categories().keys():
                raise ValueError("请选择可全库离线的数据分类")
            previous = next((job for job in self._history if job.get("is_full")), self._full_job)
            day = self._initialization_day(previous) if previous else None
            self._remember_initialized_categories(dict.fromkeys(categories, day))

    def _table_refresh_eligible(self, profile):
        return (runnable(profile, "history") and runnable(profile, "incremental")
                and (tracks_snapshot(profile) or profile.get("category", "其他") in (self._initialized_categories or {})))

    def _snapshot_plans(self, profiles):
        tracked = {dataset_id for dataset_id, profile in profiles.items() if tracks_snapshot(profile)}
        if not tracked:
            return {}
        scheduled = {}
        if self._table_schedule is not None:
            for dataset_id in tracked:
                plan = self._table_schedule_config(dataset_id)
                if plan["enabled"]:
                    scheduled[dataset_id] = clock_time.fromisoformat(plan["time"])
        else:
            for category, plan in self._plans_for_display().items():
                if not plan["enabled"] or category == US_FINANCIAL_WEEKLY:
                    continue
                scope = self._category_scope(category, plan)
                included = tracked.intersection(self._with_dependencies(scope))
                if included:
                    cutoff = clock_time.fromisoformat(self._release_aligned_plan(plan, scope)["time"])
                    for dataset_id in included:
                        scheduled[dataset_id] = min(scheduled.get(dataset_id, cutoff), cutoff)
        snapshots = {}
        for dataset_id in tracked:
            category = profiles[dataset_id]["category"]
            initialized_on = _date_input((self._initialized_categories or {}).get(category))
            snapshots[dataset_id] = scheduled.get(dataset_id, DEFAULT_SNAPSHOT_CUTOFF), initialized_on
        return snapshots

    def freshness_report(self):
        with self.borrow_store() as store:
            with self._lock:
                if self.store is not store:
                    raise RuntimeError("目标数据库已切换，请重新检测")
                profiles = {key: profile for key, profile in self.profiles.items()
                            if self._table_refresh_eligible(profile)}
                snapshot_plans = self._snapshot_plans(profiles)
            report = inspect_freshness(store, profiles, datetime.now(LOCAL_ZONE), snapshot_plans=snapshot_plans)
        with self._lock:
            self._freshness_cache = deepcopy(report)
            self._freshness_cached_at = monotonic()
        try:
            self._log_freshness(report)
        except Exception as exc:
            self.ops_log.exception("freshness.log_failed", exc, level="WARN", kind="freshness")
        return report

    def cached_freshness(self):
        """Return the last freshness report without inspecting tables or writing logs."""
        with self._lock:
            report = deepcopy(self._freshness_cache) if self._freshness_cache is not None else None
            cached_at = self._freshness_cached_at
        age = None if cached_at is None else monotonic() - cached_at
        return {"report": report, "checked_at": None if report is None else report.get("checked_at"),
                "age_seconds": age}

    def stale_since(self):
        with self._lock:
            return dict(self._stale_since.get(self.target_id(), {}))

    def inspect_runtime(self):
        """Memory-only job snapshot for the inspect summary. Does not read business rows."""
        with self._lock:
            active = []
            for run in self._runs.values():
                job = run.job
                if job.get("status") not in ACTIVE:
                    continue
                visible = [item for item in run.datasets.values() if not item.get("dependency")]
                active.append({
                    "id": job.get("id"),
                    "lane": job.get("lane"),
                    "status": job.get("status"),
                    "dataset_count": len(visible),
                })
            slots = {"limit": self._job_limit, "running": len(self._admitted), "queued": len(self._waiting)}
            runs = deepcopy((self._table_schedule or {}).get("runs") or {})
        with self._ops_lock:
            pending = sorted(self._pending_ops)
        return {"active_jobs": active, "job_slots": slots, "pending_writes": pending, "table_runs": runs}

    def start_table_refresh(self, *, dataset_id):
        with self._lock:
            store = self.query_store()
            profile = self.profiles.get(dataset_id, {})
            if not self._table_refresh_eligible(profile):
                raise ValueError("仅支持刷新可增量采集的当前名录、名单或已初始化的历史表")
            now = datetime.now(LOCAL_ZONE)
            profiles = {dataset_id: profile}
            report = inspect_freshness(store, profiles, now, snapshot_plans=self._snapshot_plans(profiles))
            if not report["stale_tables"]:
                raise RuntimeError("该表暂无已确认的待刷新数据，请重新检测")
            stale = report["stale_tables"][0]
            first = last = None
            if stale.get("basis") != "snapshot":
                latest, expected = _date_input(stale["max_date"]), _date_input(stale["expected_date"])
                try:
                    first, last = incremental_date_range(profile, now, start_after=latest, end=expected)
                except CollectionRangeError as exc:
                    raise ValueError(str(exc)) from None
            datasets = self._with_dependencies([dataset_id])
            return self._launch("incremental", datasets, first, last, "table_refresh",
                                display_scope=[dataset_id], lane=TABLE_REFRESH)

    def start_job(self, *, mode, datasets=None, start=None, end=None):
        if mode not in {"sample", "history", "incremental"}:
            raise ValueError("未知采集模式")
        first, last = _date_input(start), _date_input(end)
        if first and last and first > last:
            raise ValueError("开始日期必须早于或等于结束日期")
        with self._lock:
            selected = self._selected(datasets, mode)
            if mode == "history" and datasets is None:
                selected = [key for key in selected if full_offline_member(self.profiles[key])]
            if mode == "history" and datasets is not None and (first or last):
                current = [key for key in selected if tracks_snapshot(self.profiles[key])]
                if current:
                    raise ValueError(f"请在数据完整性检测中同步以下当前名录或名单：{', '.join(current)}")
            is_full = mode == "history" and datasets is None and first is None and last is None
            initialized = {}
            if is_full:
                saved = self._initialized_categories or {}
                initialized = {key: saved[category] for category, members in self._full_history_categories().items()
                               if category in saved for key in members}
                offline = self._runs.get("offline")
                previous = offline.job if offline and offline.job.get("is_full") else self._full_job
                if (previous and previous.get("recent_history")
                        and previous["status"] in {"cancelled", "interrupted", "partial"}):
                    first, last = _date_input(previous["start"]), _date_input(previous["end"])
                else:
                    first, last = recent_history_range(datetime.now(LOCAL_ZONE).date())
            return self._launch(mode, selected, first, last, "manual", is_full=is_full,
                                initialized_datasets=initialized)

    def start_history_backfill(self, *, dataset_id=None, group=None, start, end, codes=None):
        if group is not None:
            if dataset_id is not None:
                raise ValueError("请只选择一张数据表或一个分组")
            if any(str(value).strip() for value in codes or ()):
                raise ValueError("整组回刷不能指定代码清单，请单选一张数据表")
            return self._start_group_backfill(group, start, end)
        profile = self.profiles.get(dataset_id, {})
        if not historical_table(profile):
            raise ValueError("该数据表不支持按日期回刷历史")
        codes = parse_backfill_codes(profile, codes)
        first, last = _date_input(start), _date_input(end)
        if first is None or last is None:
            raise ValueError("请选择开始日期和结束日期")
        if first > last:
            raise ValueError("开始日期必须早于或等于结束日期")
        now = datetime.now(LOCAL_ZONE)
        today = now.date()
        if last > today:
            raise ValueError("结束日期不能晚于今天")
        if profile.get("manual_backfill_only"):
            after = profile["request"]["backfill_after"]
            if first.weekday() >= 5 and (last - first).days < 7 - first.weekday():
                raise ValueError("所选日期均为周末，请选择含交易日的区间")
            if last == today and now.time() < clock_time.fromisoformat(after):
                raise ValueError(f"当日曲线尚未收齐，请在北京时间 {after} 后回刷")
        try:
            first, last = limit_history_days(profile, today, first, last)
        except CollectionRangeError as exc:
            raise ValueError(str(exc)) from None
        with self._lock:
            datasets = self._with_dependencies([dataset_id], "history")
            return self._launch("history", datasets, first, last, "history_backfill",
                                display_scope=[dataset_id], lane=HISTORY_BACKFILL, codes=codes)

    def _assert_dashboard_idle(self):
        self.query_store()
        if any(run.job["lane"] in (dashboard_repair.LANE, dashboard_check.LANE) for run in self._active_runs()):
            raise RuntimeError("已有数据检测或修复任务，请查看当前进度")

    def start_dashboard_check(self, *, check_id=None):
        with self._lock:
            self._assert_dashboard_idle()
            if check_id is None:
                end = datetime.now(LOCAL_ZONE).date() - timedelta(days=1)
                return self._launch("history", [], end - timedelta(days=29), end, dashboard_check.LANE,
                                    lane=dashboard_check.LANE, recent=dashboard_check.initial())
            report = dashboard_check.view(self._dashboard_check)
            if not report["can_fix"] or report["check_id"] != check_id:
                raise RuntimeError("本次检测已失效或没有可修复的缺口，请重新检测")
            visible = dashboard_check.targets(report["gaps"])
            return self._launch("history", self._with_dependencies(visible, "incremental"),
                                _date_input(report["start"]), _date_input(report["end"]), dashboard_check.FIX,
                                lane=dashboard_check.LANE, display_scope=visible, recent=dashboard_check.initial(True))

    def start_dashboard_repair(self):
        with self._lock:
            self._assert_dashboard_idle()
            previous = self._dashboard_repair
            if previous and previous["status"] == "complete":
                raise RuntimeError("当前数据库已完成本次行情看板修复")
            last = _date_input(previous["end"]) if previous else datetime.now(LOCAL_ZONE).date() - timedelta(days=1)
            steps = dashboard_repair.plan(last)
            first = next(step.start for step in steps if step.dataset == "index_daily")
            visible = [step.dataset for step in steps]
            return self._launch("history", self._with_dependencies(visible, "history"), first, last,
                                dashboard_repair.LANE, lane=dashboard_repair.LANE, display_scope=visible,
                                repair=dashboard_repair.initial(steps, previous))

    def _start_group_backfill(self, group, start, end):
        members = history_group_datasets(self.profiles, group)
        if not members:
            raise ValueError("该分组不支持整组回刷历史")
        first, last = _date_input(start), _date_input(end)
        if first is None or last is None:
            raise ValueError("请选择开始日期和结束日期")
        if first > last:
            raise ValueError("开始日期必须早于或等于结束日期")
        if last > datetime.now(LOCAL_ZONE).date():
            raise ValueError("结束日期不能晚于今天")
        selected = [dataset_id for dataset_id in members
                    if _date_input(self.profiles[dataset_id].get("history_start")) is None
                    or _date_input(self.profiles[dataset_id]["history_start"]) <= last]
        if not selected:
            raise ValueError("指定范围早于该分组所有表的历史起点")
        with self._lock:
            datasets = self._with_dependencies(selected, "history")
            return self._launch("history", datasets, first, last, "history_backfill",
                                display_scope=selected, lane=HISTORY_BACKFILL, backfill_group=group)

    def start_category_job(self, *, category):
        with self._lock:
            if category == US_CATEGORY and US_DAILY in self._schedule_datasets():
                category = US_DAILY
            scope = self._category_scope(category)
            if not scope:
                raise ValueError("该分类计划中的数据集已变更，请重新保存计划")
            return self._launch_categories({category: scope}, "category_manual")

    def _with_dependencies(self, visible, mode="incremental"):
        datasets = list(visible)
        included = set(datasets)
        for dataset_id in datasets:
            request = profile_for_mode(self.profiles[dataset_id], mode)["request"]
            for dependency in request_dependencies(request):
                profile = self.profiles.get(dependency, {})
                if dependency not in included and runnable(profile, mode):
                    included.add(dependency)
                    datasets.append(dependency)
        return dataset_order(datasets)

    def _launch_categories(self, scopes, trigger, *, scheduled_categories=None):
        groups = {dataset_id: name for name, scope in scopes.items() for dataset_id in scope}
        visible = list(groups)
        category = next(iter(scopes)) if len(scopes) == 1 else None
        scheduled_target = scheduled_categories.get(category) if scheduled_categories and category else None
        first = last = None
        if category == US_FINANCIAL_WEEKLY:
            today = _date_input(scheduled_target) or datetime.now(LOCAL_ZONE).date()
            first, last = today - timedelta(days=430), today - timedelta(days=1)
        return self._launch("incremental", self._with_dependencies(visible), first, last, trigger,
                            category=category, scheduled_target=scheduled_target,
                            scheduled_categories=scheduled_categories, display_scope=visible, display_groups=groups,
                            lane=_category_lane(next(iter(scopes))))

    def _launch(self, mode, datasets, first, last, trigger, *, category=None, scheduled_target=None,
                scheduled_categories=None, is_full=False, display_scope=None,
                initialized_datasets=None, display_groups=None, lane=None, table_targets=None, snapshot_times=None,
                backfill_group=None, codes=None, repair=None, recent=None):
        self.query_store()
        initialized_datasets = initialized_datasets or {}
        work = [key for key in datasets if key not in initialized_datasets]
        if self._shutdown.is_set():
            raise RuntimeError("采集服务正在关闭")
        if TRACKER_CURVE in work and first != last and not self._token:
            raise ValueError("区间回刷需要 Tushare Token 和 ETF 历史分钟权限。也可单选一天用腾讯近期分时回刷。")
        needs_tushare = any(needs_tushare_profile(self.profiles[key]) for key in work)
        if work and needs_tushare and not self._token:
            raise ValueError("请先设置 Tushare Token")
        if self._repair_active():
            raise RuntimeError("当前数据补齐结束后可启动采集")
        kind = lane or _job_kind(mode)
        visible = set(datasets if display_scope is None else display_scope)
        groups = display_groups or {}
        entries = {key: {"dataset_id": key, "category": groups.get(key, self.profiles[key].get("category", "其他")),
                         "dependency": key not in visible,
                         "status": "initialized" if key in initialized_datasets else "queued",
                         "planned": 0 if key in initialized_datasets else None, "completed": 0,
                         "skipped": 0, "failed": 0, "rows": 0, "started_at": None, "last_progress_at": None}
                   for key in datasets}
        categories = {entries[key]["category"] for key in visible}
        if self._conflicting_run(kind, categories, visible, independent=bool(table_targets)):
            if table_targets:
                raise RuntimeError("已有相同数据表或通道的增量任务正在运行")
            if kind == TABLE_REFRESH:
                raise RuntimeError("该表已有刷新任务正在运行")
            if kind == SLOW_INCREMENTAL:
                raise RuntimeError("已有相同分类或数据集的慢速增量任务正在运行")
            label = {FAST_INCREMENTAL: "快速增量采集", HISTORY_BACKFILL: "单表历史回刷"}.get(kind, "离线采集")
            raise RuntimeError(f"已有{label}任务正在运行")
        job = {"id": uuid4().hex, "mode": mode, "status": "starting", "trigger": trigger,
               "lane": kind,
               "started_at": timestamp(), "finished_at": None, "message": None,
               "current_dataset": None, "datasets_total": len(visible), "start": first.isoformat() if first else None,
               "end": last.isoformat() if last else None, "category": category,
               "scheduled_target": scheduled_target, "scheduled_categories": scheduled_categories or {}, "is_full": is_full}
        if is_full:
            job["recent_history"] = True
        if repair is not None:
            job["repair"] = repair
            for key in repair["done"]:
                entries[key].update(status="skipped", planned=0)
        if recent is not None:
            job["recent"] = recent
        if table_targets:
            job["table_targets"] = table_targets
            if len(table_targets) == 1:
                dataset_id = next(iter(table_targets))
                job.update(dataset_id=dataset_id, title=self.profiles[dataset_id].get("title", dataset_id))
        if snapshot_times:
            job["snapshot_times"] = snapshot_times
        if backfill_group:
            job.update(group=backfill_group, title=self.profiles[next(iter(visible))].get("category", backfill_group),
                       group_datasets=dataset_order(visible))
        elif kind in {HISTORY_BACKFILL, TABLE_REFRESH}:
            job["dataset_id"], = visible
        if codes:
            job["codes"] = list(codes)
        if kind == TABLE_REFRESH:
            profile = self.profiles[job["dataset_id"]]
            job["title"] = profile.get("title", job["dataset_id"])
            job["retention"] = retention_policy(profile)
        history = [job.copy(), *self._history]
        # A long offline run may still be active after many incremental runs.
        if len(history) > 60:
            oldest_finished = next((i for i in range(len(history) - 1, 0, -1)
                                    if history[i]["status"] not in ACTIVE), None)
            if oldest_finished is not None:
                history.pop(oldest_finished)
        self._write_op("job_history", history)
        run = _CollectionRun(job, entries)
        if kind == SLOW_INCREMENTAL:
            for key, prior in list(self._runs.items()):
                if prior.job["lane"] == kind and prior.job["status"] not in ACTIVE:
                    del self._runs[key]
        key = kind
        if kind == SLOW_INCREMENTAL:
            key = job["id"]
        elif kind == TABLE_REFRESH:
            key = (kind, job["dataset_id"])
        self._runs.pop(key, None)
        self._runs[key] = run
        self._history = history
        self._waiting.append(job["id"])
        if len(self._waiting) + len(self._admitted) > self._job_limit:
            self._mark_queued(job)
        run.worker = Thread(target=self._run, args=(run, work, first, last, self._token, initialized_datasets),
                            name=f"finance-ingestion-{kind}", daemon=True)
        log_fields = self._job_log_fields(job)
        if trigger in SCHEDULED_TRIGGERS:
            self.ops_log.emit("schedule.triggered", "INFO", **log_fields,
                              message=f"定时计划已触发：{self._job_label(job)}",
                              detail={"scheduled_target": scheduled_target, "scheduled_categories": scheduled_categories,
                                      "table_targets": table_targets})
        self.ops_log.emit("job.started", "INFO", **log_fields, message=f"任务已启动：{self._job_label(job)}",
                          detail={"start": job["start"], "end": job["end"], "datasets": dataset_order(visible)[:200],
                                  "dependencies": [key for key in datasets if key not in visible][:50],
                                  **({"codes": job["codes"]} if codes else {})})
        try:
            run.worker.start()
        except RuntimeError as error:
            self._waiting.remove(job["id"])
            job.update(status="failed", finished_at=timestamp(), message="无法启动采集进程。")
            self.ops_log.exception("job.crashed", error, **log_fields, message="无法启动采集线程")
            self._history[0] = job.copy()
            self._write_op("job_history", self._history)
            if kind == TABLE_REFRESH:
                self._runs.pop(key)
            raise
        return deepcopy(job)

    @staticmethod
    def _job_log_fields(job):
        return {"kind": "job", "run_id": job.get("id"), "trigger": job.get("trigger"), "lane": job.get("lane"),
                "mode": job.get("mode"), "category": job.get("category"), "dataset_id": job.get("dataset_id")}

    def _log_job_finished(self, state):
        status = state["status"]
        problems = [{key: entry.get(key) for key in ("dataset_id", "status", "planned", "completed", "skipped",
                                                     "failed", "rows", "message")}
                    for entry in state["datasets"] if entry["status"] not in COMPLETE_DATASET | {"initialized"}]
        categories = [{key: group.get(key) for key in ("name", "status", "datasets_total", "datasets_finished",
                                                       "partitions_done", "partitions_failed", "rows")}
                      for group in state["categories"]]
        try:
            started = datetime.fromisoformat(state["started_at"].replace("Z", "+00:00"))
            finished = datetime.fromisoformat(state["finished_at"].replace("Z", "+00:00"))
            duration = int((finished - started).total_seconds() * 1000)
        except (AttributeError, TypeError, ValueError):
            duration = None
        self.ops_log.emit(
            "job.finished", JOB_LEVELS.get(status, "INFO"), **self._job_log_fields(state), status=status,
            rows_written=sum(entry.get("rows") or 0 for entry in state["datasets"]), duration_ms=duration,
            message=f"{self._job_label(state)}：{state.get('message') or status}",
            detail={"start": state.get("start"), "end": state.get("end"), "datasets_total": len(state["datasets"]),
                    "categories": categories[:40], "problem_datasets": problems[:40]},
        )

    def _log_progress(self, run, progress, entry):
        kind = progress.get("event")
        fields = self._job_log_fields(run.job) | {
            "kind": "dataset", "dataset_id": entry["dataset_id"], "category": entry["category"]}
        if kind == "dataset_started":
            self.ops_log.emit("dataset.started", "INFO", **fields, phase="plan",
                              message=f"开始采集 {entry['dataset_id']}" + ("（依赖表）" if entry["dependency"] else ""))
        elif kind == "plan_ready":
            self.ops_log.emit("dataset.plan_ready", "INFO", **fields, phase="plan",
                              message=f"{entry['dataset_id']} 计划 {progress.get('planned')} 个分片",
                              detail={"planned": progress.get("planned")})
        elif kind == "dataset_finished":
            status = entry["status"]
            metrics = progress.get("metrics") or {}
            elapsed = metrics.get("elapsed_seconds")
            self.ops_log.emit(
                "dataset.finished", DATASET_LEVELS.get(status, "INFO"), **fields, phase="finish", status=status,
                rows_written=entry.get("rows"), retries=metrics.get("retries"),
                retry_wait_ms=int(metrics["retry_wait_seconds"] * 1000) if metrics.get("retry_wait_seconds") else None,
                duration_ms=int(elapsed * 1000) if elapsed is not None else None,
                message=f"{entry['dataset_id']} 结束：{status}" + (f"，{entry['message']}" if entry.get("message") else ""),
                detail={key: entry.get(key) for key in ("planned", "completed", "skipped", "failed")} | {"metrics": metrics},
            )

    def _job_label(self, job):
        title = job.get("title") or job.get("category") or job.get("dataset_id")
        lane = {dashboard_check.LANE: "修复近期缺口" if job.get("trigger") == dashboard_check.FIX else "数据完整性检测",
                dashboard_repair.LANE: "行情看板数据修复", HISTORY_BACKFILL: "单表历史回刷",
                TABLE_REFRESH: "单表刷新", FAST_INCREMENTAL: "快速增量",
                SLOW_INCREMENTAL: "增量", CODE_MIGRATION: "代码迁移", DATE_RESET: "清除日期数据",
                DATE_RECHECK: "重核日期分片"}.get(job.get("lane"), "全库离线" if job.get("is_full") else job.get("mode"))
        label = f"{lane} · {title}" if title else lane
        codes = job.get("codes")
        if codes:
            shown = "、".join(codes[:3]) + (f" 等 {len(codes)} 个代码" if len(codes) > 3 else "")
            label = f"{label}（仅 {shown}）"
        return label

    def stop_job(self, *, expected_job_id=None):
        with self._lock:
            runs = self._active_runs()
            if not runs:
                raise RuntimeError("当前没有正在运行的采集任务")
            if expected_job_id is None and len(runs) != 1:
                raise RuntimeError("有多个采集任务正在运行，请指定要停止的任务")
            run = next((run for run in runs if expected_job_id in (None, run.job["id"])), None)
            if run is None:
                raise RuntimeError("该任务已结束，请查看当前任务")
            run.stop.set()
            run.job["status"] = "stopping"
            self.ops_log.emit("job.stop_requested", "INFO", **self._job_log_fields(run.job), message="已请求停止任务")
            return deepcopy(run.job)

    def _audit_active(self):
        return bool(self._data_audit and self._data_audit["status"] in AUDIT_ACTIVE)

    def _repair_active(self):
        return self._audit_active() and self._data_audit.get("repair") is not None

    def _audit_state(self):
        if self._data_audit is None:
            return None
        eligible = self._data_audit["status"] in {"complete", "partial"} and bool(self._audit_plan)
        return deepcopy(self._data_audit | {"can_repair": eligible})

    def _save_data_audit(self, report, plan):
        self._write_op(DATA_AUDIT_OPERATION, {"report": report, "plan": plan})
        self._data_audit, self._audit_plan = report, plan

    def start_data_audit(self, *, category):
        with self._lock:
            visible = [key for key in self._category_datasets.get(category, ())
                       if retention_policy(self.profiles[key]) != "current_membership"]
            if not visible:
                raise ValueError("该分类暂无可走查的数据表")
            results = [{"dataset_id": dataset_id, "status": "queued", "start": None, "end": None,
                        "checked_partitions": 0, "failed_partitions": 0, "source_rows": 0,
                        "missing": 0, "changed": 0, "message": None} for dataset_id in visible]
            report = {"id": uuid4().hex, "category": category, "status": "starting", "scope": AUDIT_SCOPE,
                      "started_at": timestamp(), "finished_at": None, "datasets_total": len(visible),
                      "datasets_checked": 0, "source_rows": 0, "missing": 0, "changed": 0,
                      "results": results, "message": None}
            return self._launch_data_audit(report, [], self._with_dependencies(visible), tuple(visible))

    def start_data_repair(self, audit_id):
        with self._lock:
            if self._data_audit is None or self._data_audit["id"] != audit_id:
                raise RuntimeError("当前目标数据库中没有该次走查，请重新走查")
            if self._active_runs():
                raise RuntimeError("请等待当前采集任务结束再启动补齐")
            if self._migration_active():
                raise RuntimeError("请等待当前代码迁移结束再启动补齐")
            if not self._audit_state()["can_repair"]:
                raise RuntimeError("当前走查没有待补齐的已核对差异")
            report = self._data_audit | {"status": "repairing", "message": None, "finished_at": None,
                                        "repair": {"total": len(self._audit_plan), "processed": 0,
                                                   "written": 0, "skipped": 0, "failed": 0, "message": None}}
            return self._launch_data_audit(report, self._audit_plan)

    def _launch_data_audit(self, report, plan, targets=(), visible=()):
        store = self.query_store()
        audited = list(targets) or [item.get("dataset_id") for item in plan if isinstance(item, dict)]
        needs_tushare = not audited or any(needs_tushare_profile(self.profiles.get(key, {})) for key in audited)
        if needs_tushare and not self._token:
            raise ValueError("请先设置 Tushare Token")
        if self._shutdown.is_set():
            raise RuntimeError("采集服务正在关闭")
        if self._audit_active():
            raise RuntimeError("已有走查或补齐任务正在运行")
        try:
            self._save_data_audit(report, plan)
        except (OSError, SQLAlchemyError):
            raise RuntimeError("无法保存走查状态，请检查目标数据库连接") from None
        self._audit_stop.clear()
        worker = Thread(target=self._run_data_audit, args=(store, self._token, targets, visible, plan),
                        name="finance-data-audit", daemon=True)
        self._audit_worker = worker
        try:
            worker.start()
        except RuntimeError:
            failed = report | {"status": "failed", "finished_at": timestamp(), "message": "无法启动走查或补齐。"}
            self._data_audit, self._audit_plan = failed, []
            try:
                self._save_data_audit(failed, [])
            except (OSError, SQLAlchemyError):
                LOGGER.warning("Could not save failed data audit start")
            raise RuntimeError(failed["message"]) from None
        return self._audit_state()

    def stop_data_audit(self, audit_id):
        with self._lock:
            if not self._audit_active() or self._data_audit["id"] != audit_id:
                raise RuntimeError("该走查或补齐任务当前未运行")
            self._audit_stop.set()
            self._data_audit["status"] = "stopping"
            return self._audit_state()

    def _migration_active(self):
        return any((item.get("run") or {}).get("status") in MIGRATION_ACTIVE for item in self._code_migrations.values())

    def _migration_definition(self, migration_id):
        definition = self.code_migrations.get(migration_id)
        if definition is None:
            raise ValueError("未知的代码迁移")
        return definition

    def _migration_views(self):
        return [{"id": key, "title": definition["title"], "dataset_id": definition["dataset_id"],
                 "description": definition["description"], "mapping_size": len(definition["mapping"]),
                 "mapping": [{name: entry[name] for name in ("legacy", "code", "name")} for entry in definition["mapping"]],
                 **deepcopy(self._code_migrations.get(key) or {"preview": None, "run": None})}
                for key, definition in self.code_migrations.items()]

    def _save_migration(self, migration_id, state):
        migrations = self._code_migrations | {migration_id: state}
        self._write_op(CODE_MIGRATION_OPERATION, migrations)
        self._code_migrations = migrations

    def preview_code_migration(self, *, migration):
        definition = self._migration_definition(migration)
        with self._lock:
            if self._migration_active():
                raise RuntimeError("代码迁移正在运行，结束后再预览")
        with self.borrow_store() as store:
            summary = code_migrations.preview(store, definition)
        with self._lock:
            if self.store is not store:
                raise RuntimeError("目标数据库已切换，请重新预览")
            if self._migration_active():
                raise RuntimeError("代码迁移正在运行，结束后再预览")
            previous = self._code_migrations.get(migration) or {}
            state = {"preview": summary | {"created_at": timestamp()}, "run": previous.get("run")}
            try:
                self._save_migration(migration, state)
            except (OSError, SQLAlchemyError):
                raise RuntimeError("无法保存预览结果，请检查目标数据库连接") from None
        self.ops_log.emit("migration.previewed", "INFO", kind="job", lane=CODE_MIGRATION, mode=CODE_MIGRATION,
                          dataset_id=definition["dataset_id"],
                          message=(f"代码迁移预览：{definition['title']}，待迁移 {summary['pending_rows']} 行"
                                   f"（{summary['legacy_codes']} 个旧代码），同日冲突 {summary['conflicts']} 行，"
                                   f"未映射代码 {len(summary['unmapped'])} 个"),
                          detail={key: summary[key] for key in ("rows", "pending_rows", "current_rows", "conflicts",
                                                                "conflicts_differing", "legacy_codes", "unmapped_rows")}
                          | {"unmapped": [item["code"] for item in summary["unmapped"]][:40]})
        return deepcopy(state)

    def start_code_migration(self, *, migration, preview_id):
        definition = self._migration_definition(migration)
        dataset_id = definition["dataset_id"]
        with self._lock:
            store = self.query_store()
            if self._shutdown.is_set():
                raise RuntimeError("采集服务正在关闭")
            if self._migration_active():
                raise RuntimeError("已有代码迁移正在运行")
            if self._repair_active():
                raise RuntimeError("请等待当前补齐结束再迁移")
            state = self._code_migrations.get(migration) or {}
            preview = state.get("preview")
            if not preview or preview.get("fingerprint") != preview_id:
                raise RuntimeError("请先预览，并按最新一次预览启动迁移")
            if not preview["mapped"]:
                raise RuntimeError("最新一次预览里没有待迁移的旧代码")
            busy = self._dataset_owners.get(dataset_id) or next(
                (run for run in self._active_runs() if dataset_id in run.datasets), None)
            if busy is not None:
                raise RuntimeError(f"{dataset_id} 在「{self._job_label(busy.job)}」里，请等任务结束再迁移")
            job = {"id": uuid4().hex, "mode": CODE_MIGRATION, "lane": CODE_MIGRATION, "trigger": CODE_MIGRATION,
                   "title": definition["title"], "dataset_id": dataset_id}
            owner = _CollectionRun(job=job, datasets={dataset_id: {"dataset_id": dataset_id, "dependency": False}})
            run = {"id": job["id"], "status": "starting", "preview_id": preview_id, "started_at": timestamp(),
                   "finished_at": None, "message": None,
                   "progress": {"total": len(preview["mapped"]), "processed": 0, "moved": 0, "dropped": 0,
                                "dropped_differing": 0, "current_code": None, "samples": []}}
            try:
                self._save_migration(migration, state | {"run": run})
            except (OSError, SQLAlchemyError):
                raise RuntimeError("无法保存迁移状态，请检查目标数据库连接") from None
            self._dataset_owners[dataset_id] = owner
            self._migration_stop.clear()
            worker = Thread(target=self._run_code_migration, args=(store, migration, definition, owner, preview_id),
                            name="finance-code-migration", daemon=True)
            self._migration_worker = worker
            try:
                worker.start()
            except RuntimeError:
                del self._dataset_owners[dataset_id]
                self._code_migrations[migration]["run"] |= {"status": "failed", "finished_at": timestamp(),
                                                            "message": "无法启动迁移。"}
                raise RuntimeError("无法启动迁移。") from None
            return self._migration_views()

    def stop_code_migration(self, *, migration):
        self._migration_definition(migration)
        with self._lock:
            run = (self._code_migrations.get(migration) or {}).get("run") or {}
            if run.get("status") not in {"starting", "running"}:
                raise RuntimeError("该代码迁移当前未运行")
            self._migration_stop.set()
            run["status"] = "stopping"
            self.ops_log.emit("migration.stop_requested", "INFO", kind="job", run_id=run["id"], lane=CODE_MIGRATION,
                              mode=CODE_MIGRATION, message="已请求停止代码迁移")
            return self._migration_views()

    def _migration_progress(self, migration, progress):
        with self._lock:
            run = self._code_migrations[migration]["run"]
            run["progress"] = progress

    def _run_code_migration(self, store, migration, definition, owner, expected):
        WORKBENCH_JOB.set(True)
        dataset_id = definition["dataset_id"]
        fields = self._job_log_fields(owner.job)
        status, message, progress, after = "failed", "代码迁移失败。", None, None
        self.ops_log.emit("migration.started", "INFO", **fields, message=f"代码迁移已启动：{definition['title']}")
        try:
            with self._log_bind(run_id=owner.job["id"], dataset_id=dataset_id):
                plan = code_migrations.preview(store, definition)
                if plan["fingerprint"] != expected:
                    message = "预览之后表里的数据有变化，没有迁移。请重新预览后再启动。"
                else:
                    with self._lock:
                        run = self._code_migrations[migration]["run"]
                        if run["status"] == "starting":
                            run["status"] = "running"
                    progress = code_migrations.apply(
                        store, definition, plan, cancelled=self._migration_stop.is_set,
                        notify=lambda value: self._migration_progress(migration, value))
                    after = code_migrations.preview(store, definition)
                    status = "complete" if not after["mapped"] else "partial"
                    message = (f"已迁移 {progress['moved']} 行；删除与新代码同日重复的旧行 {progress['dropped']} 行，"
                               f"其中值不同的 {progress['dropped_differing']} 行保留新代码的值。"
                               f"未映射代码 {len(after['unmapped'])} 个，原样保留。")
                    if status == "partial":
                        message += f"仍有 {len(after['mapped'])} 个旧代码待迁移，可重新预览后继续。"
        except Exception as error:
            LOGGER.warning("Code migration failed (%s)", type(error).__name__, extra=QUIET)
            self.ops_log.exception("migration.crashed", error, **fields,
                                   message=f"代码迁移异常结束：{type(error).__name__}: {error}")
            message = f"代码迁移异常结束：{type(error).__name__}。已迁完的代码保留，重新预览后可继续。"
        finally:
            with self._slots:
                if self._dataset_owners.get(dataset_id) is owner:
                    del self._dataset_owners[dataset_id]
                self._slots.notify_all()
            with self._lock:
                if self._migration_stop.is_set():
                    status = "interrupted" if self._shutdown.is_set() else "cancelled"
                    message = "迁移已停止。已迁完的代码保留，重新预览后可继续。"
                state = self._code_migrations[migration]
                run = state["run"] | {"status": status, "message": message, "finished_at": timestamp()}
                if progress is not None:
                    run["progress"] = progress
                updated = {"preview": after | {"created_at": timestamp()} if after else state.get("preview"), "run": run}
                try:
                    self._save_migration(migration, updated)
                except (OSError, SQLAlchemyError):
                    self._code_migrations = self._code_migrations | {migration: updated}
                    LOGGER.warning("Could not save code migration state", extra=QUIET)
                self._status_cache.invalidate(calendar=True)
            self.ops_log.emit(
                "migration.finished", JOB_LEVELS.get(status, "INFO"), **fields, status=status,
                rows_written=(progress or {}).get("moved"), message=f"代码迁移结束：{message}",
                detail={key: (progress or {}).get(key) for key in ("total", "processed", "moved", "dropped",
                                                                    "dropped_differing")}
                | {"samples": (progress or {}).get("samples", [])[:20],
                   "unmapped": [item["code"] for item in (after or {}).get("unmapped", [])][:40]})

    def _date_reset_profile(self, dataset_id):
        if dataset_id in REALTIME_DATASETS or dataset_id in RESTRICTED_REALTIME:
            raise ValueError("实时表没有日期分片，不能按日期清除")
        profile = self.profiles.get(dataset_id)
        if profile is None:
            raise ValueError("未知的数据表")
        if not historical_table(profile):
            raise ValueError("该数据表不支持单表历史回刷，不能按日期清除")
        return profile

    @staticmethod
    def _reject_reset_codes(codes):
        if any(str(value).strip() for value in codes or ()):
            raise ValueError("清除日期数据会删除这张表这些日期的全部代码，不能只清部分代码；请先清空代码清单")

    @contextmanager
    def _hold_date_change(self, job):
        """Reserve the source and all affected tables before resetting any checkpoints."""
        dataset_id = job["dataset_id"]
        action = "重核" if job["lane"] == DATE_RECHECK else "清除"
        keys = (dataset_id, *date_recheck.DERIVED_DEPENDENTS.get(dataset_id, ()))
        owner = _CollectionRun(job=job, datasets={key: {"dataset_id": key, "dependency": False} for key in keys})
        with self._lock:
            store = self.query_store()
            if self._shutdown.is_set():
                raise RuntimeError("采集服务正在关闭")
            if self._repair_active():
                raise RuntimeError(f"请等待当前补齐结束再{action}")
            runs = self._active_runs()
            for key in keys:
                # A full-offline job may have already finished this table.
                busy = self._dataset_owners.get(key) or next(
                    (run for run in runs if (run.datasets.get(key) or {}).get("status") in {"queued", "running"}), None)
                if busy is not None:
                    raise RuntimeError(f"{key} 在「{self._job_label(busy.job)}」里，请等任务结束再{action}")
            self._dataset_owners.update(dict.fromkeys(keys, owner))
        token = WORKBENCH_JOB.set(True)
        try:
            yield store
        finally:
            WORKBENCH_JOB.reset(token)
            with self._slots:
                for key in keys:
                    if self._dataset_owners.get(key) is owner:
                        del self._dataset_owners[key]
                self._slots.notify_all()
                self._status_cache.invalidate(calendar=True)

    def preview_date_reset(self, *, dataset_id, start, end, codes=None):
        """Count what clearing a date range would remove. Writes nothing."""
        self._reject_reset_codes(codes)
        profile = self._date_reset_profile(dataset_id)
        first, last = date_reset.parse_range(start, end)
        with self.borrow_store() as store:
            plan = date_reset.preview(store, profile, first, last)
        return {key: value for key, value in plan.items() if not key.startswith("_")}

    def reset_dates(self, *, dataset_id, start, end, fingerprint, confirm, user, codes=None):
        """Delete a date range's rows and checkpoints so the next single-table backfill fetches it again."""
        self._reject_reset_codes(codes)
        profile = self._date_reset_profile(dataset_id)
        first, last = date_reset.parse_range(start, end)
        phrase = date_reset.confirm_phrase(dataset_id, first, last)
        if confirm != phrase:
            raise ValueError(f"请输入「{phrase}」确认清除")
        job = {"id": uuid4().hex, "mode": DATE_RESET, "lane": DATE_RESET, "trigger": DATE_RESET,
               "title": f"{dataset_id} {first.isoformat()}～{last.isoformat()}", "dataset_id": dataset_id}
        fields = self._job_log_fields(job)
        try:
            with self._hold_date_change(job) as store:
                plan = date_reset.preview(store, profile, first, last)
                if plan["fingerprint"] != fingerprint:
                    raise RuntimeError("预览之后表里的数据或分片记录有变化，没有清除。请重新预览。")
                result = date_reset.clear(store, profile, plan, self.profiles)
        except RuntimeError:
            raise
        except Exception as error:
            LOGGER.warning("Date reset failed (%s)", type(error).__name__, extra=QUIET)
            self.ops_log.exception("data.dates_clear_failed", error, **fields,
                                   message=f"{user} 清除 {dataset_id} {phrase.split(' ', 1)[1]} 失败："
                                           f"{type(error).__name__}；已删除的分片记录不恢复，重新预览后可再清除")
            raise RuntimeError(f"清除失败（{type(error).__name__}），重新预览后可再清除") from None
        self.ops_log.emit(
            "data.dates_cleared", "WARN", **fields, status="complete",
            message=(f"{user} 清除了 {dataset_id} {first.isoformat()}～{last.isoformat()} 的数据：删除 "
                     f"{result['rows_deleted']} 行，重置 {result['partitions_reset']} 个分片记录。"
                     "单表历史回刷同一日期会重新采集"),
            detail={"user": user, "dataset_id": dataset_id, "start": first.isoformat(), "end": last.isoformat(),
                    "rows_previewed": plan["rows"], "partitions_previewed": plan["partitions"],
                    "partition_statuses": plan["partition_statuses"], **result},
        )
        return {key: value for key, value in plan.items() if not key.startswith("_")} | result

    def preview_date_recheck(self, *, dataset_id, start, end, codes=None):
        """Count checkpoints a recheck would forget. Writes nothing and keeps rows."""
        self._reject_reset_codes(codes)
        profile = self._date_reset_profile(dataset_id)
        first, last = date_recheck.parse_recheck_range(start, end)
        with self.borrow_store() as store:
            plan = date_recheck.preview(store, profile, first, last)
        return {key: value for key, value in plan.items() if not key.startswith("_")}

    def recheck_dates(self, *, dataset_id, start, end, fingerprint, confirm, user, codes=None):
        """Forget matching checkpoints so the next backfill fetches the range again. Rows stay."""
        self._reject_reset_codes(codes)
        profile = self._date_reset_profile(dataset_id)
        first, last = date_recheck.parse_recheck_range(start, end)
        phrase = date_recheck.confirm_phrase(dataset_id, first, last)
        if confirm != phrase:
            raise ValueError(f"请输入「{phrase}」确认重核")
        job = {"id": uuid4().hex, "mode": DATE_RECHECK, "lane": DATE_RECHECK, "trigger": DATE_RECHECK,
               "title": f"{dataset_id} {first.isoformat()}～{last.isoformat()}", "dataset_id": dataset_id}
        fields = self._job_log_fields(job)
        try:
            with self._hold_date_change(job) as store:
                plan = date_recheck.preview(store, profile, first, last)
                if plan["fingerprint"] != fingerprint:
                    raise RuntimeError("预览之后表里的数据或分片记录有变化，没有重核。请重新预览。")
                result = date_recheck.recheck(store, profile, plan, self.profiles)
        except RuntimeError:
            raise
        except Exception as error:
            LOGGER.warning("Date recheck failed (%s)", type(error).__name__, extra=QUIET)
            self.ops_log.exception("data.dates_recheck_failed", error, **fields,
                                   message=f"{user} 重核 {dataset_id} 失败：{type(error).__name__}")
            raise RuntimeError(f"重核失败（{type(error).__name__}），重新预览后可再重核") from None
        self.ops_log.emit(
            "data.dates_rechecked", "WARN", **fields, status="complete",
            message=(f"{user} 重核了 {dataset_id} {first.isoformat()}～{last.isoformat()}："
                     f"重置 {result['partitions_reset']} 个分片记录，保留 {result['rows_kept']} 行。"
                     "单表历史回刷同一日期会重新采集"),
            detail={"user": user, "dataset_id": dataset_id, "start": first.isoformat(), "end": last.isoformat(),
                    **result},
        )
        return {key: value for key, value in plan.items() if not key.startswith("_")} | result

    def _retired_datasets(self):
        return [{"dataset_id": key, "title": profile.get("title", key), "category": profile.get("category", "其他"),
                 **profile["retired"]}
                for key, profile in self.profiles.items() if profile.get("retired")]

    def _audit_progress(self, progress):
        with self._lock:
            if progress.get("message") and self._token:
                progress["message"] = str(progress["message"]).replace(self._token, "[已隐藏]")[:260]
            if self._repair_active():
                self._data_audit["repair"] = progress
                return
            results = self._data_audit["results"]
            for index, previous in enumerate(results):
                if previous["dataset_id"] == progress["dataset_id"]:
                    results[index] = progress
                    for key in ("source_rows", "missing", "changed"):
                        self._data_audit[key] += progress[key] - previous[key]
                    break
            self._data_audit["datasets_checked"] = sum(item["checked_partitions"] > 0 and
                                                       item["status"] not in {"queued", "running"} for item in results)

    def _run_data_audit(self, store, token, targets, visible, plan):
        report = self._data_audit
        fields = {"kind": "audit", "run_id": report["id"], "category": report.get("category"),
                  "trigger": "repair" if plan else "audit"}
        label = "数据补齐" if plan else "数据走查"
        self.ops_log.emit("audit.started", "INFO", **fields, message=f"{label}已启动：{report.get('category') or ''}")
        with self._log_bind(run_id=report["id"], trigger=fields["trigger"]):
            self._run_data_audit_worker(store, token, targets, visible, plan)
        finished = self._data_audit or {}
        status = finished.get("status")
        self.ops_log.emit(
            "audit.finished", {"failed": "ERROR", "partial": "WARN", "cancelled": "WARN", "interrupted": "WARN"}.get(status, "INFO"),
            **fields, status=status, message=f"{label}结束：{finished.get('message') or status}",
            detail={key: finished.get(key) for key in ("datasets_total", "datasets_checked", "source_rows", "missing",
                                                       "changed", "repair")}
            | {"problems": [item for item in finished.get("results", ())
                            if item.get("status") not in {"complete", "unstarted"}][:40]},
        )

    def _run_data_audit_worker(self, store, token, targets, visible, plan):
        repairing = bool(plan)
        status, message = "failed", "数据补齐失败。" if repairing else "数据走查失败。"
        approved = []
        client = None
        with self._lock:
            if not repairing and not self._audit_stop.is_set():
                self._data_audit["status"] = "running"
        try:
            from .official_sources import RoutingClient

            audited = list(targets) or [item.get("dataset_id") for item in plan if isinstance(item, dict)]
            from .computed import with_computed

            official_only = bool(audited) and not any(needs_tushare_profile(self.profiles.get(key, {})) for key in audited)
            inner = None if official_only else self._client_factory(token)
            client = with_computed(RoutingClient(inner), store, self.profiles)
            options = {"client": client, "cancelled": self._audit_stop.is_set, "notify": self._audit_progress}
            if repairing:
                result = repair_category(store, self.profiles, plan, **options)
                self._audit_progress(result)
                if result["failed"]:
                    status, message = "partial", "部分分片未写入，请重新走查后再补齐。"
                else:
                    status, message = "repaired", "已完成本次核对差异的补齐。"
            else:
                status, approved = compare_category(store, self.profiles, targets, visible, **options)
                message = {"complete": "已完成走查，可核对结果后决定是否补齐。",
                           "partial": "部分分片无法核验，可查看明细并补齐已核对的差异。",
                           "failed": "未能核验数据，请查看各表的走查结果。"}.get(status, message)
        except Exception as error:
            LOGGER.warning("Data audit worker failed (%s)", type(error).__name__, extra=QUIET)
            self.ops_log.exception("audit.crashed", error, kind="audit", message=f"走查或补齐异常结束：{type(error).__name__}: {error}")
        finally:
            try:
                if client is not None and hasattr(client, "close"):
                    client.close()
            except Exception as error:
                LOGGER.warning("Audit client shutdown failed (%s)", type(error).__name__)
            with self._lock:
                if self._audit_stop.is_set():
                    status = "interrupted" if self._shutdown.is_set() else "cancelled"
                    message = "任务已中止，请重新走查。已有补齐写入会保留。" if repairing else "走查已中止，请重新走查。"
                report = self._data_audit | {"status": status, "message": message, "finished_at": timestamp()}
                for item in report["results"]:
                    if item["status"] in {"queued", "running"}:
                        item["status"] = "unstarted" if item["status"] == "queued" else status
                plan = approved if status in {"complete", "partial"} else []
                try:
                    self._save_data_audit(report, plan)
                except (OSError, SQLAlchemyError):
                    report.update(status="failed", message="无法保存走查状态，请检查目标数据库连接后重新走查。")
                    self._data_audit, self._audit_plan = report, []
                self._status_cache.invalidate(calendar=True)
                self._wake.set()

    def _progress(self, run, progress):
        dataset_id = progress.get("dataset_id")
        with self._lock:
            entry = run.datasets.get(dataset_id)
            if entry is None:
                return
            old_status = entry["status"]
            for key in ("planned", "completed", "skipped", "failed", "rows", "message", "metrics"):
                if progress.get(key) is not None:
                    value = progress[key]
                    entry[key] = str(value).replace(self._token, "[已隐藏]")[:260] if key == "message" and self._token else value
            kind = progress.get("event")
            if kind in {"dataset_started", "plan_ready", "partition_progress", "dataset_finished"}:
                entry["last_progress_at"] = timestamp()
            if kind == "dataset_started":
                entry["status"] = "running"
                entry["started_at"] = entry["last_progress_at"]
                run.job["current_dataset"] = dataset_id
            elif kind == "dataset_finished":
                entry["status"] = progress.get("status", old_status)
                category = entry["category"]
                if (run.job.get("is_full") and entry["status"] in COMPLETE_DATASET
                        and (self._initialized_categories or {}).get(category) is None
                        and all(item["status"] in COMPLETE_DATASET and not item["failed"]
                                for item in run.datasets.values() if item["category"] == category)):
                    with self._deferred_writes():
                        self._remember_initialized_categories({category: self._initialization_day(run.job)})
            elif kind == "partition_progress" and progress.get("partition_status") == "blocked":
                entry["status"] = "blocked"
            if kind in {"dataset_started", "plan_ready", "dataset_finished"}:
                self._log_progress(run, progress, entry)

    @staticmethod
    def _initialization_day(job):
        end = _date_input(job.get("end"))
        return (end + timedelta(days=1)).isoformat() if end and job.get("recent_history") else None

    def _completed_initializations(self, job, categories):
        if not job or not job.get("is_full"):
            return {}
        return {group["name"]: self._initialization_day(job) for group in job.get("categories", ())
                if group["name"] in categories and group["status"] == "complete"
                and group["datasets_finished"] == group["datasets_total"] == len(categories[group["name"]])
                and not group.get("partitions_failed")}

    def _recover_latest_run(self):
        if self.store is None:
            return
        if self._dashboard_repair and self._dashboard_repair["status"] in ACTIVE:
            self._dashboard_repair.update(status="interrupted", finished_at=timestamp(),
                                          message="服务已中断，可从上次保存的进度继续修复。")
            self._write_op(dashboard_repair.OPERATION, self._dashboard_repair)
        saved_plans = self._category_plans["plans"]
        if saved_plans and US_CATEGORY in saved_plans and US_CATEGORY not in self._schedule_datasets():
            self._save_category_plans(self._category_plans | {"plans": self._plans_for_display()})
        if self._initialized_categories is None:
            available = {name: members for name, members in self._full_history_categories().items()
                         if name in INITIALIZATION_BATCH}
            completed = {}
            for job in [*self._history, self._full_job]:
                for name, day in self._completed_initializations(job, available).items():
                    completed.setdefault(name, day)
            self._remember_initialized_categories(completed)
        scheduled_datasets = self._schedule.get("datasets")
        if scheduled_datasets is not None:
            eligible = [key for key in scheduled_datasets if runnable(self.profiles.get(key, {}), "incremental")]
            if eligible != scheduled_datasets:
                self._schedule.update(datasets=eligible, enabled=self._schedule["enabled"] and bool(eligible))
                self._write_op("schedule", self._schedule)
        if self._audit_active():
            report = self._data_audit | {"status": "interrupted", "finished_at": timestamp(),
                                        "message": "服务已中断，请重新走查。"}
            for item in report["results"]:
                if item["status"] in {"queued", "running"}:
                    item["status"] = "unstarted" if item["status"] == "queued" else "interrupted"
            self._save_data_audit(report, [])
        elif any(not runnable(self.profiles.get(item["dataset_id"], {}), "incremental") for item in self._audit_plan):
            report = self._data_audit | {"status": "partial", "message": "离线采集范围已更新，请重新走查。"}
            self._save_data_audit(report, [])
        interrupted = [job for job in self._history if job["status"] in ACTIVE]
        if interrupted:
            finished_at = timestamp()
            for job in interrupted:
                job.update(status="interrupted", finished_at=finished_at, message="服务中断。重新启动同一范围可续跑。"
                           + ("续跑时填同一代码清单。" if job.get("codes") else ""))
                if job.get("lane") == dashboard_check.LANE:
                    job["message"] = "服务已中断，请重新检测。"
                    self._dashboard_check = job.copy()
                    self._write_op(dashboard_check.OPERATION, self._dashboard_check)
                self.ops_log.emit("job.interrupted", "WARN", **self._job_log_fields(job), status="interrupted",
                                  message=f"服务重启前任务未结束：{self._job_label(job)}，重新提交同一范围可续跑")
            self._write_op("job_history", self._history)
            if any(job.get("trigger") == "schedule" for job in interrupted):
                self._schedule.update(last_status="interrupted", last_message="服务中断，已提交的分片保留。", last_target=None)
                self._write_op("schedule", self._schedule)
        latest_full = next((job for job in self._history if job.get("is_full")), None)
        latest_backfill = next((job for job in self._history if job.get("trigger") == "history_backfill"), None)
        for job in (latest_full, latest_backfill):
            if job is not None:
                self._persist_job_views(job)
        recovered_categories = set()
        for job in self._history:
            categories = _category_targets(job).keys() - recovered_categories
            if categories:
                self._persist_job_views(job, categories=categories)
                recovered_categories.update(categories)
        if self._table_schedule is not None:
            self._table_schedule = normalize_table_schedule(self._incremental_profiles(), self._table_schedule)
        else:
            inherited = self._inherited_table_schedules()
            if any(plan["enabled"] for plan in inherited["plans"].values()):
                self._save_table_schedules(inherited)
        if self._table_schedule is not None:
            recovered_tables = set()
            for job in self._history:
                tables = (job.get("table_targets") or {}).keys() - recovered_tables
                if tables:
                    self._persist_table_runs(job, tables=tables)
                    recovered_tables.update(tables)

    @contextmanager
    def _deferred_writes(self):
        """Queue state writes made in this block; the caller flushes after releasing the lock."""
        previous = getattr(self._write_mode, "defer", False)
        self._write_mode.defer = True
        try:
            yield
        finally:
            self._write_mode.defer = previous

    def _write_op(self, name, payload):
        store = self.store
        if store is None:
            if getattr(self._write_mode, "defer", False):
                return
            raise RuntimeError("请先连接并初始化目标数据库")
        item = (store, deepcopy(payload))
        with self._ops_lock:
            previous = self._pending_ops.pop(name, None)
            self._pending_ops[name] = item
        if getattr(self._write_mode, "defer", False):
            return
        try:
            self._flush_operations(attempts=1, raise_for=item)
        except BaseException:
            with self._ops_lock:
                if self._pending_ops.get(name) is item:
                    del self._pending_ops[name]
                    if previous is not None:
                        self._pending_ops[name] = previous
            raise

    def _flush_operations(self, *, attempts=PERSIST_ATTEMPTS, raise_for=None):
        """Write queued state in order; a failed item stays queued for the next flush."""
        # A request holding the manager lock must not wait out another thread's retries.
        if not self._flush_lock.acquire(timeout=SYNC_WRITE_WAIT_SECONDS if raise_for is not None else -1):
            raise RuntimeError("目标数据库正在补写工作台状态，请稍后重试")
        try:
            return self._flush_pending(attempts, raise_for)
        finally:
            self._flush_lock.release()

    def _flush_pending(self, attempts, raise_for):
        failed = set()
        while True:
            with self._ops_lock:
                name = next((key for key in self._pending_ops if key not in failed), None)
                if name is None:
                    return not failed
                item = self._pending_ops.pop(name)
            store, payload = item
            error = None
            for attempt in range(attempts):
                if attempt:
                    self._shutdown.wait(PERSIST_RETRY_SECONDS * 2 ** (attempt - 1))
                try:
                    store.write_operation(name, payload)
                    error = None
                    break
                except Exception as exc:
                    error = exc
            if error is None:
                if name in self._persist_failing:
                    self._persist_failing.discard(name)
                    self.ops_log.emit("job.persist_recovered", "INFO", kind="job", detail={"operation": name},
                                      message=f"工作台状态 {name} 已补写到目标库")
                continue
            failed.add(name)
            with self._ops_lock:
                if store is self.store:
                    self._pending_ops.setdefault(name, item)
            if item is raise_for:
                raise error
            if name not in self._persist_failing:
                self._persist_failing.add(name)
                self.ops_log.exception("job.persist_failed", error, kind="job", detail={"operation": name},
                                       message=f"工作台状态 {name} 写入目标库失败，已保留在内存，稍后自动重试")
            if raise_for is None:
                return False

    def _save_category_plans(self, data):
        self._write_op(CATEGORY_OPERATION, data)
        self._category_plans = data

    def _persist_job_views(self, job, *, categories=None):
        if job.get("lane") == dashboard_check.LANE and categories is None:
            self._dashboard_check = {key: value for key, value in job.items() if key not in ("datasets", "categories")}
            self._write_op(dashboard_check.OPERATION, self._dashboard_check)
        if job.get("lane") == dashboard_repair.LANE and categories is None:
            self._dashboard_repair = {key: value for key, value in job.items() if key not in ("datasets", "categories")}
            self._write_op(dashboard_repair.OPERATION, self._dashboard_repair)
        if categories is None and job["status"] not in ACTIVE and job.get("table_targets"):
            self._persist_table_runs(job)
        if job.get("is_full") and (self._full_job or {}).get("id") != job["id"]:
            state = job | {"categories": job.get("categories", []), "datasets": job.get("datasets", [])}
            self._write_op(FULL_JOB_OPERATION, state)
            self._full_job = state
        if job.get("trigger") == "history_backfill" and (self._backfill_job or {}).get("id") != job["id"]:
            state = job | {"categories": job.get("categories", []), "datasets": job.get("datasets", [])}
            self._write_op(BACKFILL_OPERATION, state)
            self._backfill_job = state
        scheduled = job.get("scheduled_categories") or {}
        pending = {name: target for name, target in _category_targets(job).items()
                   if (categories is None or name in categories)
                   and self._category_plans["runs"].get(name, {}).get("id") != job["id"]}
        if not pending:
            return
        data = deepcopy(self._category_plans)
        groups = {group["name"]: group for group in job.get("categories", [])}
        for name, scheduled_target in pending.items():
            progress = groups.get(name)
            status, message = job["status"], job["message"]
            if scheduled and progress and (status not in {"cancelled", "interrupted"} or progress["status"] == "complete"):
                status = progress["status"]
                message = {
                    "complete": "分类采集完成。", "partial": "分类采集已结束，部分数据集有缺口。",
                    "failed": "分类采集未能完成，请查看数据集进度。", "blocked": "分类采集受阻，请查看数据集进度。",
                }.get(status, message)
            target = data["runs"].get(name, {}).get("last_target")
            if scheduled_target is not None and (job["status"] != "interrupted" or status == "complete"):
                target = scheduled_target
            data["runs"][name] = {"id": job["id"], "last_started_at": job["started_at"],
                                  "last_finished_at": job["finished_at"], "last_status": status,
                                  "last_message": message, "last_trigger": job["trigger"],
                                  "last_target": target, "progress": progress}
        self._save_category_plans(data)

    def _run(self, run, datasets, first, last, token, initialized_datasets):
        job = run.job
        with self._log_bind(run_id=job["id"], trigger=job["trigger"], lane=job["lane"], mode=job["mode"]):
            self._run_job(run, datasets, first, last, token, initialized_datasets)

    def _run_dashboard_task(self, run, client, today, options):
        from .dashboard_money import MoneySupplyClient

        money = None

        def collect(step, profiles, extra):
            nonlocal money
            # A resumed campaign can cross midnight. Revalidate the day's directory before
            # planning current stock snapshots or splitting an oversized daily response.
            names = [step.dataset]
            if step.dataset in ("index_member_all", "daily_basic"):
                names.insert(0, "stock_basic")
            source = client
            if step.dataset == "cn_m":
                if money is None:
                    money = MoneySupplyClient(client, self.profiles["cn_m"])
                source = money
            result = self._runner(self.store, profiles, names, client=source, mode="history",
                                  start=step.start, end=step.end, cancelled=run.stop.is_set, today=today,
                                  progress=lambda event: self._progress(run, event), **options, **extra)
            if step.dataset == "cn_m":
                result = result | {"empty_months": sorted(money.empty_months)}
            return result

        if run.job["lane"] == dashboard_check.LANE:
            def recent_progress(data):
                with self._lock:
                    run.job["recent"] = data

            with self._lock:
                eligible = {key: profile for key, profile in self.profiles.items()
                            if self._table_refresh_eligible(profile)}
                approved = (self._dashboard_check or {}).get("recent", {}).get("gaps", [])
            return dashboard_check.execute(self.store, self.profiles, run.job, approved=approved, collect=collect,
                                           update=recent_progress, cancelled=run.stop.is_set,
                                           freshness=self.freshness_report, eligible=eligible, now=datetime.now(LOCAL_ZONE))

        def update(data, *, save):
            with self._lock:
                run.job["repair"] = data
                checkpoint = run.job.copy()
            if save:
                self._write_op(dashboard_repair.OPERATION, checkpoint)

        return dashboard_repair.execute(self.store, self.profiles, run.job, collect=collect,
                                        update=update, cancelled=run.stop.is_set)

    def _run_job(self, run, datasets, first, last, token, initialized_datasets):
        WORKBENCH_JOB.set(True)
        job = run.job
        final_status, message = "failed", "采集任务未完成"
        client = None
        try:
            if not self._admit(run):
                return
            self._flush_operations(attempts=1)
            if job["trigger"] == dashboard_check.LANE:
                final_status, message = self._run_dashboard_task(run, None, None, {})
                return
            if not datasets:
                final_status, message = "complete", "所有分类均已初始化，本次跳过全库离线。"
                return
            run.settings = self.settings.active()
            # A single-day repair can still use Tencent without credentials.
            official_only = not (TRACKER_CURVE in datasets and token) and not any(
                needs_tushare_profile(self.profiles[key]) for key in datasets)
            options = {}
            if not self._custom_runner:
                mode = _worker_mode(job["mode"])
                options = {"category_workers": category_worker_count(mode, run.settings), "settings": run.settings}
                if not official_only:
                    options["workers"] = fetch_worker_count(mode, run.settings)
            if job["lane"] == TABLE_REFRESH:
                dataset_id = job["dataset_id"]
                options["refresh_dataset"] = dataset_id
                if "category_workers" in options:
                    options["category_workers"] = 1
            if (job["trigger"] == "table_manual" and job.get("dataset_id")
                    and tracks_snapshot(self.profiles[job["dataset_id"]])):
                options["refresh_dataset"] = job["dataset_id"]
            if job.get("snapshot_times"):
                options["scheduled_snapshot_after"] = {key: datetime.fromisoformat(value)
                                                       for key, value in job["snapshot_times"].items()}
            from .official_sources import RoutingClient

            inner = None if official_only else self._client_factory(token)
            client = RoutingClient(inner)
            if initialized_datasets:
                options["initialized_datasets"] = initialized_datasets
            if job.get("codes"):
                options["dataset_codes"] = {job["dataset_id"]: list(job["codes"])}
            now = datetime.now(LOCAL_ZONE)
            today = now.date()
            if job.get("category") == US_FINANCIAL_WEEKLY and job.get("scheduled_target"):
                today = _date_input(job["scheduled_target"])
            if job.get("recent_history"):
                options["recent_history"] = True
                # Resume the saved range while applying rolling table limits at the time of this run.
                scope_today = last + timedelta(days=1)
                if today != scope_today:
                    options["history_policy_today"] = today
                today = scope_today
            if self._runner is run_ingestion:
                options["dataset_gate"] = lambda dataset_id, should_stop: self._hold_dataset(run, dataset_id, should_stop)
            if job["lane"] in (dashboard_repair.LANE, dashboard_check.LANE):
                final_status, message = self._run_dashboard_task(run, client, today, options)
                return
            profiles = self.profiles
            if job["trigger"] == "table_schedule":
                profiles = profiles | {
                    key: {**profiles[key], "_fund_target_day": _date_input(target[:10])}
                    for key, target in (job.get("table_targets") or {}).items()
                    if target and profiles[key].get("fund_module") and profiles[key]["request"]["strategy"] == "code_window"
                }
            # Only automated quarter-hour checks can take the RSS shortcut. Manual runs,
            # backfills and the first slot of each hour also check the full regional listings.
            speeches = "fed_official_speeches"
            target = (job.get("table_targets") or {}).get(speeches)
            if job["trigger"] == "table_schedule" and target and datetime.fromisoformat(target).minute >= 15:
                profiles = profiles | {speeches: {**profiles[speeches], "_rss_only": True}}
            result = self._runner(self.store, profiles, datasets, client=client, mode=job["mode"], start=first, end=last,
                                  progress=lambda event: self._progress(run, event), cancelled=run.stop.is_set,
                                  today=today, **options)
            with self._lock:
                statuses = {entry["status"] for entry in run.datasets.values()
                            if not entry["dependency"] and entry["status"] != "initialized"}
            if statuses <= COMPLETE_DATASET:
                final_status, message = "complete", "任务完成。"
            elif statuses & (COMPLETE_DATASET | {"partial"}):
                final_status, message = "partial", "任务已结束，部分数据集有缺口。"
            else:
                final_status, message = "failed", "采集未能完成，请查看数据集进度。"
            if (not job.get("category") and not job.get("scheduled_categories")
                    and job["lane"] not in {HISTORY_BACKFILL, TABLE_REFRESH}
                    and isinstance(result, dict) and result.get("status") in {"complete", "partial", "failed", "cancelled"}):
                outcomes = {"complete": "任务完成。", "partial": "任务已结束，部分数据集有缺口。",
                            "failed": "采集未能完成，请查看数据集进度。", "cancelled": "任务已暂停，可使用同一范围续跑。"}
                final_status = result["status"]
                message = outcomes[final_status]
            if job["lane"] == TABLE_REFRESH and final_status == "complete":
                profile = self.profiles[job["dataset_id"]]
                if tracks_snapshot(profile):
                    observed = snapshot_observations(self.store, profile, [today]).get(today)
                    release = SNAPSHOT_RELEASE_TIMES.get(job["dataset_id"])
                    if not observed:
                        final_status, message = "partial", "刷新已结束，尚无覆盖全部分片的有效快照。"
                    elif release and now.time() >= release and observed < datetime.combine(today, release, LOCAL_ZONE):
                        final_status, message = "partial", "刷新已结束，发布后仍有分片未验证。"
                elif last:
                    stored = self.store.dataset_count_summaries(job["dataset_id"]).get(job["dataset_id"], {})
                    latest = _date_input(stored.get("max_date"))
                    if latest is None or latest < last:
                        final_status, message = "partial", "刷新请求已结束，目标日期的数据仍未入库。"
        except IngestCancelled:
            final_status, message = "cancelled", "任务已暂停，可继续修复。"
        except Exception as exc:
            final_status, message = "failed", f"任务发生错误（{type(exc).__name__}）。"
            fields = self._job_log_fields(job)
            fields["dataset_id"] = job.get("current_dataset") or fields["dataset_id"]
            self.ops_log.exception("job.crashed", exc, **fields,
                                   message=f"任务异常结束：{type(exc).__name__}: {exc}")
        finally:
            try:
                if client is not None and hasattr(client, "close"):
                    client.close()
            finally:
                try:
                    with self._lock:
                        self._admitted.discard(job["id"])
                        if job["id"] in self._waiting:
                            self._waiting.remove(job["id"])
                        self._slots.notify_all()
                        with self._deferred_writes():
                            self._finish_job(run, final_status, message)
                finally:
                    try:
                        self._flush_operations()
                    finally:
                        self._wake.set()

    def _admit(self, run):
        """Wait for a global job slot in launch order; False if the job was stopped while queued."""
        job = run.job
        with self._slots:
            try:
                while True:
                    if run.stop.is_set():
                        return False
                    if self._waiting[0] == job["id"] and len(self._admitted) < self._job_limit:
                        self._admitted.add(job["id"])
                        job["status"] = "running"
                        if job.get("queued_at"):
                            job["admitted_at"] = timestamp()
                        return True
                    if job["status"] != "queued":
                        self._mark_queued(job)
                    self._slots.wait(0.5)
            finally:
                if job["id"] in self._waiting:
                    self._waiting.remove(job["id"])
                self._slots.notify_all()

    def _mark_queued(self, job):
        job.update(status="queued", queued_at=timestamp())
        self.ops_log.emit("job.queued", "INFO", **self._job_log_fields(job),
                          message=f"同时运行的任务已达上限 {self._job_limit} 个，排队等待：{self._job_label(job)}")

    @property
    def _job_limit(self):
        return self.settings.value("max_concurrent_jobs")

    def _run_settings(self, run):
        return run.settings or self.settings.active()

    def _check_pool_capacity(self):
        """Warn when the MySQL pool this process started with is smaller than the table concurrency."""
        if self._custom_runner:
            return
        values = self.settings.active()
        capacity, demand = ops_settings.pool_capacity(values), ops_settings.pool_demand(values)
        if capacity < demand:
            message = (f"MySQL 采集连接池 {capacity} 条，小于并发需要的 {demand} 条"
                       f"（任务上限 {values['max_concurrent_jobs']} × 增量分类并发 "
                       f"{values['incremental_category_workers']} + {ops_settings.POOL_HEADROOM}），分片可能等连接超时")
            LOGGER.warning(message, extra=QUIET)
            self.ops_log.emit("config.pool_undersized", "WARN", kind="system", message=message,
                              detail={"capacity": capacity, "demand": demand})

    def _wide_slot_taken(self, run, dataset_id):
        """Incremental jobs share one set of wide-table slots and history jobs share another."""
        incremental = run.job["mode"] == "incremental"
        busy = sum(1 for key, owner in self._dataset_owners.items()
                   if key != dataset_id and (owner.job["mode"] == "incremental") == incremental
                   and wide_table(self.profiles.get(key, {}), self._run_settings(owner)))
        return busy >= self._run_settings(run)["wide_table_slots"]

    def _settings_risks(self, values):
        return ops_settings.risks(values, running=self.settings.startup, resources=ops_settings.machine_resources(),
                                  table_sizes=self._table_sizes)

    def settings_state(self):
        rows = self.settings.view()
        active = self.settings.active()
        for row in rows:
            if row["key"] in {"history_category_workers", "history_fetch_workers"}:
                applied = min(row["value"], active[row["key"].replace("history_", "incremental_")])
                if applied != row["value"]:
                    row["applied_value"] = applied
        resources = ops_settings.machine_resources()
        return {"settings": rows, "risks": self._settings_risks(self.settings.saved()), "resources": resources,
                "restart_pending": any(row["pending"] for row in rows),
                "discarded": list(self.settings.discarded)}

    def update_settings(self, values, *, user, confirm=False):
        """Save workbench values; risky combinations need ``confirm``. Running jobs keep their own snapshot."""
        overrides = self.settings.plan(values)
        before = {row["key"]: row for row in self.settings.view()}
        proposed = ops_settings.resolve(overrides)
        risks = self._settings_risks(proposed)
        if not confirm and any(risk["level"] == "warning" for risk in risks):
            return {**self.settings_state(), "saved": False, "risks": risks, "changes": []}
        self.settings.save(overrides)
        changes = []
        for row in self.settings.view():
            old = before[row["key"]]
            if (old["saved_value"], old["saved_source"]) == (row["saved_value"], row["saved_source"]):
                continue
            changes.append({"key": row["key"], "label": row["label"], "env": row["env"],
                            "old": old["saved_value"], "old_source": old["saved_source"],
                            "new": row["saved_value"], "new_source": row["saved_source"], "restart": row["restart"]})
        if changes:
            summary = "；".join(f"{item['label']} {item['old']} → {item['new']}" for item in changes)
            self.ops_log.emit("config.changed", "INFO", kind="config", message=f"{user} 修改了采集参数：{summary}",
                              detail={"user": user, "changes": changes,
                                      "warnings": [risk["code"] for risk in risks if risk["level"] == "warning"]})
            with self._slots:
                self._slots.notify_all()
        return {**self.settings_state(), "saved": True, "changes": changes}

    @contextmanager
    def _hold_dataset(self, run, dataset_id, should_stop):
        """Run one table in one job at a time; reuse a dependency another job just refreshed."""
        entry = run.datasets.get(dataset_id)
        dependency = entry is None or entry["dependency"]
        wide = wide_table(self.profiles.get(dataset_id, {}), self._run_settings(run))
        decision = None
        with self._slots:
            while True:
                if should_stop():
                    decision = "cancelled", "任务已停止"
                    break
                owner = self._dataset_owners.get(dataset_id)
                if owner is None or owner is run:
                    fresh = self._dataset_fresh.get(dataset_id)
                    if (dependency and run.job["mode"] == "incremental" and fresh is not None
                            and fresh[1] != run.job["id"] and fresh[2] == datetime.now(LOCAL_ZONE).date()
                            and monotonic() - fresh[0] <= DEPENDENCY_REUSE_SECONDS):
                        decision = "complete", "依赖表刚由其他任务更新，本次沿用"
                        break
                    if not (wide and self._wide_slot_taken(run, dataset_id)):
                        break
                else:
                    owner_entry = owner.datasets.get(dataset_id)
                    if owner.job["mode"] != "incremental" and owner_entry is not None and not owner_entry["dependency"]:
                        label = self._job_label(owner.job)
                        decision = (("complete", f"依赖表正在「{label}」中采集，本次沿用库里已有数据") if dependency else
                                    ("blocked", f"该表正在「{label}」中采集，本次跳过，结束后再采"))
                        break
                self._slots.wait(0.5)
            if decision is None:
                self._dataset_owners[dataset_id] = run
        try:
            yield decision
        finally:
            if decision is None:
                with self._slots:
                    if self._dataset_owners.get(dataset_id) is run:
                        del self._dataset_owners[dataset_id]
                    if entry is not None and run.job["mode"] == "incremental" and entry["status"] in COMPLETE_DATASET:
                        self._dataset_fresh[dataset_id] = monotonic(), run.job["id"], datetime.now(LOCAL_ZONE).date()
                    self._slots.notify_all()

    def _finish_job(self, run, final_status, message):
        job = run.job
        try:
            if run.stop.is_set():
                if self._shutdown.is_set():
                    final_status, message = "interrupted", "服务中断，已提交的分片保留。"
                else:
                    final_status, message = "cancelled", "任务已暂停，可使用同一范围续跑。"
                if job.get("codes"):
                    message += "续跑时填同一代码清单。"
                if job["lane"] == dashboard_check.LANE:
                    message = "任务已停止，已写入的数据保留，请重新检测。"
            for entry in run.datasets.values():
                if entry["status"] in {"queued", "running"}:
                    entry["status"] = "unstarted" if entry["status"] == "queued" else final_status
            job.update(status=final_status, message=message, finished_at=timestamp(), current_dataset=None)
            calendars = {p["calendar"] for p in self._table_policies.values() if p["calendar"]}
            self._status_cache.invalidate(calendar=bool(calendars.intersection(run.datasets)))
            job_state = self._job_state(run)
            record = next(item for item in self._history if item["id"] == job["id"])
            record.update(job)
            if job["lane"] == dashboard_check.LANE:
                # The potentially large list belongs only to the latest target-specific report.
                record.pop("recent", None)
            if (job.get("is_full") or job.get("category") or job.get("scheduled_categories")
                    or job.get("dataset_id") or job.get("group")):
                record["categories"] = job_state["categories"]
            if job.get("dataset_id") or job.get("group") or job.get("table_targets"):
                record["datasets"] = job_state["datasets"]
            self._log_job_finished(job_state)
            self._write_op("job_history", self._history)
            self._persist_job_views(job_state)
            if job.get("is_full"):
                self._remember_initialized_categories(
                    self._completed_initializations(job_state, self._full_history_categories())
                )
            if job["trigger"] == "schedule":
                self._schedule.update(last_status=final_status, last_message=message)
                if final_status == "interrupted":
                    self._schedule["last_target"] = None
                self._write_op("schedule", self._schedule)
        except Exception as exc:
            self.ops_log.exception("job.persist_failed", exc, **self._job_log_fields(job),
                                   message=f"任务收尾更新状态失败：{type(exc).__name__}: {exc}")
        finally:
            if job["status"] in ACTIVE:
                job.update(status=final_status, message=message, finished_at=job.get("finished_at") or timestamp())
            if job["lane"] == TABLE_REFRESH:
                self._runs.pop((TABLE_REFRESH, job["dataset_id"]), None)

    def _incremental_profiles(self):
        return {key: profile for key, profile in self.profiles.items() if runnable(profile, "incremental")}

    def _legacy_table_rows(self, categories=None):
        for category, plan in self._plans_for_display().items():
            if category == US_FINANCIAL_WEEKLY or (categories is not None and category not in categories):
                continue
            scope = self._category_scope(category, plan)
            scope = [key for key in scope if not self.profiles[key].get("fund_review")]
            if not scope:
                continue
            effective = self._effective_category_plan(category, plan, scope)
            run = self._category_plans["runs"].get(category, {})
            yield plan | run | {"datasets": scope, "time": plan["time"], "last_target": effective["last_target"],
                                "default_time": self._default_category_plan(category)["time"]}

    def _inherited_table_schedules(self, categories=None):
        return inherit_table_plans(self._incremental_profiles(), self._legacy_table_rows(categories))

    def _save_table_schedules(self, state):
        self._write_op(TABLE_SCHEDULE_OPERATION, state)
        self._table_schedule = state

    def _sync_legacy_table_settings(self, categories=None):
        if self._table_schedule is not None:
            updated = self._inherited_table_schedules(categories)
            scopes = self._schedule_datasets()
            affected = {key for category in scopes if category != US_FINANCIAL_WEEKLY
                        and (categories is None or category in categories) for key in scopes[category]}
            plans = self._table_schedule["plans"].copy()
            for key in affected:
                current = plans.get(key, {})
                if not current.get("explicit"):
                    plans[key] = current | updated["plans"].get(key, DEFAULT_TABLE_PLAN)
            self._save_table_schedules(self._table_schedule | {"plans": plans})

    def _table_schedule_config(self, dataset_id, state=None):
        state = self._table_schedule if state is None else state
        plan = (state or {}).get("plans", {}).get(dataset_id, DEFAULT_TABLE_PLAN)
        policy = self._table_policies[dataset_id]
        effective = max(plan.get("time") or policy["default_time"], policy.get("earliest_time") or "00:00")
        return policy | plan | {"time": effective, "configured_time": plan.get("time")}

    def set_table_schedule(self, *, dataset_id, enabled, time=None):
        if not runnable(self.profiles.get(dataset_id, {}), "incremental"):
            raise ValueError("该表暂无可用的增量采集配置")
        self._validate_schedule(enabled, time if time is not None else "00:00")
        with self._lock:
            self.query_store()
            state = self._table_schedule if self._table_schedule is not None else self._inherited_table_schedules()
            previous = state["plans"].get(dataset_id, DEFAULT_TABLE_PLAN)
            plan = self._configured_plan(previous, enabled, time) | {"explicit": True}
            self._save_table_schedules(state | {"plans": state["plans"] | {dataset_id: plan}})
            self._wake.set()

    def _table_job_category(self, dataset_id):
        if dataset_id in US_DAILY_IDS:
            return US_DAILY
        if dataset_id in US_FINANCIAL_IDS:
            return US_FINANCIAL
        return self.profiles[dataset_id].get("category", "其他")

    def _launch_table_jobs(self, targets, lane, *, manual=False):
        groups = {key: self._table_job_category(key) for key in targets}
        category = next(iter(groups.values())) if len(set(groups.values())) == 1 else None
        scheduled = {} if manual else {groups[key]: value[:10] for key, value in targets.items()}
        snapshot_times = {key: datetime.combine(_date_input(day), clock_time.fromisoformat(
            self._table_schedule_config(key)["time"]), LOCAL_ZONE).isoformat()
            for key, day in targets.items() if day and tracks_snapshot(self.profiles[key])}
        return self._launch("incremental", self._with_dependencies(targets), None, None,
                            "table_manual" if manual else "table_schedule", category=category,
                            scheduled_categories=scheduled, display_scope=targets, display_groups=groups,
                            lane=lane, table_targets=targets, snapshot_times=snapshot_times)

    def start_table_job(self, *, dataset_id):
        if not runnable(self.profiles.get(dataset_id, {}), "incremental"):
            raise ValueError("该表暂无可用的增量采集配置")
        with self._lock:
            self.query_store()
            if self._table_schedule is None:
                self._save_table_schedules(self._inherited_table_schedules())
            lane = _category_lane(self._table_job_category(dataset_id))
            return self._launch_table_jobs({dataset_id: None}, lane, manual=True)

    def start_table_jobs(self, *, dataset_ids):
        """Manually update many tables: one job per lane, admitted and table-locked like a scheduled batch."""
        selected = list(dict.fromkeys(dataset_ids))
        if not selected:
            raise ValueError("请至少选择一张数据表")
        if len(selected) > TABLE_BATCH_LIMIT:
            raise ValueError(f"一次最多提交 {TABLE_BATCH_LIMIT} 张表")
        unknown = [key for key in selected if not runnable(self.profiles.get(key, {}), "incremental")]
        if unknown:
            raise ValueError(f"以下数据表暂无可用的增量采集配置：{', '.join(unknown[:10])}")
        with self._lock:
            self.query_store()
            if self._table_schedule is None:
                self._save_table_schedules(self._inherited_table_schedules())
            lanes, skipped = {}, []
            for key in selected:
                lane = _category_lane(self._table_job_category(key))
                busy = self._conflicting_run(lane, set(), {key}, independent=True)
                if busy is None:
                    lanes.setdefault(lane, {})[key] = None
                    continue
                running = busy.datasets.get(key, {}).get("dependency") is False
                skipped.append({"dataset_id": key, "reason": "该表已在运行或排队" if running
                                else f"{'快' if lane == FAST_INCREMENTAL else '慢'}任务通道正忙：{self._job_label(busy.job)}"})
            jobs, errors = [], []
            for lane, targets in lanes.items():
                try:
                    jobs.append(self._launch_table_jobs(targets, lane, manual=True))
                except (RuntimeError, ValueError) as error:
                    errors.append(error)
                    skipped.extend({"dataset_id": key, "reason": str(error)} for key in targets)
            if not jobs:
                if errors:
                    raise errors[0]
                raise RuntimeError("所选数据表都已在运行或排队，没有提交新的任务")
            started = [key for job in jobs for key in job["table_targets"]]
            self.ops_log.emit("job.batch_submitted", "INFO", kind="job", trigger="table_manual",
                              message=f"批量立即更新：提交 {len(started)} 张表，跳过 {len(skipped)} 张",
                              detail={"jobs": [job["id"] for job in jobs], "datasets": started[:200],
                                      "skipped": skipped[:200]})
            return {"jobs": jobs, "started": started, "skipped": skipped}

    def _persist_table_runs(self, job, *, tables=None):
        state = self._table_schedule or self._inherited_table_schedules()
        runs = state["runs"].copy()
        results = {row["dataset_id"]: row for row in job.get("datasets", ())}
        for key, target in job["table_targets"].items():
            if (tables is not None and key not in tables) or not runnable(self.profiles.get(key, {}), "incremental"):
                continue
            previous = runs.get(key, {})
            if previous.get("id") == job["id"]:
                continue
            result = results.get(key, {})
            status = result.get("status", job["status"])
            if status in ACTIVE | {"queued", "unstarted"} or job["status"] in {"interrupted", "cancelled"} and status not in COMPLETE_DATASET:
                status = job["status"]
            last_target = previous.get("last_target")
            attempts = previous.get("attempts", 0)
            if target is not None and status != "interrupted":
                attempts = attempts + 1 if target == last_target else 1
                last_target = target
            started_at = result.get("started_at", job["started_at"] if result else None)
            runs[key] = {"id": job["id"], "last_target": last_target, "attempts": attempts,
                         "last_status": status, "last_message": result.get("message") or job["message"],
                         "last_started_at": started_at or previous.get("last_started_at"),
                         "last_progress_at": result.get("last_progress_at") or previous.get("last_progress_at"),
                         "last_finished_at": job["finished_at"],
                         "last_trigger": job["trigger"]}
            metrics = result.get("metrics") or {}
            if self.profiles[key].get("fund_module") and status in ("partial", "failed"):
                # Only suppress the same slot's automatic replay when the sweep
                # finished and all issues need new disclosures or corrected data.
                settled = sum(result.get(field) or 0 for field in ("completed", "skipped", "failed"))
                settled += metrics.get("pending_partitions", 0) + metrics.get("identity_partitions", 0)
                if settled and settled == result.get("planned") and metrics.get("transient_failures") == 0:
                    runs[key]["await_new_data"] = True
        if runs != state["runs"]:
            self._save_table_schedules(state | {"runs": runs})

    def set_schedule(self, *, enabled, time, datasets=None):
        self._validate_schedule(enabled, time)
        with self._lock:
            self.query_store()
            selected = self._selected(datasets, "incremental") if datasets is not None else self._schedule.get("datasets")
            if enabled and selected == []:
                raise ValueError("请重新选择计划要采集的数据集")
            plan = self._configured_plan(self._schedule, enabled, time) | {"datasets": selected}
            self._write_op("schedule", plan)
            self._schedule = plan
            if self._category_plans["plans"] is not None:
                self._save_category_plans(self._category_plans | {"plans": self._inherited_category_plans()})
            self._sync_legacy_table_settings()
            self._wake.set()
            return self._schedule_state(datetime.now(LOCAL_ZONE), self._schedule)

    @staticmethod
    def _validate_schedule(enabled, time):
        if not isinstance(enabled, bool) or not isinstance(time, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", time):
            raise ValueError("请输入 00:00 至 23:59 的计划时间")

    @staticmethod
    def _configured_plan(plan, enabled, time):
        since = plan.get("enabled_since")
        if enabled and (not plan["enabled"] or time != plan["time"]):
            since = timestamp()
        return plan | {"enabled": enabled, "time": time, "enabled_since": since}

    def _schedule_datasets(self):
        scopes = self._category_datasets.copy()
        us = scopes.get(US_CATEGORY, ())
        daily = [key for key in us if key in US_DAILY_IDS]
        financial = [key for key in us if key in US_FINANCIAL_IDS]
        if daily or financial:
            scopes.pop(US_CATEGORY)
        if daily:
            scopes[US_DAILY] = daily
        if financial:
            scopes[US_FINANCIAL] = financial
            scopes[US_FINANCIAL_WEEKLY] = financial
        return scopes

    @staticmethod
    def _default_category_plan(category):
        return DEFAULT_SCHEDULE | {"time": US_PLAN_TIMES.get(category, DEFAULT_SCHEDULE["time"])}

    def _split_us_plan(self, category, plan, scope):
        selected = plan.get("datasets")
        datasets = [key for key in scope if key in selected] if selected is not None else None
        return self._default_category_plan(category) | {
            "enabled": plan["enabled"] and (datasets is None or bool(datasets)),
            "enabled_since": plan.get("enabled_since"), "datasets": datasets,
        }

    def _inherited_category_plans(self):
        selected = self._schedule.get("datasets")
        scoped = set(selected) if selected is not None else None
        plans = {}
        for category, datasets in self._schedule_datasets().items():
            inherited = [dataset for dataset in datasets if scoped is None or dataset in scoped]
            plans[category] = self._default_category_plan(category)
            if inherited:
                if category in US_PLAN_TIMES:
                    plans[category] = self._split_us_plan(category, self._schedule, datasets)
                else:
                    plans[category].update(self._schedule, datasets=inherited if scoped is not None else None)
        return plans

    def _plans_for_display(self):
        inherited = self._inherited_category_plans()
        if self._category_plans["plans"] is None:
            return inherited
        saved = self._category_plans["plans"]
        scopes = self._schedule_datasets()
        return {category: (saved[category] if category in saved else
                           self._split_us_plan(category, saved[US_CATEGORY], scopes[category])
                           if category in US_PLAN_TIMES and US_CATEGORY in saved else self._default_category_plan(category))
                for category in inherited}

    def _category_scope(self, category, plan=None):
        scopes = self._schedule_datasets()
        if category == US_CATEGORY and US_DAILY in scopes:
            category = US_DAILY
        if category not in scopes:
            raise ValueError("该分类暂无可自动采集的数据集")
        if plan is None:
            plan = self._plans_for_display()[category]
        allowed = scopes[category]
        selected = plan.get("datasets")
        if selected is None:
            return allowed.copy()
        return [dataset for dataset in allowed if dataset in selected]

    def set_category_schedule(self, *, category, enabled, time):
        self._validate_schedule(enabled, time)
        with self._lock:
            self.query_store()
            if category == US_CATEGORY and US_DAILY in self._schedule_datasets():
                category = US_DAILY
            if enabled and category == US_DAILY and time < US_PLAN_TIMES[US_DAILY]:
                raise ValueError(f"美股日线请安排在北京时间 {US_PLAN_TIMES[US_DAILY]} 或之后")
            scope = self._category_scope(category)
            plans = self._plans_for_display()
            if not scope:
                plans[category] = plans[category] | {"datasets": None}
            plans[category] = self._configured_plan(plans[category], enabled, time)
            self._save_category_plans(self._category_plans | {"plans": plans})
            self._sync_legacy_table_settings({category})
            self._wake.set()
            incumbent = self._conflicting_run(_category_lane(category), {category}, set(self._category_scope(category, plans[category])))
            incremental = self._job_state(incumbent)
            return self._category_state(category, plans[category], datetime.now(LOCAL_ZONE), incremental)

    def _target(self, now, plan):
        return datetime.combine(now.date(), clock_time.fromisoformat(plan["time"]), LOCAL_ZONE)

    def _due(self, now, target, plan):
        since = plan.get("enabled_since")
        last_target = plan.get("last_target") or ""
        return (now >= target and last_target < table_target_key(target, plan)
                and (not since or datetime.fromisoformat(since.replace("Z", "+00:00")) <= target))

    def _due_category_target(self, now, plan):
        target = self._target(now, plan)
        weekdays = plan.get("weekdays")
        if now < target and (weekdays or plan.get("enabled_since")):
            target -= timedelta(days=1)
        while weekdays and target.weekday() not in weekdays:
            target -= timedelta(days=1)
        return target if plan["enabled"] and self._due(now, target, plan) else None

    def _next_category_target(self, now, plan):
        target = self._target(now, plan)
        if target <= now:
            target += timedelta(days=1)
        weekdays = plan.get("weekdays")
        while weekdays and target.weekday() not in weekdays:
            target += timedelta(days=1)
        return target

    def _schedule_state(self, now, plan):
        if plan["enabled"]:
            plan = self._release_aligned_plan(plan, self._selected(plan.get("datasets"), "incremental"))
        result = deepcopy(plan)
        target = self._target(now, plan)
        due = self._due(now, target, plan)
        next_run = target + timedelta(days=int(now >= target and not due))
        result.update(timezone=LOCAL_ZONE.key, next_run=next_run.isoformat() if result["enabled"] else None)
        if result["enabled"] and due and not self._token:
            result.update(last_status="waiting_token", last_message="当前到期任务等待设置 Tushare Token。")
        return result

    def _release_aligned_plan(self, plan, scope):
        cutoff = clock_time.fromisoformat(plan["time"])
        for dataset_id in scope:
            profile = profile_for_mode(self.profiles[dataset_id], "incremental")
            for release in (*incremental_release_times(profile), SNAPSHOT_RELEASE_TIMES.get(dataset_id)):
                if release is not None:
                    cutoff = max(cutoff, release)
        return plan | {"time": cutoff.strftime("%H:%M")}

    def _effective_category_plan(self, category, plan, scope):
        if plan["enabled"]:
            plan = self._release_aligned_plan(plan, scope)
        run = self._category_plans["runs"].get(category, {})
        targets = [value for value in (plan.get("last_target"), run.get("last_target")) if value is not None]
        weekly = category == US_FINANCIAL_WEEKLY
        weekdays = [5] if weekly else None
        if category == US_FINANCIAL and self._plans_for_display().get(US_FINANCIAL_WEEKLY, {}).get("enabled"):
            # The weekly plan covers the daily reporting window on Saturdays.
            weekdays = [0, 1, 2, 3, 4, 6]
        return plan | {"last_target": max(targets, default=None), "lane": _category_lane(category),
                       "cadence": "weekly" if weekly else "daily", "weekdays": weekdays}

    def _category_state(self, category, plan, now, job):
        run = self._category_plans["runs"].get(category, {})
        scope = self._category_scope(category, plan)
        effective = self._effective_category_plan(category, plan, scope)
        state = deepcopy(effective) | {
            "category": category, "datasets_total": len(scope),
            "last_finished_at": run.get("last_finished_at"), "last_trigger": run.get("last_trigger"),
            "progress": run.get("progress"), "queued": False, "timezone": LOCAL_ZONE.key,
            "start_blocked": self._conflicting_run(effective["lane"], {category}, set(scope)) is not None,
            "next_run": self._next_category_target(now, effective).isoformat() if plan["enabled"] else None,
        }
        if run:
            state.update({field: run.get(field, state.get(field)) for field in ("last_started_at", "last_status", "last_message")})
        target = self._due_category_target(now, effective)
        active = job is not None and job["status"] in ACTIVE
        scheduled = job.get("scheduled_categories", {}) if active else {}
        progress = next((group for group in job["categories"] if group["name"] == category), None) if active else None
        owns_job = progress is not None
        if target is not None:
            state.update(next_run=target.isoformat(), queued=bool(self._token and not owns_job))
            if not self._token:
                state.update(last_status="waiting_token", last_message="当前到期任务等待设置 Tushare Token。")
        if owns_job:
            state["active_job_id"] = job["id"]
            status = job["status"]
            if progress and status == "running":
                status = progress["status"]
            state.update(last_started_at=job["started_at"], last_finished_at=None, last_status=status,
                         last_message=job["message"], last_trigger=job["trigger"], progress=progress)
            dependency = job.get("current_dependency") if job.get("category") == category else None
            if dependency and job["status"] != "stopping":
                state["last_message"] = f"正在同步采集依赖：{dependency}。"
            if category in scheduled or job.get("scheduled_target"):
                next_run = self._next_category_target(now, effective)
                state["next_run"] = next_run.isoformat() if plan["enabled"] else None
        return state

    def _calendar_keys(self, state):
        return {(policy["calendar"], policy["exchange"])
                for key, plan in state["plans"].items() if plan["enabled"]
                and (policy := self._table_policies.get(key)) and policy["calendar"]}

    def _schedule_calendars(self, now, *, require_token):
        """Load the calendar before entering the scheduler's critical section."""
        with self._lock:
            if (self._shutdown.is_set() or self.store is None or self._table_schedule is None
                    or (require_token and (not self._token or self._repair_active()))):
                return None
            cache = self._status_cache.calendars
            keys = self._calendar_keys(self._table_schedule)
            if cache.current.covers(now.date(), keys):
                return cache
            store = self.store._acquire_borrow()
            target = self.target_id()
        try:
            with self._time_status_reads("schedule", target):
                cache.ensure(store, now.date(), keys)
            return cache
        finally:
            store._release_ref(suppress_errors=True)

    def _calendar_ready(self, cache, now):
        # The target, plans or calendar data may have changed during the read.
        return (cache is self._status_cache.calendars
                and cache.current.covers(now.date(), self._calendar_keys(self._table_schedule)))

    def _table_retry_at(self, now, plan, run, target):
        if (not target or run.get("await_new_data") or run.get("last_target") != table_target_key(target, plan)
                or run.get("last_status") not in TABLE_RETRY_STATUSES
                or run.get("attempts", 0) != 1 or not run.get("last_finished_at")
                or not self._due(now, target, plan | {"last_target": None})):
            return None
        return datetime.fromisoformat(run["last_finished_at"].replace("Z", "+00:00")) + TABLE_RETRY_DELAY

    def _table_due(self, now, plan, run, session_open):
        if not plan["enabled"]:
            return None, None
        target = table_schedule_target(now, plan["time"], plan, session_open=session_open)
        if target is None:
            return None, None
        last_target = max(plan.get("last_target") or "", run.get("last_target") or "")
        if self._due(now, target, plan | {"last_target": last_target}):
            return target, None
        retry_at = self._table_retry_at(now, plan, run, target)
        return (target, None) if retry_at and now >= retry_at else (None, retry_at)

    def _table_schedule_rows(self, now, jobs, state):
        weekly, weekly_plan = self._weekly_recheck(state)
        active = {key: (job, item) for job in jobs if job["mode"] == "incremental" and job["status"] in ACTIVE
                  for item in job["datasets"] if not item["dependency"] for key in (item["dataset_id"],)}
        sessions = self._status_cache.calendars.current
        session_open = sessions.is_open
        rows = []
        for key, profile in self._incremental_profiles().items():
            plan = self._table_schedule_config(key, state)
            run = state["runs"].get(key, {})
            lane = _category_lane(self._table_job_category(key))
            row = plan | run | {"dataset_id": key, "title": profile.get("title", key), "category": profile["category"],
                                "lane": lane, "start_blocked": self._conflicting_run(lane, set(), {key}, independent=True)
                                is not None, "timezone": LOCAL_ZONE.key, "queued": False, "next_run": None}
            # A cold or expired cache must not make a holiday look like a due job.
            pending = bool(plan["enabled"] and plan["calendar"] and not sessions.covers(
                now.date(), {(plan["calendar"], plan["exchange"])}))
            row["calendar_pending"] = pending
            due, retry_at = (None, None) if pending else self._table_due(now, plan, run, session_open)
            target = due
            if plan["enabled"] and not pending:
                target = due or table_schedule_target(now, plan["time"], plan, next_run=True, session_open=session_open)
                if retry_at:
                    target = min(target, retry_at) if target else retry_at
            if key in weekly:
                recheck = self._due_category_target(now, weekly_plan) or self._next_category_target(now, weekly_plan)
                row["weekly_recheck"] = recheck.isoformat()
                target = min(target, recheck) if target else recheck
            row["next_run"] = target.isoformat() if target else None
            if key in active:
                job, item = active[key]
                status = item["status"] if job["status"] == "running" else job["status"]
                row.update(active_job_id=job["id"], last_status=status,
                           last_started_at=item.get("started_at") or run.get("last_started_at"),
                           last_progress_at=item.get("last_progress_at") or run.get("last_progress_at"),
                           last_message=item.get("message") or job["message"])
                if job.get("table_targets", {}).get(key) and plan["enabled"] and not pending:
                    upcoming = table_schedule_target(now, plan["time"], plan, next_run=True, session_open=session_open)
                    row["next_run"] = upcoming.isoformat() if upcoming else None
            elif due:
                row["queued"] = bool(self._token)
                if not self._token:
                    row.update(last_status="waiting_token", last_message="当前到期任务等待设置 Tushare Token。")
            status = "queued" if row["queued"] else row.get("last_status")
            row["run_state"] = table_run_state(run.get("last_status") if status == "waiting_token" else status)
            rows.append(row)
        return rows

    def _weekly_recheck(self, state):
        plans = self._plans_for_display()
        weekly_plan = plans.get(US_FINANCIAL_WEEKLY)
        if not weekly_plan or not weekly_plan["enabled"]:
            return (), None
        weekly = [key for key in self._category_scope(US_FINANCIAL_WEEKLY, weekly_plan)
                  if not (state["plans"].get(key, {}).get("explicit") and not state["plans"][key]["enabled"])]
        return weekly, self._effective_category_plan(US_FINANCIAL_WEEKLY, weekly_plan, weekly)

    def _check_table_schedules(self, now):
        weekly, weekly_plan = self._weekly_recheck(self._table_schedule)
        weekly_target = self._due_category_target(now, weekly_plan) if weekly else None
        if weekly_target and not self._conflicting_run(SLOW_INCREMENTAL, {US_FINANCIAL_WEEKLY}, set(weekly)):
            self._launch_categories({US_FINANCIAL_WEEKLY: weekly}, "category_schedule",
                                    scheduled_categories={US_FINANCIAL_WEEKLY: weekly_target.date().isoformat()})
        session_open = self._status_cache.calendars.current.is_open
        ready = {FAST_INCREMENTAL: {}, SLOW_INCREMENTAL: {}}
        for key, config in self._table_schedule["plans"].items():
            if not config["enabled"] or not runnable(self.profiles.get(key, {}), "incremental"):
                continue
            plan = self._table_schedule_config(key)
            run = self._table_schedule["runs"].get(key, {})
            due, _ = self._table_due(now, plan, run, session_open)
            if due is None or (key in weekly and due.weekday() == 5):
                continue
            lane = _category_lane(self._table_job_category(key))
            if not self._conflicting_run(lane, set(), {key}, independent=True):
                ready[lane][key] = table_target_key(due, plan)
        for lane, targets in ready.items():
            if targets:
                self._launch_table_jobs(targets, lane)

    def _watch_schedule(self):
        with self._log_bind(kind="schedule"):
            while not self._shutdown.is_set():
                try:
                    with self._deferred_writes():
                        self._check_schedule()
                    self._flush_operations(attempts=1)
                except Exception as exc:
                    LOGGER.warning("Incremental schedule check failed (%s)", type(exc).__name__, extra=QUIET)
                    self.ops_log.exception("schedule.check_failed", exc, kind="schedule",
                                           message=f"定时计划检查失败，本轮没有触发任务：{type(exc).__name__}: {exc}")
                if monotonic() - self._freshness_logged_at >= FRESHNESS_LOG_INTERVAL:
                    self._freshness_logged_at = monotonic()
                    self._scheduled_freshness_check()
                if monotonic() - self._alerts_checked_at >= ALERT_CHECK_INTERVAL:
                    self._alerts_checked_at = monotonic()
                    self._check_alerts()
                self._wake.wait(10)
                self._wake.clear()

    def _scheduled_freshness_check(self):
        with self._lock:
            if self._shutdown.is_set() or self.store is None or self._active_runs():
                return
        try:
            self.freshness_report()
        except Exception as exc:
            self.ops_log.exception("freshness.check_failed", exc, level="WARN", kind="freshness",
                                   message=f"定时检查更新日期失败：{type(exc).__name__}: {exc}")

    def _log_freshness(self, report):
        """Record tables whose freshness changed since the last full report."""
        stale = {row["dataset_id"]: row for row in report["stale_tables"]}
        stale.update({row["dataset_id"]: row for row in report["snapshot_tables"] if row.get("status") == "stale"})
        unknown = {row["dataset_id"] for row in report["unknown_tables"]}
        now = datetime.now(timezone.utc)
        with self._lock:
            seen = self._stale_since.get(self.target_id(), {})
            previous = set(seen)
            self._stale_since[self.target_id()] = {dataset_id: seen.get(dataset_id, now) for dataset_id in stale}
        for dataset_id in sorted(set(stale) - previous):
            row = stale[dataset_id]
            self.ops_log.emit(
                "freshness.stale", "WARN", kind="freshness", dataset_id=dataset_id, category=row.get("category"),
                status="stale", message=f"{row.get('title') or dataset_id} 数据已过期：{row.get('reason') or ''}",
                detail={key: row.get(key) for key in ("max_date", "expected_date", "last_snapshot_date",
                                                      "last_snapshot_at", "expected_at", "basis")},
            )
        for dataset_id in sorted(previous - set(stale) - unknown):
            self.ops_log.emit("freshness.recovered", "INFO", kind="freshness", dataset_id=dataset_id, status="fresh",
                              message=f"{dataset_id} 已恢复为最新")

    def _overdue_schedules(self, now):
        """None means no reliable check was possible. Only [] resolves all missed schedules."""
        calendars = self._schedule_calendars(now, require_token=False)
        with self._lock:
            if self._shutdown.is_set() or self.store is None:
                return None
            reason = ("未设置 Tushare Token。" if not self._token
                      else "补齐任务正在运行。" if self._repair_active() else "")
            active = {key for run in self._active_runs() for key in run.datasets}
            overdue = []
            if self._table_schedule is not None:
                if not self._calendar_ready(calendars, now):
                    return None
                weekly, _ = self._weekly_recheck(self._table_schedule)
                session_open = self._status_cache.calendars.current.is_open
                for key, config in self._table_schedule["plans"].items():
                    if key in active or not config["enabled"] or not runnable(self.profiles.get(key, {}), "incremental"):
                        continue
                    due, _ = self._table_due(now, self._table_schedule_config(key),
                                             self._table_schedule["runs"].get(key, {}), session_open)
                    if due is not None and not (key in weekly and due.weekday() == 5):
                        overdue.append((key, due, reason, {"dataset_id": key}))
            elif self._category_plans["plans"] is not None:
                for category, plan in self._plans_for_display().items():
                    try:
                        scope = self._category_scope(category, plan)
                    except ValueError:
                        continue
                    if not scope or active & set(scope):
                        continue
                    due = self._due_category_target(now, self._effective_category_plan(category, plan, scope))
                    if due is not None:
                        overdue.append((category, due, reason, {"category": category}))
            return overdue

    def _check_alerts(self):
        try:
            with self._lock:
                workspace = self._status_cache
                target = self.target_id()
            overdue = self._overdue_schedules(datetime.now(LOCAL_ZONE))
            with self._lock:
                if overdue is None or workspace is not self._status_cache:
                    return
                stale = dict(self._stale_since.get(target, {}))
            self.alerts.check(target_id=target, overdue=overdue, stale_since=stale)
        except Exception as exc:
            LOGGER.warning("Alert check failed (%s)", type(exc).__name__, extra=QUIET)
            self.ops_log.exception("alert.check_failed", exc, level="WARN", kind="system",
                                   message=f"告警检查失败：{type(exc).__name__}: {exc}")

    def acknowledge_alerts(self, alert_id=None, *, user):
        return self.alerts.acknowledge(alert_id, user=user, target_id=self.target_id())

    def _reset_realtime(self):
        if self._realtime_enabled:
            self._realtime_generation += 1
            self._realtime_state = {"status": "waiting", "datasets": []}
            self._realtime_wake.set()

    def refresh_realtime(self):
        with self._lock:
            if self._shutdown.is_set() or not self._realtime_enabled:
                raise RuntimeError("实时同步未启用")
            if self.store is None or not self._token:
                raise RuntimeError("请先连接目标数据库并设置 Tushare Token")
            if self._realtime_state["status"] in {"queued", "running"}:
                raise RuntimeError("已有实时刷新任务在运行或排队")
            run_id = uuid4().hex
            self._realtime_state.update(status="queued", trigger="manual", message=None, run_id=run_id)
            self._realtime_wake.set()
            return {"id": run_id}

    def _watch_realtime(self):
        WORKBENCH_JOB.set(True)
        initialized_store = None
        participation = Participation()
        tracker = TrackerCurveSync(self.profiles[TRACKER_CURVE])
        calendar_window = None
        calendar_attempts = {}
        flows = FlowPoll()
        regular_due, regular_generation = 0, None
        while not self._shutdown.is_set():
            with self._lock:
                if self._shutdown.is_set():
                    return
                self._realtime_wake.clear()
                store = self.store._acquire_borrow() if self.store is not None and self._token else None
                token, generation = self._token, self._realtime_generation
                manual = self._realtime_state["status"] == "queued"
                cycle = self._realtime_state["run_id"] if manual else uuid4().hex
            if store is None:
                self._realtime_wake.wait(REALTIME_INTERVAL)
                continue

            start = monotonic()
            # An intermediate flow poll must not reschedule the two-minute quote and ETF jobs.
            flow_only = not manual and generation == regular_generation and start < regular_due
            if not flow_only:
                regular_due, regular_generation = start + REALTIME_INTERVAL, generation
            flow_session = False
            ops_log.enter(log=self.ops_log, run_id=cycle, trigger="manual" if manual else "automatic", source=None)

            def cancelled():
                return self._shutdown.is_set() or self._realtime_generation != generation

            def schedule(now):
                scopes, missing = (None, ()) if manual else realtime_schedule(store, now)
                slots = tracker.due(store, now, generation, manual, scopes)
                if slots is None and not manual and "trade_cal" not in missing:
                    missing = (*missing, "trade_cal")
                return scopes, missing, slots

            client = None
            try:
                now = datetime.now(LOCAL_ZONE)
                scopes, missing_calendars, curve_slots = ({}, (), 0) if flow_only else schedule(now)
                window = (generation, now.date())
                if calendar_window != window:
                    calendar_window = window
                    calendar_attempts.clear()
                calendars = [key for key in missing_calendars
                             if start - calendar_attempts.get(key, float("-inf")) >= REALTIME_CALENDAR_RETRY]
                if calendars and not cancelled():
                    calendar_attempts.update(dict.fromkeys(calendars, start))
                    client = self._realtime_client_factory(token, start + self._realtime_budget)
                    try:
                        run_ingestion(store, self.profiles, calendars, client=client, mode="history",
                                      start=now.date() - timedelta(days=1), end=now.date() + timedelta(days=4),
                                      today=now.date(), cancelled=cancelled, category_workers=3)
                    except (SQLAlchemyError, OSError, RuntimeError) as exc:
                        LOGGER.warning("Realtime calendar refresh failed (%s)", type(exc).__name__, extra=QUIET)
                        self.ops_log.exception("realtime.calendar_failed", exc, level="WARN", kind="realtime",
                                               message=f"实时循环同步交易日历失败（{', '.join(calendars)}）："
                                                       f"{type(exc).__name__}: {exc}")
                    now = datetime.now(LOCAL_ZONE)
                    scopes, missing_calendars, curve_slots = schedule(now)
                precious = not flow_only and precious_enabled() and precious_open(now)
                global_indexes = not flow_only and tencent_enabled() and global_index_open(now)
                global_quotes = not flow_only and global_quote_enabled()
                flow_session = (sector_flow_enabled() and sector_flow_open(now)
                                and mainland_trading_day(store, now.date()) is not False)
                sector_flow = flow_session and flows.remaining(now) <= 0
                with self._lock:
                    if cancelled():
                        continue
                    if calendars:
                        self._status_cache.invalidate(calendar=True)
                    manual = self._realtime_state["status"] == "queued"
                    # A manual refresh may have arrived while we checked the calendars.
                    if manual and cycle != self._realtime_state["run_id"]:
                        cycle = self._realtime_state["run_id"]
                        flow_only = False
                        global_quotes = global_quote_enabled()
                        ops_log.enter(log=self.ops_log, run_id=cycle, trigger="manual", source=None)
                    active = manual or scopes or precious or global_indexes or global_quotes or sector_flow or curve_slots
                    if active:
                        self._realtime_state.update(status="running", started_at=timestamp(),
                                                    trigger="manual" if manual else "automatic", message=None, run_id=cycle)
                    elif flow_only or flow_session:
                        continue
                    elif missing_calendars:
                        self._realtime_state.update(status="calendar_unavailable", message="交易日历待同步，可手动刷新。")
                    else:
                        self._realtime_state.update(status="closed", message="当前为休市时段，可手动刷新。")
                if not active:
                    continue
                if initialized_store is not store:
                    initialize_realtime(store)
                    initialized_store = store
                reports = []
                if manual or scopes:
                    if client is None:
                        client = self._realtime_client_factory(token, start + self._realtime_budget)
                    collect = participation_enabled() and (active_cash_dataset("rt_k", now) if manual else "rt_k" in scopes)
                    capture = {"rt_k_batch": {}} if collect else {}
                    reports = update_realtime(store, client, cancelled=cancelled,
                                              scopes=None if manual else scopes, market_time=None if manual else now,
                                              **capture)
                    if collect and not cancelled():
                        reports.append(participation.update(store, capture.pop("rt_k_batch"), generation, cancelled))
                if (precious or (manual and precious_enabled())) and not cancelled():
                    reports += update_precious(store)
                if (global_indexes or (manual and tencent_enabled())) and not cancelled():
                    reports.append(update_global_index(store))
                if global_quotes and not cancelled():
                    reports.append(update_global_quote(store))
                if (manual and sector_flow_enabled()) or (flow_session and sector_flow_open(datetime.now(LOCAL_ZONE))):
                    reports.extend(flows.collect(store, (("rt_market_flow", update_market_flow),
                                                         ("rt_sector_flow", update_sector_flow)), cancelled, manual))
                # Use the time after quote collection. A new five-minute point may now be final.
                if not flow_only and tracker_enabled() and not cancelled():
                    sampled_at = datetime.now(LOCAL_ZONE)
                    if (sampled_at.date() != now.date() or target_slots(sampled_at) != target_slots(now)
                            or (manual and not curve_slots)):
                        curve_slots = tracker.due(store, sampled_at, generation, manual)
                    if curve_slots:
                        reports.append(tracker.update(store, sampled_at, generation, curve_slots, cancelled, manual))
                    elif curve_slots is None and (manual or "trade_cal" in calendars):
                        reports.append({"id": TRACKER_CURVE, "title": tracker.profile["title"], "rows": 0,
                                        "status": "calendar_unavailable", "message": "交易日历待同步，已保留原曲线。"})
                # An unchanged ETF curve can be verified successfully without any new writes.
                has_data = any(item.get("rows") or (item["id"] == TRACKER_CURVE and item["status"] == "complete")
                               for item in reports)
                outcomes = {item["status"] for item in reports}
                if outcomes == {"calendar_unavailable"}:
                    status = "calendar_unavailable"
                elif outcomes == {"closed"}:
                    status = "closed"
                elif outcomes == {"quota_wait"}:
                    status = "quota_wait"
                elif outcomes and outcomes <= {"complete", "empty", "closed", "quota_wait"}:
                    status = "complete" if has_data else "empty"
                else:
                    status = "partial" if has_data else "failed"
                with self._lock:
                    if not cancelled():
                        finished_at = timestamp()
                        completed = self._realtime_state.setdefault("completed_at", {})
                        for item in reports:
                            if item.get("status") == "complete":
                                completed[item["id"]] = finished_at
                            item["last_complete_at"] = completed.get(item["id"])
                            if item["id"] == TRACKER_CURVE:
                                self._realtime_state["tracker_curve"] = item
                        # Preserve the other cadence's last status in the console only. The log and
                        # completion timestamps above reflect requests made in this cycle.
                        sampled = {item["id"] for item in reports}
                        previous = [item for item in self._realtime_state.get("datasets", ())
                                    if item["id"] not in sampled
                                    and (flow_only or (flow_session and item["id"] in FLOW_TABLES))]
                        self._realtime_state.update(status=status, datasets=previous + reports, finished_at=finished_at,
                                                    run_id=cycle)
                self._log_realtime_cycle(cycle, "manual" if manual else "automatic", status, reports,
                                         int((monotonic() - start) * 1000))
            except Exception as exc:
                initialized_store = None
                # An unexpected worker failure must not induce an immediate retry loop.
                flow_session = False
                with self._lock:
                    if not cancelled() and self._realtime_state["status"] != "queued":
                        LOGGER.warning("Realtime snapshot cycle failed (%s)", type(exc).__name__, extra=QUIET)
                        self.ops_log.exception("realtime.cycle_crashed", exc, kind="realtime", run_id=cycle,
                                               message=f"实时快照本轮异常结束：{type(exc).__name__}: {exc}")
                        self._realtime_state.update(status="failed", finished_at=timestamp(), run_id=cycle,
                                                    message="实时快照更新失败，请检查目标库连接和上游权限。")
            finally:
                try:
                    close = getattr(client, "close", None)
                    if close is not None:
                        close()
                except Exception as exc:
                    LOGGER.warning("Realtime client close failed (%s)", type(exc).__name__)
                finally:
                    store._release_ref(suppress_errors=True)
                if not self._shutdown.is_set():
                    delay = regular_due - monotonic()
                    if flow_session and sector_flow_open(datetime.now(LOCAL_ZONE)):
                        # The second endpoint can become due while we write the first batch.
                        delay = min(delay, flows.remaining(datetime.now(LOCAL_ZONE)))
                    self._realtime_wake.wait(max(0, delay))

    def _log_realtime_cycle(self, cycle, trigger, status, reports, duration):
        summary = [{key: item.get(key) for key in ("id", "status", "rows", "message")} for item in reports]
        self.ops_log.emit("realtime.cycle_finished", REALTIME_LEVELS.get(status, "INFO"), kind="realtime", run_id=cycle,
                          trigger=trigger, status=status, duration_ms=duration,
                          rows_written=sum(item.get("rows") or 0 for item in reports),
                          message=f"实时快照本轮结束：{status}，{len(reports)} 张表", detail={"reports": summary})
        for item in reports:
            if item.get("status") in REALTIME_LEVELS:
                self.ops_log.emit(f"realtime.dataset_{item['status']}", "WARN", kind="realtime", run_id=cycle,
                                  trigger=trigger, dataset_id=item.get("id"), status=item["status"],
                                  rows_written=item.get("rows"),
                                  message=f"{item.get('title') or item.get('id')}：{item.get('message') or item['status']}",
                                  detail={"failed_segments": item["failed_segments"]}
                                  if item.get("failed_segments") else None)

    def _check_schedule(self):
        calendars = self._schedule_calendars(datetime.now(LOCAL_ZONE), require_token=True)
        with self._lock:
            if self._shutdown.is_set() or self.store is None or not self._token or self._repair_active():
                return
            now = datetime.now(LOCAL_ZONE)
            if self._table_schedule is not None:
                if self._calendar_ready(calendars, now):
                    self._check_table_schedules(now)
                return
            plans = self._plans_for_display()
            if self._category_plans["plans"] is None and any(
                plan["enabled"] and (category in US_PLAN_TIMES or _category_lane(category) == FAST_INCREMENTAL)
                for category, plan in plans.items()
            ):
                self._save_category_plans(self._category_plans | {"plans": plans})
            if self._category_plans["plans"] is not None:
                for lane in (FAST_INCREMENTAL, SLOW_INCREMENTAL):
                    scopes = {}
                    scheduled = {}
                    for category, plan in plans.items():
                        if _category_lane(category) != lane:
                            continue
                        scope = self._category_scope(category, plan)
                        target = self._due_category_target(now, self._effective_category_plan(category, plan, scope))
                        if target is not None and scope and not self._conflicting_run(lane, {category}, set(scope)):
                            scopes[category] = scope
                            scheduled[category] = target.date().isoformat()
                    weekly = scopes.pop(US_FINANCIAL_WEEKLY, None)
                    if weekly:
                        # An explicit 430-day range belongs only to the weekly plan.
                        self._launch_categories({US_FINANCIAL_WEEKLY: weekly}, "category_schedule",
                                                scheduled_categories={US_FINANCIAL_WEEKLY: scheduled.pop(US_FINANCIAL_WEEKLY)})
                        weekly_datasets = set(weekly)
                        scopes = {category: scope for category, scope in scopes.items() if weekly_datasets.isdisjoint(scope)}
                    if scopes:
                        self._launch_categories(scopes, "category_schedule",
                                                scheduled_categories={category: scheduled[category] for category in scopes})
                return
            if not self._schedule["enabled"]:
                return
            datasets = self._selected(self._schedule.get("datasets"), "incremental")
            plan = self._release_aligned_plan(self._schedule, datasets)
            target = self._target(now, plan)
            if not self._due(now, target, plan):
                return
            categories = {self.profiles[key].get("category", "其他") for key in datasets}
            if (any(run.job["trigger"] == "schedule" for run in self._active_runs())
                    or self._conflicting_run(SLOW_INCREMENTAL, categories, set(datasets))):
                return
            self._launch("incremental", datasets, None, None, "schedule")
            self._schedule.update(last_target=target.date().isoformat(), last_started_at=timestamp(), last_status="running", last_message=None)
            self._write_op("schedule", self._schedule)

    def _job_state(self, run, *, compact=False):
        if run is None:
            return None
        job, datasets = run.job, run.datasets
        if compact and "recent" in job:
            # The report can contain thousands of gaps. Progress polling only
            # needs the task identity and counters, even while the report is being saved.
            job = job | {"recent": {k: v for k, v in job["recent"].items() if k not in ("gaps", "freshness")}}
        categories = defaultdict(list)
        visible = [item for item in datasets.values() if not item["dependency"]]
        for item in visible:
            categories[item["category"]].append(item)
        summary = []
        active = job["status"] in ACTIVE
        for name, entries in categories.items():
            finished = sum(entry["status"] in COMPLETE_DATASET or entry["status"] == "initialized" for entry in entries)
            planned = [entry["planned"] for entry in entries]
            states = {entry["status"] for entry in entries}
            current_dataset = next((entry["dataset_id"] for entry in entries if entry["status"] == "running"), None)
            if states == {"initialized"}:
                status = "initialized"
            elif states <= COMPLETE_DATASET:
                status = "complete"
            elif active and states & {"queued", "running"}:
                status = "running" if current_dataset else "queued"
            elif job["status"] in {"cancelled", "interrupted"} and states <= {"cancelled", "interrupted", "unstarted"}:
                status = job["status"]
            elif states <= {"blocked", "unstarted"}:
                status = "blocked"
            elif finished or "partial" in states:
                status = "partial"
            else:
                status = "failed"
            waiting_for = set()
            if status == "queued":
                for entry in entries:
                    if entry["status"] != "queued":
                        continue
                    request = profile_for_mode(self.profiles[entry["dataset_id"]], job["mode"])["request"]
                    waiting_for.update(dependency for dependency in request_dependencies(request)
                                       if dependency in datasets and datasets[dependency]["status"] in {"queued", "running"})
            summary.append({"name": name, "datasets_total": len(entries), "datasets_finished": finished,
                            "partitions_done": sum(entry["completed"] + entry["skipped"] for entry in entries),
                            "partitions_pending": sum((entry.get("metrics") or {}).get(field, 0) for entry in entries
                                                      for field in ("pending_partitions", "identity_partitions")),
                            "partitions_failed": sum(entry["failed"] for entry in entries), "rows": sum(entry["rows"] for entry in entries),
                            "partitions_total": sum(planned) if all(number is not None for number in planned) else None,
                            "status": status, "current_dataset": current_dataset,
                            "waiting_for": sorted(waiting_for)})
        current = job["current_dataset"]
        if not current or datasets[current]["status"] != "running":
            current = next((entry["dataset_id"] for entry in datasets.values() if entry["status"] == "running"), None)
        dependency = current if current and datasets[current]["dependency"] else None
        return deepcopy(job | {"categories": summary, "datasets": visible,
                                     "current_dataset": current, "current_dependency": dependency})

    @contextmanager
    def _time_status_reads(self, source, target):
        started = monotonic()
        try:
            with measure_ops_reads() as metrics:
                yield
        finally:
            elapsed = int((monotonic() - started) * 1000)
            if elapsed >= 1000 and not self._shutdown.is_set():
                self.ops_log.emit("ops.read_slow", "WARN", kind="system", target_id=target,
                                  duration_ms=elapsed, detail={"source": source, **metrics},
                                  message=f"运营数据读取耗时 {elapsed} 毫秒，详见连接和查询耗时。")

    def _refresh_status(self, cache, store, target, day, keys, calendars, revision, counts_due):
        """Only the owner of the current workspace can publish a refresh."""
        phase = "statistics" if counts_due else "calendar"
        try:
            if counts_due:
                with self._time_status_reads(phase, target):
                    counts = store.dataset_count_summaries()
                    rows = [counts[key] for key in sorted(counts)]
                with self._lock:
                    if self._shutdown.is_set() or self._status_cache is not cache:
                        return
                    if revision == cache.revision:
                        cache.counts = rows
                        cache.updated_at = timestamp()
                        cache.expires = monotonic() + ops_status.STATS_SECONDS
                    if not self._target_reachable:
                        self._target_reachable = True
                        self.ops_log.emit("target.connected", "INFO", kind="target", target_id=target,
                                          message="目标数据库已恢复连接")
            phase = "calendar"
            with self._time_status_reads(phase, target):
                calendars.ensure(store, day, keys)
        except Exception as error:
            with self._lock:
                if self._shutdown.is_set() or self._status_cache is not cache:
                    return
                cache.retry_after = monotonic() + ops_status.RETRY_SECONDS
                if (phase == "statistics" and isinstance(error, SQLAlchemyError)
                        and not isinstance(error, PoolTimeoutError)):
                    if not self._target_reachable:
                        return
                    self._target_reachable = False
                    self.ops_log.exception("target.unreachable", error, kind="target", target_id=target,
                                           message="目标数据库连接中断，保留上次运营统计。")
                else:
                    self.ops_log.exception("ops.refresh_failed", error, kind="system", target_id=target,
                                           detail={"source": phase}, message="运营统计或交易日历刷新失败。")
        finally:
            store._release_ref(suppress_errors=True)
            with self._lock:
                cache.worker = None

    def _status_refresh(self, now, plans):
        cache = self._status_cache
        keys = self._calendar_keys(plans)
        clock = monotonic()
        counts_due = clock >= cache.expires
        stale = counts_due or not cache.calendars.current.covers(now.date(), keys)
        if (stale and self.store is not None and not self._shutdown.is_set()
                and cache.worker is None and clock >= cache.retry_after):
            store = self.store._acquire_borrow()
            try:
                cache.worker = Thread(target=self._refresh_status, name="finance-ops-status", daemon=True,
                                      args=(cache, store, self.target_id(), now.date(), keys,
                                            cache.calendars, cache.revision, counts_due))
                cache.worker.start()
            except RuntimeError as error:
                cache.worker = None
                store._release_ref(suppress_errors=True)
                cache.retry_after = clock + ops_status.RETRY_SECONDS
                self.ops_log.exception("ops.refresh_failed", error, kind="system", message="无法启动运营统计刷新。")
        return {"refreshing": cache.worker is not None, "stale": stale, "updated_at": cache.updated_at}

    def _live_state(self, jobs, *, compact):
        offline = jobs.get("offline")
        incremental_jobs = [job for job in jobs.values()
                            if job["mode"] == "incremental" and job["lane"] != TABLE_REFRESH]
        incremental = next((job for job in incremental_jobs if job["status"] in ACTIVE),
                           incremental_jobs[0] if incremental_jobs else None)
        active_jobs = [job for job in jobs.values() if job["status"] in ACTIVE]
        job = active_jobs[0] if active_jobs else next(iter(jobs.values()), None)
        full_job = offline if offline and offline.get("is_full") else deepcopy(self._full_job)
        backfill_job = jobs.get(HISTORY_BACKFILL) or deepcopy(self._backfill_job)
        repair = dashboard_repair.view(jobs.get(dashboard_repair.LANE) or self._dashboard_repair, self.profiles)
        recent = dashboard_check.view(jobs.get(dashboard_check.LANE) or self._dashboard_check)
        if dashboard_check.LANE in jobs:
            # Keep the large freshness report in only one place in the polling response.
            jobs[dashboard_check.LANE].pop("recent", None)
        table_refresh_jobs = {job["dataset_id"]: job for job in jobs.values() if job["lane"] == TABLE_REFRESH}
        for record in self._history:
            if record.get("lane") == TABLE_REFRESH and record["dataset_id"] not in table_refresh_jobs:
                table_refresh_jobs[record["dataset_id"]] = deepcopy(record)
        # The active table, category, backfill and offline panels already own
        # their dataset details. Do not transmit them again under every alias.
        if compact:
            def summary(entry):
                return {k: entry[k] for k in ("id", "lane", "status", "mode") if k in entry} if entry else None

            job, incremental = summary(job), summary(incremental)
            active_jobs = [summary(item) for item in active_jobs]
            history = [{"id": entry["id"]} for entry in self._history[:1]]
            if recent["status"] not in ACTIVE:
                recent = {"id": recent["id"], "status": recent["status"]}
            if full_job is offline:
                full_job = None
        else:
            history = deepcopy(self._history)
            # Admission and stopping update the live job before the final
            # history write. Keep the displayed status in sync without a write.
            live = {item["id"]: item for item in active_jobs}
            for record in history:
                current = live.get(record["id"])
                if current:
                    record.update(status=current["status"], message=current["message"])
        with self._ops_lock:
            pending = sorted(self._pending_ops)
        return {"has_token": bool(self._token), "token_saved": self._token_saved, "job": job, "full_job": full_job,
                "history_backfill": backfill_job, "active_jobs": active_jobs, "dashboard_repair": repair,
                "dashboard_check": deepcopy(recent),
                "job_slots": {"limit": self._job_limit, "running": len(self._admitted), "queued": len(self._waiting)},
                "pending_writes": pending,
                "table_refresh_jobs": list(table_refresh_jobs.values()),
                "offline_job": offline, "incremental_job": incremental, "incremental_jobs": incremental_jobs,
                "history": history, "ops_target_id": self.target_id(),
                "data_audit": self._audit_state(), "code_migrations": self._migration_views(),
                "realtime": deepcopy(self._realtime_state) | {"interval_seconds": REALTIME_INTERVAL,
                                                            "sector_flow_enabled": sector_flow_enabled(),
                                                            "tracker_curve_enabled": tracker_enabled(),
                                                            "sw_participation_enabled": participation_enabled()}}

    def _full_state(self, now, jobs, active_jobs):
        plans = self._table_schedule if self._table_schedule is not None else self._inherited_table_schedules()
        refresh = self._status_refresh(now, plans)
        category_jobs = {(active["lane"], group["name"]): active for active in active_jobs
                         if active["mode"] == "incremental" for group in active["categories"]}
        category_schedules = [self._category_state(category, plan, now, category_jobs.get((_category_lane(category), category)))
                              for category, plan in self._plans_for_display().items()]
        categories = self._full_history_categories()
        initialized = [name for name in categories if name in (self._initialized_categories or {})]
        return {"schedule": self._schedule_state(now, self._schedule), "category_schedules": category_schedules,
                "table_schedules": self._table_schedule_rows(now, jobs.values(), plans),
                "database": deepcopy(self._status_cache.counts), "status_refresh": refresh, "target": self.target_state(),
                "data_audit_categories": list(self._category_datasets), "retired_datasets": self._retired_datasets(),
                "fund_sources": [
                    {"dataset_id": key, "title": profile["title"], "description": profile["description"],
                     "enabled": runnable(profile), "category": profile["category"],
                     "trial_codes": profile["request"].get("code_source_filters", {}).get("ts_code"),
                     "strategy": profile["request"]["strategy"], "backfill": historical_table(profile)}
                    for key, profile in self.profiles.items() if profile.get("fund_review")
                ],
                "full_history_categories": list(categories), "initialized_categories": initialized,
                "all_categories_initialized": bool(categories) and len(initialized) == len(categories),
                "initialization_batch_categories": [name for name in INITIALIZATION_BATCH if name in categories]}

    def progress(self):
        """Memory only. Never borrow a database connection for a progress poll."""
        return self._read_state(compact=True)

    def state(self):
        return self._read_state(compact=False)

    def _read_state(self, *, compact):
        started = monotonic()
        with self._lock:
            acquired = monotonic()
            jobs = {kind: self._job_state(run, compact=compact) for kind, run in reversed(self._runs.items())}
            state = self._live_state(jobs, compact=compact)
            if not compact:
                state.update(self._full_state(datetime.now(LOCAL_ZONE), jobs, state["active_jobs"]))
        finished = monotonic()
        target = state["ops_target_id"]
        if finished - started >= 1:
            self.ops_log.emit("ops.state_slow", "WARN", kind="system", target_id=target,
                              duration_ms=int((finished - started) * 1000), message="运营状态读取较慢。",
                              detail={"source": "progress" if compact else "state",
                                      "lock_wait_ms": int((acquired - started) * 1000),
                                      "build_ms": int((finished - acquired) * 1000)})
        if not compact:
            state["ops_log"] = self.ops_log.status() | {"target_id": target}
            state["alerts"] = self.alerts.summary(target)
        return state
