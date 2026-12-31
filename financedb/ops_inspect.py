"""Read-only inspection summaries for a dedicated inspect credential.

The inspect endpoints never start jobs, never write the business database, and
never return secrets, hosts, full logs, or business rows.
"""

from __future__ import annotations

from datetime import datetime, timezone

from .coverage import code_checked
from .ops import FRESHNESS_LOG_INTERVAL, table_run_state
from .ops_alerts import STALE_GRACE


INSPECT_HEADER = "X-Inspect-Key"
INSPECT_ENV = "FINANCEDB_INSPECT_KEY"
LIST_LIMIT = 40
MESSAGE_LIMIT = 160
TARGET_NOTES = {
    "ready": "目标库已连接",
    "unavailable": "目标库不可用",
    "needs_password": "目标库需要密码",
}
FAILED_RUN_STATES = {"failed", "partial", "stopped"}


def inspect_key_configured(value: str | None) -> bool:
    return bool(value)


def parse_inspect_key(value: str | None) -> str:
    key = (value or "").strip()
    if not key:
        return ""
    if not key.isascii() or len(key) < 16 or not all(33 <= ord(character) <= 126 for character in key):
        raise ValueError("FINANCEDB_INSPECT_KEY 须至少 16 位可见 ASCII 字符")
    return key


def _clip(text, limit=MESSAGE_LIMIT):
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


def _target_note(status):
    return TARGET_NOTES.get(status, "目标库状态未知")


def _log_health(status):
    if not status:
        return {"memory_only": True, "write_failures": 0, "queued": 0, "error": False}
    return {
        "memory_only": bool(status.get("memory_only")),
        "write_failures": int(status.get("write_failures") or 0),
        "queued": int(status.get("queued") or 0),
        "error": bool(status.get("error")),
    }


def _alert_item(alert):
    return {
        "rule": alert.get("rule"),
        "subject": alert.get("subject"),
        "level": alert.get("level"),
        "count": alert.get("count"),
        "first_ts": alert.get("first_ts"),
        "last_ts": alert.get("last_ts"),
        "title": _clip(alert.get("title") or "", 80),
    }


def _freshness_row(row, *, status):
    item = {
        "dataset_id": row.get("dataset_id"),
        "status": status,
        "expected_date": row.get("expected_date"),
        "max_date": row.get("max_date"),
        "reason": _clip(row.get("reason") or ""),
    }
    for key in ("updated", "complete_date", "coverage_ratio"):
        if key in row:
            item[key] = row.get(key)
    return item


def _coverage_from_freshness(report):
    rows = []
    if not report:
        return rows
    seen = set()
    for group in ("stale_tables", "unknown_tables", "snapshot_tables"):
        for row in report.get(group) or []:
            dataset_id = row.get("dataset_id")
            if not dataset_id or dataset_id in seen or not code_checked(dataset_id):
                continue
            seen.add(dataset_id)
            item = {"dataset_id": dataset_id, "max_date": row.get("max_date")}
            if "coverage_ratio" in row or "updated" in row or "complete_date" in row:
                item.update(
                    updated=row.get("updated"),
                    complete_date=row.get("complete_date"),
                    coverage_ratio=row.get("coverage_ratio"),
                )
            else:
                item["coverage_pending"] = True
            rows.append(item)
            if len(rows) >= LIST_LIMIT:
                return rows
    return rows


def empty_health(*, started_at, code_version):
    return {
        "status": "ok",
        "started_at": started_at,
        "code_version": code_version,
        "target": {"status": "unavailable", "note": "当前没有运营工作台"},
        "token_saved": False,
        "ops_log": _log_health(None),
    }


def build_health(jobs, *, started_at, code_version):
    if jobs is None:
        return empty_health(started_at=started_at, code_version=code_version)
    target = jobs.target_state()
    status = target.get("status") or "unavailable"
    return {
        "status": "ok",
        "started_at": started_at,
        "code_version": code_version,
        "target": {"status": status, "note": _target_note(status)},
        "token_saved": bool(getattr(jobs, "_token_saved", False) or getattr(jobs, "_token", "")),
        "ops_log": _log_health(jobs.ops_log.status() if getattr(jobs, "ops_log", None) else None),
    }


