"""Collect precious-metal snapshots and the Shanghai–London gold spread.

Sources follow fin-data (ai-agent-platform ``58e9272c``), approved for this
database on 2026-12-08 on the condition that the two tables are read only
through per-user dataset grants:

- ``jin.js`` from 黄金价格网 for ``hf_XAU``, ``hf_XAG``, ``hf_GC`` and SGE
  Au(T+D) ``gds_AUTD`` (``realtime_precious_metals.py``; AUTD approved
  2026-12-09);
- Eastmoney push2 ``ulist.np`` for SGE Au99.99, falling back to the same
  ``jin.js`` ``SGE_AU9999`` entry (``realtime_sge_em.py``);
- Tencent ``whUSDCNY`` for the exchange rate, falling back to the latest stored
  ``fx_daily`` ``USDCNH.FXCM`` bid close (``gold_spread.py``).

``gold_cross_spread`` is derived from the ``rt_precious`` rows of the same cycle.
"""

from datetime import datetime, timezone
import logging
import os
import re

import httpx
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from . import ops_log
from .business_tables import business_tables
from .ingest import SHANGHAI
from .realtime import RESTRICTED_REALTIME, _number, _source_stamp, _utc_stamp, write_realtime


LOGGER = logging.getLogger(__name__)

JIN_URL = "https://res.huangjinjiage.com.cn/jin.js"
EASTMONEY_ULIST_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
EASTMONEY_UT = "fa5fd1943c7b386f172d6893dbfba10b"
TENCENT_FX_URL = "https://qt.gtimg.cn/q=whUSDCNY"
TIMEOUT = 5.0
TROY_OZ_PER_G = 31.1034768
JIN_PRODUCTS = {"XAUUSD": "hf_XAU", "XAGUSD": "hf_XAG", "GC": "hf_GC", "AUTD": "gds_AUTD"}
AU9999 = "AU9999"
CROSS_CODE = "AU9999-XAU"
JIN_ENTRY = re.compile(r'var hq_str_([^=]+)="([^"]*)"')
TENCENT_ENTRY = re.compile(r'v_whUSDCNY="([^"]*)"')


def parse_jin(text):
    return {key: [part.strip() for part in value.split(",")] for key, value in JIN_ENTRY.findall(text or "")}


def _at(values, index):
    if index >= len(values):
        return None
    raw = str(values[index] or "").strip().removesuffix("%")
    return None if raw in {"", "--", "NaN"} else _number(raw)


def _round(value, digits=4):
    return round(value, digits) if value is not None else None


def _change(current, last_close):
    if current is None or last_close is None or last_close == 0:
        return None, None
    change = current - last_close
    return round(change, 4), round(change / last_close * 100, 2)


def _range(current, high, low):
    if high is not None and low is not None and high < low:
        high, low = low, high
    if current is not None:
        high = max(high, current) if high is not None else None
        low = min(low, current) if low is not None else None
    return high, low


def _positive(value):
    return value if value is not None and value > 0 else None


def _jin_row(code, values, collected_at):
    """hf_ and gds_ entries share one layout: 0 current, 1 unused (blank, 0 or a copy of the previous
    close), 2 bid, 3 ask, 4 high, 5 low, 6 time, 7 previous close, 8 open, 12 date."""
    current = _at(values, 0)
    if len(values) < 9 or current is None or current <= 0:
        return None
    last_close = _positive(_at(values, 7))
    high, low = _range(current, _positive(_at(values, 4)), _positive(_at(values, 5)))
    change, percent = _change(current, last_close)
    day = values[12] if len(values) > 12 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", values[12]) else None
    clock = values[6] if re.fullmatch(r"\d{2}:\d{2}:\d{2}", values[6] or "") else None
    return {"ts_code": code, "current_price": round(current, 4), "last_close": _round(last_close),
            "change": change, "change_percent": percent, "open": _round(_positive(_at(values, 8))),
            "high": _round(high), "low": _round(low), "date": day, "update_time": clock,
            "source": "黄金价格网 jin.js",
            "source_time": _source_stamp(f"{day}T{clock}") if day and clock else None,
            "collected_at": collected_at}


