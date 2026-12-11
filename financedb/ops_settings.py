"""Collection settings for the operations workbench.

A value saved in the workbench wins over the environment variable, which wins over the default.
Saved values live in the private local database (``operations`` row ``collection_settings``), so they
are readable before the MySQL target is opened and survive target switches.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from threading import Lock


OPERATION = "collection_settings"
UI, ENVIRONMENT, DEFAULT = "ui", "env", "default"
# Connections beyond one per table thread, for realtime snapshots, /ops/state and roster reads in fetch threads.
POOL_HEADROOM = 4
# Worst-case memory per in-flight page of the largest non-wide table (0.375 million values, raw and validated copies).
PAGE_MEGABYTES = 30
WIDE_PAGE_MEGABYTES = 500


@dataclass(frozen=True)
class Setting:
    key: str
    env: tuple[str, ...]
    default: int
    minimum: int
    maximum: int
    group: str
    label: str
    description: str
    restart: bool = False


SETTINGS = (
    Setting("max_concurrent_jobs", ("FINANCEDB_MAX_CONCURRENT_JOBS",), 2, 1, 16, "任务调度", "同时运行的采集任务数",
            "全库离线、单表回刷、分类和按表增量、新鲜度刷新都占名额，超出的按提交顺序排队。调低不会停掉正在运行的任务。"),
    Setting("incremental_category_workers", ("FINANCEDB_INGEST_CATEGORY_WORKERS",), 6, 1, 16, "增量任务",
            "增量分类并发", "一个分类增量或按表增量任务里同时采集的表数。新鲜度刷新固定 1 张。"),
    Setting("incremental_fetch_workers", ("FINANCEDB_INGEST_WORKERS",), 4, 1, 16, "增量任务", "增量取数并发",
            "增量任务里一张 Tushare 表同时发出的请求数。按代码拆分的大表（ETF 成分、指数成分、周月线等）主要受它影响。"),
    Setting("history_category_workers", ("FINANCEDB_HISTORY_CATEGORY_WORKERS",), 3, 1, 16, "回刷任务", "回刷分类并发",
            "全库离线、单表回刷、派生指标整组回刷同时采集的表数。实际不超过增量分类并发。"),
    Setting("history_fetch_workers", ("FINANCEDB_HISTORY_WORKERS",), 2, 1, 16, "回刷任务", "回刷取数并发",
            "上述历史任务里一张表同时发出的请求数，实际不超过增量取数并发。官方源和派生表在任何任务里也按它封顶。"),
    Setting("wide_table_values", ("FINANCEDB_WIDE_TABLE_VALUES",), 500_000, 100_000, 10_000_000, "宽表",
            "宽表阈值（列数 × 单页行数）",
            "达到这个值的表一次只取一页，并占宽表名额。默认 50 万时只有 stk_factor_pro、cb_factor_pro、"
            "fund_factor_pro、idx_factor_pro。"),
    Setting("wide_table_slots", ("FINANCEDB_WIDE_TABLE_SLOTS",), 1, 1, 4, "宽表", "宽表同时采集数",
            "所有增量任务合计、所有历史任务合计各自最多同时采几张宽表，其余宽表在闸门里等。"),
    Setting("tushare_requests_per_minute",
            ("FINANCEDB_TUSHARE_ENDPOINT_REQUESTS_PER_MINUTE", "FINANCEDB_TUSHARE_REQUESTS_PER_MINUTE"),
            500, 1, 100_000, "上游限速", "Tushare 每接口每分钟上限",
            "每个接口滚动 60 秒的请求上限，实际放行再留一成余量；profile 和 40203 报出的更低上限优先。"
            "所有任务和实时刷新共用一个限速器。", restart=True),
    Setting("mysql_pool_size", ("FINANCEDB_MYSQL_POOL_SIZE",), 8, 1, 100, "连接池", "采集连接池常驻",
            "MySQL 采集连接池常驻连接数。采集、实时快照和 /ops/state 共用。", restart=True),
    Setting("mysql_max_overflow", ("FINANCEDB_MYSQL_MAX_OVERFLOW",), 8, 0, 100, "连接池", "采集连接池可借出",
            "常驻连接用完后最多再借出的连接数，空闲后关闭。", restart=True),
    Setting("mysql_control_pool_size", ("FINANCEDB_MYSQL_CONTROL_POOL_SIZE",), 2, 1, 20, "连接池", "状态小池",
            "任务历史、计划和运行状态单独用的连接数，不额外借出，不和采集抢连接。", restart=True),
)
BY_KEY = {setting.key: setting for setting in SETTINGS}


def _parse(setting, raw, label):
    try:
        value = int(raw.strip())
        if setting.minimum <= value <= setting.maximum:
            return value
    except (AttributeError, ValueError):
        pass
    raise ValueError(f"{label} 必须为 {setting.minimum} 至 {setting.maximum} 的整数")


def environment_value(setting, environ=None):
    """Return ``(value, variable name)`` from the first non-blank variable, or None."""
    environ = os.environ if environ is None else environ
    for name in setting.env:
        raw = environ.get(name)
        if raw is not None and raw.strip():
            return _parse(setting, raw, name), name
    return None


def _resolved(overrides=None, environ=None):
    result = {}
    for setting in SETTINGS:
        if overrides and setting.key in overrides:
            result[setting.key] = overrides[setting.key], UI, None
            continue
        configured = environment_value(setting, environ)
        result[setting.key] = (configured[0], ENVIRONMENT, configured[1]) if configured else (setting.default, DEFAULT, None)
    return result


def resolve(overrides=None, environ=None):
    """All settings as ``{key: value}``; outside the workbench there are no saved values."""
    return {key: value for key, (value, _, _) in _resolved(overrides, environ).items()}


def validate(key, value):
    setting = BY_KEY.get(key)
    if setting is None:
        raise ValueError(f"未知参数 {key}")
    if type(value) is not int or not setting.minimum <= value <= setting.maximum:
        raise ValueError(f"「{setting.label}」必须为 {setting.minimum} 至 {setting.maximum} 的整数")
    return value


def pool_demand(values):
    return values["max_concurrent_jobs"] * values["incremental_category_workers"] + POOL_HEADROOM


def pool_capacity(values):
    return values["mysql_pool_size"] + values["mysql_max_overflow"]


def machine_resources():
    memory = None
    try:
        with open("/proc/meminfo", encoding="ascii") as meminfo:
            for line in meminfo:
                if line.startswith("MemTotal:"):
                    memory = int(line.split()[1]) * 1024
                    break
    except (OSError, ValueError, IndexError):
        try:
            memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        except (AttributeError, OSError, ValueError):
            memory = None
    return {"cpu_count": os.cpu_count() or 1, "memory_bytes": memory}


def _gigabytes(value):
    return f"{value / 1024 ** 3:.1f} GB"


def risks(values, *, running, resources, table_sizes):
    """Warnings for a settings combination; ``running`` holds the values the process started with."""
    found = []

    def warn(code, message, level="warning"):
        found.append({"code": code, "level": level, "message": message})

    jobs = values["max_concurrent_jobs"]
    incremental = values["incremental_category_workers"]
    fetch = values["incremental_fetch_workers"]
    demand = pool_demand(values)
    capacity = pool_capacity(values)
    if capacity < demand:
        warn("pool_undersized",
             f"采集连接池 {capacity} 条，小于「任务上限 {jobs} × 增量分类并发 {incremental} + {POOL_HEADROOM}」= {demand} 条，"
             "表线程可能等连接超时，分片会记失败。")
    elif pool_capacity(running) < demand:
        warn("pool_restart_needed",
             f"正在使用的连接池只有 {pool_capacity(running)} 条，重启后才换成 {capacity} 条；"
             f"重启前新任务按 {demand} 条的需要调度，可能等连接超时。")
    cpus = resources.get("cpu_count") or 1
    table_threads = jobs * max(incremental, values["history_category_workers"])
    if table_threads > 6 * cpus:
        warn("cpu_tables", f"最多 {table_threads} 个表线程同时运行，超过本机 {cpus} 核 × 6；工作台和实时刷新可能变慢。")
    fetch_threads = jobs * incremental * fetch
    if fetch_threads > 24 * cpus:
        warn("cpu_fetch", f"最多 {fetch_threads} 个取数线程同时运行，超过本机 {cpus} 核 × 24。")
    wide_slots = values["wide_table_slots"]
    estimate = (jobs * incremental * (fetch + 1) * PAGE_MEGABYTES + 2 * wide_slots * WIDE_PAGE_MEGABYTES) * 1024 ** 2
    memory = resources.get("memory_bytes")
    if memory and estimate > memory / 2:
        warn("memory", f"按最坏情况估算采集峰值约 {_gigabytes(estimate)}，超过本机内存 {_gigabytes(memory)} 的一半；"
                       "2026-12-09 的重启就是内存和 swap 打满。")
    default_wide = BY_KEY["wide_table_values"].default
    lost = sorted(key for key, size in table_sizes.items() if default_wide <= size < values["wide_table_values"])
    if lost:
        warn("wide_threshold", f"阈值调高后这些表不再按宽表约束（多页同时在内存里）：{'、'.join(lost)}。")
    if wide_slots > 1:
        warn("wide_slots", f"宽表单页峰值约 0.3–0.5 GB，名额 {wide_slots} 时增量和历史合计最多 {2 * wide_slots} 张宽表同时采。")
    for kind, label in (("category", "分类并发"), ("fetch", "取数并发")):
        history, current = values[f"history_{kind}_workers"], values[f"incremental_{kind}_workers"]
        if history > current:
            warn(f"history_{kind}", f"回刷{label} {history} 大于增量{label} {current}，实际按 {current}。", "info")
    connections = capacity + values["mysql_control_pool_size"]
    if connections > 50:
        warn("max_connections", f"每个进程最多占 {connections} 条 MySQL 连接，先确认远程 MySQL 的 max_connections"
                                "（默认 151），公开 API 进程另算。", "info")
    return found


class CollectionSettings:
    """Saved workbench values plus the snapshot this process started with."""

    def __init__(self, store, environ=None):
        self._store = store
        environ = os.environ if environ is None else environ
        self._environ = {name: environ[name] for setting in SETTINGS for name in setting.env if name in environ}
        self._lock = Lock()
        saved = store.read_operation(OPERATION, {})
        values = saved.get("values") if isinstance(saved, dict) else None
        self._overrides = {}
        self.discarded = []
        for key, value in (values or {}).items():
            try:
                self._overrides[key] = validate(key, value)
            except ValueError:
                self.discarded.append(key)
        self._startup = _resolved(self._overrides, environ)

    @property
    def startup(self):
        return {key: value for key, (value, _, _) in self._startup.items()}

    def saved(self):
        with self._lock:
            return resolve(self._overrides, self._environ)

    def active(self):
        """Values new jobs use: saved values, except settings that only apply after a restart."""
        values = self.saved()
        for setting in SETTINGS:
            if setting.restart:
                values[setting.key] = self._startup[setting.key][0]
        return values

    def value(self, key):
        return self.active()[key]

    def pool_options(self):
        values = self.startup
        return {"pool_size": values["mysql_pool_size"], "max_overflow": values["mysql_max_overflow"],
                "control_pool_size": values["mysql_control_pool_size"]}

    def plan(self, changes):
        """Validated overrides after applying ``changes``; None restores the environment or default value."""
        if not isinstance(changes, dict) or not changes:
            raise ValueError("请至少修改一个参数")
        with self._lock:
            overrides = dict(self._overrides)
        for key, value in changes.items():
            if value is None:
                if key not in BY_KEY:
                    raise ValueError(f"未知参数 {key}")
                overrides.pop(key, None)
            else:
                overrides[key] = validate(key, value)
        return overrides

    def save(self, overrides):
        with self._lock:
            self._store.write_operation(OPERATION, {"version": 1, "values": overrides})
            self._overrides = dict(overrides)

    def view(self, overrides=None):
        with self._lock:
            current = dict(self._overrides) if overrides is None else overrides
        resolved = _resolved(current, self._environ)
        rows = []
        for setting in SETTINGS:
            value, source, variable = resolved[setting.key]
            environment = environment_value(setting, self._environ)
            row = {
                "key": setting.key, "group": setting.group, "label": setting.label,
                "description": setting.description, "env": setting.env[0], "default": setting.default,
                "minimum": setting.minimum, "maximum": setting.maximum, "restart": setting.restart,
                "ui_value": current.get(setting.key), "env_value": environment[0] if environment else None,
                "saved_value": value, "saved_source": source, "saved_env": variable,
                "value": value, "source": source, "source_env": variable, "pending": False,
            }
            if setting.restart:
                started, started_source, started_env = self._startup[setting.key]
                row.update(value=started, source=started_source, source_env=started_env,
                           pending=(started, started_source) != (value, source))
            rows.append(row)
        return rows
