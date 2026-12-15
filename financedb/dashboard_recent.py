"""Read-only dashboard inspection. Only emit dates with a defensible fetch or recalculation."""

from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import date, timedelta

from .catalog import load_profiles
from .computed import (DXY_LOOKBACK_DAYS, DXY_PAIRS, EW_CODE_BATCH, EW_SNAPSHOT_DAYS, _float, _industry_on,
                       _memberships)
from .dashboard_data import (GLOBAL_ASSET_CODES, GLOBAL_CODES, GOLD_CODE, INDEX_CODES, INDUSTRY_FIELDS,
                             REPO_CODE, USDCNH_CODE, months_before)
from .dashboard_repair import MONTHLY_FIELDS
from .dashboard_repair_checks import CURVE_DAY, EW_CODES, confirmed_release, monthly_coverage
from .ingest import _check_cancelled
from .storage import normalize_date


DAY = timedelta(days=1)
FX_PAIRS = tuple(code for _, code, _ in DXY_PAIRS)


def _positive(value):
    return (_float(value) or 0) > 0


class _Inspection:
    def __init__(self, store, start, end, cancelled):
        self.store = store
        self.start = start
        self.end = end
        self.cancelled = cancelled
        self.days = [start + i * DAY for i in range((end - start).days + 1)]
        self.sessions = {}
        self.gaps = defaultdict(list)
        self.notes = defaultdict(set)

    def read(self, dataset, fields, codes=None, *, since=None):
        _check_cancelled(self.cancelled)
        first = None if dataset == "index_member_all" else since or self.start
        rows = self.store.scan_rows(dataset, fields, start=first, end=self.end, codes=codes)
        for i, row in enumerate(rows):
            if i % 512 == 0:
                _check_cancelled(self.cancelled)
            if row["_date"]:
                yield row

    def gap(self, dataset, day, reason, code=""):
        reasons = self.gaps[dataset, day, code]
        if reason not in reasons:
            reasons.append(reason)

    def warn(self, message, *days):
        self.notes[message].update(days)

    def results(self):
        profiles = load_profiles()
        gaps = [{"dataset_id": dataset, "title": profiles[dataset]["title"], "date": day,
                 "code": code, "reason": "，".join(reasons)}
                for (dataset, day, code), reasons in self.gaps.items()]
        warnings = []
        for message, days in self.notes.items():
            dates = "、".join(sorted(days, reverse=True)[:3])
            suffix = f"等 {len(days)} 天" if len(days) > 3 else ""
            warnings.append(f"{message}（{dates}{suffix}）" if days else message)
        return sorted(gaps, key=lambda gap: gap["date"], reverse=True), warnings

    def calendars(self):
        for exchange in ("SSE", "SZSE", "US"):
            _check_cancelled(self.cancelled)
            us = exchange == "US"
            key = "us_tradecal" if us else "trade_cal"
            records = self.store.calendar_sessions(self.start, self.end, exchange=None if us else exchange,
                                                   dataset_id=key)
            self.sessions[exchange] = {d.isoformat() for d, opened in records.items() if opened}
            for day in self.days:
                if day.weekday() < 5 and day not in records:
                    self.gap(key, day.isoformat(), f"{exchange} 缺开休市标记")

    def indices(self):
        stocks = []
        bond_days = set()
        for key, codes in (("index_daily", INDEX_CODES), ("index_global", GLOBAL_CODES)):
            prices = defaultdict(dict)
            for row in self.read(key, ("ts_code", "close"), tuple(codes.values())):
                prices[row["ts_code"]][row["_date"]] = _positive(row["close"])
            for asset, code in codes.items():
                valid = {d for d, ok in prices[code].items() if ok}
                if asset == "bond":
                    for day in sorted(prices[code].keys() - valid):
                        self.gap(key, day, "中证全债收盘价无效", code)
                    bond_days = valid
                    continue
                exchange = "US" if asset in GLOBAL_CODES else "SZSE" if asset == "cyb" else "SSE"
                stocks.append(valid & self.sessions[exchange])
                for day in sorted(self.sessions[exchange] - valid):
                    if exchange == "US" and day == self.end.isoformat() and day not in prices[code]:
                        self.warn(f"{code} 尚无收盘价，请核对美股收盘和发布时间", day)
                    else:
                        self.gap(key, day, "开市日缺有效收盘价", code)
        self.stock_days = set.intersection(*stocks)
        unconfirmed = self.stock_days - bond_days
        if unconfirmed:
            self.warn("五只股票指数均有收盘，中证全债未对齐，请核对债券交易日", *unconfirmed)

    def fx(self):
        rates = {code: set() for code in (*FX_PAIRS, GOLD_CODE, USDCNH_CODE)}
        lower = self.start.isoformat()
        for row in self.read("fx_daily", ("ts_code", "bid_close"), tuple(rates),
                             since=self.start - DXY_LOOKBACK_DAYS * DAY):
            code, day = row["ts_code"], row["_date"]
            if _positive(row["bid_close"]):
                rates[code].add(day)
            elif day >= lower:
                self.gap("fx_daily", day, "买入收盘价无效", code)
        for day in sorted(self.stock_days - rates[GOLD_CODE]):
            label = "周五" if date.fromisoformat(day).weekday() == 4 else ""
            self.warn(f"五只股票指数均有收盘，黄金{label}缺同日报价，请核对 GMT 日期", day)

        # No exchange calendar is imposed on FXCM. A single absent leg among five
        # reported legs is eligible for a targeted re-fetch, never a synthetic quote.
        days = set().union(*(rates[c] for c in FX_PAIRS))
        for day in sorted(d for d in days if d >= lower):
            missing = [c for c in FX_PAIRS if day not in rates[c]]
            if len(missing) == 1:
                self.gap("fx_daily", day, "美元指数其余五对汇率已到", missing[0])
            elif missing:
                self.warn("美元指数缺多对汇率，请核对同日 FXCM 报价", day)
            if day not in rates[USDCNH_CODE]:
                self.warn("离岸人民币缺同日 FXCM 报价，请核对发布时间", day)
        for code in rates:
            if not any(day >= lower for day in rates[code]):
                self.warn(f"{code} 在检测范围内无有效买入收盘价")
        complete = set.intersection(*(rates[c] for c in FX_PAIRS))
        previous = max((day for day in complete if day < lower), default=None)
        actual = {r["_date"]: r for r in self.read("usd_index_daily", ("dxy", "dxy_pct_chg"))}
        for day in sorted(d for d in complete if d >= lower):
            observed = actual.pop(day, {})
            if not _positive(observed.get("dxy")):
                self.gap("usd_index_daily", day, "六对汇率齐全，缺美元指数")
            elif (previous and date.fromisoformat(day) - date.fromisoformat(previous) <= DXY_LOOKBACK_DAYS * DAY
                  and _float(observed.get("dxy_pct_chg")) is None):
                self.gap("usd_index_daily", day, "已有前一完整日，缺美元指数涨跌幅")
            previous = day
        if actual:
            self.warn("已有美元指数，但六对汇率不齐，请核对来源", *actual)

    def curves(self):
        treasury = defaultdict(set)
        for row in self.read("yc_cb", ("curve_type", "curve_term", "yield"), ("1001.CB",)):
            if str(row["curve_type"]) == "0":
                day = row["_date"]
                terms = treasury[day]
                if _float(row["yield"]) is not None:
                    terms.add(_float(row["curve_term"]))
        credit, valid = set(), set()
        for row in self.read("cn_credit_curve", ("term", "yield_pct"), ("mtn_aaa",)):
            credit.add(row["_date"])
            if _float(row["term"]) == 3 and _float(row["yield_pct"]) is not None:
                valid.add(row["_date"])
        # The incident independently confirmed both publications on this date.
        if self.start.isoformat() <= CURVE_DAY <= self.end.isoformat():
            treasury.setdefault(CURVE_DAY, set())
            credit.add(CURVE_DAY)
        for day, terms in treasury.items():
            if missing := {2, 3, 10} - terms:
                self.gap("yc_cb", day, f"国债曲线缺{'、'.join(map(str, sorted(missing)))}年期收益率")
        for day in sorted(credit - valid):
            self.gap("cn_credit_curve", day, "缺 3 年期 AAA 中票收益率")
        if unmatched := treasury.keys() ^ credit:
            self.warn("国债与 AAA 中票曲线日期不一致，请核对发布情况", *unmatched)
        elif not treasury:
            self.warn("检测范围内无国债及 AAA 中票曲线，缺少可核对的发布日")

        # The source can legitimately leave a fixing blank even when other terms exist.
        reported, fdr = set(), set()
        for row in self.read("cn_repo_fixing", ("rate_code", "rate_pct")):
            reported.add(row["_date"])
            if row["rate_code"] == REPO_CODE:
                fdr.add(row["_date"])
                if _float(row["rate_pct"]) is None:
                    self.gap("cn_repo_fixing", row["_date"], "FDR007 定盘利率无效")
        if reported - fdr:
            self.warn("同日有其他回购定盘值，请核对 FDR007 是否发布", *(reported - fdr))
        elif not reported:
            self.warn("检测范围内无回购定盘记录")

    def market(self):
        prices = defaultdict(dict)
        for row in self.read("global_asset_daily", ("ts_code", "close"), tuple(GLOBAL_ASSET_CODES.values())):
            prices[row["ts_code"]][row["_date"]] = _positive(row["close"])
        for d in self.days:
            day = d.isoformat()
            if not prices["BTCUSD"].get(day):
                self.gap("global_asset_daily", day, "缺比特币美元指数日线")
            if prices["OIL"].get(day) is False:
                self.gap("global_asset_daily", day, "布伦特原油收盘价无效")
            elif d.weekday() < 5 and day not in prices["OIL"]:
                self.warn("布伦特原油无日线，请核对 ICE 交易日及发布时间", day)

        counts = self.store.daily_row_counts("daily_basic", self.start, self.end)
        self.basic_days = {d for d, n in counts.items() if n > 0}
        reported, flows = set(), set()
        for row in self.read("moneyflow_ind_dc", ("content_type", "net_amount")):
            reported.add(row["_date"])
            if row["content_type"] == "行业" and _float(row["net_amount"]) is not None:
                flows.add(row["_date"])
        for day in sorted(self.sessions["SSE"]):
            if day not in self.basic_days:
                self.gap("daily_basic", day, "开市日缺全部个股每日指标")
            if day not in flows:
                if day == self.end.isoformat() and day not in reported:
                    self.warn("最新开市日未见行业资金流，请核对发布时间", day)
                else:
                    self.gap("moneyflow_ind_dc", day, "开市日缺行业资金流")

    def index_pe(self):
        weights = defaultdict(lambda: defaultdict(set))
        for row in self.read("index_weight", ("index_code", "con_code"), EW_CODES,
                             since=self.start - EW_SNAPSHOT_DAYS * DAY):
            if row["con_code"]:
                weights[row["index_code"]][row["_date"]].add(row["con_code"])
        pe = defaultdict(dict)
        for row in self.read("index_ew_pe", ("ts_code", "member_date", "pe_ttm_ew"), EW_CODES):
            if _positive(row["pe_ttm_ew"]):
                pe[row["ts_code"]][row["_date"]] = normalize_date(row["member_date"])
        candidates = {}
        for code, exchange in zip(EW_CODES, ("SSE", "SZSE")):
            snapshots = sorted(weights[code])
            for day in sorted(self.sessions[exchange] & self.basic_days):
                i = bisect_right(snapshots, day)
                if not i or date.fromisoformat(day) - date.fromisoformat(snapshots[i - 1]) > EW_SNAPSHOT_DAYS * DAY:
                    self.warn(f"{code} 缺 62 天内的有效成分快照，暂不能重算", day)
                elif pe[code].get(day) != snapshots[i - 1]:
                    candidates[code, day] = weights[code][snapshots[i - 1]]
        # An existing snapshot is not enough: the calculation also needs at least one
        # constituent with positive rolling earnings on the valuation day.
        codes = sorted(set().union(*candidates.values()))
        positive = defaultdict(set)
        for i in range(0, len(codes), EW_CODE_BATCH):
            for row in self.read("daily_basic", ("ts_code", "pe_ttm"), codes[i:i + EW_CODE_BATCH]):
                if _positive(row["pe_ttm"]):
                    positive[row["_date"]].add(row["ts_code"])
        for (code, day), members in candidates.items():
            if members.isdisjoint(positive[day]):
                self.warn(f"{code} 没有可用的正 PE 成分股，暂不能重算", day)
            else:
                self.gap("index_ew_pe", day, f"{code} 等权 PE 缺失或成分日期不符")

    def industries(self):
        days = sorted(self.sessions["SSE"] & self.basic_days)
        if not days:
            return
        members = _memberships(self.read("index_member_all", ("ts_code", "l1_code", "l2_code", "l3_code", "out_date")))
        if not members:
            self.warn("缺少申万行业成分，暂不能核对行业估值")
            return
        actual = defaultdict(dict)
        for row in self.read("industry_peer_valuation", INDUSTRY_FIELDS.split(",")):
            if row["level"] == "L1":
                actual[row["_date"]][row["ind_code"]] = row
        for day in days:
            _check_cancelled(self.cancelled)
            roster = Counter(levels["L1"][0] for spans in members.values()
                             if (levels := _industry_on(spans, day)) and levels["L1"][0])
            if len(roster) != 31:
                self.warn(f"当日在册申万一级行业有 {len(roster)} 个，请核对成分覆盖", day)
            missing = sum(not _industry_valid(actual[day].get(code), n) for code, n in roster.items())
            if missing:
                self.gap("industry_peer_valuation", day, f"{missing} 个申万一级行业缺估值或样本统计不完整")

    def monthly(self):
        # The caller supplies yesterday. On the first of a month yesterday is the last day
        # of the previous month, but many releases for that month are not available yet.
        current = (self.end + DAY).replace(day=1).isoformat()
        periods = [months_before(current, i)[:7] for i in range(1, 7)]
        first = date.fromisoformat(periods[-1] + "-01")
        last = date.fromisoformat(periods[0] + "-01")
        for key, (label, field) in MONTHLY_FIELDS.items():
            missing, invalid = monthly_coverage(self.read(key, (field,), since=first), field, first, last)
            for month in periods:
                if month in invalid:
                    self.gap(key, month, f"{label} 已有记录但指标无效")
                if month not in missing:
                    continue
                if month == periods[0] and not confirmed_release(month, self.end):
                    self.warn(f"{month} {label} 暂无数据，请核对发布时间")
                else:
                    self.gap(key, month, f"缺 {label}")