def _jin_sge_row(values, collected_at):
    """SGE_ entries: 3 current, 5 previous close, 6 open, 7 high, 8 low, 16 "date time"."""
    current = _at(values, 3)
    if current is None or current <= 0:
        return None
    last_close = _at(values, 5)
    high, low = _range(current, _at(values, 7), _at(values, 8))
    change, percent = _change(current, last_close)
    stamp = str(values[16] or "").strip() if len(values) > 16 else ""
    day, _, clock = stamp.partition(" ")
    return {"ts_code": AU9999, "current_price": round(current, 4), "last_close": _round(last_close),
            "change": change, "change_percent": percent, "open": _round(_at(values, 6)),
            "high": _round(high), "low": _round(low), "date": day or None, "update_time": clock or None,
            "source": "黄金价格网 jin.js（SGE 回退）",
            "source_time": _source_stamp(f"{day}T{clock}") if day and clock else None,
            "collected_at": collected_at}


def _cents(value):
    number = _number(value) if value not in (None, "", "-") else None
    return round(number / 100, 4) if number else None


def _eastmoney_row(body, collected_at, observed):
    """ulist.np prices are integers ×100: f2 current, f17 open, f18 previous close."""
    if not isinstance(body, dict) or body.get("rc") != 0:
        return None
    rows = (body.get("data") or {}).get("diff") or []
    row = next((item for item in rows if isinstance(item, dict) and item.get("f12") == AU9999), None)
    current = _cents(row.get("f2")) if row else None
    if current is None:
        return None
    last_close = _cents(row.get("f18"))
    change, percent = _change(current, last_close)
    local = observed.astimezone(SHANGHAI)
    return {"ts_code": AU9999, "current_price": current, "last_close": last_close, "change": change,
            "change_percent": percent, "open": _cents(row.get("f17")), "high": None, "low": None,
            "date": local.date().isoformat(), "update_time": local.strftime("%H:%M:%S"),
            "source": "东方财富 push2", "source_time": None, "collected_at": collected_at}


def precious_rows(jin_text, eastmoney_body, *, observed):
    collected_at = _utc_stamp(observed)
    jin = parse_jin(jin_text)
    rows = {}
    for code, key in JIN_PRODUCTS.items():
        row = _jin_row(code, jin.get(key, []), collected_at)
        if row:
            rows[code] = row
    au = _eastmoney_row(eastmoney_body, collected_at, observed)
    fallback = _jin_sge_row(jin.get("SGE_AU9999", []), collected_at)
    if au is None:
        au = fallback
    elif au["last_close"] is None and fallback and fallback["last_close"] is not None:
        au["last_close"] = fallback["last_close"]
        au["change"], au["change_percent"] = _change(au["current_price"], au["last_close"])
    if au:
        rows[AU9999] = au
    return rows


def parse_tencent_fx(text):
    """Tencent whUSDCNY: field 3 is the latest rate, field 5 the time as YYYYMMDDHHMMSS."""
    match = TENCENT_ENTRY.search(text or "")
    if not match:
        return None
    values = match.group(1).split("~")
    rate = _at(values, 3)
    if rate is None or rate <= 0:
        return None
    return rate


def _latest(store, dataset_id, code, fields):
    table = business_tables[dataset_id]
    profile = table.info["profile"]
    date_field = profile["date_field"]
    query = (select(*(table.c[name] for name in fields))
             .where(table.c[profile["code_field"]] == code)
             .order_by(table.c[date_field].desc()).limit(1))
    with store._read_connection() as conn:
        row = conn.execute(query).mappings().first()
    return dict(row) if row else None


