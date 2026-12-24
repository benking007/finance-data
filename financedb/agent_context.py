"""Read one turn's board from published dashboard endpoints, without database access."""
from __future__ import annotations

import asyncio
from datetime import date, timedelta
import json
import math
import time

import httpx

# These keys are also the only possible destinations for source links.
PAGES = {
    "#market": ("全球市场读数", "日线收盘。组合按成员交易日并集每日再平衡，缺行情沿用上一交易日价格，spark 是抽样图点"),
    "#macro": ("宏观数据读数", "逐项看日期或统计月。美元指数涨跌幅按相邻收盘复算，利差取两边共同日"),
    "#macro/fedscope": ("美联储观察台", "observed 是实测值，calendar 是日程。概率按观察日和目标会议分别读取"),
    "#industry": ("申万行业估值", "整体法 PE-TTM，pct 为历史分位%，默认近10年。明细 windows 含 5y、10y、all"),
    "#industry/dividend": ("红利擂台", "指数税前股息率和近5年分位，单位%。基金净值按参考日期"),
    "#flow": ("主力资金", "东财，元。沪深主力净额看 market.net，行业层级重叠，totalNet 仅样本合计"),
    "#flow/rotation": ("行业轮动", "申万一级，活跃股超配 excess_share 为百分点，成交占比不表示资金净额"),
    "#flow/crowding": ("A 股拥挤度", "rows 依次为日期、成交前5%占比%、三年分位%、成交额亿元、上证收盘。参考与全A分开"),
    "#flow/crowd": ("行业拥挤度", "申万一级，成交占比和等权换手率，_pct 为近3年历史分位%"),
    "#flow/etf": ("ETF 申赎", "沪深可比样本。份额变化万份×当日净值，金额万元。totals 缺失时无合计"),
    "#metals": ("金银读数", "日线。FXCM 美元/盎司，境内和折算价金元/克、银元/千克，Spread 为同日溢价%"),
    "#metals/reserves": ("央行黄金储备", "吨。持有量按各主体报告月，净变动为同源相邻月全部可比主体"),
    "#tracker": ("汪汪队跟踪器", "合计含 20 只重点 ETF。成交额、估算净申购金额单位为亿元，份额单位为亿份。"),
}
_STUDIES = {"#macro/fedscope": "fedscope", "#industry/dividend": "dividend",
            "#flow/crowding": "crowding", "#metals/reserves": "reserves"}
_OFFLINE = {"assets": "/api/assets", "macro": "/api/macro", "industry": "/api/industry",
            "flow": "/api/flow?part=daily", "metals": "/api/metals", "tracker": "/api/tracker",
            **{topic: "/api/studies/" + topic for topic in _STUDIES.values()},
            **{topic + "_ref": "/api/studies/" + topic + "/reference" for topic in _STUDIES.values()}}
_VERSION = "/api/readings-version"

_BASIS = {
    "#market": "组合净值取成员交易日并集，缺行情沿用上一交易日价格",
    "#macro": "各项指标按统计期或报价日标注",
    "#macro/fedscope": "会议概率按观察日和目标会议区分",
    "#industry": "整体法 PE-TTM 在所选历史区间的分位",
    "#industry/dividend": "指数税前股息率及近五年分位",
    "#flow": "沪深市场净额与行业排名分别统计",
    "#flow/rotation": "申万一级行业活跃股成交占比",
    "#flow/crowding": "成交额前 5% 股票的成交占比",
    "#flow/crowd": "申万一级行业成交占比和等权换手率",
    "#flow/etf": "按份额变化和当日净值估算申赎金额",
    "#metals": "美元按盎司计价，人民币黄金按克、白银按千克计价",
    "#metals/reserves": "各央行最新报告月的黄金储备，单位为吨",
    "#tracker": "20 只重点 ETF，按份额变化和当日净值估算净申购",
}


def _pick(row, fields):
    return {k: row[k] for k in fields.split() if k in row and row[k] is not None}


def _object(value):
    return value if isinstance(value, dict) else {}


def _top(rows, key, fields, n=3):
    valid = [r for r in rows if isinstance(r.get(key), (int, float))]
    return [_pick(row, fields) for row in sorted(valid, key=lambda r: -r[key])[:n]]


