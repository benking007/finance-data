"""Synthetic rows for the market dashboard tests and local preview. Never real market data."""

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import math
import random

from financedb.catalog import load_profiles
from financedb.dashboard_data import OFFLINE_DATASETS
from financedb.realtime import initialize_realtime, write_realtime
from financedb.storage import Store


DASHBOARD_GRANTS = [*OFFLINE_DATASETS, "rt_global_idx", "rt_precious", "rt_global_quote", "rt_sector_flow"]
INDUSTRIES = [("801010.SI", "农林牧渔", 104), ("801080.SI", "电子", 496), ("801780.SI", "银行", 42),
              ("801120.SI", "食品饮料", 125), ("801750.SI", "计算机", 335), ("801030.SI", "基础化工", 413)]
BOARDS = [("BK0428", "电力"), ("BK0427", "公用事业"), ("BK1201", "电子"), ("BK1207", "计算机"),
          ("BK1036", "半导体"), ("BK1326", "半导体设备"), ("BK1216", "医药生物"), ("BK1200", "电力设备"),
          ("BK0546", "玻璃玻纤"), ("BK1033", "电池")]
# (days before the end date, clock, title). Headlines older than the dashboard's week are never shown.
NEWS = [
    (0, "10:05:00", "沪指午前震荡走高，两市成交额突破万亿元"),
    (0, "09:40:00", "现货黄金站上 2400 美元，金价续创阶段新高"),
    (0, "09:10:00", "上证报：多家券商上调全年展望"),
    (0, "08:00:00", "黄金周临近，多地文旅预订升温"),
    (1, "22:30:00", "美股三大指数集体高开，纳指涨超 1%"),
    (1, "15:20:00", "国际油价走低，布伦特原油跌破 75 美元"),
    (1, "14:00:00", "黄金ETF持仓连续三日增加"),
    (1, "11:30:00", "央行开展 2000 亿元 7 天逆回购操作"),
    (2, "08:15:00", "比特币一度跌破 9 万美元，加密货币全线走弱"),
    (2, "07:00:00", "金价隔夜小幅回落"),
    (20, "10:00:00", "欧佩克+宣布延长减产，原油大涨"),
]


def weekdays(end, years):
    day = end - timedelta(days=round(365.25 * years))
    while day <= end:
        if day.weekday() < 5:
            yield day
        day += timedelta(days=1)


def walk(seed, start, days, drift=0.0002, vol=0.012):
    rng = random.Random(seed)
    value = start
    for day in days:
        value *= math.exp(drift + rng.gauss(0, vol))
        yield day, value


def compact(day):
    return day.strftime("%Y%m%d")


