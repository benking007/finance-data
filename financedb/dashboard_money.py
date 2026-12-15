"""Verify CN money supply gaps against the same upstream during dashboard repairs."""

from collections.abc import Mapping
from concurrent.futures import Future, wait
import re
from threading import Lock

from . import ops_log
from .computed import _float
from .ingest import IngestCancelled, IngestError, _check_cancelled


def _month(value):
    if (not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}(?:0[1-9]|1[0-2])", value)
            or value.startswith("0000")):
        raise IngestError("货币供应量月份不符合 YYYYMM 格式")
    return value


def _trace(month, method, result):
    labels = {"m": "单月查询", "start_m/end_m": "同月区间查询", "snapshot": "历史快照"}
    outcomes = {"empty": "没有该月记录", "invalid": "M2 同比无效", "complete": "已取得有效的 M2 同比",
                "failed": "查询或校验失败"}
    ops_log.emit("dashboard.money_query", "INFO", kind="request", dataset_id="cn_m", source="tushare",
                 phase="fetch", status=result, message=f"货币供应量 {month} {labels[method]}，{outcomes[result]}。",
                 detail={"month": month, "method": method})


class MoneySupplyClient:
    """Wrap one repair run. Transport retries, rate limits and metrics stay with the caller's client."""

    def __init__(self, client, original_profile):
        self.inner = client
        self._profile = original_profile
        self._lock = Lock()
        self._snapshot = None
        self._empty = set()

    def __getattr__(self, name):
        if name == "inner":
            raise AttributeError(name)
        return getattr(self.inner, name)

    @property
    def empty_months(self):
        with self._lock:
            return self._empty.copy()

    def _read(self, params, cancelled, expected=None):
        # Use the original required response columns even though writes allow sparse updates.
        _check_cancelled(cancelled)
        rows = self.inner.query(self._profile, params, cancelled=cancelled)
        _check_cancelled(cancelled)
        if not isinstance(rows, (list, tuple)):
            raise IngestError("货币供应量查询未返回记录列表")
        if len(rows) >= (self._profile.get("row_limit") or 5000):
            raise IngestError("货币供应量响应达到行数上限，无法核实月份覆盖")
        indexed = {}
        for row in rows:
            if not isinstance(row, Mapping):
                raise IngestError("货币供应量记录格式无效")
            stamp = _month(row.get("month"))
            if expected is not None and stamp != expected:
                raise IngestError("货币供应量查询返回了目标月份以外的记录")
            if stamp in indexed:
                raise IngestError("货币供应量查询返回了重复月份")
            indexed[stamp] = row
        return indexed

    def _history(self, cancelled):
        # A single fetch worker publishes either the snapshot or its error. Waiters
        # can stop without blocking on the request or consuming an extra API quota.
        with self._lock:
            owner = self._snapshot is None
            if owner:
                self._snapshot = Future()
            snapshot = self._snapshot
        if owner:
            try:
                snapshot.set_result(self._read({}, cancelled))
            except BaseException as error:
                snapshot.set_exception(error)
                raise
        while not snapshot.done():
            _check_cancelled(cancelled)
            wait([snapshot], timeout=0.1)
        _check_cancelled(cancelled)
        return snapshot.result()

    def query(self, profile, params, *, cancelled=None):
        if profile.get("id") != "cn_m":
            return self.inner.query(profile, params, cancelled=cancelled)
        if set(params) != {"m"}:
            return self.inner.query(self._profile, params, cancelled=cancelled)
        stamp = _month(params["m"])
        month = f"{stamp[:4]}-{stamp[4:]}"
        with self._lock:
            self._empty.discard(month)
        found = False
        for method, selectors in (("m", params), ("start_m/end_m", {"start_m": stamp, "end_m": stamp}),
                                  ("snapshot", None)):
            _check_cancelled(cancelled)
            try:
                index = self._history(cancelled) if selectors is None else self._read(selectors, cancelled, stamp)
            except IngestCancelled:
                raise
            except IngestError:
                _trace(month, method, "failed")
                raise
            row = index.get(stamp)
            if row is None:
                _trace(month, method, "empty")
                continue
            found = True
            if _float(row.get("m2_yoy")) is None:
                _trace(month, method, "invalid")
                continue
            if method != "m":
                _trace(month, method, "complete")
            return [{key: value for key, value in row.items()
                     if value is not None and not (isinstance(value, str) and not value.strip())}]
        _check_cancelled(cancelled)
        if found:
            raise IngestError(f"货币供应量 {month} 已有记录，但 M2 同比无效")
        with self._lock:
            self._empty.add(month)
        return []
