"""Repeatable checks and operator-authorized repair of the most recent report only."""
from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta
from uuid import uuid4

from .catalog import needs_tushare
from .computed import DXY_PAIRS
from .coverage import CODE_COMPLETE_TABLES, STAGGERED_TABLES, CoverageWindow, staggered
from .dashboard_data import GLOBAL_CODES, INDEX_CODES
from .dashboard_repair import FX_CODES, MONTHLY_FIELDS, Step, notify_dashboard, prepare_step
from .freshness import MARKET_DAILY_TABLES, _business_date, _calendar_for
from .ingest import CollectionRangeError, _check_cancelled, incremental_date_range, profile_for_mode

LANE = "dashboard_check"
FIX = "dashboard_fix"
OPERATION = "latest_dashboard_check"
BY_CODE = {"index_daily": tuple(INDEX_CODES.values()), "index_global": tuple(GLOBAL_CODES.values()),
           "fx_daily": FX_CODES}
ORDER = ("trade_cal", "us_tradecal", "index_daily", "index_global", "fx_daily", "yc_cb", "cn_credit_curve",
         *MONTHLY_FIELDS, "cn_repo_fixing", "nyfed_reference_rate", "global_asset_daily", "moneyflow_ind_dc",
         "daily_basic", "usd_index_daily", "index_ew_pe", "industry_peer_valuation")
DXY_CODES = {code for _, code, _ in DXY_PAIRS}


def initial(fix=False):
    return {"mode": "fix" if fix else "check", "check_id": None, "can_fix": False, "total": 0,
            "completed": 0, "current": "等待任务开始", "progress": 0, "gaps": [], "issues": [], "manual": [],
            "freshness": None}


def view(job):
    if not job:
        return dict(initial(), id=None, status="idle", message="", started_at=None, finished_at=None)
    state = {key: job.get(key) for key in ("id", "status", "started_at", "finished_at", "message", "start", "end")}
    state.update(job["recent"])
    # Reports saved before this upgrade may include disclosure observations
    # among the approved targets. Never turn them into automatic repairs.
    gaps, notes = _split_findings(state.get("gaps", []))
    if notes:
        state.update(gaps=gaps, issues=list(state.get("issues", [])) + notes,
                     can_fix=bool(gaps) and state.get("can_fix", False),
                     message=f"可修复缺口 {len(gaps)} 处。其余项目请查看核对提示。")
    if state["status"] == "starting":
        state["status"] = "queued"
    if state["status"] not in ("complete", "partial"):
        state["can_fix"] = False
    return state


def targets(gaps):
    names = {gap["dataset_id"] for gap in gaps if not _advisory(gap)}
    if "daily_basic" in names:
        names.update(("industry_peer_valuation", "index_ew_pe"))
    if any(item["dataset_id"] == "fx_daily" and item["code"] in DXY_CODES for item in gaps):
        names.add("usd_index_daily")
    return [key for key in ORDER if key in names] + sorted(names - set(ORDER))


def _advisory(gap):
    return gap.get("advisory") or staggered(gap.get("dataset_id"))


def _split_findings(findings):
    gaps, notes = [], []
    for item in findings:
        if _advisory(item):
            label = "陆续披露" if staggered(item["dataset_id"]) else "范围待核实"
            notes.append(f"{item.get('title') or item['dataset_id']} · {item['date']} · {label}。{item['reason']}")
        else:
            gaps.append(item)
    return gaps, notes


def other_daily_gaps(store, profiles, start, end, now, cancelled, progress=None):
    """Use the existing market calendars for initialized daily tables outside the dashboard."""
    sessions = {}
    gaps = []
    daily_keys = sorted((MARKET_DAILY_TABLES & profiles.keys()) - set(ORDER))
    code_count = len((CODE_COMPLETE_TABLES.keys() | STAGGERED_TABLES.keys()) & profiles.keys())
    for index, key in enumerate(daily_keys):
        _check_cancelled(cancelled)
        if progress:
            progress(key, index, len(daily_keys) + code_count)
        profile = profile_for_mode(profiles[key], "incremental")
        try:
            _, cutoff = incremental_date_range(profile, now)
        except CollectionRangeError:
            continue
        first, last = max(start, _business_date(profile.get("history_start")) or start), min(end, cutoff)
        if first > last:
            continue
        calendar, exchange = _calendar_for(key, profile["request"])
        cache_key = (calendar, exchange)
        if cache_key not in sessions:
            sessions[cache_key] = store.calendar_sessions(start, end, exchange=exchange, dataset_id=calendar)
        days = {day for day, opened in sessions[cache_key].items() if opened and first <= day <= last}
        if not days:
            continue
        counts = store.daily_row_counts(key, first, last)
        for day in sorted(days, reverse=True):
            if not counts.get(day.isoformat()):
                gaps.append({"dataset_id": key, "title": profile["title"], "date": day.isoformat(),
                             "code": "", "reason": "交易日历确认开市，整日没有记录"})
    def code_progress(key, index, total):
        if progress:
            progress(key, len(daily_keys) + index, len(daily_keys) + total)

    gaps.extend(code_coverage_gaps(store, profiles, start, end, now, cancelled, progress=code_progress))
    return gaps


