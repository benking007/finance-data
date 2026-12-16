from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import math
import unittest
from unittest.mock import patch

from financedb import computed
from financedb.business_schema import INDUSTRY_ADDITIONS
from financedb.catalog import load_profiles, needs_tushare
from financedb.computed import (
    TECH_DAYS, bullion_change_rows, compute_crowding, compute_etf_entry, compute_factor_history, compute_gsr,
    compute_sge_premium, compute_smart_money, equity_rows_for_code, metal_indicator_rows, rolling_beta,
    rolling_percentile, tech_indicators, usd_index_rows, eps_consensus_rows, industry_peer_rows,
)
from financedb.ingest import _partition_id, plan_partitions, run_ingestion
from financedb.ops import backfill_code_param, history_backfill_tree
from financedb.public_query import PublicQuery, PublicQueryError
from financedb.storage import Store


NAN = float("nan")


def trading_days(start, count):
    days, cursor = [], start
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def bar(day, close, vol=1000.0):
    return {"ts_code": "000001.SZ", "trade_date": day.strftime("%Y%m%d"), "_date": day.isoformat(),
            "open": close - 0.1, "high": close + 0.2, "low": close - 0.3, "close": close,
            "pre_close": close - 0.05, "vol": vol}


class TechIndicatorTest(unittest.TestCase):
    def test_short_history_leaves_slow_indicators_empty(self):
        daily = [{"open": 10, "high": 10.5, "low": 9.5, "close": 10 + i * 0.1, "vol": 100} for i in range(25)]
        data = tech_indicators(daily, daily[-1]["close"])
        self.assertIsNone(data["ma60"])
        self.assertIsNone(data.get("macd_dif"))
        self.assertEqual(data["ma_align"], "golden")
        self.assertEqual(data["price_vs_ma20"], "above")
        self.assertEqual(data["boll_pos"], "inside")
        self.assertEqual(data["vol_state"], "normal")
        self.assertAlmostEqual(data["ma5"], sum(10 + i * 0.1 for i in range(20, 25)) / 5)
        self.assertEqual(data["rsi6"], 100.0)

    def test_flat_series_uses_neutral_values(self):
        daily = [{"open": 5, "high": 5, "low": 5, "close": 5, "vol": 100} for _ in range(40)]
        data = tech_indicators(daily, 5)
        self.assertEqual(data["rsi14"], 50.0)
        self.assertEqual(data["boll_pos"], "mid")
        self.assertEqual(data["boll_break"], "none")
        self.assertEqual(data["macd_cross"], "none")
        self.assertEqual((data["kdj_k"], data["kdj_d"]), (50.0, 50.0))
        self.assertEqual(data["ma_align"], "mixed")

    def test_rows_are_point_in_time_and_skip_missing_factors(self):
        days = trading_days(date(2024, 1, 2), 40)
        bars = [bar(day, 10 + (i % 7) * 0.3) for i, day in enumerate(days)]
        factors = [{"_date": day.isoformat(), "adj_factor": 1.0 if i < 30 else 2.0} for i, day in enumerate(days)]
        first, last = days[20].isoformat(), days[-1].isoformat()
        rows = equity_rows_for_code("000001.SZ", "A", bars, factors, "adj_factor", first=first, last=last)
        self.assertEqual(len(rows), 20)
        before = rows[8]
        self.assertEqual(before["trade_date"], days[28].strftime("%Y%m%d"))
        # Rows before the ex-rights day see unscaled bars only.
        expected = tech_indicators([{k: b[k] for k in ("open", "high", "low", "close", "pre_close", "vol")}
                                    for b in bars[:29]], bars[28]["close"])
        self.assertAlmostEqual(float(before["ma20"]), expected["ma20"], places=8)
        after = rows[-1]
        scaled = [{**{k: b[k] * (0.5 if i < 30 else 1.0) for k in ("open", "high", "low", "close", "pre_close")},
                   "vol": b["vol"]} for i, b in enumerate(bars)]
        expected = tech_indicators(scaled, bars[-1]["close"])
        self.assertAlmostEqual(after["ma20"], round(expected["ma20"], 10))
        self.assertEqual(after["close"], bars[-1]["close"])
        self.assertEqual(after["bar_count"], 40)

        gap = [row for row in factors if row["_date"] != days[25].isoformat()]
        rows = equity_rows_for_code("000001.SZ", "A", bars, gap, "adj_factor", first=first, last=last)
        self.assertEqual([row["trade_date"] for row in rows][:2], [days[20].strftime("%Y%m%d"), days[21].strftime("%Y%m%d")])
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(row["trade_date"] < days[25].strftime("%Y%m%d") for row in rows))

    def test_window_caps_bar_count_and_hk_volume_is_scaled(self):
        days = trading_days(date(2023, 1, 2), TECH_DAYS + 5)
        bars = [bar(day, 20.0, vol=12345.0) for day in days]
        factors = [{"_date": day.isoformat(), "cum_adjfactor": 1.0} for day in days]
        rows = equity_rows_for_code("00700.HK", "HK", bars, factors, "cum_adjfactor",
                                    first=days[-1].isoformat(), last=days[-1].isoformat())
        self.assertEqual(rows[0]["bar_count"], TECH_DAYS)
        self.assertAlmostEqual(rows[0]["vol"], 123.45)

    def test_conflicting_us_factors_skip_the_day(self):
        days = trading_days(date(2024, 1, 2), 3)
        bars = [bar(day, 100.0) for day in days]
        factors = [{"_date": d.isoformat(), "cum_adjfactor": 1.0} for d in days]
        factors.append({"_date": days[1].isoformat(), "cum_adjfactor": 1.1})
        rows = equity_rows_for_code("AAPL", "US", bars, factors, "cum_adjfactor",
                                    first=days[0].isoformat(), last=days[-1].isoformat())
        self.assertEqual([row["trade_date"] for row in rows], [days[0].strftime("%Y%m%d")])


class PercentileTest(unittest.TestCase):
    def test_rolling_percentile_excludes_current_and_needs_minimum(self):
        values = [float(i) for i in range(70)]
        result = rolling_percentile(values, window=250, min_periods=60)
        self.assertIsNone(result[59])
        self.assertEqual(result[60], 1.0)
        values[65] = 3.0
        self.assertAlmostEqual(rolling_percentile(values)[65], 3 / 65)
        tied = [1.0] * 61
        self.assertEqual(rolling_percentile(tied)[60], 0.0)

    def test_rolling_beta_uses_previous_values(self):
        x = [float(i % 5) for i in range(10)]
        y = [2 * v + 1 for v in x]
        beta = rolling_beta(y, x, 5)
        self.assertIsNone(beta[4])
        self.assertAlmostEqual(beta[5], 2.0)

    def test_metal_percentiles(self):
        days = [d.isoformat() for d in trading_days(date(2023, 1, 2), 260)]
        gold = [1000.0 + i for i in range(260)]
        gold[-1] = 1100.0
        silver_days = days[::2]
        silver = [20.0] * len(silver_days)
        rows = metal_indicator_rows((days, gold), (silver_days, silver), first=days[248], last=days[-1])
        self.assertIsNone(rows[0]["xau_percentile_250d"])
        self.assertEqual(rows[1]["xau_percentile_250d"], 100.0)
        last = rows[-1]
        window = gold[-250:]
        self.assertAlmostEqual(last["xau_percentile_250d"], 100 * sum(v <= 1100.0 for v in window) / 250)
        self.assertEqual(last["xag_usd"], 20.0)
        self.assertEqual(last["gsr"], 55.0)
        self.assertIsNotNone(last["gsr_percentile_250d"])
        self.assertEqual(last["trade_date"], days[-1].replace("-", ""))


