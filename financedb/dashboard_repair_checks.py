"""Read-only checks for the one-off dashboard repair, grouped by retryable step."""

from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import date
from math import isclose

from .computed import (DXY_LOOKBACK_DAYS, DXY_PAIRS, EW_SNAPSHOT_DAYS, _float, _industry_on,
                       _memberships, usd_index_rows)
from .dashboard_data import (GLOBAL_ASSET_CODES, GLOBAL_CODES, GOLD_CODE, INDEX_CODES, INDUSTRY_FIELDS,
                             REPO_CODE, USDCNH_CODE, months_before)
from .dashboard_repair import DAY, MONTHLY_FIELDS, VALUATION_START, plan
from .ingest import _check_cancelled
from .storage import normalize_date


EW_CODES = (INDEX_CODES["hs300"], INDEX_CODES["cyb"])
# Independent observations documented in the incident report. These dates remain verifiable
# even when the provider's calendar or the two curves are missing the same session.
INDEX_DAY = "2026-11-27"
CURVE_DAY = "2026-12-14"


def confirmed_release(month, as_of):
    # This campaign independently verified November's releases. Publication
    # does not imply that the upstream API already has a usable row.
    return month == "2026-11" and as_of >= date(2026, 12, 14)


def monthly_coverage(rows, field, first, last):
    """Separate missing records from published rows that have no usable value."""
    expected = set()
    month = last.replace(day=1).isoformat()
    while month >= first.replace(day=1).isoformat():
        expected.add(month[:7])
        month = months_before(month, 1)
    present, valid = set(), set()
    for row in rows:
        if row["_date"] and (month := row["_date"][:7]) in expected:
            present.add(month)
            if _float(row[field]) is not None:
                valid.add(month)
    return expected - present, present - valid


def _dates(days):
    dates = sorted(days)
    return f"共 {len(dates)} 天，最近为 {dates[-1]}" if len(dates) > 1 else dates[0]


def _positive(value):
    return (_float(value) or 0) > 0


def verify_dashboard_repair(store, *, start: date, end: date, cancelled) -> dict[str, list[str]]:
    """Only confirmed defects name retry steps. 'warnings' must not cause automatic replays."""
    issues = defaultdict(list)

    def read(dataset, fields, first, codes=None):
        _check_cancelled(cancelled)
        for i, row in enumerate(store.scan_rows(dataset, fields, start=first, end=end, codes=codes)):
            if i % 512 == 0:
                _check_cancelled(cancelled)
            if row["_date"]:
                yield row

    sessions = {}
    for exchange in ("SSE", "SZSE", "US"):
        _check_cancelled(cancelled)
        us = exchange == "US"
        table = "us_tradecal" if us else "trade_cal"
        calendar = store.calendar_sessions(start if us else VALUATION_START, end,
                                           exchange=None if us else exchange, dataset_id=table)
        sessions[exchange] = {day.isoformat() for day, opened in calendar.items() if opened}
        if not sessions[exchange]:
            issues[table].append(f"{exchange} 交易日历无有效开市日，无法逐日核对。")
        elif any(day.weekday() < 5 and day not in calendar
                 for day in (start + i * DAY for i in range((end - start).days + 1))):
            issues["warnings"].append(f"{exchange} 部分工作日缺少日历记录，无法判断当天是否开市。")

    scope = {step.dataset: step for step in plan(end)}
    _portfolio(read, sessions, start, end, issues)
    _curves(read, max(start, scope["yc_cb"].start), end, issues)
    _dollar_index(read, start, end, issues)
    _monthly(read, scope, end, issues)
    _other_daily(read, scope, issues)
    _daily_basic(store, sessions["SSE"], end, cancelled, issues)
    _index_pe(read, sessions, issues)
    _industry(read, sessions["SSE"], end, issues)
    _check_cancelled(cancelled)
    return dict(issues)