def daily_fallbacks(store):
    """Latest stored USDCNH bid close and the latest AU main-contract close."""
    result = {"usdcnh": None, "au_main": None, "au_close": None, "au_trade_date": None}
    try:
        fx = _latest(store, "fx_daily", "USDCNH.FXCM", ("bid_close", "ask_close"))
        if fx:
            result["usdcnh"] = next((value for value in (_number(fx.get("bid_close")), _number(fx.get("ask_close")))
                                     if value and value > 0), None)
        mapping = _latest(store, "fut_mapping", "AU.SHF", ("mapping_ts_code",))
        contract = (mapping or {}).get("mapping_ts_code")
        if contract:
            result["au_main"] = contract
            daily = _latest(store, "fut_daily", contract, ("trade_date", "close"))
            if daily:
                result["au_close"] = _number(daily.get("close"))
                result["au_trade_date"] = daily.get("trade_date")
    except (SQLAlchemyError, KeyError) as exc:
        ops_log.exception("realtime.fallback_failed", exc, level="WARN", kind="realtime", dataset_id="gold_cross_spread",
                          message=f"读取本库汇率和沪金主力兜底数据失败：{type(exc).__name__}")
    return result


def cross_spread_row(precious, fx_live, daily, *, observed):
    """gold_spread.py: spot spread from Au99.99 and XAU; futures reference from the AU main close and GC."""
    au = (precious.get(AU9999) or {}).get("current_price")
    xau = (precious.get("XAUUSD") or {}).get("current_price")
    gc = (precious.get("GC") or {}).get("current_price")
    if fx_live:
        fx_rate, fx_source = fx_live, "tencent:whUSDCNY"
    elif daily.get("usdcnh"):
        fx_rate, fx_source = daily["usdcnh"], "fx_daily:USDCNH.FXCM"
    else:
        fx_rate, fx_source = None, None
    collected_at = _utc_stamp(observed)
    row = {"ts_code": CROSS_CODE, "as_of": collected_at, "fx_rate": fx_rate, "fx_source": fx_source,
           "au9999_cny_per_g": au, "xau_usd_per_oz": xau, "gc_usd_per_oz": gc,
           "au_main_contract": daily.get("au_main"), "au_close_cny_per_g": daily.get("au_close"),
           "au_trade_date": daily.get("au_trade_date"), "spread_usd_per_oz": None, "spread_pct": None,
           "fut_spread_usd_per_oz": None, "available": False, "fut_available": False,
           "source_time": None, "collected_at": collected_at}
    if au and xau and fx_rate:
        equivalent = round(au * TROY_OZ_PER_G / fx_rate, 2)
        spread = round(equivalent - xau, 2)
        row.update(spread_usd_per_oz=spread, spread_pct=round(spread / xau * 100, 3), available=True)
    au_close = daily.get("au_close")
    if au_close and fx_rate and gc:
        row.update(fut_spread_usd_per_oz=round(round(au_close * TROY_OZ_PER_G / fx_rate, 2) - gc, 2),
                   fut_available=True)
    times = [stamp for code in (AU9999, "XAUUSD", "GC") if (stamp := (precious.get(code) or {}).get("source_time"))]
    row["source_time"] = min(times) if times and row["available"] else None
    return row


def precious_enabled():
    return os.getenv("FINANCEDB_PRECIOUS_REALTIME", "").strip() == "1"


def precious_open(now):
    """London and COMEX gold trade from Monday morning to Saturday morning, Beijing time."""
    local = now.astimezone(SHANGHAI)
    weekday, hour = local.weekday(), local.hour
    return (weekday == 0 and hour >= 6) or 1 <= weekday <= 4 or (weekday == 5 and hour < 6)


def _failure(exc):
    # HTTPStatusError text carries the full URL, including the Eastmoney ut parameter.
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    detail = str(exc).strip()
    return f"{type(exc).__name__}: {detail[:160]}" if detail else type(exc).__name__


