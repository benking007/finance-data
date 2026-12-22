"""Resolve third-party six-digit subjects against the unfiltered E/O fund master."""

import re

from . import ops_log
from .ingest import IngestError, Partition, SourceRows, _grid, _partition_id, snapshot_scope_for


def master_roles(store, master, day):
    """Never resolve an explicit code against only the requested market or type."""
    if not master or master.get("id") != "fund_basic":
        raise IngestError("缺少 fund_basic 全量主档配置")
    selectors = list(_grid(master["request"]))
    scope = snapshot_scope_for(master, day)
    expected = {(market, status) for market in "EO" for status in "DIL"}
    ids = [_partition_id(master, Partition(params), scope) for params in selectors]
    receipts = store.completed_partition_receipts("fund_basic", ids, row_limit=master.get("row_limit"))
    if ({(p.get("market"), p.get("status")) for p in selectors} != expected
            or len(receipts) != 6 or not any(state == "complete" for state, _ in receipts.values())):
        raise IngestError("请先在工作台完成本日 fund_basic 全部市场和状态分片")
    return roles_from_rows(store.scan_rows("fund_basic", ("ts_code", "market", "fund_type")))


def roles_from_rows(rows):
    """Collect every six-digit candidate first, then keep only unique market matches.

    An invalid row must not occupy the six-digit slot before a later valid row
    is seen. Two valid rows for the same six digits stay unresolved.
    """
    candidates = {}
    for row in rows:
        code = row["ts_code"] or ""
        raw, _, suffix = code.partition(".")
        if not re.fullmatch("[0-9]{6}", raw):
            continue
        expected = {"OF": "O", "SH": "E", "SZ": "E"}.get(suffix)
        valid = bool(expected and row["market"] == expected)
        candidates.setdefault(raw, []).append((code, row["fund_type"], valid))
    roles = {}
    for raw, items in candidates.items():
        valid = [(code, fund_type) for code, fund_type, ok in items if ok]
        unique = {(code, fund_type) for code, fund_type in valid}
        roles[raw] = next(iter(unique)) if len(unique) == 1 else None
    if not roles:
        raise IngestError("fund_basic 没有可核验的六位基金代码")
    return roles


def require_role(profile, code, *, short=False):
    roles = profile.get("_fund_roles", {})
    raw = code if short else str(code).partition(".")[0]
    role = roles.get(raw) if isinstance(raw, str) else None
    if not role or (not short and role[0] != code):
        raise IngestError(f"fund_basic 缺少唯一基金身份或市场不符：{raw}")
    if profile["id"] == "fund_money_income" and role[1] not in ("货币型", "货币市场型"):
        raise IngestError(f"fund_basic 未确认货币基金类型：{raw}")
    return role[0]


def map_subjects(profile, rows):
    """Only the subject is resolved; related share classes and holdings stay raw."""
    if profile["id"] not in ("fund_purchase_status", "fund_classification"):
        for row in rows:
            require_role(profile, row.get("ts_code"))
        return rows

    # Validate the entire source batch before reducing it to the verified sample.
    stamps = {row.get("observed_at") for row in rows}
    if len(stamps) != 1 or not all(stamps):
        raise IngestError("东财基金快照为空或混有不同观察时间，保留上一批")
    verified, excluded, seen = [], [], set()
    for row in rows:
        raw = row.get("fund_code")
        if not isinstance(raw, str) or not re.fullmatch("[0-9]{6}", raw) or raw in seen:
            raise IngestError("东财基金快照代码无效或重复")
        seen.add(raw)
        role = profile["_fund_roles"].get(raw)
        if row.get("ts_code") is not None and (not role or row["ts_code"] != role[0]):
            raise IngestError("基金完整代码与来源六位代码不符")
        if not role:
            excluded.append(raw)
            continue
        verified.append(dict(row, ts_code=role[0]))
    for offset in range(0, len(excluded), 100):
        ops_log.emit("fund.identity_unmatched", "WARN", kind="data", dataset_id=profile["id"],
                     message=f"主档未唯一匹配，共隔离 {len(excluded)} 个东财代码",
                     detail={"offset": offset, "codes": excluded[offset:offset + 100]})
    if not verified:
        raise IngestError("东财基金快照没有唯一匹配的基金，保留上一批")
    if profile["id"] == "fund_purchase_status":
        fields = (("subscribe_status", "申购"), ("redeem_status", "赎回"))
    else:
        fields = (("fund_type", "分类"),)
    warnings = []
    if excluded:
        warnings.append(f"已核验 {len(verified)}/{len(rows)} 个代码，隔离 {len(excluded)} 个身份待核代码"
                        f"（含 {'、'.join(excluded[:3])}）")
    for key, label in fields:
        missing = sum(not row.get(key) for row in verified)
        if missing == len(verified):
            raise IngestError(f"身份核验后{label}信息全部缺失，保留上一批")
        if missing:
            warnings.append(f"{label}未知 {missing} 个")
    return SourceRows(verified, warnings)
