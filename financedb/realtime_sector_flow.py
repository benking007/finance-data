"""Intraday main-force net inflow of Eastmoney industry boards (``rt_sector_flow``).

Eastmoney push2 ``clist`` with ``fs=m:90+t:2`` lists the industry boards that Tushare's
``moneyflow_ind_dc`` covers after the close (``content_type=行业``). Codes are stored the
Tushare way (``BK1032.DC``) so the two tables line up. The table is restricted like
``rt_precious``: it stays out of the public docs and is served only to accounts with a grant.
"""

from datetime import datetime, timezone
import logging
import os
import re

import httpx
from sqlalchemy.exc import SQLAlchemyError

from . import ops_log
from .ingest import SHANGHAI
from .realtime import RESTRICTED_REALTIME, _number, _utc_stamp, write_realtime
from .realtime_precious import EASTMONEY_UT, _failure


LOGGER = logging.getLogger(__name__)

DATASET_ID = "rt_sector_flow"
CLIST_URL = "https://push2.eastmoney.com/api/qt/clist/get"
PAGE_SIZE = 100
MAX_PAGES = 10
TIMEOUT = 5.0
# f12 code, f14 name, f2 index level, f3 change %, f62 main-force net inflow (yuan),
# f184 main-force net share %, f124 quote time (Unix seconds).
FIELDS = "f12,f14,f2,f3,f62,f184,f124"
BOARD = re.compile(r"BK\d{4}")


def sector_flow_enabled():
    return os.getenv("FINANCEDB_SECTOR_FLOW_REALTIME", "").strip() == "1"


def sector_flow_open(now):
    """A-share continuous trading plus a few minutes for the closing prints, weekdays, Beijing time.
    Holidays are not excluded; Eastmoney then repeats the last session and the rows turn stale."""
    local = now.astimezone(SHANGHAI)
    minutes = local.hour * 60 + local.minute
    return local.weekday() < 5 and 9 * 60 + 25 <= minutes <= 15 * 60 + 5


def _value(item, key):
    raw = item.get(key)
    return None if raw in (None, "", "-") else _number(raw)


def parse_clist(body, *, observed):
    """Rows keyed by ``BKxxxx.DC`` and the board total Eastmoney reports."""
    if not isinstance(body, dict) or body.get("rc") != 0:
        raise ValueError("东方财富板块资金流没有成功返回")
    data = body.get("data")
    if not isinstance(data, dict):
        raise ValueError("板块资金流缺少数据")
    total = data.get("total")
    if type(total) is not int or not 0 < total <= PAGE_SIZE * MAX_PAGES:
        raise ValueError("板块总数缺失或超出采集范围")
    items = data.get("diff")
    if isinstance(items, dict):
        items = list(items.values())
    if not isinstance(items, list):
        raise ValueError("板块列表格式错误")
    collected_at = _utc_stamp(observed)
    rows = {}
    for item in items:
        if not isinstance(item, dict) or not BOARD.fullmatch(str(item.get("f12") or "")):
            continue
        net = _value(item, "f62")
        if net is None:
            continue
        stamp = _value(item, "f124")
        source_time = (_utc_stamp(datetime.fromtimestamp(stamp, timezone.utc))
                       if stamp and stamp > 0 and stamp <= observed.timestamp() + 30 else None)
        code = f"{item['f12']}.DC"
        if code in rows:
            raise ValueError(f"同页重复板块 {code}")
        rows[code] = {"ts_code": code, "name": str(item.get("f14") or "").strip()[:64] or None,
                      "net_amount": net, "net_amount_rate": _value(item, "f184"),
                      "pct_change": _value(item, "f3"), "close": _value(item, "f2"), "source": "东方财富 push2",
                      "source_time": source_time, "collected_at": collected_at}
    return rows, total


def _rank(rows):
    for rank, row in enumerate(sorted(rows.values(), key=lambda row: row["net_amount"], reverse=True), 1):
        row["flow_rank"] = rank
    return rows


def update_sector_flow(store, *, transport=None, now=None):
    """Refresh rt_sector_flow once and return its report."""
    observed = now or datetime.now(timezone.utc)
    report = {"id": DATASET_ID, "title": RESTRICTED_REALTIME[DATASET_ID]}
    rows, total, error = {}, None, None
    page = None
    ut = os.getenv("FINANCEDB_EASTMONEY_UT", "").strip() or EASTMONEY_UT
    try:
        with httpx.Client(transport=transport, follow_redirects=False,
                          headers={"User-Agent": "Mozilla/5.0 financedb",
                                   "Referer": "https://data.eastmoney.com/"}) as client:
            for page in range(1, MAX_PAGES + 1):
                # Net inflow can move a board across a page boundary between requests.
                # Page by code instead and rank the complete snapshot locally by f62.
                response = client.get(CLIST_URL, timeout=TIMEOUT, params={
                    "pn": page, "pz": PAGE_SIZE, "po": 1, "np": 1, "fltt": 2, "invt": 2, "fid": "f12",
                    "fs": "m:90+t:2", "fields": FIELDS, "ut": ut})
                response.raise_for_status()
                page_rows, page_total = parse_clist(response.json(), observed=observed)
                if total is not None and total != page_total:
                    raise ValueError(f"第 {page} 页板块总数变化：{total} → {page_total}")
                total = page_total
                if duplicates := rows.keys() & page_rows.keys():
                    raise ValueError(f"第 {page} 页有 {len(duplicates)} 个跨页重复板块")
                rows.update(page_rows)
                if len(rows) > total:
                    raise ValueError(f"实收 {len(rows)} 个板块，超过上游总数 {total}")
                if not page_rows or len(rows) == total:
                    break
    except (httpx.HTTPError, OSError, ValueError) as exc:
        error = f"东方财富 {_failure(exc)}"
        LOGGER.warning("Sector flow realtime source failed: %s", _failure(exc), extra={"ops_log": False})
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        host, path = ops_log.upstream(CLIST_URL)
        ops_log.emit("realtime.source_failed", "WARN", kind="realtime", dataset_id=DATASET_ID, source="东方财富",
                     upstream_host=host, upstream_path=path, http_status=status,
                     phase="fetch", message=f"盘中板块资金流请求失败：{_failure(exc)}",
                     detail={"page": page, "received": len(rows), "total": total}, **ops_log.error_fields(exc))
    # A partial page set would rank boards against an incomplete list, so only a full answer is written.
    if error or len(rows) != total:
        message = error or f"只取到 {len(rows)}/{total} 个板块，本轮不写"
        return report | {"status": "failed", "rows": 0, "message": message}
    try:
        write_realtime(store, DATASET_ID, _rank(rows))
    except SQLAlchemyError:
        return report | {"status": "failed", "rows": 0, "message": "实时快照数据库操作失败"}
    return report | {"status": "complete", "rows": len(rows), "message": None}