class GoldFactorTest(unittest.TestCase):
    def test_crowding_uses_previous_nav(self):
        dates = ["2024-01-02", "2024-01-03"]
        rows = compute_crowding(dates, [5.0, 5.1], [5.0, 4.0])
        self.assertIsNone(rows[0]["value"])
        self.assertEqual(rows[1]["value"], 2.0)
        self.assertEqual(rows[1]["state"], "未就绪")
        self.assertIn("250日分位未就绪", rows[1]["note"])

    def test_etf_entry_holds_from_up_cross(self):
        dates = [f"d{i:03d}" for i in range(100)]
        known = [None] + [100.0] * 85 + [100.0 + 10 * i for i in range(1, 15)]
        rows = compute_etf_entry(dates, known)
        self.assertEqual(rows[0]["state"], "观望")
        self.assertIn("尚未形成", rows[0]["note"])
        entered = [row for row in rows if row["state"] == "进场"]
        self.assertTrue(entered)
        self.assertEqual(rows[-1]["value"], 1.0)
        self.assertIn(f"上穿于 {entered[0]['date']}", rows[-1]["note"])

    def test_smart_money_segment(self):
        dates = [f"d{i}" for i in range(8)]
        price = [10.0, 10.0, 8.8, 8.5, 9.0, 9.8, 9.9, 9.9]
        share = [100.0, 100.0, 104.0, 105.0, 103.0, 101.0, 101.0, 101.0]
        rows = compute_smart_money(dates, price, share)
        self.assertEqual(rows[1]["state"], "当前无活跃下跌段")
        self.assertEqual(rows[2]["state"], "承接一般")
        self.assertAlmostEqual(rows[2]["value"], round(0.04 / -0.12, 4))
        self.assertEqual(rows[5]["state"], "当前无活跃下跌段")
        self.assertIn("最近完成段留存率", rows[5]["note"])

    def test_sge_premium_and_gsr(self):
        dates = ["2024-01-02"]
        au = (dates, [480.0])
        xau = (dates, [2000.0])
        cnh = (dates, [7.2])
        rows = compute_sge_premium(dates, au, xau, cnh)
        expected = (480.0 / (2000.0 * 7.2 / 31.1034768) - 1) * 100
        self.assertAlmostEqual(rows[0]["value"], round(expected, 4))
        gsr = compute_gsr(dates, xau, (["2024-01-01"], [25.0]))
        self.assertEqual(gsr[0]["value"], 80.0)
        self.assertEqual(gsr[0]["state"], "未就绪")

    def test_history_has_six_rows_per_panel_date(self):
        dates = ["2024-01-02", "2024-01-03"]
        rows = compute_factor_history(
            (dates, [1.0, 1.1], [5.0, 5.1], [5.0, 5.0]),
            (dates, [2000.0, 2010.0]), (dates, [25.0, 25.0]), (dates, [480.0, 481.0]),
            (dates, [7.2, 7.2]), (dates, [2.0, 2.1]))
        self.assertEqual(len(rows), 12)
        self.assertEqual([row["factor_key"] for row in rows[:6]],
                         ["gold_etf_entry", "gold_smart_money", "gold_crowding", "gold_anchoring",
                          "gold_sge_premium", "gold_gsr"])
        self.assertTrue(all(row["name"] for row in rows))


class BullionChangeTest(unittest.TestCase):
    def test_consecutive_reported_tons(self):
        rows = [
            {"ticker": "GLD", "_date": "2024-01-02", "tons": "900"},
            {"ticker": "GLD", "_date": "2024-01-03", "tons": None},
            {"ticker": "GLD", "_date": "2024-01-04", "tons": "901.25"},
            {"ticker": "SLV", "_date": "2024-01-04", "tons": "13000"},
        ]
        result = bullion_change_rows(rows, first="2024-01-01", last="2024-01-31")
        self.assertEqual(result, [{"ticker": "GLD", "as_of": "2024-01-04", "tons": "901.25",
                                   "prev_as_of": "2024-01-02", "prev_tons": "900", "change_tons": "1.25"}])


DXY_RATES = {"EURUSD.FXCM": 1.1, "USDJPY.FXCM": 150.0, "GBPUSD.FXCM": 1.27, "USDCAD.FXCM": 1.35,
             "USDSEK.FXCM": 10.5, "USDCHF.FXCM": 0.88}


def ice_dxy(rates):
    return (50.14348112 * rates["EURUSD.FXCM"] ** -0.576 * rates["USDJPY.FXCM"] ** 0.136
            * rates["GBPUSD.FXCM"] ** -0.119 * rates["USDCAD.FXCM"] ** 0.091
            * rates["USDSEK.FXCM"] ** 0.042 * rates["USDCHF.FXCM"] ** 0.036)


class UsdIndexTest(unittest.TestCase):
    def test_ice_formula_skips_incomplete_days(self):
        stronger = {**DXY_RATES, "EURUSD.FXCM": 1.08}
        closes = {code: {"2024-01-02": rate, "2024-01-04": stronger[code]} for code, rate in DXY_RATES.items()}
        closes["USDSEK.FXCM"].pop("2024-01-04")
        closes["USDSEK.FXCM"]["2024-01-05"] = 10.5
        for code, rate in stronger.items():
            closes[code].setdefault("2024-01-05", rate)
        closes["EURUSD.FXCM"]["2024-01-03"] = 1.09
        rows = usd_index_rows(closes, first="2024-01-03", last="2024-01-31")
        self.assertEqual([row["trade_date"] for row in rows], ["20240105"])
        row = rows[0]
        self.assertAlmostEqual(row["dxy"], round(ice_dxy(stronger), 10))
        self.assertAlmostEqual(row["dxy_pct_chg"], round((ice_dxy(stronger) / ice_dxy(DXY_RATES) - 1) * 100, 10))
        self.assertEqual((row["eurusd"], row["usdsek"]), (1.08, 10.5))

    def test_first_complete_day_has_no_change(self):
        closes = {code: {"2024-01-02": rate} for code, rate in DXY_RATES.items()}
        rows = usd_index_rows(closes, first="2024-01-01", last="2024-01-02")
        self.assertIsNone(rows[0]["dxy_pct_chg"])
        self.assertAlmostEqual(rows[0]["dxy"], ice_dxy(DXY_RATES), places=8)

    def test_non_positive_close_counts_as_missing(self):
        closes = {code: {"2024-01-02": rate} for code, rate in DXY_RATES.items()}
        closes["USDCHF.FXCM"]["2024-01-02"] = 0.0
        self.assertEqual(usd_index_rows(closes, first="2024-01-01", last="2024-01-31"), [])