def code_coverage_gaps(store, profiles, start, end, now, cancelled, progress=None):
    """Missing codes on daily bars, and incomplete coverage on staggered tables."""
    gaps = []
    keys = sorted((set(CODE_COMPLETE_TABLES) | set(STAGGERED_TABLES)) & profiles.keys())
    sessions = {}
    for index, key in enumerate(keys):
        _check_cancelled(cancelled)
        if progress:
            progress(key, index, len(keys))
        profile = profiles[key]
        first = max(start, _business_date(profile.get("history_start")) or start)
        last = end
        if not staggered(key):
            try:
                _, cutoff = incremental_date_range(profile, now)
            except CollectionRangeError:
                continue
            last = min(end, cutoff)
            if not sessions:
                sessions = store.calendar_sessions(start, end, exchange="SSE", dataset_id="trade_cal")
        if first > last:
            continue
        window = CoverageWindow(store, key, first, last, cancelled)
        for day in sorted(window.days, reverse=True):
            _check_cancelled(cancelled)
            if not first <= day <= last or (not staggered(key) and sessions.get(day) is False):
                continue
            snapshot = window.snapshot(day)
            if snapshot["missing"]:
                sample = "、".join(snapshot["missing_codes"][:5])
                ratio = f"{snapshot['coverage_ratio']:.2%}"
                if ratio == "100.00%":
                    ratio = "不足 100%"
                reason = (f"覆盖 {snapshot['covered']}/{snapshot['expected']}"
                          f"（{ratio}），未见 {snapshot['missing']} 只"
                          + (f"：{sample}" if sample else ""))
                advisory = staggered(key) or not window.roster or not sessions.get(day)
                gaps.append({"dataset_id": key, "title": profile.get("title") or key,
                             "date": day.isoformat(), "code": "", "reason": reason, "advisory": advisory})
    return gaps


def _identity(gap):
    return gap["dataset_id"], gap["date"], gap["code"]


def _steps(store, gaps, end):
    """Don't widen disjoint days into a single range. Only include dependent calculations."""
    grouped = defaultdict(set)
    fx_days = set()
    for gap in gaps:
        if _advisory(gap):
            continue
        key, stamp, code = _identity(gap)
        if key not in ORDER and key not in MARKET_DAILY_TABLES:
            raise ValueError("检测结果中存在未登记的数据集")
        if key in BY_CODE and code not in BY_CODE[key]:
            raise ValueError("缺口没有可用的标的代码")
        day = date.fromisoformat(stamp + "-01" if key in MONTHLY_FIELDS else stamp)
        # The NY Fed endpoint only accepts a date range. EFFR is the finding,
        # not an upstream filter. Query exactly the affected effective date.
        grouped[key, day].add("" if key == "nyfed_reference_rate" else code)
        if key == "daily_basic":
            grouped["index_ew_pe", day].add("")
            grouped["industry_peer_valuation", day].add("")
        if key == "fx_daily" and code in DXY_CODES:
            fx_days.add(day)
    # Restoring a missing day also changes the next complete day's prior close.
    dxy_days = fx_days | {day for key, day in grouped if key == "usd_index_daily"}
    if dxy_days:
        existing = sorted({date.fromisoformat(row["_date"]) for row in store.scan_rows(
            "usd_index_daily", ("trade_date",), start=min(dxy_days), end=end) if row["_date"]})
        for day in dxy_days:
            grouped["usd_index_daily", day].add("")
            following = next((value for value in existing if value > day), None)
            if following:
                grouped["usd_index_daily", following].add("")
    for key in targets(gaps):
        for day in sorted(d for dataset, d in grouped if dataset == key):
            last = day.replace(day=monthrange(day.year, day.month)[1]) if key in MONTHLY_FIELDS else day
            yield Step(key, day, last, tuple(sorted(grouped[key, day] - {""})))


