"""Collect and read one latest Tushare snapshot per dataset and instrument."""

from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase
import json
import logging
import math
import os
import re

from sqlalchemy import Boolean, Column, Double, Integer, MetaData, String, Table, inspect, select
from sqlalchemy.exc import SQLAlchemyError

from . import ops_log
from .ingest import HourlyQuotaError, IngestCancelled, IngestError, MissingSourceData, RequestError, SHANGHAI
from .realtime_sessions import active_cash_dataset, active_futures_code
from .storage import json_text, mysql_options, operations


LOGGER = logging.getLogger(__name__)
REALTIME_INTERVAL = 120
# Name, default, minimum, maximum and type of the realtime Tushare client settings.
# The cycle budget bounds every Tushare request and retry of one round; the rest of
# REALTIME_INTERVAL is left for the precious-metal and Tencent sources and the writes.
REALTIME_REQUEST_SETTINGS = {
    "timeout": ("FINANCEDB_REALTIME_TIMEOUT_SECONDS", 15.0, 1.0, 60.0, float),
    "attempts": ("FINANCEDB_REALTIME_ATTEMPTS", 3, 1, 5, int),
    "retry_backoff": ("FINANCEDB_REALTIME_RETRY_BACKOFF_SECONDS", 1.0, 0.0, 10.0, float),
    "cycle_budget": ("FINANCEDB_REALTIME_CYCLE_BUDGET_SECONDS", 90.0, 10.0, 100.0, float),
}
CB_REALTIME_INTERVAL = 3600
CB_REALTIME_QUOTA_STATE = "realtime.rt_cb_k.quota"
CODE = re.compile(r"[A-Z0-9][A-Z0-9._-]{0,31}", re.ASCII)
QUOTE_FIELDS = ("pre_close", "open", "high", "low", "close", "vol", "amount")
BAR_FIELDS = ("open", "high", "low", "close", "vol", "amount")
LEVEL_ONE_FIELDS = ("ask_price1", "ask_volume1", "bid_price1", "bid_volume1")
RESPONSE_CAP_WARNING = "达到单次返回上限，覆盖范围待验证"
SEGMENT_SAMPLE_CODES = 20
FAILED_SEGMENT_LIMIT = 20


@dataclass(frozen=True)
class RealtimeDataset:
    title: str
    doc_id: int
    fields: tuple[str, ...]
    selectors: tuple[str, ...] = ()
    directories: tuple[str, ...] = ()
    cap: int | None = None
    per_minute: int = 50
    batch: int = 100
    time_field: str | None = "trade_time"
    code_field: str = "ts_code"
    minute: bool = False
    optional_fields: tuple[str, ...] = ()


REALTIME_DATASETS = {
    "rt_k": RealtimeDataset("A 股实时日线", 372, ("name", *QUOTE_FIELDS, "num", *LEVEL_ONE_FIELDS),
                            selectors=("6*.SH", "0*.SZ", "3*.SZ", "9*.BJ"), cap=6000,
                            optional_fields=("name", "trade_time", *LEVEL_ONE_FIELDS)),
    "rt_etf_k": RealtimeDataset("ETF 实时日线", 400, ("name", *QUOTE_FIELDS, "num", *LEVEL_ONE_FIELDS),
                                selectors=("5*.SH", "1*.SZ"),
                                optional_fields=("name", "trade_time", *LEVEL_ONE_FIELDS)),
    "rt_idx_k": RealtimeDataset("指数实时日线", 403, ("name", *QUOTE_FIELDS),
                                selectors=("0*.SH", "3*.SZ")),
    "rt_sw_k": RealtimeDataset("申万实时行情", 417, ("name", *QUOTE_FIELDS), selectors=("",)),
    "rt_hk_k": RealtimeDataset("港股实时日线", 383, QUOTE_FIELDS, selectors=tuple(f"{digit}*.HK" for digit in range(10)),
                               cap=5000, batch=1, time_field=None),
    "rt_cb_k": RealtimeDataset("可转债实时日线", 538, ("name", *QUOTE_FIELDS, "num", *LEVEL_ONE_FIELDS),
                               selectors=("11*.SH", "12*.SZ"), directories=("cb_basic",), cap=2000, batch=1,
                               optional_fields=("trade_time", *LEVEL_ONE_FIELDS)),
    "rt_etf_sz_iopv": RealtimeDataset("深市 ETF 实时参考", 454,
                                     ("price", "iopv", "pre_iopv", "vol", "num", "amount",
                                      "buy_num", "buy_vol", "sell_num", "sell_vol"), selectors=("",), cap=5000),
    "rt_min": RealtimeDataset("A 股和可转债实时分钟", 374, BAR_FIELDS, directories=("stock_basic", "cb_basic"),
                              cap=1000, per_minute=500, batch=300, time_field="time", minute=True),
    "rt_etf_min": RealtimeDataset("ETF 实时分钟", 416, BAR_FIELDS, directories=("etf_basic",),
                                  cap=1000, time_field="time", minute=True),
    "rt_idx_min": RealtimeDataset("指数实时分钟", 420, BAR_FIELDS, directories=("index_basic",),
                                  cap=1000, time_field="time", minute=True),
    "rt_fut_min": RealtimeDataset("期货实时分钟", 340, (*BAR_FIELDS, "oi"), directories=("fut_basic",),
                                  per_minute=500, time_field="time", code_field="code", minute=True),
}


