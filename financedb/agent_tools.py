"""Bounded, read-only tools for a single dashboard question."""
from __future__ import annotations

import asyncio
from datetime import date
import json
import math
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .realtime import REALTIME_DATASETS, RESTRICTED_REALTIME


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ReadDashboard(Request):
    """查全站快照明细。page 用 # 路由，path 用点分隔对象键或数组下标，空路径先看目录。"""
    page: str = Field(max_length=64)
    path: str = Field("", max_length=200)
    offset: int = Field(0, ge=0)
    limit: int = Field(20, ge=1, le=50)


class DatasetInfo(Request):
    """查询当前可用表、字段、含义、日期及覆盖范围。dataset 留空列出可用数据集。"""
    dataset: str = ""


class QueryRows(Request):
    """按字段读取金融数据库。历史日期 YYYY-MM-DD。as_of 仅适用于按公告日截取的表。实时表用 codes。新闻用 latest。"""
    dataset: str
    fields: list[str] = Field(default_factory=list, max_length=30)
    code: str = Field("", max_length=64)
    start: date | None = None
    end: date | None = None
    as_of: date | None = None
    codes: list[str] = Field(default_factory=list, max_length=20)
    latest: bool = False
    limit: int = Field(30, ge=1, le=200)
    page: int = Field(1, ge=1, le=5)


class CompareSeries(Request):
    """查询一个代码的日期序列，按日期对齐后计算区间涨跌幅、首尾差、总和、平均、末值分位。可传第二序列做同期比较。"""
    dataset: str
    code: str
    field: str
    start: date
    end: date
    other_dataset: str = ""
    other_code: str = ""
    other_field: str = ""
    as_of: date | None = None


class Calculate(Request):
    """对按时间先后排列的数值计算。pct_change 是首尾涨跌百分比，percentile 是末值分位百分比，gold_cny 输入美元/盎司和美元兑人民币，输出元/克。"""
    operation: Literal["sum", "mean", "difference", "ratio", "pct_change", "percentile", "gold_cny", "silver_cny"]
    values: list[float] = Field(min_length=1, max_length=500)


TYPES = {"read_dashboard": ReadDashboard, "dataset_info": DatasetInfo, "query_rows": QueryRows,
         "compare_series": CompareSeries, "calculate": Calculate}
STATUS = {"read_dashboard": "正在核对看板读数", "dataset_info": "正在查找数据集", "query_rows": "正在查数",
          "compare_series": "正在对齐交易日期", "calculate": "正在计算"}


def definitions(has_api):
    result = []
    for name, cls in TYPES.items():
        if not has_api and name not in {"read_dashboard", "calculate"}:
            continue
        schema = cls.model_json_schema()
        result.append({"type": "function", "function": {"name": name, "description": schema.pop("description"),
                                                       "parameters": schema}})
    return result


def calculate(operation, values):
    first, last = values[0], values[-1]
    if operation == "sum":
        return math.fsum(values)
    if operation == "mean":
        return math.fsum(values) / len(values)
    if operation == "percentile":
        return sum(x <= last for x in values) * 100 / len(values)
    if len(values) < 2:
        raise ValueError
    if operation == "difference":
        return last - first
    if operation == "pct_change" and first:
        return (last / first - 1) * 100
    if len(values) == 2:
        if operation == "ratio" and last:
            return first / last
        if operation in ("gold_cny", "silver_cny") and min(values) > 0:
            return first * last / 31.1034768 * (1000 if operation == "silver_cny" else 1)
    raise ValueError


def _pick(row, fields):
    return {k: row[k] for k in fields if k in row}


def _bounded(result):
    value = json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(value) > 12000:
        return '{"error":"结果太大，请缩小日期、字段或条数。不要把局部结果当成全量。"}'
    return value


