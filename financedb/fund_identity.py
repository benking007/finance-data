"""Resolve third-party six-digit subjects against the unfiltered E/O fund master."""

import re

from .ingest import IngestError, Partition, _grid, _partition_id, snapshot_scope_for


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
    for row in rows:
        if profile["id"] in ("fund_purchase_status", "fund_classification"):
            code = require_role(profile, row.get("fund_code"), short=True)
            if row.get("ts_code") not in (None, code):
                raise IngestError("基金完整代码与来源六位代码不符")
            row["ts_code"] = code
        else:
            require_role(profile, row.get("ts_code"))