realtime_metadata = MetaData()
realtime_tables = {
    dataset_id: Table(
        dataset_id, realtime_metadata,
        Column("ts_code", String(32), primary_key=True),
        *(Column(field, String(128) if field == "name" else Double) for field in dataset.fields),
        *([Column("freq", String(8), nullable=False)] if dataset.minute else []),
        Column("source_time", String(27)),
        Column("collected_at", String(27), nullable=False),
        Column("_snapshot_version", String(54), nullable=False),
        **mysql_options,
    ) for dataset_id, dataset in REALTIME_DATASETS.items()
}

# Restricted snapshots and derived readings. They stay out of the public docs and the
# FINANCEDB_REALTIME_PUBLISHED_DATASETS switch; /v1/realtime serves them only to
# accounts holding a dataset grant. Collection lives in realtime_precious,
# realtime_tencent, realtime_sina, realtime_sector_flow and realtime_participation.
PRECIOUS_FIELDS = ("current_price", "last_close", "change", "change_percent", "open", "high", "low")
CROSS_SPREAD_FIELDS = ("spread_pct", "spread_usd_per_oz", "au9999_cny_per_g", "xau_usd_per_oz", "fx_rate",
                       "fut_spread_usd_per_oz", "au_close_cny_per_g", "gc_usd_per_oz")
GLOBAL_INDEX_FIELDS = ("close", "pre_close", "open", "high", "low")
RESTRICTED_REALTIME = {
    "rt_precious": "贵金属实时价",
    "gold_cross_spread": "沪伦金价差（实时）",
    "rt_global_idx": "港股、美股指数实时",
    "rt_us_k": "美股实时日线",
    "rt_global_quote": "布伦特原油、比特币实时价",
    "rt_sector_flow": "行业板块盘中主力资金流",
    "rt_market_flow": "沪深两市盘中主力资金流",
    "rt_sw_participation": "申万一级行业盘中成交与上涨家数",
}
# rt_us_k is read from the upstream per request and never stored.
DIRECT_RESTRICTED_FIELDS = {
    "rt_us_k": ("ts_code", "close", "pre_close", "open", "high", "low", "vol", "amount", "source_time", "collected_at"),
}


def _restricted_table(name, *columns):
    return Table(
        name, realtime_metadata,
        Column("ts_code", String(32), primary_key=True),
        *columns,
        Column("source_time", String(27)),
        Column("collected_at", String(27), nullable=False),
        Column("_snapshot_version", String(54), nullable=False),
        **mysql_options,
    )


