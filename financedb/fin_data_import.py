"""One-shot copy from a local fin-data export. Official incremental jobs stay unchanged.

The export is a SQLite file with us_macro_monthly, gold_cot_weekly,
open_supplementary_batch and open_supplementary_fact. This module does not
import fin-data and does not open a fin-data database URL. It also does not
write ingestion partitions, so the next incremental run still reads official
sources.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
import json
import sqlite3

from sqlalchemy import func, select

from .business_tables import business_tables
from .catalog import load_profiles
from .code_migrations import load_migrations
from .official_next import (
    DEV_ROWS, EIA_WEEKLY, FAI_CODES, FRED_NEXT, RETAIL_CODES, SAFE_LABELS, TRADE_ROWS,
)
from .official_sources import _decimal, _num


SOURCE_TABLES = (
    "us_macro_monthly",
    "gold_cot_weekly",
    "open_supplementary_batch",
    "open_supplementary_fact",
)
TARGET_DATASETS = (
    "cftc_comex_gold",
    "eia_weekly_petroleum",
    "eia_monthly_supply",
    "fred_us_series",
    "cn_retail",
    "cn_fai",
    "cn_goods_trade",
    "cn_dev_inv",
    "cn_budget_exp",
    "cn_rmb_credit",
    "cn_bop_bpm6",
    "us_tic_ltn",
    "cn_cfets_valuation",
    "lme_closing_stock",
)
NOT_IMPORTED = (
    "MORTGAGE30US",
    "致密油八个产区",
)

# fin-data indicator slugs in us_macro_monthly. mortgage_30y is month-end there.
FRED_INDICATORS = {
    "fiscal_receipts": "MTSR133FMS",
    "fiscal_outlays": "MTSO133FMS",
    "fiscal_deficit": "MTSDS133FMS",
    "gov_debt": "GFDEBTN",
    "labor_force_part": "CIVPART",
    "avg_hourly_yoy": "AHETPI",
    "industrial_prod_yoy": "INDPRO",
    "umich_sentiment": "UMCSENT",
    "case_shiller_20": "CSUSHPINSA",
    "trade_balance": "BOPGSTB",
    "current_account": "IEABC",
    "nfci": "NFCI",
    "dxy_fred": "DTWEXBGS",
    "ig_spread": "BAMLC0A0CM",
    "hy_spread": "BAMLH0A0HYM2",
}
SKIPPED_FRED = {"mortgage_30y": "MORTGAGE30US"}

WEEKLY_CODES = {"990900001": "WCESTUS1", "990900002": "WGTSTUS1", "990900003": "WPULEUS3"}
MONTHLY_CODE = "150011055"
TIC_CODE = "150011007"
# Product 216 is the summed tight-oil series. Product 220 is Cushing spot.
SKIPPED_PRODUCTS = {216, 220}
IMPORT_PRODUCTS = {192, 194, 195, 197, 198, 199, 201, 211, 215, 218, 219, 289, 298}
LME_PUBLIC_SOURCE = "LME:official-public-closing-stock"
CREDIT_CODES = load_migrations()["cn_rmb_credit_fin_data_codes"]["by_legacy"]
LME_METALS = {"AA", "AH", "CA", "CO", "NA", "NI", "PB", "SN", "ZS"}

RETAIL_NAME = {code: name for name, codes in RETAIL_CODES.items() for code in codes}
FAI_NAME = {}
for _label, _code in FAI_CODES.items():
    FAI_NAME.setdefault(_code, _label)
TRADE_NAME = {code: name for name, codes in TRADE_ROWS.items() for code in codes}
TRADE_NAME["210032348"] = "当月出口减进口"
TRADE_NAME["210032347"] = "累计出口减进口"
DEV_NAME = {}
DEV_UNIT = {}
for _label, _amount, _yoy in DEV_ROWS:
    DEV_NAME[_amount] = _label + "累计额"
    DEV_NAME[_yoy] = _label + "官方同比"
    DEV_UNIT[_amount] = "亿元"
    DEV_UNIT[_yoy] = "%"
BOP_NAME = {str(110349000 + index): label + "（BPM6单季）" for index, label in enumerate(SAFE_LABELS, 1)}
BUDGET_NAME = {"110002480": "全国一般公共预算累计支出", "110002481": "全国一般公共预算累计支出同比"}
BUDGET_UNIT = {"110002480": "亿元", "110002481": "%"}

# code -> (dataset, name, unit, source). Names match the official parsers' keys.
INDICATOR_ROWS = {}
for _code, _name in RETAIL_NAME.items():
    INDICATOR_ROWS[_code] = ("cn_retail", _name, "见指标说明", "国家统计局")
for _code, _name in FAI_NAME.items():
    INDICATOR_ROWS[_code] = ("cn_fai", _name, "%", "国家统计局")
for _code, _name in TRADE_NAME.items():
    INDICATOR_ROWS[_code] = ("cn_goods_trade", _name, "亿元" if _code.startswith("21003234") else "亿元或%", "国家统计局（海关总署）")
for _code, _name in DEV_NAME.items():
    INDICATOR_ROWS[_code] = ("cn_dev_inv", _name, DEV_UNIT[_code], "国家统计局")
for _code, _name in BUDGET_NAME.items():
    INDICATOR_ROWS[_code] = ("cn_budget_exp", _name, BUDGET_UNIT[_code], "财政部")
for _code, _name in BOP_NAME.items():
    INDICATOR_ROWS[_code] = ("cn_bop_bpm6", _name, "亿美元", "国家外汇管理局")

PRODUCT_CODES = {
    192: set(RETAIL_NAME),
    194: set(FAI_NAME),
    195: set(TRADE_NAME),
    198: set(DEV_NAME),
    197: set(BUDGET_NAME),
    201: set(BOP_NAME),
    211: {TIC_CODE},
    215: {MONTHLY_CODE},
    218: {"990900003"},
    219: {"990900001", "990900002"},
}


def load_sqlite(path: Path) -> dict:
    """Read the four export tables. A database URL is refused."""
    text = str(path)
    if "://" in text:
        raise ValueError("导入只读本机 SQLite 文件，不连接 fin-data")
    source = Path(path)
    if not source.is_file():
        raise ValueError(f"找不到导出文件 {source}")
    uri = source.resolve().as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise ValueError(f"无法读取导出文件 {source}") from exc
    connection.row_factory = sqlite3.Row
    try:
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = [name for name in SOURCE_TABLES if name not in names]
        if missing:
            raise ValueError("导出文件缺少表：" + "、".join(missing))
        snapshot = {}
        for name in SOURCE_TABLES:
            snapshot[name] = [dict(row) for row in connection.execute(f"SELECT * FROM {name}")]
    finally:
        connection.close()
    return snapshot


def map_snapshot(snapshot: dict) -> tuple[dict[str, list[dict]], dict]:
    """Turn export rows into business rows. Unknown products and the two skipped series stay out."""
    rows = {dataset_id: {} for dataset_id in TARGET_DATASETS}
    skipped = {"MORTGAGE30US": 0, "致密油八个产区": 0, "RWTC": 0, "问财口径": 0, "其他": 0}
    _map_fred(snapshot.get("us_macro_monthly") or [], rows, skipped)
    _map_cot(snapshot.get("gold_cot_weekly") or [], rows, skipped)
    _map_facts(snapshot.get("open_supplementary_batch") or [], snapshot.get("open_supplementary_fact") or [], rows, skipped)
    mapped = {dataset_id: [item[1] for item in found.values()] for dataset_id, found in rows.items()}
    return mapped, {
        "datasets": {dataset_id: len(found) for dataset_id, found in mapped.items()},
        "skipped": skipped,
        "not_imported": list(NOT_IMPORTED),
    }


def import_fin_data_history(store, source: Path, profiles=None) -> dict:
    """Load the export into empty business tables and leave ingest checkpoints alone."""
    profiles = profiles or load_profiles()
    snapshot = load_sqlite(Path(source))
    mapped, summary = map_snapshot(snapshot)
    occupied = _occupied(store)
    if occupied:
        raise ValueError("目标表已有数据，导入前应为空：" + "、".join(occupied))
    written = {}
    for dataset_id in TARGET_DATASETS:
        batch = mapped[dataset_id]
        if not batch:
            written[dataset_id] = {"inserted": 0, "updated": 0}
            continue
        inserted, updated = _apply(store, profiles[dataset_id], batch)
        written[dataset_id] = {"inserted": inserted, "updated": updated}
    return {
        **summary,
        "written": written,
        "checkpoints": "unchanged",
        "incremental": "official",
    }


def _occupied(store) -> list[str]:
    found = []
    with store._read_connection() as conn:
        for dataset_id in TARGET_DATASETS:
            table = business_tables[dataset_id]
            if conn.scalar(select(func.count()).select_from(table)):
                found.append(dataset_id)
    return found


def _apply(store, profile, rows):
    result = store.apply_business_rows(profile, rows)
    return result["inserted"], result["updated"]


def _map_fred(source_rows, rows, skipped):
    for raw in source_rows:
        indicator = str(raw.get("indicator") or "")
        if indicator in SKIPPED_FRED:
            skipped["MORTGAGE30US"] += 1
            continue
        series_id = FRED_INDICATORS.get(indicator)
        if series_id is None:
            skipped["其他"] += 1
            continue
        observed = _day(raw.get("obs_date"))
        value = _decimal(raw.get("value"))
        if not observed or value is None:
            skipped["其他"] += 1
            continue
        spec = FRED_NEXT[series_id]
        row = {
            "series_id": series_id,
            "series_title": spec["series_title"],
            "obs_date": observed,
            "value": _num(value),
            "source_obs_date": observed,
            "unit": spec["unit"],
            "transform": spec["transform"],
            "source": str(raw.get("source") or "FRED"),
        }
        if spec["transform"] != "yoy":
            row["raw_value"] = _num(value)
        _keep(rows["fred_us_series"], (series_id, observed), row, _rank(raw.get("collected_at"), observed))


def _map_cot(source_rows, rows, skipped):
    for raw in source_rows:
        observed = _day(raw.get("report_date"))
        long_side = _decimal(raw.get("noncomm_long"))
        short_side = _decimal(raw.get("noncomm_short"))
        interest = _decimal(raw.get("open_interest"))
        if not observed or None in {long_side, short_side, interest}:
            skipped["其他"] += 1
            continue
        _keep(rows["cftc_comex_gold"], (observed,), {
            "report_date": observed,
            "noncomm_long": _num(long_side),
            "noncomm_short": _num(short_side),
            "noncomm_net": _num(long_side - short_side),
            "open_interest": _num(interest),
            "source": "CFTC",
        }, _rank(raw.get("updated_at"), observed))


def _map_facts(batches, facts, rows, skipped):
    current = _current_facts(batches, facts, skipped)
    for batch, fact, rank in current:
        product = int(batch["product_id"])
        payload = _payload(fact.get("payload_json"))
        if product == 298:
            _map_cfets(payload, fact, rows, skipped, rank)
            continue
        if product == 289:
            _map_lme(batch, payload, fact, rows, skipped, rank)
            continue
        if product == 199:
            _map_credit(payload, fact, rows, skipped, rank)
            continue
        code = _code(fact, payload)
        observed = _day(fact.get("event_date")) or _day(payload.get("endDate") or payload.get("endDt"))
        value = _measure(payload)
        if code not in PRODUCT_CODES.get(product, ()) or not observed or value is None:
            skipped["其他"] += 1
            continue
        if product in {218, 219}:
            series_id = WEEKLY_CODES[code]
            label, _english, _heading, unit = EIA_WEEKLY[series_id]
            _keep(rows["eia_weekly_petroleum"], (series_id, observed), {
                "series_id": series_id,
                "series_title": label,
                "obs_date": observed,
                "value": _num(value),
                "unit": unit,
                "source": "EIA",
            }, rank)
            continue
        if product == 215:
            _keep(rows["eia_monthly_supply"], ("MCRFPUS2", observed), {
                "series_id": "MCRFPUS2",
                "series_title": "美国原油月度日均产量",
                "obs_date": observed,
                "value": _num(value),
                "unit": "千桶/日",
                "vintage": "",
                "source": "EIA",
            }, rank)
            continue
        if product == 211:
            _keep(rows["us_tic_ltn"], ("TIC_LT_NOTES", observed), {
                "series_id": "TIC_LT_NOTES",
                "series_title": "外国及国际组织净买入美国长期国债（不含 Bills）",
                "obs_date": observed,
                "value": _num(value),
                "unit": "百万美元",
                "source": "美国财政部 TIC",
            }, rank)
            continue
        dataset_id, name, unit, source = INDICATOR_ROWS[code]
        row = {
            "indicator_code": code,
            "indicator_name": name,
            "period_end": observed,
            "value": _num(value),
            "unit": unit,
            "source": source,
        }
        published = _published(payload)
        if published:
            row["pub_date"] = published
        _keep(rows[dataset_id], (code, observed), row, rank)


def _map_lme(batch, payload, fact, rows, skipped, rank):
    if str(batch.get("source_name") or "") != LME_PUBLIC_SOURCE:
        skipped["其他"] += 1
        return
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    metal = str(data.get("futureCode") or batch.get("scope_key") or "").strip().upper()
    observed = _day(data.get("tradeDate")) or _day(fact.get("event_date"))
    value = _decimal(data.get("inventoryClose"))
    if metal not in LME_METALS or not observed or value is None or value < 0:
        skipped["其他"] += 1
        return
    _keep(rows["lme_closing_stock"], (metal, observed), {
        "metal_code": metal,
        "trade_date": observed,
        "inventory_close": _num(value),
        "unit": "公吨",
        "source": "LME",
    }, rank)


def _map_credit(payload, fact, rows, skipped, rank):
    name = _label(payload)
    observed = _day(fact.get("event_date")) or _day(payload.get("endDt") or payload.get("endDate"))
    value = _measure(payload)
    if not name or name.isdigit() or len(name) > 80 or not observed or value is None:
        skipped["其他"] += 1
        return
    # A name outside the mapping keeps the fin-data name; the workbench migration preview lists it.
    code, label = CREDIT_CODES.get(name, (name, name))
    _keep(rows["cn_rmb_credit"], (code, observed), {
        "item_code": code,
        "item_name": label,
        "period_end": observed,
        "value": _num(value),
        "unit": "亿元",
        "source": "中国人民银行",
    }, rank)


def _map_cfets(payload, fact, rows, skipped, rank):
    code = str(payload.get("bondCode") or fact.get("security_code") or "").strip()
    observed = _day(payload.get("publishDate")) or _day(fact.get("event_date"))
    duration = _decimal(payload.get("modifiedDuration"))
    dirty = _decimal(payload.get("dirtyPrice"))
    if not code or not observed or duration is None or dirty is None:
        skipped["其他"] += 1
        return
    row = {
        "bond_code": code,
        "bond_name": str(payload.get("bondName") or ""),
        "value_date": observed,
        "dirty_price": _num(dirty),
        "duration": _num(duration),
        "source": "中国货币网",
    }
    for field, raw_name in (
        ("clean_price", "cleanPrice"),
        ("yield_pct", "yieldRate"),
        ("convexity", "convexity"),
        ("bpv", "basisPointValue"),
    ):
        number = _decimal(payload.get(raw_name))
        if number is not None:
            row[field] = _num(number)
    _keep(rows["cn_cfets_valuation"], (code, observed), row, rank)


def _current_facts(batches, facts, skipped):
    """Keep a fact unless a newer batch of the same scope covers its event date."""
    by_id = {}
    for batch in batches:
        try:
            product = int(batch.get("product_id"))
        except (TypeError, ValueError):
            skipped["其他"] += 1
            continue
        if product in SKIPPED_PRODUCTS:
            skipped["致密油八个产区" if product == 216 else "RWTC"] += 1
            continue
        if product not in IMPORT_PRODUCTS:
            skipped["其他"] += 1
            continue
        by_id[str(batch.get("batch_id"))] = batch
    grouped = {}
    for batch in by_id.values():
        grouped.setdefault((int(batch["product_id"]), str(batch.get("scope_kind") or ""), str(batch.get("scope_key") or "")), []).append(batch)
    newer = {}
    for key, jobs in grouped.items():
        ordered = sorted(jobs, key=lambda job: _batch_rank(job), reverse=True)
        newer[key] = ordered
    selected = []
    for fact in facts:
        batch = by_id.get(str(fact.get("batch_id")))
        if batch is None:
            continue
        when = _day(fact.get("event_date"))
        scope = (int(batch["product_id"]), str(batch.get("scope_kind") or ""), str(batch.get("scope_key") or ""))
        rank = _batch_rank(batch)
        if when and any(rank < _batch_rank(other) and _inside(when, other) for other in newer[scope]):
            continue
        selected.append((batch, fact, rank))
    return selected


def _keep(bucket, key, row, rank):
    current = bucket.get(key)
    if current is None or rank >= current[0]:
        bucket[key] = (rank, row)


def _batch_rank(batch) -> tuple:
    return (_stamp(batch.get("recorded_at")), str(batch.get("batch_id") or ""))


def _rank(stamp, observed) -> tuple:
    return (_stamp(stamp), str(observed or ""))


def _stamp(value) -> tuple:
    if isinstance(value, bool) or value is None:
        return (1, 0.0, "")
    if isinstance(value, (int, float)):
        return (0, float(value), "")
    text = str(value)
    try:
        return (0, float(text), "")
    except ValueError:
        return (1, 0.0, text)


def _inside(observed: str, batch) -> bool:
    start, end = _day(batch.get("window_start")), _day(batch.get("window_end"))
    return bool(start and end and start <= observed <= end)


def _payload(value) -> dict:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _code(fact, payload) -> str:
    raw = fact.get("indicator_code")
    if raw in (None, ""):
        raw = payload.get("indicatorCode", payload.get("indCode", payload.get("indexCode")))
    text = str(raw or "").strip()
    return text[:-2] if text.endswith(".0") else text


def _measure(payload):
    for key in ("dataValue", "dataVal"):
        if payload.get(key) not in (None, ""):
            return _decimal(payload.get(key))
    return None


def _label(payload) -> str:
    for key in ("indName", "indicatorName", "indexName"):
        if payload.get(key) not in (None, ""):
            return "".join(str(payload[key]).split())
    return ""


def _published(payload) -> str:
    for key in ("pubDt", "publishDate", "pubDate"):
        found = _day(payload.get(key))
        if found:
            return found
    return ""


def _day(value) -> str:
    if isinstance(value, date):
        return value.isoformat()
    text = str(value or "")[:10]
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError:
            return ""
    return ""
