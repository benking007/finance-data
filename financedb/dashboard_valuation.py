"""Independent index PE histories and optional, date-matched constituent counts."""
from datetime import date

import httpx

from .computed import EW_SNAPSHOT_DAYS
from .dashboard_data import INDEX_CODES, UpstreamError, _number, pe_block


EW_PE_NOTE = "成分股自算的等权 PE（正 PE 调和平均，亏损股不计），不是乐咕原值"
INDEX_PE_NOTE = "等权 PE 暂无数据，先显示指数整体法 PE-TTM"
SSE_PROXY_NOTE = "上证指数没有可比的等权 PE，以沪深300成分股等权 PE-TTM 代理（与沪深300卡同一数）"
SAMPLE_RECHECK_SECONDS = 6 * 3600
SAMPLE_FIELDS = "ts_code,trade_date,pe_ttm_ew,member_date,n_members,pe_count"


def _positive(service, dataset, key, field):
    if service.catalog and (dataset not in service.catalog or service.catalog[dataset].get("granted") is False):
        return []
    return [(day, value) for day, value in service._points(key, field) if value > 0]


def _target(service, asset, point):
    day, value = point
    return [day, value, service.cache.state("ewpe:" + asset).get("repair_id")]


def _read_sample(service, code, day, value):
    stamp = day.replace("-", "")
    rows = list(service.client.rows("index_ew_pe", code=code, start=stamp, end=stamp, fields=SAMPLE_FIELDS))
    if len(rows) != 1 or not isinstance(rows[0], dict):
        return None
    row = rows[0]
    if (row.get("ts_code") != code or date.fromisoformat(str(row.get("trade_date"))).isoformat() != day
            or _number(row.get("pe_ttm_ew")) != value):
        return None
    member = date.fromisoformat(str(row.get("member_date")))
    if not 0 <= (date.fromisoformat(day) - member).days <= EW_SNAPSHOT_DAYS:
        return None
    counts = [row.get("n_members"), row.get("pe_count")]
    matched, positive = map(_number, counts)
    if (any(isinstance(n, bool) for n in counts) or not matched or not positive
            or not matched.is_integer() or not positive.is_integer() or not 0 < positive <= matched):
        return None
    return dict(memberDate=member.isoformat(), matched=int(matched), positive=int(positive))


def sync_index_samples(service):
    """Keep optional fields out of the full-history query and its cache version."""
    if "index_ew_pe" not in service.catalog:
        return
    now = service.clock()
    for asset in ("hs300", "cyb"):
        points = _positive(service, "index_ew_pe", "ewpe:" + asset, "pe_ttm_ew")
        if not points:
            continue
        target = _target(service, asset, points[-1])
        key = "pe_sample:" + asset
        state = service.cache.snapshot(key) or {}
        if state.get("attempt") == target and 0 <= now - state["checked"] < SAMPLE_RECHECK_SECONDS:
            continue
        try:
            sample = _read_sample(service, INDEX_CODES[asset], *points[-1])
        except (UpstreamError, httpx.HTTPError, ValueError, TypeError, OverflowError) as exc:
            sample = None
            if isinstance(exc, UpstreamError) and exc.status in (401, 403, 404, 422):
                state = {}  # Optional columns may be unavailable to this account.
        if sample:
            state.update(target=target, sample=sample)
        state.update(attempt=target, checked=now, stale=sample is None)
        service.cache.save_snapshot(key, state)


def index_valuation(service, asset, price_date):
    proxy = "沪深300" if asset == "sse" else None
    key = "hs300" if proxy else asset
    suffix = "（沪深300代理）" if proxy else ""
    points = _positive(service, "index_ew_pe", "ewpe:" + key, "pe_ttm_ew")
    equal = pe_block(points, SSE_PROXY_NOTE if proxy else EW_PE_NOTE, label="等权市盈率 · TTM" + suffix,
                     source="index_ew_pe", proxy=proxy)
    aggregate = pe_block(_positive(service, "index_dailybasic", "pe:" + key, "pe_ttm"),
                         "指数整体法 PE-TTM" if equal else INDEX_PE_NOTE, label="整体法市盈率 · TTM" + suffix,
                         source="index_dailybasic", proxy=proxy)
    primary = equal or aggregate or dict(type="placeholder", count=0,
                                        reason=service._missing_reason("ewpe:" + key, "index_ew_pe"))
    dates = [f"{method}截至 {item['date']}" for method, item in (("等权", equal), ("整体法", aggregate)) if item]
    note = ""
    if any(item and item["date"] != price_date for item in (equal, aggregate)):
        note = f"指数收盘日 {price_date}，" + "，".join(dates) + "。"
    sample = None
    if equal:
        state = service.cache.snapshot("pe_sample:" + key) or {}
        if state.get("target") == _target(service, key, points[-1]):
            sample = state["sample"]
            if state.get("stale"):
                note += "样本数沿用该估值日上次核实的记录。"
    return dict(primary, aggregate=aggregate, equalWeight=equal, sample=sample, timingNote=note or None)