def seed_dashboard(database_url, *, end=None, years=4.2, realtime=True, curve_days=800, fx_gaps=None, sector_time=None):
    """``fx_gaps`` maps an ``fx_daily`` code to an inclusive (first, last) range left out of the table."""
    fx_gaps = fx_gaps or {}
    end = end or date.today()
    profiles = load_profiles()
    days = list(weekdays(end, years))
    with closing(Store(database_url)) as store:
        store.initialize()

        def put(dataset, rows, part="fixture"):
            store.commit_partition(profiles[dataset], f"{dataset}-{part}", {}, rows)

        for seed, code, start in ((1, "000001.SH", 3000), (2, "000300.SH", 3800), (3, "399006.SZ", 2200),
                                  (4, "H11001.CSI", 190)):
            vol = 0.0012 if code == "H11001.CSI" else 0.013
            drift = 0.0003 if code == "H11001.CSI" else 0.0001
            put("index_daily", [{"ts_code": code, "trade_date": compact(day), "close": f"{value:.4f}"}
                                for day, value in walk(seed, start, days, drift, vol)], code)
        for seed, code, start in ((5, "IXIC", 12000), (6, "SPX", 4200)):
            put("index_global", [{"ts_code": code, "trade_date": compact(day), "close": f"{value:.4f}"}
                                 for day, value in walk(seed, start, days, 0.0004)], code)
        put("index_global", [{"ts_code": "HSI", "trade_date": compact(days[-1]), "close": "20000"}], "HSI")
        for seed, code, start, vol in ((7, "XAUUSD.FXCM", 1800, 0.009), (8, "USDCNH.FXCM", 6.9, 0.002)):
            put("fx_daily", [{"ts_code": code, "trade_date": compact(day), "bid_close": f"{value:.4f}"}
                             for day, value in walk(seed, start, days, 0.0001, vol)
                             if not (code in fx_gaps and fx_gaps[code][0] <= day <= fx_gaps[code][1])], code)
        # Brent bars start on 2016-12-13 at Sina; Bitcoin trades every calendar day.
        oil_days = [day for day in days if day >= date(2016, 12, 13)]
        btc_days = [days[0] + timedelta(days=offset) for offset in range((end - days[0]).days + 1)]
        global_last = {}
        for seed, code, start, series, vol in ((34, "OIL", 75, oil_days, 0.015), (35, "BTCUSD", 30000, btc_days, 0.03)):
            bars = list(walk(seed, start, series, 0.0003, vol))
            global_last[code] = bars[-1][1]
            put("global_asset_daily", [{"ts_code": code, "name": code, "trade_date": day.isoformat(),
                                        "close": f"{value:.4f}", "source": "fixture"} for day, value in bars], code)
        for seed, code, start in ((9, "000001.SH", 13), (10, "000300.SH", 12), (11, "399006.SZ", 30)):
            put("index_dailybasic", [{"ts_code": code, "trade_date": compact(day), "pe_ttm": f"{value:.2f}"}
                                     for day, value in walk(seed, start, days, 0, 0.008)], code)
        # 399006.SZ has no equal-weight rows, so its card falls back to index_dailybasic.
        for seed, code, start in ((31, "000001.SH", 30), (32, "000300.SH", 18)):
            put("index_ew_pe", [{"trade_date": compact(day), "ts_code": code, "pe_ttm_ew": f"{value:.2f}"}
                                for day, value in walk(seed, start, days, 0, 0.008)], code)
        put("a_turnover_concentration", [{"trade_date": compact(day), "top_share": f"{min(80, value):.2f}"}
                                         for day, value in walk(33, 35, days, 0, 0.01)])
        put("usd_index_daily", [{"trade_date": compact(day), "dxy": f"{value:.4f}", "dxy_pct_chg": "0.12"}
                                for day, value in walk(12, 100, days, 0, 0.003)])
        recent = [day for day in days if day >= end - timedelta(days=curve_days)]
        curve = []
        for (day, y10), (_, y2) in zip(walk(13, 2.6, recent, -0.0004, 0.004), walk(14, 2.0, recent, -0.0004, 0.006)):
            for curve_type, shift in (("0", 0), ("1", 0.05)):
                for term, value in ((2, y2), (3, y2 + 0.1), (5, y10 - 0.2), (10, y10)):
                    curve.append({"trade_date": compact(day), "ts_code": "1001.CB", "curve_name": "国债",
                                  "curve_type": curve_type, "curve_term": f"{term}.0",
                                  "yield": f"{value + shift:.4f}"})
        put("yc_cb", curve)
        credit = []
        for day, value in walk(15, 2.6, recent, -0.0004, 0.004):
            for curve_id, term, shift in (("mtn_aaa", "3", -0.25), ("mtn_aaplus", "3", 0.0), ("mtn_aaplus", "5", 0.2),
                                          ("cdb", "3", -0.4)):
                credit.append({"curve_id": curve_id, "curve_name": curve_id, "trade_date": day.isoformat(),
                               "term": term, "yield_pct": f"{value + shift:.4f}", "source": "fixture"})
        put("cn_credit_curve", credit)
        repo = []
        for day, value in walk(16, 1.8, [day for day in days if day >= date(2017, 5, 31)], 0, 0.006):
            for code, shift in (("FDR007", 0.0), ("FR007", 0.1)):
                repo.append({"rate_code": code, "rate_name": code, "trade_date": day.isoformat(),
                             "rate_pct": f"{value + shift:.4f}", "source": "fixture"})
        put("cn_repo_fixing", repo)
        months = sorted({(day.year, day.month) for day in days})[:-1]
        for dataset, field, start in (("cn_cpi", "nt_yoy", 1.5), ("cn_ppi", "ppi_yoy", -1.0),
                                      ("cn_pmi", "pmi010000", 50.0), ("cn_m", "m2_yoy", 8.5)):
            rng = random.Random(dataset)
            put(dataset, [{"month": f"{year}{month:02d}", field: f"{start + rng.uniform(-1.5, 1.5):.1f}"}
                          for year, month in months])
        peers = []
        for index, (code, name, count) in enumerate(INDUSTRIES):
            aggregate = walk(80 + index, 12 + 3 * index, days, 0.00005, 0.009)
            for (day, value), (_, multiple) in zip(walk(20 + index, 15 + 6 * index, days, 0.0001, 0.01),
                                                   aggregate, strict=True):
                peers.append({"trade_date": compact(day), "level": "L1", "ind_code": code, "ind_name": name,
                              "n_constituents": count + 2, "n_members": count, "pe_count": count - 4,
                              "pe_ttm_aggregate": f"{multiple:.4f}", "pe_ttm_valid_count": count - 5,
                              "pe_median": f"{value:.2f}", "pb_aggregate": f"{25 / value:.4f}",
                              "pb_valid_count": count - 1})
        for day in days[-5:]:
            peers.append({"trade_date": compact(day), "level": "L2", "ind_code": "801081.SI", "ind_name": "半导体",
                          "n_members": 150, "pe_median": "60"})
        put("industry_peer_valuation", peers)
        flow, rng = [], random.Random(30)
        # Board closes rise 1% a session, so a board's change over n sessions is 1.01**n - 1.
        for session, day in enumerate(days[-40:]):
            for rank, (code, name) in enumerate(BOARDS):
                net = rng.gauss(0, 2e9) + (3e9 if rank < 2 else -2e9 if rank in (2, 3) else 0)
                flow.append({"trade_date": compact(day), "content_type": "行业", "ts_code": code, "name": name,
                             "pct_change": "1.00", "close": f"{1000 * 1.01 ** session:.6f}",
                             "net_amount": f"{net:.0f}", "net_amount_rate": f"{net / 1e9:.2f}"})
            flow.append({"trade_date": compact(day), "content_type": "概念", "ts_code": "BK9999", "name": "概念板块",
                         "net_amount": "9e12", "net_amount_rate": "1"})
        put("moneyflow_ind_dc", flow)
        news = []
        for index, (age, clock, title) in enumerate(NEWS):
            day = end - timedelta(days=age)
            news.append({"news_id": str(5000 + index), "pub_date": day.isoformat(),
                         "pub_time": f"{day.isoformat()} {clock}", "title": title, "content": title,
                         "tags": "焦点", "url": f"https://finance.sina.cn/7x24/{day.isoformat()}/detail-{index}.d.html",
                         "source": "新浪财经 7×24"})
        put("sina_flash_news", news)
        if realtime:
            initialize_realtime(store)
            stamp = datetime.now(timezone.utc).isoformat()
            write_realtime(store, "rt_idx_k", {
                code: {"ts_code": code, "name": code, "close": close, "pre_close": prev, "source_time": stamp,
                       "collected_at": stamp}
                for code, close, prev in (("000001.SH", 3100.5, 3080.0), ("000300.SH", 3900.0, 3950.0),
                                          ("399006.SZ", 2250.0, 2240.0))})
            write_realtime(store, "rt_global_idx", {
                code: {"ts_code": code, "name": code, "close": close, "pre_close": prev, "source": "fixture",
                       "source_time": stamp, "collected_at": stamp}
                for code, close, prev in (("IXIC", 15000.0, 15100.0), ("SPX", 5000.0, 4990.0))})
            write_realtime(store, "rt_precious", {"XAUUSD": {
                "ts_code": "XAUUSD", "current_price": 2400.0, "last_close": 2390.0, "change_percent": 0.42,
                "source": "fixture", "source_time": stamp, "collected_at": stamp}})
            write_realtime(store, "rt_global_quote", {
                code: {"ts_code": code, "current_price": round(global_last[code] * (1 + change / 100), 2),
                       "last_close": round(global_last[code], 2), "change_percent": change, "source": "fixture",
                       "source_time": stamp, "collected_at": stamp}
                for code, change in (("OIL", 0.73), ("BTCUSD", -1.84))})
            # The last board has no intraday row, so the dashboard reports it as missing.
            if sector_time is not None:
                stamp = sector_time.isoformat()
            write_realtime(store, "rt_sector_flow", {
                f"{code}.DC": {"ts_code": f"{code}.DC", "name": name, "net_amount": net, "net_amount_rate": net / 1e9,
                               "pct_change": round(net / 1e9, 2), "flow_rank": rank, "source": "fixture",
                               "source_time": stamp, "collected_at": stamp}
                for rank, ((code, name), net) in enumerate(zip(BOARDS[:-1], (2.1e9, 1.4e9, -0.8e9, -1.9e9, 0.3e9,
                                                                            -0.2e9, 0.9e9, 1.1e9, -0.5e9)), 1)})
    return days