def _tracker(data):
    """Match tracker-flows.js: whole shares, round each subscription to cents, never fill a gap."""
    history = data.get("history", {})
    core = {r["code"]: r["index"] for r in data.get("reference", {}).get("items", []) if r["group"] == "core"}
    if len(core) != 20:
        return {}
    shares, nav = history.get("shares_history", {}), history.get("nav_history", {})
    days = history.get("sessions") or sorted(shares)
    last = history.get("latest_daily_date")
    result = _pick(history, "latest_daily_date latest_share_date calendar_verified")
    if last:
        amounts = {code: rows[-1]["amount_yi"] for code, rows in history.get("daily", {}).items()
                   if code in core and rows and rows[-1]["date"] == last and rows[-1]["amount_yi"] >= 0}
        if len(amounts) == 20:
            result["turnoverYi"] = round(math.fsum(amounts.values()), 8)

    def cents(prev, day):
        if not history.get("calendar_verified"):
            start = date.fromisoformat(prev)
            if date.fromisoformat(day) - start != timedelta(days=3 if start.weekday() == 4 else 1):
                return None
        grouped = {}
        for code, index in core.items():
            a = shares.get(prev, {}).get(code)
            b = shares.get(day, {}).get(code)
            price = nav.get(day, {}).get(code)
            if not all(v and v > 0 for v in (a, b, price)):
                return None
            delta = math.floor(b * 1e8 + .5) - math.floor(a * 1e8 + .5)
            grouped[index] = grouped.get(index, 0) + math.floor(delta * price * 100 + .5)
        return grouped

    # Walk backwards to the last complete flow day. Gaps inside a window invalidate that window.
    sums = {}
    n = 0
    for i in range(len(days) - 1, 0, -1):
        group = cents(days[i - 1], days[i])
        if group is None:
            if n:
                break
            continue
        if not n:
            result["netAsOf"] = days[i]
        for index, value in group.items():
            sums[index] = sums.get(index, 0) + value
        n += 1
        if n in (1, 5, 20, 60):
            result.setdefault("netYi", {})[str(n)] = sum(sums.values()) / 1e10
        if n == 5:
            result["byIndex5dYi"] = {index: value / 1e10 for index, value in sums.items()}
        if n == 60:
            break
    return result


def _pages(data):
    flow = data["flow"]
    recent = _object(data.get("recent"))
    news, sector = _object(recent.get("news")), _object(recent.get("sector"))
    rotation = {**_object(flow.get("rotation")), "participation": sector.get("participation")}
    return {
        "#market": {**data["assets"], "headlines": news.get("assets", {})},
        "#macro": data["macro"], "#industry": data["industry"],
        "#flow": {**_pick(flow, "market latest month updatedAt reason"),
                  "live": {**sector, "market": recent.get("market")}},
        "#flow/crowd": rotation, "#flow/rotation": rotation, "#flow/etf": _object(flow.get("etf")),
        "#metals": {**data["metals"], "headlines": news.get("metals", {})}, "#tracker": data["tracker"],
        **{page: {**data[topic], "reference": data[topic + "_ref"]} for page, topic in _STUDIES.items()},
    }


