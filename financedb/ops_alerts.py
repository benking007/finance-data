"""Workbench alerts derived from the operations log.

Rules run on the log writer thread after each stored batch, plus a periodic check from the
schedule loop for conditions that show up as missing events (schedules that did not run,
tables that stay stale). Alerts are only shown in the workbench; nothing is pushed elsewhere.
"""

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import secrets
import sqlite3
import threading

from . import ops_log


DEDUPE = timedelta(hours=1)
KEEP_CLOSED = timedelta(days=7)
PARTITION_STREAK = 3
DATASET_STREAK = 2
REALTIME_STREAK = 3
SOURCE_STREAK = 5
SCHEDULE_GRACE = timedelta(minutes=30)
STALE_GRACE = timedelta(hours=2)
LIST_LIMIT = 100

SCHEMA = """
CREATE TABLE IF NOT EXISTS ops_alerts (
    alert_id TEXT PRIMARY KEY,
    target_id TEXT NOT NULL DEFAULT '',
    rule TEXT NOT NULL,
    subject TEXT NOT NULL,
    level TEXT NOT NULL,
    title TEXT NOT NULL,
    message TEXT,
    filters TEXT,
    count INTEGER NOT NULL DEFAULT 1,
    first_ts TEXT NOT NULL,
    last_ts TEXT NOT NULL,
    last_event_id TEXT,
    acknowledged_at TEXT,
    acknowledged_by TEXT,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS ops_alerts_open ON ops_alerts (target_id, rule, subject, last_ts);
"""

RULE_TITLES = {
    "dataset_failing": "数据表连续失败",
    "token_invalid": "Tushare Token 失效",
    "quota": "Tushare 频次或积分不足",
    "target_unreachable": "目标数据库连不上",
    "realtime_failing": "实时快照连续失败",
    "realtime_source": "实时来源连续失败",
    "schedule_missed": "定时任务没有按时运行",
    "freshness_stale": "数据表持续过期",
    "log_health": "运行日志异常",
}
PARTITION_FAILURES = {"partition.failed", "partition.write_failed"}