def _industry_valid(row, size):
    if not row or _float(row["n_constituents"]) != size:
        return False
    matched = _float(row["n_members"])
    if matched is None or not matched.is_integer() or not 0 <= matched <= size:
        return False
    for count, value in (("pe_ttm_valid_count", "pe_ttm_aggregate"), ("pe_count", "pe_median"),
                         ("pb_valid_count", "pb_aggregate")):
        n = _float(row[count])
        if n is None or not n.is_integer() or not 0 <= n <= matched or (n and not _positive(row[value])):
            return False
    return _float(row["pe_ttm_valid_count"]) <= _float(row["pe_count"])


_STEPS = (("交易日历", _Inspection.calendars), ("组合指数日线", _Inspection.indices),
          ("黄金、外汇和美元指数", _Inspection.fx), ("收益率曲线和回购定盘", _Inspection.curves),
          ("原油、比特币、每日指标和行业资金流", _Inspection.market), ("指数等权 PE", _Inspection.index_pe),
          ("申万行业估值", _Inspection.industries), ("月度宏观数据", _Inspection.monthly))
RECENT_CHECKS = len(_STEPS)


def inspect_recent(store, *, start: date, end: date, cancelled, progress) -> tuple[list[dict], list[str]]:
    """Detect closed-period omissions without querying external providers or changing business data."""
    if start > end:
        raise ValueError("检测开始日期不能晚于结束日期")
    scan = _Inspection(store, start, end, cancelled)
    for i, (label, check) in enumerate(_STEPS):
        _check_cancelled(cancelled)
        progress(i, RECENT_CHECKS, label)
        check(scan)
    _check_cancelled(cancelled)
    result = scan.results()
    progress(RECENT_CHECKS, RECENT_CHECKS, "检测完成")
    return result