def _cached_counts(jobs):
    cache = getattr(jobs, "_status_cache", None)
    counts = list(getattr(cache, "counts", None) or [])
    if counts:
        return counts, False
    store = getattr(jobs, "store", None)
    if store is None:
        return [], True
    try:
        summaries = store.dataset_count_summaries()
    except Exception:
        return [], True
    return [summaries[key] for key in sorted(summaries)], False


def _runtime(jobs):
    if hasattr(jobs, "inspect_runtime"):
        return jobs.inspect_runtime()
    return {"active_jobs": [], "job_slots": {}, "pending_writes": [], "table_runs": {}}


def _failed_tables(jobs, runtime):
    rows = []
    runs = runtime.get("table_runs") or {}
    profiles = getattr(jobs, "profiles", {}) or {}
    for dataset_id, run in runs.items():
        status = run.get("last_status")
        run_state = table_run_state(status)
        if run_state not in FAILED_RUN_STATES:
            continue
        profile = profiles.get(dataset_id) or {}
        rows.append({
            "dataset_id": dataset_id,
            "run_state": run_state,
            "last_status": status,
            "last_finished_at": run.get("last_finished_at") or run.get("last_started_at"),
            "message": _clip(run.get("last_message") or ""),
            "title": profile.get("title") or dataset_id,
        })
    rows.sort(key=lambda item: item.get("last_finished_at") or "", reverse=True)
    return rows[:LIST_LIMIT]


def _active_jobs(runtime):
    items = []
    for job in runtime.get("active_jobs") or []:
        items.append({
            "id": job.get("id"),
            "lane": job.get("lane"),
            "status": job.get("status"),
            "dataset_count": job.get("dataset_count"),
        })
        if len(items) >= LIST_LIMIT:
            break
    slots = runtime.get("job_slots") or {}
    pending = runtime.get("pending_writes") or []
    return items, {
        "limit": slots.get("limit"),
        "running": slots.get("running"),
        "queued": slots.get("queued"),
    }, [str(name) for name in pending][:LIST_LIMIT]


def _freshness_block(jobs):
    cached = jobs.cached_freshness() if hasattr(jobs, "cached_freshness") else None
    report = (cached or {}).get("report")
    checked_at = (cached or {}).get("checked_at")
    age = (cached or {}).get("age_seconds")
    stale_cache = report is None or age is None or age > FRESHNESS_LOG_INTERVAL
    stale_tables = [_freshness_row(row, status="stale") for row in (report or {}).get("stale_tables") or []]
    unknown_tables = [_freshness_row(row, status="unknown") for row in (report or {}).get("unknown_tables") or []]
    snapshot_stale = [
        _freshness_row(row, status="stale")
        for row in (report or {}).get("snapshot_tables") or []
        if row.get("status") == "stale"
    ]
    overdue = []
    seen = {}
    if hasattr(jobs, "stale_since"):
        seen = jobs.stale_since()
    now = datetime.now(timezone.utc)
    for dataset_id, started in seen.items():
        moment = started if isinstance(started, datetime) else None
        if moment is None:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        if now - moment >= STALE_GRACE:
            overdue.append({"dataset_id": dataset_id, "stale_since": moment.isoformat()})
        if len(overdue) >= LIST_LIMIT:
            break
    return {
        "freshness_checked_at": checked_at,
        "freshness_stale_cache": stale_cache,
        "fresh": (report or {}).get("fresh", 0) if report else 0,
        "stale": len(stale_tables) + len(snapshot_stale),
        "unknown": (report or {}).get("unknown", 0) if report else 0,
        "total": (report or {}).get("total", 0) if report else 0,
        "stale_tables": (stale_tables + snapshot_stale)[:LIST_LIMIT],
        "unknown_tables": unknown_tables[:LIST_LIMIT],
        "overdue_tables": overdue,
        "note": "表级最新日期不等于每个代码都已更新。新鲜度来自工作台已缓存的检测结果。",
    }