def _portfolio(read, sessions, start, end, issues):
    # A-share and US calendars do not determine whether the bond or FXCM published a bar.
    prices = {}
    for dataset, codes, field in (("index_daily", INDEX_CODES, "close"), ("index_global", GLOBAL_CODES, "close"),
                                  ("fx_daily", {"gold": GOLD_CODE}, "bid_close")):
        days = defaultdict(set)
        duplicates = set()
        for row in read(dataset, ("ts_code", field), start, tuple(codes.values())):
            if _positive(row[field]):
                dates = days[row["ts_code"]]
                if row["_date"] in dates:
                    duplicates.add(row["_date"])
                dates.add(row["_date"])
        if duplicates:
            issues["warnings"].append(f"{dataset} 同一代码有重复日期（{_dates(duplicates)}），已按日去重核对。")
        for asset, code in codes.items():
            prices[asset] = valid = days[code]
            if not valid:
                issues[dataset].append(f"{code} 在核对期内无有效收盘价。")
                continue
            if asset in ("gold", "bond"):
                continue
            exchange = "US" if asset in GLOBAL_CODES else "SZSE" if asset == "cyb" else "SSE"
            expected = {d for d in sessions[exchange] if d >= start.isoformat()}
            if exchange != "US" and start.isoformat() <= INDEX_DAY <= end.isoformat():
                expected.add(INDEX_DAY)
            missing = expected - valid
            if exchange == "US" and end.isoformat() in missing:
                missing.remove(end.isoformat())
                issues["warnings"].append(f"{code} 尚无 {end} 收盘价，请核对美股收盘及发布时间。")
            if missing:
                issues[dataset].append(f"{code} 开市日缺有效收盘价（{_dates(missing)}）。")

    stocks = set.intersection(*(days for asset, days in prices.items() if asset not in ("gold", "bond")))
    for asset, label in (("gold", "黄金 GMT 日期"), ("bond", "中证全债交易日")):
        absent = stocks - prices[asset]
        if absent and prices[asset]:
            fridays = sum(date.fromisoformat(day).weekday() == 4 for day in absent)
            issues["warnings"].append(f"五只股票指数均有收盘，{label}未对齐（{_dates(absent)}，含 {fridays} 个周五）。")
    common = stocks & prices["bond"] & prices["gold"]
    if all(prices.values()) and len(common) < 30:
        for step, assets in (("index_daily", INDEX_CODES), ("index_global", GLOBAL_CODES), ("fx_daily", ("gold",))):
            if len(set.intersection(*(prices[asset] for asset in assets))) < 30:
                issues[step].append(f"{step} 组合成分共同收盘不足 30 日。")
        if not any(issues.get(key) for key in ("index_daily", "index_global", "fx_daily")):
            for key in ("index_daily", "index_global", "fx_daily"):
                issues[key].append(f"{key} 需复核，七项资产仅有 {len(common)} 个共同收盘日。")


def _curves(read, first, end, issues):
    check_anchor = first.isoformat() <= CURVE_DAY <= end.isoformat()
    yields = defaultdict(set)
    for row in read("yc_cb", ("curve_type", "curve_term", "yield"), first, ("1001.CB",)):
        if str(row["curve_type"]) == "0" and _float(row["yield"]) is not None:
            yields[row["_date"]].add(_float(row["curve_term"]))
    credit = {r["_date"] for r in read("cn_credit_curve", ("term", "yield_pct"), first, ("mtn_aaa",))
              if _float(r["term"]) == 3 and _float(r["yield_pct"]) is not None}
    if not yields:
        issues["yc_cb"].append("核对期内没有有效国债到期收益率。")
    else:
        required = {max(yields)}
        if check_anchor:
            required.add(CURVE_DAY)
        for day in sorted(required):
            missing = {2, 3, 10} - yields.get(day, set())
            if missing:
                terms = "、".join(str(t) for t in sorted(missing))
                issues["yc_cb"].append(f"{day} 国债曲线缺 {terms} 年期收益率。")
    if not credit:
        issues["cn_credit_curve"].append("核对期内没有有效的 3 年期 AAA 中票收益率。")
    elif check_anchor and CURVE_DAY not in credit:
        issues["cn_credit_curve"].append(f"{CURVE_DAY} 缺 3 年期 AAA 中票收益率。")
    elif yields and max(credit) != max(yields):
        issues["warnings"].append(f"国债曲线到 {max(yields)}，3 年期 AAA 中票到 {max(credit)}，请核对发布时间。")