realtime_tables["rt_precious"] = _restricted_table(
    "rt_precious",
    *(Column(field, Double) for field in PRECIOUS_FIELDS),
    Column("date", String(10)),
    Column("update_time", String(8)),
    Column("source", String(64)),
)
realtime_tables["rt_global_quote"] = _restricted_table(
    "rt_global_quote",
    *(Column(field, Double) for field in PRECIOUS_FIELDS),
    Column("date", String(10)),
    Column("update_time", String(8)),
    Column("source", String(64)),
)
realtime_tables["rt_sector_flow"] = _restricted_table(
    "rt_sector_flow",
    Column("name", String(64)),
    Column("net_amount", Double),
    Column("net_amount_rate", Double),
    Column("pct_change", Double),
    Column("close", Double),
    Column("flow_rank", Integer),
    Column("source", String(64)),
)
realtime_tables["rt_market_flow"] = _restricted_table(
    "rt_market_flow",
    Column("name", String(64)),
    Column("net_amount", Double),
    Column("buy_lg_amount", Double),
    Column("buy_elg_amount", Double),
    Column("source", String(64)),
)
realtime_tables["rt_sw_participation"] = _restricted_table(
    "rt_sw_participation",
    Column("name", String(64)),
    *(Column(field, Integer) for field in ("n_members", "n_traded", "advancers", "change_count")),
    Column("amount_share", Double),
    Column("coverage_pct", Double),
    Column("source", String(64)),
)
realtime_tables["gold_cross_spread"] = _restricted_table(
    "gold_cross_spread",
    Column("as_of", String(27)),
    *(Column(field, Double) for field in CROSS_SPREAD_FIELDS),
    Column("available", Boolean),
    Column("fut_available", Boolean),
    Column("fx_source", String(32)),
    Column("au_main_contract", String(32)),
    Column("au_trade_date", String(8)),
)
realtime_tables["rt_global_idx"] = _restricted_table(
    "rt_global_idx",
    Column("name", String(128)),
    *(Column(field, Double) for field in GLOBAL_INDEX_FIELDS),
    Column("source", String(64)),
)


def realtime_request_settings():
    settings = {}
    for key, (name, default, low, high, kind) in REALTIME_REQUEST_SETTINGS.items():
        raw = os.getenv(name, "").strip()
        if not raw:
            settings[key] = default
            continue
        try:
            value = kind(raw)
        except ValueError:
            value = None
        if value is None or not math.isfinite(value) or not low <= value <= high:
            kind_label = "整数" if kind is int else "数值"
            raise ValueError(f"{name} 必须为 {low:g} 至 {high:g} 的{kind_label}")
        settings[key] = value
    return settings


def realtime_catalog():
    return [{"id": key, "title": item.title, "doc_url": None,
             "fields": [column.name for column in realtime_tables[key].c if column.name != "_snapshot_version"],
             "frequency": "1MIN" if item.minute else None}
            for key, item in REALTIME_DATASETS.items()]


def restricted_realtime_catalog():
    def fields(key):
        if key in DIRECT_RESTRICTED_FIELDS:
            return list(DIRECT_RESTRICTED_FIELDS[key])
        return [column.name for column in realtime_tables[key].c if column.name != "_snapshot_version"]

    return [{"id": key, "title": title, "doc_url": None, "fields": fields(key), "frequency": None}
            for key, title in RESTRICTED_REALTIME.items()]


def parse_realtime_codes(value: str) -> tuple[str, ...]:
    codes = tuple(dict.fromkeys(part.strip().upper() for part in value.split(",")))
    if not 1 <= len(codes) <= 20 or any(not CODE.fullmatch(code) for code in codes):
        raise ValueError("请提供 1 至 20 个有效的证券代码，以英文逗号分隔")
    return codes


def initialize_realtime(store):
    with store._write_transaction() as conn:
        realtime_metadata.create_all(conn)


def read_realtime(store, dataset_id, codes):
    if not codes:
        return {}
    table = realtime_tables[dataset_id]
    columns = [column for column in table.c if column.name != "_snapshot_version"]
    with store._read_connection() as conn:
        if not inspect(conn).has_table(table.name):
            return {}
        return {row["ts_code"]: dict(row) for row in
                conn.execute(select(*columns).where(table.c.ts_code.in_(codes))).mappings()}


