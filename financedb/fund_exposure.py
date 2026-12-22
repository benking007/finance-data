"""Current, explicitly scoped classifications over full issuer stock reports."""

from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal

from .business_tables import business_tables
from .fund_metrics import STOCK, _batches, _day, _stamp, _today
from .ingest import SHANGHAI, Partition, SourceRows, _check_cancelled, _grid, _partition_id, snapshot_scope_for


def _verified_directory(store, name, today):
    p = business_tables[name].info["profile"]
    scope = snapshot_scope_for(p, today)
    ids = [_partition_id(p, Partition(params), scope) for params in _grid(p["request"])]
    receipts = store.completed_partition_receipts(name, ids, row_limit=p.get("row_limit"))
    return len(receipts) == len(ids) and any(state == "complete" for state, _ in receipts.values())


def _security_directory(store, today):
    symbols = defaultdict(set)
    if _verified_directory(store, "stock_basic", today):
        for row in store.scan_rows("stock_basic", ("ts_code", "symbol")):
            code = row["ts_code"]
            if STOCK.fullmatch(code) and row["symbol"] == code[:6]:
                symbols[code[:6]].add(code)
    return symbols


def _industries(store, today, cancelled):
    current = defaultdict(set)
    fields = ("ts_code", "l1_code", "l1_name", "out_date", "is_new")
    name = "index_member_all"
    profile = business_tables[name].info["profile"]
    scope = snapshot_scope_for(profile, today)
    for batch in _batches(store.instrument_codes(name), cancelled):
        ids = {_partition_id(profile, Partition({"ts_code": code, "is_new": "Y"}), scope): code for code in batch}
        receipts = store.completed_partition_receipts(name, list(ids), row_limit=profile.get("row_limit"))
        codes = [ids[key] for key, (status, _) in receipts.items() if status == "complete"]
        for row in store.scan_rows(name, fields, codes=codes):
            first = _day(row["_date"])
            last = _day(row["out_date"])
            if (row["is_new"] == "Y" and row["l1_code"] and row["l1_name"] and first and first <= today
                    and (not row["out_date"] or last and today <= last)):
                current[row["ts_code"]].add((row["l1_code"], row["l1_name"]))
    return {stock: groups for stock, groups in current.items() if len(groups) == 1}


def _current_members(store, dataset, codes, today):
    observations = store.current_membership_observations(dataset, codes)
    return {code for code, stamp in observations.items()
            if datetime.fromisoformat(stamp).astimezone(SHANGHAI).date() == today}


def _themes(store, today, cancelled):
    if not _verified_directory(store, "ths_index", today):
        return {}
    themes = {}
    for row in store.scan_rows("ths_index", ("ts_code", "name", "type", "count")):
        if row["type"] != "N":
            continue
        code = row["ts_code"]
        if code in themes or not code or not row["name"] or row["count"] is None:
            return {}
        themes[code] = row["name"], row["count"]
    mapped = defaultdict(set)
    for batch in _batches(themes, cancelled):
        if _current_members(store, "ths_member", batch, today) != set(batch):
            return {}
        members = defaultdict(set)
        for row in store.scan_rows("ths_member", ("ts_code", "con_code"), codes=batch):
            members[row["ts_code"]].add(row["con_code"])
        for code in batch:
            name, count = themes[code]
            if len(members[code]) != count:
                return {}
            for stock in members[code]:
                mapped[stock].add((code, name))
    return mapped


def _classify(base, rows, directory, mapping):
    """An unverified latest version replaces prior weights with a reason only."""
    from .computed import _decimal, _decimal_text

    def missing(reason):
        return [dict(base, status=reason, class_code=None)]

    if not rows:
        return missing("missing_detail")
    hashes = {row["pdf_sha256"] for row in rows}
    if len(hashes) != 1 or not all(hashes):
        return missing("mixed_pdf")
    base["pdf_sha256"] = next(iter(hashes))
    total = _decimal(rows[0]["stock_total"])
    gross = _decimal(rows[0]["gross_assets"])
    sw = base["taxonomy"] == "SW1"
    if sw and (not gross or gross <= 0 or not total or total > gross):
        return missing("missing_gross_assets")
    seen = set()
    value_sum = ratio_sum = Decimal(0)
    weights = defaultdict(Decimal)
    for row in rows:
        raw = row["stock_code"]
        key = row["strategy"], raw
        value, ratio = _decimal(row["market_value"]), _decimal(row["nav_ratio"])
        if (not row["is_complete"] or row["end_date"] != base["end_date"] or row["ann_date"] != base["ann_date"]
                or key in seen or row["value_unit"] != "人民币元" or value is None or value < 0
                or ratio is None or ratio < 0 or total != _decimal(row["stock_total"])
                or gross != _decimal(row["gross_assets"])):
            return missing("incomplete_detail")
        seen.add(key)
        value_sum += value
        ratio_sum += ratio
        if row["market"]:
            symbol = f"{raw}.{row['market']}"
            if not STOCK.fullmatch(symbol) or row["market_evidence"] != symbol:
                return missing("ambiguous_stock")
        else:
            candidates = directory.get(raw, set())
            if len(candidates) != 1:
                return missing("ambiguous_stock")
            symbol, = candidates
        if not mapping.get(symbol):
            # Missing membership is not proof of a zero allocation.
            return missing("missing_classification")
        for group in mapping[symbol]:
            weights[group] += value if sw else ratio
    if not total or value_sum != total or ratio_sum > Decimal("100.2"):
        return missing("incomplete_detail")
    return [dict(base, status="matched", class_code=code, class_name=name,
                 weight_pct=_decimal_text(round(weight / gross * 100 if sw else weight, 10)))
            for (code, name), weight in sorted(weights.items())]