class Tools:
    def __init__(self, snapshot, client, allowed, page):
        self.snapshot = snapshot
        self.api = client
        self.allowed = allowed
        self.page = page
        self.catalog = {}
        self.datasets = set()
        self.sources = {}
        self.cursors = {}
        self.errors = []
        if snapshot and page in snapshot.summary:
            self.sources[page] = snapshot.source(page)

    async def catalog_scope(self):
        if not self.allowed or self.api is None:
            return {}
        async def listing(realtime):
            path = "/v1/realtime" if realtime else "/v1/datasets"
            try:
                rows = (await self._get(path))["datasets"]
                for item in rows:
                    name = item["id"]
                    if name not in self.allowed or self._realtime(name) != realtime:
                        continue
                    visible = item.get("visible_fields")
                    fields = [f for f in self.allowed[name] if visible is None or f in visible]
                    if not fields:
                        continue
                    info = _pick(item, ["title", "min_date", "max_date", "complete_date", "updated",
                                        "point_in_time", "coverage_pending", "coverage_unavailable"])
                    for field in ("date_field", "code_field"):
                        if item.get(field) in fields:
                            info[field] = item[field]
                    self.catalog[name] = {**info, "fields": fields, "realtime": realtime}
            except (httpx.HTTPError, ValueError, TypeError, KeyError):
                self.errors.append("catalog")
        await asyncio.gather(*(listing(kind) for kind in {self._realtime(name) for name in self.allowed}))
        return {name: item["fields"] for name, item in self.catalog.items()}

    @staticmethod
    def _realtime(name):
        return name in REALTIME_DATASETS or name in RESTRICTED_REALTIME

    async def _get(self, path, params=None):
        response = await self.api.get(path, params=params)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError
        return result

    def _source(self, name, detail):
        title = self.catalog[name].get("title") or name
        self.datasets.add(name)
        self.sources[(name, detail)] = {"title": title, "detail": f"{name} · {detail}"}

    async def _query(self, query):
        name = query.dataset
        info = self.catalog[name]
        fields = query.fields or info["fields"]
        if not set(fields) <= set(info["fields"]):
            raise ValueError
        if query.start and query.end and query.start > query.end:
            raise ValueError
        if query.as_of and info.get("point_in_time") != "as_reported":
            raise ValueError
        if info["realtime"] or query.latest:
            if query.start or query.end or query.as_of or query.page != 1 or query.code:
                raise ValueError
            if info["realtime"]:
                if not query.codes or query.latest:
                    raise ValueError
                result = await self._get(f"/v1/realtime/{name}", {"codes": ",".join(query.codes)})
                detail = "实时报价"
            elif name == "sina_flash_news" and not query.codes:
                result = await self._get("/v1/datasets/sina_flash_news/latest")
                detail = "最新快讯"
            else:
                raise ValueError
            rows = result["rows"]
            meta = _pick(result, ["status", "missing_codes", "checked_at"])
            if any(r.get("stale") for r in rows):
                meta["contains_stale"] = True
                detail += " · 含最近报价"
            times = [str(r["source_time"]) for r in rows if r.get("source_time") and "source_time" in fields]
            self._source(name, detail + (" · " + max(times) if times else ""))
            return {**meta, "rows": [_pick(r, fields) for r in rows[:query.limit]], "more": len(rows) > query.limit}
        if query.codes:
            raise ValueError
        params = {k: v for k, v in query.model_dump(mode="json", exclude_none=True).items()
                  if k in ("start", "end", "code", "as_of", "limit") and v}
        params["fields"] = ",".join(fields)
        stamp = (name, tuple(sorted(params.items())))
        if query.page > 1:
            params["cursor"] = self.cursors[stamp, query.page]
        result = await self._get(f"/v1/datasets/{name}/rows", params)
        if result.get("next_cursor"):
            self.cursors[stamp, query.page + 1] = result["next_cursor"]
        rows = [_pick(row, fields) for row in result["rows"]]
        date_key = info.get("date_field")
        dates = [str(row[date_key]) for row in rows if row.get(date_key)]
        interval = f"{min(dates)} 至 {max(dates)}" if dates else f"{len(rows)} 条"
        self._source(name, " · ".join(x for x in (query.code, interval,
                     f"公告截至 {query.as_of}" if query.as_of else "") if x))
        return {"rows": rows, "more": bool(result.get("next_cursor")), "page": query.page}

    async def _series(self, q, name, code, field):
        info = self.catalog[name]
        key = info["date_field"]
        if not code or not info.get("code_field") or field not in info["fields"]:
            raise ValueError
        query = QueryRows(dataset=name, fields=[key, field], code=code, start=q.start, end=q.end,
                          as_of=q.as_of, limit=200)
        values = {}
        for page in range(1, 6):
            result = await self._query(query.model_copy(update={"page": page}))
            for row in result["rows"]:
                stamp = str(row[key])
                if stamp in values or not row[key] or not math.isfinite(float(row[field])):
                    raise ValueError
                values[stamp] = float(row[field])
            if not result["more"]:
                return values
        raise ValueError

    async def _compare(self, q):
        series = [await self._series(q, q.dataset, q.code, q.field)]
        if q.other_dataset or q.other_code or q.other_field:
            series.append(await self._series(q, q.other_dataset or q.dataset, q.other_code or q.code,
                                             q.other_field or q.field))
        days = sorted(set.intersection(*(set(s) for s in series)))
        if len(days) < 2:
            raise ValueError
        summaries = []
        for item in series:
            values = [item[d] for d in days]
            metrics = ["difference", "sum", "mean", "percentile"]
            if values[0] > 0:
                metrics.append("pct_change")
            summaries.append({"first": values[0], "last": values[-1], "available": len(item),
                              **{k: calculate(k, values) for k in metrics}})
        return {"start": days[0], "end": days[-1], "common_dates": len(days), "series": summaries}

    async def call(self, name, arguments):
        try:
            q = TYPES[name].model_validate_json(arguments)
            if isinstance(q, ReadDashboard):
                result = self.snapshot.read(q.page, q.path, q.offset, q.limit)
                self.sources[q.page] = self.snapshot.source(q.page)
            elif isinstance(q, DatasetInfo):
                if not q.dataset:
                    result = {k: v.get("title", k) for k, v in self.catalog.items()}
                else:
                    result = self.catalog[q.dataset].copy()
                    if not result["realtime"]:
                        data = await self._get("/v1/datasets/" + q.dataset)
                        result["definitions"] = [x for x in data.get("fields", []) if x["name"] in result["fields"]]
            elif isinstance(q, QueryRows):
                result = await self._query(q)
            elif isinstance(q, CompareSeries):
                result = await self._compare(q)
            else:
                result = {"value": calculate(q.operation, q.values)}
            return _bounded(result)
        except httpx.HTTPStatusError as exc:
            self.errors.append(f"api_{exc.response.status_code}")
            if exc.response.status_code in (401, 403):
                self.catalog.clear()
                raise PermissionError from None
        except (ValidationError, ValueError, KeyError, TypeError, OverflowError, httpx.HTTPError):
            self.errors.append("tool_" + (name if name in TYPES else "invalid"))
        return '{"error":"未取得可核实的数据，请核对字段、日期、代码和当前可读范围。"}'