def _utc_stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _source_stamp(value):
    if not isinstance(value, str) or len(value.strip()) < 13:
        return None
    try:
        observed = datetime.fromisoformat(value.strip())
        return _utc_stamp(observed if observed.tzinfo is not None else observed.replace(tzinfo=SHANGHAI))
    except (ValueError, OverflowError):
        return None


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _version(row):
    return (row["source_time"] or row["collected_at"]) + row["collected_at"]


def _merge_latest(target, rows):
    for code, row in rows.items():
        previous = target.get(code)
        if previous is None or _version(row) >= _version(previous):
            target[code] = row


def write_realtime(store, dataset_id, rows):
    if not rows:
        return
    table = realtime_tables[dataset_id]
    # MySQL evaluates assignments left to right. Update the comparison value last.
    fields = [name for name in table.c.keys() if name != "ts_code"]
    values = [{**row, "_snapshot_version": _version(row)} for row in rows.values()]
    with store._write_transaction() as conn:
        store._upsert(conn, table, values, fields,
                      guard=lambda incoming: incoming._snapshot_version >= table.c._snapshot_version)


def _topic(dataset_id, code):
    if dataset_id == "rt_etf_k" and code.endswith(".SH"):
        return "HQ_FND_TICK"
    if dataset_id == "rt_min" and code.startswith("11") and code.endswith(".SH"):
        return "HQ_BND_MIN"
    return None


def _request_plans(dataset_id, dataset, codes):
    groups = defaultdict(list)
    for code in codes:
        groups[_topic(dataset_id, code)].append(code)
    for topic, group in groups.items():
        for offset in range(0, len(group), dataset.batch):
            batch = group[offset:offset + dataset.batch]
            params = {"ts_code": ",".join(batch)}
            if topic:
                params["topic"] = topic
            if dataset.minute:
                params["freq"] = "1MIN"
            yield params, frozenset(batch).__contains__


def _row_code(row, field):
    value = row.get(field)
    code = value.strip().upper() if isinstance(value, str) else ""
    if field == "code":
        value = row.get("ts_code")
        alternate = value.strip().upper() if isinstance(value, str) else ""
        if code and alternate and code != alternate:
            return ""
        return code or alternate
    return code


def _query_rows(client, dataset_id, dataset, params, accepts_code, cancelled):
    fields = (dataset.code_field, *dataset.fields)
    if dataset.time_field:
        fields += (dataset.time_field,)
    request = {"optional_response_fields": dataset.optional_fields}
    if dataset_id == "rt_fut_min":
        fields += ("freq",)
        # The default projection lets Tushare return either contract-code column.
        request.update(wire_fields=(), required_response_fields=fields[1:])
    profile = {"id": dataset_id, "api_name": dataset_id, "fields": fields, "quota": {"per_minute": dataset.per_minute},
               "request": request}
    try:
        originals = client.query(profile, params, cancelled=cancelled)
    except MissingSourceData:
        return {}, []
    if dataset_id == "rt_fut_min" and originals and not {"code", "ts_code"}.intersection(originals[0]):
        raise RequestError("Tushare 响应缺少期货合约代码字段 code 或 ts_code", stop_dataset=True)
    observed_at = datetime.now(timezone.utc)
    collected_at = _utc_stamp(observed_at)
    latest_possible = _utc_stamp(observed_at + timedelta(seconds=30))
    rows = {}
    rejected = 0
    for original in originals:
        code = _row_code(original, dataset.code_field)
        if not CODE.fullmatch(code) or not accepts_code(code):
            rejected += 1
            continue
        source_time = _source_stamp(original.get(dataset.time_field))
        record = {"ts_code": code, "source_time": source_time, "collected_at": collected_at}
        for field in dataset.fields:
            value = original.get(field)
            record[field] = (value[:128] if isinstance(value, str) else None) if field == "name" else _number(value)
        if dataset.minute:
            record["freq"] = "1MIN"
        if ((source_time and source_time > latest_possible) or (dataset.minute and not source_time) or
                (dataset_id == "rt_fut_min" and str(original.get("freq")).upper() != "1MIN") or
                (record.get("close") is None and record.get("price") is None and record.get("iopv") is None)):
            rejected += 1
            continue
        _merge_latest(rows, {code: record})
    warnings = []
    if rejected:
        warnings.append(f"{rejected} 条响应字段或标的范围不符")
    if dataset.cap and len(originals) >= dataset.cap:
        warnings.append(RESPONSE_CAP_WARNING)
    return rows, warnings


