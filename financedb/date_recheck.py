"""Forget completed checkpoints for a date range without deleting business rows.

The next workbench backfill or incremental run fetches the range again and
upserts by business key. Rows stay in place so a failed refetch does not
leave a hole. Run only from the operations workbench.
"""

from hashlib import sha256
import json

from .business_tables import business_tables
from .date_reset import date_stamps, parse_range, partition_span
from .targets import WORKBENCH_JOB, WorkbenchOnly, workbench_store_owner


# After an input table is rechecked or cleared, derived windows must be recomputed.
DERIVED_DEPENDENTS = {
    "fund_nav": ("fund_premium_daily", "gold_factor_daily", "fund_return_snapshot", "fund_risk_snapshot"),
    "fund_daily": ("fund_premium_daily", "gold_factor_daily"),
    "fund_basic": ("fund_premium_daily", "fund_return_snapshot", "fund_risk_snapshot",
                   "fund_holding_stock_return", "fund_exposure"),
    "daily": ("a_turnover_concentration", "equity_tech_indicator"),
    "daily_basic": ("index_ew_pe", "industry_peer_valuation"),
    "adj_factor": ("equity_tech_indicator",),
    "index_member_all": ("industry_peer_valuation",),
    "index_weight": ("index_ew_pe",),
    "fx_daily": ("usd_index_daily", "gold_factor_daily"),
    "report_rc": ("eps_consensus",),
    "fund_portfolio": ("fund_holding_stock_return",),
}


def confirm_phrase(dataset_id, first, last):
    days = first.strftime("%Y%m%d") if first == last else f"{first:%Y%m%d}-{last:%Y%m%d}"
    return f"recheck {dataset_id} {days}"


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
            "dependents": list(DERIVED_DEPENDENTS.get(dataset_id, ())),
            "_partition_ids": [item["partition_id"] for item in checkpoints]}


def _dependent_partitions(store, dataset_id, first, last, profiles):
    reset = []
    for dependent in DERIVED_DEPENDENTS.get(dataset_id, ()):
        profile = profiles.get(dependent)
        if not profile or dependent not in business_tables:
            continue
        request = profile.get("request", {})
        checkpoints = store.partitions_between(
            dependent, lambda params: partition_span(request, params),
            first, last, stamps=date_stamps(request, first, last),
        )
        reset.append((dependent, [item["partition_id"] for item in checkpoints]))
    return reset


def recheck(store, profile, plan, profiles) -> dict:
    owner = workbench_store_owner(store)
    if owner and not WORKBENCH_JOB.get():
        raise WorkbenchOnly(owner)
    dataset_id = profile.get("id") or profile["api_name"]
    if dataset_id not in business_tables:
        raise ValueError("该数据表没有业务表")
    from datetime import date
    first, last = date.fromisoformat(plan["start"]), date.fromisoformat(plan["end"])
    reset = store.delete_partitions(dataset_id, plan["_partition_ids"])
    dependents = []
    for dependent, ids in _dependent_partitions(store, dataset_id, first, last, profiles):
        count = store.delete_partitions(dependent, ids) if ids else 0
        dependents.append({"dataset_id": dependent, "partitions_reset": count})
    return {"partitions_reset": reset, "rows_kept": plan["rows"], "dependents": dependents}


parse_recheck_range = parse_range
