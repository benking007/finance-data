"""One workbench campaign. All writes go through the normal collection worker and its checkpoints."""

from dataclasses import dataclass
from datetime import date, timedelta
from math import isfinite
from statistics import median
from uuid import uuid4

from .computed import DXY_PAIRS, EW_SNAPSHOT_DAYS
from .dashboard_data import GOLD_CODE, GLOBAL_CODES, INDEX_CODES, USDCNH_CODE, years_before
from .ingest import SNAPSHOT_STRATEGIES, _check_cancelled

LANE = "dashboard_repair"
OPERATION = "dashboard_repair_v1"
NOTICE = "dashboard_repair_notice"
VALUATION_START = date(2015, 1, 1)
DAY = timedelta(days=1)
FX_CODES = (GOLD_CODE, USDCNH_CODE, *(code for _, code, _ in DXY_PAIRS))
MONTHLY_FIELDS = {
    "cn_m": ("M2 同比", "m2_yoy"), "cn_cpi": ("CPI 同比", "nt_yoy"),
    "cn_ppi": ("PPI 同比", "ppi_yoy"), "cn_pmi": ("制造业 PMI", "pmi010000"),
}


@dataclass(frozen=True)
class Step:
    dataset: str
    start: date
    end: date
    codes: tuple = ()
    requires: tuple = ()


def plan(end):
    """Pin all windows to the first click, even if a retry crosses midnight or month end."""
    first = date.fromisoformat(years_before(end.isoformat(), 5))
    previous_month = (end + DAY).replace(day=1) - DAY
    month_start = date.fromisoformat(years_before(previous_month.isoformat(), 5)).replace(day=1)
    recent = end - 44 * DAY
    return (
        Step("trade_cal", VALUATION_START, end),
        Step("us_tradecal", first, end),
        Step("index_daily", first, end, tuple(INDEX_CODES.values())),
        Step("index_global", first, end, tuple(GLOBAL_CODES.values()), ("us_tradecal",)),
        Step("fx_daily", first, end, FX_CODES),
        Step("usd_index_daily", first, end, requires=("fx_daily",)),
        Step("yc_cb", recent, end),
        Step("cn_credit_curve", recent, end),
        *(Step(key, month_start, previous_month) for key in MONTHLY_FIELDS),
        Step("cn_repo_fixing", end - 100 * DAY, end),
        Step("global_asset_daily", first, end),
        Step("moneyflow_ind_dc", end - 60 * DAY, end, requires=("trade_cal",)),
        Step("stock_basic", end, end),
        Step("daily_basic", VALUATION_START, end, requires=("trade_cal", "stock_basic")),
        Step("index_weight", VALUATION_START - EW_SNAPSHOT_DAYS * DAY, end,
             (INDEX_CODES["hs300"], INDEX_CODES["cyb"])),
        Step("index_ew_pe", VALUATION_START, end, requires=("daily_basic", "index_weight")),
        Step("index_member_all", end, end, requires=("stock_basic",)),
        Step("industry_peer_valuation", date(2010, 1, 1), end, requires=("index_member_all", "daily_basic")),
    )


def initial(steps, previous):
    prior = (previous or {}).get("repair") or {}
    return {"done": list(prior.get("done", ())), "generation": dict(prior.get("generation", {})),
            "revisions": dict(prior.get("revisions", {})),
            "resume": bool(previous and previous.get("status") in {"cancelled", "interrupted", "failed"}),
            "notified": list(prior.get("notified", ())),
            "total": len(steps) + 1, "checked": False, "issues": [], "current": "等待任务开始"}


def view(job, profiles):
    if not job:
        return {"id": None, "status": "idle", "progress": 0, "total": 0, "completed": 0,
                "current": "", "message": "", "issues": [], "started_at": None, "finished_at": None}
    data = job["repair"]
    status = job["status"]
    total = data["total"]
    completed = len(data["done"]) + int(data["checked"])
    current = data["current"]
    fraction = 0
    if status in ("running", "stopping"):
        active = next((item for item in job.get("datasets", ()) if item["status"] == "running"), None)
        if active:
            title = profiles[active["dataset_id"]]["title"]
            processed = active["completed"] + active["skipped"] + active["failed"]
            count = active.get("planned")
            current = f"{title} · {processed}/{count} 个分片" if count else title
            if count:
                fraction = min(1, processed / count)
    result = {name: job.get(name) for name in ("id", "status", "started_at", "finished_at", "message", "start", "end")}
    if status == "starting":
        result["status"] = "queued"
    issues = list(data["issues"])
    warnings = data.get("warnings")
    if warnings is None:
        # Pre-upgrade checkpoints combined warnings and blocking findings in one list.
        warnings = [msg for msg in issues if status == "complete" or msg.startswith(
            ("五只股票指数均有收盘，黄金 GMT 日期未对齐", "五只股票指数均有收盘，中证全债交易日未对齐"))]
    return dict(result, total=total, completed=completed, current=current, issues=issues,
                blockers=[msg for msg in issues if msg not in warnings], warnings=list(warnings),
                waiting_for_source=data.get("waiting_for_source") if status == "partial" else None,
                progress=100 if status == "complete" else min(99, int(100 * (completed + fraction) / total)))