def execute(store, profiles, job, *, approved, collect, update, cancelled, freshness, eligible, now):
    from .dashboard_recent import inspect_recent

    start, end = date.fromisoformat(job["start"]), date.fromisoformat(job["end"])
    fixing = job["trigger"] == FIX
    data = initial(fixing)

    def publish(**changes):
        data.update(changes)
        update(data.copy())

    def inspect(label, offset, weight):
        def progress(completed, total, current):
            pct = int(offset + weight * 0.8 * completed / max(1, total))
            publish(current=f"{label} · {current}", completed=completed, total=total + 2, progress=pct)
        manual = []
        gaps, warnings = inspect_recent(store, start=start, end=end, cancelled=cancelled, progress=progress,
                                        manual=manual, now=now)
        data["manual"] = manual
        _check_cancelled(cancelled)
        completed = max(0, data["total"] - 2)
        publish(current=f"{label} · 已初始化的其他日频表", completed=completed)

        def other_progress(dataset_id, index, total):
            span = max(total, 1)
            base = int(offset + weight * 0.8)
            publish(current=f"{label} · {dataset_id}",
                    completed=completed + index, total=completed + total + 1,
                    progress=min(int(offset + weight) - 1, base + int(weight * 0.15 * index / span)))

        extra, notes = _split_findings(other_daily_gaps(
            store, eligible, start, end, now, cancelled, progress=other_progress))
        gaps.extend(extra)
        warnings.extend(notes)
        gaps.sort(key=lambda gap: gap["date"], reverse=True)
        return gaps, warnings

    gaps, warnings = inspect("修复前复核" if fixing else "检测", 0, 15 if fixing else 95)
    failed = []
    if fixing:
        allowed = {_identity(gap) for gap in approved if not _advisory(gap)}
        pending = [gap for gap in gaps if _identity(gap) in allowed]
        steps = list(_steps(store, pending, end))
        revisions = {}
        empty_months = set()
        try:
            for i, step in enumerate(steps):
                _check_cancelled(cancelled)
                key = step.dataset
                publish(current=f'修复 · {profiles[key]["title"]} · {step.start}', completed=i, total=len(steps),
                        progress=15 + int(65 * i / len(steps)))
                # A previously successful historical partition may still have a missing row.
                local = profiles
                if key not in ORDER:
                    local = {**profiles, key: profile_for_mode(profiles[key], "incremental")}
                scoped, options = prepare_step(store, local, step, job["id"], cancelled, targeted=True)
                result = collect(step, scoped, options)
                if result["status"] != "complete":
                    failed.append(f'{profiles[key]["title"]} {step.start} 未完成，请查看运行日志。')
                elif key == "cn_m" and step.start.isoformat()[:7] in result.get("empty_months", ()):
                    empty_months.add(step.start.isoformat()[:7])
                    continue
                if result["status"] in ("complete", "partial") and key in ORDER:
                    span = revisions.setdefault(key, {"id": uuid4().hex, "start": step.start.isoformat()})
                    span["end"] = step.end.isoformat()
        finally:
            notify_dashboard(store, revisions)
        _check_cancelled(cancelled)
        gaps, warnings = inspect("修复后复检", 80, 18)
        for gap in gaps:
            if gap["dataset_id"] == "cn_m" and gap["date"] in empty_months:
                gap["reason"] += "。Tushare 单月、区间和历史查询均未返回当月记录。"
    publish(current="核对名录、名单和各表更新日期", progress=99, completed=max(0, data["total"] - 1))
    report = freshness()
    _check_cancelled(cancelled)
    problems = len(gaps)
    publish(current="复检完成" if fixing else "检测完成", progress=100, completed=data["total"], gaps=gaps,
            needs_token=any(needs_tushare(profiles[key]) for key in targets(gaps)),
            issues=failed + warnings, check_id=job["id"], can_fix=bool(gaps), freshness=report)
    if fixing:
        msg = f"复检仍有 {problems} 处缺口。" if problems else "复检未发现可修复的近期缺口。"
        if failed:
            msg = f"有 {len(failed)} 个修复步骤未完成。" + msg
        return ("partial" if problems or failed else "complete"), msg
    return "complete", (f"发现 {problems} 处可修复缺口。" if problems else "未发现可修复的近期缺口。")
