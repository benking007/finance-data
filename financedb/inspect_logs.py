"""Redacted recent workbench logs for remote inspection.

The workbench writes a local snapshot. The public API only reads that snapshot
and never opens an administrator session or the full operations log.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile

from .ops_log import HIDDEN, Redactor


SNAPSHOT_ENV = "FINANCEDB_INSPECT_LOG_SNAPSHOT"
LOG_LIMIT = 50
MESSAGE_LIMIT = 160
ITEM_KEYS = ("ts", "level", "dataset_id", "run_id", "message")
LEVELS = frozenset({"DEBUG", "INFO", "WARN", "ERROR"})

_TRACEBACK = re.compile(r"(?is)traceback \(most recent call last\):.*")
_FILE_FRAME = re.compile(r'(?i)\bfile "[^"]+", line \d+(?:, in \S+)?')
_URL = re.compile(r"(?i)\b(?:https?|mysql(?:\+\w+)?|sqlite|postgres(?:ql)?)://[^\s]+")
_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b")
_LOCALHOST = re.compile(r"(?i)\b(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?\b")
_HOST_PORT = re.compile(r"\b(?:[A-Za-z][A-Za-z0-9-]*\.)+[A-Za-z]{2,}(?::\d{1,5})?\b")
_UNIX_PATH = re.compile(r"(?<![\w.])(?:/(?:[\w.\-]+/)+[\w.\-]+)")
_WIN_PATH = re.compile(r"(?i)\b[A-Z]:\\[^\s]+")
_HOST_ASSIGN = re.compile(
    r"(?i)\b(?:host|hostname|mysql_host|db_host|server)\s*[:=]\s*[^\s,;]+"
)
_PORT_ASSIGN = re.compile(r"(?i)\b(?:port|mysql_port|db_port)\s*[:=]\s*\d{1,5}")
_DB_ASSIGN = re.compile(
    r"(?i)\b(?:database|dbname|db_name|schema|db)\s*[:=]\s*[^\s,;]+"
)
_COOKIE = re.compile(r"(?i)\b(?:cookie|set-cookie|session(?:id)?)\s*[:=]\s*[^\s;]+")
_REDACTOR = Redactor()


def snapshot_path_for_log(log_path) -> Path | None:
    configured = os.environ.get(SNAPSHOT_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    if not log_path:
        return None
    path = Path(log_path)
    name = path.name
    suffix = ".ops-log.sqlite3"
    if name.endswith(suffix):
        return path.with_name(name[: -len(suffix)] + ".ops-inspect-logs.json")
    return path.with_name(f"{path.stem}.ops-inspect-logs.json")


def configured_snapshot_path() -> Path | None:
    configured = os.environ.get(SNAPSHOT_ENV, "").strip()
    return Path(configured).expanduser() if configured else None


def redact_inspect_message(text) -> str:
    value = _REDACTOR.text(" ".join(str(text or "").split())) or ""
    value = _TRACEBACK.sub("[traceback]", value)
    value = _FILE_FRAME.sub("[traceback]", value)
    value = _URL.sub("[url]", value)
    value = _COOKIE.sub(HIDDEN, value)
    value = _HOST_ASSIGN.sub(HIDDEN, value)
    value = _PORT_ASSIGN.sub(HIDDEN, value)
    value = _DB_ASSIGN.sub(HIDDEN, value)
    value = _IPV4.sub("[host]", value)
    value = _LOCALHOST.sub("[host]", value)
    value = _HOST_PORT.sub("[host]", value)
    value = _UNIX_PATH.sub("[path]", value)
    value = _WIN_PATH.sub("[path]", value)
    value = " ".join(value.split())
    if len(value) <= MESSAGE_LIMIT:
        return value
    return value[: MESSAGE_LIMIT - 1] + "…"


def _clip_id(value, limit=64):
    text = str(value or "").strip()
    if not text:
        return None
    return text[:limit]


def public_log_item(row) -> dict:
    level = str(row.get("level") or "").upper()
    if level not in LEVELS:
        level = "INFO"
    return {
        "ts": row.get("ts"),
        "level": level,
        "dataset_id": _clip_id(row.get("dataset_id"), 64),
        "run_id": _clip_id(row.get("run_id"), 64),
        "message": redact_inspect_message(row.get("message") or row.get("event") or ""),
    }


def build_log_snapshot(events, *, updated_at=None) -> dict:
    items = [public_log_item(row) for row in list(events or [])[:LOG_LIMIT]]
    return {
        "updated_at": updated_at or datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "items": items,
    }


def write_log_snapshot(path, events, *, updated_at=None) -> bool:
    if path is None:
        return False
    target = Path(path)
    payload = build_log_snapshot(events, updated_at=updated_at)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
                handle.write("\n")
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, target)
            os.chmod(target, 0o600)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return True
    except OSError:
        return False


def empty_inspect_logs(*, available=False, limit=LOG_LIMIT):
    return {
        "available": available,
        "updated_at": None,
        "limit": limit,
        "items": [],
        "note": "只返回最近运行日志的时间、级别、任务或表，以及一句脱敏消息。",
    }


def read_inspect_logs(path=None, *, limit=LOG_LIMIT) -> dict:
    limit = max(1, min(int(limit), LOG_LIMIT))
    target = Path(path) if path else None
    result = empty_inspect_logs(available=False, limit=limit)
    if target is None:
        return result
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return result
    if not isinstance(payload, dict):
        return result
    items = []
    for row in payload.get("items") or []:
        if not isinstance(row, dict):
            continue
        items.append(public_log_item(row))
        if len(items) >= limit:
            break
    result.update({
        "available": True,
        "updated_at": payload.get("updated_at"),
        "items": items,
    })
    return result
