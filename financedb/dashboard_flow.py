"""Source-specific industry flow snapshots and point-in-time Shenwan readings."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import os
import re

import httpx

from .dashboard_data import SeriesSpec, UpstreamError, _number, months_before, pct_rank
from .realtime_market_flow import DATASET_ID as MARKET_DATASET, MARKET_CODE
from .realtime_sector_flow import snapshot_is_fresh


SHANGHAI = timezone(timedelta(hours=8))
FLOW_TOTAL_TOP = 100
ROTATION_FIELDS = ("trade_date,ind_code,ind_name,n_members,n_traded,amount_share,turnover_count,turnover_rate,"
                   "breadth_count,above_ma20,eligible_count,active_count,active_share,excess_share,hhi,"
                   "rotation_speed,coverage_pct,advancers,change_count")
MARKET_DAILY = SeriesSpec("flow:market", "moneyflow_mkt_dc", 0.15,
                          "trade_date,net_amount,buy_lg_amount,buy_elg_amount")
FLOW_SPECS = (
    MARKET_DAILY,
    SeriesSpec("flow:rotation", "sw_industry_rotation", None, ROTATION_FIELDS, ident=("ind_code",),
               keep_months=36, window_days=93),
    SeriesSpec("flow:etf", "etf_share_size", 0.06, "trade_date,ts_code,etf_name,total_share,nav,exchange",
               ident=("ts_code", "exchange"), lookback_days=5, window_days=3),
    SeriesSpec("flow:etf_adj", "fund_adj", 0.06, "trade_date,ts_code,adj_factor", ident=("ts_code",),
               lookback_days=5, window_days=3),
    SeriesSpec("flow:tdx_roster", "tdx_index", 0.04, "trade_date,ts_code,name,idx_type",
               keep=lambda row: row.get("idx_type") == "行业板块", ident=("ts_code",)),
    SeriesSpec("flow:tdx_daily", "tdx_daily", 0.04, "trade_date,ts_code,bm_net,bm_ratio,amount,pct_change",
               ident=("ts_code",)),
)
FLOW_DATASETS = {spec.dataset for spec in FLOW_SPECS}
FLOW_TAILS = {spec.key for spec in FLOW_SPECS} | {"flow:industry"}


def flow_block(entries, *, top=None, **meta):
    """Keep the old sample total for API clients. Nested levels are not a market-wide total."""
    ordered = sorted(entries, key=lambda item: item["net"])
    inflow = [item for item in reversed(ordered) if item["net"] > 0]
    outflow = [item for item in ordered if item["net"] < 0]
    counted = entries if top is None else inflow[:top] + outflow[:top]
    return {**meta, "total": len(entries), "totalNet": sum(item["net"] for item in counted),
            "positive": len(inflow), "negative": len(outflow),
            "totalTop": top, "inflow": inflow[:8], "outflow": outflow[:8]}


def _time(value):
    try:
        stamp = datetime.fromisoformat(str(value))
        return stamp.astimezone(SHANGHAI) if stamp.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _local_stamp(value):
    stamp = _time(value)
    return stamp.strftime("%Y-%m-%d %H:%M:%S") if stamp else None


def _failure_note(body):
    failure = body.get("last_failure")
    if isinstance(failure, dict) and (at := _local_stamp(failure.get("at"))) and failure.get("reason"):
        return {"lastFailure": {"at": at, "reason": failure["reason"]}}
    return {}


def _market_values(row):
    return {"source": "东财", "net": _number(row.get("net_amount")),
            "large": _number(row.get("buy_lg_amount")), "extraLarge": _number(row.get("buy_elg_amount"))}


def daily_market(rows, reason=None):
    if not rows:
        return {"reason": reason or "暂无沪深大盘盘后数据", "unavailable": bool(reason)}
    day, row = max(rows, key=lambda pair: pair[0])
    values = _market_values(row)
    if values["net"] is None:
        return {"reason": f"{day} 沪深主力净额尚未发布"}
    if (values["large"] is not None and values["extraLarge"] is not None and
            abs(values["large"] + values["extraLarge"] - values["net"]) > 0.01):
        values["large"] = values["extraLarge"] = None
    return dict(values, asOf=day)


def live_market(client):
    """Use the two-exchange feed alone, even when sector rankings are unavailable."""
    try:
        body = client.realtime(MARKET_DATASET, [MARKET_CODE])
    except UpstreamError as exc:
        return {"reason": "看板账号未授权 rt_market_flow" if exc.status == 403 else "沪深主力净额暂缺"}
    except httpx.HTTPError:
        return {"reason": "沪深大盘快照读取失败"}
    rows = body.get("rows", []) if isinstance(body, dict) else []
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict) or rows[0].get("ts_code") != MARKET_CODE:
        return {"reason": "沪深主力净额暂缺"}
    row = rows[0]
    stamp = _time(row.get("source_time"))
    values = _market_values(row)
    if not stamp or values["net"] is None or not _local_stamp(row.get("collected_at")):
        return {"reason": "沪深主力净额或时间缺失"}
    return dict(values, asOf=stamp.strftime("%Y-%m-%d %H:%M"), sourceTime=stamp.isoformat(),
                collectedAt=_local_stamp(row["collected_at"]), **_failure_note(body))


def market_state(market, now, calendar, daily):
    stamp = _time(market.get("sourceTime"))
    if not stamp:
        return market
    valid = snapshot_is_fresh(stamp, stamp, now, calendar)
    minute = now.hour * 60 + now.minute
    state = ("archived" if not valid else "close" if minute >= 900
             else "lunch" if 690 <= minute < 780 else "live")
    result = dict(market, state=state, stale=not valid)
    # A late daily publication can arrive while the live endpoint is cached.
    # Compare the last minute of trading only, never the last available intraday quote.
    if state == "close" and (stamp.hour, stamp.minute) == (15, 0):
        check = {"state": "unavailable" if daily and daily.get("unavailable") else "pending"}
        if daily and daily.get("asOf") == stamp.date().isoformat() and daily.get("net") is not None:
            delta = round(abs(daily["net"] - market["net"]), 2)
            check = {"state": "matched" if delta == 0 else "different",
                     "dailyNet": daily["net"], "difference": delta}
        result["check"] = check
    return result


def live_sector(client, codes, batch_size, *, now, calendar, tdx=False, names=None):
    """Read a single source and collection round, never stitching pages from different snapshots."""
    rows = []
    diagnostics = {}
    if not codes:
        return {"placeholder": True, "reason": "还没有盘后板块名单（moneyflow_ind_dc），盘中资金流无从对照"}
    for offset in range(0, len(codes), batch_size):
        batch = codes[offset:offset + batch_size]
        try:
            body = client.realtime("rt_sector_flow", list(batch))
        except UpstreamError as exc:
            if exc.status == 503 and exc.code == "realtime_unavailable":
                continue
            reason = ("看板账号未授权 rt_sector_flow" if exc.status == 403 else
                      "行业资金服务繁忙" if exc.code == "query_busy" else f"行业资金读取失败（HTTP {exc.status}）")
            return {"placeholder": True, "reason": reason}
        except httpx.HTTPError as exc:
            return {"placeholder": True, "reason": f"读取失败：{type(exc).__name__}"}
        diagnostics.update(_failure_note(body))
        rows.extend(row for row in body.get("rows", []) if row.get("ts_code") in batch and row.get("collected_at"))
    stamp = max((r["collected_at"] for r in rows), default=None)
    received = {r["ts_code"]: r for r in rows}
    rows = [r for r in rows if r["collected_at"] == stamp and _number(r.get("net_amount")) is not None]
    if not rows:
        return {"placeholder": True, "reason": f"盘后名单中 {len(codes)} 个行业均未读到盘中主力净流入快照",
                **diagnostics}
    if len({r["ts_code"] for r in rows}) != len(rows):
        return {"placeholder": True, "reason": "板块代码重复，本轮不排名"}
    times = [_time(row.get("source_time")) for row in rows]
    timed = all(times)
    newest = max(times) if timed else _time(stamp)
    oldest = min(times) if timed else None
    if timed and oldest.date() != newest.date():
        return {"placeholder": True, "reason": "同一批板块跨交易日，已暂停本轮排名"}
    current = snapshot_is_fresh(oldest, newest, now, calendar)
    missing = len(codes) - len(rows)
    included = {r["ts_code"] for r in rows}
    missing_boards = []
    for code in codes:
        if code not in included:
            previous = received.get(code)
            reason = ("没有该代码的快照" if not previous else
                      "只有其他批次的快照" if previous["collected_at"] != stamp else "缺少有效主力净额")
            missing_boards.append({"code": code, "name": (names or {}).get(code) or (previous or {}).get("name") or code,
                                   "reason": reason})
    entries = [{"code": r["ts_code"], "name": r.get("name") or r["ts_code"], "net": _number(r["net_amount"]),
                "pct": _number(r.get("net_amount_rate")), "chg": _number(r.get("pct_change"))} for r in rows]
    return flow_block(entries, top=None if tdx else FLOW_TOTAL_TOP, source="通达信" if tdx else "东财",
                      asOf=newest.strftime("%Y-%m-%d %H:%M") if newest else None, timeIsCollection=not timed,
                      stale=not current, missing=missing, sourceStart=oldest.isoformat() if oldest else None,
                      sourceEnd=newest.isoformat() if timed else None, collectedAt=_local_stamp(stamp),
                      missingBoards=missing_boards, **diagnostics)


def snapshot_state(result, now, calendar):
    """Re-age even process-cached snapshots, including at Beijing midnight."""
    if (group := result.get("participation")) and group.get("items"):
        stamp = _time(group.get("sourceTime"))
        if not snapshot_is_fresh(stamp, stamp, now, calendar):
            result = {**result, "participation": {"reason": "行业成交快照已过期"}}
    if result.get("placeholder"):
        return result
    first, last = _time(result.get("sourceStart")), _time(result.get("sourceEnd"))
    valid = snapshot_is_fresh(first, last, now, calendar)
    minute = now.hour * 60 + now.minute
    state = ("archived" if not valid else "partial" if result["missing"] else "close" if minute >= 900
             else "lunch" if 690 <= minute < 780 else "live")
    return {**result, "state": state, "stale": not valid}


def live_participation(client, roster, now, calendar):
    """Only 2 public reads for all 31 Shenwan industries. No per-stock queries from the dashboard."""
    codes = {item.get("code") for item in roster if re.fullmatch(r"[0-9]{6}\.SI", item.get("code") or "")}
    if len(codes) != 31:
        return {"reason": "等待申万一级行业完整名单"}
    rows, codes = [], sorted(codes)
    try:
        for offset in range(0, len(codes), 20):
            body = client.realtime("rt_sw_participation", codes[offset:offset+20])
            rows.extend(body["rows"])
        if (len(rows) != 31 or {r["ts_code"] for r in rows} != set(codes)
                or len({(r["collected_at"], r["source_time"]) for r in rows}) != 1):
            return {"reason": "申万行业快照不完整，暂停排名"}
        stamp = _time(rows[0]["source_time"])
        if not snapshot_is_fresh(stamp, stamp, now, calendar):
            return {"reason": "行业成交快照已过期"}
        items = []
        for row in rows:
            share = _number(row.get("amount_share"))
            up, count = int(row["advancers"]), int(row["change_count"])
            if share is None or not 0 <= share <= 100 or not count or not 0 <= up <= count:
                return {"reason": "部分行业的成交或上涨家数无效"}
            items.append({"code": row["ts_code"], "name": row.get("name") or row["ts_code"],
                          "amountShare": round(share, 2), "up": up, "count": count})
    except (httpx.HTTPError, UpstreamError, KeyError, TypeError, ValueError, OverflowError):
        return {"reason": "申万盘中数据暂不可用，请核对授权和采集状态"}
    return {"items": sorted(items, key=lambda r: -r["amountShare"]),
            "asOf": stamp.strftime("%Y-%m-%d %H:%M"), "sourceTime": stamp.isoformat()}


def tdx_check(names, quotes, codes, unit=None):
    """Compare TDX daily rows only with their own dated industry roster. No implicit unit inference."""
    roster, daily = defaultdict(dict), defaultdict(dict)
    for day, row in names:
        if row.get("idx_type") == "行业板块":
            roster[day][row["ts_code"]] = row.get("name")
    for day, row in quotes:
        daily[day][row["ts_code"]] = row
    common = sorted(set(roster) & set(daily), reverse=True)
    if not common:
        return {"reason": "通达信行业名录和行情尚无共同交易日"}
    day = common[0]
    subset = set(codes or roster[day])
    matched = subset & set(roster[day]) & set(daily[day])
    rows = [daily[day][code] for code in sorted(matched)]
    valid = [r for r in rows if _number(r.get("bm_net")) is not None]
    result = {"asOf": day, "expected": len(subset), "valid": len(valid)}
    if len(valid) != len(subset) or not subset:
        return dict(result, reason="当日行业主力净额不完整")
    if not codes:
        return dict(result, reason="待核对同层行业代码范围")
    factor = {"yuan": 1, "wan": 10000}.get(unit)
    if not factor:
        return dict(result, reason="待核对主力净额单位")
    entries = []
    checked = 0
    for r in valid:
        code = r["ts_code"]
        net, pct, amount = _number(r["bm_net"]) * factor, _number(r.get("bm_ratio")), _number(r.get("amount"))
        if pct is not None and amount and amount > 0:
            # TDX amount is in 10k yuan. Compare against percentage points, allowing two-digit rounding.
            if abs(net / (amount * 10000) * 100 - pct) > 0.02:
                return dict(result, reason="主力占比与金额不符，暂停展示")
            checked += abs(pct) >= 0.05
        entries.append({"code": code, "name": roster[day][code] or code,
                        "chg": _number(r.get("pct_change")), "net": net, "pct": pct})
    if not checked:
        return dict(result, reason="缺少可核验金额单位的有效占比")
    return dict(result, board=flow_block(entries, source="通达信", asOf=day))


def _rounded(value, digits=2):
    return round(value, digits) if value is not None else None


def rotation_readings(rows, reason=None):
    """Evaluate a common L1 universe. Never promote a partial rerun to the full daily ranking."""
    days = defaultdict(dict)
    for day, row in rows:
        code = row.get("ind_code")
        if code and row.get("ind_name"):
            days[day][code] = row
    if not days:
        return {"reason": reason or "暂无行业轮动数据"}
    newest = max(days)
    complete = sorted(d for d, items in days.items() if len(items) == 31 and
                      all(_number(row.get("amount_share")) is not None for row in items.values()))
    if not complete:
        return {"reason": f"{newest} 仅有 {len(days[newest])} 个行业或缺少成交额，等待完整的 31 个行业"}
    last = complete[-1]
    start = months_before(last, 36)
    dates = [day for day in complete if day >= start]
    items = []
    for code, row in sorted(days[last].items()):
        def series(key, window):
            return [_number(days[d].get(code, {}).get(key)) for d in window]

        item = {"code": code, "name": row["ind_name"]}
        for field in ("n_traded", "n_members", "active_count", "eligible_count", "amount_share", "active_share",
                      "excess_share", "turnover_rate", "above_ma20", "breadth_count", "turnover_count",
                      "advancers", "change_count"):
            item[field] = _rounded(_number(row.get(field)))
        for field in ("amount_share", "turnover_rate"):
            values = series(field, dates)
            sample = [v for v in values if v is not None]
            item[field + "_pct"] = pct_rank(sample, values[-1]) if len(sample) >= 244 else None
            item[field + "_n"] = len(sample)
        item["heat"] = [_rounded(v) for v in series("excess_share", dates[-10:])]
        item["breadth"] = [_rounded(v) for v in series("above_ma20", dates[-10:])]
        items.append(item)
    market = next(iter(days[last].values()))

    def summary(key, digits=2):
        return _rounded(_number(market.get(key)), digits)
    return {"items": items, "asOf": last, "dates": dates[-10:], "start": dates[0],
            "hhi": summary("hhi", 4), "speed": summary("rotation_speed"), "coverage": summary("coverage_pct"),
            "notice": f"{newest} 行业数据未齐，沿用上次完整截面" if last != newest else None}


def tdx_unit():
    return os.environ.get("FINANCEDB_TDX_DAILY_NET_UNIT", "").strip()