def _coverage_block(jobs, freshness):
    counts, counts_stale = _cached_counts(jobs)
    initialized = list((getattr(jobs, "_initialized_categories", None) or {}).keys())
    lagging = []
    for row in freshness.get("stale_tables") or []:
        lagging.append({
            "dataset_id": row.get("dataset_id"),
            "max_date": row.get("max_date"),
            "expected_date": row.get("expected_date"),
        })
        if len(lagging) >= LIST_LIMIT:
            break
    empty = [
        {"dataset_id": item.get("dataset_id"), "row_count": item.get("row_count") or 0}
        for item in counts if not item.get("row_count")
    ][:LIST_LIMIT]
    cached = jobs.cached_freshness() if hasattr(jobs, "cached_freshness") else None
    code_tables = _coverage_from_freshness((cached or {}).get("report"))
    pending = [item["dataset_id"] for item in code_tables if item.get("coverage_pending")]
    return {
        "initialized_categories": len(initialized),
        "tables_with_stats": len(counts),
        "counts_stale_cache": counts_stale,
        "lagging_tables": lagging,
        "empty_tables": empty,
        "code_coverage": code_tables,
        "coverage_pending": pending,
        "note": "表级最新日期不等于每个代码都已更新。代码覆盖只使用已缓存的检测结果。",
    }


def _alerts_block(jobs):
    target = jobs.target_id() if hasattr(jobs, "target_id") else None
    alerts = jobs.alerts.list(target_id=target) if getattr(jobs, "alerts", None) else []
    summary = jobs.alerts.summary(target) if getattr(jobs, "alerts", None) else {
        "open": 0, "error": 0, "warn": 0,
    }
    return {
        "open": summary.get("open", 0),
        "error": summary.get("error", 0),
        "warn": summary.get("warn", 0),
        "items": [_alert_item(alert) for alert in alerts[:LIST_LIMIT]],
        "note": "需要细节时请到工作台运行日志查看。",
    }


def build_summary(jobs, *, started_at, code_version):
    health = build_health(jobs, started_at=started_at, code_version=code_version)
    if jobs is None:
        freshness = {
            "freshness_checked_at": None, "freshness_stale_cache": True,
            "fresh": 0, "stale": 0, "unknown": 0, "total": 0,
            "stale_tables": [], "unknown_tables": [], "overdue_tables": [],
            "note": "表级最新日期不等于每个代码都已更新。新鲜度来自工作台已缓存的检测结果。",
        }
        return {
            **health,
            "coverage": {
                "initialized_categories": 0, "tables_with_stats": 0, "counts_stale_cache": True,
                "lagging_tables": [], "empty_tables": [], "code_coverage": [], "coverage_pending": [],
                "note": "表级最新日期不等于每个代码都已更新。代码覆盖只使用已缓存的检测结果。",
            },
            "freshness": freshness,
            "jobs": {"active": [], "failed_tables": [], "job_slots": {}, "pending_writes": []},
            "alerts": {"open": 0, "error": 0, "warn": 0, "items": [], "note": "需要细节时请到工作台运行日志查看。"},
        }
    freshness = _freshness_block(jobs)
    runtime = _runtime(jobs)
    active, slots, pending = _active_jobs(runtime)
    return {
        **health,
        "coverage": _coverage_block(jobs, freshness),
        "freshness": freshness,
        "jobs": {
            "active": active,
            "failed_tables": _failed_tables(jobs, runtime),
            "job_slots": slots,
            "pending_writes": pending,
        },
        "alerts": _alerts_block(jobs),
    }


# Imported by tests that assert the inspect payload never grows these names.
FORBIDDEN_KEYS = frozenset({
    "token", "password", "has_token", "mysql", "host", "username", "sqlite_path",
    "api_key", "inspect_key", "cookie", "session", "events", "detail", "traceback",
    "pid", "thread", "upstream_host", "last_event_id", "filters", "rows",
    "partition_params", "missing_codes",
})
