"""Operations event log kept in a SQLite file beside the private workbench database.

Collection threads only enqueue events. One writer thread stores them in batches,
so a slow or broken log file never delays or fails a collection run.
"""

from collections import Counter, deque
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
import csv
from datetime import datetime, timedelta, timezone
import io
import json
import logging
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
import traceback
from urllib.parse import urlsplit


LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40}
RETENTION = timedelta(days=7)
MAX_BYTES = 2 * 1024 ** 3
MEMORY_ROWS = 2000
QUEUE_SIZE = 20_000
URGENT_QUEUE_SIZE = 2000
BATCH_SIZE = 500
FLUSH_INTERVAL = 1.0
PRUNE_INTERVAL = 3600
PRUNE_BATCH = 5000
PAGE_LIMIT = 200
EXPORT_LIMIT = 100_000
MESSAGE_LIMIT = 1024
DETAIL_LIMIT = 8192
PARAMS_LIMIT = 1024
TRACEBACK_FRAMES = 20
HIDDEN = "[已隐藏]"
TUSHARE = "[tushare]"

COLUMNS = (
    "event_id", "ts", "level", "kind", "event", "target_id", "run_id", "trigger", "lane", "mode",
    "dataset_id", "category", "partition_id", "partition_params", "phase", "status", "source",
    "upstream_host", "upstream_path", "api_name", "http_status", "upstream_request_id", "attempt",
    "retries", "retry_wait_ms", "error_type", "error_code", "retryable", "rows_source", "rows_written",
    "duration_ms", "message", "detail", "host", "pid", "thread", "code_version",
)
INTEGER_COLUMNS = {"http_status", "attempt", "retries", "retry_wait_ms", "retryable", "rows_source", "rows_written",
                   "duration_ms", "pid"}
CONTEXT_FIELDS = ("run_id", "trigger", "lane", "mode", "dataset_id", "category", "partition_id", "source")
FILTER_FIELDS = ("kind", "event", "run_id", "dataset_id", "category", "status", "error_code", "source",
                 "upstream_host", "target_id")
