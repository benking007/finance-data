"""Forget checkpoints for a date range without deleting business rows.

The next workbench backfill or incremental run fetches the range again and
upserts by business key. Rows stay in place so a failed refetch does not
leave a hole. Run only from the operations workbench.
"""

from datetime import date, datetime, timedelta

from .business_tables import business_tables
from .computed import (CONSENSUS_WINDOW_DAYS, DXY_LOOKBACK_DAYS, EQUITY_MARKETS, EW_SNAPSHOT_DAYS,
                       METAL_LOOKBACK_DAYS, ROE_LOOKBACK_DAYS, TECH_LOOKBACK_DAYS)
from .date_reset import parse_range, partition_span, preview as reset_preview
from .ingest import SHANGHAI, Partition, _partition_id, snapshot_scope_for
from .targets import WORKBENCH_JOB, WorkbenchOnly, workbench_store_owner


# For each input, extend invalidation by the lookback used by the corresponding
# handler. None means that the handler reads all prior history (or a current snapshot).
DERIVED_DEPENDENTS = {
    "fund_nav": {"fund_premium_daily": 0, "gold_factor_daily": None,
                 "fund_return_snapshot": None, "fund_risk_snapshot": None},
    "fund_daily": {"fund_premium_daily": 0, "gold_factor_daily": None},
    "fund_basic": {"fund_premium_daily": None, "fund_return_snapshot": None, "fund_risk_snapshot": None,
                   "fund_holding_stock_return": None, "fund_benchmark_component": None},
    "daily": {"a_turnover_concentration": 0, "sw_industry_rotation": 60, "fund_holding_stock_return": None},
    "daily_basic": {"index_ew_pe": 0, "industry_peer_valuation": 0, "sw_industry_rotation": 0,
                    "fund_holding_stock_return": None},
    "hk_daily": {"fund_holding_stock_return": None},
    "adj_factor": {"sw_industry_rotation": 60},
    "trade_cal": {"sw_industry_rotation": 60},
    "index_member_all": {"industry_peer_valuation": None, "sw_industry_rotation": None},
    "index_weight": {"index_ew_pe": EW_SNAPSHOT_DAYS},
    "index_daily": {"fund_risk_snapshot": None},
    "fina_indicator": {"industry_peer_valuation": ROE_LOOKBACK_DAYS},
    "fx_daily": {"usd_index_daily": DXY_LOOKBACK_DAYS, "metal_indicator_daily": METAL_LOOKBACK_DAYS,
                 "gold_factor_daily": None},
    "etf_share_size": {"gold_factor_daily": None},
    "sge_daily": {"gold_factor_daily": None},
    "us_trycr": {"gold_factor_daily": None},
    "issuer_bullion_holding": {"bullion_holding_change": None},
    "report_rc": {"eps_consensus": CONSENSUS_WINDOW_DAYS},
    "fund_portfolio": {"fund_holding_stock_return": None},
    "fund_report_index": {"fund_exposure": None, "fund_exposure_reverse": None},
    "fund_report_stock": {"fund_exposure": None, "fund_exposure_reverse": None},
    "fund_industry_allocation": {"fund_exposure_reverse": None},
}
TECH_MARKETS = {source: market for market, inputs in EQUITY_MARKETS.items() for source in inputs[:2]}
for source in TECH_MARKETS:
    DERIVED_DEPENDENTS.setdefault(source, {})["equity_tech_indicator"] = TECH_LOOKBACK_DAYS


def confirm_phrase(dataset_id, first, last):
    days = first.strftime("%Y%m%d") if first == last else f"{first:%Y%m%d}-{last:%Y%m%d}"
    return f"recheck {dataset_id} {days}"


def preview(store, profile, first, last) -> dict:
    plan = reset_preview(store, profile, first, last)
    dataset_id = plan["dataset_id"]
    return plan | {"confirm_phrase": confirm_phrase(dataset_id, first, last),
                   "dependents": list(DERIVED_DEPENDENTS.get(dataset_id, ()))}


def reset_dependents(store, dataset_id, first, last, profiles):
    """Discard derived receipts before changing the input. Never delete derived rows."""
    reset = []
    for dependent, lookback in DERIVED_DEPENDENTS.get(dataset_id, {}).items():
        profile = profiles.get(dependent)
        if not profile or dependent not in business_tables:
            continue
        request = profile["request"]
        window = {}
        if request["strategy"] == "snapshot":
            # Current observations have no date params. Only today's scope is reusable.
            today = datetime.now(SHANGHAI).date()
            ids = [_partition_id(profile, Partition({}), snapshot_scope_for(profile, today))]
            window = {"snapshot": True}
        else:
            def span(params):
                if (dependent == "equity_tech_indicator" and params.get("market")
                        and params["market"] != TECH_MARKETS[dataset_id]):
                    return None
                return partition_span(request, params)

            through = date.max if lookback is None else last + timedelta(days=min(lookback, (date.max - last).days))
            matches = store.partitions_between(dependent, span, first, through)
            ids = [item["partition_id"] for item in matches]
            if matches:
                window = {"start": min(item["start"] for item in matches).isoformat(),
                          "end": max(item["end"] for item in matches).isoformat()}
        count = store.delete_partitions(dependent, ids) if ids else 0
        reset.append({"dataset_id": dependent, "partitions_reset": count, **window})
    return reset


def recheck(store, profile, plan, profiles) -> dict:
    owner = workbench_store_owner(store)
    if owner and not WORKBENCH_JOB.get():
        raise WorkbenchOnly(owner)
    dataset_id = profile.get("id") or profile["api_name"]
    if dataset_id not in business_tables:
        raise ValueError("该数据表没有业务表")
    first, last = date.fromisoformat(plan["start"]), date.fromisoformat(plan["end"])
    dependents = reset_dependents(store, dataset_id, first, last, profiles)
    if dataset_id == "etf_tracker_curve":
        from .tracker_history import mark_recheck
        mark_recheck(store, profile, first, last)
    reset = store.delete_partitions(dataset_id, plan["_partition_ids"])
    return {"partitions_reset": reset, "rows_kept": plan["rows"], "dependents": dependents}


parse_recheck_range = parse_range