def forecast(day, org, year, eps, *, title="深度报告", np=None, high=None, low=None, quarter=None):
    return {"ts_code": "600000.SH", "_date": day, "org_name": org, "report_title": title, "author_name": "张三",
            "quarter": quarter or f"{year}Q4", "eps": eps, "np": np, "max_price": high, "min_price": low}


class EpsConsensusTest(unittest.TestCase):
    def test_latest_report_per_institution_within_180_days(self):
        rows = [
            forecast("2023-06-01", "甲证券", 2024, 9.0),
            forecast("2024-01-02", "甲证券", 2024, 1.0, np=100.0, high=12.0, low=10.0),
            forecast("2024-01-02", "甲证券", 2025, 1.2),
            forecast("2024-02-01", "乙证券", 2024, 2.0, np=300.0, high=15.0, low=9.0),
            forecast("2024-02-01", "乙证券", 2024, 2.0, quarter="2024Q2"),
            forecast("2024-03-01", "甲证券", 2024, 1.5),
            forecast("2024-08-15", "丙证券", 2024, 3.0),
        ]
        result = eps_consensus_rows("600000.SH", rows, first="2024-01-01", last="2024-12-31")
        by_key = {(row["calc_date"], row["year"]): row for row in result}
        self.assertEqual(sorted(by_key), [("20240102", "2024"), ("20240102", "2025"), ("20240201", "2024"),
                                          ("20240201", "2025"), ("20240301", "2024"), ("20240815", "2024")])
        first = by_key[("20240102", "2024")]
        self.assertEqual((first["n_institutions"], first["eps_avg"]), (1, 1.0))
        second = by_key[("20240201", "2024")]
        self.assertEqual((second["n_institutions"], second["eps_avg"], second["eps_median"]), (2, 1.5, 1.5))
        self.assertEqual((second["np_avg"], second["max_price"], second["min_price"]), (200.0, 15.0, 9.0))
        self.assertEqual(second["window_days"], 180)
        revised = by_key[("20240301", "2024")]
        self.assertEqual((revised["eps_avg"], revised["eps_min"], revised["eps_max"]), (1.75, 1.5, 2.0))
        self.assertEqual(revised["np_avg"], 300.0)
        # On 2024-08-15 the window starts 2024-02-17: 乙 has aged out, 甲's March report and 丙 remain.
        late = by_key[("20240815", "2024")]
        self.assertEqual((late["n_institutions"], late["eps_avg"]), (2, 2.25))

    def test_conflicting_same_day_institution_is_left_out(self):
        rows = [
            forecast("2024-01-02", "甲证券", 2024, 1.0, title="点评"),
            forecast("2024-01-02", "甲证券", 2024, 1.1, title="深度"),
            forecast("2024-01-02", "乙证券", 2024, 2.0),
            forecast("2024-01-02", "乙证券", 2024, 2.0),
        ]
        (row,) = eps_consensus_rows("600000.SH", rows, first="2024-01-01", last="2024-01-31")
        self.assertEqual((row["n_institutions"], row["eps_avg"]), (1, 2.0))

    def test_rows_without_institution_or_eps_are_skipped(self):
        rows = [forecast("2024-01-02", "", 2024, 1.0), forecast("2024-01-03", "甲证券", 2024, None, np=10.0)]
        self.assertEqual(eps_consensus_rows("600000.SH", rows, first="2024-01-01", last="2024-01-31"), [])


BANK = {"L1": ("801780.SI", "银行"), "L2": ("801782.SI", "国有大型银行Ⅱ")}
STEEL = {"L1": ("801040.SI", "钢铁"), "L2": ("801045.SI", "普钢")}


class IndustryPeerTest(unittest.TestCase):
    def test_point_in_time_members_and_positive_valuations(self):
        members = {
            "A": [("2020-01-01", "", BANK)],
            "B": [("2020-01-01", "", BANK)],
            "C": [("2024-01-03", "", BANK), ("2010-01-01", "2024-01-03", STEEL)],
            "D": [("2024-01-03", "", BANK)],
        }
        roe = {"A": (["2023-04-01", "2024-03-30"], [10.0, 12.0]), "B": (["2023-04-20"], [-2.0])}
        daily = {"2024-01-02": [
            {"ts_code": "A", "pe_ttm": 5.0, "pb": 0.5, "total_mv": 100.0},
            {"ts_code": "B", "pe_ttm": -3.0, "pb": 0.7, "total_mv": 300.0},
            {"ts_code": "C", "pe_ttm": 8.0, "pb": None, "total_mv": 50.0},
            {"ts_code": "D", "pe_ttm": 9.0, "pb": 1.0, "total_mv": 70.0},
            {"ts_code": "E", "pe_ttm": 9.0, "pb": 1.0, "total_mv": 70.0},
        ], "2024-01-03": [
            {"ts_code": "C", "pe_ttm": 7.0, "pb": 0.9, "total_mv": 50.0},
            {"ts_code": "A", "pe_ttm": 4.0, "pb": 0.5, "total_mv": 100.0},
            {"ts_code": "B", "pe_ttm": 6.0, "pb": 0.6, "total_mv": 300.0},
        ]}
        rows = industry_peer_rows(daily, members, roe, first="2024-01-02", last="2024-01-31")
        by_key = {(row["trade_date"], row["ind_code"]): row for row in rows}
        self.assertEqual(sorted(by_key), [("20240102", "801040.SI"), ("20240102", "801045.SI"),
                                          ("20240102", "801780.SI"), ("20240102", "801782.SI"),
                                          ("20240103", "801780.SI"), ("20240103", "801782.SI")])
        bank = by_key[("20240102", "801780.SI")]
        self.assertEqual((bank["level"], bank["ind_name"], bank["n_members"]), ("L1", "银行", 2))
        self.assertEqual((bank["pe_count"], bank["pe_median"], bank["pe_min_code"]), (1, 5.0, "A"))
        self.assertEqual((bank["pb_count"], bank["pb_p25"], bank["pb_p75"]), (2, 0.55, 0.65))
        self.assertEqual((bank["roe_count"], bank["roe_min"], bank["roe_max"]), (2, -2.0, 10.0))
        self.assertEqual((bank["total_mv_sum"], bank["total_mv_median"]), (400.0, 200.0))
        moved = by_key[("20240103", "801780.SI")]
        self.assertEqual(moved["n_members"], 3)
        # D has entered the industry, but its last quote belongs to the previous day.
        self.assertEqual((moved["n_constituents"], moved["pe_ttm_valid_count"]), (4, 3))
        self.assertAlmostEqual(moved["pe_ttm_aggregate"], 450 / (100 / 4 + 300 / 6 + 50 / 7))
        self.assertEqual((moved["pe_min"], moved["pe_median"], moved["pe_max"], moved["pe_max_code"]),
                         (4.0, 6.0, 7.0, "C"))
        self.assertNotIn(("20240103", "801040.SI"), by_key)
        self.assertEqual(by_key[("20240102", "801045.SI")]["pb_count"], 0)

    def test_aggregate_multiples_use_independent_matched_market_values(self):
        members = {stock: [("2020-01-01", "", BANK)] for stock in "ABCDEFGH"}
        daily = {"2024-01-02": [
            {"ts_code": "A", "total_mv": "100", "pe_ttm": "10", "pb": "2"},
            {"ts_code": "B", "total_mv": 900, "pe_ttm": 30, "pb": -1},
            {"ts_code": "C", "total_mv": 300, "pe_ttm": -2, "pb": 3},
            {"ts_code": "D", "total_mv": None, "pe_ttm": 20, "pb": 1},
            {"ts_code": "E", "total_mv": 10000, "pe_ttm": None, "pb": 0},
            {"ts_code": "F", "total_mv": 0, "pe_ttm": 12, "pb": NAN},
            {"ts_code": "G", "total_mv": -100, "pe_ttm": 0, "pb": 2},
            {"ts_code": "H", "total_mv": float("inf"), "pe_ttm": NAN, "pb": None},
        ]}
        rows = industry_peer_rows(daily, members, {}, first="2024-01-02", last="2024-01-02")
        self.assertEqual({row["level"] for row in rows}, {"L1", "L2"})
        for row in rows:
            self.assertEqual((row["pe_ttm_aggregate"], row["pe_ttm_valid_count"]), (25, 2))
            self.assertAlmostEqual(row["pb_aggregate"], 400 / 150)
            self.assertEqual(row["pb_valid_count"], 2)
            self.assertEqual((row["pe_count"], row["pe_median"], row["pb_count"]), (4, 16, 4))
            self.assertEqual(row["total_mv_sum"], 11300)

    def test_closed_membership_supersedes_old_snapshot_and_missing_day_stays_empty(self):
        member = {"ts_code": "A", "_date": "2024-01-02", "l1_code": "801780.SI", "l1_name": "银行"}
        closed = member | {"out_date": "20240103"}
        daily = {"2024-01-02": [], "2024-01-03": [{"ts_code": "B"}], "2024-01-04": [{"ts_code": "A"}]}
        for variants in ([member, closed], [closed, member]):
            members = computed._memberships(variants)
            row, = industry_peer_rows(daily, members, {}, first="2024-01-02", last="2024-01-04")
            self.assertEqual((row["trade_date"], row["n_constituents"], row["n_members"]), ("20240103", 1, 0))
            self.assertEqual((row["pe_ttm_valid_count"], row["pb_valid_count"]), (0, 0))
            self.assertIsNone(row["pe_ttm_aggregate"])
            self.assertIsNone(row["pb_aggregate"])

        # A different third-level membership is a separate span in the source snapshot.
        distinct = computed._memberships([member | {"l3_code": "new"}, closed | {"l3_code": "old"}])
        active, = industry_peer_rows(daily, distinct, {}, first="2024-01-04", last="2024-01-04")
        self.assertEqual((active["n_constituents"], active["n_members"]), (1, 1))


