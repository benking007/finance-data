"""Read queries and bounded response caching for the signed public API."""

import base64
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, TimeoutError, wait
import csv
from datetime import date
import hashlib
import hmac
import io
import json
import logging
import re
from threading import Lock
from time import monotonic, time
from uuid import uuid4

from fastapi import HTTPException
from fastapi.responses import Response
from sqlalchemy.exc import SQLAlchemyError

from .api_reference import MAX_QUERY_YEARS
from .business_schema import INDUSTRY_VALUATION
from .business_tables import business_tables
from .catalog import public_profiles
from .coverage import code_checked, table_coverage
from .storage import _key_fields, _versioned_profile, as_of_field_name
from .web import csv_cell, fields_for, parse_date_filter


class PublicQueryError(Exception):
    def __init__(self, error_code, message, status):
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.status = status


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _digest(value):
    return hashlib.sha256(_json(value)).hexdigest()


def _repair_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def _repair_dates(span, prefix=""):
    """Only canonical calendar dates can be compared lexically or exposed to clients."""
    first, last = span.get(prefix + "start"), span.get(prefix + "end")
    try:
        if (date.fromisoformat(first).isoformat() == first and date.fromisoformat(last).isoformat() == last
                and first <= last):
            return first, last
    except (TypeError, ValueError):
        pass
    return None