def _readings(page, d):
    ref = d.get("reference") or {}
    if page == "#market":
        portfolio = d.get("portfolio") or {}
        return {**_pick(d, "asOf portfolioNotice"), "portfolio": _pick(portfolio, "stats stale"),
                "assets": [_pick(r, "name date price unit chgPct source placeholder") for r in d.get("assets", [])]}
    if page == "#macro":
        return {**_pick(d, "asOf"), "cards": [_pick(r, "name v unit date dataset prev prevDate chg deltaBp placeholder")
                                              for r in d.get("cards", [])]}
    if page == "#macro/fedscope":
        observed = d.get("observed", [])
        result = {"observed": [_pick(r, "name value unit date") for r in observed],
                  "asOf": max((r["date"] for r in observed), default=None),
                  **_pick(d, "synced feedWarnings")}
        if d.get("fedwatch"):
            watch = d["fedwatch"]
            result["fedwatch"] = {**_pick(watch, "asOf meeting"), "ranges": watch["ranges"][:5]}
        elif ref:
            policy = ref.get("policy", {})
            result["reference"] = {**_pick(ref, "asOf"), "meeting": policy.get("next", {}).get("decision"),
                                   "hike25bpPct": policy.get("hikeProb", {}).get("v")}
        return result
    if page == "#industry":
        return {**_pick(d, "asOf ranked defaultWindow"),
                "columns": "行业、PE倍数、近5年/近10年/全部历史分位%",
                "items": [[r["name"], r.get("pe"), *(r.get("windows", {}).get(w, {}).get("pe", {}).get("pct")
                                                        for w in ("5y", "10y", "all"))] for r in d.get("items", [])]}
    if page == "#industry/dividend":
        current = d.get("dividend")
        rows = ([dict(name=k, **v) for k, v in current["indices"].items()]
                if current else ref.get("indices", []))
        return {"asOf": current["asOf"] if current else ref.get("yieldDate"), "reference": not current,
                "source": current["source"] if current else "参考快照", "navDate": ref.get("navDate"),
                "highestGross": _top(rows, "gross", "name gross percentile")}
    if page == "#flow":
        def ranks(block):
            block = block or {}
            return {**_pick(block, "asOf state positive negative missing stale timeIsCollection"),
                    **{key: [_pick(r, "name net") for r in block.get(key, [])[:2]]
                       for key in ("inflow", "outflow")}}

        live = d.get("live", {})
        fields = "asOf net state stale"
        return {"market": _pick(d.get("market") or {}, fields), "liveMarket": _pick(live.get("market") or {}, fields),
                "live": ranks(live), "latest": ranks(d.get("latest"))}
    if page in ("#flow/rotation", "#flow/crowd"):
        by = "excess_share" if page == "#flow/rotation" else "amount_share_pct"
        fields = "name " + ("excess_share above_ma20" if by == "excess_share" else
                            "amount_share amount_share_pct turnover_rate turnover_rate_pct")
        return {**_pick(d, "asOf hhi speed notice"), "leaders": _top(d.get("items", []), by, fields)}
    if page == "#flow/crowding":
        current = len(d.get("rows", [])) >= 2
        block = d if current else ref
        return {**_pick(block, "asOf threshold window"), "reference": not current,
                "last": (block.get("rows") or [None])[-1]}
    if page == "#flow/etf":
        return _pick(d, "asOf previous matched valued totals behindIndex")
    if page == "#metals":
        return {"series": {k: v["points"][-1] for k, v in d.get("series", {}).items() if v.get("points")},
                "drivers": [[r["name"], *r["points"][-1], r["unit"]] for r in d.get("drivers", []) if r.get("points")]}
    if page == "#metals/reserves":
        rank = d.get("global") or ref
        cn = next((r["points"][-1] for r in d.get("drivers", []) if r.get("points")), None)
        return {"asOf": rank.get("latest_month"), "reference": not d.get("global"), "china": cn,
                **_pick(rank, "reported_net reported_count"),
                "top": [_pick(r, "name tonnes month") for r in rank.get("bars", [])[:3]]}
    if page == "#tracker":
        return _tracker(d)
    raise ValueError(page)


def _describe(page, values):
    if page == "#tracker":
        return " · ".join(label + " " + values[key] for key, label in
                          [("latest_daily_date", "日线"), ("latest_share_date", "份额"), ("netAsOf", "净申购")]
                          if values.get(key))
    if page == "#flow":
        return " · ".join(label + " " + values[k]["asOf"] for k, label in
                          [("market", "大盘盘后"), ("liveMarket", "大盘快照"), ("latest", "行业盘后"), ("live", "行业快照")]
                          if values.get(k, {}).get("asOf"))
    if page == "#metals":
        s = values["series"]
        return " · ".join(label + " " + s[k][0] for k, label in
                          [("gold", "伦敦金"), ("silver", "伦敦银"), ("ratio", "金银比")] if k in s)
    if page == "#macro/fedscope":
        return " · ".join(label + " " + text for label, text in (
            ("指标最晚", values.get("asOf")), ("会议概率", values.get("fedwatch", {}).get("asOf")),
            ("参考快照", values.get("reference", {}).get("asOf"))) if text)
    label = "参考快照 " if values.get("reference") else ""
    if page == "#metals/reserves" and values.get("china"):
        return (label + "净变动 " + values["asOf"] + " · " if values.get("asOf") else "") + "中国 " + values["china"][0]
    return label + str(values["asOf"]) if values.get("asOf") else ""


def _bounded_child(value):
    # Mark every omitted child explicitly. The model can then navigate directly to it.
    if isinstance(value, (list, dict)):
        large = len(value) > 24 or any(isinstance(v, (list, dict)) and len(v) > 24
                                      for v in (value.values() if isinstance(value, dict) else value))
        if large or len(json.dumps(value, ensure_ascii=False)) > 900:
            if isinstance(value, dict) and len(value) <= 24:
                preview = {k: {"children": len(v)} if isinstance(v, (list, dict)) else v for k, v in value.items()}
                if len(json.dumps(preview, ensure_ascii=False)) <= 900:
                    return preview
            return {"children": len(value)}
    if isinstance(value, str) and len(value) > 1000:
        return value[:1000] + "…"
    return value