def fetch_realtime(client, dataset_id, codes, *, cancelled=None):
    dataset = REALTIME_DATASETS[dataset_id]
    rows = {}
    failure = None
    for params, accepts_code in _request_plans(dataset_id, dataset, codes):
        if cancelled and cancelled():
            break
        try:
            chunk, _ = _query_rows(client, dataset_id, dataset, params, accepts_code, cancelled)
            _merge_latest(rows, chunk)
        except IngestCancelled:
            break
        except RequestError as exc:
            failure = exc
            if exc.invalid_token or exc.status == "blocked" or exc.network_unavailable:
                break
    if failure and not rows:
        raise failure
    return rows


def _active_codes(store, directories):
    today = datetime.now(SHANGHAI).date().isoformat()
    codes = set()
    missing = []
    for directory in directories:
        lifetimes = store.instrument_lifetimes(directory)
        filters = {"list_status": ("L",)} if directory == "stock_basic" else None
        active = set()
        for code in store.instrument_values(directory, filters=filters):
            listed, delisted = lifetimes.get(code, (None, None))
            if CODE.fullmatch(code) and (not listed or listed <= today) and (not delisted or delisted >= today):
                active.add(code)
        if not active:
            missing.append(directory)
        codes.update(active)
    return codes, missing


def _refresh_plans(dataset_id, dataset, codes):
    if dataset_id == "rt_idx_min":
        codes = {code for code in codes if fnmatchcase(code, "0*.SH") or fnmatchcase(code, "3*.SZ")}
    if dataset.directories and not codes:
        return
    if not dataset.selectors:
        yield from _request_plans(dataset_id, dataset, sorted(codes))
        return
    for selector in dataset.selectors:
        params = {"ts_code": selector} if selector else {}
        topic = _topic(dataset_id, selector)
        if topic:
            params["topic"] = topic
        pattern = selector or ("*.SI" if dataset_id == "rt_sw_k" else "*.SZ")
        yield params, lambda code, pattern=pattern: fnmatchcase(code, pattern)


def _narrow_hk_plan(queue, selector):
    if not re.fullmatch(r"[0-9]\*\.HK", selector):
        return False
    # Two digits identify at most 1,000 distinct five-digit exchange codes.
    for digit in reversed(range(10)):
        pattern = f"{selector[0]}{digit}*.HK"
        queue.appendleft(({"ts_code": pattern}, lambda code, pattern=pattern: fnmatchcase(code, pattern)))
    return True


def _hk_code_limit(error):
    message = str(error)
    return message.startswith("Tushare 业务状态 50101，") and "单次获取数量过多" in message


def _hk_no_query(error):
    message = str(error)
    return message.startswith("Tushare 业务状态 50101，") and "无法拼凑出合格的查询条件" in message


def _segment(params):
    selector = params.get("ts_code") or ""
    codes = [code for code in selector.split(",") if code]
    if len(codes) <= 1:
        label = selector or "全部"
        return label, {"segment": label}
    label = f"{len(codes)} 个代码 {codes[0]}…{codes[-1]}"
    return label, {"segment": label, "count": len(codes), "first": codes[0], "last": codes[-1],
                   "codes": codes[:SEGMENT_SAMPLE_CODES]}


def _hk_prefix_known(store, pattern, listed):
    """Whether the snapshot or hk_basic holds a code under pattern; None when hk_basic is not synced."""
    prefix = pattern.partition("*")[0]
    table = realtime_tables["rt_hk_k"]
    with store._read_connection() as conn:
        if conn.scalar(select(table.c.ts_code).where(table.c.ts_code.startswith(prefix)).limit(1)) is not None:
            return True
    if not listed:
        return None
    return any(code.startswith(prefix) for code in listed)