class IndexEqualWeightPeTest(unittest.TestCase):
    def test_harmonic_mean_of_positive_pe_over_point_in_time_members(self):
        daily = {
            "2020-07-22": {"600000.SH": 10.0, "600001.SH": None, "688001.SH": 50.0, "300750.SZ": 20.0,
                           "300001.SZ": -5.0, "000001.SZ": 8.0},
            "2020-07-23": {"600000.SH": 10.0, "688001.SH": 40.0, "300750.SZ": 30.0},
        }
        snapshots = computed._ew_snapshots([
            {"index_code": "399006.SZ", "con_code": code, "_date": "2020-06-30"} for code in ("300750.SZ", "300001.SZ")
        ] + [{"index_code": "000300.SH", "con_code": "600000.SH", "_date": "2020-03-31"}])
        rows = computed.index_ew_pe_rows(daily, snapshots, first="2020-07-01", last="2020-07-31")
        by_key = {(row["trade_date"], row["ts_code"]): row for row in rows}
        # 000300.SH's snapshot is more than 62 days old, so it writes nothing.
        self.assertEqual(sorted(by_key), [("20200722", "000001.SH"), ("20200722", "399006.SZ"),
                                          ("20200723", "000001.SH"), ("20200723", "399006.SZ")])
        sse = by_key[("20200722", "000001.SH")]
        self.assertEqual((sse["method"], sse["member_date"], sse["n_members"], sse["pe_count"], sse["loss_count"]),
                         ("exchange", None, 2, 1, 1))
        self.assertEqual(sse["pe_ttm_ew"], 10.0)
        star = by_key[("20200723", "000001.SH")]
        self.assertEqual((star["n_members"], star["pe_ttm_median"]), (2, 25.0))
        self.assertAlmostEqual(star["pe_ttm_ew"], 2 / (1 / 10 + 1 / 40))
        cyb = by_key[("20200722", "399006.SZ")]
        self.assertEqual((cyb["member_date"], cyb["n_members"], cyb["pe_count"], cyb["pe_ttm_ew"]),
                         ("20200630", 2, 1, 20.0))
        self.assertEqual(by_key[("20200723", "399006.SZ")]["n_members"], 1)


class TurnoverConcentrationTest(unittest.TestCase):
    def test_top_five_percent_rounds_up_and_skips_suspended(self):
        amounts = {f"{i:06d}.SZ": float(i) for i in range(1, 42)}
        amounts.update({"600000.SH": 0.0, "600001.SH": None})
        (row,) = computed.turnover_concentration_rows({"2024-01-02": amounts, "2024-02-01": {"600000.SH": 1.0}},
                                                      first="2024-01-01", last="2024-01-31")
        self.assertEqual((row["trade_date"], row["n_stocks"], row["top_n"]), ("20240102", 41, 3))
        total = sum(range(1, 42))
        self.assertAlmostEqual(row["top_share"], round((41 + 40 + 39) / total * 100, 10))
        self.assertAlmostEqual(row["total_amount"], total / 1e5)


class RotationTest(unittest.TestCase):
    def test_ranking_ties_break_by_code_and_missing_samples_stay_separate_from_true_zeros(self):
        snapshot = computed._RotationDay()
        # The whole market has 20 eligible stocks. Exactly one enters the top 5%.
        for i in reversed(range(20)):
            group = ("B", "乙") if i >= 10 else ("A", "甲")
            rate = None if i in (1, 11, 12) else 0
            prices = [10] * (19 if rate is None else 20)
            snapshot.add(f"{i:06d}.SZ", group, 30, 0, rate, [30] * 5, prices)
        snapshot.add("400000.SZ", None, 100, 1, 1, [100] * 5, [10] * 20)
        (a, b), shares = snapshot.summarize("2024-01-02", None)
        self.assertEqual(shares, {"A": 1, "B": 0})
        self.assertAlmostEqual(a["coverage_pct"], 100 * 20 / 21)
        self.assertEqual((a["above_ma20"], a["turnover_rate"], a["advancers"]), (0, 0, 0))
        self.assertEqual((b["above_ma20"], b["turnover_rate"]), (None, None))
        self.assertEqual((b["active_count"], b["active_share"], b["excess_share"]), (0, 0, -50))
        self.assertEqual((a["amount_share"], b["amount_share"]), (50, 50))


class ComputedIngestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(f"sqlite:///{Path(self.tmp.name) / 'db.sqlite'}")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.profiles = load_profiles()

    def seed(self, dataset_id, rows):
        self.store.apply_business_rows(self.profiles[dataset_id], rows)

    def test_profiles_are_computed_and_do_not_need_tushare(self):
        for dataset_id in ("equity_tech_indicator", "metal_indicator_daily", "gold_factor_daily", "bullion_holding_change",
                           "usd_index_daily", "eps_consensus", "industry_peer_valuation", "index_ew_pe",
                           "a_turnover_concentration", "sw_industry_rotation", "fund_premium_daily"):
            profile = self.profiles[dataset_id]
            self.assertEqual(profile["category"], "派生指标")
            self.assertFalse(needs_tushare(profile))
        groups = {node["title"]: node for node in history_backfill_tree(self.profiles, {"entries": [], "tree": []})}
        self.assertIn("bullion_holding_change", [child["dataset_id"] for child in groups["派生指标"]["children"]])

    def test_history_run_reads_only_local_tables(self):
        days = trading_days(date(2024, 1, 2), 30)
        self.seed("daily", [{k: v for k, v in bar(day, 10 + i * 0.1).items() if k != "_date"} | {"amount": 1, "change": 0, "pct_chg": 0}
                            for i, day in enumerate(days)])
        self.seed("adj_factor", [{"ts_code": "000001.SZ", "trade_date": day.strftime("%Y%m%d"), "adj_factor": 1}
                                 for day in days])
        self.seed("issuer_bullion_holding", [
            {"ticker": "SLV", "as_of": "2024-01-02", "tons": "15000", "source": "iShares"},
            {"ticker": "SLV", "as_of": "2024-01-03", "tons": "14990.5", "source": "iShares"},
        ])
        self.seed("fx_daily", [
            {"ts_code": code, "trade_date": day.strftime("%Y%m%d"), "bid_close": price}
            for day in days for code, price in (("XAUUSD.FXCM", 2000.0), ("XAGUSD.FXCM", 25.0))
        ])

        class NoUpstream:
            def query(self, *_args, **_kwargs):
                raise AssertionError("computed datasets must not call an upstream")

        ids = ["equity_tech_indicator", "bullion_holding_change", "metal_indicator_daily"]
        profiles = {**self.profiles, "equity_tech_indicator": {**self.profiles["equity_tech_indicator"],
                                                               "history_start": "2024-01-01"}}
        result = run_ingestion(self.store, profiles, ids, client=NoUpstream(), mode="history",
                               start="2024-01-02", end=days[-1].isoformat(), today="2024-03-01")
        self.assertEqual({item["dataset_id"]: item["status"] for item in result["datasets"]},
                         dict.fromkeys(ids, "complete"), result)
        latest = self.store.query_rows(self.profiles["equity_tech_indicator"], code="000001.SZ", limit=1)["rows"][0]
        self.assertEqual(latest["trade_date"], days[-1].strftime("%Y%m%d"))
        self.assertEqual(latest["ma_align"], "golden")
        self.assertEqual(latest["market"], "A")
        self.assertEqual(self.store.row_count("equity_tech_indicator"), 30)
        change = self.store.query_rows(self.profiles["bullion_holding_change"], code="SLV")["rows"]
        self.assertEqual([(row["as_of"], row["change_tons"]) for row in change], [("2024-01-03", "-9.5")])
        metal = self.store.query_rows(self.profiles["metal_indicator_daily"], limit=1)["rows"][0]
        self.assertEqual(metal["gsr"], "80")
        self.assertIsNone(metal.get("xau_percentile_250d"))

    def test_equity_inputs_are_read_in_code_batches(self):
        days = trading_days(date(2024, 1, 2), 30)
        codes = ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "600000.SH"]
        self.seed("daily", [{k: v for k, v in bar(day, 10 + i * 0.1 + n).items() if k != "_date"}
                            | {"ts_code": code, "amount": 1, "change": 0, "pct_chg": 0}
                            for n, code in enumerate(codes) for i, day in enumerate(days)])
        # 000003.SZ has no factors; 600001.SH has factors but no bars.
        self.seed("adj_factor", [{"ts_code": code, "trade_date": day.strftime("%Y%m%d"), "adj_factor": 1}
                                 for code in [*codes[:2], *codes[3:], "600001.SH"] for day in days])
        profile = {**self.profiles["equity_tech_indicator"], "history_start": "2024-01-01"}
        params = {"market": "A", "start_date": days[10].strftime("%Y%m%d"), "end_date": days[-1].strftime("%Y%m%d")}
        scans = []
        original = self.store.scan_rows

        def recording_scan(dataset_id, fields, **kwargs):
            scans.append((dataset_id, kwargs.get("codes")))
            return original(dataset_id, fields, **kwargs)

        with patch.object(self.store, "scan_rows", recording_scan), patch.object(computed, "TECH_CODE_BATCH", 2):
            rows = computed._equity_rows(self.store, profile, params, None)
        self.assertEqual(scans, [(table, batch) for batch in (codes[:2], codes[2:4], codes[4:])
                                 for table in ("daily", "adj_factor")])

        with patch.object(computed, "TECH_CODE_BATCH", 1000):
            whole = computed._equity_rows(self.store, profile, params, None)
        self.assertEqual(rows, whole)
        self.assertEqual(sorted({row["ts_code"] for row in rows}), [*codes[:2], *codes[3:]])
        self.assertEqual(len(rows), 4 * 20)

    def test_fund_premium_scoped_history_incremental_and_public_grant(self):
        dataset = "fund_premium_daily"
        self.assertEqual(backfill_code_param(self.profiles[dataset]), "ts_code")
        a, b = "510300.SH", "159919.SZ"
        self.seed("fund_basic", [{"ts_code": code, "market": "E", "fund_type": "股票型"} for code in (a, b)])
        self.seed("fund_daily", [{"ts_code": code, "trade_date": day, "close": close}
                                 for code, day, close in [(a, "20240102", 4.01), (b, "20240102", 3.98),
                                                          (a, "20240103", 4)]])
        self.seed("fund_nav", [
            {"ts_code": a, "nav_date": "20240102", "ann_date": "20240104", "unit_nav": 4, "adj_nav": 5},
            {"ts_code": a, "nav_date": "20240102", "ann_date": "20240103", "unit_nav": 3},
            {"ts_code": b, "nav_date": "20240102", "ann_date": None, "unit_nav": 4},
        ])
        client = SimpleNamespace(query=lambda *args, **kwargs: self.fail("unexpected upstream"))
        history = dict(mode="history", start="2024-01-02", end="2024-01-03", today="2024-01-05",
                       dataset_codes={dataset: [a]}, client=client)
        for _ in range(2):
            run_ingestion(self.store, self.profiles, [dataset], **history)
            self.assertEqual(self.store.row_count(dataset), 1)
        self.seed("fund_nav", [{"ts_code": a, "nav_date": "20240103", "ann_date": "20240105", "unit_nav": 4}])
        run_ingestion(self.store, self.profiles, [dataset], mode="incremental", today="2024-01-06", client=client)
        service = PublicQuery(self.store, self.profiles, b"x" * 32)
        self.addCleanup(service.close)
        with self.assertRaises(PublicQueryError) as error:
            service.rows(dataset, SimpleNamespace(scopes={"fund_daily": None}, csv=False))
        self.assertEqual(error.exception.status, 403)
        allowed = SimpleNamespace(scopes={dataset: None}, csv=False)
        self.assertEqual(service.dataset(dataset, allowed)["row_count"], 3)
        self.assertEqual(service.rows(dataset, allowed, code=a, end="20240102")["rows"], [{
            "ts_code": a, "trade_date": "20240102", "nav_ann_date": "20240104",
            "close": "4.01", "unit_nav": "4", "premium_pct": "0.25",
        }])
        self.assertEqual(service.rows(dataset, allowed, code=a, start="20240103")["rows"][0]["premium_pct"], "0")
        discount, = service.rows(dataset, allowed, code=b)["rows"]
        self.assertIsNone(discount["nav_ann_date"])
        self.assertEqual(discount["premium_pct"], "-0.5")

    def test_fund_premium_excludes_non_unit_and_unmatched_or_invalid_observations(self):
        day = "20240102"
        codes = ["510001.SH", "510002.SH", "510003.SH", "510004.SH", "510005.OF", "510006.SZ", "510007.SH"]
        self.seed("fund_basic", [
            {"ts_code": code, "market": "O" if i == 5 else "E",
             "fund_type": {2: "货币市场型", 3: None}.get(i, "债券型")}
            for i, code in enumerate(codes)
        ])
        self.seed("fund_daily", [{"ts_code": code, "trade_date": day, "close": 0 if i == 1 else 2}
                                 for i, code in enumerate(codes)])
        self.seed("fund_nav", [{"ts_code": code, "nav_date": day, "ann_date": day, "unit_nav": 2}
                               for code in codes[:-1]] + [
            {"ts_code": codes[0], "nav_date": day, "ann_date": "20240103", "unit_nav": 0, "accum_nav": 2},
            {"ts_code": codes[-1], "nav_date": "20240101", "ann_date": day, "unit_nav": 2},
            {"ts_code": "510007.OF", "nav_date": day, "ann_date": day, "unit_nav": 2},
        ])
        with patch.object(computed, "TECH_CODE_BATCH", 1):
            rows = computed.ComputedClient(self.store).query(
                self.profiles["fund_premium_daily"], {"start_date": "20240101", "end_date": day})
        self.assertEqual(rows, [])

    def test_fund_premium_ambiguous_undated_nav_requires_a_newer_announcement(self):
        code, day = "510300.SH", "20240102"
        self.seed("fund_basic", [{"ts_code": code, "market": "E", "fund_type": "股票型"}])
        self.seed("fund_daily", [{"ts_code": code, "trade_date": day, "close": 4}])
        nav = {"ts_code": code, "nav_date": day, "ann_date": None}
        self.seed("fund_nav", [{**nav, "unit_nav": 2}, {**nav, "unit_nav": 3}])
        self.assertEqual(self.store.row_count("fund_nav"), 2)
        client = computed.ComputedClient(self.store)
        profile = self.profiles["fund_premium_daily"]
        params = {"start_date": day, "end_date": day}
        self.assertEqual(client.query(profile, params), [])
        self.seed("fund_nav", [{**nav, "ann_date": "20240103", "unit_nav": 4}])
        row, = client.query(profile, params)
        self.assertEqual((row["premium_pct"], row["nav_ann_date"]), ("0", "20240103"))

    def test_gold_factors_read_local_inputs(self):
        days = trading_days(date(2024, 1, 2), 3)
        compact = [day.strftime("%Y%m%d") for day in days]
        self.seed("fund_daily", [{"ts_code": "518880.SH", "trade_date": d, "close": 5.0 + i * 0.1}
                                 for i, d in enumerate(compact)])
        self.seed("etf_share_size", [{"ts_code": "518880.SH", "trade_date": d, "exchange": "SSE", "total_share": 100.0 + i}
                                     for i, d in enumerate(compact)])
        self.seed("fund_nav", [
            {"ts_code": "518880.SH", "nav_date": compact[0], "ann_date": compact[0], "unit_nav": 4.0},
            {"ts_code": "518880.SH", "nav_date": compact[0], "ann_date": compact[1], "unit_nav": 5.0},
            {"ts_code": "518880.SH", "nav_date": compact[1], "ann_date": compact[1], "unit_nav": 5.0},
        ])
        self.seed("sge_daily", [{"ts_code": "Au99.99", "trade_date": d, "close": 480.0} for d in compact])
        self.seed("fx_daily", [{"ts_code": code, "trade_date": d, "bid_close": price} for d in compact
                               for code, price in (("XAUUSD.FXCM", 2000.0), ("XAGUSD.FXCM", 25.0), ("USDCNH.FXCM", 7.2))])
        self.seed("us_trycr", [{"date": d.isoformat(), "y10": 2.0} for d in days])

        class NoUpstream:
            def query(self, *_args, **_kwargs):
                raise AssertionError("computed datasets must not call an upstream")

        result = run_ingestion(self.store, self.profiles, ["gold_factor_daily"], client=NoUpstream(), mode="history",
                               start=days[0].isoformat(), end=days[-1].isoformat(), today="2024-03-01")
        self.assertEqual(result["datasets"][0]["status"], "complete", result)
        self.assertEqual(self.store.row_count("gold_factor_daily"), 18)
        crowding = self.store.query_rows(self.profiles["gold_factor_daily"], code="gold_crowding", limit=2)["rows"]
        self.assertEqual([row["date"] for row in crowding], [days[2].isoformat(), days[1].isoformat()])
        self.assertEqual(crowding[1]["value"], "2")
        premium = self.store.query_rows(self.profiles["gold_factor_daily"], code="gold_sge_premium", limit=1)["rows"][0]
        self.assertAlmostEqual(float(premium["value"]), round((480 / (2000 * 7.2 / 31.1034768) - 1) * 100, 4))

    def test_usd_index_reads_fx_daily_and_skips_missing_pairs(self):
        days = [day.strftime("%Y%m%d") for day in trading_days(date(2024, 1, 2), 3)]
        self.seed("fx_daily", [{"ts_code": code, "trade_date": day, "bid_close": rate}
                               for day in days for code, rate in DXY_RATES.items()
                               if not (day == days[1] and code == "USDSEK.FXCM")])

        class NoUpstream:
            def query(self, *_args, **_kwargs):
                raise AssertionError("computed datasets must not call an upstream")

        result = run_ingestion(self.store, self.profiles, ["usd_index_daily"], client=NoUpstream(), mode="history",
                               start="2024-01-02", end="2024-01-31", today="2024-03-01")
        self.assertEqual(result["datasets"][0]["status"], "complete", result)
        rows = self.store.query_rows(self.profiles["usd_index_daily"], limit=10)["rows"]
        self.assertEqual([row["trade_date"] for row in rows], [days[2], days[0]])
        self.assertAlmostEqual(float(rows[0]["dxy"]), ice_dxy(DXY_RATES), places=6)
        self.assertEqual(float(rows[0]["dxy_pct_chg"]), 0.0)
        self.assertEqual(rows[0]["usdsek"], "10.5")

    def test_eps_consensus_reads_report_rc(self):
        def report(code, day, org, eps):
            return {"ts_code": code, "name": "样例", "report_date": day, "report_title": "年报点评",
                    "org_name": org, "author_name": "张三", "quarter": "2024Q4", "eps": eps, "np": 1000.0}

        self.seed("report_rc", [report("600000.SH", "20231020", "甲证券", 1.0),
                                report("600000.SH", "20240105", "乙证券", 1.4),
                                report("000001.SZ", "20240105", "甲证券", 2.0)])

        class NoUpstream:
            def query(self, *_args, **_kwargs):
                raise AssertionError("computed datasets must not call an upstream")

        result = run_ingestion(self.store, self.profiles, ["eps_consensus"], client=NoUpstream(), mode="history",
                               start="2024-01-01", end="2024-01-31", today="2024-03-01")
        self.assertEqual(result["datasets"][0]["status"], "complete", result)
        row = self.store.query_rows(self.profiles["eps_consensus"], code="600000.SH", limit=10)["rows"]
        self.assertEqual([(item["calc_date"], item["year"], item["n_institutions"]) for item in row],
                         [("20240105", "2024", 2)])
        self.assertEqual(float(row[0]["eps_avg"]), 1.2)
        self.assertEqual(self.store.row_count("eps_consensus"), 2)

    def test_industry_peer_valuation_reads_local_tables(self):
        self.seed("index_member_all", [
            {"l1_code": "801780.SI", "l1_name": "银行", "l2_code": "801782.SI", "l2_name": "国有大型银行Ⅱ",
             "l3_code": "857821.SI", "l3_name": "国有大型银行Ⅲ", "ts_code": code, "name": code,
             "in_date": "20100101", "out_date": None, "is_new": "Y"}
            for code in ("601398.SH", "601939.SH")
        ])
        self.seed("fina_indicator", [
            {"ts_code": "601398.SH", "ann_date": "20230330", "end_date": "20221231", "roe": 10.5},
            {"ts_code": "601398.SH", "ann_date": "20231030", "end_date": "20230930", "roe": 7.0},
            {"ts_code": "601939.SH", "ann_date": "20230330", "end_date": "20221231", "roe": 11.5},
        ])
        self.seed("daily_basic", [
            {"ts_code": code, "trade_date": "20240102", "pe_ttm": pe, "pb": 0.5, "total_mv": 1000.0}
            for code, pe in (("601398.SH", 5.0), ("601939.SH", 6.0))
        ])

        class NoUpstream:
            def query(self, *_args, **_kwargs):
                raise AssertionError("computed datasets must not call an upstream")

        dataset = "industry_peer_valuation"
        profile = self.profiles[dataset]
        previous = profile | {"fields": [x for x in profile["fields"] if x not in INDUSTRY_ADDITIONS],
                              "request": profile["request"] | {"version": 1}}
        part, = plan_partitions(self.store, previous, mode="history", start=date(2024, 1, 1),
                                end=date(2024, 1, 31), today=date(2024, 3, 1))
        old_id = _partition_id(previous, part, "history")
        self.store.commit_partition(previous, old_id, part.params, [
            {"trade_date": "20240102", "level": "L2", "ind_code": "801782.SI", "pe_median": 5.5},
        ])
        result = run_ingestion(self.store, self.profiles, [dataset], client=NoUpstream(),
                               mode="history", start="2024-01-01", end="2024-01-31", today="2024-03-01")
        self.assertEqual(result["datasets"][0]["status"], "complete", result)
        self.assertTrue(self.store.partition_done(dataset, old_id))
        self.assertTrue(self.store.partition_done(dataset, _partition_id(profile, part, "history")))
        (row,) = self.store.query_rows(profile, code="801782.SI", limit=10)["rows"]
        self.assertEqual((row["level"], row["n_members"], row["pe_count"]), ("L2", 2, 2))
        self.assertEqual((row["n_constituents"], row["pe_ttm_valid_count"], row["pb_valid_count"]), (2, 2, 2))
        self.assertAlmostEqual(float(row["pe_ttm_aggregate"]), 60 / 11)
        self.assertEqual(float(row["pb_aggregate"]), 0.5)
        self.assertEqual(float(row["pe_median"]), 5.5)
        self.assertEqual(float(row["roe_median"]), 11.0)
        self.assertEqual(self.store.row_count("industry_peer_valuation"), 2)

    def test_rotation_same_for_backfill_and_incremental_across_a_holiday_and_membership_change(self):
        dataset = "sw_industry_rotation"
        profile = self.profiles[dataset]
        dates = trading_days(date(2024, 1, 2), 21)
        holiday = dates.pop(12)
        self.seed("trade_cal", [{"exchange": "SSE", "cal_date": holiday.strftime("%Y%m%d"), "is_open": "0"}])
        days = [d.strftime("%Y%m%d") for d in dates]
        last = days[-1]
        codes = [f"{n:06d}.SZ" for n in range(1, 22)]
        banks, tech = "801780.SI", "801080.SI"
        self.seed("index_member_all", [
            {"ts_code": stock, "in_date": "20230101", "l1_code": banks if i < 10 else tech,
             "l1_name": "银行" if i < 10 else "电子"}
            for i, stock in enumerate(codes)
        ] + [{"ts_code": codes[19], "in_date": last, "l1_code": banks, "l1_name": "银行"}])
        self.seed("daily", [
            {"ts_code": code, "trade_date": day, "amount": (1000 if i == 20 and day == last
                                                          else {0: 100, 1: 80}.get(i, 10)),
             "close": {0: 60, 1: 49}.get(i, 100) if day == last else 100,
             "pct_chg": {0: 5, 1: -1, 2: None}.get(i, 0)}
            for i, code in enumerate(codes) for day in days
        ])
        self.seed("daily_basic", [
            {"ts_code": code, "trade_date": last, "turnover_rate": 12 if i == 0 else 1}
            for i, code in enumerate(codes)
        ])
        self.seed("adj_factor", [
            {"ts_code": code, "trade_date": day, "adj_factor": 2 if day == last and i < 2 else 1}
            for i, code in enumerate(codes) for day in days
        ])

        client = SimpleNamespace(query=lambda *args, **kwargs: self.fail("unexpected upstream"))
        with patch.object(computed, "EW_CODE_BATCH", 4), patch.object(
                self.store, "scan_rows", wraps=self.store.scan_rows) as scans:
            result = run_ingestion(self.store, self.profiles, [dataset], client=client, mode="history",
                                   start=dates[0], end=dates[-1], today="2024-02-01")
            self.assertEqual(result["datasets"][0]["status"], "complete", result)
            for call in scans.call_args_list:
                if call.args[0] in {"daily", "daily_basic", "adj_factor"}:
                    self.assertLessEqual(len(call.kwargs["codes"]), 4)
        self.assertEqual(self.store.row_count(dataset), 40)
        history = self.store.query_rows(profile, code=banks, limit=30)["rows"]
        previous, row = sorted(history, key=lambda r: r["trade_date"])[-2:]
        self.assertEqual((previous["n_members"], previous["active_count"]), (10, 2))
        self.assertIsNone(previous.get("above_ma20"))
        self.assertIsNone(previous.get("turnover_rate"))
        self.assertEqual((row["n_members"], row["n_traded"]), (11, 11))
        self.assertEqual((row["advancers"], row["change_count"]), (1, 10))
        self.assertAlmostEqual(float(row["amount_share"]), 100 * 270 / 1360)
        self.assertEqual(float(row["turnover_rate"]), 2)
        self.assertEqual((row["breadth_count"], row["eligible_count"], row["active_count"]), (11, 11, 1))
        self.assertAlmostEqual(float(row["above_ma20"]), 100 / 11)
        self.assertEqual(float(row["active_share"]), 50)
        self.assertAlmostEqual(float(row["excess_share"]), 50 - 1100 / 21)
        self.assertEqual((float(row["hhi"]), float(row["rotation_speed"])), (0.5, 50))

        # Replace the output row so a skipped incremental cannot masquerade as success.
        self.seed(dataset, [{"trade_date": last, "ind_code": banks, "n_traded": 0}])
        result = run_ingestion(self.store, self.profiles, [dataset], client=client, mode="incremental",
                               start=dates[-1], end=dates[-1], today="2024-02-01")
        self.assertEqual(result["datasets"][0]["status"], "complete", result)
        self.assertEqual(self.store.query_rows(profile, code=banks, limit=1)["rows"], [row])
        service = PublicQuery(self.store, self.profiles, b"x" * 32)
        self.addCleanup(service.close)
        with self.assertRaises(PublicQueryError) as error:
            service.rows(dataset, SimpleNamespace(scopes={"industry_peer_valuation": None}, csv=False))
        self.assertEqual(error.exception.status, 403)
        allowed = SimpleNamespace(scopes={dataset: None}, csv=False)
        actual, = service.rows(dataset, allowed, code=banks, start=last)["rows"]
        self.assertEqual((actual["ind_name"], actual["rotation_speed"]), ("银行", "50"))

    def test_rotation_gaps_do_not_turn_into_zero_or_a_shorter_lookback(self):
        profile = self.profiles["sw_industry_rotation"]
        client = computed.ComputedClient(self.store)
        dates = trading_days(date(2024, 1, 2), 26)
        days = [d.strftime("%Y%m%d") for d in dates]
        stocks = ("000001.SZ", "000002.SZ")
        params = {"start_date": days[0], "end_date": days[-1]}
        self.seed("daily", [
            {"ts_code": stock, "trade_date": day, "amount": 10, "close": 10}
            for stock in stocks for i, day in enumerate(days) if i != 20 and (i != 4 or stock == stocks[0])
        ])
        self.seed("index_member_all", [{"ts_code": stocks[0], "in_date": "20230101", "l1_code": "801780.SI"}])
        self.assertFalse(any(row["trade_date"] == days[9] for row in client.query(profile, params)))
        self.seed("index_member_all", [{"ts_code": stocks[1], "in_date": "20230101", "l1_code": "801780.SI"}])
        rows = {row["trade_date"]: row for row in client.query(profile, params)}
        self.assertNotIn(days[4], rows)  # partial market
        self.assertNotIn(days[20], rows)  # missing open session
        self.assertIsNone(rows[days[8]]["active_share"])
        self.assertEqual(rows[days[9]]["active_count"], 1)
        self.assertEqual(rows[days[19]]["rotation_speed"], 0)
        self.assertIsNone(rows[days[19]]["advancers"])
        self.assertIsNone(rows[days[19]]["above_ma20"])  # adj_factor missing
        self.assertIsNone(rows[days[19]]["turnover_rate"])
        self.assertIsNone(rows[days[24]]["active_count"])
        self.assertIsNone(rows[days[24]]["hhi"])
        self.assertEqual(rows[days[25]]["active_share"], 100)
        self.assertIsNone(rows[days[25]]["rotation_speed"])

    def test_equal_weight_pe_and_concentration_read_local_tables_in_code_batches(self):
        days = ["20240102", "20240103"]
        codes = {"600000.SH": 10.0, "600036.SH": 5.0, "601398.SH": None, "300750.SZ": 20.0, "300059.SZ": 40.0}
        self.seed("daily_basic", [{"ts_code": code, "trade_date": day, "pe_ttm": pe}
                                  for day in days for code, pe in codes.items()])
        self.seed("index_weight", [
            {"index_code": "399006.SZ", "con_code": code, "trade_date": "20231229", "weight": 50.0}
            for code in ("300750.SZ", "300059.SZ")
        ] + [{"index_code": "000300.SH", "con_code": code, "trade_date": "20231229", "weight": 25.0}
             for code in ("600000.SH", "600036.SH", "601398.SH", "300750.SZ")])
        self.seed("daily", [{"ts_code": f"{n:06d}.SZ", "trade_date": day, "open": 1, "high": 1, "low": 1, "close": 1,
                             "pre_close": 1, "change": 0, "pct_chg": 0, "vol": 1, "amount": float(n)}
                            for day in days for n in range(1, 21)])
        scans = []
        original = self.store.scan_rows

        def recording_scan(dataset_id, fields, **kwargs):
            scans.append((dataset_id, len(kwargs["codes"]) if kwargs.get("codes") else None))
            return original(dataset_id, fields, **kwargs)

        class NoUpstream:
            def query(self, *_args, **_kwargs):
                raise AssertionError("computed datasets must not call an upstream")

        with patch.object(self.store, "scan_rows", recording_scan), patch.object(computed, "EW_CODE_BATCH", 2):
            result = run_ingestion(self.store, self.profiles, ["index_ew_pe", "a_turnover_concentration"],
                                   client=NoUpstream(), mode="history", start="2024-01-01", end="2024-01-31",
                                   today="2024-03-01")
        self.assertEqual({item["dataset_id"]: item["status"] for item in result["datasets"]},
                         {"index_ew_pe": "complete", "a_turnover_concentration": "complete"}, result)
        self.assertEqual(sorted(size for table, size in scans if table == "daily_basic"), [1, 2, 2])
        self.assertEqual(sorted(size for table, size in scans if table == "daily"), [2] * 10)
        hs300 = self.store.query_rows(self.profiles["index_ew_pe"], code="000300.SH", limit=1)["rows"][0]
        self.assertEqual((hs300["trade_date"], hs300["n_members"], hs300["pe_count"], hs300["loss_count"]),
                         ("20240103", 4, 3, 1))
        self.assertAlmostEqual(float(hs300["pe_ttm_ew"]), 3 / (1 / 10 + 1 / 5 + 1 / 20))
        sse = self.store.query_rows(self.profiles["index_ew_pe"], code="000001.SH", limit=1)["rows"][0]
        self.assertEqual((sse["method"], sse["n_members"]), ("exchange", 3))
        self.assertEqual(self.store.row_count("index_ew_pe"), 6)
        top = self.store.query_rows(self.profiles["a_turnover_concentration"], limit=1)["rows"][0]
        self.assertEqual((top["n_stocks"], top["top_n"]), (20, 1))
        self.assertAlmostEqual(float(top["top_share"]), 20 / 210 * 100)


if __name__ == "__main__":
    unittest.main()