def _prices_to_fetch(store, step, cancelled):
    # Daily endpoints accept one code per request. Avoid replaying every pair on every date.
    field = "close" if step.dataset == "index_global" else "bid_close"
    valid = set()
    for row in store.scan_rows(step.dataset, ("ts_code", field), start=step.start, end=step.end, codes=step.codes):
        _check_cancelled(cancelled)
        try:
            value = float(row[field])
            if isfinite(value) and value > 0:
                valid.add((date.fromisoformat(row["_date"]), row["ts_code"]))
        except (TypeError, ValueError):
            continue
    sessions = (store.calendar_sessions(step.start, step.end, dataset_id="us_tradecal")
                if step.dataset == "index_global" else {})
    selected = set()
    observed = {day for day, _ in valid}
    for n in range((step.end - step.start).days + 1):
        day = step.start + n * DAY
        if step.dataset == "index_global" and not sessions.get(day, day.weekday() < 5):
            continue
        if step.dataset == "fx_daily" and day.weekday() >= 5 and day not in observed and day < step.end - 10 * DAY:
            continue
        for code in step.codes:
            if day >= step.end - 10 * DAY or (day, code) not in valid:
                selected.add((day, code))
    return selected


def _basic_to_fetch(store, step, cancelled):
    sessions = store.calendar_sessions(step.start, step.end, exchange="SSE")
    days = sorted(day for day, opened in sessions.items() if opened)
    if not days:
        return set()
    counts = {}
    first = step.start
    while first <= step.end:
        _check_cancelled(cancelled)
        last = min(step.end, date(first.year, 12, 31))
        counts.update(store.daily_row_counts(step.dataset, first, last))
        first = last + DAY
    # A small day is a reason to ask the source again, never a reason to fabricate or delete rows.
    sizes = [counts.get(day.isoformat(), 0) for day in days]
    return {(day, None) for i, day in enumerate(days)
            if not sizes[i] or day >= step.end - 10 * DAY
            or sizes[i] < .8 * median(sizes[max(i - 5, 0):i + 6])}


def prepare_step(store, profiles, step, generation, cancelled, *, targeted=False):
    """Separate ordinary history receipts from this repair without mutating the shared catalog."""
    key = step.dataset
    profile = profiles[key]
    request = profile["request"]
    options = {}
    if step.codes:
        options["dataset_codes"] = {key: step.codes}
    if not targeted and key in ("index_global", "fx_daily"):
        options["history_selection"] = {key: _prices_to_fetch(store, step, cancelled)}
    if not targeted and key == "daily_basic":
        options["history_selection"] = {key: _basic_to_fetch(store, step, cancelled)}
    if request["strategy"] in SNAPSHOT_STRATEGIES:
        # Snapshot dependencies are verified against the ordinary current-day receipts.
        if generation:
            options["refresh_dataset"] = key
        return profiles, options
    version = f"{OPERATION}:{step.end}:{generation}:{request.get('version', 1)}"
    overrides = {"version": version}
    if key == "cn_m":
        # The repair client requests the original full field list. Sparse
        # results must not null out other measures in an existing month.
        overrides["optional_response_fields"] = [f for f in profile["fields"] if f not in ("month", "m2_yoy")]
    if key == "yc_cb":
        overrides["dimensions"] = {"curve_type": ["0"]}
    if key in ("index_global", "index_daily", "fx_daily"):
        overrides["required_row_fields"] = ["bid_close" if key == "fx_daily" else "close"]
    return {**profiles, key: {**profile, "request": {**request, **overrides}}}, options


def _month_gaps(store, step, cancelled):
    from .dashboard_repair_checks import monthly_coverage

    _check_cancelled(cancelled)
    field = MONTHLY_FIELDS[step.dataset][1]
    rows = store.scan_rows(step.dataset, (field,), start=step.start, end=step.end)
    return monthly_coverage(rows, field, step.start, step.end)


def notify_dashboard(store, spans):
    """Coalesce workbench corrections until the dashboard has observed them, including skipped polls."""
    if not spans:
        return
    existing = store.read_operation(NOTICE) or {}
    datasets = dict(existing.get("datasets", {}))
    changed = False
    for key, span in spans.items():
        previous = datasets.get(key)
        if previous and previous["id"] == span["id"]:
            continue
        current = dict(span)
        if previous:
            current.update(previous_id=previous["id"], change_start=span["start"], change_end=span["end"],
                           start=min(previous["start"], span["start"]), end=max(previous["end"], span["end"]))
        datasets[key] = current
        changed = True
    if changed:
        store.write_operation(NOTICE, {"id": uuid4().hex, "datasets": datasets})


