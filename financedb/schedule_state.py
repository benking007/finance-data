"""Normalize persisted table plans and inherit the selected legacy schedules."""

from collections.abc import Mapping
from copy import deepcopy
from datetime import date, datetime
import re
from zoneinfo import ZoneInfo


TABLE_SCHEDULE_OPERATION = "table_incremental"
DEFAULT_TABLE_PLAN = {"enabled": False, "time": None, "enabled_since": None}
_LOCAL_ZONE = ZoneInfo("Asia/Shanghai")
_PLAN_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_LEGACY_RUN_FIELDS = ("id", "last_started_at", "last_finished_at", "last_status", "last_message", "last_trigger")


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _enabled_since(value):
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    return value if when.tzinfo else when.replace(tzinfo=_LOCAL_ZONE).isoformat()


def _target(value):
    try:
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", value):
            return datetime.fromisoformat(value).isoformat(timespec="minutes")
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        return None


def _plan(value):
    clock = value.get("time")
    plan = {
        "enabled": value.get("enabled") is True,
        "time": clock if isinstance(clock, str) and _PLAN_CLOCK.fullmatch(clock) else None,
        "enabled_since": _enabled_since(value.get("enabled_since")),
    }
    if target := _target(value.get("last_target")):
        plan["last_target"] = target
    if value.get("explicit") is True:
        plan["explicit"] = True
    return plan


def normalize_table_schedule(profiles, saved):
    """Keep recognized dataset entries and make optional clocks and dates safe to read."""
    saved = _mapping(saved)
    plans = {dataset_id: _plan(value) for dataset_id, value in _mapping(saved.get("plans")).items()
             if dataset_id in profiles and isinstance(value, Mapping)}
    runs = {dataset_id: deepcopy(dict(value)) for dataset_id, value in _mapping(saved.get("runs")).items()
            if dataset_id in profiles and isinstance(value, Mapping)}
    for run in runs.values():
        attempts = run.get("attempts")
        run["attempts"] = attempts if type(attempts) is int and attempts >= 0 else 0
        if "last_target" in run:
            run["last_target"] = _target(run["last_target"])
    return {"plans": plans, "runs": runs}


def inherit_table_plans(profiles, legacy_rows, legacy_effective_defaults=None):
    """Inherit resolved selections, user clock overrides and preceding run metadata."""
    defaults = legacy_effective_defaults or {}
    plans, runs = {}, {}
    for row in legacy_rows:
        default_time = row.get("default_time", defaults.get(row.get("category")))
        clock = row.get("time")
        plan = _plan(dict(row, time=None if clock == default_time else clock))
        run = {field: row[field] for field in _LEGACY_RUN_FIELDS if row.get(field) is not None}
        if "last_target" in plan:
            run["last_target"] = plan["last_target"]
        for dataset_id in row.get("datasets") or ():
            if dataset_id in profiles and dataset_id not in plans:
                plans[dataset_id] = plan.copy()
                if run:
                    runs[dataset_id] = run.copy()
    return {"plans": plans, "runs": runs}