def dollar_differences(expected, observed):
    """Compare unrounded inputs at storage precision. A missing baseline is not a zero return."""
    for key in ("dxy", "dxy_pct_chg"):
        value = _float(observed.get(key))
        if expected[key] is not None and (value is None or not isclose(expected[key], value, abs_tol=1e-7)):
            yield key


def _dollar_index(read, first, end, issues):
    pairs = tuple(code for _, code, _ in DXY_PAIRS)
    closes = {code: {} for code in pairs}
    for row in read("fx_daily", ("ts_code", "bid_close"), first - DXY_LOOKBACK_DAYS * DAY, pairs):
        if _positive(row["bid_close"]):
            closes[row["ts_code"]][row["_date"]] = float(row["bid_close"])
    expected = usd_index_rows(closes, first=first.isoformat(), last=end.isoformat())
    if not expected:
        issues["fx_daily"].append("核对期内没有六个美元指数汇率同时有效的日期。")
        return
    latest = max(max(series) for series in closes.values())
    absent = [code for code, series in closes.items() if latest not in series]
    if absent:
        issues["warnings"].append(f"{latest} 美元指数缺同日买入收盘价（{'、'.join(absent)}）。")
    fields = ("dxy", "dxy_pct_chg")
    actual = {row["_date"]: row for row in read("usd_index_daily", fields, first)}
    bad = []
    for row in expected:
        day = normalize_date(row["trade_date"])
        observed = actual.pop(day, {})
        if any(dollar_differences(row, observed)):
            bad.append(day)
    if bad:
        issues["usd_index_daily"].append(f"美元指数或涨跌幅与六个汇率复算结果不符（{_dates(bad)}）。")
    if actual:
        issues["warnings"].append(f"已有美元指数记录，但六个汇率不齐（{_dates(actual)}），请核对来源。")


def _monthly(read, scope, end, issues):
    for dataset, (label, field) in MONTHLY_FIELDS.items():
        step = scope[dataset]
        last = step.end.isoformat()[:7]
        missing, invalid = monthly_coverage(read(dataset, (field,), step.start), field, step.start, step.end)
        if last in missing and not confirmed_release(last, end):
            missing.remove(last)
            issues["warnings"].append(f"{label} 尚无 {last} 数据，请核对发布时间。")
        if missing:
            issues[dataset].append(f"{label} 缺 {len(missing)} 个月的数据，最近缺少 {max(missing)}。")
        if invalid:
            issues[dataset].append(f"{label} 有 {len(invalid)} 个月的记录缺少有效值，最近为 {max(invalid)}。")


def _other_daily(read, scope, issues):
    for dataset, field, codes in (("fx_daily", "bid_close", (USDCNH_CODE,)),
                                  ("cn_repo_fixing", "rate_pct", (REPO_CODE,)),
                                  ("global_asset_daily", "close", tuple(GLOBAL_ASSET_CODES.values()))):
        code_field = "rate_code" if dataset == "cn_repo_fixing" else "ts_code"
        valid = {row[code_field] for row in read(dataset, (code_field, field), scope[dataset].start, codes)
                 if _float(row[field]) is not None and (dataset == "cn_repo_fixing" or _positive(row[field]))}
        if missing := set(codes) - valid:
            issues[dataset].append(f"{'、'.join(sorted(missing))} 在核对期内无有效读数。")
    flows = {row["_date"] for row in read("moneyflow_ind_dc", ("content_type", "net_amount"),
                                          scope["moneyflow_ind_dc"].start)
             if row["content_type"] == "行业" and _float(row["net_amount"]) is not None}
    if not flows:
        issues["moneyflow_ind_dc"].append("核对期内无行业资金净流入数据。")


def _daily_basic(store, days, end, cancelled, issues):
    # A completed-but-empty source partition must reopen daily_basic as well as its dependents.
    missing = set(days)
    for year in sorted({int(day[:4]) for day in days}):
        _check_cancelled(cancelled)
        counts = store.daily_row_counts("daily_basic", date(year, 1, 1), min(end, date(year, 12, 31)))
        missing.difference_update(day for day, count in counts.items() if count)
    if missing:
        issues["daily_basic"].append(f"开市日缺少全部个股的每日指标（{_dates(missing)}）。")


