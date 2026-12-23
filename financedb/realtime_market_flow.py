"""One cumulative Shanghai + Shenzhen snapshot, independent of industry rankings."""

from datetime import datetime, time, timezone
import math

import httpx
from sqlalchemy.exc import SQLAlchemyError

from . import ops_log
from .ingest import SHANGHAI
from .realtime import RESTRICTED_REALTIME, _number, _utc_stamp, _version, read_realtime, write_realtime
from .realtime_flow_poll import flow_failure
from .realtime_sector_flow import snapshot_is_fresh


DATASET_ID = "rt_market_flow"
MARKET_CODE = "SHSZ"
FLOW_URL = "https://push2.eastmoney.com/api/qt/stock/fflow/kline/get"


def parse_market_flow(body, *, observed):
    data = body.get("data") if isinstance(body, dict) and body.get("rc") == 0 else None
    # With both secids the response header still identifies the first index.
    if not isinstance(data, dict) or data.get("code") != "000001" or data.get("market") != 1:
        raise ValueError("沪深大盘资金流返回的行情标识有误")
    lines = data.get("klines")
    if not isinstance(lines, list) or not lines or not isinstance(lines[-1], str):
        raise ValueError("沪深大盘资金流缺少分时数据")
    # f51..f56 are minute, main, small, medium, large and extra large.
    # Each line is cumulative from the open, in yuan. Never add minutes.
    values = lines[-1].split(",")
    if len(values) != 6:
        raise ValueError("沪深大盘资金流分时字段不完整")
    try:
        stamp = datetime.strptime(values[0], "%Y-%m-%d %H:%M").replace(tzinfo=SHANGHAI)
    except ValueError:
        raise ValueError("沪深大盘资金流时间无效") from None
    if not (time(9, 25) <= stamp.time() <= time(11, 30) or time(13) <= stamp.time() <= time(15)):
        raise ValueError("沪深大盘资金流时间不在交易时段内")
    if not snapshot_is_fresh(stamp, stamp, observed, {}):
        raise ValueError(f"沪深大盘资金流时间异常或已过期（{stamp:%Y-%m-%d %H:%M}）")
    net, large, extra = (_number(values[i]) for i in (1, 4, 5))
    if None in (net, large, extra):
        raise ValueError("沪深大盘主力、大单或超大单净额缺失")
    if not math.isclose(net, large + extra, rel_tol=0, abs_tol=0.01):
        raise ValueError("沪深大盘主力净额与大单、超大单净额之和不符")
    return {"ts_code": MARKET_CODE, "name": "沪深两市", "net_amount": net,
            "buy_lg_amount": large, "buy_elg_amount": extra, "source": "东方财富 push2",
            "source_time": _utc_stamp(stamp), "collected_at": _utc_stamp(observed)}


def update_market_flow(store, *, transport=None, now=None):
    report = {"id": DATASET_ID, "title": RESTRICTED_REALTIME[DATASET_ID], "status": "failed", "rows": 0}
    phase = "fetch"
    try:
        with httpx.Client(transport=transport, timeout=5.0, follow_redirects=False,
                          headers={"Referer": "https://data.eastmoney.com/zjlx/dpzjlx.html"}) as client:
            response = client.get(FLOW_URL, params={
                "secid": "1.000001", "secid2": "0.399001", "klt": 1, "lmt": 0,
                "fields1": "f1,f2,f3,f7", "fields2": "f51,f52,f53,f54,f55,f56"})
            response.raise_for_status()
        phase = "validate"
        row = parse_market_flow(response.json(), observed=now or datetime.now(timezone.utc))
    except (httpx.HTTPError, OSError, ValueError) as exc:
        failure = flow_failure(exc, now) if phase == "fetch" else {"message": str(exc)[:160]}
        host, path = ops_log.upstream(FLOW_URL)
        ops_log.emit("realtime.source_failed", "WARN", kind="realtime", dataset_id=DATASET_ID,
                     source="东方财富大盘", upstream_host=host, upstream_path=path, http_status=failure.get("http_status"),
                     phase=phase, message=failure["message"], **ops_log.error_fields(exc))
        return report | failure
    try:
        previous = read_realtime(store, DATASET_ID, (MARKET_CODE,)).get(MARKET_CODE)
        if previous and _version(row) < _version(previous):
            return report | {"message": "沪深大盘资金流时间回退，保留上次快照"}
        write_realtime(store, DATASET_ID, {MARKET_CODE: row})
    except SQLAlchemyError:
        return report | {"message": "沪深大盘资金流快照读写失败"}
    return report | {"status": "complete", "rows": 1, "message": None,
                     "source_start": row["source_time"], "source_end": row["source_time"],
                     "collected_at": row["collected_at"]}