def _get(client, label, url, errors, **kwargs):
    try:
        response = client.get(url, timeout=TIMEOUT, **kwargs)
        response.raise_for_status()
        return response
    except (httpx.HTTPError, OSError) as exc:
        errors.append(f"{label} {_failure(exc)}")
        LOGGER.warning("Precious realtime source %s failed: %s", label, _failure(exc), extra={"ops_log": False})
        host, path = ops_log.upstream(url)
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        ops_log.emit("realtime.source_failed", "WARN", kind="realtime", dataset_id="rt_precious", source=label,
                     upstream_host=host, upstream_path=path, http_status=status, phase="fetch",
                     message=f"贵金属实时来源 {label} 请求失败：{_failure(exc)}", **ops_log.error_fields(exc))
        return None


def update_precious(store, *, transport=None, now=None):
    """Refresh both restricted tables once and return one report per table."""
    observed = now or datetime.now(timezone.utc)
    errors = []
    with httpx.Client(transport=transport, follow_redirects=False,
                      headers={"User-Agent": "Mozilla/5.0 financedb"}) as client:
        jin = _get(client, "jin.js", JIN_URL, errors)
        eastmoney = _get(client, "东方财富", EASTMONEY_ULIST_URL, errors, params={
            "secids": f"118.{AU9999}", "fields": "f2,f3,f12,f14,f17,f18",
            "ut": os.getenv("FINANCEDB_EASTMONEY_UT", "").strip() or EASTMONEY_UT})
        tencent = _get(client, "腾讯汇率", TENCENT_FX_URL, errors)
    jin_text = jin.content.decode("gbk", "replace") if jin is not None else ""
    try:
        eastmoney_body = eastmoney.json() if eastmoney is not None else None
    except ValueError:
        eastmoney_body = None
    fx_live = parse_tencent_fx(tencent.content.decode("gbk", "replace")) if tencent is not None else None
    precious = precious_rows(jin_text, eastmoney_body, observed=observed)
    if jin is not None and not precious.keys() & JIN_PRODUCTS.keys():
        errors.append(f"jin.js 未解析到 {'、'.join(JIN_PRODUCTS.values())}（{len(jin.content)} 字节）")
        LOGGER.warning("Precious realtime jin.js returned no hf_ entries (%d bytes)", len(jin.content),
                       extra={"ops_log": False})
        host, path = ops_log.upstream(JIN_URL)
        ops_log.emit("realtime.source_failed", "WARN", kind="realtime", dataset_id="rt_precious", source="jin.js",
                     upstream_host=host, upstream_path=path, phase="validate", error_code="parse",
                     message=f"jin.js 未解析到伦敦金、伦敦银和 COMEX 金（{len(jin.content)} 字节）")
    cross = cross_spread_row(precious, fx_live, daily_fallbacks(store), observed=observed)
    reasons = f"；{'；'.join(errors)}" if errors else ""
    reports = []
    for dataset_id, rows in (("rt_precious", precious), ("gold_cross_spread", {CROSS_CODE: cross})):
        report = {"id": dataset_id, "title": RESTRICTED_REALTIME[dataset_id]}
        try:
            write_realtime(store, dataset_id, rows)
        except SQLAlchemyError:
            reports.append(report | {"status": "failed", "rows": 0, "message": "实时快照数据库操作失败"})
            continue
        if dataset_id == "rt_precious":
            missing = sorted({AU9999, *JIN_PRODUCTS} - rows.keys())
            status = "complete" if not missing else "partial" if rows else "failed"
            message = f"缺少 {', '.join(missing)}{reasons}" if missing else None
        else:
            status = "complete" if cross["available"] else "partial"
            message = None if cross["available"] else f"现货价差的输入不全，available=false{reasons}"
        reports.append(report | {"status": status, "rows": len(rows), "message": message})
    return reports