def _index_pe(read, sessions, issues):
    # Recheck the two index-specific histories, never the earlier table-level start date.
    weights = defaultdict(set)
    for row in read("index_weight", ("index_code", "con_code"), VALUATION_START - EW_SNAPSHOT_DAYS * DAY, EW_CODES):
        if row["con_code"]:
            weights[row["index_code"]].add(row["_date"])
    pe = defaultdict(dict)
    for row in read("index_ew_pe", ("ts_code", "member_date", "pe_ttm_ew"), VALUATION_START, EW_CODES):
        if _positive(row["pe_ttm_ew"]):
            pe[row["ts_code"]][row["_date"]] = normalize_date(row["member_date"])
    for code, exchange in zip(EW_CODES, ("SSE", "SZSE")):
        snapshots = sorted(weights[code])
        if not snapshots:
            issues["index_weight"].append(f"{code} 无可用成分快照。")
            continue
        unavailable, wrong = [], []
        for day in sessions[exchange] | pe[code].keys():
            i = bisect_right(snapshots, day)
            if not i or date.fromisoformat(day) - date.fromisoformat(snapshots[i - 1]) > EW_SNAPSHOT_DAYS * DAY:
                unavailable.append(day)
            elif pe[code].get(day) != snapshots[i - 1]:
                wrong.append(day)
        if unavailable and not pe[code] and not wrong:
            issues["index_weight"].append(f"{code} 全部开市日均无 62 天内的成分快照。")
        elif unavailable:
            issues["warnings"].append(f"{code} 当日及往前 62 天无成分快照（{_dates(unavailable)}）。")
        if wrong:
            issues["index_ew_pe"].append(f"{code} 等权 PE 缺失或成分日期不符（{_dates(wrong)}）。")


def _industry(read, open_days, end, issues):
    # Sweep only membership changes instead of materialising every stock on every trading day.
    changes = defaultdict(Counter)
    for spans in _memberships(read("index_member_all", ("ts_code", "l1_code", "l2_code", "l3_code", "out_date"),
                                   None)).values():
        boundaries = {first for first, _, _ in spans}
        boundaries.update((date.fromisoformat(last) + DAY).isoformat()
                          for _, last, _ in spans if last and last < end.isoformat())
        old = None
        for day in sorted(boundaries):
            levels = _industry_on(spans, day)
            current = levels["L1"][0] if levels else None
            if old:
                changes[old][day] -= 1
            if current:
                changes[current][day] += 1
            old = current
    if not changes:
        issues["index_member_all"].append("缺少申万一级行业在册记录。")
        return
    completed = defaultdict(dict)
    invalid = set()
    for row in read("industry_peer_valuation", INDUSTRY_FIELDS.split(","), VALUATION_START, tuple(changes)):
        if row["level"] != "L1":
            continue
        day = row["_date"]
        counts = [_float(row[k]) for k in ("n_constituents", "n_members", "pe_count",
                                           "pe_ttm_valid_count", "pb_valid_count")]
        n, matched, median_count, pe_count, pb_count = counts
        completed[row["ind_code"]][day] = n
        if (not all(v is not None and v >= 0 and v.is_integer() for v in counts)
                or not pe_count <= median_count <= matched <= n or pb_count > matched
                or (median_count and not _positive(row["pe_median"]))
                or (pe_count and not _positive(row["pe_ttm_aggregate"]))
                or (pb_count and not _positive(row["pb_aggregate"]))):
            invalid.add(day)
    dates = open_days | set().union(*(rows.keys() for rows in completed.values()))
    latest = max(dates, default=end.isoformat())
    active = 0
    for code, events in changes.items():
        size = 0
        for day in sorted(events.keys() | dates):
            size += events[day]
            if day == latest and size:
                active += 1
            if day in dates and size and completed[code].get(day) != size:
                invalid.add(day)
    if latest >= "2022-01-01" and active != 31:
        issues["index_member_all"].append(f"{latest} 在册申万一级行业有 {active} 个，预期 31 个。")
    if invalid:
        issues["industry_peer_valuation"].append(f"申万一级估值缺行、样本数异常或指标待重算（{_dates(invalid)}）。")
