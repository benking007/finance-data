"""Plan and run restartable, read-only pulls from the Tushare Pro API."""

from __future__ import annotations

import csv
import hashlib
import io
import itertools
import json
import math
import os
import random
import re
import tempfile
import time
import unicodedata
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, TimeoutError as FutureTimeout, wait
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time as time_of_day, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Event, Lock
from typing import Any, ContextManager
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy.exc import SQLAlchemyError

from . import ops_log, ops_settings
from .business_tables import BusinessFieldError, business_tables, project_fields
from .catalog import needs_tushare, retention_policy
from .fund_quality import FundQuality
from .announcement_scope import (
    AnnouncementScopeError, SCOPE_OPERATION, SCOPE_RETRY_COOLDOWN, SCOPE_SOURCE, SCOPE_VERSION,
    directory_label, fetch_exchange_codes, valid_codes,
)
from .storage import PAGINATION_VERIFIED_MESSAGE, json_text, split_scope_message, storage_error_details
from .targets import WORKBENCH_JOB, WorkbenchOnly, workbench_store_owner

API_URL = "https://api.tushare.pro"
SHANGHAI = ZoneInfo("Asia/Shanghai")
DAY = timedelta(days=1)
SECOND = timedelta(seconds=1)
Cancelled = Callable[[], bool]
Progress = Callable[[dict[str, Any]], None]
Universe = Callable[..., list[str]]
DatedUniverse = Callable[..., list[str]]
SNAPSHOT_STRATEGIES = {"snapshot", "parameter_grid", "code_snapshot"}
SNAPSHOT_RELEASE_TIMES = {
    "index_basic": time_of_day(18),
    "cb_price_chg": time_of_day(18, 15),
    "opt_basic": time_of_day(20, 15),
}
US_DAILY_IDS = {"us_daily", "us_daily_adj", "us_adjfactor", "us_etf_daily"}
US_DAILY_RELEASE_TIME = time_of_day(9, 30)
CALENDAR_DATASETS = {"trade_cal", "fut_trade_cal", "hk_tradecal", "us_tradecal"}
DEPENDENCY_FIELDS = ("code_source", "cap_code_source", "date_code_source", "date_cap_code_source", "calendar_dataset")
HIGH_TIER_REQUESTS_PER_MINUTE = 500
# Tushare counts a minute by arrival time on its side; requests released at
# the exact limit still trip 40203 once latency shifts a few of them.
MINUTE_HEADROOM_DIVISOR = 10
ENDPOINT_QUOTA_COOLDOWN = 60
# A deadline-bound client does not start an attempt with less time than this left.
DEADLINE_MIN_ATTEMPT_SECONDS = 2.0
NO_ROWS_BEYOND_PAGINATION_SAMPLE = "分页未返回触顶样本以外的记录，无法验证覆盖范围"
PARTITION_LOG_LEVELS = {"split": "INFO", "partial": "WARN", "failed": "WARN", "blocked": "WARN",
                        "isolated": "INFO", "pending": "INFO"}
# One day can carry thousands of SEC documents. These datasets are written,
# audited and repaired one company or one filing at a time.
STREAMED_SEC_DATASETS = frozenset({"sec_company_facts", "sec_form4_trade", "sec_13f_holding"})


def request_dependencies(request: Mapping[str, Any]) -> Iterator[str]:
    for field in DEPENDENCY_FIELDS:
        source = request.get(field)
        if source:
            yield source
    yield from request.get("cap_code_sources", ())
    yield from request.get("cap_candidate_code_sources", ())
    supplement = request.get("cap_code_supplement")
    if supplement and supplement != SCOPE_SOURCE:
        yield supplement


def profile_for_mode(profile: Mapping[str, Any], mode: str, *, codes: Sequence[str] = ()) -> Mapping[str, Any]:
    override = profile.get("incremental_request")
    if mode != "incremental" or not override:
        return profile
    request = profile["request"]
    # Explicit CLI codes still identify instruments when an automatic plan
    # changes the primary request selector to a different kind of identifier.
    selector = request.get("code_param", "ts_code")
    if codes and override.get("code_param", selector) != selector:
        return profile
    return {**profile, "request": {**request, **override}}


def roster_filter_key(filters):
    return tuple((name, tuple(values)) for name, values in sorted((filters or {}).items()))


def snapshot_scope_for(profile, day):
    if retention_policy(profile) == "current_membership":
        return f"snapshot:current_membership:v1:{day.isoformat()}"
    return f"snapshot:{day.isoformat()}"


class IngestError(Exception):
    """An error that can be recorded without embedding an upstream request."""


class CollectionRangeError(IngestError):
    """No dates overlap the dataset's available collection window."""


class PartitionDateMismatch(IngestError):
    """The provider returned a date outside the requested partition."""


class IngestCancelled(IngestError):
    """The caller requested cooperative cancellation."""


class PaginationError(IngestError):
    """The response did not verify that pagination advanced without gaps."""


