"""Precious-metals context, assembled solely from the dashboard's granted offline slices."""

from collections import Counter
from datetime import datetime, timedelta
import re

from .dashboard_data import SeriesSpec, within
from .official_market import SINA_ARTICLE_URL


def reserve_tonnes(points):
    """SAFE publishes units of ten thousand troy ounces. Convert exactly once at the API boundary."""
    return [[d, round(value * 0.311034768, 6)] for d, value in points if value > 0]


def driver_specs():
    """One nominal curve read covers both the policy proxy and the inflation calculation."""

    def series(name, dataset, day, fields, *, selector=None, lookback=10):
        # Validate the code on receipt as well so an ignored filter cannot mix instruments.
        code_field, code = selector or (None, None)
        columns = ",".join(field for field in (day, code_field, fields) if field)
        keep = (lambda row: row.get(code_field) == code) if code else None
        return SeriesSpec("metal:" + name, dataset, None, columns, code=code,
                          date_field=day, keep_months=60, lookback_days=lookback, keep=keep)

    return [
        series("nominal", "us_tycr", "date", "y2,y10"),
        series("real", "us_trycr", "date", "y10"),
        series("effr", "nyfed_reference_rate", "effective_date", "percent_rate", selector=("rate_code", "EFFR")),
        series("gld", "issuer_bullion_holding", "as_of", "tons", selector=("ticker", "GLD")),
        series("slv", "issuer_bullion_holding", "as_of", "tons", selector=("ticker", "SLV")),
        series("comex", "cftc_comex_gold", "report_date", "noncomm_net", lookback=21),
        series("silverCOT", "cftc_futures_cot", "report_date", "noncomm_net",
               selector=("market_code", "084691"), lookback=21),
        series("reserves", "gold_reserves", "month", "gold_oz", lookback=125),
        # The NBS table has separate urban and rural series. Column 2 is the current period YoY.
        series("retail", "cn_retail", "period_end", "value", selector=("indicator_code", "110232460"), lookback=75),
    ]


_TOPICS = {
    "美联储": ("美联储", "FOMC", "联邦基金利率", "美国CPI", "美国PCE", "非农就业", "联储主席"),
    "地缘": ("地缘政治", "停火", "空袭", "军事冲突", "霍尔木兹", "红海航运", "俄乌", "经济制裁", "中东局势"),
    "金银": ("黄金", "白银", "金价", "银价", "沪金", "沪银", "贵金属", "央行购金", "金饰", "金条", "银锭",
           "伦敦金现", "伦敦银现", "现货金", "现货银", "XAUUSD", "XAGUSD"),
}
# Preserve 黄金期货 and 白银市场 when removing non-metals uses of 黄金期 and 白银市.
_NOISE = re.compile("黄金周|黄金时间|黄金时段|黄金期(?!货)|黄金赛道|白银市(?!场)|白银有色|[资基现租]金价")


def _missing(service, key, dataset, default):
    if not service._granted(dataset):
        return f"看板未获授权读取 {dataset}"
    error = service.cache.state(key).get("error")
    if error and error != "数据集暂无数据":
        return f"{dataset} 同步失败"
    return default


def focus_headlines(service, recent=(), *, through=None):
    """One validated set of titles for the global and precious-metals views."""
    if not service._granted("sina_flash_news"):
        return []
    today = service.today()
    cutoff = today - timedelta(days=6)
    # A revision can change the headline or remove its topic. Resolve IDs before filtering.
    live_ids = {str(row["news_id"]) for row in recent}
    rows = [*recent, *(row for _, row in service.cache.rows("news") if str(row.get("news_id")) not in live_ids)]
    items = []
    for row in sorted(rows, key=lambda item: str(item.get("pub_time")), reverse=True):
        stamp = str(row.get("pub_time") or "")
        try:
            published = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if not cutoff <= published.date() <= today or (through and published > through):
            continue
        title = " ".join(str(row.get("title") or "").split())
        raw_url = str(row.get("url") or "")
        url = raw_url if SINA_ARTICLE_URL.fullmatch(raw_url) else None
        if title:
            items.append({"title": title, "url": url, "pub_time": stamp})
    return items


def metal_headlines(rows):
    counts, titles, links = Counter(), set(), set()
    items = []
    for row in rows:
        title, url = row["title"], row["url"]
        key = title.replace(" ", "").upper()
        if key in titles or (url and url in links):
            continue
        text = _NOISE.sub(" ", key)
        topic = next((name for name, words in _TOPICS.items() if any(word in text for word in words)), None)
        if topic and counts[topic] < 3:
            titles.add(key)
            if url:
                links.add(url)
            counts[topic] += 1
            items.append({"topic": topic, "title": title, "url": url, "time": row["pub_time"][:16]})
    return items