def _encode(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _decode(value):
    data = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if _encode(data) != value:
        raise ValueError("noncanonical cursor encoding")
    return data


def _open_cursor(token, secret, expected_generation):
    try:
        if not isinstance(token, str) or len(token) > 1200:
            raise ValueError
        payload, signature = token.split(".", 1)
        version, generation, scope, expiry, cursor = json.loads(_decode(payload))
        if (version != 1 or not isinstance(generation, str) or not isinstance(scope, str)
                or type(expiry) is not int or not isinstance(cursor, str)):
            raise ValueError
        proof = _decode(signature)
        if len(proof) != 32:
            raise ValueError
        if generation != expected_generation:
            raise PublicQueryError("cursor_expired", "分页已失效，请从第一页重新查询", 409)
        expected = hmac.digest(secret, payload.encode("ascii"), "sha256")
        if not hmac.compare_digest(proof, expected):
            raise ValueError
    except (ValueError, TypeError):
        raise PublicQueryError("invalid_cursor", "筛选条件或分页游标无效", 422) from None
    if expiry <= int(time()):
        raise PublicQueryError("cursor_expired", "分页已失效，请从第一页重新查询", 409)
    return scope, cursor


class _QueryCache:
    def __init__(self, *, max_bytes, max_entries, max_entry_bytes, max_queries, wait_seconds):
        if min(max_bytes, max_entries, max_entry_bytes, max_queries, wait_seconds) <= 0:
            raise ValueError("查询缓存和数据库并发限制须为正数")
        self._max_bytes = max_bytes
        self._max_entries = max_entries
        self._max_entry_bytes = min(max_entry_bytes, max_bytes)
        self._max_queries = max_queries
        self._wait_seconds = wait_seconds
        self._entries = OrderedDict()
        self._pending = {}
        self._size = 0
        self._running = 0
        self._lock = Lock()
        self._pool = ThreadPoolExecutor(max_workers=max_queries, thread_name_prefix="financedb-public-query")

    def close(self):
        self._pool.shutdown(wait=True)

    def _remove(self, key):
        _, payload = self._entries.pop(key)
        self._size -= len(payload)

    def _finish(self, key, ttl, payload):
        with self._lock:
            self._running -= 1
            if key is None:
                return
            del self._pending[key]
            if payload is None or len(payload) > self._max_entry_bytes:
                return
            while self._entries and (self._size + len(payload) > self._max_bytes
                                     or len(self._entries) >= self._max_entries):
                self._remove(next(iter(self._entries)))
            self._entries[key] = (monotonic() + ttl, payload)
            self._size += len(payload)

    def _load(self, key, ttl, load):
        payload = None
        try:
            result = load()
            if key is not None:
                payload = _json(result)
                return payload
            return result
        except (SQLAlchemyError, RuntimeError) as exc:
            raise PublicQueryError("database_unavailable", "业务库暂时不可用", 503) from exc
        finally:
            self._finish(key, ttl, payload)

    def read(self, key, ttl, load):
        cached = None
        with self._lock:
            if key is not None and key in self._entries:
                expiry, payload = self._entries[key]
                if expiry > monotonic():
                    self._entries.move_to_end(key)
                    cached = payload
                else:
                    self._remove(key)
            if cached is None:
                future = self._pending.get(key)
                if future is None:
                    if self._running >= self._max_queries:
                        raise PublicQueryError("query_busy", "数据库查询繁忙，请稍后重试", 503)
                    future = self._pool.submit(self._load, key, ttl, load)
                    self._running += 1
                    if key is not None:
                        self._pending[key] = future
        if cached is not None:
            return json.loads(cached)
        try:
            result = future.result(timeout=self._wait_seconds)
        except TimeoutError:
            # The query still occupies the same slot until it actually exits.
            raise PublicQueryError("query_timeout", "数据库查询超时，请稍后重试", 503) from None
        return json.loads(result) if key is not None else result


class PublicQuery:
    def __init__(self, store, profiles, cursor_secret, *,
                 cache_bytes=256 * 1024**2, cache_entries=8192, cache_entry_bytes=512 * 1024,
                 max_db_queries=8, wait_seconds=5, cursor_seconds=1800):
        if not isinstance(cursor_secret, bytes) or len(cursor_secret) < 32 or not 1 <= cursor_seconds <= 86400:
            raise ValueError("分页签名密钥或有效期无效")
        self.store = store
        self.profiles = public_profiles(profiles)
        self.business_fields = {name: tuple(table.c.keys()) for name, table in business_tables.items()}
        if getattr(store, "read_only", False) and INDUSTRY_VALUATION in self.profiles:
            # An API instance started before the workbench upgrade must still serve the old projections.
            stored = store.stored_fields(INDUSTRY_VALUATION)
            self.business_fields[INDUSTRY_VALUATION] = tuple(
                name for name in self.business_fields[INDUSTRY_VALUATION] if name in stored)
        self._generation = uuid4().hex
        self._repair_revisions = {}
        self._notice_warning = False
        self._cursor_secret = cursor_secret
        self._cursor_seconds = cursor_seconds
        self._cache = _QueryCache(max_bytes=cache_bytes, max_entries=cache_entries,
                                  max_entry_bytes=cache_entry_bytes, max_queries=max_db_queries,
                                  wait_seconds=wait_seconds)
        # Coverage is shared across grants. Only schedule visible, dated tables,
        # and keep slow scans out of the interactive query slots.
        self._coverage_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="catalog-coverage")
        self._coverage_lock = Lock()
        self._coverage = {}

    def close(self):
        self._coverage_pool.shutdown(wait=True, cancel_futures=True)
        self._cache.close()

    def _columns(self, dataset_id, policy, *, required=True):
        registered = self.business_fields.get(dataset_id) if dataset_id in self.profiles else None
        if not registered:
            if required:
                raise PublicQueryError("dataset_not_found", "数据集不存在或未开放", 404)
            return ()
        scopes = policy.scopes
        if scopes is not None and dataset_id not in scopes:
            visible = ()
        else:
            allowed = scopes[dataset_id] if scopes is not None else None
            visible = registered if allowed is None else tuple(name for name in registered if name in allowed)
        if not visible and required:
            raise PublicQueryError("dataset_forbidden", "此账号未获授权读取该数据集", 403)
        return visible

    def _dashboard_repairs(self):
        """Read one cache-invalidation notice per uncached catalog, never expose the job or its payload."""
        read = getattr(self.store, "read_operation", None)
        if read is None:
            return {}
        try:
            notice = read("dashboard_repair_notice")
        except (SQLAlchemyError, ValueError):
            # A read-only release may not include the workbench's operation_state table.
            if not self._notice_warning:
                logging.getLogger(__name__).warning("未能读取看板修复通知，请检查目标库的通知记录和读取权限")
                self._notice_warning = True
            return {}
        self._notice_warning = False
        if not isinstance(notice, dict) or not isinstance(notice.get("datasets"), dict):
            return {}
        repairs = {}
        for name, span in notice["datasets"].items():
            if name not in self.profiles or not isinstance(span, dict):
                continue
            revision = span.get("id", notice.get("id"))
            bounds = _repair_dates(span)
            if not _repair_id(revision) or not bounds:
                continue
            first, last = bounds
            item = repairs[name] = {"id": revision, "start": first, "end": last}
            # Invalid or incomplete change metadata must fall back to the cumulative range.
            changed, previous = _repair_dates(span, "change_"), span.get("previous_id")
            if (changed and first <= changed[0] and changed[1] <= last
                    and (previous is None or (_repair_id(previous) and previous != revision))):
                item.update(change_start=changed[0], change_end=changed[1])
                if previous:
                    item["previous_id"] = previous
        # A matching row query may still be in the 30-second cache when the dashboard sees this notice.
        self._repair_revisions.update({name: span["id"] for name, span in repairs.items()})
        return repairs

    def _attach_coverage(self, rows):
        # Only enrich freshly decoded copies. A pending result must never be
        # frozen into the five-minute catalog cache or leak into another scope.
        deadline = monotonic() + 0.25
        for row in rows:
            name = row["id"]
            if not row["date_field"] or not code_checked(name):
                continue
            row.update(coverage_basis="code", complete_date=None, coverage_ratio=None,
                       covered_codes=None, expected_codes=None, updated=False)
            if not row["max_date"]:
                continue
            stamp = (row["max_date"], row["row_count"])
            with self._coverage_lock:
                previous, expires, task = self._coverage.get(name, (None, 0, None))
                if task is None or (task.done() and (previous != stamp or expires <= monotonic())):
                    task = self._coverage_pool.submit(table_coverage, self.store, name,
                                                      stats={"max_date": row["max_date"]})
                    self._coverage[name] = stamp, monotonic() + 300, task
                elif previous != stamp:
                    row["coverage_pending"] = True
                    continue
            if not task.done() and wait([task], timeout=max(0, deadline - monotonic())).not_done:
                row["coverage_pending"] = True
                continue
            try:
                summary = task.result()
            except (SQLAlchemyError, RuntimeError, ValueError, AttributeError, TimeoutError):
                logging.getLogger(__name__).warning("暂时无法核对 %s 的代码覆盖范围", name)
                row["coverage_unavailable"] = True
                with self._coverage_lock:
                    if self._coverage.get(name, (None, None, None))[2] is task:
                        del self._coverage[name]
            else:
                for key in ("complete_date", "coverage_ratio", "expected_codes", "covered_codes", "updated"):
                    row[key] = summary[key]

    def _describe(self, dataset_id, columns, stats, csv_allowed, repairs):
        profile = self.profiles[dataset_id]
        date_field = profile.get("date_field")
        code_field = profile.get("code_field")
        return {
            "id": dataset_id,
            "title": profile.get("title") or dataset_id,
            "category": profile.get("category") or "其他",
            "description": profile.get("description") or "",
            "mode": profile.get("mode") or "",
            "history_start": profile.get("history_start") if date_field in columns else None,
            "date_field": date_field if date_field in columns else None,
            "code_field": code_field if code_field in columns else None,
            # A column restriction can change without moving the latest observation.
            **({"visible_fields": list(columns)} if columns != self.business_fields[dataset_id] else {}),
            "row_count": stats.get("row_count", 0),
            "min_date": stats.get("min_date") if date_field in columns else None,
            "max_date": stats.get("max_date") if date_field in columns else None,
            "point_in_time": profile.get("point_in_time") or "latest",
            "point_in_time_note": (
                "默认返回最新入库值，不是时点值。可用 as_of 按公告日截止筛选。"
                if (profile.get("point_in_time") == "as_reported")
                else "返回最新入库值，不是时点值。"
            ),
            "date_query": bool(profile.get("date_field")),
            "keyless": not bool(profile.get("key")),
            "coexistence": not bool(profile.get("key")),
            **({"read_policy": "返回全部并存行，不按代码合并成一行"} if not profile.get("key") else {}),
            "staggered": bool(profile.get("staggered_disclosure")),
            "last_sync": None,
            **({"dashboard_repair": repairs[dataset_id]} if date_field in columns and dataset_id in repairs else {}),
            "queryable": True,
            "can_export": csv_allowed,
        }

    def datasets(self, policy):
        visible = [(name, columns) for name in self.profiles if (columns := self._columns(name, policy, required=False))]
        if not visible:
            return {"datasets": []}

        def load():
            repairs = self._dashboard_repairs()
            stats = self.store.dataset_count_summaries()
            return {"datasets": [self._describe(name, columns, stats.get(name, {}), policy.csv, repairs)
                                 for name, columns in visible]}

        key = _digest(["datasets", visible, policy.csv])
        result = self._cache.read(key, 300, load)
        self._attach_coverage(result["datasets"])
        return result

    def dataset(self, dataset_id, policy):
        columns = self._columns(dataset_id, policy)
        profile = self.profiles[dataset_id]

        def load():
            repairs = self._dashboard_repairs()
            stats = self.store.dataset_count_summaries(dataset_id).get(dataset_id, {})
            return {
                **self._describe(dataset_id, columns, stats, policy.csv, repairs),
                "fields": [field for field in fields_for(profile) if field["name"] in columns],
                "key": [name for name in profile.get("key", []) if name in columns],
            }

        key = _digest(["dataset", dataset_id, columns, policy.csv])
        result = self._cache.read(key, 300, load)
        self._attach_coverage([result])
        return result

    def _sign_cursor(self, query, cursor):
        payload = _encode(_json([1, self._generation, query, int(time()) + self._cursor_seconds, cursor]))
        signature = hmac.digest(self._cursor_secret, payload.encode("ascii"), "sha256")
        return f"{payload}.{_encode(signature)}"

    def _read_cursor(self, query, token):
        scope, cursor = _open_cursor(token, self._cursor_secret, self._generation)
        if scope != query:
            raise PublicQueryError("invalid_cursor", "筛选条件或分页游标无效", 422)
        return cursor

    def rows(self, dataset_id, policy, *, code=None, start=None, end=None, as_of=None, fields=None, cursor=None,
             limit=100, file_format="json"):
        columns = self._columns(dataset_id, policy)
        profile = self.profiles[dataset_id]
        if file_format not in {"json", "csv"} or type(limit) is not int or not 1 <= limit <= 1000:
            raise PublicQueryError("invalid_query", "查询格式或每页行数无效", 422)
        if file_format == "csv" and not policy.csv:
            raise PublicQueryError("csv_forbidden", "此凭证未授权 CSV 导出", 403)
        if code is not None:
            if profile.get("code_field") not in columns:
                raise PublicQueryError("invalid_query", "该数据集不支持指定证券代码", 422)
            if not isinstance(code, str) or not 1 <= len(code) <= 128 or not code.isprintable():
                raise PublicQueryError("invalid_query", "证券代码长度或字符无效", 422)
        if (start is not None or end is not None) and profile.get("date_field") not in columns:
            raise PublicQueryError("invalid_query", "该数据集不支持日期筛选", 422)
        try:
            first, last = parse_date_filter(start), parse_date_filter(end)
            as_of_day = parse_date_filter(as_of)
        except HTTPException as exc:
            raise PublicQueryError("invalid_query", exc.detail, 422) from None
        if first and last and (last < first or (last - first).days > MAX_QUERY_YEARS * 366):
            raise PublicQueryError("invalid_query", f"日期顺序无效或跨度超过 {MAX_QUERY_YEARS} 年", 422)
        if as_of_day:
            field = as_of_field_name(profile, business_tables[dataset_id])
            if field not in columns:
                raise PublicQueryError("invalid_query", "该数据集不支持按公告日做 as-of 筛选", 422)
            keys = _key_fields(profile)
            if _versioned_profile(profile) and field not in keys and not set(keys).issubset(columns):
                raise PublicQueryError("invalid_query", "按公告日还原修订需要完整业务键", 422)
        if fields is None:
            requested = columns
        else:
            if not isinstance(fields, str) or len(fields) > 4000:
                raise PublicQueryError("invalid_query", "字段参数无效", 422)
            requested = tuple(dict.fromkeys(field.strip() for field in fields.split(",") if field.strip()))
            if not requested or not set(requested) <= set(columns):
                raise PublicQueryError("invalid_query", "fields 包含未开放字段", 422)
        query = _digest([dataset_id, code, first.isoformat() if first else None, last.isoformat() if last else None,
                         as_of_day.isoformat() if as_of_day else None, columns, requested, limit, policy.csv])
        marker = None if cursor is None else self._read_cursor(query, cursor)
        visible_fields = None if columns == self.business_fields[dataset_id] else columns

        def load():
            try:
                result = self.store.query_rows(profile, code=code, start=first, end=last, as_of=as_of_day,
                                               cursor=marker, limit=limit, fields=requested,
                                               visible_fields=visible_fields)
            except (ValueError, TypeError):
                raise PublicQueryError("invalid_cursor", "筛选条件或分页游标无效", 422) from None
            rows = [{name: row.get(name) for name in requested} for row in result["rows"]]
            return {"dataset_id": dataset_id, "rows": rows, "fields": list(requested),
                    "next_cursor": result["next_cursor"], "page_count": len(rows)}

        if file_format == "csv":
            result = self._cache.read(None, 0, load)
            payload = io.StringIO()
            writer = csv.writer(payload)
            writer.writerow(requested)
            writer.writerows([csv_cell(row[name]) for name in requested] for row in result["rows"])
            return Response("\ufeff" + payload.getvalue(), media_type="text/csv",
                            headers={"Content-Disposition": f'attachment; filename="{dataset_id}.csv"'})
        key = _digest(["rows", query, marker, self._repair_revisions.get(dataset_id)])
        result = self._cache.read(key, 30, load)
        if result["next_cursor"]:
            result["next_cursor"] = self._sign_cursor(query, result["next_cursor"])
        return result