def _now(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _detail(row):
    value = row.get("detail")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return {}
    return value or {}


class OpsAlerts:
    def __init__(self, log):
        self.log = log
        self._lock = threading.Lock()
        self._partition_streak = Counter()
        self._dataset_streak = Counter()
        self._realtime_streak = Counter()
        self._source_streak = {}
        self._last_prune = None
        try:
            with log._db_lock:
                log._db.executescript(SCHEMA)
            self.ready = True
        except Exception:
            self.ready = False
        try:
            # Restore open subjects so a successful first poll after a restart can close them.
            for alert in self.list(rule="realtime_source"):
                filters = alert["filters"]
                dataset = filters.get("dataset_id")
                if not dataset:
                    # Older alerts only tracked the source name, which is ambiguous by itself.
                    event = log.get(alert["last_event_id"]) or {}
                    dataset = event.get("dataset_id")
                if dataset and filters.get("source"):
                    key = (alert["target_id"], dataset, filters["source"])
                    self._source_streak[key] = (0, None, alert["subject"])
        except (sqlite3.Error, ValueError, TypeError):
            log.emit("alert.restore_failed", "WARN", kind="alert", message="未能恢复实时来源告警，本次重新计数。")
        log.subscribe(self.observe)

    # Event rules

    def observe(self, rows):
        for row in rows:
            if row.get("kind") == "alert":
                continue
            try:
                self._observe(row)
            except Exception:
                continue

    def _observe(self, row):
        event, target, dataset = row["event"], row.get("target_id") or "", row.get("dataset_id")
        code = row.get("error_code")
        stamp = row.get("ts")
        if code in ("token_invalid", "quota"):
            self.raise_alert(code, "tushare", "ERROR" if code == "token_invalid" else "WARN", row["message"],
                             target_id=target, filters={"error_code": code}, event_id=row["event_id"], ts=stamp)
        if event == "token.changed":
            self.resolve("token_invalid", "tushare", target_id=target)
            self.resolve("quota", "tushare", target_id=target)

        if event in ("target.unreachable", "target.connect_failed"):
            self.raise_alert("target_unreachable", "target", "ERROR", row["message"], target_id=target,
                             filters={"kind": "target"}, event_id=row["event_id"], ts=stamp)
        elif event in ("target.connected", "target.switched"):
            self.resolve("target_unreachable", "target", target_id=target)

        if dataset and row.get("kind") == "partition":
            key = (target, dataset)
            with self._lock:
                if event in PARTITION_FAILURES:
                    self._partition_streak[key] += 1
                    streak = self._partition_streak[key]
                else:
                    self._partition_streak.pop(key, None)
                    streak = 0
            if streak >= PARTITION_STREAK:
                self.raise_alert("dataset_failing", dataset, "ERROR",
                                 f"{dataset} 连续 {streak} 个分片失败：{row['message'] or ''}", target_id=target,
                                 filters={"dataset_id": dataset}, event_id=row["event_id"], ts=stamp)
        if dataset and event == "dataset.finished":
            key = (target, dataset)
            status = row.get("status")
            with self._lock:
                if status == "failed":
                    self._dataset_streak[key] += 1
                    streak = self._dataset_streak[key]
                elif status in ("complete", "partial", "initialized"):
                    self._dataset_streak.pop(key, None)
                    streak = 0
                else:
                    streak = self._dataset_streak[key]
            if status == "failed" and streak >= DATASET_STREAK:
                self.raise_alert("dataset_failing", dataset, "ERROR",
                                 f"{dataset} 连续 {streak} 次任务失败：{row['message'] or ''}", target_id=target,
                                 filters={"dataset_id": dataset}, event_id=row["event_id"], ts=stamp)
            elif status == "complete":
                with self._lock:
                    self._partition_streak.pop(key, None)
                self.resolve("dataset_failing", dataset, target_id=target)

        if event == "realtime.cycle_finished":
            self._observe_realtime_cycle(row, target, stamp)
        elif event == "realtime.cycle_crashed":
            self._realtime_failure(row, target, stamp)
        elif event == "realtime.source_failed" and dataset and row.get("source"):
            # Both the metal feed and industry flow use 东方财富. Similarly jin.js can
            # appear in two datasets. Their individual failures must never be added together.
            source = row["source"]
            key = (target, dataset, source)
            with self._lock:
                previous, _, subject = self._source_streak.get(key, (0, None, f"{dataset} · {source}"))
                streak = previous + 1
                self._source_streak[key] = (streak, row.get("run_id"), subject)
            if streak >= SOURCE_STREAK:
                self.raise_alert("realtime_source", subject, "WARN",
                                 f"{dataset} 的实时来源 {source} 连续 {streak} 次失败：{row['message'] or ''}",
                                 target_id=target,
                                 filters={"event": "realtime.source_failed", "dataset_id": dataset, "source": source},
                                 event_id=row["event_id"], ts=stamp)

        if event in ("log.dropped", "log.write_failed", "log.prune_failed"):
            self.raise_alert("log_health", event, "WARN", row["message"], target_id=target,
                             filters={"kind": "system"}, event_id=row["event_id"], ts=stamp)

        if event == "freshness.recovered" and dataset:
            self.resolve("freshness_stale", dataset, target_id=target)

    def _observe_realtime_cycle(self, row, target, stamp):
        if row.get("status") == "failed":
            self._realtime_failure(row, target, stamp)
            return
        if row.get("status") not in ("complete", "partial"):
            return
        reports = _detail(row).get("reports") or []
        healthy = {item.get("id") for item in reports if item.get("status") == "complete"}
        run_id = row.get("run_id")
        with self._lock:
            self._realtime_streak.pop(target, None)
            # A fallback can complete a dataset despite one source failing on this very run.
            recovered = [key for key, (_, failed_run, _) in self._source_streak.items()
                         if key[0] == target and key[1] in healthy and (not run_id or run_id != failed_run)]
            subjects = [self._source_streak.pop(key)[2] for key in recovered]
        self.resolve("realtime_failing", "realtime", target_id=target)
        for subject in subjects:
            self.resolve("realtime_source", subject, target_id=target)

    def _realtime_failure(self, row, target, stamp):
        with self._lock:
            self._realtime_streak[target] += 1
            streak = self._realtime_streak[target]
        if streak >= REALTIME_STREAK:
            self.raise_alert("realtime_failing", "realtime", "ERROR",
                             f"实时快照连续 {streak} 轮失败：{row['message'] or ''}", target_id=target,
                             filters={"kind": "realtime"}, event_id=row["event_id"], ts=stamp)

    # Periodic rules

    def check(self, *, target_id, overdue=(), stale_since=None, now=None):
        """Raise or resolve alerts for missed schedules and tables that stay stale."""
        moment = _now(now)
        overdue_keys = set()
        for subject, due, reason, filters in overdue:
            due = due.astimezone(timezone.utc) if due.tzinfo else due.replace(tzinfo=timezone.utc)
            if moment - due < SCHEDULE_GRACE:
                continue
            overdue_keys.add(subject)
            local = due.astimezone(timezone(timedelta(hours=8))).strftime("%m-%d %H:%M")
            self.raise_alert("schedule_missed", subject, "WARN",
                             f"{subject} 计划 {local}（北京时间）运行，已过 30 分钟仍未启动。{reason or ''}".strip(),
                             target_id=target_id, filters=filters, now=moment)
        for alert in self.list(target_id=target_id, rule="schedule_missed"):
            if alert["subject"] not in overdue_keys:
                self.resolve("schedule_missed", alert["subject"], target_id=target_id, now=moment)
        for dataset_id, since in (stale_since or {}).items():
            if moment - since.astimezone(timezone.utc) >= STALE_GRACE:
                hours = int((moment - since.astimezone(timezone.utc)).total_seconds() // 3600)
                self.raise_alert("freshness_stale", dataset_id, "WARN",
                                 f"{dataset_id} 已连续 {hours} 小时以上处于过期状态", target_id=target_id,
                                 filters={"dataset_id": dataset_id}, now=moment)
        if self._last_prune is None or moment - self._last_prune >= timedelta(hours=1):
            self._last_prune = moment
            self.prune(moment)

    # Storage

    def raise_alert(self, rule, subject, level, message, *, target_id="", filters=None, event_id=None, ts=None,
                    now=None):
        if not self.ready:
            return None
        stamp = ts or ops_log.timestamp(_now(now))
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        message = self.log.redactor.text(message or "")[:ops_log.MESSAGE_LIMIT]
        subject = str(subject)[:128]
        with self._lock:
            latest = self.log.select(
                "SELECT * FROM ops_alerts WHERE target_id = ? AND rule = ? AND subject = ? "
                "ORDER BY first_ts DESC LIMIT 1", (target_id, rule, subject))
            latest = latest[0] if latest else None
            if latest and not latest["acknowledged_at"] and not latest["resolved_at"]:
                self.log.execute(
                    "UPDATE ops_alerts SET count = count + 1, last_ts = ?, message = ?, level = ?, last_event_id = ? "
                    "WHERE alert_id = ?",
                    (max(stamp, latest["last_ts"]), message, _higher(level, latest["level"]),
                     event_id or latest["last_event_id"], latest["alert_id"]))
                return latest["alert_id"]
            closed_at = latest and (latest["resolved_at"] or latest["acknowledged_at"])
            if closed_at and moment - datetime.fromisoformat(closed_at.replace("Z", "+00:00")) < DEDUPE:
                return None
            alert_id = secrets.token_hex(8)
            self.log.execute(
                "INSERT INTO ops_alerts (alert_id, target_id, rule, subject, level, title, message, filters, count, "
                "first_ts, last_ts, last_event_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
                (alert_id, target_id, rule, subject, level, RULE_TITLES.get(rule, rule), message,
                 json.dumps(filters or {}, ensure_ascii=False), stamp, stamp, event_id))
        self.log.emit("alert.raised", level, kind="alert", target_id=target_id or None, status="open",
                      message=f"{RULE_TITLES.get(rule, rule)}：{message}", detail={"alert_id": alert_id, "rule": rule,
                                                                                 "subject": subject})
        return alert_id

    def resolve(self, rule, subject, *, target_id="", now=None):
        if not self.ready:
            return 0
        with self._lock:
            return self.log.execute(
                "UPDATE ops_alerts SET resolved_at = ? WHERE target_id = ? AND rule = ? AND subject = ? "
                "AND resolved_at IS NULL AND acknowledged_at IS NULL",
                (ops_log.timestamp(_now(now)), target_id, rule, str(subject)[:128]))

    def acknowledge(self, alert_id=None, *, user, target_id=None, now=None):
        """Acknowledge one alert, or every open alert of a target when alert_id is None."""
        if not self.ready:
            return 0
        clause, args = "acknowledged_at IS NULL AND resolved_at IS NULL", []
        if alert_id is not None:
            clause += " AND alert_id = ?"
            args.append(str(alert_id)[:32])
        if target_id is not None:
            clause += " AND target_id = ?"
            args.append(target_id)
        with self._lock:
            count = self.log.execute(f"UPDATE ops_alerts SET acknowledged_at = ?, acknowledged_by = ? WHERE {clause}",
                                     (ops_log.timestamp(_now(now)), str(user)[:64], *args))
        if count:
            self.log.emit("alert.acknowledged", "INFO", kind="alert", target_id=target_id,
                          message=f"{user} 确认了 {count} 条告警", detail={"alert_id": alert_id})
        return count

    def list(self, *, target_id=None, rule=None, include_closed=False, limit=LIST_LIMIT):
        if not self.ready:
            return []
        clauses, args = [], []
        if target_id is not None:
            clauses.append("target_id = ?")
            args.append(target_id)
        if rule is not None:
            clauses.append("rule = ?")
            args.append(rule)
        if not include_closed:
            clauses.append("acknowledged_at IS NULL AND resolved_at IS NULL")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.log.select(f"SELECT * FROM ops_alerts{where} ORDER BY last_ts DESC LIMIT ?", (*args, int(limit)))
        for row in rows:
            row["filters"] = json.loads(row["filters"] or "{}")
            row["open"] = not (row["acknowledged_at"] or row["resolved_at"])
        return rows

    def summary(self, target_id=None):
        alerts = self.list(target_id=target_id, limit=LIST_LIMIT)
        levels = Counter(alert["level"] for alert in alerts)
        return {"open": len(alerts), "error": levels.get("ERROR", 0), "warn": levels.get("WARN", 0),
                "latest": alerts[:3]}

    def prune(self, now=None):
        cutoff = ops_log.timestamp(_now(now) - KEEP_CLOSED)
        try:
            return self.log.execute("DELETE FROM ops_alerts WHERE last_ts < ? AND (resolved_at IS NOT NULL "
                                    "OR acknowledged_at IS NOT NULL)", (cutoff,))
        except Exception:
            return 0


def _higher(left, right):
    return left if ops_log.LEVELS.get(left, 0) >= ops_log.LEVELS.get(right, 0) else right