def build_drivers(service):
    """Keep reported observations on their original dates. No daily carry of weekly/monthly values."""
    datasets = {spec.key: spec.dataset for spec in driver_specs()}
    datasets.update({"dxy": "usd_index_daily", "fx:usdcnh": "fx_daily", "macro:pmi": "cn_pmi",
                     "close:oil": "global_asset_daily"})
    drivers = []

    def read(key, field, *, positive=False):
        dataset = datasets[key]
        if not service._granted(dataset) or dataset in getattr(service, "study_denied", set()):
            return [], f"看板未获授权读取 {dataset}"
        points = [[day, value] for day, value in service._points(key, field) if not positive or value > 0]
        if points:
            return within(points, 60), None
        return [], _missing(service, key, dataset, f"{dataset} 暂无有效记录")

    def add(key, name, unit, digits, frequency, source, note, series):
        points, reason = series
        drivers.append({"id": key, "group": group, "name": name, "unit": unit, "digits": digits,
                        "frequency": frequency, "source": source, "note": note, "points": points, "reason": reason})

    group = "美元与利率"
    add("dxy", "美元指数", "点", 2, "day", "FXCM", "按六个货币对的收盘买价复算，观察美元强弱。",
        read("dxy", "dxy", positive=True))
    drivers[-1].update(service.dxy_comparison(drivers[-1]["points"]))
    add("usdcnh", "美元兑离岸人民币", "元", 4, "day", "FXCM", "美元金银价格不变时，汇率上升会抬高人民币折算价。",
        read("fx:usdcnh", "bid_close", positive=True))
    real, real_reason = read("metal:real", "y10")
    add("real10", "10 年美债实际收益率", "%", 2, "day", "美国财政部", "黄金不付息，实际收益率上升会增加持金的机会成本。",
        (real, real_reason))
    effr, effr_reason = read("metal:effr", "percent_rate")
    add("effr", "有效联邦基金利率", "%", 2, "day", "纽约联储", "EFFR 取隔夜联邦基金交易利率的成交量加权中位数，按生效日展示。",
        (effr, effr_reason))
    add("us2", "2 年美债收益率", "%", 2, "day", "美国财政部", "可与 EFFR 对照，观察市场对短期利率的预期。",
        read("metal:nominal", "y2"))
    nominal, nominal_reason = read("metal:nominal", "y10")
    real_by_day = dict(real)
    spread = [[day, round(value - real_by_day[day], 6)] for day, value in nominal if day in real_by_day]
    reason = None if spread else nominal_reason or real_reason or "名义与实际收益率没有同日记录"
    add("breakeven", "10 年盈亏平衡通胀率", "%", 2, "day", "美国财政部",
        "同日 10 年美债名义收益率减实际收益率，反映市场对通胀的定价。", (spread, reason))

    group = "资金与持仓"
    add("gld", "GLD 黄金持仓", "吨", 2, "report", "SPDR", "按发行商披露日统计信托持有的实物黄金。",
        read("metal:gld", "tons", positive=True))
    add("slv", "SLV 白银持仓", "吨", 2, "report", "iShares", "仅展示发行商披露吨数的日期，不推算资金流量。",
        read("metal:slv", "tons", positive=True))
    for key, metal in (("comex", "黄金"), ("silverCOT", "白银")):
        add(key, f"COMEX {metal}非商业净多", "手", 0, "week", "CFTC",
            "按报告日计算期货非商业多头减空头。负值表示净空头，报告滞后公布。",
            read("metal:" + key, "noncomm_net"))
    reserves, reserve_reason = read("metal:reserves", "gold_oz", positive=True)
    add("reserves", "中国黄金储备", "吨", 2, "month", "国家外汇管理局", "按统计月展示实物黄金储备量。",
        (reserve_tonnes(reserves), reserve_reason))

    group = "消费与景气"
    add("retail", "中国城镇社零同比", "%", 1, "month", "国家统计局",
        "城镇消费品零售额当期同比，1—2 月合并公布。覆盖多类商品，无法单独衡量金饰消费。",
        read("metal:retail", "value"))
    add("pmi", "中国制造业 PMI", "点", 1, "month", "国家统计局",
        "以 50 为荣枯线，反映制造业景气度，不能直接衡量工业用银量。", read("macro:pmi", "pmi010000"))
    add("oil", "布伦特原油", "美元/桶", 2, "day", "新浪财经", "连续合约收盘价，可与通胀定价和地缘事件对照。",
        read("close:oil", "close", positive=True))
    notice = None
    if effr:
        from .official_sources import NYFED_NOTICE
        notice = NYFED_NOTICE
    news = metal_headlines(focus_headlines(service))
    news_reason = None if news else _missing(service, "news", "sina_flash_news", "近一周暂无匹配的焦点快讯")
    return {"drivers": drivers, "news": news, "newsReason": news_reason, "nyfedNotice": notice}