def execute(store, profiles, job, *, collect, update, cancelled):
    """Run inputs before derived tables. Carry completed stages across failed or stopped attempts."""
    from .dashboard_repair_checks import confirmed_release, verify_dashboard_repair

    end = date.fromisoformat(job["end"])
    steps = plan(end)
    done = set(job["repair"]["done"])
    resume = job["repair"].get("resume", False)
    generation = dict(job["repair"]["generation"])
    revisions = dict(job["repair"]["revisions"])
    notified = set(job["repair"]["notified"])
    issues = []
    warnings = []
    empty_months = set()
    waiting = None

    def publish(current, *, save=False, checked=False):
        update(dict(done=sorted(done), generation=dict(generation), revisions=dict(revisions), notified=sorted(notified),
                    total=len(steps) + 1, checked=checked,
                    issues=issues + warnings, warnings=warnings.copy(), waiting_for_source=waiting,
                    current=current), save=save)

    for step in steps:
        _check_cancelled(cancelled)
        key = step.dataset
        if key in done and not (resume and key in MONTHLY_FIELDS):
            continue
        title = profiles[key]["title"]
        missing = set(step.requires) - done
        if missing:
            issues.append(f"{title}等待上游完成（{'、'.join(sorted(missing))}）")
            continue
        publish(f"正在核对{title}")
        version = generation.get(key, 0)
        selection = None
        if key in MONTHLY_FIELDS and (resume or version > 0):
            # An interruption can leave a completed-but-empty receipt before
            # validation. Select gaps by month start and use fresh receipts.
            absent, invalid = _month_gaps(store, step, cancelled)
            if key in done:
                latest = step.end.isoformat()[:7]
                if not confirmed_release(latest, end):
                    absent.discard(latest)
                if not (absent or invalid):
                    continue
                done.remove(key)
            selection = {(date.fromisoformat(month + "-01"), None) for month in absent | invalid}
            version = job["id"]
        if selection is None or selection:
            scoped, options = prepare_step(store, profiles, step, version, cancelled)
            if selection:
                options["history_selection"] = {key: selection}
                publish(f"正在补采{title}（{len(selection)} 个月）")
            _check_cancelled(cancelled)
            report = collect(step, scoped, options)
            _check_cancelled(cancelled)
            if report["status"] != "complete":
                issues.append(f"{title}未完成，请查看运行日志")
                publish(title, save=True)
                continue
            if key == "cn_m":
                empty_months.update(report.get("empty_months", ()))
        # Also revalidate and notify when another job filled the gap.
        done.add(key)
        notified.discard(key)
        revisions[key] = uuid4().hex
        publish(title, save=True)

    publish("校验交易日、组合、宏观和估值覆盖")
    findings = verify_dashboard_repair(store, start=date.fromisoformat(job["start"]), end=end,
                                       cancelled=cancelled)
    _check_cancelled(cancelled)
    for dataset, messages in findings.items():
        if dataset == "warnings":
            warnings.extend(messages)
        else:
            issues.extend(messages)
    # A 'complete' receipt can cover only some of the expected rows. Re-query that scope
    # on explicit retry, invalidating dependent calculations even when the latest day stays put.
    all_collected = len(done) == len(steps)
    invalid = set(findings) - {"warnings"}
    for step in steps:
        if invalid.intersection(step.requires):
            invalid.add(step.dataset)
        if step.dataset in invalid and (step.dataset in done or step.dataset in MONTHLY_FIELDS):
            generation[step.dataset] = generation.get(step.dataset, 0) + 1
            done.discard(step.dataset)
    if all_collected and invalid == {"cn_m"} and empty_months:
        money = next(step for step in steps if step.dataset == "cn_m")
        latest = money.end.isoformat()[:7]
        if latest in empty_months and _month_gaps(store, money, cancelled) == ({latest}, set()):
            waiting = {"dataset": "cn_m", "month": latest}
    publish("正在通知看板刷新", save=True)
    notice = {step.dataset: {"id": revisions[step.dataset], "start": step.start.isoformat(),
                             "end": step.end.isoformat()}
              for step in steps if step.dataset in done - notified and step.dataset not in {
                  "trade_cal", "us_tradecal", "stock_basic", "daily_basic", "index_weight", "index_member_all"}}
    notify_dashboard(store, notice)
    notified.update(notice)
    if waiting:
        publish("等待上游数据")
        return "partial", (f"{waiting['month']} 的 M2 同比仍缺失。Tushare 单月、区间和历史查询均未返回当月记录。"
                           "请等数据源更新后再复核，无需连续重试。")
    if len(done) != len(steps) or invalid:
        publish("部分数据待补齐")
        return ("partial" if done else "failed"), "部分数据未通过校验，请查看详情后重试。"
    publish("修复完成", checked=True)
    return "complete", "数据修复完成，已通知看板在下次同步时刷新。"