# A virtual view over existing events. Keep the original kinds for alerts, exports and detail.
DASHBOARD_INPUTS = tuple("""
    rt_market_flow rt_sector_flow rt_global_idx rt_global_quote rt_idx_k rt_precious
    moneyflow_ind_dc moneyflow_mkt_dc sw_industry_rotation etf_share_size etf_tracker_curve
    fund_adj fund_daily index_daily index_basic index_dailybasic index_ew_pe index_global
    industry_peer_valuation a_turnover_concentration trade_cal global_asset_daily
    sina_flash_news sge_daily fx_daily usd_index_daily nyfed_reference_rate yc_cb us_trycr us_tycr
    cn_cpi cn_credit_curve cn_m cn_pmi cn_ppi cn_repo_fixing cn_retail cftc_comex_gold cftc_futures_cot
    issuer_bullion_holding gold_reserves imf_gold_reserves bls_release_calendar bls_u6
    eco_cal fed_official_speeches fred_us_macro us_event_calendar
""".split())
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS ops_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    {", ".join(f"{name} {'INTEGER' if name in INTEGER_COLUMNS else 'TEXT'}" for name in COLUMNS)}
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_ops_events_id ON ops_events(event_id);
CREATE INDEX IF NOT EXISTS ix_ops_events_ts ON ops_events(ts);
CREATE INDEX IF NOT EXISTS ix_ops_events_target ON ops_events(target_id, seq);
CREATE INDEX IF NOT EXISTS ix_ops_events_run ON ops_events(run_id, seq);
CREATE INDEX IF NOT EXISTS ix_ops_events_dataset ON ops_events(dataset_id, seq);
CREATE INDEX IF NOT EXISTS ix_ops_events_level ON ops_events(level, seq);
CREATE INDEX IF NOT EXISTS ix_ops_events_error ON ops_events(error_code, seq);
CREATE INDEX IF NOT EXISTS ix_ops_events_partition ON ops_events(dataset_id, partition_id, seq);
"""

_SECRET_KEYS = r"(?:access[_-]?token|token|api[_-]?key|apikey|ut|password|passwd|pwd|secret|authorization|cookie)"
_KEY_VALUE = re.compile(rf"(?i)(?<![A-Za-z0-9_])({_SECRET_KEYS})(\s*[=:]\s*)(\"?)[^\s&\"',;}}]+")
_JSON_SECRET = re.compile(rf"(?i)(\"{_SECRET_KEYS}\"\s*:\s*\")[^\"]*")
_TUSHARE_LINK = re.compile(r"(?i)(?:https?://)?(?:[a-z0-9-]+\.)*tushare\.pro(?:[/?#][^\s\"'<>，。；）)]*)?")
_URL_QUERY = re.compile(r"(?i)(https?://[^\s?#\"'<>]+)\?[^\s#\"'<>，。；）)]*")
_ENV_SECRETS = ("TUSHARE_TOKEN", "FRED_API_KEY", "FINANCEDB_MYSQL_PASSWORD", "FINANCEDB_EASTMONEY_UT")

_CONTEXT = ContextVar("ops_log_context", default=None)
_REQUEST_STATS = ContextVar("ops_log_request_stats", default=None)
_ACTIVE = None
_ACTIVE_LOCK = threading.Lock()
_GUARD = threading.local()


def timestamp(moment=None):
    moment = moment or datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _event_id():
    return f"{time.time_ns() // 1_000_000:012x}{secrets.token_hex(7)}"


def _code_version():
    value = os.environ.get("FINANCEDB_CODE_VERSION", "").strip()
    if value:
        return value[:40]
    try:
        git = Path(__file__).resolve().parent.parent / ".git"
        head = (git / "HEAD").read_text().strip()
        if head.startswith("ref: "):
            ref = git / head[5:]
            head = ref.read_text().strip() if ref.exists() else ""
        return head[:12]
    except OSError:
        return ""


CODE_VERSION = _code_version()
HOST = socket.gethostname()[:64]


class Redactor:
    """Remove credentials and Tushare links from every stored string."""

    def __init__(self):
        self._secrets = set()
        self._lock = threading.Lock()
        for name in _ENV_SECRETS:
            self.add(os.environ.get(name, ""))

    def add(self, value):
        value = (value or "").strip()
        if len(value) >= 6:
            with self._lock:
                self._secrets.add(value)

    def text(self, value):
        if value is None:
            return None
        text = str(value)
        with self._lock:
            known = sorted(self._secrets, key=len, reverse=True)
        for secret in known:
            if secret in text:
                text = text.replace(secret, HIDDEN)
        text = _TUSHARE_LINK.sub(TUSHARE, text)
        text = _URL_QUERY.sub(r"\1", text)
        text = _JSON_SECRET.sub(rf"\1{HIDDEN}", text)
        return _KEY_VALUE.sub(lambda match: f"{match.group(1)}{match.group(2)}{match.group(3)}{HIDDEN}", text)

    def value(self, value):
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {str(key): (HIDDEN if re.fullmatch(_SECRET_KEYS, str(key), re.I) else self.value(item))
                    for key, item in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [self.value(item) for item in value]
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return self.text(value)


def upstream(url):
    """Return the host and path of an upstream URL, without the query string or Tushare hosts."""
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return None, None
    host = (parts.hostname or "").lower()
    if not host or host == "tushare.pro" or host.endswith(".tushare.pro"):
        return None, None
    return host[:128], (parts.path or "/")[:256]


def classify(error):
    """Return a stable error_code and whether the failure may succeed on retry."""
    name = type(error).__name__
    names = {cls.__name__ for cls in type(error).__mro__}
    message = str(error)
    retryable = getattr(error, "retryable", None)
    if "IngestCancelled" in names:
        return "cancelled", False
    if "SQLAlchemyError" in names:
        from .storage import storage_error_details

        _, transient = storage_error_details(error, _backend(error))
        return ("storage_transient" if transient else "storage_fatal"), transient
    if "SchemaMismatch" in names:
        return "schema", False
    if getattr(error, "invalid_token", False):
        return "token_invalid", False
    if names & {"HourlyQuotaError", "EndpointQuotaError", "QuotaExceeded"} or re.search(
            r"频次|限流|频率|积分|rate limit|too many|HTTP 429", message, re.I):
        return "quota", retryable
    if "GatewayError" in names:
        return "gateway", retryable
    if getattr(error, "network_unavailable", False) or names & {"ConnectError", "TimeoutException", "ConnectionError",
                                                                "TimeoutError", "socket.timeout"} or "连接失败" in message:
        return "network", True if retryable is None else retryable
    # Tushare resolves the interface name before it checks points or permissions (those are 40203).
    if re.search(r"业务状态 40101，.*接口名", message):
        return "api_unavailable", False
    if re.search(r"无权|权限|permission|HTTP 40[13]", message, re.I):
        return "permission", retryable
    status = re.search(r"HTTP (\d{3})", message)
    if status:
        return ("http_5xx" if status.group(1).startswith("5") else "http_4xx"), retryable
    if "RequestError" in names:
        return "upstream", retryable
    if "PaginationError" in names or "达到单次行数上限" in message or "无法核验" in message:
        return "cap_unverified", retryable
    if "IngestError" in names or "BusinessFieldError" in names:
        return "validation", retryable
    if names & {"ValueError", "UnicodeError", "JSONDecodeError", "KeyError", "TypeError"}:
        return "parse", retryable
    if "OSError" in names or name == "HTTPError":
        return "network", True if retryable is None else retryable
    return "unknown", retryable


def _backend(error):
    module = type(getattr(error, "orig", None)).__module__ or ""
    return "mysql" if "pymysql" in module else "sqlite" if "sqlite" in module else None


def brief_traceback(error, redactor=None):
    """Frames inside financedb plus the exception line; locals and third-party frames are left out."""
    redactor = redactor or Redactor()
    frames = [frame for frame in traceback.extract_tb(error.__traceback__)
              if "/financedb/" in frame.filename.replace("\\", "/")][-TRACEBACK_FRAMES:]
    lines = [f"{Path(frame.filename).name}:{frame.lineno} in {frame.name}" for frame in frames]
    lines.append(f"{type(error).__name__}: {redactor.text(str(error))[:500]}")
    return lines


def error_fields(error, *, with_traceback=False, redactor=None):
    code, retryable = classify(error)
    fields = {"error_type": type(error).__name__, "error_code": code}
    if retryable is not None:
        fields["retryable"] = bool(retryable)
    if with_traceback:
        fields["traceback"] = brief_traceback(error, redactor)
    return fields


def _clip(text, limit):
    if text is None:
        return None
    text = str(text)
    return text if len(text) <= limit else f"{text[:limit - 1]}…"


def _json(value, limit):
    if value is None:
        return None
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    if len(text) <= limit:
        return text
    if isinstance(value, dict) and "traceback" in value:
        trimmed = dict(value, traceback=value["traceback"][-5:])
        text = json.dumps(trimmed, ensure_ascii=False, sort_keys=True, default=str)
        if len(text) <= limit:
            return text
    return json.dumps({"truncated": True, "preview": text[:limit - 64]}, ensure_ascii=False)


def _utc_text(value):
    if not value:
        return None
    text = str(value).strip()
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("时间请使用 ISO 8601 格式") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone(timedelta(hours=8)))
    return timestamp(moment)


class OpsLog:
    def __init__(self, path=None, *, retention=RETENTION, max_bytes=MAX_BYTES, queue_size=QUEUE_SIZE,
                 urgent_size=URGENT_QUEUE_SIZE, batch_size=BATCH_SIZE, interval=FLUSH_INTERVAL,
                 target_provider=None, start=True):
        self.path = Path(path) if path else None
        self.retention = retention
        self.max_bytes = max_bytes
        self.redactor = Redactor()
        self.target_provider = target_provider
        self._queue_size = queue_size
        self._urgent_size = urgent_size
        self._batch_size = batch_size
        self._interval = interval
        self._normal = deque()
        self._urgent = deque()
        self._pending = []
        self._cond = threading.Condition()
        self._db_lock = threading.Lock()
        self._dropped = Counter()
        self._write_failures = 0
        self._last_write_error = None
        self._writing = False
        self._closed = False
        self._last_prune = 0.0
        self.memory_only = False
        self.error = None
        self._db = self._open()
        self._listeners = []
        self._writer = None
        if start:
            self._writer = threading.Thread(target=self._run, name="finance-ops-log-writer", daemon=True)
            self._writer.start()

    @classmethod
    def beside(cls, database_path, **options):
        """Open the log file next to a SQLite database, or keep it in memory for in-memory databases."""
        if not database_path or str(database_path) == ":memory:":
            return cls(None, **options)
        base = Path(database_path).expanduser()
        name = base.name[:-len(base.suffix)] if base.suffix else base.name
        return cls(base.with_name(f"{name}.ops-log.sqlite3"), **options)

    def _open(self):
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if not self.path.exists():
                    os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
                db = sqlite3.connect(self.path, check_same_thread=False, timeout=5)
                db.execute("PRAGMA auto_vacuum = INCREMENTAL")
                db.execute("PRAGMA journal_mode = WAL")
                db.execute("PRAGMA synchronous = NORMAL")
                db.executescript(SCHEMA)
                return db
            except (OSError, sqlite3.Error) as error:
                self.error = f"日志文件不可写（{type(error).__name__}），只在内存保留最近 {MEMORY_ROWS} 条"
        self.memory_only = True
        db = sqlite3.connect(":memory:", check_same_thread=False)
        db.executescript(SCHEMA)
        return db

    # Writing

    def add_secret(self, value):
        self.redactor.add(value)

    def subscribe(self, listener):
        """Call listener(rows) from the writer thread after each stored batch."""
        self._listeners.append(listener)

    def emit(self, event, level="INFO", **fields):
        try:
            row = self._row(event, level, fields)
        except Exception:
            self._dropped["invalid"] += 1
            return None
        urgent = LEVELS.get(row["level"], 20) >= LEVELS["WARN"]
        with self._cond:
            if self._closed:
                return None
            queue, limit = (self._urgent, self._urgent_size) if urgent else (self._normal, self._queue_size)
            if len(queue) >= limit:
                self._dropped[row["level"]] += 1
                return None
            queue.append(row)
            if len(self._urgent) + len(self._normal) >= self._batch_size or urgent:
                self._cond.notify()
        return row["event_id"]

    def exception(self, event, error, *, level="ERROR", message=None, **fields):
        try:
            detail = dict(fields.pop("detail", None) or {})
            details = error_fields(error, with_traceback=True, redactor=self.redactor)
            detail["traceback"] = details.pop("traceback")
        except Exception:
            detail, details = fields.pop("detail", None), {}
        for key in details:
            fields.pop(key, None)
        return self.emit(event, level, message=message or f"{type(error).__name__}: {error}", detail=detail,
                         **details, **fields)

    def _row(self, event, level, fields):
        level = level.upper()
        if level == "WARNING":
            level = "WARN"
        if level not in LEVELS:
            level = "INFO"
        context = _CONTEXT.get() or {}
        values = {key: context[key] for key in CONTEXT_FIELDS if context.get(key) is not None}
        values.update({key: value for key, value in fields.items() if value is not None})
        host = str(values.get("upstream_host") or "").lower()
        if host == "tushare.pro" or host.endswith(".tushare.pro"):
            values.pop("upstream_host")
            values.pop("upstream_path", None)
        stats = values.pop("request_stats", None)
        if stats:
            values.setdefault("retries", stats.get("retries") or None)
            values.setdefault("retry_wait_ms", stats.get("retry_wait_ms") or None)
            values.setdefault("upstream_request_id", stats.get("request_id"))
        redact = self.redactor
        row = dict.fromkeys(COLUMNS)
        for key, value in values.items():
            if key not in row or value is None:
                continue
            if key == "detail":
                row[key] = _json(redact.value(value), DETAIL_LIMIT)
            elif key == "partition_params":
                row[key] = _json(redact.value(value), PARAMS_LIMIT)
            elif key in INTEGER_COLUMNS:
                row[key] = int(value)
            else:
                row[key] = _clip(redact.text(value), MESSAGE_LIMIT if key == "message" else 256)
        target = fields.get("target_id") or (self.target_provider() if self.target_provider else None)
        row.update(event_id=_event_id(), ts=timestamp(), level=level, event=_clip(event, 64),
                   kind=row["kind"] or event.split(".", 1)[0], target_id=target or "",
                   host=HOST, pid=os.getpid(), thread=threading.current_thread().name[:64],
                   code_version=CODE_VERSION)
        return row

    def _run(self):
        while True:
            with self._cond:
                if not (self._closed or self._urgent or self._normal or self._pending):
                    self._cond.wait(self._interval)
                closing = self._closed
                if not self._pending:
                    self._pending = self._take()
                self._writing = bool(self._pending)
            if self._pending:
                self._write_pending()
            if time.monotonic() - self._last_prune >= PRUNE_INTERVAL:
                self._last_prune = time.monotonic()
                self.prune()
            with self._cond:
                self._writing = False
                self._cond.notify_all()
                if closing and not (self._urgent or self._normal or self._pending):
                    return

    def _take(self):
        rows = []
        while self._urgent and len(rows) < self._batch_size:
            rows.append(self._urgent.popleft())
        while self._normal and len(rows) < self._batch_size:
            rows.append(self._normal.popleft())
        rows.sort(key=lambda row: row["ts"])
        return rows

    def _write_pending(self):
        rows = self._pending
        placeholders = ", ".join("?" for _ in COLUMNS)
        try:
            with self._db_lock, self._db:
                self._db.executemany(f"INSERT INTO ops_events ({', '.join(COLUMNS)}) VALUES ({placeholders})",
                                     [tuple(row[name] for name in COLUMNS) for row in rows])
                if self.memory_only:
                    self._db.execute("DELETE FROM ops_events WHERE seq <= (SELECT MAX(seq) FROM ops_events) - ?",
                                     (MEMORY_ROWS,))
        except sqlite3.Error as error:
            self._write_failures += 1
            self._last_write_error = type(error).__name__
            if len(rows) > self._queue_size:
                self._dropped["write_failed"] += len(rows) - self._queue_size
                self._pending = rows[-self._queue_size:]
            time.sleep(min(60, 2 ** min(self._write_failures, 6)))
            return
        self._pending = []
        if self._write_failures:
            failures, self._write_failures = self._write_failures, 0
            self.emit("log.write_failed", "WARN", kind="system",
                      message=f"日志写入失败 {failures} 次（{self._last_write_error}），已恢复")
        if self._dropped:
            dropped, self._dropped = dict(self._dropped), Counter()
            self.emit("log.dropped", "WARN", kind="system", detail={"dropped": dropped},
                      message=f"日志队列已满，丢弃 {sum(dropped.values())} 条事件")
        for listener in list(self._listeners):
            try:
                listener(rows)
            except Exception:
                self._dropped["listener"] += 1

    def flush(self, timeout=2.0):
        deadline = time.monotonic() + timeout
        with self._cond:
            self._cond.notify_all()
            while self._urgent or self._normal or self._pending or self._writing:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._writer is None or not self._writer.is_alive():
                    return False
                self._cond.wait(min(remaining, 0.05))
                self._cond.notify_all()
        return True

    def close(self, timeout=2.0):
        self.flush(timeout)
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        if self._writer is not None:
            self._writer.join(timeout)
        if self._writer is None or not self._writer.is_alive():
            with self._db_lock:
                self._db.close()

    # Retention

    def prune(self, now=None):
        """Delete events older than the retention period, then the oldest events above the size cap."""
        cutoff = timestamp((now or datetime.now(timezone.utc)) - self.retention)
        deleted = 0
        try:
            while True:
                with self._db_lock, self._db:
                    count = self._db.execute(
                        "DELETE FROM ops_events WHERE seq IN (SELECT seq FROM ops_events WHERE ts < ? ORDER BY seq LIMIT ?)",
                        (cutoff, PRUNE_BATCH)).rowcount
                deleted += count
                if count < PRUNE_BATCH:
                    break
                time.sleep(0)
            while self._used_bytes() > self.max_bytes:
                with self._db_lock, self._db:
                    count = self._db.execute(
                        "DELETE FROM ops_events WHERE seq IN (SELECT seq FROM ops_events ORDER BY seq LIMIT ?)",
                        (PRUNE_BATCH,)).rowcount
                deleted += count
                if not count:
                    break
            if deleted:
                with self._db_lock:
                    self._db.execute("PRAGMA incremental_vacuum")
        except sqlite3.Error as error:
            self.emit("log.prune_failed", "WARN", kind="system", message=f"日志清理失败（{type(error).__name__}）")
            return deleted
        if deleted:
            self.emit("log.pruned", "INFO", kind="system", rows_written=deleted,
                      message=f"已清理 {deleted} 条超过保留期或容量上限的日志")
        return deleted

    def _used_bytes(self):
        with self._db_lock:
            pages = self._db.execute("PRAGMA page_count").fetchone()[0]
            free = self._db.execute("PRAGMA freelist_count").fetchone()[0]
            size = self._db.execute("PRAGMA page_size").fetchone()[0]
        return (pages - free) * size

    # Reading

    def _where(self, filters):
        clauses, args = [], []
        for name in FILTER_FIELDS:
            value = filters.get(name)
            if value in (None, "", []):
                continue
            if name == "kind" and value == "dashboard":
                marks = ",".join("?" for _ in DASHBOARD_INPUTS)
                clauses.append(f"(dataset_id IN ({marks}) OR lane IN ('dashboard_repair', 'dashboard_check') "
                               "OR kind IN ('dashboard', 'realtime'))")
                args.extend(DASHBOARD_INPUTS)
                continue
            values = value if isinstance(value, (list, tuple)) else [value]
            clauses.append(f"{name} IN ({', '.join('?' for _ in values)})")
            args.extend(str(item) for item in values)
        levels = filters.get("level")
        if levels:
            levels = [levels] if isinstance(levels, str) else list(levels)
            levels = [item.upper() for item in levels if item.upper() in LEVELS]
            if levels:
                clauses.append(f"level IN ({', '.join('?' for _ in levels)})")
                args.extend(levels)
        if filters.get("partition_id"):
            clauses.append("partition_id LIKE ? ESCAPE '\\'")
            args.append(_like(filters["partition_id"]) + "%")
        if filters.get("q"):
            clauses.append("message LIKE ? ESCAPE '\\'")
            args.append(f"%{_like(filters['q'])}%")
        since, until = _utc_text(filters.get("since")), _utc_text(filters.get("until"))
        if since:
            clauses.append("ts >= ?")
            args.append(since)
        if until:
            clauses.append("ts <= ?")
            args.append(until)
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", args

    def _select(self, sql, args):
        with self._db_lock:
            cursor = self._db.execute(sql, args)
            names = [column[0] for column in cursor.description]
            return [_public_row(dict(zip(names, values))) for values in cursor.fetchall()]

    def execute(self, sql, args=()):
        """Run one write statement on the log database for companion tables such as alerts."""
        with self._db_lock, self._db:
            return self._db.execute(sql, args).rowcount

    def select(self, sql, args=()):
        with self._db_lock:
            cursor = self._db.execute(sql, args)
            names = [column[0] for column in cursor.description]
            return [dict(zip(names, values)) for values in cursor.fetchall()]

    def query(self, filters=None, *, before_seq=None, after_seq=None, limit=PAGE_LIMIT):
        where, args = self._where(filters or {})
        limit = max(1, min(int(limit), PAGE_LIMIT))
        order = "DESC"
        if before_seq is not None:
            where += (" AND " if where else " WHERE ") + "seq < ?"
            args.append(int(before_seq))
        if after_seq is not None:
            where += (" AND " if where else " WHERE ") + "seq > ?"
            args.append(int(after_seq))
            order = "ASC"
        rows = self._select(f"SELECT * FROM ops_events{where} ORDER BY seq {order} LIMIT ?", [*args, limit + 1])
        more = len(rows) > limit
        rows = rows[:limit]
        if order == "ASC":
            rows.reverse()
        return {"events": rows, "has_more": more,
                "next_before": rows[-1]["seq"] if more and after_seq is None else None,
                "latest_seq": rows[0]["seq"] if rows else after_seq}

    def get(self, event_id):
        rows = self._select("SELECT * FROM ops_events WHERE event_id = ?", [str(event_id)])
        return rows[0] if rows else None

    def export(self, filters=None, fmt="csv", *, limit=EXPORT_LIMIT):
        """Yield the filtered events oldest first as CSV (with BOM) or JSON lines."""
        where, args = self._where(filters or {})
        seq = 0
        remaining = limit
        if fmt == "csv":
            yield "\ufeff" + _csv_line(COLUMNS)
        while remaining > 0:
            clause = f"{where} {'AND' if where else 'WHERE'} seq > ?"
            rows = self._select(f"SELECT * FROM ops_events{clause} ORDER BY seq LIMIT ?",
                                [*args, seq, min(1000, remaining)])
            if not rows:
                return
            seq = rows[-1]["seq"]
            remaining -= len(rows)
            if fmt == "csv":
                yield "".join(_csv_line([_csv_value(row.get(name)) for name in COLUMNS]) for row in rows)
            else:
                yield "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)

    def summary(self, target_id=None, *, now=None):
        now = now or datetime.now(timezone.utc)
        target = " AND target_id = ?" if target_id else ""
        extra = [target_id] if target_id else []
        result = {}
        for label, span in (("hour", timedelta(hours=1)), ("day", timedelta(days=1)), ("week", RETENTION)):
            since = timestamp(now - span)
            counts = self._select(f"SELECT level, COUNT(*) AS count FROM ops_events WHERE ts >= ?{target} GROUP BY level",
                                  [since, *extra])
            result[label] = {row["level"]: row["count"] for row in counts}
        since = timestamp(now - timedelta(days=1))
        problems = f"ts >= ? AND level IN ('WARN', 'ERROR'){target}"
        for name in ("dataset_id", "error_code", "source"):
            result[f"top_{name}"] = self._select(
                f"SELECT {name} AS value, COUNT(*) AS count FROM ops_events WHERE {problems} AND {name} IS NOT NULL "
                f"GROUP BY {name} ORDER BY count DESC, value LIMIT 5", [since, *extra])
        result["latest_failures"] = self._select(
            f"SELECT * FROM ops_events WHERE seq IN (SELECT MAX(seq) FROM ops_events WHERE {problems} "
            f"AND dataset_id IS NOT NULL GROUP BY dataset_id) ORDER BY seq DESC LIMIT 20", [since, *extra])
        return result

    def status(self):
        with self._cond:
            queued = len(self._normal) + len(self._urgent) + len(self._pending)
        return {"file": self.path.name if self.path and not self.memory_only else None, "memory_only": self.memory_only,
                "error": self.error, "queued": queued, "retention_days": self.retention.days,
                "max_bytes": self.max_bytes, "write_failures": self._write_failures}


def _like(text):
    return str(text).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _public_row(row):
    for name in ("detail", "partition_params"):
        if row.get(name):
            try:
                row[name] = json.loads(row[name])
            except ValueError:
                pass
    if row.get("retryable") is not None:
        row["retryable"] = bool(row["retryable"])
    return row


def _csv_value(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return "" if value is None else value


def _csv_line(values):
    buffer = io.StringIO()
    csv.writer(buffer).writerow(values)
    return buffer.getvalue()


# Process-wide routing for code that has no handle on the JobManager.

def install(log):
    global _ACTIVE
    with _ACTIVE_LOCK:
        _ACTIVE = log
    _ensure_handler()


def uninstall(log):
    global _ACTIVE
    with _ACTIVE_LOCK:
        if _ACTIVE is log:
            _ACTIVE = None


def active():
    context = _CONTEXT.get() or {}
    return context.get("log") or _ACTIVE


def emit(event, level="INFO", **fields):
    log = active()
    if log is None:
        return None
    try:
        return log.emit(event, level, **fields)
    except Exception:
        return None


def exception(event, error, **fields):
    log = active()
    if log is None:
        return None
    try:
        return log.exception(event, error, **fields)
    except Exception:
        return None


def add_secret(value):
    log = active()
    if log is not None:
        log.add_secret(value)


@contextmanager
def bind(**fields):
    """Attach run, dataset or partition fields to events emitted in this context."""
    current = dict(_CONTEXT.get() or {})
    current.update({key: value for key, value in fields.items() if value is not None})
    token = _CONTEXT.set(current)
    try:
        yield
    finally:
        _CONTEXT.reset(token)


def enter(**fields):
    """Replace this thread's context fields for the rest of a long-running worker loop."""
    current = dict(_CONTEXT.get() or {})
    for key, value in fields.items():
        if value is None:
            current.pop(key, None)
        else:
            current[key] = value
    _CONTEXT.set(current)


