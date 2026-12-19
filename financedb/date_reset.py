"""Clear stored rows of a date range and forget its checkpoints so a backfill fetches it again.

Run only from the operations workbench. The preview reads; clearing first
removes the checkpoints, then the business rows one day at a time. If it stops
part way the checkpoints are already gone, so the next backfill refetches the
whole range and the upsert restores any row that was not deleted yet.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from hashlib import sha256
import json

from .business_tables import business_tables
from .targets import WORKBENCH_JOB, WorkbenchOnly, workbench_store_owner


MAX_RESET_DAYS = 31


def parse_range(start, end):
    try:
        first, last = date.fromisoformat(str(start)), date.fromisoformat(str(end))
    except ValueError:
        raise ValueError("开始和结束日期必须是 YYYY-MM-DD") from None
    if first > last:
        raise ValueError("结束日期需晚于或等于开始日期")
    if (last - first).days + 1 > MAX_RESET_DAYS:
        raise ValueError(f"一次最多清除 {MAX_RESET_DAYS} 天")
    return first, last


def confirm_phrase(dataset_id, first, last):
    days = first.strftime("%Y%m%d") if first == last else f"{first:%Y%m%d}-{last:%Y%m%d}"
    return f"{dataset_id} {days}"


def partition_span(request, params):
    """Dates a checkpoint covers, read from its date parameters; None when it has none."""
    fmt = request.get("date_format", "%Y%m%d")
    names = (request.get("date_param", "trade_date"), request.get("start_param", "start_date"),
             request.get("end_param", "end_date"))
    days = []
    for name in dict.fromkeys(names):
        value = params.get(name)
        if not isinstance(value, str):
            continue
        try:
            days.append(datetime.strptime(value, fmt).date())
        except ValueError:
            continue
    return (min(days), max(days)) if days else None


def date_stamps(request, first, last):
    """Values a day-based date parameter takes in the range, to narrow the checkpoint scan in SQL."""
    if request.get("strategy") != "date":
        return None
    fmt = request.get("date_format", "%Y%m%d")
    if request.get("unit", "day") != "day" or "%H" in fmt:
        return None
    return [(first + timedelta(days=offset)).strftime(fmt) for offset in range((last - first).days + 1)]


def preview(store, profile, first, last) -> dict:
    dataset_id = profile.get("id") or profile["api_name"]
    request = profile.get("request", {})
    rows = store.count_rows_between(dataset_id, first.isoformat(), last.isoformat())
    checkpoints = store.partitions_between(dataset_id, lambda params: partition_span(request, params),
                                           first, last, stamps=date_stamps(request, first, last))
    statuses = {}
    for item in checkpoints:
        statuses[item["status"]] = statuses.get(item["status"], 0) + 1
    fingerprint = sha256(json.dumps(
        [dataset_id, first.isoformat(), last.isoformat(), rows,
         sorted((item["partition_id"], item["status"]) for item in checkpoints)],
        ensure_ascii=False,
    ).encode()).hexdigest()[:16]
    return {"dataset_id": dataset_id, "start": first.isoformat(), "end": last.isoformat(),
            "rows": rows, "partitions": len(checkpoints), "partition_statuses": statuses,
            "confirm_phrase": confirm_phrase(dataset_id, first, last), "fingerprint": fingerprint,
            "_partition_ids": [item["partition_id"] for item in checkpoints]}


def clear(store, profile, plan) -> dict:
    """Delete the checkpoints in ``plan`` first, then the rows day by day."""
    owner = workbench_store_owner(store)
    if owner and not WORKBENCH_JOB.get():
        raise WorkbenchOnly(owner)
    dataset_id = profile.get("id") or profile["api_name"]
    if dataset_id not in business_tables:
        raise ValueError("该数据表没有业务表")
    reset = store.delete_partitions(dataset_id, plan["_partition_ids"])
    first, last = date.fromisoformat(plan["start"]), date.fromisoformat(plan["end"])
    deleted = 0
    day = first
    while day <= last:
        deleted += store.delete_rows_between(dataset_id, day.isoformat(), day.isoformat())
        day += timedelta(days=1)
    dependents = []
    try:
        from .catalog import load_profiles
        from .date_recheck import _dependent_partitions
        for dependent, ids in _dependent_partitions(store, dataset_id, first, last, load_profiles()):
            count = store.delete_partitions(dependent, ids) if ids else 0
            dependents.append({"dataset_id": dependent, "partitions_reset": count})
    except Exception:
        dependents = []
    return {"rows_deleted": deleted, "partitions_reset": reset, "dependents": dependents}