def _reserve_bond_market(store, market_count):
    with store._write_transaction() as conn:
        key = operations.c.name == CB_REALTIME_QUOTA_STATE
        store._upsert(conn, operations, [{"name": CB_REALTIME_QUOTA_STATE,
                                         "payload": json_text({"ready_at": 0, "market": 0})}], [])
        state = json.loads(conn.scalar(select(operations.c.payload).where(key).with_for_update()))
        now = datetime.now(timezone.utc).timestamp()
        if now < state["ready_at"]:
            return None, state["ready_at"]
        market = state["market"] % market_count
        ready_at = now + CB_REALTIME_INTERVAL
        conn.execute(operations.update().where(key).values(
            payload=json_text({"ready_at": ready_at, "market": (market + 1) % market_count})))
        return market, ready_at


def _refresh_dataset(store, client, dataset_id, dataset, cancelled, exchanges=None, market_time=None,
                     capture=None):
    result = {"id": dataset_id, "title": dataset.title}
    rows = {}
    warnings = []
    failed_segments = []
    empty_segments = []
    hk_listed = None
    session_ended = False
    bond_market = None
    try:
        codes, missing = _active_codes(store, dataset.directories)
        if exchanges is not None:
            codes = {code for code in codes if code.rpartition(".")[2] in exchanges
                     and (market_time is None or active_futures_code(code, market_time))}
        plans = list(_refresh_plans(dataset_id, dataset, codes))
        if missing:
            warnings.append(f"缺少已同步的基础名录 {', '.join(missing)}")
        if dataset_id == "rt_cb_k" and plans:
            if cancelled and cancelled():
                raise IngestCancelled("实时采集已停止")
            now = datetime.now(SHANGHAI)
            if market_time is not None and (now.date() != market_time.date() or not active_cash_dataset(dataset_id, now)):
                return result | {"status": "closed", "rows": 0, "message": "交易时段已结束"}
            market, ready_at = _reserve_bond_market(store, len(plans))
            next_time = datetime.fromtimestamp(ready_at, SHANGHAI).strftime("%m-%d %H:%M")
            if market is None:
                return result | {"status": "quota_wait", "rows": 0,
                                 "message": f"上游每小时 1 次，最早 {next_time} 可刷新"}
            plans = [plans[market]]
            bond_market = "沪市" if plans[0][0]["ts_code"].endswith(".SH") else "深市"
        queue = deque(plans)
        while queue:
            params, accepts_code = queue.popleft()
            if cancelled and cancelled():
                raise IngestCancelled("实时采集已停止")
            batch_codes = ()
            if market_time is not None and exchanges is not None:
                now = datetime.now(SHANGHAI)
                planned_codes = params["ts_code"].split(",")
                batch_codes = tuple(code for code in planned_codes if active_futures_code(code, now))
                session_ended |= len(batch_codes) != len(planned_codes)
                if not batch_codes:
                    continue
                params = {**params, "ts_code": ",".join(batch_codes)}
                accepts_code = frozenset(batch_codes).__contains__

            def market_closed():
                now = datetime.now(SHANGHAI)
                if exchanges is not None:
                    return not all(active_futures_code(code, now) for code in batch_codes)
                return now.date() != market_time.date() or not active_cash_dataset(dataset_id, now)

            def request_cancelled():
                return (cancelled and cancelled()) or market_closed()

            if market_time is not None and market_closed():
                session_ended = True
                break
            try:
                chunk, issues = _query_rows(client, dataset_id, dataset, params, accepts_code,
                                            request_cancelled if market_time is not None else cancelled)
            except IngestCancelled:
                if market_time is None or (cancelled and cancelled()):
                    raise
                session_ended = True
                if exchanges is None:
                    break
            except HourlyQuotaError:
                if bond_market is None:
                    raise
                return result | {"status": "quota_wait", "rows": 0,
                                 "message": f"Tushare 小时额度已用完，最早 {next_time} 可刷新"}
            except RequestError as exc:
                if dataset_id == "rt_hk_k" and _hk_code_limit(exc):
                    if not _narrow_hk_plan(queue, params["ts_code"]):
                        warnings.append(f"{params['ts_code']} · {exc}")
                        failed_segments.append(_segment(params)[1] | {"error": str(exc)[:200]})
                    continue
                if (dataset_id == "rt_hk_k" and _hk_no_query(exc)
                        and re.fullmatch(r"[0-9]{1,2}\*\.HK", params["ts_code"])):
                    try:
                        if hk_listed is None:
                            hk_listed = store.instrument_values("hk_basic")
                        known = _hk_prefix_known(store, params["ts_code"], hk_listed)
                    except SQLAlchemyError:
                        known = None
                    if known is False:
                        empty_segments.append(params["ts_code"])
                        continue
                label, segment = _segment(params)
                warnings.append(f"{label} · {exc}")
                failed_segments.append(segment | {"error": str(exc)[:200]})
                # A slow selector says nothing about the next one; the cycle deadline still bounds the loop.
                if exc.status == "blocked" or exc.network_unavailable or exc.invalid_token or (
                        exc.stop_dataset and not exc.timed_out):
                    break
            else:
                _merge_latest(rows, chunk)
                if (dataset_id == "rt_hk_k" and RESPONSE_CAP_WARNING in issues
                        and _narrow_hk_plan(queue, params["ts_code"])):
                    issues.remove(RESPONSE_CAP_WARNING)
                warnings.extend(issues)
        if cancelled and cancelled():
            raise IngestCancelled("实时采集已停止")
        if dataset.selectors and dataset.directories:
            rows = {code: row for code, row in rows.items() if code in codes}
        write_realtime(store, dataset_id, rows)
        if not plans:
            status, detail = "unavailable", "; ".join(warnings) if warnings else "基础名录没有匹配的标的"
        elif warnings:
            if session_ended:
                warnings.append("交易时段已结束，剩余分片暂停")
            status, detail = ("partial" if rows else "failed"), "；".join(dict.fromkeys(warnings))[:360]
        elif session_ended:
            status, detail = ("partial" if rows else "closed"), "交易时段已结束，剩余分片暂停"
        else:
            status, detail = ("complete", None) if rows else ("empty", "上游暂无行情")
            if bond_market is not None:
                detail = f"{bond_market}已更新，沪深按每小时 1 次轮换" if rows else f"{bond_market}暂无行情"
        if empty_segments and status in ("complete", "empty"):
            detail = f"{'、'.join(empty_segments)} 上游和 hk_basic 都没有代码，按空段处理"
        if failed_segments:
            result["failed_segments"] = failed_segments[:FAILED_SEGMENT_LIMIT]
    except IngestCancelled:
        status, detail, rows = "interrupted", "实时采集已停止", {}
    except IngestError as exc:
        status, detail, rows = "failed", str(exc)[:360], {}
    except SQLAlchemyError as exc:
        LOGGER.warning("Realtime database operation failed (%s, %s)", dataset_id, type(exc).__name__,
                       extra={"ops_log": False})
        ops_log.exception("realtime.storage_failed", exc, kind="realtime", dataset_id=dataset_id,
                          message=f"{dataset_id} 实时快照写库失败：{type(exc).__name__}")
        status, detail, rows = "failed", "实时快照数据库操作失败", {}
    if capture is not None and status == "complete":
        capture.update(rows)
    return result | {"status": status, "rows": len(rows), "message": detail}


def update_realtime(store, client, *, cancelled=None, scopes=None, market_time=None, rt_k_batch=None):
    """Optionally retain just this cycle's complete A-share batch for the local industry calculation."""
    if rt_k_batch is not None:
        rt_k_batch.clear()
    if scopes is None:
        scopes = dict.fromkeys(REALTIME_DATASETS)
    if not scopes:
        return []
    with ThreadPoolExecutor(max_workers=len(scopes), thread_name_prefix="realtime") as pool:
        futures = [pool.submit(ops_log.carry(_refresh_dataset), store, client, key, REALTIME_DATASETS[key],
                               cancelled, exchanges, market_time, rt_k_batch if key == "rt_k" else None)
                   for key, exchanges in scopes.items()]
        return [future.result() for future in futures]