_REASONS = {
    "ambiguous_version": "公告版本不明确", "missing_detail": "缺同版全持股明细",
    "mixed_pdf": "PDF 版本不一致或缺失", "missing_gross_assets": "总资产或股票总额未核实",
    "incomplete_detail": "明细不完整", "ambiguous_stock": "股票身份不明确",
    "missing_classification": "缺分类映射",
}


def _coverage(rows, *, em_codes=None, etfs_verified=True):
    """一个完整份额代码可匹配多个分类。未匹配时正向表只保留该代码在该体系下的一条原因行。"""
    matched = defaultdict(set)
    counts = Counter()
    reasons = defaultdict(Counter)
    for row in rows:
        kind, status = row["taxonomy"], row["status"]
        if status == "matched":
            matched[kind].add(row["ts_code"])
            counts[kind] += 1
        else:
            reasons[kind][status] += 1

    notes = []
    for kind in ("SW1", "THS_N"):
        if not counts[kind] and not reasons[kind]:
            if em_codes is not None:
                notes.append(f"{kind} 无当日正向暴露记录")
            elif kind == "SW1":
                notes.append("SW1 无符合条件的 ETF 年报" if etfs_verified else "SW1 当日 ETF 名录未核验")
            continue
        message = f"{kind} 匹配 {len(matched[kind])} 个代码（{counts[kind]} 行），未匹配 {reasons[kind].total()} 个"
        if reasons[kind]:
            detail = "、".join(f"{_REASONS.get(reason, reason)} {count}" for reason, count in reasons[kind].most_common())
            message += f"（{detail}）"
        notes.append(message)
    if em_codes is not None:
        notes.append(f"EM 库内样本 {len(em_codes)} 个代码，当日匹配 {len(matched['EM'])} 个（{counts['EM']} 行），"
                     f"当日未匹配 {len(em_codes - matched['EM'])} 个")
    return SourceRows(rows, warnings=notes)


def exposure_rows(store, profile, params, cancelled):
    today = _today(profile)
    etfs_verified = _verified_directory(store, "etf_basic", today)
    etfs = set(store.instrument_codes("etf_basic")) if etfs_verified else set()
    latest = {}
    fields = ("ts_code", "ann_id", "ann_date", "end_date", "report_type")
    for batch in _batches(store.instrument_codes("fund_report_index"), cancelled):
        for row in store.scan_rows("fund_report_index", fields, codes=batch, end=today):
            code = row["ts_code"]
            if row["report_type"] not in ("FY", "H1"):
                continue
            for kind in ("THS_N", "SW1"):
                if kind == "SW1" and (code not in etfs or row["report_type"] != "FY"):
                    continue
                order = _day(row["end_date"]), _day(row["ann_date"])
                key = code, kind
                if key not in latest or latest[key][0] < order:
                    latest[key] = order, row
                elif latest[key][0] == order:
                    latest[key] = order, None
    if not latest:
        return SourceRows(warnings=["fund_report_index 未见截至观察日已公告的年报或中报，无法计算分类暴露"])
    directory = _security_directory(store, today)
    industry = _industries(store, today, cancelled) if etfs else {}
    themes = _themes(store, today, cancelled)
    result = []
    detail_fields = (*fields, "market", "market_evidence", "stock_code", "strategy", "market_value", "nav_ratio",
                     "gross_assets", "stock_total", "value_unit", "is_complete", "pdf_sha256")
    for batch in _batches({code for code, _ in latest}, cancelled):
        selected = {(code, kind): latest[code, kind][1] for code in batch for kind in ("THS_N", "SW1")
                    if (code, kind) in latest}
        ids = {(code, row["ann_id"]) for (code, _), row in selected.items() if row}
        details = defaultdict(list)
        stale = set()
        for row in store.scan_rows("fund_report_stock", detail_fields, codes=batch, end=today):
            key = row["ts_code"], row["ann_id"]
            if key in ids:
                details[key].append(row)
            for kind in (("SW1", "THS_N") if row["report_type"] == "FY" else ("THS_N",)):
                subject = row["ts_code"], kind
                index = selected.get(subject)
                if index and row["ann_id"] != index["ann_id"] and (
                        _day(row["end_date"]), _day(row["ann_date"])) >= latest[subject][0]:
                    stale.add(subject)
        for (code, kind), row in selected.items():
            base = dict(ts_code=code, taxonomy=kind, observed_date=_stamp(today))
            if row is None or (code, kind) in stale:
                result.append(dict(base, class_code=None, status="ambiguous_version"))
                continue
            base.update(ann_id=row["ann_id"], ann_date=row["ann_date"], end_date=row["end_date"])
            result.extend(_classify(base, details[code, row["ann_id"]], directory,
                                    industry if kind == "SW1" else themes))
    return _coverage(result, etfs_verified=etfs_verified)


def reverse_rows(store, profile, params, cancelled):
    """Keep today's classification reasons separate from the observed EM sample."""
    today = _today(profile)
    result = []
    for row in store.scan_rows("fund_exposure", profile["fields"], start=today, end=today):
        _check_cancelled(cancelled)
        row.pop("_date")
        result.append(row)
    em_codes = set(store.instrument_codes("fund_industry_allocation"))
    for batch in _batches(em_codes, cancelled):
        current = _current_members(store, "fund_industry_allocation", batch, today)
        fields = ("ts_code", "end_date", "con_code", "industry_name", "nav_ratio_pct")
        for row in store.scan_rows("fund_industry_allocation", fields, codes=current):
            result.append(dict(ts_code=row["ts_code"], class_code=row["con_code"], class_name=row["industry_name"],
                               status="matched", taxonomy="EM", weight_pct=row["nav_ratio_pct"],
                               end_date=row["end_date"], observed_date=_stamp(today)))
    return _coverage(result, em_codes=em_codes)
