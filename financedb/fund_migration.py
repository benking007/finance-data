"""Read-only projection of small, provenance-checked ifund export samples.

No connector or write path. These rows cannot attest an upstream window, so
they never create collection receipts or stand in for current snapshots.
"""

from calendar import monthrange
from datetime import date
import re

from .business_tables import business_tables, project_fields
from .computed import _decimal
from .fund_identity import master_roles, require_role
from .ingest import IngestError


def _amount(value, *, required=False):
    if value is None and not required:
        return None
    amount = _decimal(value)
    if amount is None or amount < 0:
        raise IngestError("导出数值缺失、非有限或为负")
    return amount


def _date(value, today):
    try:
        day = date.fromisoformat(value)
    except (ValueError, TypeError):
        raise IngestError("导出日期无效") from None
    if day > today:
        raise IngestError("不能使用未来导出记录")
    return day


def _project(source, row, code, today):
    if source == "fund_share":
        evidence = {"ts_code": code, "source": "tushare", "share_type": "fund_total",
                    "share_unit": "10k_shares", "source_field": "fd_share"}
        if not code.endswith(".OF") or any(row.get(k) != v for k, v in evidence.items()):
            raise IngestError("不是可核实的 Tushare 场外总份额（万份）")
        return "fund_share_otc", dict(ts_code=code, trade_date=_date(row.get("trade_date"), today).strftime("%Y%m%d"),
                                      fd_share=_amount(row.get("share_value"), required=True))
    if source == "fund_div_split":
        ratio = _amount(row.get("split_ratio"), required=True)
        if (row.get("event_type") != "split" or row.get("source") != "eastmoney:explicit-split-table"
                or not ratio or row.get("cash_per_unit") is not None):
            raise IngestError("不是明确的东财拆分记录")
        # Original text and subtype were not retained; never reconstruct them.
        return "fund_split", dict(ts_code=code, ex_date=_date(row.get("ex_date"), today).isoformat(),
                                  split_ratio=ratio)
    quarter = re.fullmatch(r"([0-9]{4})Q([1-4])", str(row.get("quarter")))
    symbol, kind = row.get("asset_code"), row.get("holding_type")
    if not quarter or not re.fullmatch(r"[0-9A-Za-z.]{1,32}", symbol or "") or kind not in ("stock", "bond"):
        raise IngestError("持仓季度、类型或证券原码不明确")
    year, month = int(quarter[1]), int(quarter[2]) * 3
    end = date(year, month, monthrange(year, month)[1])
    values = dict(ts_code=code, end_date=_date(end.isoformat(), today).isoformat(), symbol=symbol,
                  name=row.get("asset_name"), nav_ratio_pct=_amount(row.get("hold_ratio")),
                  market_value_10k=_amount(row.get("hold_market_value")))
    if kind == "stock":
        values["shares_10k"] = _amount(row.get("hold_amount"))
    return f"fund_{kind}_holdings", values


def preview_export(store, profiles, source, rows, *, today):
    """Normalize an approved sample against the complete local master, without writing."""
    if source not in {"fund_share", "fund_holdings", "fund_div_split"}:
        raise IngestError("不支持该 ifund 导出表")
    roles = master_roles(store, profiles.get("fund_basic"), today)
    output, keys = [], set()
    for i, row in enumerate(rows):
        if i >= 2000:
            raise IngestError("预览最多 2000 行")
        code = require_role({"_fund_roles": roles, "id": source}, row.get("fund_code"), short=True)
        target, values = _project(source, row, code, today)
        fields = project_fields(business_tables[target], values)
        identity = (target, *(fields[field] for field in profiles[target]["key"]))
        if identity in keys:
            raise IngestError("导出样本含重复业务键")
        keys.add(identity)
        output.append((target, fields))
    return output