def carry(function):
    """Bind a callable to a copy of the caller's context, for thread pool submissions."""
    context = copy_context()
    return lambda *args, **kwargs: context.run(function, *args, **kwargs)


@contextmanager
def request_stats(stats):
    token = _REQUEST_STATS.set(stats)
    try:
        yield stats
    finally:
        _REQUEST_STATS.reset(token)


def note_retry(wait_seconds=0.0):
    stats = _REQUEST_STATS.get()
    if stats is not None:
        stats["retries"] = stats.get("retries", 0) + 1
        stats["retry_wait_ms"] = stats.get("retry_wait_ms", 0) + int(wait_seconds * 1000)


def note_request_id(value):
    stats = _REQUEST_STATS.get()
    if stats is not None and value:
        stats["request_id"] = str(value)[:64]


def current_stats():
    return _REQUEST_STATS.get()


class OpsLogHandler(logging.Handler):
    """Copy financedb warnings into the active operations log."""

    def emit(self, record):
        if getattr(record, "ops_log", True) is False or getattr(_GUARD, "active", False):
            return
        log = active()
        if log is None:
            return
        _GUARD.active = True
        try:
            level = "ERROR" if record.levelno >= logging.ERROR else "WARN"
            detail = {"logger": record.name}
            fields = {}
            if record.exc_info and record.exc_info[1] is not None:
                fields = error_fields(record.exc_info[1], with_traceback=True, redactor=log.redactor)
                detail["traceback"] = fields.pop("traceback")
            log.emit("system.logger", level, kind="system", message=record.getMessage(), detail=detail, **fields)
        except Exception:
            pass
        finally:
            _GUARD.active = False


_HANDLER = None


def _ensure_handler():
    global _HANDLER
    if _HANDLER is not None:
        return
    logger = logging.getLogger("financedb")
    _HANDLER = OpsLogHandler(logging.WARNING)
    logger.addHandler(_HANDLER)
    # A handler on this logger disables Python's last-resort stderr output; keep warnings on stderr.
    stream = logging.StreamHandler(sys.stderr)
    stream.setLevel(logging.WARNING)
    stream.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
    logger.addHandler(stream)