class RequestError(IngestError):
    def __init__(
        self,
        message: str,
        *,
        status: str = "failed",
        retryable: bool = False,
        stop_dataset: bool = False,
        invalid_token: bool = False,
        network_unavailable: bool = False,
        retry_after: float = 0,
        timed_out: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.stop_dataset = stop_dataset
        self.invalid_token = invalid_token
        self.network_unavailable = network_unavailable
        self.retry_after = retry_after
        self.timed_out = timed_out


class GatewayError(RequestError):
    """An HTTP gateway or service availability failure."""


class DeadlineExceeded(RequestError):
    """The caller's time budget ran out before another attempt could finish."""

    def __init__(self, message: str) -> None:
        super().__init__(message, stop_dataset=True)


class SourceRows(list):
    """Warnings accompany a completed batch. A pending disclosure needs another observation."""

    def __init__(self, rows=(), warnings=(), *, pending=None):
        super().__init__(rows)
        self.warnings = tuple(dict.fromkeys(str(item) for item in warnings if item))
        self.pending = pending


class EndpointQuotaError(RequestError):
    """Tushare returned an explicit per-minute limit for the endpoint."""

    def __init__(self, message: str, per_minute: int) -> None:
        # The limiter holds the endpoint for a full minute after this error,
        # so the retry cannot start sooner than that.
        super().__init__(message, status="blocked", retryable=True, stop_dataset=True,
                         retry_after=ENDPOINT_QUOTA_COOLDOWN)
        self.per_minute = per_minute


class HourlyQuotaError(RequestError):
    """A per-hour quota has been exhausted and cannot be retried in this run."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status="blocked", stop_dataset=True, retry_after=3600)


class MissingSourceData(RequestError):
    """Tushare reported no data for a request that still needs scope validation."""


def _check_cancelled(cancelled: Cancelled | None) -> None:
    if cancelled and cancelled():
        raise IngestCancelled("已停止，已提交的数据可续跑")


def _wait(seconds: float, cancelled: Cancelled | None) -> None:
    deadline = time.monotonic() + seconds
    while True:
        _check_cancelled(cancelled)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.25))


def _worker_count(value, label="采集并发数"):
    try:
        workers = int(value) if type(value) in (str, int) else 0
        if 1 <= workers <= 16:
            return workers
    except (TypeError, ValueError):
        pass
    raise ValueError(f"{label}必须为 1 至 16 的整数")


def _mode_workers(kind, mode, limits):
    """``limits`` is a resolved ``ops_settings`` mapping; None reads the environment and defaults."""
    limits = limits or ops_settings.resolve()
    workers = limits[f"incremental_{kind}_workers"]
    return workers if mode == "incremental" else min(workers, limits[f"history_{kind}_workers"])


def category_worker_count(mode="incremental", limits=None):
    """Tables collected at once in one job; history jobs never exceed the incremental limit."""
    return _mode_workers("category", mode, limits)


def fetch_worker_count(mode="incremental", limits=None):
    """Concurrent upstream requests per table; history jobs never exceed the incremental limit."""
    return _mode_workers("fetch", mode, limits)


def table_size(profile):
    return len(profile.get("fields") or ()) * (profile.get("row_limit") or 0)


def wide_table(profile, limits=None):
    return table_size(profile) >= (limits or ops_settings.resolve())["wide_table_values"]


def table_fetch_workers(profile, workers, limits=None):
    """Wide pages are fetched one at a time; official and computed sources keep the history limit."""
    limits = limits or ops_settings.resolve()
    if profile.get("fund_module") or wide_table(profile, limits):
        return 1
    if not needs_tushare(profile):
        return min(workers, fetch_worker_count("history", limits))
    return workers


class RateLimiter:
    """Enforce each Tushare API's rolling request quota across all callers."""

    def __init__(self, endpoint_per_minute: int = HIGH_TIER_REQUESTS_PER_MINUTE) -> None:
        if endpoint_per_minute < 1:
            raise ValueError("request quotas must be positive")
        self.endpoint_per_minute = endpoint_per_minute
        self._calls: dict[tuple[str, int], deque[float]] = defaultdict(deque)
        self._reported_limits: dict[str, tuple[int, float]] = {}
        self._lock = Lock()

    @classmethod
    def from_environment(cls) -> RateLimiter:
        configured = ops_settings.environment_value(ops_settings.BY_KEY["tushare_requests_per_minute"])
        return cls(configured[0]) if configured else cls()

    def defer_endpoint(self, profile: Mapping[str, Any], per_minute: int) -> None:
        endpoint = profile["api_name"]
        with self._lock:
            previous_limit, _ = self._reported_limits.get(endpoint, (per_minute, 0))
            self._reported_limits[endpoint] = (min(previous_limit, per_minute),
                                               time.monotonic() + ENDPOINT_QUOTA_COOLDOWN)

    @staticmethod
    def minute_budget(limit: int) -> int:
        return limit - limit // MINUTE_HEADROOM_DIVISOR

    def acquire(self, profile: Mapping[str, Any], cancelled: Cancelled | None = None,
                deadline: float | None = None) -> None:
        quota = profile.get("quota", {})
        endpoint = profile["api_name"]
        configured_limit = min(quota.get("per_minute", self.endpoint_per_minute), self.endpoint_per_minute)
        day_limit = quota.get("per_day")
        while True:
            _check_cancelled(cancelled)
            with self._lock:
                now = time.monotonic()
                reported_limit, cooldown_until = self._reported_limits.get(endpoint, (configured_limit, now))
                buckets = [(60, self.minute_budget(min(configured_limit, reported_limit)))]
                if day_limit:
                    buckets.append((86400, day_limit))
                wait = max(0.0, cooldown_until - now)
                for period, cap in buckets:
                    calls = self._calls[endpoint, period]
                    while calls and calls[0] <= now - period:
                        calls.popleft()
                    if len(calls) >= cap:
                        wait = max(wait, period - (now - calls[len(calls) - cap]))
                if wait <= 0:
                    for period, _ in buckets:
                        self._calls[endpoint, period].append(now)
                    return
            if deadline is not None and now + wait + DEADLINE_MIN_ATTEMPT_SECONDS > deadline:
                raise DeadlineExceeded(f"{endpoint} 需等待限速 {wait:.1f} 秒，本轮时间不足，剩余请求顺延到下一轮")
            _wait(wait, cancelled)


class TushareClient:
    def __init__(
        self,
        token: str,
        *,
        timeout: float = 25,
        attempts: int = 3,
        limiter: RateLimiter | None = None,
        transport: httpx.BaseTransport | None = None,
        workers: int | None = None,
        retry_backoff: float = 1.0,
        deadline: float | None = None,
    ) -> None:
        self._token = token.strip()
        if not self._token:
            raise ValueError("请配置 Tushare Token")
        if attempts < 1:
            raise ValueError("attempts must be positive")
        if retry_backoff < 0:
            raise ValueError("retry_backoff must not be negative")
        self._attempts = attempts
        self._timeout = timeout
        self._retry_backoff = retry_backoff
        # time.monotonic() value after which no attempt starts and no retry waits.
        self.deadline = deadline
        self._limiter = limiter or RateLimiter.from_environment()
        self.workers = fetch_worker_count() if workers is None else _worker_count(workers)
        self._metrics_lock = Lock()
        self.metrics = {"requests": 0, "response_rows": 0, "retries": 0,
                        "http_seconds": 0.0, "rate_wait_seconds": 0.0, "retry_wait_seconds": 0.0,
                        "scope_requests": 0}
        self._dataset_metrics = {}
        self._http = httpx.Client(
            timeout=timeout, follow_redirects=False, transport=transport
        )

    def __enter__(self) -> TushareClient:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _counters(self, dataset_id):
        if dataset_id not in self._dataset_metrics:
            self._dataset_metrics[dataset_id] = dict.fromkeys(self.metrics, 0)
        return self._dataset_metrics[dataset_id]

    def dataset_metrics(self, dataset_id):
        with self._metrics_lock:
            return self._counters(dataset_id)

    def _add_metrics(self, dataset_id, **changes):
        with self._metrics_lock:
            counters = self._counters(dataset_id)
            for name, delta in changes.items():
                self.metrics[name] += delta
                counters[name] += delta

    def announcement_codes(self, *, cancelled: Cancelled | None = None) -> list[str]:
        def get_json(url, params, referer):
            label = directory_label(url, params)
            for attempt in range(self._attempts):
                _check_cancelled(cancelled)
                started = time.monotonic()
                self._add_metrics("anns_d", scope_requests=1)
                retry_after = 0.0
                retryable = True
                try:
                    response = self._http.get(url, params=params, headers={
                        "Accept": "application/json", "Referer": referer, "User-Agent": "Mozilla/5.0",
                    })
                    response.raise_for_status()
                    _check_cancelled(cancelled)
                    return response.json()
                except httpx.HTTPStatusError as exc:
                    status = exc.response.status_code
                    retry_after = _retry_after(exc.response.headers.get("Retry-After"))
                    retryable = status in (408, 429) or 500 <= status < 600
                    detail = f"HTTP {status}"
                except httpx.RequestError as exc:
                    detail = f"连接失败（{type(exc).__name__}）"
                except ValueError:
                    detail = "返回的内容不是有效 JSON"
                finally:
                    self._add_metrics("anns_d", http_seconds=time.monotonic() - started)
                _check_cancelled(cancelled)
                if not retryable or attempt + 1 == self._attempts or retry_after > 120:
                    raise AnnouncementScopeError(
                        f"交易所证券补充名录 · {label} · {detail}",
                        retryable=retryable, retry_after=retry_after,
                    ) from None
                started = time.monotonic()
                self._add_metrics("anns_d", retries=1)
                try:
                    _wait(max(2 ** attempt, retry_after), cancelled)
                finally:
                    self._add_metrics("anns_d", retry_wait_seconds=time.monotonic() - started)

        return fetch_exchange_codes(get_json)

    def query(
        self,
        profile: Mapping[str, Any],
        params: Mapping[str, Any],
        *,
        cancelled: Cancelled | None = None,
    ) -> list[dict[str, Any]]:
        dataset_id = profile.get("id") or profile["api_name"]
        gateway_cooldown = profile.get("request", {}).get("gateway_extra_retry_seconds", 0)
        for attempt in range(self._attempts + bool(gateway_cooldown)):
            timeout = self._attempt_timeout(profile)
            started = time.monotonic()
            try:
                self._limiter.acquire(profile, cancelled, self.deadline)
            finally:
                self._add_metrics(dataset_id, rate_wait_seconds=time.monotonic() - started)
            if self.deadline is not None:
                timeout = self._attempt_timeout(profile)
            try:
                started = time.monotonic()
                self._add_metrics(dataset_id, requests=1)
                try:
                    rows = self._query(profile, params, timeout=timeout)
                    self._add_metrics(dataset_id, response_rows=len(rows))
                    return rows
                finally:
                    self._add_metrics(dataset_id, http_seconds=time.monotonic() - started)
            except RequestError as exc:
                if isinstance(exc, EndpointQuotaError):
                    self._limiter.defer_endpoint(profile, exc.per_minute)
                if not exc.retryable or exc.retry_after > 120:
                    if attempt:
                        _log_request("request.failed", profile, attempt, exc)
                    raise
                backoff = self._retry_backoff * ((2 ** attempt) + random.uniform(0, 0.5))
                if attempt + 1 >= self._attempts:
                    if attempt + 1 != self._attempts or not gateway_cooldown or not isinstance(exc, GatewayError):
                        _log_request("request.failed", profile, attempt, exc)
                        raise
                    backoff = max(backoff, gateway_cooldown)
                delay = max(backoff, exc.retry_after)
                if (self.deadline is not None
                        and time.monotonic() + delay + DEADLINE_MIN_ATTEMPT_SECONDS > self.deadline):
                    _log_request("request.failed", profile, attempt, exc)
                    raise
                self._add_metrics(dataset_id, retries=1)
                ops_log.note_retry(delay)
                _log_request("request.retry", profile, attempt, exc, delay=delay)
                started = time.monotonic()
                try:
                    _wait(delay, cancelled)
                finally:
                    self._add_metrics(dataset_id, retry_wait_seconds=time.monotonic() - started)
        raise AssertionError("at least one request attempt")

    def _attempt_timeout(self, profile: Mapping[str, Any]) -> float:
        if self.deadline is None:
            return self._timeout
        remaining = self.deadline - time.monotonic()
        if remaining < DEADLINE_MIN_ATTEMPT_SECONDS:
            raise DeadlineExceeded(f"{profile['api_name']} 本轮时间已用完，剩余请求顺延到下一轮")
        return min(self._timeout, remaining)

    def _query(
        self, profile: Mapping[str, Any], params: Mapping[str, Any], *, timeout: float | None = None
    ) -> list[dict[str, Any]]:
        request = profile.get("request", {})
        injected = request.get("inject_params", {})
        fields = request.get("wire_fields", [name for name in profile.get("fields", []) if name not in injected])
        try:
            response = self._http.post(
                API_URL,
                json={
                    "api_name": profile["api_name"],
                    "token": self._token,
                    "params": dict(params),
                    "fields": ",".join(fields),
                },
                timeout=self._timeout if timeout is None else timeout,
            )
        except httpx.RequestError as exc:
            raise RequestError(
                f"Tushare 连接失败（{type(exc).__name__}）",
                retryable=True,
                stop_dataset=True,
                network_unavailable=isinstance(exc, httpx.ConnectError),
                timed_out=isinstance(exc, httpx.ReadTimeout),
            ) from None

        status = response.status_code
        if status != 200:
            retryable = status in (408, 425, 429) or 500 <= status < 600
            error_type = GatewayError if status in (502, 503, 504) else RequestError
            raise error_type(
                f"Tushare HTTP {status}",
                status="blocked" if status in (401, 403, 429) else "failed",
                retryable=retryable,
                stop_dataset=True,
                invalid_token=status == 401,
                retry_after=_retry_after(response.headers.get("Retry-After")),
            )

        try:
            result = response.json(parse_float=Decimal)
        except ValueError:
            raise RequestError("Tushare 响应格式异常", retryable=True) from None
        if not isinstance(result, dict) or "code" not in result:
            raise RequestError("Tushare 响应缺少业务状态", retryable=True)
        ops_log.note_request_id(result.get("request_id"))
        if str(result["code"]) != "0":
            raise self._business_error(result["code"], result.get("msg"))

        data = result.get("data")
        if not isinstance(data, dict):
            raise RequestError("Tushare 成功响应缺少 data")
        names = data.get("fields")
        items = data.get("items")
        if (
            not isinstance(names, list)
            or not all(isinstance(name, str) for name in names)
            or len(names) != len(set(names))
            or not isinstance(items, list)
            or any(not isinstance(row, list) or len(row) != len(names) for row in items)
        ):
            raise RequestError("Tushare 响应字段或行结构不符合预期")
        if items:
            required = request.get("required_response_fields", fields)
            missing = set(required).difference(names, request.get("optional_response_fields", ()))
            if missing:
                labels = ", ".join(sorted(missing))
                raise RequestError(f"Tushare 响应缺少已请求字段 {labels}", stop_dataset=True)
        return [dict(zip(names, row, strict=True)) for row in items]

    def _business_error(self, code: Any, value: Any) -> RequestError:
        message = " ".join(str(value or "上游拒绝请求").replace(self._token, "[已隐藏]").split())
        code_text = str(code)
        display_code = code_text if len(code_text) < 8 and code_text.lstrip("-").isdigit() else "未知"
        detail = f"Tushare 业务状态 {display_code}，{message[:350]}"
        if (code_text == "50101"
                and message.replace(",", "，").replace(" ", "").rstrip("!！。") == "指定数据不存在，请确认参数"):
            return MissingSourceData(detail, stop_dataset=True)
        lowered = message.casefold()
        invalid_token = (
            "token" in lowered
            and any(word in lowered for word in ("不正确", "无效", "错误", "invalid", "expired"))
        )
        quota = any(word in lowered for word in ("频次", "限流", "频率", "rate limit", "too many"))
        if quota:
            minute_limit = re.search(r"([1-9][0-9]*)\s*次\s*[/／]\s*分钟", message[:350])
            if code_text == "40203" and minute_limit:
                return EndpointQuotaError(detail, int(minute_limit.group(1)))
            if code_text == "40203" and re.search(r"[1-9][0-9]*\s*次\s*[/／]\s*小时", message[:350]):
                return HourlyQuotaError(detail)
            return RequestError(detail, status="blocked", retryable=True, stop_dataset=True)
        if invalid_token or str(code) == "2002" or any(
            word in lowered for word in ("无权", "权限", "permission")
        ):
            return RequestError(
                detail, status="blocked", stop_dataset=True, invalid_token=invalid_token
            )
        if any(word in lowered for word in ("系统内部", "系统繁忙", "temporar", "timeout")):
            return RequestError(detail, retryable=True, stop_dataset=True)
        return RequestError(detail, stop_dataset=True)


def _log_request(event, profile, attempt, error, *, delay=None):
    stats = ops_log.current_stats() or {}
    ops_log.emit(
        event, "WARN", kind="request", source="tushare", api_name=profile.get("api_name"),
        dataset_id=profile.get("id") or profile.get("api_name"), attempt=attempt + 1, phase="fetch",
        retry_wait_ms=int(delay * 1000) if delay is not None else None, upstream_request_id=stats.get("request_id"),
        message=f"{'重试' if delay is not None else '请求失败'}：{error}"
                + (f"，{delay:.1f} 秒后第 {attempt + 2} 次尝试" if delay is not None else f"（共 {attempt + 1} 次）"),
        **ops_log.error_fields(error),
    )


def _retry_after(value: str | None) -> float:
    if not value:
        return 0
    try:
        delay = float(value)
        return max(0, delay) if math.isfinite(delay) else 0
    except ValueError:
        try:
            return max(0, parsedate_to_datetime(value).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            return 0


def _date(value: str | date) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(value)


def _years_ago(today: date, years: int) -> date:
    try:
        return today.replace(year=today.year - years)
    except ValueError:
        return today.replace(year=today.year - years, day=28)


def recent_history_range(today: date) -> tuple[date, date]:
    """Cover the previous calendar year through the last completed day."""
    return _years_ago(today, 1), today - DAY


def limit_history_days(
    profile: Mapping[str, Any], today: date, start: date, end: date
) -> tuple[date, date]:
    """Apply a table's rolling history limit through the last completed day."""
    days = profile["request"].get("history_lookback_days")
    if not days:
        return start, end
    earliest, latest = today - timedelta(days=days), today - DAY
    start, end = max(start, earliest), min(end, latest)
    if start > end:
        raise CollectionRangeError(
            f"指定范围与最近 {days} 天历史采集窗口没有交集（{earliest.isoformat()} 至 {latest.isoformat()}）"
        )
    return start, end


def _source_datetime(value: Any) -> datetime:
    text = str(value)
    if len(text) == 6 and text.isdigit():
        return datetime(int(text[:4]), int(text[4:]), 1)
    if len(text) == 7 and text[4] == "-":
        return datetime.fromisoformat(f"{text}-01")
    if len(text) == 6 and text[4] in "Qq" and text[5] in "1234":
        return datetime(int(text[:4]), 3 * (int(text[5]) - 1) + 1, 1)
    if len(text) == 4 and text.isdigit():
        return datetime(int(text), 1, 1)
    stamp = datetime.fromisoformat(text)
    return stamp.astimezone(SHANGHAI).replace(tzinfo=None) if stamp.tzinfo else stamp


def _rows_with_valid_source_day(rows: list[dict[str, Any]], field: str) -> list[dict[str, Any]]:
    """Recover full dates without deriving missing days from the request."""
    valid = []
    for row in rows:
        value = row.get(field)
        day = str(value).strip()
        integral = re.fullmatch(r"([0-9]{8})\.0+", day)
        if integral:
            day = integral[1]
        if not re.fullmatch(r"[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
            continue
        try:
            date.fromisoformat(day)
        except ValueError:
            continue
        valid.append(row if day == value else {**row, field: day})
    return valid


def _period_floor(value: date, unit: str) -> date:
    if unit == "day":
        return value
    if unit == "week":
        return value - timedelta(days=value.weekday())
    if unit == "month":
        return value.replace(day=1)
    if unit == "quarter":
        return value.replace(month=((value.month - 1) // 3) * 3 + 1, day=1)
    if unit == "year":
        return value.replace(month=1, day=1)
    raise IngestError(f"未知分期单位 {unit}")


def _next_period(value: date, unit: str) -> date:
    if unit in ("day", "week"):
        return value + timedelta(days=7 if unit == "week" else 1)
    months = {"month": 1, "quarter": 3, "year": 12}[unit]
    year, month = divmod(value.month - 1 + months, 12)
    return date(value.year + year, month + 1, 1)


def _format_date(value: datetime, format_string: str) -> str:
    quarter = str(((value.month - 1) // 3) + 1)
    return value.strftime(format_string.replace("%q", quarter))


@dataclass(frozen=True)
class Partition:
    params: dict[str, Any]
    start: datetime | None = None
    end: datetime | None = None
    code: str | None = None
    api_name: str | None = None
    expected_keys: frozenset[tuple[Any, ...]] = frozenset()
    expected_rows: frozenset[tuple[Any, ...]] = frozenset()
    probe_children: tuple[Partition, ...] = ()
    batch_codes: tuple[str, ...] = ()
    control_codes: frozenset[str] = frozenset()


def _monthly_span_days(unit: str, mode: str) -> int:
    days = {"week": 14, "month": 110, "quarter": 370, "year": 740}
    return days.get(unit, 30 if mode == "sample" else 7)


def incremental_release_times(profile: Mapping[str, Any]) -> tuple[time_of_day | None, time_of_day | None]:
    """Read the declared same-day and next-day release times of an incremental profile."""
    request = profile["request"]
    same_day = request.get("incremental_release_time") if request.get("incremental_include_today") else None
    next_day = request.get("incremental_next_day_release_time")
    next_release = time_of_day.fromisoformat(next_day) if next_day else None
    if profile.get("id") in US_DAILY_IDS:
        next_release = max(next_release or US_DAILY_RELEASE_TIME, US_DAILY_RELEASE_TIME)
    return (time_of_day.fromisoformat(same_day) if same_day else None), next_release


def _range(
    profile: Mapping[str, Any],
    mode: str,
    today: date,
    start: date | None,
    end: date | None,
    current_time: time_of_day,
) -> tuple[date, date]:
    request = profile["request"]
    forward = 0
    if end is None:
        end = today - DAY
        if mode == "incremental":
            forward = int(request.get("incremental_forward_days", 0))
            same_release, next_release = incremental_release_times(profile)
            if request.get("incremental_include_today") and current_time >= (same_release or time_of_day(21, 30)):
                end = today
            if next_release:
                before_release = current_time < next_release
                days = 2 if before_release else 1
                weekday = today.weekday()
                if profile.get("id") in {"margin", "margin_detail"} and (weekday >= 5 or weekday == 0 and before_release):
                    # The Friday session can be published on Monday morning.
                    days = (weekday - 3) % 7
                end = min(end, today - days * DAY)
    if profile.get("history_end"):
        end = min(end, _date(profile["history_end"]))
    unit = request.get("unit", "day")
    first = profile.get("history_start")
    if start is None:
        if mode == "history":
            lower_bound = first or profile.get("history_probe_start")
            if not lower_bound:
                raise IngestError("这个接口的历史回补范围还没有配置")
            start = _date(lower_bound)
        else:
            default = _monthly_span_days(unit, mode)
            if unit == "day" and request["strategy"] == "code_window":
                default = 5 if mode == "sample" else 2
            days = int(request.get(f"{mode}_days", default))
            start = end - timedelta(days=max(days, 1) - 1)
    # Look ahead without moving the lookback. Explicit end dates still bound manual repairs.
    if forward:
        end = today + forward * DAY
    if first:
        start = max(start, _date(first))
    lookback = request.get("lookback_years")
    if lookback:
        start = max(start, _years_ago(today, lookback))
        end = min(end, today)
    if mode == "history":
        start, end = limit_history_days(profile, today, start, end)
    if start > end:
        if lookback:
            raise CollectionRangeError(f"指定范围与最近 {lookback} 年采集窗口没有交集")
        raise CollectionRangeError("指定范围与可采集范围没有交集")
    return start, end


def incremental_date_range(profile, now, *, start_after=None, end=None):
    profile = profile_for_mode(profile, "incremental")
    first, last = _range(profile, "incremental", now.date(), None, end, now.time())
    if start_after is not None:
        first = max(first, start_after + DAY)
    if first > last:
        raise CollectionRangeError("当前增量窗口中没有待刷新的日期")
    return first, last


def _grid(request: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    dimensions = request.get("dimensions", {})
    combinations = itertools.product(*dimensions.values())
    for values in combinations:
        yield {**request.get("static_params", {}), **dict(zip(dimensions, values, strict=True))}


def _bounds(partition: Partition, request: Mapping[str, Any]) -> Partition:
    assert partition.start is not None and partition.end is not None
    fmt = request.get("date_format", "%Y%m%d")
    upper = partition.end
    if not request.get("end_inclusive", True):
        upper += SECOND
    return replace(
        partition,
        params={
            **partition.params,
            request.get("start_param", "start_date"): _format_date(partition.start, fmt),
            request.get("end_param", "end_date"): _format_date(upper, fmt),
        },
    )


WEEKEND_CLOSED_CALENDARS = frozenset({"trade_cal"})


def presumed_closed(calendar_dataset: str | None, day: date) -> bool:
    """Treat a weekend the calendar has not synced yet as closed in incremental runs.

    trade_cal is only synced through yesterday, so the same-day slot of an
    incremental is always missing from it. The SSE and SZSE never open on
    Saturday or Sunday (weekend make-up workdays are closed too). History
    plans still exclude only confirmed closures.
    """
    return calendar_dataset in WEEKEND_CLOSED_CALENDARS and day.weekday() >= 5


def _dates(
    store: Any,
    request: Mapping[str, Any],
    start: date,
    end: date,
    mode: str,
) -> Iterator[tuple[date, date]]:
    unit = request.get("unit", "day")
    exchange = request.get("exchange")
    calendar_covers = getattr(store, "calendar_covers", None)
    sessions = {}
    calendar_dataset = None
    if unit == "day" and request.get("trading_days"):
        calendar_dataset = request.get("calendar_dataset", "trade_cal")
        calendar_sessions = getattr(store, "calendar_sessions", None)
        if calendar_sessions and (exchange or calendar_dataset != "trade_cal"):
            sessions = calendar_sessions(start, end, exchange=exchange, dataset_id=calendar_dataset)
            if mode == "sample" and len(sessions) == (end - start).days + 1:
                dates = sorted(day for day, is_open in sessions.items() if is_open)
                yield from ((value, value) for value in dates[-int(request.get("sample_sessions", 20)):])
                return
        elif calendar_covers and calendar_covers(start.isoformat(), end.isoformat(), exchange=exchange):
            dates = store.trading_days(start.isoformat(), end.isoformat(), exchange=exchange)
            if mode == "sample":
                dates = dates[-int(request.get("sample_sessions", 20)):]
            yield from ((_date(value), _date(value)) for value in dates)
            return

    cursor = _period_floor(start, unit)
    while cursor <= end:
        following = _next_period(cursor, unit)
        period_end = following - DAY
        is_open = sessions.get(cursor)
        if is_open is None:
            is_open = mode != "incremental" or not presumed_closed(calendar_dataset, cursor)
        if is_open and (unit in ("day", "week") or period_end <= end or request.get("partial_period")):
            yield cursor, period_end
        cursor = following


def _codes(
    store: Any,
    request: Mapping[str, Any],
    explicit: Sequence[str],
    mode: str,
    universe: Universe | None,
) -> list[str]:
    fixed = request.get("fixed_codes", ())
    pattern = request.get("code_pattern")
    if explicit:
        if (fixed and not set(explicit).issubset(fixed)) or (
            pattern and any(re.fullmatch(pattern, code) is None for code in explicit)
        ):
            raise IngestError("指定证券代码不在该接口已配置的标的范围内")
        return list(dict.fromkeys(explicit))
    if mode == "sample" and request.get("sample_codes"):
        return list(request["sample_codes"])
    source = request.get("code_source")
    field = request.get("code_source_field")
    filters = request.get("code_source_filters")
    lookup = universe or store.instrument_codes
    values = list(fixed)
    if source and not fixed:
        if filters:
            select_values = universe or store.instrument_values
            values = select_values(source, field, filters=filters)
        elif field:
            values = universe(source, field) if universe else store.instrument_values(source, field)
        else:
            values = lookup(source)
    suffix = request.get("code_suffix")
    if suffix:
        values = [value for value in values if value.endswith(suffix)]
    if pattern:
        values = [value for value in values if re.fullmatch(pattern, value)]
    if not values:
        raise IngestError("缺少标的范围，请先同步主数据或明确指定标的")
    return values[: int(request.get("sample_code_count", 3))] if mode == "sample" else values


def _history_probe_plan(partitions, request):
    """Group early ranges while retaining their original checkpoints as children."""
    settings = request["history_empty_probe"]
    cutoff = _date(settings["control_start"])
    size = timedelta(days=settings["days"])
    pending = []

    def probe(children):
        if len(children) == 1:
            return children[0]
        return _bounds(Partition({}, start=children[0].start, end=children[-1].end,
                                 probe_children=tuple(children)), request)

    for partition in partitions:
        last = partition.end.date()
        if pending and (last >= cutoff or last - pending[0].start.date() >= size):
            yield probe(pending)
            pending = []
        if last < cutoff:
            pending.append(partition)
        else:
            yield partition
    if pending:
        yield probe(pending)


def plan_partitions(
    store: Any,
    profile: Mapping[str, Any],
    *,
    mode: str,
    today: date,
    start: date | None = None,
    end: date | None = None,
    codes: Sequence[str] = (),
    current_time: time_of_day | None = None,
    universe: Universe | None = None,
    dated_universe: DatedUniverse | None = None,
    report_size: Callable[[int], None] | None = None,
    allow_range_probes: bool = True,
) -> Iterator[Partition]:
    profile = profile_for_mode(profile, mode, codes=codes)
    request = profile["request"]
    strategy = request["strategy"]
    if profile.get("manual_backfill_only"):
        if mode != "history" or not start or not end or end < start or end > today:
            raise CollectionRangeError("日内曲线需在单表历史回刷中指定有效的起止日期")
        from .tracker_history import daily_partitions, trading_days
        days = profile.get("_curve_days") or trading_days(store, start, end)
        yield from daily_partitions(request, _codes(store, request, codes, mode, universe), days, report_size)
        return
    variants = math.prod(len(values) for values in request.get("dimensions", {}).values())
    unfiltered_history = mode == "history" and start is None and end is None and not codes and request.get("history_snapshot")
    if strategy in ("snapshot", "parameter_grid") or unfiltered_history:
        if report_size:
            report_size(variants)
        for params in _grid(request):
            yield Partition(params)
        return
    if strategy == "code_snapshot":
        selected_codes = _codes(store, request, codes, mode, universe)
        code_param = request.get("code_param", "ts_code")
        if report_size:
            report_size(variants * len(selected_codes))
        for code in selected_codes:
            for params in _grid(request):
                yield Partition({**params, code_param: code}, code=code)
        return
    start, end = _range(
        profile, mode, today, start, end, current_time or datetime.now(SHANGHAI).time()
    )
    use_probes = (allow_range_probes and mode == "history" and request.get("history_empty_probe") and not codes
                  and not request.get("dimensions") and not request.get("static_params"))
    if strategy == "date":
        unit = request.get("unit", "day")
        fmt = request.get("date_format", "%Y%m%d")
        date_param = request.get("date_param", "trade_date")
        periods = _dates(store, request, start, end, mode)
        date_source = request.get("date_code_source")
        selected = codes
        if (request.get("code_source") or (selected and request.get("code_pattern"))) and not date_source:
            selected = _codes(store, request, codes, mode, universe)
        if use_probes and unit == "day" and not date_source:
            daily = (Partition({date_param: _format_date(datetime.combine(day, time_of_day.min), fmt)},
                               datetime.combine(day, time_of_day.min), datetime.combine(day, time_of_day.max))
                     for day, _ in periods)
            probes = _history_probe_plan(daily, request)
            if report_size:
                probes = list(probes)
                report_size(len(probes))
            yield from probes
            return
        start_by_param = request.get("history_start_by_param", {})
        variants_with_starts = []
        for variant in _grid(request):
            bounds = (_date(dates[variant[name]]) for name, dates in start_by_param.items() if variant.get(name) in dates)
            variants_with_starts.append((variant, max(bounds, default=None)))
        if report_size and not date_source:
            periods = list(periods)
            count = len(selected) if selected and request.get("code_param") else 1
            eligible = len(periods) * variants
            if start_by_param:
                eligible = sum(first is None or upper >= first for _, upper in periods for _, first in variants_with_starts)
            report_size(eligible * count)
        for lower, upper in periods:
            value = upper if request.get("period_anchor", "end") == "end" else lower
            stamp = _format_date(datetime.combine(value, time_of_day.min), fmt)
            selected_codes = selected
            if date_source and not selected_codes:
                field = request.get("date_code_source_field")
                selected_codes = (dated_universe(date_source, value, field) if dated_universe
                                  else store.instrument_values(date_source, field, event_date=value))
            for variant, first in variants_with_starts:
                if first is not None and upper < first:
                    continue
                params = {**variant, date_param: stamp}
                if (date_source or selected_codes) and request.get("code_param"):
                    for code in selected_codes:
                        yield Partition(
                            {**params, request["code_param"]: code},
                            datetime.combine(lower, time_of_day.min),
                            datetime.combine(upper, time_of_day.max),
                            code,
                        )
                else:
                    yield Partition(
                        params,
                        datetime.combine(lower, time_of_day.min),
                        datetime.combine(upper, time_of_day.max),
                    )
        return
    if strategy not in ("window", "code_window"):
        raise IngestError(f"未知请求分片方式 {strategy}")

    code_param = request.get("code_param", "ts_code")
    selected_codes = (
        _codes(store, request, codes, mode, universe)
        if strategy == "code_window"
        else (list(codes) if codes and request.get("code_param") else [None])
    )
    lifetimes = {}
    # Listing dates do not bound a fund's life, especially late announcements.
    if strategy == "code_window" and request.get("code_source") and not profile.get("fund_module"):
        lookup = getattr(store, "instrument_lifetimes", None)
        if lookup:
            lifetimes = lookup(request["code_source"])
    window = max(int(request.get("window_days", 31)), 1)
    code_ranges = []
    for code in selected_codes:
        first, last = lifetimes.get(code, (None, None))
        lower = max(start, _date(first)) if first else start
        upper = min(end, _date(last)) if last else end
        if lower <= upper:
            code_ranges.append((code, lower, upper))
    def windows():
        for code, cursor, effective_end in code_ranges:
            while cursor <= effective_end:
                upper = min(effective_end, cursor + timedelta(days=window - 1))
                for variant in _grid(request):
                    params = {**variant, code_param: code} if code else variant
                    yield _bounds(Partition(params, datetime.combine(cursor, time_of_day.min),
                                            datetime.combine(upper, time_of_day(23, 59, 59)), code), request)
                cursor = upper + DAY

    if use_probes and strategy == "window":
        probes = _history_probe_plan(windows(), request)
        if report_size:
            probes = list(probes)
            report_size(len(probes))
        yield from probes
        return
    if report_size:
        window_count = sum(((upper - lower).days // window) + 1 for _, lower, upper in code_ranges)
        report_size(window_count * variants)
    yield from windows()


def _split(
    profile: Mapping[str, Any],
    partition: Partition,
    universe: Universe,
    dated_universe: DatedUniverse | None = None,
    raw: Sequence[Mapping[str, Any]] = (),
    *,
    coverage_gaps: list[str] | None = None,
) -> Iterator[Partition]:
    request = profile["request"]
    strategy = request["strategy"]
    if strategy in ("window", "code_window") and partition.start is not None:
        assert partition.end is not None
        if partition.end.date() > partition.start.date():
            elapsed = (partition.end.date() - partition.start.date()).days
            split_date = partition.start.date() + timedelta(days=elapsed // 2)
            midpoint = datetime.combine(split_date, time_of_day(23, 59, 59))
        elif "%H" in request.get("date_format", "") and partition.end > partition.start:
            elapsed = int((partition.end - partition.start).total_seconds())
            midpoint = partition.start + timedelta(seconds=elapsed // 2)
        else:
            midpoint = None
        if midpoint is not None:
            yield _bounds(replace(partition, end=midpoint), request)
            yield _bounds(replace(partition, start=midpoint + SECOND), request)
            return

    for name, values in request.get("cap_dimensions", {}).items():
        if name not in partition.params:
            response_field = request.get("validate_parameters", {}).get(name, name)
            observed = _cap_groups(profile, partition, raw, response_field)
            if not set(observed) <= set(values):
                raise IngestError(f"来源出现未配置的 {name} 值，无法验证拆分覆盖范围")
            for value in values:
                yield replace(partition, params={**partition.params, name: value},
                              expected_keys=observed.get(value, frozenset()))
            return

    categories = request.get("cap_category_values")
    if categories and "category" not in partition.params:
        observed = {category: keys for category, keys in _cap_groups(profile, partition, raw, "category").items()
                    if isinstance(category, str) and category.strip()}
        for category in dict.fromkeys([*observed, *categories]):
            yield replace(partition, params={**partition.params, "category": category},
                          expected_keys=observed.get(category, frozenset()))
        return

    dimensions = request.get("cap_observed_dimensions", ())
    if any(name not in partition.params for name in dimensions):
        rows = _validated_rows(profile, partition, raw, check_expected_rows=False)
        table = business_tables[profile.get("id") or profile["api_name"]]
        fields = list(table.c.keys())
        # A filtered first page can hide known quotes when it reaches the cap.
        # Pass those quotes down with the new sample for the next level to verify.
        candidates = partition.expected_rows.union(_projected_row(table, row) for row in rows)
        for name in dimensions:
            if name in partition.params:
                continue
            response_field = request.get("validate_parameters", {}).get(name, name)
            position = fields.index(response_field)
            observed = defaultdict(set)
            for row in candidates:
                value = row[position]
                if isinstance(value, str) and value.strip():
                    observed[value].add(row)
            if observed:
                if coverage_gaps is not None:
                    coverage_gaps.append(f"触顶样本只能确认已出现的 {name} 范围")
                for value, expected in sorted(observed.items()):
                    yield replace(partition, params={**partition.params, name: value},
                                  expected_rows=frozenset(expected))
                return

    if partition.code is None and request.get("cap_split"):
        code_param = request.get("cap_code_param", request.get("code_param", "ts_code"))
        if code_param in request["cap_split"]:
            date_source = request.get("date_cap_code_source")
            source = request.get("cap_code_source", request.get("code_source"))
            field = request.get("cap_code_source_field")
            sources = request.get("cap_code_sources", ())
            candidate_sources = request.get("cap_candidate_code_sources", ())
            source_exchange = request.get("cap_code_source_exchange")
            suffix = request.get("cap_code_suffix")
            dated_sources = {}
            if candidate_sources:
                values = []
                unavailable = []
                for source_id in candidate_sources:
                    try:
                        values.extend(universe(source_id))
                    except IngestCancelled:
                        raise
                    except IngestError:
                        unavailable.append(source_id)
                if coverage_gaps is not None:
                    coverage_gaps.append("候选标的名录无法证明全市场覆盖")
                    if unavailable:
                        coverage_gaps.append(f"尚无完整名录（{', '.join(unavailable)}）")
            elif source_exchange and partition.start:
                dated_sources = {
                    source_id: universe(source_id, exchange=source_exchange, listed_on=partition.start.date(), suffix=suffix)
                    for source_id in sources
                }
                values = list(dict.fromkeys(
                    code for codes in dated_sources.values() for code in codes
                ))
            elif date_source and dated_universe and partition.start:
                day = partition.start.date()
                if request.get("date_cap_include_historical_codes"):
                    values = dated_universe(date_source, day, field, include_history=True)
                    if source:
                        values = list(dict.fromkeys([*values, *universe(source)]))
                else:
                    values = dated_universe(date_source, day, field)
                if not values:
                    # An empty checkpoint passes the completeness check but lists
                    # nothing, so every sampled code would look like an outsider.
                    raise IngestError(f"{date_source} 的 {day.isoformat()} 标的目录为空，无法核验拆分覆盖范围，"
                                      f"请先重新采集该日 {date_source}")
            elif sources:
                values = list(dict.fromkeys(code for source_id in sources for code in universe(source_id)))
            elif source:
                values = universe(source, field) if field else universe(source)
            else:
                values = []
            supplement = request.get("cap_code_supplement")
            if supplement:
                supplement_field = request.get("cap_code_supplement_field")
                extra_codes = universe(supplement, supplement_field) if supplement_field else universe(supplement)
                values = list(dict.fromkeys([*values, *extra_codes]))
            observed = {}
            verify_rows = request.get("cap_verify_observed_rows", False)
            response_field = request.get("partition_code_field", profile.get("code_field"))
            if response_field and request.get("validate_code", True):
                observed = _cap_groups(profile, partition, raw, response_field, verify_rows=verify_rows)
                if profile.get("drop_conflict_fields"):
                    # A per-code retry may return just one of two conflicting
                    # bars in the day sample. Never let it pick a winner.
                    quarantined = {row[response_field] for row in raw} - observed.keys()
                    values = [code for code in values if code not in quarantined]
                outside = set(observed) - set(values)
                if outside and dated_sources and request.get("cap_recheck_contract_lifetimes"):
                    expanded_sources = {}
                    resolved = set()
                    for source_id in dated_sources:
                        complete_roster = universe(source_id, exchange=source_exchange, suffix=suffix)
                        matches = outside.intersection(complete_roster)
                        if matches:
                            expanded_sources[source_id] = complete_roster
                            resolved.update(matches)
                    if outside <= resolved:
                        # Listing dates are inconsistent with the observed data.
                        # Scan the complete directory for the affected sources.
                        dated_sources.update(expanded_sources)
                        values = list(dict.fromkeys(code for codes in dated_sources.values() for code in codes))
                        outside = set(observed) - set(values)
                if outside:
                    display_limit = 50 if profile.get("id") == "fina_mainbz" else 5
                    example = ", ".join(str(code)[:128] for code in sorted(outside, key=str)[:display_limit])
                    detail = f"名录外 {code_param} 共 {len(outside)} 个（{example}）"
                    # Optional outside codes are still fetched with the observed
                    # sample, but they are not required to certify the day.
                    optional_outside = request.get("cap_outside_optional")
                    if not optional_outside and (
                        not (candidate_sources or request.get("cap_include_observed")) or coverage_gaps is None
                    ):
                        raise IngestError(f"触顶样本含{detail}，无法验证拆分覆盖范围")
                    if coverage_gaps is not None and not optional_outside:
                        coverage_gaps.append(detail)
                    if not candidate_sources:
                        # The observed codes are valid selectors but do not
                        # establish that the list covers every code.
                        additional = observed
                        if suffix:
                            additional = [code for code in observed if isinstance(code, str) and code.endswith(suffix)]
                        values = list(dict.fromkeys([*additional, *values]))
            if candidate_sources:
                # The sample is saved separately. Recover codes missing from it
                # without re-querying every listing on each capped day.
                values = list(dict.fromkeys(code for code in values if code not in observed))
            for code in values:
                expected = observed.get(code, frozenset())
                yield replace(
                    partition,
                    params={**partition.params, code_param: code},
                    code=code,
                    api_name=request.get("split_api_name"),
                    expected_keys=expected if not verify_rows else partition.expected_keys,
                    expected_rows=expected if verify_rows else partition.expected_rows,
                )


def _cap_groups(profile, partition, raw, response_field, *, verify_rows=False):
    groups = defaultdict(set)
    keys = profile.get("key", ())
    table = business_tables[profile.get("id") or profile["api_name"]] if verify_rows else None
    # The children fetch these rows again and log their synthesized keys there.
    for row in _validated_rows(profile, partition, raw, fallback_events=False):
        value = row.get(response_field)
        if isinstance(value, (dict, list)):
            raise IngestError(f"来源字段 {response_field} 含非标量值，无法验证拆分覆盖范围")
        group = groups[value]
        if table is not None:
            group.add(_projected_row(table, row))
        elif keys:
            group.add(tuple(row[name] for name in keys))
    return {value: frozenset(group) for value, group in groups.items()}


def _projected_row(table, row):
    try:
        return tuple(project_fields(table, row).values())
    except BusinessFieldError as exc:
        raise IngestError(str(exc)) from exc


def _collapse_escaped_apostrophes(row, fields):
    """CCASS names sometimes repeat with a backslash before the apostrophe.

    INT'L and INT\\'L are the same name. Quantity fields are left untouched,
    so a real second security on the same code still fails the shard.
    """
    for field in fields:
        name = row.get(field)
        if isinstance(name, str) and "\\'" in name:
            row[field] = name.replace("\\'", "'")


def _ccass_name(value):
    return " ".join(unicodedata.normalize("NFKC", value).split())


def _merge_name_variants(profile, kept, row, fields):
    """Keep one row when two rows with one key differ only in name columns.

    The chosen spelling does not depend on row order, so a capped sample and
    its per-code child agree on it. Every other column must match exactly.
    """
    if set(kept) != set(row) or any(kept[name] != row[name] for name in kept if name not in fields):
        return False
    chosen = {}
    for field in fields:
        if kept.get(field) == row.get(field):
            continue
        names = [value for value in (kept.get(field), row.get(field)) if isinstance(value, str) and value.strip()]
        if not names:
            return False
        chosen[field] = min(_ccass_name(value) for value in names)
    if not chosen:
        return False
    dataset = profile.get("id") or profile.get("api_name")
    key = {name: kept.get(name) for name in profile.get("key", ())}
    key_text = ", ".join(f"{name}={value}" for name, value in key.items())
    for field, value in chosen.items():
        ops_log.emit(
            "data.name_merged", "INFO", kind="data",
            message=f"{dataset}（{key_text}）的 {field} 有两种写法，其余列相同，合并为一行："
                    f"{kept.get(field)!r} / {row.get(field)!r}，保留 {value!r}",
            detail={"dataset_id": dataset, "ts_code": kept.get("ts_code"), "trade_date": kept.get("trade_date"),
                    "key": key, "field": field, "names": [kept.get(field), row.get(field)], "kept": value},
        )
    kept.update(chosen)
    return True


def _fill_key_fallbacks(fallbacks, row):
    """Give rows without a key value a stable key built from another column.

    CCASS lists consenting Investor Participants by name with no participant
    ID. The prefix cannot occur in a real ID (one letter and five digits), and
    the normalized name keeps the key the same across days and split requests.
    Returns the filled key names, or None when a row has neither value and
    cannot be identified; the caller logs both.
    """
    filled = []
    for name, fallback in fallbacks.items():
        value = row.get(name)
        if isinstance(value, str) and value.strip():
            continue
        if value is not None and not isinstance(value, str):
            continue
        source = row.get(fallback["field"])
        label = _ccass_name(source).upper() if isinstance(source, str) else ""
        if not label:
            return None
        row[name] = fallback["prefix"] + label
        filled.append(name)
    return filled


KEY_FALLBACK_SAMPLES = 20


def _key_fallback_events(profile, partition, fallbacks, filled, unidentified):
    """One INFO per shard for synthesized keys, one WARN per row that could not be identified.

    Returns the checkpoint warning for dropped rows; synthesized keys are
    ordinary data and stay out of the checkpoint message.
    """
    dataset = profile.get("id") or profile.get("api_name")
    scope = ", ".join(f"{name}={value}" for name, value in partition.params.items())
    for name, rows in filled.items():
        fallback = fallbacks[name]
        samples = [{"ts_code": row.get("ts_code"), fallback["field"]: original, name: row[name]}
                   for row, original in rows[:KEY_FALLBACK_SAMPLES]]
        ops_log.emit(
            "data.key_fallback_filled", "INFO", kind="data",
            message=f"{dataset}（{scope}）有 {len(rows)} 行 {name} 为空，按 {fallback['field']} "
                    f"合成为 {fallback['prefix']}<名称>，照常入库",
            detail={"dataset_id": dataset, "params": dict(partition.params), "field": name,
                    "source_field": fallback["field"], "prefix": fallback["prefix"], "count": len(rows),
                    "ts_codes": sorted({row.get("ts_code") for row, _ in rows if row.get("ts_code")})[:KEY_FALLBACK_SAMPLES],
                    "samples": samples},
        )
    if not unidentified:
        return None
    columns = "、".join(dict.fromkeys(part for name, fallback in fallbacks.items()
                                      for part in (name, fallback["field"])))
    for row in unidentified:
        identity = {field: row.get(field) for field in profile.get("key", ()) if field not in fallbacks}
        ops_log.emit(
            "data.unidentified_row_dropped", "WARN", kind="data",
            message=f"{dataset} 有一行 {columns} 都为空，无法识别，不入库"
                    f"（{', '.join(f'{field}={value}' for field, value in identity.items())}）",
            detail={"dataset_id": dataset, "params": dict(partition.params), "row": dict(row)},
        )
    return f"已丢弃 {len(unidentified)} 行 {columns} 都为空、无法识别的记录（见运行日志 data.unidentified_row_dropped）"


def _conflict_fields(previous, row):
    missing = object()
    return {name for name in previous.keys() | row.keys() if previous.get(name, missing) != row.get(name, missing)}


def _same_key_conflict(keys, identity, previous, row):
    """Only key values and column names: the message lands in checkpoints and the ops log."""
    key_text = ", ".join(f"{name}={str(value)[:64]}" for name, value in zip(keys, identity))
    differing = sorted(_conflict_fields(previous, row))
    return f"同一分片内有内容不同且业务键相同的记录（{key_text}；不同字段：{', '.join(differing)}）"


def _dropped_key_warning(profile, keys, conflicts):
    """Drop every row of a conflicting key; keeping either one would be a guess.

    The checkpoint message carries key values and column names only. The ops
    log detail also has the source values, so an admin can tell which two
    securities the provider put under one code.
    """
    summaries = []
    for identity, rows in conflicts.items():
        reason = _same_key_conflict(keys, identity, rows[0], rows[1])
        summary = reason.removeprefix("同一分片内有内容不同且业务键相同的记录")
        summaries.append(summary)
        ops_log.emit(
            "data.key_conflict_dropped", "WARN", kind="data",
            message=f"{profile.get('id') or profile.get('api_name')} 业务键冲突，{len(rows)} 行都不入库{summary}",
            detail={"dataset_id": profile.get("id") or profile.get("api_name"),
                    "key": dict(zip(keys, identity)), "rows": [dict(row) for row in rows]},
        )
    shown = "、".join(summaries[:5])
    more = f" 等 {len(summaries)} 组" if len(summaries) > 5 else ""
    return f"已丢弃业务键冲突的记录{shown}{more}"


def _too_many_conflicts(profile, keys, conflicts, limit):
    """Many conflicting keys in one response mean the provider mislabeled a block of codes.

    Codes in that block that came back with only the wrong security's row
    look normal, so dropping the conflicts would still store bad rows and mark
    the day complete. The shard fails instead and is retried on the next run.
    """
    dataset = profile.get("id") or profile.get("api_name")
    summaries = [_same_key_conflict(keys, identity, rows[0], rows[1]).removeprefix("同一分片内有内容不同且业务键相同的记录")
                 for identity, rows in conflicts.items()]
    ops_log.emit(
        "data.key_conflicts_rejected", "WARN", kind="data",
        message=f"{dataset} 同一分片有 {len(conflicts)} 组业务键冲突，超过 {limit} 组，整片不入库",
        detail={"dataset_id": dataset, "limit": limit, "count": len(conflicts),
                "conflicts": [{"key": dict(zip(keys, identity)), "rows": [dict(row) for row in rows]}
                              for identity, rows in conflicts.items()]},
    )
    return (f"业务键冲突 {len(conflicts)} 组，超过 {limit} 组，疑似上游成段错配代码，整片不入库"
            f"{'、'.join(summaries[:3])} 等")


def _partition_id(profile: Mapping[str, Any], partition: Partition, scope: str) -> str:
    data = {
        "api_name": partition.api_name or profile["api_name"],
        "fields": profile.get("fields", []),
        "params": partition.params,
        "request_version": profile.get("request", {}).get("version", 1),
        "scope": scope,
    }
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _validated_rows(
    profile: Mapping[str, Any], partition: Partition, rows: Iterable[Mapping[str, Any]], *,
    check_expected_rows: bool = True, announce: bool = True, fallback_events: bool = True,
) -> list[dict[str, Any]]:
    request = profile.get("request", {})
    date_field = profile.get("date_field")
    code_field = request.get("partition_code_field", profile.get("code_field"))
    requested_codes = frozenset(partition.batch_codes or ((partition.code,) if partition.code else ()))
    injected = request.get("inject_params", {})
    end_exclusive = None
    if partition.end:
        end_exclusive = partition.end + (
            timedelta(microseconds=1) if partition.end.microsecond else SECOND
        )
    result = []
    keys = profile.get("key", [])
    required_fields = request.get("required_row_fields", ())
    key_fallbacks = profile.get("key_fallbacks", {})
    filled, unidentified = {}, []
    nullable_keys = set(profile.get("nullable_keys", ()))
    required_keys = set(keys) - nullable_keys
    optional_keys = nullable_keys.intersection(request.get("optional_response_fields", ()))
    versioned = profile.get("versioned") or profile.get("revision_field")
    retain_conflicts = profile.get("retain_conflicting_rows", False)
    drop_conflicts = profile.get("drop_conflicting_keys", False)
    allowed_differences = profile.get("drop_conflict_fields")
    conflicts = {}
    name_fields = tuple(profile.get("merge_name_variants", ()))
    dimension_names = [*request.get("cap_dimensions", {}), *request.get("cap_observed_dimensions", ())]
    selectors = {name: name for name in dimension_names} | request.get("validate_parameters", {})
    if request.get("cap_category_values"):
        selectors = {"market": "market", "category": "category", **selectors}
    filters = [(name, response_field, partition.params[name]) for name, response_field in selectors.items()
               if name in partition.params]
    by_identity = {}
    for original in rows:
        row = dict(original)
        for name, alternate in request.get("field_aliases", {}).items():
            if name not in row and alternate in row:
                row[name] = row[alternate]
        for name, param in injected.items():
            if param not in partition.params:
                raise IngestError(f"无法从分片参数补齐字段 {name}")
            row.setdefault(name, partition.params[param])
        for name in optional_keys:
            value = row.get(name)
            if value is None or (isinstance(value, str) and not value.strip()):
                row[name] = None
        if name_fields:
            # Before the key fallback, so an IP: key does not depend on the escaping.
            _collapse_escaped_apostrophes(row, name_fields)
        if key_fallbacks:
            originals = {name: original.get(fallback["field"]) for name, fallback in key_fallbacks.items()}
            names = _fill_key_fallbacks(key_fallbacks, row)
            if names is None:
                unidentified.append(dict(original))
                continue
            for name in names:
                filled.setdefault(name, []).append((row, originals[name]))
        missing_keys = [name for name in keys if name not in row or (
            name in required_keys and row[name] in (None, "")
        )]
        if missing_keys:
            raise IngestError(f"来源记录缺少业务键 {', '.join(missing_keys)}")
        missing_fields = [name for name in required_fields if row.get(name) in (None, "")
                          or isinstance(row[name], (dict, list))
                          or not str(row[name]).strip()]
        if missing_fields:
            raise IngestError(f"来源记录缺少有效字段 {', '.join(missing_fields)}")
        if request.get("validate_code", True) and requested_codes and code_field:
            code = row.get(code_field)
            if not isinstance(code, str) or code not in requested_codes:
                raise IngestError("来源返回了分片标的以外的记录")
        for name, response_field, value in filters:
            if row.get(response_field) != value:
                raise IngestError(f"来源返回了 {name}={value} 筛选范围以外的记录")
        if request.get("validate_date", True) and date_field and partition.start and end_exclusive:
            try:
                when = _source_datetime(row.get(date_field))
            except ValueError:
                raise IngestError(f"无法解析来源日期字段 {date_field}") from None
            if not partition.start <= when < end_exclusive:
                if request.get("clip_out_of_window"):
                    continue
                raise PartitionDateMismatch(f"来源返回了分片日期以外的记录（{date_field}）")
        if keys and (not versioned or retain_conflicts):
            identity = tuple(row[name] for name in keys)
            if any(isinstance(value, (dict, list)) for value in identity):
                raise IngestError("来源业务键出现非标量字段")
            if not retain_conflicts and all(value not in (None, "") for value in identity):
                previous = by_identity.setdefault(identity, row)
                if previous != row:
                    if name_fields and _merge_name_variants(profile, previous, row, name_fields):
                        continue
                    if not drop_conflicts or (allowed_differences is not None and
                                              not _conflict_fields(previous, row).issubset(allowed_differences)):
                        raise IngestError(_same_key_conflict(keys, identity, previous, row))
                    conflicts.setdefault(identity, [dict(previous)]).append(row)
                    continue
        result.append(row)
    warnings = ()
    conflict_limit = profile.get("max_conflicting_keys")
    if conflict_limit is not None and len(conflicts) > conflict_limit:
        raise IngestError(_too_many_conflicts(profile, keys, conflicts, conflict_limit))
    if conflicts:
        result = [row for row in result if tuple(row[name] for name in keys) not in conflicts]
        if announce:
            warnings = (_dropped_key_warning(profile, keys, conflicts),)
    if not result and request.get("require_nonempty"):
        raise IngestError("来源返回空名录，无法核验标的范围，请重试")
    # A capped sample can hold one row of a key whose other row sits past the
    # cap. Once the child sees both, that key is dropped and no longer expected.
    expected_keys = partition.expected_keys.difference(conflicts)
    if expected_keys and not expected_keys.issubset(tuple(row[name] for name in keys) for row in result):
        raise IngestError("子分片缺少上限响应中已出现的记录，无法核验完整性")
    if check_expected_rows and partition.expected_rows:
        table = business_tables[profile.get("id") or profile["api_name"]]
        expected_rows = partition.expected_rows
        if conflicts:
            columns = list(table.c.keys())
            positions = [columns.index(name) for name in keys]
            dropped = {tuple(_projected_row(table, row)[index] for index in positions)
                       for rows in conflicts.values() for row in rows}
            expected_rows = {row for row in expected_rows if tuple(row[index] for index in positions) not in dropped}
        if not expected_rows.issubset(_projected_row(table, row) for row in result):
            raise IngestError("子分片缺少上限响应中已出现的记录，无法核验完整性")
    if announce and fallback_events and (filled or unidentified):
        kept = {id(row) for row in result}
        filled = {name: [item for item in rows if id(item[0]) in kept] for name, rows in filled.items()}
        dropped = _key_fallback_events(profile, partition, key_fallbacks,
                                       {name: rows for name, rows in filled.items() if rows}, unidentified)
        if dropped:
            warnings = (*warnings, dropped)
    return SourceRows(result, warnings) if warnings else result


def _fetch_partition(
    client: Any,
    profile: Mapping[str, Any],
    params: Mapping[str, Any],
    cancelled: Cancelled | None,
) -> list[dict[str, Any]]:
    pagination = profile.get("request", {}).get("pagination")
    if not pagination:
        return client.query(profile, params, cancelled=cancelled)
    return _collect_pages(client, profile, params, pagination, cancelled)


def _page_fingerprints(rows):
    try:
        return [hashlib.sha256(json_text(dict(row)).encode()).digest() for row in rows]
    except (TypeError, ValueError):
        raise PaginationError("来源记录无法生成分页校验指纹") from None


def _collect_pages(client, profile, params, pagination, cancelled, *, capped_first=None, confirming=False):
    configured = pagination["page_size"]
    size = min(configured, profile.get("row_limit") or configured)
    max_response_size = max(size, pagination.get("observed_page_size", size))
    overlap = min(pagination.get("overlap", 2), size - 1)
    if overlap < 1:
        raise PaginationError("分页参数无法校验相邻批次边界")
    offset = pagination.get("initial_offset", 0)
    offset_name = pagination.get("offset_param", "offset")
    limit_name = pagination.get("limit_param", "limit")
    verify_end = pagination.get("verify_end", False)

    def fetch(position):
        _check_cancelled(cancelled)
        page = client.query(profile, {**params, offset_name: position, limit_name: size}, cancelled=cancelled)
        _check_cancelled(cancelled)
        if len(page) > max_response_size:
            raise PaginationError(f"分页 {offset_name}={position} 返回 {len(page)} 行，超过可核验的 {max_response_size} 行")
        return page

    rows = list(fetch(offset) if capped_first is None else capped_first)
    if len(rows) < size:
        if rows and pagination.get("verify_first_short_page") and fetch(offset + len(rows)):
            raise PaginationError("首个短页之后仍有记录，无法核验分页末尾")
        return rows
    previous = _page_fingerprints(rows)
    seen = set(previous)
    for page_number in range(1, pagination.get("max_pages", 1000)):
        position = offset + len(rows) - overlap
        page = fetch(position)
        markers = _page_fingerprints(page)
        if len(markers) < overlap or markers[:overlap] != previous[-overlap:]:
            raise PaginationError(f"分页 {offset_name}={position} 未接上前页边界，无法核验分页")
        fresh = set(markers[overlap:]) - seen
        if (not confirming and not fresh
                and (len(page) >= size or (capped_first is not None and page_number == 1 and not verify_end))):
            raise PaginationError(f"分页 {offset_name}={position} 未提供可核验的新记录，无法核验分页")
        rows.extend(page[overlap:])
        if len(page) < size:
            if verify_end and fetch(offset + len(rows)):
                raise PaginationError("短页之后仍有记录，无法核验分页末尾")
            return rows
        seen.update(fresh)
        previous = markers
    raise PaginationError("达到分页安全上限，无法核验完整性")


def _verified_explicit_capped_pages(client, profile, partition, first_page, cancelled):
    """Prove explicit offset semantics without assuming the unpaged sample's order."""
    def fetch(offset, limit):
        _check_cancelled(cancelled)
        rows = client.query(profile, {**partition.params, "offset": offset, "limit": limit}, cancelled=cancelled)
        _check_cancelled(cancelled)
        return rows

    request = profile["request"]
    cap = profile["row_limit"]
    confirm_repeats = request.get("confirm_repeated_pagination_rows", False)
    # Some providers order tied rows differently for different limits, so a
    # short head probe never matches the first full page. Probe offsets with
    # the page size the walk uses and take the matching probe as that page.
    full_page_probe = request.get("capped_pagination_full_page_probe", False)
    probes = {}

    def probe(offset, limit):
        rows = fetch(offset, limit)
        probes[offset] = rows
        return _page_fingerprints(rows)

    def request_must_stop(error):
        if error.retryable or error.status == "blocked" or error.network_unavailable or error.invalid_token:
            return True
        if not error.stop_dataset:
            return False
        if not request.get("capped_pagination_fallback_to_split"):
            return True
        message = str(error).casefold()
        pagination_rejected = re.search(r"\b(?:offset|limit)\b|分页", message) and any(
            term in message for term in ("参数", "不支持", "unsupported", "unknown", "invalid")
        )
        return not pagination_rejected

    head_size = cap if full_page_probe else min(2, cap)
    try:
        zero = probe(0, head_size)
    except RequestError as exc:
        if request_must_stop(exc):
            raise
        zero = []
    try:
        one = probe(1, head_size)
        if confirm_repeats and len(zero) > 1 and len(one) > 1 and zero[0] == zero[1] == one[0] == one[1]:
            # Identical leading records can make a zero-based source look
            # like offset 0 was clamped to 1. Look for a distinct witness.
            head_size = max(head_size, min(32, cap))
            if len(zero) < head_size or len(one) < head_size:
                zero = probe(0, head_size)
                one = probe(1, head_size)
            if zero[:head_size] == one[:head_size] and len(set(zero[:head_size])) < 2:
                raise PaginationError("分页开头的重复记录无法判定起始偏移")
        shifted = zero[1:head_size]
        if one and (not zero or zero[:head_size] == one[:head_size]):
            offset, head = 1, one
        elif shifted and shifted == one[:len(shifted)]:
            offset, head = 0, zero
        else:
            raise PaginationError("起始偏移未验证，接口可能忽略 offset")

        initial = probes[offset] if full_page_probe else fetch(offset, cap)
        observed_ceiling = max(cap, len(first_page))
        if len(initial) > observed_ceiling:
            raise PaginationError(f"分页首批返回 {len(initial)} 行，超过本次采用的响应上界 {observed_ceiling} 行")
        if len(initial) <= 1 or _page_fingerprints(initial[:len(head)]) != head:
            raise PaginationError("分页首批没有复现已核验的起始记录")
        # The endpoint may honor offsets while returning more than the
        # requested limit. Bound subsequent batches by the first explicit page.
        options = {
            "page_size": len(initial), "observed_page_size": len(initial),
            "max_pages": request.get("capped_pagination_max_pages", 101),
            "initial_offset": offset, "verify_end": True,
        }
        rows = _collect_pages(client, profile, partition.params, options, cancelled, capped_first=initial)
        _validated_rows(profile, partition, rows, announce=False)
        markers = _page_fingerprints(rows)
        counts = Counter(markers)
        if Counter(_page_fingerprints(first_page)) - counts:
            raise PaginationError("分页缺少触顶样本中的已知记录")
        # Replaying a sample that stopped on the configured cap does not prove
        # the day. A response already longer than that cap, reproduced in full
        # by a walk that has ended, is the whole day; splitting it by code
        # only leaves capped children unfinished.
        oversize_complete = (
            request.get("cap_verified_oversize_completes")
            and len(first_page) > cap
            and len(rows) == len(first_page)
        )
        if len(rows) <= len(first_page) and not oversize_complete:
            raise PaginationError(NO_ROWS_BEYOND_PAGINATION_SAMPLE)
        if len(counts) != len(rows):
            size = min(len(initial), cap)
            if size < 3 or not confirm_repeats:
                raise PaginationError("分页含重复来源记录")
            # Re-read the first page and move the page boundaries. Identical
            # raw rows can be genuine only when their positions are repeatable.
            alternate_overlap = 1 if size == 3 else min(7, size - 1)
            try:
                repeated = _collect_pages(client, profile, partition.params,
                                          options | {"overlap": alternate_overlap}, cancelled, confirming=True)
            except PaginationError as exc:
                raise PaginationError(f"重复记录的交叉分页未通过核验（{exc}）") from exc
            if _page_fingerprints(repeated) != markers:
                raise PaginationError("重复记录的两轮分页结果不一致")
    except RequestError as exc:
        if request_must_stop(exc):
            raise
        raise PaginationError(f"接口拒绝分页请求（{exc}）") from exc
    except IngestError as exc:
        if isinstance(exc, (PaginationError, IngestCancelled)):
            raise
        raise PaginationError(f"分页记录校验失败（{exc}）") from exc
    return rows


def _verified_explicit_date_pages(client, profile, partition, first_page, cancelled):
    try:
        return _verified_explicit_capped_pages(client, profile, partition, first_page, cancelled)
    except PaginationError as exc:
        request = profile["request"]
        if not request.get("capped_pagination_date_range", True):
            raise
        params = dict(partition.params)
        day = params.pop(request.get("date_param", "trade_date"), None)
        if not day:
            raise
        # Retry the same day through the documented range selector without
        # changing the partition or its persisted checkpoint.
        params.update({request.get("start_param", "start_date"): day,
                       request.get("end_param", "end_date"): day})
        try:
            return _verified_explicit_capped_pages(client, profile, replace(partition, params=params),
                                                   first_page, cancelled)
        except PaginationError:
            raise exc from None


def _verified_capped_pages(client, profile, partition, first_page, cancelled):
    request = profile["request"]
    if (request.get("cap_prefer_date_split") and partition.start is not None
            and partition.end is not None and partition.start.date() < partition.end.date()):
        return None
    explicit = request.get("verify_explicit_capped_pagination")
    if explicit and not request.get("capped_pagination_prefer_implicit"):
        return _verified_explicit_date_pages(client, profile, partition, first_page, cancelled)
    for initial_offset in request.get("capped_pagination_offsets", (0,)):
        options = {"page_size": profile["row_limit"], "max_pages": 101, "initial_offset": initial_offset}
        if request.get("capped_pagination_observed_size"):
            # Some responses exceed the documented cap. Accept only the
            # observed size, while requiring a short page below the cap.
            options["observed_page_size"] = len(first_page)
        try:
            rows = _collect_pages(client, profile, partition.params, options, cancelled, capped_first=first_page)
        except RequestError as exc:
            if exc.retryable or exc.status == "blocked" or exc.network_unavailable:
                raise
            break
        except PaginationError:
            continue
        try:
            _validated_rows(profile, partition, rows, announce=False)
        except IngestError:
            if profile.get("drop_conflict_fields"):
                # Verified pages exposed a disallowed conflict or invalid
                # bar. Splitting the first page could hide it on a retry.
                raise
            continue
        return rows
    if explicit:
        try:
            return _verified_explicit_date_pages(client, profile, partition, first_page, cancelled)
        except PaginationError:
            # A documented complete directory can still prove the split.
            return None
    return None


@dataclass
class DatasetProgress:
    dataset_id: str
    callback: Progress | None = field(repr=False)
    planned: int | None = None
    completed: int = 0
    skipped: int = 0
    failed: int = 0
    rows: int = 0
    status: str = "running"
    message: str | None = None
    empty_partitions: int = 0
    split_partitions: int = 0
    retired_partitions: int = 0
    storage_seconds: float = 0.0
    client_metrics: Mapping[str, int | float] = field(default_factory=dict, repr=False)
    fund: FundQuality | None = field(default=None, repr=False)
    _baseline: dict[str, int | float] = field(default_factory=dict, init=False, repr=False)
    _started: float = field(default_factory=time.monotonic, init=False, repr=False)

    def __post_init__(self):
        self._baseline = dict(self.client_metrics)

    def emit(self, event: str, *, _error: BaseException | None = None, _trace: Mapping[str, Any] | None = None,
             **details: Any) -> None:
        if self.callback:
            self.callback({"event": event, **self.summary(), **details})
        if event == "partition_progress" and details.get("partition_status") != "skipped":
            self._log_partition(details, _error, _trace or {})

    def _log_partition(self, details, error, trace):
        status = details.get("partition_status")
        level = PARTITION_LOG_LEVELS.get(status, "DEBUG")
        fields = {
            "kind": "partition", "dataset_id": self.dataset_id, "partition_id": details.get("partition_id"),
            "partition_params": details.get("params"), "status": status, "rows_written": details.get("row_count"),
            "phase": "split" if status == "split" else "write" if status in {"complete", "empty", "partial"} else "fetch",
            "message": details.get("message"),
        }
        fields.update({key: value for key, value in trace.items() if value is not None})
        event = f"partition.{status}"
        if error is not None:
            fields.update(ops_log.error_fields(error))
            if fields.get("error_code") in {"storage_transient", "storage_fatal"}:
                event, level, fields["phase"] = "partition.write_failed", "ERROR", "write"
        ops_log.emit(event, level, **fields)

    def summary(self) -> dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "status": self.status,
            "planned": self.planned,
            "completed": self.completed,
            "skipped": self.skipped,
            "failed": self.failed,
            "rows": self.rows,
            "message": self.message,
            "metrics": {
                **{name: round(value - self._baseline.get(name, 0), 3) for name, value in self.client_metrics.items()},
                "elapsed_seconds": round(time.monotonic() - self._started, 3),
                "storage_seconds": round(self.storage_seconds, 3),
                "empty_partitions": self.empty_partitions, "split_partitions": self.split_partitions,
                "retired_partitions": self.retired_partitions,
                **(self.fund.metrics() if self.fund else {}),
            },
        }

    def set_planned(self, count: int) -> None:
        self.planned = count
        self.emit("plan_ready")


@dataclass
class _RunLimits:
    max_partitions: int | None
    attempted: int = 0
    _lock: Any = field(default_factory=Lock, repr=False)

    def use_partition(self) -> None:
        with self._lock:
            if self.max_partitions is not None and self.attempted >= self.max_partitions:
                raise IngestCancelled("已达到本次运行的分片上限，可再次运行以继续")
            self.attempted += 1


@dataclass
class _FetchedPartition:
    raw: list[dict[str, Any]]
    rows: list[dict[str, Any]]
    capped: bool
    paginated: bool
    verification_error: RequestError | None = None
    probe_needs_daily: bool = False
    incomplete_reason: str | None = None
    pagination_error: str | None = None
    partial_rows: list[dict[str, Any]] | None = None
    # Streamed SEC datasets write each batch before the next download. The
    # checkpoint then records these counts without reading the whole day back.
    written_source_count: int | None = None
    written_row_count: int | None = None
    warnings: tuple[str, ...] = ()
    audit_batches: list[dict[str, Any]] | None = None
    confirmed_empty: bool = False
    retired_board: bool = False


def _verified_fund_history(client, profile, selectors, cancelled):
    """Check pagination on the documented fund-only request before using its coverage."""
    def probe(offset):
        _check_cancelled(cancelled)
        rows = client.query(profile, {**selectors, "offset": offset, "limit": 1}, cancelled=cancelled)
        _check_cancelled(cancelled)
        return rows

    try:
        _check_cancelled(cancelled)
        unpaged = client.query(profile, selectors, cancelled=cancelled)
        _check_cancelled(cancelled)
        if len(unpaged) < 2 or unpaged[0] == unpaged[1]:
            return None
        witnesses = set(_page_fingerprints(unpaged))
    except RequestError as exc:
        if exc.retryable or exc.status == "blocked" or exc.network_unavailable:
            raise
        return None
    except PaginationError:
        return None

    for first in (0, 1):
        try:
            head = probe(first)
            if head != unpaged[:1] or probe(first + 1) != unpaged[1:2]:
                continue
            page_size = min(500, profile.get("row_limit") or 500)
            rows = _collect_pages(client, profile, selectors, {
                "page_size": page_size, "initial_offset": first, "max_pages": 100,
            }, cancelled)
            if (rows[:2] == unpaged[:2] and witnesses.issubset(_page_fingerprints(rows))
                    and not probe(first + len(rows))):
                return rows
        except RequestError as exc:
            if exc.retryable or exc.status == "blocked" or exc.network_unavailable:
                raise
            continue
        except PaginationError:
            continue
    return None


def _verified_report_days(client, profile, partition, sample, selectors, observed, irregular_day, table, cancelled):
    """Use exact report-date bounds only after they reproduce witnessed rows."""
    request = profile["request"]
    first, last = partition.start.date(), partition.end.date()
    if (last - first).days >= 91:
        return None
    start_param = request.get("start_param", "start_date")
    end_param = request.get("end_param", "end_date")
    cache = {}

    def fetch(day):
        if day in cache:
            return cache[day]
        stamp = day.strftime("%Y%m%d")
        exact = replace(sample, params={**selectors, start_param: stamp, end_param: stamp},
                        start=datetime.combine(day, time_of_day.min), end=datetime.combine(day, time_of_day.max))
        _check_cancelled(cancelled)
        raw = _fetch_partition(client, profile, exact.params, cancelled)
        _check_cancelled(cancelled)
        if profile.get("row_limit") is not None and len(raw) >= profile["row_limit"]:
            raise IngestError("单日报告期响应达到请求上限")
        rows = _validated_rows(profile, exact, raw)
        if not observed.get(day, set()).issubset(_projected_row(table, row) for row in rows):
            raise IngestError("单日报告期响应缺少已知记录")
        cache[day] = rows
        return rows

    # Probe both bounds and confirm that non-quarter dates can be selected.
    controls = {min(observed), max(observed), irregular_day}
    if len(controls) == 1:
        controls.add(min(controls) - DAY)
    try:
        for day in sorted(controls):
            fetch(day)
        return [row for offset in range((last - first).days + 1)
                for row in fetch(first + timedelta(days=offset))]
    except RequestError as exc:
        if exc.retryable or exc.status == "blocked" or exc.network_unavailable:
            raise
    except IngestError:
        pass
    return None


def _fetch_report_periods(client, profile, partition, raw, cancelled):
    """Recover a report-date window after the provider returned an out-of-range row."""
    request = profile["request"]
    assert partition.start is not None and partition.end is not None
    start, end = partition.start.date(), partition.end.date()
    date_field = profile["date_field"]
    table = business_tables[profile.get("id") or profile["api_name"]]
    sample = replace(partition, start=None, end=None, expected_keys=frozenset(), expected_rows=frozenset())
    observed = defaultdict(set)
    inside = []
    announcements = set()
    irregular_day = None
    for row in _validated_rows(profile, sample, raw):
        try:
            reporting_day = _source_datetime(row.get(date_field)).date()
        except ValueError:
            raise IngestError(f"无法解析来源日期字段 {date_field}") from None
        observed[reporting_day].add(_projected_row(table, row))
        quarter_end = _next_period(_period_floor(reporting_day, "quarter"), "quarter") - DAY == reporting_day
        if not quarter_end and irregular_day is None:
            irregular_day = reporting_day
        if start <= reporting_day <= end:
            inside.append(row)
            if not quarter_end:
                try:
                    announced = _date(row.get("ann_date"))
                except (ValueError, TypeError):
                    continue
                announcements.add(announced.strftime("%Y%m%d"))
    periods = [last for _, last in _dates(None, {"unit": "quarter"}, start, end, "history")]
    range_parameters = {request.get("start_param", "start_date"), request.get("end_param", "end_date")}
    selectors = {name: value for name, value in partition.params.items() if name not in range_parameters}

    def fetch_period(day):
        stamp = day.strftime("%Y%m%d")
        exact = replace(sample, params={**selectors, request["fallback_report_period"]: stamp},
                        start=datetime.combine(day, time_of_day.min), end=datetime.combine(day, time_of_day.max))
        _check_cancelled(cancelled)
        response = _fetch_partition(client, profile, exact.params, cancelled)
        _check_cancelled(cancelled)
        cap = profile.get("row_limit")
        if cap and len(response) >= cap and not request.get("pagination"):
            raise IngestError(f"报告期 {stamp} 达到单次行数上限 {cap}，无法核验覆盖范围")
        try:
            rows = _validated_rows(profile, exact, response)
        except PartitionDateMismatch:
            raise IngestError(f"按报告期 {stamp} 请求仍返回了分片日期以外的记录（{date_field}）") from None
        if not observed.get(day, set()).issubset(_projected_row(table, row) for row in rows):
            raise IngestError(f"报告期 {stamp} 缺少原分片已返回的记录，无法核验覆盖范围")
        return rows

    if irregular_day is not None:
        try:
            full = _verified_fund_history(client, profile, selectors, cancelled)
            if full is not None:
                try:
                    verified = _validated_rows(profile, sample, full)
                    witnesses = set().union(*observed.values())
                    if witnesses.issubset(_projected_row(table, row) for row in verified):
                        recovered = [row for row in verified if start <= _source_datetime(row.get(date_field)).date() <= end]
                        return _FetchedPartition(recovered, _validated_rows(profile, partition, recovered), False, True)
                except (IngestError, ValueError):
                    pass
            recovered = _verified_report_days(client, profile, partition, sample, selectors, observed, irregular_day,
                                              table, cancelled)
            if recovered is not None:
                return _FetchedPartition(recovered, _validated_rows(profile, partition, recovered), False, False)
        except RequestError as exc:
            return _FetchedPartition(inside, [], False, False, verification_error=exc,
                                     incomplete_reason="基金持仓报告期核验遇到接口异常，覆盖范围待核验")
        # Documented period values are quarter ends. Observed exceptional dates
        # can be saved and used to look up their announcements, but do not define
        # a complete reporting calendar.
        def fetch_announcement(stamp):
            exact = replace(sample, params={**selectors, "ann_date": stamp})
            _check_cancelled(cancelled)
            response = _fetch_partition(client, profile, exact.params, cancelled)
            _check_cancelled(cancelled)
            rows = _validated_rows(profile, exact, response)
            try:
                if any(_date(row.get("ann_date")).strftime("%Y%m%d") != stamp for row in rows):
                    raise IngestError("来源未按公告日期筛选基金持仓")
                return [row for row in rows if start <= _source_datetime(row.get(date_field)).date() <= end]
            except (ValueError, TypeError):
                raise IngestError("来源返回了无效的基金持仓日期") from None

        checks = [(fetch_period, day) for day in periods]
        checks.extend((fetch_announcement, stamp) for stamp in sorted(announcements))
        recovered = {_projected_row(table, row): row for row in inside}
        error = None
        for fetch, value in checks:
            try:
                recovered.update((_projected_row(table, row), row) for row in fetch(value))
            except IngestCancelled:
                raise
            except RequestError as exc:
                if exc.retryable or exc.status == "blocked" or exc.network_unavailable:
                    error = exc
                    break
            except IngestError:
                continue
        reason = "原分片含有非季度末的报告日期，完整覆盖待核验"
        if recovered:
            reason += "，已保留可核验持仓"
        return _FetchedPartition(list(recovered.values()), [], False, False, verification_error=error,
                                 incomplete_reason=reason)

    recovered = [row for day in periods for row in fetch_period(day)]
    if periods and not recovered:
        # Verify the period selector against an observed report before accepting
        # an otherwise uncorroborated empty response for the requested window.
        fetch_period(max(observed))
    return _FetchedPartition(recovered, _validated_rows(profile, partition, recovered), False,
                             bool(request.get("pagination")))


def probe_factor_cross_section(client, profile, factor_name: str, trade_date: str) -> dict[str, Any]:
    """Check one factor-day request without reading or writing local data."""
    name = factor_name.strip()
    if not name:
        raise ValueError("请输入因子名称")
    day = _date(trade_date)
    stamp = day.strftime("%Y%m%d")
    profile = profile_for_mode(profile, "incremental")
    params = {"factor_name": name, "trade_date": stamp}
    partition = Partition(params, datetime.combine(day, time_of_day.min),
                          datetime.combine(day, time_of_day.max), name)
    rows = _validated_rows(profile, partition, client.query(profile, params))
    stocks = len({row["ts_code"] for row in rows})
    if stocks < 2:
        raise IngestError("试取未返回多个证券的因子横截面，请使用已更新的交易日和有数据的因子")
    limit = profile["row_limit"]
    return {"factor_name": name, "trade_date": stamp, "rows": len(rows), "stocks": stocks,
            "row_limit": limit, "capped": len(rows) >= limit}


def _sec_batches(client, profile, params, cancelled, *, only=None):
    if profile.get("api_name") not in STREAMED_SEC_DATASETS:
        return None
    client = getattr(client, "official", None) or client
    iterate = getattr(client, "iter_sec_batches", None)
    if not callable(iterate):
        return None
    return iterate(profile, params, cancelled=cancelled, **({"only": only} if only is not None else {}))


def fetch_streamed_batch(client, profile, partition, batch, cancelled):
    """Read one company or filing of a streamed SEC partition for approved repair."""
    _check_cancelled(cancelled)
    batches = _sec_batches(client, profile, partition.params, cancelled, only=batch)
    if batches is None:
        raise IngestError("该数据集不支持按批修复，请重新走查")
    raw = [row for _key, rows in batches for row in rows]
    _check_cancelled(cancelled)
    return _FetchedPartition(raw, _validated_rows(profile, partition, raw), False, False)


def _valid_share(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return False
    return number.is_finite() and number >= 0


def fetch_validated_partition(client, profile, partition, cancelled):
    """Use the same validation and cap rules in collection and approved repair."""
    _check_cancelled(cancelled)
    request_profile = {**profile, "api_name": partition.api_name} if partition.api_name else profile
    request = profile["request"]
    cap = profile.get("row_limit")
    paginated = bool(request.get("pagination"))
    pagination_error = None
    if profile.get("fund_module"):
        from .fund_identity import map_subjects, require_role
        if not profile.get("_fund_roles") or not profile.get("offline_enabled", True):
            raise IngestError("基金采集未启用或主档未核验")
        if request["strategy"] != "snapshot":
            code = partition.params.get("ts_code")
            require_role(profile, code)
            if partition.code != code:
                raise IngestError("基金分片与代码参数不一致")
    raw = _fetch_partition(client, request_profile, partition.params, cancelled)
    _check_cancelled(cancelled)
    sample = map_subjects(profile, raw) if profile.get("fund_module") else raw
    pending = getattr(sample, "pending", None) if profile.get("fund_module") in ("disclosure", "people") else None
    if profile.get("versioned_snapshot") and not (pending and not sample):
        versions = {(r.get("observed_date"), r.get("snapshot_id")) for r in raw}
        if len(versions) != 1 or not all(next(iter(versions))):
            raise IngestError("单基金快照缺少完整的同日同版本观测组")
    is_fund_snapshot = profile.get("fund_module") and request["strategy"] == "code_snapshot"
    warnings = getattr(sample, "warnings", ())
    if pending and request["strategy"] in SNAPSHOT_STRATEGIES and sample:
        raise IngestError("待核快照不能发布部分记录，保留上一批")
    if (profile.get("replace_snapshot") or is_fund_snapshot) and not sample and not pending:
        reason = "；".join(warnings) or "基金快照没有可核验的完整结果"
        raise IngestError(f"{reason}，保留上一批")
    capped = bool(cap and len(raw) >= cap and not paginated)
    if capped and partition.batch_codes:
        raise IngestError(f"批量代码分片达到单次行数上限 {cap}，无法核验代码筛选和覆盖")
    if capped and request.get("verify_capped_pagination"):
        try:
            verified = _verified_capped_pages(client, request_profile, partition, raw, cancelled)
        except RequestError as exc:
            if request.get("retain_capped_rows"):
                return _FetchedPartition(raw, [], True, False, verification_error=exc)
            raise
        except PaginationError as exc:
            verified, pagination_error = None, str(exc)
        if verified is not None:
            raw, capped, paginated = verified, False, True
    if request.get("retain_rows_with_valid_source_date"):
        field = profile["date_field"]
        cleaned = _rows_with_valid_source_day(raw, field)
        invalid = len(raw) - len(cleaned)
        if invalid:
            # Check the usable records' actual scope without demanding a complete set.
            scope = replace(partition, expected_keys=frozenset(), expected_rows=frozenset())
            partial_rows = _validated_rows(profile, scope, cleaned)
            selectors = ", ".join(f"{name}={value}" for name, value in partition.params.items())
            cap_note = f"，原始响应达到单次行数上限 {cap}" if capped else ""
            reason = f"{field} 缺失或无法解析（{selectors}，{invalid} 条）{cap_note}，分片待补采"
            return _FetchedPartition(raw, [], capped, paginated, incomplete_reason=reason, partial_rows=partial_rows)
        raw = cleaned
    try:
        # Other adapters can replace raw during pagination or date validation above.
        rows = [] if capped else _validated_rows(profile, partition, sample if profile.get("fund_module") else raw)
        if profile.get("id") == "fund_share_otc":
            # Filter only after checking the complete cross-market page walk.
            if any(not re.fullmatch(r"[0-9]{6}\.(OF|SH|SZ)", str(row["ts_code"])) for row in rows):
                raise IngestError("份额响应含无法核实市场的基金代码")
            if len({row["ts_code"] for row in rows}) != len(rows):
                raise IngestError("份额日分片中出现重复基金，无法核实分页完整性")
            rows = [row for row in rows if re.fullmatch(r"[0-9]{6}\.OF", row["ts_code"])]
            if any(not _valid_share(row.get("fd_share")) for row in rows):
                raise IngestError("场外份额不是非负有限万份数")
    except PartitionDateMismatch:
        if not request.get("fallback_report_period"):
            raise
        return _fetch_report_periods(client, request_profile, partition, raw, cancelled)
    warnings = (*warnings, *getattr(rows, "warnings", ()))
    if partition.control_codes:
        code_field = request.get("partition_code_field", profile.get("code_field"))
        rows = [row for row in rows if row[code_field] not in partition.control_codes]
    if pending and not capped:
        return _FetchedPartition(raw, rows, False, paginated, incomplete_reason=pending, partial_rows=rows)
    return _FetchedPartition(raw, rows, capped, paginated, pagination_error=pagination_error, warnings=warnings)


class _DatasetPull:
    def __init__(
        self,
        store: Any,
        client: Any,
        profile: Mapping[str, Any],
        universe: Universe,
        scope: str,
        meter: DatasetProgress,
        limits: _RunLimits,
        cancelled: Cancelled | None,
        dated_universe: DatedUniverse | None = None,
        auditor=None,
        force_refresh=False,
        snapshot_release=None,
        snapshot_observed_at=None,
        current_membership_observed_at=None,
        current_membership_counts=None,
        membership_recheck=False,
        membership_day=None,
    ) -> None:
        self.store = store
        self.client = client
        self.profile = profile
        self.universe = universe
        self.scope = scope
        self.meter = meter
        self.limits = limits
        self.cancelled = cancelled
        self.dated_universe = dated_universe
        self.auditor = auditor
        self.force_refresh = force_refresh
        self.snapshot_release = snapshot_release
        self.snapshot_observed_at = snapshot_observed_at
        self.current_membership = retention_policy(profile) == "current_membership"
        self.current_membership_observed_at = current_membership_observed_at
        self.current_membership_counts = current_membership_counts or {}
        self.membership_recheck = membership_recheck
        self.membership_preview = self.current_membership and not current_membership_observed_at and auditor is None
        self.membership_day = membership_day
        self.retire_empty_days = int(profile["request"].get("retire_empty_membership_days") or 0)
        self._empty_streaks = None
        self._empty_lock = Lock()
        self._executor = None
        self._workers = 1
        self._network_stopped = Event()
        self.completed_curves = None
        self._range_verified = None
        self._range_lock = Lock()
        self._gateway_failures = 0
        self._exhausted_writes = 0
        self._traces = {}

    def _trace(self, partition_id, *, final=True):
        entry = self._traces.pop(partition_id, None) if final else self._traces.get(partition_id)
        if entry is None:
            return None
        stats = entry["stats"]
        return {"duration_ms": int((time.monotonic() - entry["started"]) * 1000),
                "retries": stats.get("retries") or None, "retry_wait_ms": stats.get("retry_wait_ms") or None,
                "upstream_request_id": stats.get("request_id")}

    def _tracked_fetch(self, partition_id, partition, probe_needs_daily):
        entry = self._traces.get(partition_id)
        with ops_log.request_stats(entry["stats"] if entry else {}):
            return self._fetch(partition, probe_needs_daily)

    def _stored(self, operation, *args, **kwargs):
        started = time.monotonic()
        delays = iter((0.25, 0.75))
        try:
            while True:
                try:
                    return operation(*args, **kwargs)
                except SQLAlchemyError as exc:
                    _, retryable = storage_error_details(exc, getattr(self.store, "backend", None))
                    delay = next(delays, None)
                    if not retryable or delay is None or self.auditor is not None:
                        raise
                    # The storage call has left its transaction. For writes,
                    # replay the whole partition using the validated response.
                    _wait(delay + random.uniform(0, 0.2), self.cancelled)
        finally:
            self.meter.storage_seconds += time.monotonic() - started

    def pull_all(self, partitions, workers):
        self._workers = workers
        if workers == 1:
            return self._consume(partitions)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tushare-fetch") as executor:
            self._executor = executor
            try:
                return self._consume(partitions)
            finally:
                self._network_stopped.set()
                self._executor = None

    def _network_cancelled(self):
        return self._network_stopped.is_set() or bool(self.cancelled and self.cancelled())

    def _wait_for(self, future):
        while True:
            _check_cancelled(self.cancelled)
            try:
                return future.result(timeout=0.25)
            except FutureTimeout:
                if future.done():
                    return future.result()

    def _consume(self, partitions):
        pending = deque()
        count = 0
        complete = True
        partitions = iter(partitions)

        def apply_next():
            partition, prepared, future = pending.popleft()
            return self._apply(partition, prepared, lambda: self._wait_for(future))

        try:
            while True:
                try:
                    partition = next(partitions, None)
                except IngestCancelled:
                    raise
                except IngestError:
                    while pending:
                        apply_next()
                    raise
                if partition is None:
                    break
                count += 1
                prepared = self._prepare(partition)
                if prepared is None:
                    continue
                partition_id, _, probe_needs_daily = prepared
                if self._executor is None:
                    complete = self._apply(
                        partition, prepared, lambda: self._tracked_fetch(partition_id, partition, probe_needs_daily),
                    ) and complete
                else:
                    future = self._executor.submit(ops_log.carry(self._tracked_fetch), partition_id, partition,
                                                   probe_needs_daily)
                    pending.append((partition, prepared, future))
                    if len(pending) >= self._workers:
                        complete = apply_next() and complete
            while pending:
                complete = apply_next() and complete
        except BaseException:
            self._network_stopped.set()
            for _, _, future in pending:
                future.cancel()
            raise
        return count, complete

    def _prepare(self, partition):
        _check_cancelled(self.cancelled)
        partition_id = _partition_id(self.profile, partition, self.scope)
        if self.meter.fund and partition.code:
            # Explicit lists have already failed closed during planning. Keep the rest
            # of an automatic universe usable, without completing ambiguous codes.
            from .fund_identity import require_role
            try:
                require_role(self.profile, partition.code)
            except IngestError as exc:
                self.meter.fund.isolated += 1
                self.meter.fund.note(str(exc), partition.code)
                self.meter.emit("partition_progress", partition_status="isolated", row_count=0,
                                partition_id=partition_id, params=partition.params, message=str(exc))
                return None
        cap = self.profile.get("row_limit")
        split_scope = split_scope_message(self.profile, partition.params)
        expected_code_day = None
        if (self.profile["request"].get("save_capped_sample_before_split") and partition.code and partition.start
                and (partition.expected_keys or partition.expected_rows)):
            expected_code_day = partition.code, partition.start.date()
        if self.completed_curves is not None:
            # Live curves have no job receipt. Verify actual rows once per range.
            done = (partition.code, partition.start.date()) in self.completed_curves
        else:
            done = self.auditor is None and not self.force_refresh and not self.membership_preview and self._stored(
                self.store.partition_done, self.meter.dataset_id, partition_id, row_limit=cap,
                expected_keys=partition.expected_keys, expected_rows=partition.expected_rows, split_scope=split_scope,
                expected_code_day=expected_code_day,
            )
        if done and self.snapshot_release:
            receipt = self._stored(self.store.completed_partition_receipts, self.meter.dataset_id, [partition_id],
                                   row_limit=cap).get(partition_id)
            done = bool(receipt and datetime.fromisoformat(receipt[1]) >= self.snapshot_release)
        if (done and self.meter.dataset_id != "etf_tracker_curve"
                and self.profile["request"].get("require_nonempty") and self.profile.get("code_field")):
            # A restored checkpoint cannot supply a directory whose rows are missing.
            if self.profile["request"].get("strategy") == "date" and partition.start:
                codes = self._stored(self.store.instrument_values, self.meter.dataset_id,
                                     event_date=partition.start.date())
            else:
                codes = self._stored(self.store.instrument_codes, self.meter.dataset_id)
            done = any(code.strip() for code in codes)
            if not done and not self.profile.get("replace_snapshot"):
                self._stored(self.store.commit_partition, self.profile, partition_id, partition.params, [],
                             status="failed", message="名录检查点缺少可用标的，需重新同步")
        known_data = False
        if not done and not self.force_refresh and partition.probe_children:
            child_ids = [_partition_id(self.profile, child, self.scope) for child in partition.probe_children]
            finished, known_data = self._stored(self.store.date_probe_checkpoints, self.meter.dataset_id, child_ids,
                                               row_limit=cap, split_scope=split_scope)
            done = finished == len(child_ids)
        if done:
            self.meter.skipped += 1
            self.meter.emit("partition_progress", partition_status="skipped", row_count=0,
                            partition_id=partition_id, params=partition.params)
            return None
        self.limits.use_partition()
        self._traces[partition_id] = {"started": time.monotonic(), "stats": {}}
        return partition_id, split_scope, known_data

    def _probe_empty_range(self, partition, request_profile):
        request = self.profile["request"]
        with self._range_lock:
            _check_cancelled(self._network_cancelled)
            if self._range_verified is None:
                settings = request["history_empty_probe"]
                first = _date(settings["control_start"])
                last = _date(settings["control_end"])
                wide_start = min(first, last - DAY * (settings["days"] - 1))
                self._range_verified = False
                try:
                    for lower in dict.fromkeys((first, wide_start)):
                        control = _bounds(Partition({}, datetime.combine(lower, time_of_day.min),
                                                    datetime.combine(last, time_of_day.max)), request)
                        rows = self.client.query(request_profile, control.params, cancelled=self._network_cancelled)
                        rows = _validated_rows(self.profile, control, rows)
                        if not rows:
                            return False
                        if lower == first:
                            observed_days = {_source_datetime(row[self.profile["date_field"]]).date() for row in rows}
                            if first == last or not {first, last} <= observed_days:
                                return False
                except IngestCancelled:
                    raise
                except RequestError as exc:
                    if exc.invalid_token or exc.status == "blocked" or (exc.stop_dataset and exc.retryable):
                        raise
                    return False
                except IngestError:
                    return False
                self._range_verified = True
            verified = self._range_verified
        if not verified:
            return False
        try:
            empty = not self.client.query(request_profile, partition.params, cancelled=self._network_cancelled)
            if not empty:
                return False
            # A single empty probe must not freeze the window. Ask once more.
            return not self.client.query(request_profile, partition.params, cancelled=self._network_cancelled)
        except RequestError as exc:
            if exc.invalid_token or exc.status == "blocked" or (exc.stop_dataset and exc.retryable):
                raise
            return False

    def _streamed_batches(self, partition):
        if self.membership_preview:
            return None
        return _sec_batches(self.client, self.profile, partition.params, self._network_cancelled)

    def _fetch_streamed(self, partition, batches):
        row_count = 0
        differences = []
        for batch, rows in batches:
            validated = _validated_rows(self.profile, partition, rows)
            row_count += len(validated)
            if not validated:
                continue
            if self.auditor is not None:
                # Only differing batches keep a digest; rows are dropped here.
                record = self._stored(self.auditor.compare_batch, self.profile, batch, validated)
                if record:
                    differences.append(record)
            else:
                self._stored(self.store.apply_business_rows, self.profile, validated)
        return _FetchedPartition(
            [], [], False, False, written_source_count=row_count, written_row_count=row_count,
            audit_batches=differences,
        )

    def _fetch(self, partition, probe_needs_daily=False):
        _check_cancelled(self._network_cancelled)
        if partition.probe_children:
            empty = not probe_needs_daily and self._probe_empty_range(partition, self.profile)
            return _FetchedPartition([], [], False, False, probe_needs_daily=not empty)
        batches = self._streamed_batches(partition)
        if batches is not None:
            return self._fetch_streamed(partition, batches)
        try:
            result = fetch_validated_partition(self.client, self.profile, partition, self._network_cancelled)
        except MissingSourceData:
            if self.current_membership:
                raise IngestError("来源未提供该板块的完整成分，保留上一批名单") from None
            if not self._verified_empty_code_window(partition):
                raise
            return _FetchedPartition([], [], False, False)
        expected_count = self.current_membership_counts.get(partition.code)
        if self.current_membership and result.raw:
            self._reset_empty_membership(partition)
        if (not self.current_membership or result.capped or result.incomplete_reason
                or result.verification_error):
            return result
        if not result.raw:
            confirmed = self._confirm_empty_membership(partition, expected_count)
            if confirmed is not None:
                return confirmed
            retired = self._note_empty_membership(partition, expected_count)
            if retired is not None:
                return retired
            listed = "" if expected_count is None else f"（板块名录标注 {expected_count} 只成分）"
            raise IngestError(f"来源返回空的板块成分{listed}，保留上一批名单")
        if expected_count is not None and result.rows:
            codes = {row["con_code"] for row in result.rows}
            if len(codes) != expected_count:
                confirmed = self._confirm_membership_change(partition, codes, len(result.rows), expected_count)
                if confirmed is not None:
                    return confirmed
                raise IngestError(f"板块名录标注 {expected_count} 只成分，实收 {len(codes)} 只，"
                                  "两次采集不一致，保留上一批名单")
        return result

    def _refetch_membership(self, partition):
        confirmed = fetch_validated_partition(self.client, self.profile, partition, self._network_cancelled)
        if confirmed.capped or confirmed.incomplete_reason or confirmed.verification_error:
            return None
        return confirmed

    def _confirm_membership_change(self, partition, codes, row_count, expected_count):
        """Accept a list that disagrees with ths_index.count when an immediate refetch returns the same codes.

        ths_index.count is not maintained in step with ths_member upstream:
        about half of the boards disagree every day, even right after the
        directory is refreshed. Two identical answers rule out a truncated or
        half-published response; the WARN keeps both counts for review.
        """
        if not self.membership_recheck or len(codes) != row_count:
            return None
        confirmed = self._refetch_membership(partition)
        if (confirmed is None or len(confirmed.rows) != row_count
                or {row["con_code"] for row in confirmed.rows} != codes):
            return None
        warning = f"板块名录标注 {expected_count} 只成分，两次采集一致为 {row_count} 只，已按实收更新"
        ops_log.emit(
            "data.membership_count_mismatch", "WARN", kind="data",
            message=f"{self.meter.dataset_id} {partition.code} {warning}",
            detail={"dataset_id": self.meter.dataset_id, "ts_code": partition.code,
                    "expected_count": expected_count, "actual_count": row_count},
        )
        return replace(confirmed, warnings=(*confirmed.warnings, warning))

    def _confirm_empty_membership(self, partition, expected_count):
        """Clear a board only when the directory lists no members and two fetches return nothing.

        An empty response is also what an upstream glitch looks like, and it
        would delete the whole list, so a repeat alone is not enough.
        """
        if not self.membership_recheck or expected_count != 0:
            return None
        confirmed = self._refetch_membership(partition)
        if confirmed is None or confirmed.raw:
            return None
        ops_log.emit(
            "data.membership_empty_confirmed", "WARN", kind="data",
            message=f"{self.meter.dataset_id} {partition.code} 板块名录标注 0 只成分，两次采集都为空，已清空该板块名单",
            detail={"dataset_id": self.meter.dataset_id, "ts_code": partition.code,
                    "expected_count": expected_count, "actual_count": 0},
        )
        return replace(confirmed, confirmed_empty=True)

    def _tracks_empty_boards(self):
        return (self.retire_empty_days > 0 and bool(self.current_membership_observed_at)
                and self.auditor is None and self.membership_day is not None)

    def _empty_streak(self, code):
        with self._empty_lock:
            if self._empty_streaks is None:
                self._empty_streaks = self._stored(self.store.membership_empty_streaks, self.meter.dataset_id)
            return self._empty_streaks.get(code)

    def _note_empty_membership(self, partition, expected_count):
        """Retire a board after it has answered empty on N separate run days with no list in between.

        Days are counted, not runs, so the same-day retry does not shorten the
        wait. A retired board keeps its last list and is still requested every
        run; its first non-empty answer restores it (_reset_empty_membership).
        """
        if not self._tracks_empty_boards() or not partition.code:
            return None
        code, day = partition.code, self.membership_day.isoformat()
        previous = self._empty_streak(code)
        streak = dict(previous or {"first_day": day, "days": 0})
        if streak.get("last_day") != day:
            streak.update(days=int(streak.get("days", 0)) + 1, last_day=day)
        streak["expected_count"] = expected_count
        newly_retired = streak["days"] >= self.retire_empty_days and not streak.get("retired_on")
        if newly_retired:
            streak["retired_on"] = day
        if streak != previous:
            self._stored(self.store.save_membership_empty_streak, self.meter.dataset_id, code, streak)
            with self._empty_lock:
                self._empty_streaks[code] = streak
        if not streak.get("retired_on"):
            return None
        listed = "" if expected_count is None else f"，板块名录标注 {expected_count} 只成分"
        message = (f"板块自 {streak['first_day']} 起连续 {streak['days']} 天返回空成分{listed}，"
                   "按停用处理，保留上一批名单")
        if newly_retired:
            ops_log.emit(
                "data.board_retired", "WARN", kind="data", message=f"{self.meter.dataset_id} {code} {message}",
                detail={"dataset_id": self.meter.dataset_id, "ts_code": code, "expected_count": expected_count,
                        "first_empty_day": streak["first_day"], "empty_days": streak["days"],
                        "retire_after_days": self.retire_empty_days},
            )
        return _FetchedPartition([], [], False, False, retired_board=True, warnings=(message,))

    def _reset_empty_membership(self, partition):
        if not self._tracks_empty_boards() or not partition.code:
            return
        code = partition.code
        streak = self._empty_streak(code)
        if streak is None:
            return
        self._stored(self.store.clear_membership_empty_streak, self.meter.dataset_id, code)
        with self._empty_lock:
            self._empty_streaks.pop(code, None)
        if streak.get("retired_on"):
            ops_log.emit(
                "data.board_restored", "INFO", kind="data",
                message=f"{self.meter.dataset_id} {code} 板块重新返回成分，已恢复（{streak['retired_on']} 起按停用处理）",
                detail={"dataset_id": self.meter.dataset_id, "ts_code": code, "retired_on": streak["retired_on"],
                        "first_empty_day": streak.get("first_day"), "empty_days": streak.get("days")},
            )

    def _verified_empty_code_window(self, partition):
        request = self.profile["request"]
        if (not request.get("empty_verified_code_window") or request["strategy"] != "code_window"
                or not partition.code or partition.start is None or partition.end is None
                or partition.start > partition.end or partition.params.get(request.get("code_param", "ts_code")) != partition.code
                or _bounds(partition, request).params != partition.params):
            return False
        if request.get("fixed_codes"):
            return partition.code in request["fixed_codes"]
        source = request.get("code_source")
        if not source:
            return False
        # Explicit codes bypass the directory during planning. An unverifiable
        # code must not turn an ambiguous provider error into a completed shard.
        try:
            return partition.code in self.universe(source)
        except IngestCancelled:
            raise
        except IngestError:
            return False

    def _record(self, partition_id, partition, rows, *, status, source_count, message="", row_count=None,
                audit_batches=None):
        if self.auditor is not None:
            batches = {"batches": audit_batches} if audit_batches is not None else {}
            return self._stored(self.auditor.observe, self.profile, partition_id, partition, rows,
                                status=status, source_count=source_count, **batches)
        if self.membership_preview:
            return {"row_count": 0}
        try:
            checkpoint = {"checkpoint_observed_at": self.snapshot_observed_at} if self.snapshot_observed_at else {}
            if self.current_membership_observed_at:
                checkpoint["current_membership_observed_at"] = self.current_membership_observed_at
            if row_count is not None:
                checkpoint["row_count"] = row_count
            saved = self._stored(self.store.commit_partition, self.profile, partition_id, partition.params, rows,
                                 status=status, source_count=source_count, message=message, **checkpoint)
        except SQLAlchemyError as exc:
            detail, retryable = storage_error_details(exc, getattr(self.store, "backend", None))
            self._mark_issue(partition_id, partition, "failed", detail, 0, error=exc)
            self._exhausted_writes += 1
            if not retryable or self._exhausted_writes >= 3:
                raise
            # The failed transaction has no usable checkpoint. Keep this
            # shard eligible for rerun while allowing later shards to commit.
            return None
        self._exhausted_writes = 0
        return saved

    def _batch_code_partitions(self, children, size):
        # Both ends of each selector carry a distinct code seen in the capped
        # response. A provider ignoring or truncating the list cannot pass.
        witnessed = [child for child in children if child.expected_keys]
        if len(witnessed) < 2 or size < 3:
            raise IngestError("触顶样本不足以核验多代码查询")
        first, last = witnessed[:2]
        controls = frozenset((first.code, last.code))
        remaining = [child for child in children if child.code not in controls]

        if self.auditor is None and not self.force_refresh:
            # Earlier versions used single-code checkpoints with the same scope.
            legacy = {_partition_id(self.profile, child, self.scope): child.code for child in remaining
                      if not child.expected_keys and not child.expected_rows}
            identifiers = list(legacy)
            completed = set()
            for offset in range(0, len(identifiers), 500):
                _check_cancelled(self.cancelled)
                receipts = self._stored(self.store.completed_partition_receipts, self.meter.dataset_id,
                                        identifiers[offset:offset + 500], row_limit=self.profile.get("row_limit"))
                completed.update(legacy[key] for key in receipts)
            remaining = [child for child in remaining if child.code not in completed]

        code_param = self.profile["request"].get("code_param", "ts_code")
        batch_size = size - len(controls)
        for offset in range(0, max(1, len(remaining)), batch_size):
            group = [first, *remaining[offset:offset + batch_size], last]
            codes = tuple(child.code for child in group)
            yield replace(first, params={**first.params, code_param: ",".join(codes)}, code=None, batch_codes=codes,
                          expected_keys=frozenset().union(*(child.expected_keys for child in group)),
                          expected_rows=frozenset().union(*(child.expected_rows for child in group)),
                          control_codes=controls if offset else frozenset())

    def _apply(self, partition, prepared, fetch):
        partition_id, split_scope, _ = prepared
        details = {"partition_id": partition_id, "params": partition.params}
        request = self.profile["request"]
        cap = self.profile.get("row_limit")
        try:
            result = fetch()
            _check_cancelled(self.cancelled)
        except IngestCancelled:
            raise
        except IngestError as exc:
            self._failure(partition_id, partition, exc)
            if self._stop_after_error(exc):
                raise
            return False

        if result.retired_board:
            message = result.warnings[0]
            try:
                saved = self._record(partition_id, partition, [], status="retired", source_count=0, message=message)
            except BusinessFieldError as exc:
                self._failure(partition_id, partition, IngestError(str(exc)))
                return False
            if saved is None:
                return False
            self.meter.completed += 1
            self.meter.retired_partitions += 1
            self.meter.emit("partition_progress", partition_status="retired", row_count=0, message=message,
                            **details, _trace=self._trace(partition_id))
            return True

        raw, rows = result.raw, result.rows
        error = result.verification_error
        if self.meter.fund and self.profile.get("replace_snapshot"):
            self.meter.fund.unmatched = len(raw) - len(rows)
        if self.meter.fund and result.incomplete_reason and getattr(raw, "pending", None):
            # A late quarter must remain eligible for another read. Never publish
            # an empty industry group or update its last-observed watermark.
            message = result.incomplete_reason
            count = 0
            if request["strategy"] not in SNAPSHOT_STRATEGIES:
                saved = self._save_partial(partition_id, partition, raw, message,
                                           validated_rows=rows, report=False)
                if saved is None and self.auditor is None:
                    return False
                count = saved["row_count"] if saved else 0
            elif self.auditor is None and not self.membership_preview:
                self._stored(self.store.record_failure, self.profile, partition_id,
                             partition.params, message, status="partial")
            self.meter.rows += count
            self.meter.fund.pending += 1
            self.meter.fund.note(message, partition.code)
            self.meter.emit("partition_progress", partition_status="pending", row_count=count,
                            message=message, **details, _trace=self._trace(partition_id))
            return False
        if self.current_membership and (result.capped or error or result.incomplete_reason
                                        or (not rows and not result.confirmed_empty)):
            failure = error or IngestError(result.incomplete_reason or (
                f"板块成分达到单次行数上限 {cap}，无法核验名单完整性" if result.capped
                else "来源返回空的板块成分，保留上一批名单"
            ))
            self._failure(partition_id, partition, failure)
            if self._stop_after_error(failure):
                raise failure
            return False
        if error or result.incomplete_reason:
            if error is None:
                self._gateway_failures = 0
            message = result.incomplete_reason or "核验续页时发生错误，已保留触顶样本"
            if error:
                message = f"{message} · {error}"
            self._save_partial(partition_id, partition, raw, message, validated_rows=result.partial_rows)
            if error and self._stop_after_error(error):
                raise error
            return False
        self._gateway_failures = 0

        if result.written_source_count is not None:
            row_count = result.written_row_count or 0
            state = "complete" if row_count else "empty"
            try:
                saved = self._record(
                    partition_id, partition, [], status=state, source_count=result.written_source_count,
                    row_count=row_count, audit_batches=result.audit_batches,
                )
            except BusinessFieldError as exc:
                self._failure(partition_id, partition, IngestError(str(exc)))
                return False
            if saved is None:
                return False
            count = row_count if self.auditor is not None else saved.get("row_count", row_count)
            self.meter.completed += 1
            self.meter.empty_partitions += int(not row_count)
            self.meter.rows += count
            self.meter.emit("partition_progress", partition_status=state, row_count=count, **details,
                            _trace=self._trace(partition_id))
            return True

        if result.capped or result.probe_needs_daily:
            coverage_gaps = []
            coverage_scope = "报告期" if request.get("date_param") == "period" else "整日"
            code_batch_size = request.get("cap_code_batch_size") if result.capped else None
            pagination_detail = None
            if result.pagination_error:
                stamp = partition.params.get(request.get("date_param", "trade_date"))
                day = f" · {stamp}" if stamp else ""
                if coverage_scope == "报告期" and partition.params.get("type"):
                    day = f" · 报告期 {stamp}，type={partition.params['type']}"
                pagination_detail = f"续页未通过验证{day}（首批 {len(raw)} 行，{result.pagination_error}）"
                if not request.get("capped_pagination_fallback_to_split"):
                    coverage_gaps.append(pagination_detail)
            try:
                children = partition.probe_children if result.probe_needs_daily else list(
                    _split(self.profile, partition, self.universe, self.dated_universe, raw, coverage_gaps=coverage_gaps)
                )
                if code_batch_size and children:
                    children = list(self._batch_code_partitions(children, code_batch_size))
            except IngestCancelled:
                raise
            except IngestError as exc:
                if request.get("retain_capped_rows"):
                    warnings = list(dict.fromkeys([*coverage_gaps, pagination_detail, str(exc)]))
                    self._save_partial(partition_id, partition, raw, "。".join(value for value in warnings if value))
                else:
                    self._failure(partition_id, partition, exc)
                return False
            if not children:
                selectors = ", ".join(f"{name}={value}" for name, value in partition.params.items())
                scope = f"（{selectors}）" if selectors else ""
                if coverage_gaps:
                    self._save_partial(partition_id, partition, raw,
                                       f"{'。'.join(coverage_gaps)}。已保留触顶样本，{coverage_scope}覆盖仍待核验")
                elif request.get("retain_capped_rows"):
                    note = pagination_detail or f"达到单次行数上限 {cap}{scope}"
                    self._save_partial(partition_id, partition, raw, f"{note}，已保存可验证记录，剩余数据待补齐")
                else:
                    self._failure(partition_id, partition, IngestError(f"达到单次行数上限 {cap}{scope}，缺少可验证的续页或更细分片"))
                return False
            if self.meter.planned is not None:
                self.meter.planned += len(children) - 1
            self.meter.split_partitions += 1
            self.meter.emit("partition_progress", partition_status="split", row_count=0, **details,
                            _trace=self._trace(partition_id, final=False))
            can_verify_code_scope = (
                self.meter.dataset_id == "fina_mainbz"
                and result.pagination_error == NO_ROWS_BEYOND_PAGINATION_SAMPLE
                and request.get("cap_include_observed")
                and len(coverage_gaps) == 1 and coverage_gaps[0].startswith("名录外 ts_code 共 ")
            )
            saved_sample = None
            if coverage_gaps:
                recovery = ("补采未出现在样本中的候选代码" if request.get("cap_candidate_code_sources")
                            else "按已知范围补采")
                notes = list(dict.fromkeys(([pagination_detail] if pagination_detail else []) + coverage_gaps))
                partial_message = f"{'。'.join(notes)}。已保留触顶样本，{recovery}，{coverage_scope}覆盖仍待核验"
                saved_sample = self._save_partial(partition_id, partition, raw, partial_message,
                                                  report=not can_verify_code_scope)
                if can_verify_code_scope and saved_sample is None and self.auditor is None:
                    return False
            elif request.get("save_capped_sample_before_split") and self.auditor is None:
                partial_message = f"已保留触顶样本，{coverage_scope}覆盖仍待核验"
                saved_sample = self._save_partial(partition_id, partition, raw, partial_message, report=False)
                if saved_sample is None:
                    return False
                self.meter.rows += saved_sample["row_count"]
            if code_batch_size:
                # Prove that the provider honors a real batch before scheduling the rest.
                _, children_complete = self._consume(children[:1])
                if children_complete:
                    _, children_complete = self._consume(children[1:])
            else:
                _, children_complete = self._consume(children)
            if can_verify_code_scope:
                if not children_complete:
                    self._mark_issue(partition_id, partition, "partial", partial_message,
                                     saved_sample["row_count"] if saved_sample is not None else 0)
                    return False
                if self.auditor is not None:
                    return self._record(partition_id, partition, [], status="complete", source_count=0) is not None
                _check_cancelled(self.cancelled)
                completion = f"复核范围内无其余待补记录。{coverage_gaps[0]}。"
                if self._stored(self.store.complete_verified_code_scope, self.profile, saved_sample, completion):
                    self.meter.emit("partition_progress", partition_status="complete", row_count=0, **details,
                                    _trace=self._trace(partition_id))
                    return True
                self._mark_issue(partition_id, partition, "partial", "分片检查点已更新，报告期覆盖待复核", 0)
                return False
            if result.probe_needs_daily or coverage_gaps:
                return children_complete and not coverage_gaps
            if result.capped and request.get("cap_category_values") and "category" not in partition.params:
                market = partition.params.get("market", "未知市场")
                detail = "已补采可识别分类" if children_complete else "部分分类仍有缺口"
                self._failure(partition_id, partition, IngestError(
                    f"市场 {market} 达到 {cap} 行上限，{detail}，分页未通过验证，整市场覆盖待核对"
                ))
                return False
            if children_complete:
                return self._record(partition_id, partition, [], status="complete", source_count=0,
                                    message=split_scope or "") is not None
            elif saved_sample is not None:
                self._mark_issue(partition_id, partition, "partial", partial_message, 0)
            elif request.get("retain_capped_rows"):
                note = f"{pagination_detail}。" if pagination_detail else ""
                self._save_partial(partition_id, partition, raw, f"{note}已保留触顶样本，拆分后仍有未完成的子分片")
            elif self.auditor is None:
                self._stored(self.store.record_failure,
                    self.profile, partition_id, partition.params, "拆分后仍有未完成的子分片"
                )
            return children_complete

        # Only a whole board category signals publication. A single code may
        # legitimately be absent from the other content_type partitions.
        if (not rows and request.get("defer_recent_empty_days") and partition.start
                and not (partition.code and "content_type" in partition.params)
                and partition.start.date() > self.membership_day - DAY * request["defer_recent_empty_days"]):
            if self.meter.dataset_id == "fund_share_otc":
                message = "发布延迟窗口内尚无份额记录，不推进空分片"
            else:
                message = f"{partition.start.date()} 的{partition.params.get('content_type', '大盘')}资金流尚无数据，留待重试"
            self._failure(partition_id, partition, IngestError(message))
            return False
        state = "complete" if rows else "empty"
        warning = "；".join(result.warnings)
        # Completed capped days are recognised by this exact message, so the
        # warning only goes to the run message and the ops log.
        try:
            saved = self._record(partition_id, partition, rows, status=state, source_count=len(raw),
                                 message=PAGINATION_VERIFIED_MESSAGE if result.paginated else warning)
        except BusinessFieldError as exc:
            self._failure(partition_id, partition, IngestError(str(exc)))
            return False
        if saved is None:
            return False
        count = saved.get("row_count", len(rows))
        self.meter.completed += 1
        self.meter.empty_partitions += int(not rows)
        self.meter.rows += count
        if warning:
            self.meter.message = warning
        self.meter.emit("partition_progress", partition_status=state, row_count=count, **details,
                            _trace=self._trace(partition_id))
        return True

    def _save_partial(self, partition_id, partition, raw, message, *, validated_rows=None, report=True):
        if self.auditor is not None:
            if report:
                self._mark_issue(partition_id, partition, "partial", message, 0)
            return
        try:
            rows = validated_rows
            if rows is None:
                rows = _validated_rows(self.profile, partition, raw,
                                       check_expected_rows=not self.profile["request"].get("cap_observed_dimensions"))
            saved = self._record(partition_id, partition, rows, status="partial", source_count=len(raw), message=message)
        except (IngestError, BusinessFieldError) as exc:
            self._failure(partition_id, partition, IngestError(str(exc)))
            return
        if report and saved is not None:
            self._mark_issue(partition_id, partition, "partial", message, saved["row_count"])
        return saved

    def _failure(self, partition_id: str, partition: Partition, exc: IngestError) -> None:
        status = exc.status if isinstance(exc, RequestError) else "failed"
        if self.auditor is None and not self.membership_preview:
            self._stored(self.store.record_failure, self.profile, partition_id, partition.params, str(exc), status=status)
        self._mark_issue(partition_id, partition, status, str(exc), 0, error=exc)

    def _stop_after_error(self, error: IngestError) -> bool:
        if isinstance(error, GatewayError) and not error.retry_after:
            self._gateway_failures += 1
            # Keep an isolated failed partition retryable without traversing
            # the entire dataset against a persistently unavailable gateway.
            return self._gateway_failures >= 3
        self._gateway_failures = 0
        return isinstance(error, RequestError) and error.stop_dataset

    def _mark_issue(self, partition_id, partition, status, message, rows, *, error=None):
        if self.meter.fund:
            self.meter.fund.note(message, partition.code, transient=isinstance(error, (RequestError, SQLAlchemyError)))
        self.meter.failed += 1
        self.meter.rows += rows
        self.meter.message = message
        self.meter.emit(
            "partition_progress", partition_status=status, row_count=rows, message=message,
            partition_id=partition_id, params=partition.params, _error=error, _trace=self._trace(partition_id),
        )


def _ordered_targets(
    profiles: Mapping[str, Mapping[str, Any]], dataset_ids: Iterable[str], excluded: Collection[str],
) -> list[str]:
    remaining = dict.fromkeys(dataset_id for dataset_id in dataset_ids if dataset_id not in excluded)
    for dataset_id in tuple(remaining):
        request = profiles.get(dataset_id, {}).get("request", {})
        fields = ("date_code_source", "date_cap_code_source", "cap_code_supplement")
        if request.get("date_cap_include_historical_codes"):
            fields += ("cap_code_source",)
        if request.get("strategy") == "date" or retention_policy(profiles.get(dataset_id, {})) == "current_membership":
            fields += ("code_source",)
        for field in fields:
            source_id = request.get(field)
            if source_id in profiles and source_id not in excluded:
                remaining.setdefault(source_id, None)
    ordered = []

    def visit(dataset_id: str) -> None:
        if dataset_id not in remaining:
            return
        del remaining[dataset_id]
        request = profiles.get(dataset_id, {}).get("request", {})
        for source_id in request_dependencies(request):
            visit(source_id)
        ordered.append(dataset_id)

    visit("trade_cal")
    visit("stock_basic")
    for dataset_id in list(remaining):
        visit(dataset_id)
    return ordered


def _pull_by_category(targets, profiles, workers, pull, abort, *, parallel_in_category=False):
    selected = set(targets)
    categories = {key: profiles.get(key, {}).get("category", "其他") for key in targets}
    pending = {}
    for key in targets:
        request = profiles.get(key, {}).get("request", {})
        dependencies = selected.intersection(request_dependencies(request))
        if parallel_in_category and request.get("trading_days") and not request.get("calendar_dataset"):
            if "trade_cal" in selected and key != "trade_cal":
                dependencies.add("trade_cal")
        pending[key] = dependencies
    category_load = Counter()
    active = {}
    reports = {}

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tushare-category") as executor:
        try:
            while pending or active:
                while len(active) < workers:
                    ready = (key for key, dependencies in pending.items()
                             if dependencies <= reports.keys()
                             and (parallel_in_category or not category_load[categories[key]]))
                    # Give categories with fewer running tables the next available slot.
                    key = min(ready, key=lambda item: category_load[categories[item]], default=None)
                    if key is None:
                        break
                    category_load[categories[key]] += 1
                    active[executor.submit(ops_log.carry(pull), key)] = key
                    del pending[key]
                if not active:
                    raise IngestError("采集配置存在循环依赖，无法调度剩余数据集")
                completed, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in completed:
                    key = active.pop(future)
                    category_load[categories[key]] -= 1
                    reports[key] = future.result()
        except BaseException:
            abort.set()
            raise
    return [reports[key] for key in targets]


def _completed_incremental_period(request: Mapping[str, Any], today: date, now: time_of_day) -> date | None:
    cadence = request.get("incremental_cadence")
    if cadence is None:
        return None
    cutoff = time_of_day.fromisoformat(request.get("incremental_release_time", "21:30"))
    available = today if now >= cutoff else today - DAY
    if cadence == "week":
        return available - timedelta(days=(available.weekday() - 4) % 7)
    if cadence == "month":
        first = available.replace(day=1)
        last = _next_period(first, "month") - DAY
        return last if available >= last else first - DAY
    raise IngestError(f"未知增量发布周期 {cadence}")


def run_ingestion(
    store: Any,
    profiles: Mapping[str, Mapping[str, Any]],
    dataset_ids: Iterable[str],
    *,
    client: Any,
    mode: str = "sample",
    start: str | date | None = None,
    end: str | date | None = None,
    codes: Sequence[str] | None = None,
    progress: Progress | None = None,
    cancelled: Cancelled | None = None,
    today: str | date | None = None,
    max_partitions: int | None = None,
    workers: int | None = None,
    category_workers: int = 1,
    auditor=None,
    recent_history: bool = False,
    history_policy_today: date | None = None,
    initialized_datasets: Mapping[str, str | None] | None = None,
    refresh_dataset: str | None = None,
    scheduled_snapshot_after: Mapping[str, datetime] | None = None,
    dataset_gate: Callable[[str, Cancelled], ContextManager[tuple[str, str] | None]] | None = None,
    settings: Mapping[str, int] | None = None,
    dataset_codes: Mapping[str, Sequence[str]] | None = None,
    history_selection: Mapping[str, Collection[tuple[date, str | None]]] | None = None,
) -> dict[str, Any]:
    """Run ready datasets by category and commit each dataset in plan order.

    ``dataset_gate`` wraps each table; it yields ``None`` to run it, or a ``(status, message)``
    pair to record that table without collecting it. ``settings`` is the resolved ``ops_settings``
    snapshot the job started with. ``dataset_codes`` limits the named history tables to those codes
    while their dependencies still run in full. An internal history repair may further restrict
    daily partitions to (date, code) pairs, using None for requests that cover an entire day.
    """
    settings = settings or ops_settings.resolve()
    if mode not in ("sample", "history", "incremental"):
        raise ValueError(f"未知采集模式 {mode}")
    if auditor is not None and mode != "incremental":
        raise ValueError("走查仅支持各数据集的增量范围")
    if auditor is None and not WORKBENCH_JOB.get():
        owner = workbench_store_owner(store)
        if owner:
            raise WorkbenchOnly(owner)
    if recent_history and mode != "history":
        raise ValueError("最近一年回补仅支持历史采集")
    dataset_codes = {key: list(dict.fromkeys(values)) for key, values in (dataset_codes or {}).items() if values}
    if dataset_codes and (mode != "history" or codes or recent_history):
        raise ValueError("按表指定代码仅支持指定日期范围的历史采集")
    if history_selection and (mode != "history" or recent_history or any(
            profiles[key]["request"]["strategy"] != "date"
            or profiles[key]["request"].get("unit", "day") not in ("day", "month") for key in history_selection)):
        raise ValueError("指定日期仅支持按日或按月分片的历史任务")
    start_date = _date(start) if start else None
    end_date = _date(end) if end else None
    clock = datetime.now(SHANGHAI)
    today = _date(today) if today else clock.date()
    if recent_history:
        recent_start, recent_end = recent_history_range(today)
        start_date = start_date or recent_start
        end_date = end_date or recent_end
    if start_date and end_date and start_date > end_date:
        raise ValueError("开始日期必须早于或等于结束日期")
    from .computed import with_computed
    client = with_computed(client, store, profiles)
    if max_partitions is not None and max_partitions <= 0:
        raise ValueError("分片上限须大于零")
    workers = _worker_count(getattr(client, "workers", 1) if workers is None else workers)
    category_workers = _worker_count(category_workers, "分类并发数")
    if max_partitions is not None:
        # Budgeted probes retain depth-first accounting for capped child partitions.
        workers = category_workers = 1

    if auditor is None:
        store.initialize()
    else:
        store.validate_schema()
    limits = _RunLimits(max_partitions)
    stopped = Event()
    abort = Event()
    invalid_token = Event()
    network_unavailable = Event()
    progress_lock = Lock()
    unique_codes = list(dict.fromkeys(codes or []))
    if mode == "incremental":
        profiles = {key: profile_for_mode(profile, mode, codes=unique_codes) for key, profile in profiles.items()}
    scope = f"incremental:{today.isoformat()}" if mode == "incremental" else "history"
    current_data_day = history_policy_today or today
    membership_refresh = (mode != "sample" and not unique_codes and not dataset_codes
                          and max_partitions is None and auditor is None
                          and (recent_history or (start_date is None and end_date is None)))
    refresh_profile = profiles.get(refresh_dataset, {}) if refresh_dataset else {}
    membership_refresh_source = None
    if membership_refresh and retention_policy(refresh_profile) == "current_membership":
        membership_refresh_source = refresh_profile["request"]["code_source"]
    periodic_refresh = (mode == "incremental" and start_date is None and end_date is None and not unique_codes
                        and max_partitions is None and auditor is None and refresh_dataset is None)
    initialized = (initialized_datasets or {}) if recent_history else {}
    universes: dict[tuple, list[str]] = {}
    historical_codes: dict[tuple[str, str | None], list[str]] = {}
    universe_failures: dict[tuple, tuple[str, float | None]] = {}
    universe_lifetimes = {}
    universe_locks = defaultdict(Lock)
    universe_lock = Lock()

    def snapshot_day(profile):
        return today if retention_policy(profile) == "history" else current_data_day

    def emit(details):
        if progress is not None:
            with progress_lock:
                progress(details)

    def should_stop():
        return abort.is_set() or invalid_token.is_set() or stopped.is_set() or bool(cancelled and cancelled())

    def partition_verified(source, partition_id, *, row_limit=None):
        if auditor is not None and auditor.has_source(source):
            return auditor.has_partition(source, partition_id)
        return store.partition_done(source, partition_id, row_limit=row_limit)

    def instrument_values(source, field=None, *, event_date=None, filters=None):
        if filters:
            lookup = auditor.instrument_values if auditor is not None and auditor.has_source(source) else store.instrument_values
            return lookup(source, field, event_date=event_date, filters=filters)
        if auditor is not None and auditor.has_source(source):
            return auditor.instrument_values(source, field, event_date=event_date)
        return store.instrument_values(source, field, event_date=event_date) if field or event_date else store.instrument_codes(source)

    def verified_universe(source: str, field: str | None = None, *, exchange: str | None = None,
                          listed_on: date | None = None, suffix: str | None = None, filters=None) -> list[str]:
        key = source, field, exchange, roster_filter_key(filters)
        with universe_lock:
            lock = universe_locks[key]
        with lock:
            _check_cancelled(should_stop)
            values = _load_universe(source, field, exchange, key, filters)
            if suffix:
                values = [code for code in values if code.endswith(suffix)]
                if not values:
                    raise IngestError(f"{source} 缺少 {exchange} 合约名录，无法核验拆分覆盖范围")
            if listed_on is None or auditor is not None:
                return values
            if source not in universe_lifetimes:
                universe_lifetimes[source] = store.instrument_lifetimes(source)
            lifetimes = universe_lifetimes[source]
            stamp = listed_on.isoformat()
            active = []
            for code in values:
                first, last = lifetimes.get(code, (None, None))
                if (not first or first <= stamp) and (not last or stamp <= last):
                    active.append(code)
            return active

    def _load_universe(source: str, field: str | None, exchange: str | None, key, filters) -> list[str]:
        if key in universe_failures:
            message, retry_at = universe_failures[key]
            if retry_at is None or time.monotonic() < retry_at:
                raise IngestError(message)
            del universe_failures[key]
        if key not in universes:
            if source == SCOPE_SOURCE:
                cached = store.read_operation(SCOPE_OPERATION, {})
                if (isinstance(cached, dict) and cached.get("version") == SCOPE_VERSION
                        and cached.get("checked_on") == today.isoformat() and valid_codes(cached.get("codes"))):
                    universes[key] = cached["codes"]
                else:
                    provider = getattr(client, "announcement_codes", None)
                    if not callable(provider):
                        message = "拆分需要沪深交易所完整补充名录，当前采集客户端不支持"
                        universe_failures[key] = message, None
                        raise IngestError(message)
                    try:
                        values = provider(cancelled=should_stop)
                    except AnnouncementScopeError as exc:
                        retry_at = time.monotonic() + max(SCOPE_RETRY_COOLDOWN, exc.retry_after) if exc.retryable else None
                        universe_failures[key] = str(exc), retry_at
                        raise IngestError(str(exc)) from None
                    if not valid_codes(values):
                        message = "交易所证券补充名录代码范围无效"
                        universe_failures[key] = message, None
                        raise IngestError(message)
                    if auditor is None:
                        store.write_operation(SCOPE_OPERATION, {"version": SCOPE_VERSION,
                                              "checked_on": today.isoformat(), "codes": values})
                    universes[key] = values
                return universes[key]
            source_profile = profiles.get(source, {})
            source_request = source_profile.get("request", {})
            strategy = source_request.get("strategy")
            selectors = [params for params in _grid(source_request)
                         if exchange is None or params.get("exchange") == exchange]
            initial_day = initialized.get(source)
            snapshot_scope = snapshot_scope_for(source_profile, snapshot_day(source_profile))
            scopes = (snapshot_scope,) if initial_day is None else dict.fromkeys((snapshot_scope, f"snapshot:{initial_day}"))
            valid_source = strategy in ("snapshot", "parameter_grid") and bool(selectors)
            verified = valid_source and any(
                all(partition_verified(source, _partition_id(source_profile, Partition(params), candidate),
                                       row_limit=source_profile.get("row_limit")) for params in selectors)
                for candidate in scopes
            )
            if not verified:
                hint = f"（{exchange}）" if exchange else ""
                if source in initialized:
                    raise IngestError(f"已初始化分类的本地标的名录待核验，请先补齐 {source}{hint}")
                raise IngestError(f"缺少本日完整标的名录，请先成功同步 {source}{hint}")
            values = instrument_values(source, field, filters=filters)
            if source_request.get("require_nonempty"):
                values = [value for value in values if value.strip()]
                if not values:
                    raise IngestError(f"{source} 名录缺少可用标的，请重新同步后重试")
            universes[key] = values
        return universes[key]

    def verified_date_universe(source: str, day: date, field: str | None = None, *, include_history=False) -> list[str]:
        source_profile = profiles.get(source, {})
        source_request = source_profile.get("request", {})
        if source_request.get("strategy") != "date" or source_request.get("unit", "day") != "day":
            raise IngestError(f"历史标的来源 {source} 缺少日度配置")
        date_param = source_request.get("date_param", "trade_date")
        date_value = day.strftime(source_request.get("date_format", "%Y%m%d"))
        for params in _grid(source_request):
            partition = Partition({**params, date_param: date_value})
            if not any(partition_verified(source, _partition_id(source_profile, partition, candidate),
                                          row_limit=source_profile.get("row_limit"))
                       for candidate in {scope, "history"}):
                raise IngestError(f"{source} 的 {day.isoformat()} 标的目录尚未完整采集")
        values = instrument_values(source, field, event_date=day)
        if not include_history:
            return values
        if not values:
            raise IngestError(f"{source} 的 {day.isoformat()} 标的目录为空，无法核验拆分覆盖范围")
        key = source, field
        if key not in historical_codes:
            # Include codes previously stored under their original names, including
            # delisted companies that no longer appear in the current master.
            historical_codes[key] = store.instrument_values(source, field)
        return list(dict.fromkeys([*values, *historical_codes[key]]))

    def membership_counts(source):
        source_profile = profiles[source]
        verified_universe(source)
        if "count" not in source_profile["fields"]:
            # A fund directory does not specify the number of disclosed industries.
            return {}
        counts = defaultdict(set)
        page_size = source_profile.get("row_limit") or 5000
        cursor = None
        while True:
            board_page = store.query_rows(source_profile, cursor=cursor, limit=page_size,
                                         fields=("ts_code", "count"))
            for row in board_page["rows"]:
                count = row.get("count")
                if isinstance(count, int) and count >= 0:
                    counts[row["ts_code"]].add(count)
            cursor = board_page["next_cursor"]
            if not cursor:
                break
        return {board: next(iter(values)) for board, values in counts.items() if len(values) == 1}

    def pull(dataset_id):
        if dataset_gate is None:
            return pull_dataset(dataset_id)
        with dataset_gate(dataset_id, should_stop) as decision:
            if decision is None:
                return pull_dataset(dataset_id)
        meter = DatasetProgress(dataset_id, emit if progress is not None else None)
        meter.emit("dataset_started")
        meter.status, meter.message = decision
        meter.emit("dataset_finished")
        return meter.summary()

    def pull_dataset(dataset_id):
        profile = profiles.get(dataset_id)
        if callable(getattr(client, "dataset_metrics", None)):
            metrics = client.dataset_metrics((profile or {}).get("id") or (profile or {}).get("api_name") or dataset_id)
        else:
            metrics = getattr(client, "metrics", {}) if category_workers == 1 else {}
        meter = DatasetProgress(dataset_id, emit if progress is not None else None, client_metrics=metrics)
        meter.emit("dataset_started")
        request = profile.get("request", {}) if profile else {}
        try:
            _check_cancelled(should_stop)
            if network_unavailable.is_set():
                meter.status = "blocked"
                meter.message = "Tushare 网络不可达"
            elif not profile:
                meter.status = "unsupported"
                meter.message = "该数据集没有已核验的采集配置"
            elif not profile.get("offline_enabled", True):
                meter.status = "unsupported"
                meter.message = "该数据集已停止离线采集"
            elif mode == "incremental" and profile.get("archived_source"):
                meter.status = "complete"
                meter.message = "来源已停更，历史数据保留在本地。"
            elif (
                not profile.get("api_name")
                or request.get("strategy", "unsupported") == "unsupported"
                or profile.get("mode") in ("file", "realtime", "derived", "write", "private")
            ):
                meter.status = "unsupported"
                meter.message = "该数据集通过文件、实时、派生或账户专用流程处理"
            else:
                is_snapshot = request["strategy"] in SNAPSHOT_STRATEGIES
                if profile.get("fund_module"):
                    from .fund_identity import master_roles, require_role
                    meter.fund = FundQuality()
                    roles = master_roles(store, profiles.get("fund_basic"), today)
                    profile = {**profile, "_fund_roles": roles}
                    if profile["fund_module"] == "reports":
                        profile["_report_cache"] = report_cache
                    for code in dataset_codes.get(dataset_id, unique_codes):
                        require_role(profile, code)
                if profile.get("fund_review") and profile.get("provider") == "computed":
                    profile = {**profile, "_observation_day": today}
                dataset_scope = snapshot_scope_for(profile, snapshot_day(profile)) if is_snapshot else scope
                planning_day, planning_time = today, clock.time()
                if mode == "incremental" and profile.get("_fund_target_day") and request["strategy"] == "code_window":
                    # Pin only the historical query. Master receipts and snapshots
                    # still belong to the actual observation day after midnight.
                    planning_day = profile["_fund_target_day"]
                    if planning_day < today:
                        planning_time = time_of_day.max
                    dataset_scope = f"incremental:{planning_day.isoformat()}"
                planning_end = end_date
                if periodic_refresh and not is_snapshot:
                    completed_period = _completed_incremental_period(request, today, clock.time())
                    if completed_period is not None:
                        planning_end = completed_period
                        dataset_scope = f"incremental:{request['incremental_cadence']}:{completed_period.isoformat()}"
                release_time = SNAPSHOT_RELEASE_TIMES.get(dataset_id)
                scheduled_snapshot = (scheduled_snapshot_after or {}).get(dataset_id)
                snapshot_release = None
                snapshot_observed_at = None
                current_membership_observed_at = None
                current_membership_counts = None
                membership_recheck = False
                if membership_refresh and retention_policy(profile) == "current_membership":
                    current_membership_counts = membership_counts(request["code_source"])
                    membership_recheck = bool(request.get("recheck_membership_count"))
                    current_membership_observed_at = datetime.now(timezone.utc).isoformat(
                        timespec="microseconds",
                    ).replace("+00:00", "Z")
                if is_snapshot and (release_time or scheduled_snapshot):
                    now = datetime.now(SHANGHAI)
                    # A snapshot started before release may finish writing after it.
                    snapshot_observed_at = now.astimezone(timezone.utc).isoformat(
                        timespec="microseconds",
                    ).replace("+00:00", "Z")
                    if mode == "incremental" and release_time and today == now.date() and now.time() >= release_time:
                        snapshot_release = datetime.combine(today, release_time, SHANGHAI)
                    if scheduled_snapshot and scheduled_snapshot <= now:
                        snapshot_release = max(snapshot_release or scheduled_snapshot, scheduled_snapshot)
                runner = _DatasetPull(
                    store, client, profile, verified_universe,
                    dataset_scope, meter, limits, should_stop, verified_date_universe, auditor,
                    # Calendars and speeches can change within the same daily checkpoint.
                    force_refresh=(dataset_id in {refresh_dataset, membership_refresh_source}
                                   or (periodic_refresh and bool(request.get("incremental_interval_minutes")))),
                    snapshot_release=snapshot_release,
                    snapshot_observed_at=snapshot_observed_at,
                    current_membership_observed_at=current_membership_observed_at,
                    current_membership_counts=current_membership_counts,
                    membership_recheck=membership_recheck,
                    membership_day=today,
                )
                if history_policy_today is not None and mode == "history" and request.get("history_lookback_days"):
                    planning_day = history_policy_today
                selection = (history_selection or {}).get(dataset_id)
                concurrency = table_fetch_workers(profile, workers, settings)
                if dataset_id == "etf_tracker_curve" and mode == "history" and start_date and planning_end:
                    from .tracker_history import CurveHistory, completed_days, trading_days
                    single = start_date == planning_end
                    if not single or getattr(client, "tushare", None) is not None:
                        days = trading_days(store, start_date, planning_end)
                        profile = {**profile, "_curve_days": days}
                        if not single:
                            selected = dataset_codes.get(dataset_id, unique_codes) or request["fixed_codes"]
                            runner.completed_curves = completed_days(store, profile, start_date, planning_end, selected)
                        runner.client = CurveHistory(client, profiles["etf_mins"], days,
                                                     runner.completed_curves or set(), single=single)
                        concurrency = 1  # One request fills several daily checkpoints.
                partitions = plan_partitions(
                    store, profile, mode=mode, today=planning_day,
                    start=None if (recent_history and dataset_id in CALENDAR_DATASETS
                                   or refresh_dataset and dataset_id != refresh_dataset) else start_date,
                    end=planning_end, codes=dataset_codes.get(dataset_id, unique_codes), current_time=planning_time,
                    universe=verified_universe, dated_universe=verified_date_universe,
                    report_size=meter.set_planned if selection is None else None,
                    allow_range_probes=max_partitions is None and selection is None,
                )
                if selection is not None:
                    # Date partitions use their start date, including the first day of a month.
                    partitions = [item for item in partitions if (item.start.date(), item.code) in selection]
                    meter.set_planned(len(partitions))
                planned, _ = runner.pull_all(partitions, concurrency)
                deferred = meter.fund.deferred if meter.fund else 0
                meter.planned = meter.completed + meter.skipped + meter.failed + deferred
                if deferred:
                    meter.status = "partial"
                elif meter.failed:
                    meter.status = "partial" if meter.completed or meter.skipped or meter.rows else "failed"
                elif planned or request.get("date_code_source") or selection is not None:
                    meter.status = "complete"
                    if meter.retired_partitions and not meter.message:
                        meter.message = (f"{meter.retired_partitions} 个板块连续 {runner.retire_empty_days} 天"
                                         "返回空成分，按停用处理，保留上一批名单")
                else:
                    meter.status = "complete" if recent_history else "unsupported"
                    meter.message = "指定时间内没有可请求的交易日或已完成报告期"
        except IngestCancelled as exc:
            if invalid_token.is_set() and not (stopped.is_set() or (cancelled and cancelled())):
                meter.status = "partial" if meter.completed or meter.skipped or meter.rows else "blocked"
                meter.message = "Tushare Token 验证失败"
            else:
                meter.status = "cancelled"
                meter.message = str(exc)
                stopped.set()
        except RequestError as exc:
            if exc.invalid_token:
                invalid_token.set()
            elif exc.network_unavailable and category_workers == 1:
                network_unavailable.set()
            meter.status = exc.status
            if meter.completed or meter.skipped or meter.rows:
                meter.status = "partial"
            meter.message = str(exc)
        except CollectionRangeError as exc:
            meter.status = "complete" if recent_history else "failed"
            meter.message = str(exc)
        except IngestError as exc:
            meter.status = "partial" if meter.completed or meter.skipped or meter.rows else "failed"
            meter.message = str(exc)
        except SQLAlchemyError as exc:
            meter.status = "partial" if meter.completed or meter.skipped or meter.rows else "failed"
            meter.message, _ = storage_error_details(exc, getattr(store, "backend", None))
        if meter.fund:
            meter.fund.finish(meter)
        meter.emit("dataset_finished")
        return meter.summary()

    targets = _ordered_targets(profiles, dataset_ids, initialized)
    if any(profiles.get(key, {}).get("fund_module") == "reports" for key in targets):
        from .fund_reports import ReportCache
        report_cache = ReportCache()
    if category_workers > 1:
        reports = _pull_by_category(targets, profiles, category_workers, pull, abort,
                                    parallel_in_category=mode == "incremental" and auditor is None)
    else:
        reports = [pull(dataset_id) for dataset_id in targets]
    statuses = {report["status"] for report in reports}
    was_cancelled = stopped.is_set() or bool(cancelled and cancelled())
    if was_cancelled:
        status = "cancelled"
    elif statuses == {"complete"} or (initialized and not targets):
        status = "complete"
    elif statuses.intersection({"complete", "partial"}):
        status = "partial"
    else:
        status = "failed"
    return {
        "mode": mode,
        "status": status,
        "datasets": reports,
        "cancelled": was_cancelled,
        "attempted_partitions": limits.attempted,
    }


def _csv_identity(digest: str, encoding: str, start: int = 0, end: int = 0) -> str:
    return hashlib.sha256(f"tick-csv-v1:{digest}:{encoding}:{start}:{end}".encode()).hexdigest()


def _tick_rows(
    file: Any,
    encoding: str,
    profile: Mapping[str, Any],
    cancelled: Cancelled | None,
) -> Iterator[dict[str, Any]]:
    file.seek(0)
    source = io.TextIOWrapper(file, encoding=encoding, newline="")
    try:
        reader = csv.DictReader(source, strict=True)
        fields = reader.fieldnames or []
        required = {profile["date_field"], profile["code_field"], "UpdateTime"}
        if not required.issubset(fields) or len(fields) != len(set(fields)):
            raise IngestError("期货 Tick CSV 缺少必需列或有同名列")
        for number, row in enumerate(reader, 1):
            _check_cancelled(cancelled)
            if None in row or any(value is None for value in row.values()):
                raise IngestError(f"期货 Tick CSV 数据行 {number} 与字段数量不一致")
            if any(not row[column].strip() for column in required):
                raise IngestError(f"期货 Tick CSV 数据行 {number} 缺少业务标识")
            try:
                _date(row[profile["date_field"]])
                time_of_day.fromisoformat(row["UpdateTime"])
            except ValueError:
                raise IngestError(f"期货 Tick CSV 数据行 {number} 的交易日期或时间无效") from None
            yield row
    finally:
        source.detach()


def import_tick_csv(
    store: Any,
    profile: Mapping[str, Any],
    paths: Iterable[str | Path],
    *,
    batch_size: int = 5000,
    encoding: str = "utf-8-sig",
    progress: Progress | None = None,
    cancelled: Cancelled | None = None,
) -> dict[str, Any]:
    """Stream registered Tick files into bounded transactions and resume by content hash."""
    if batch_size < 1:
        raise ValueError("CSV 批次大小须大于零")
    if profile.get("mode") != "file":
        raise ValueError("请选择文件交付数据集")
    store.initialize()
    meter = DatasetProgress(profile["id"], progress)
    meter.emit("dataset_started")
    files = []
    for item in paths:
        path = Path(item).expanduser()
        digest = None
        file_id = None
        params = {"filename": path.name}
        try:
            _check_cancelled(cancelled)
            with path.open("rb") as original, tempfile.TemporaryFile() as staged:
                hasher = hashlib.sha256()
                for block in iter(lambda: original.read(1024 * 1024), b""):
                    _check_cancelled(cancelled)
                    hasher.update(block)
                    staged.write(block)
                digest = hasher.hexdigest()
                file_id = _csv_identity(digest, encoding)
                params = {**params, "sha256": digest, "encoding": encoding}
                if store.partition_done(meter.dataset_id, file_id):
                    meter.skipped += 1
                    files.append({**params, "status": "skipped"})
                    meter.emit(
                        "partition_progress", partition_status="skipped", row_count=0,
                        partition_id=file_id, params=params,
                    )
                    continue
                rows = _tick_rows(staged, encoding, profile, cancelled)
                total = 0
                try:
                    while batch := list(itertools.islice(rows, batch_size)):
                        first = total + 1
                        last = total + len(batch)
                        partition_id = _csv_identity(digest, encoding, first, last)
                        batch_params = {**params, "first_row": first, "last_row": last}
                        total += len(batch)
                        if store.partition_done(meter.dataset_id, partition_id):
                            meter.skipped += 1
                            state, count = "skipped", 0
                        else:
                            count = store.commit_tick_batch(profile, partition_id, batch_params, batch)
                            meter.completed += 1
                            meter.rows += count
                            state = "complete"
                        meter.emit(
                            "partition_progress", partition_status=state, row_count=count,
                            partition_id=partition_id, params=batch_params,
                        )
                finally:
                    rows.close()
                _check_cancelled(cancelled)
                store.commit_partition(profile, file_id, params, [], status="complete", source_count=total)
                files.append({**params, "status": "complete", "source_count": total})
        except IngestCancelled as exc:
            meter.status = "cancelled"
            meter.message = str(exc)
            break
        except (OSError, LookupError, UnicodeError, csv.Error, IngestError, BusinessFieldError) as exc:
            if isinstance(exc, (IngestError, BusinessFieldError)):
                message = str(exc)
            else:
                message = f"无法读取期货 Tick CSV（{type(exc).__name__}）"
            if digest and file_id:
                store.record_failure(profile, file_id, params, message)
            meter.failed += 1
            files.append({**params, "status": "failed", "message": message})
            meter.emit(
                "partition_progress", partition_status="failed", row_count=0,
                partition_id=file_id, params=params, message=message,
            )
    if meter.status == "running":
        if meter.failed:
            meter.status = "partial" if meter.completed or meter.skipped else "failed"
        else:
            meter.status = "complete"
    meter.emit("dataset_finished")
    return {**meter.summary(), "files": files}