class DashboardSnapshot:
    """Fixed data for the current question. Detail reads never refetch or follow links."""

    def __init__(self, data, scope):
        self.scope = scope
        self._pages = _pages(data)
        self.summary = {}
        self._details = {}
        for page, (title, basis) in PAGES.items():
            try:
                item = _readings(page, self._pages[page])
                detail = _describe(page, item)
                # Missing dates at board level needn't imply missing per-series dates.
                usable = bool(detail or item.get("drivers") or item.get("synced")
                              or any(x.get("date") for x in item.get("cards", [])))
                compact = json.dumps(item, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                if len(compact) > 2400:
                    # Preserve readings even when a provider adds unusually verbose labels.
                    item = {k: (v[:3] if isinstance(v, list) else _bounded_child(v)) for k, v in item.items()}
                    item["partial"] = True
            except (AttributeError, KeyError, IndexError, ValueError, TypeError, OverflowError):
                self._pages[page] = {}
                item, detail, usable = {}, "", False
            self.summary[page] = {"title": title, "basis": basis, "available": usable, **item}
            self._details[page] = detail

    def source(self, page):
        return {"href": page, "title": self.summary[page]["title"],
                "detail": " · ".join(x for x in (self._details[page], _BASIS[page]) if x)}

    def read(self, page, path="", offset=0, limit=20):
        if page not in self._pages or not 1 <= limit <= 50 or offset < 0 or len(path) > 200:
            raise ValueError("无效的看板查询范围")
        value = self._pages[page]
        for key in path.split(".") if path else ():
            if isinstance(value, dict) and key in value:
                value = value[key]
            elif isinstance(value, list) and key.isdecimal() and int(key) < len(value):
                value = value[int(key)]
            else:
                raise ValueError("看板路径不存在")
        result = {"page": page, "path": path, "offset": offset}
        if not isinstance(value, (list, dict)):
            return {**result, "value": _bounded_child(value)}
        is_dict = isinstance(value, dict)
        keys = list(value) if is_dict else range(len(value))
        items = {} if is_dict else []
        size = 0
        for key in keys[offset:offset + limit]:
            child = _bounded_child(value[key])
            size += len(json.dumps(child, ensure_ascii=False)) + len(str(key)) + 8
            if size > 9000:
                break
            if is_dict:
                items[key] = child
            else:
                items.append(child)
        if offset + len(items) < len(value):
            result["next"] = offset + len(items)
        return {**result, "total": len(value), "items": items}


class DashboardContext:
    """One per process. Large series are reusable only after a successful version check."""

    def __init__(self, client: httpx.AsyncClient):
        self._client = client
        self._lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(5)
        self._cache = {}
        self._version = None
        self._loaded = 0
        self._retry_at = 0

    async def _get(self, url):
        try:
            async with self._slots, asyncio.timeout(2):
                response = await self._client.get(url, follow_redirects=False)
                if response.status_code == 200:
                    value = response.json()
                    if isinstance(value, dict):
                        return value
        except (httpx.HTTPError, ValueError, TimeoutError):
            pass
        return None

    async def _batch(self, urls):
        rows = await asyncio.gather(*(self._get(url) for url in urls.values()))
        return dict(zip(urls, rows))

    async def _published(self):
        async with self._lock:
            tag = await self._get(_VERSION)
            if not tag or not tag.get("version") or not tag.get("scope"):
                self._cache.clear()
                self._version = None
                return {}, ""
            version = (tag["version"], tag["scope"])
            if version != self._version or time.monotonic() - self._loaded >= 600:
                self._cache.clear()
                self._version, self._loaded = version, time.monotonic()
                self._retry_at = 0
            missing = {k: url for k, url in _OFFLINE.items() if k not in self._cache}
            if missing and time.monotonic() >= self._retry_at:
                incoming = await self._batch(missing)
                # Reject races, including a grant change during the initial multi-request download.
                tag = await self._get(_VERSION)
                if not tag or (tag.get("version"), tag.get("scope")) != version:
                    self._cache.clear()
                    self._version = None
                    return {}, ""
                self._cache.update({k: value for k, value in incoming.items() if value is not None})
                self._retry_at = time.monotonic() + 30
            # Drop previous history on a change in coverage, not on every turn
            # during a persistent outage of an unrelated module.
            scope = (tag["scope"], frozenset(self._cache))
            return {**self._cache, "recent": tag.get("recent", {})}, scope

    async def snapshot(self):
        data, scope = await self._published()
        for key in _OFFLINE:
            data.setdefault(key, {})
        return DashboardSnapshot(data, scope)
