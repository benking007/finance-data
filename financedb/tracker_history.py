"""Read tracker history in batches but keep one checkpoint per ETF and session."""

from datetime import date, datetime, time, timedelta

from .business_tables import BusinessFieldError
from .ingest import (SHANGHAI, CollectionRangeError, IngestError, MissingSourceData, Partition, RequestError,
                     _bounds, _check_cancelled, _partition_id)
from .official_tracker_curve import TencentDateUnavailable
from .tracker_curve_write import curve_version
from .tracker_minutes import build_curves


DATASET = "etf_tracker_curve"
RECHECK_OPERATION = "etf_tracker_curve_recheck"
# Even 31 full calendar days of 241 bars would stay under the 8,000-row limit.
WINDOW_DAYS = 31


def trading_days(store, start, end):
    sessions = store.calendar_sessions(start, end) if start != end else {}
    # A missing calendar entry is not proof of a holiday. Ask for the day,
    # and report missing bars instead of silently completing a hole.
    days = [day for i in range((end - start).days + 1)
            if (day := start + timedelta(days=i)).weekday() < 5 and sessions.get(day) is not False]
    if not days:
        raise CollectionRangeError("所选区间内没有交易日")
    return days


def daily_partitions(request, codes, days, report_size):
    if report_size:
        report_size(len(days) * len(codes))
    for code in codes:
        for day in days:
            # Preserve the existing Tencent checkpoint identity, including date format.
            yield _bounds(Partition({"ts_code": code}, datetime.combine(day, time.min),
                                    datetime.combine(day, time(23, 59, 59)), code,
                                    expected_keys=frozenset({(code, day.strftime("%Y%m%d"))})), request)


def _pending_rechecks(store):
    """A successful history receipt retires a request, including after a restart or a single-day retry."""
    ids = store.read_operation(RECHECK_OPERATION, [])
    pending = set(ids)
    for offset in range(0, len(ids), 500):
        receipts = store.completed_partition_receipts(DATASET, ids[offset:offset + 500])
        pending.difference_update(key for key, (status, _) in receipts.items() if status == "complete")
    return pending


def _receipt_id(profile, code, day):
    partition = next(daily_partitions(profile["request"], [code], [day], None))
    return _partition_id(profile, partition, "history")


def mark_recheck(store, profile, start, end):
    """Complete live rows may never have had a historical checkpoint to delete."""
    pending = _pending_rechecks(store)
    codes = profile["request"]["fixed_codes"]
    for code, day in _valid_days(store, profile, start, end, codes):
        pending.add(_receipt_id(profile, code, day))
    store.write_operation(RECHECK_OPERATION, sorted(pending))


def _valid_days(store, profile, start, end, codes):
    complete = set()
    for row in store.scan_rows(DATASET, profile["fields"], start=start, end=end, codes=codes):
        if row["amount_1500"] is None:
            continue
        try:
            curve_version(row)
        except BusinessFieldError:
            continue
        complete.add((row["ts_code"], date.fromisoformat(row["trade_date"])))
    return complete


def completed_days(store, profile, start, end, codes):
    complete = _valid_days(store, profile, start, end, codes)
    pending = _pending_rechecks(store)
    if not pending:
        return complete
    return {(code, day) for code, day in complete if _receipt_id(profile, code, day) not in pending}


class CurveHistory:
    """One serial reader per job. Cache only the current code's normalized window."""

    def __init__(self, client, minutes, days, existing, *, single):
        if getattr(client, "tushare", client) is None:
            raise CollectionRangeError("区间回刷需要 Tushare Token 和 ETF 历史分钟权限")
        self.client = client
        self.minutes = minutes
        self.days = days
        self.existing = existing
        self.single = single
        self.code = None
        self.rows = {}
        self.problems = {}

    def _read_window(self, code, first, cancelled):
        today = datetime.now(SHANGHAI).date()
        last = min(first + timedelta(days=WINDOW_DAYS - 1), max(first, today - timedelta(days=1)))
        days = [d for d in self.days if first <= d <= last and (code, d) not in self.existing]
        params = {"ts_code": code, "freq": "1min", "start_date": f"{first} 09:00:00",
                  "end_date": f"{days[-1]} 15:05:00"}
        self.code = code
        self.rows, self.problems = {}, {}
        metrics = getattr(self.client, "dataset_metrics", None)
        source = metrics("etf_mins") if callable(metrics) else {}
        before = dict(source)
        try:
            bars = self.client.query(self.minutes, params, cancelled=cancelled)
        except MissingSourceData:
            bars = []
        except RequestError as exc:
            if exc.stop_dataset or exc.invalid_token:
                raise
            self.problems = dict.fromkeys(days, f"Tushare etf_mins 请求失败（{exc}）")
            return
        finally:
            # The workbench presents one job even when it uses both providers.
            if source:
                meter = metrics(DATASET)
                if source is not meter:
                    for name, value in source.items():
                        meter[name] = meter.get(name, 0) + value - before.get(name, 0)
        _check_cancelled(cancelled)
        valid, self.problems = build_curves(bars, code, days, datetime.now(SHANGHAI))
        self.rows = {date.fromisoformat(row["trade_date"]): row for row in valid}

    def query(self, profile, params, *, cancelled=None):
        code = params["ts_code"]
        day = date.fromisoformat(params["start_date"])
        if code not in profile["request"]["fixed_codes"] or day not in self.days:
            raise IngestError("日内曲线回刷超出本次代码或日期范围")
        if self.single or day == datetime.now(SHANGHAI).date():
            try:
                return self.client.query(profile, params, cancelled=cancelled)
            except TencentDateUnavailable:
                if getattr(self.client, "tushare", None) is None:
                    raise
        if self.code != code or (day not in self.rows and day not in self.problems):
            self._read_window(code, day, cancelled)
        if day in self.problems:
            raise IngestError(f"{code} {day} · {self.problems[day]}")
        return [self.rows[day]]
