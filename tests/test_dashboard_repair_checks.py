"""Synthetic store tests for the post-repair checks. No upstream access."""

from datetime import date, timedelta
import unittest

from financedb.catalog import load_profiles
from financedb.computed import DXY_PAIRS, usd_index_rows
from financedb.dashboard_data import GLOBAL_CODES, GOLD_CODE, INDEX_CODES, USDCNH_CODE, months_before
from financedb.dashboard_repair_checks import EW_CODES, verify_dashboard_repair
from financedb.ingest import IngestCancelled
from financedb.storage import Store


START, END = date(2026, 10, 29), date(2026, 12, 14)
DATES = [START + timedelta(days=i) for i in range((END - START).days + 1)]
OPEN = [d.strftime("%Y%m%d") for d in DATES if d.weekday() < 5]
US_CLOSED = "20261126"


def fixture():
    pairs = {code: {date.fromisoformat(day).isoformat(): 1.5 for day in OPEN} for _, code, _ in DXY_PAIRS}
    industries = [f"80{i:04}.SI" for i in range(31)]
    months = [months_before("2026-11-01", i)[:7].replace("-", "") for i in range(60, -1, -1)]
    return {
        "trade_cal": [{"exchange": market, "cal_date": d.strftime("%Y%m%d"), "is_open": int(d.weekday() < 5)}
                      for d in DATES for market in ("SSE", "SZSE")],
        "us_tradecal": [{"cal_date": d.strftime("%Y%m%d"), "is_open": int(d.weekday() < 5 and
                         d.strftime("%Y%m%d") != US_CLOSED)} for d in DATES],
        "index_daily": [{"ts_code": code, "trade_date": day, "close": 100}
                        for code in INDEX_CODES.values() for day in OPEN],
        "index_global": [{"ts_code": code, "trade_date": day, "close": 100}
                         for code in GLOBAL_CODES.values() for day in OPEN if day != US_CLOSED],
        "fx_daily": [{"ts_code": code, "trade_date": day, "bid_close": 1.5}
                     for code in (*pairs, GOLD_CODE, USDCNH_CODE) for day in OPEN],
        "usd_index_daily": usd_index_rows(pairs, first=START.isoformat(), last=END.isoformat()),
        "yc_cb": [{"ts_code": "1001.CB", "trade_date": OPEN[-1], "curve_type": "0", "curve_term": t,
                   "yield": 1.50} for t in (2, 3, 10)],
        "cn_credit_curve": [{"curve_id": "mtn_aaa", "trade_date": OPEN[-1], "term": 3, "yield_pct": 2.01}],
        "cn_m": [{"month": m, "m2_yoy": 7.1} for m in months],
        "cn_cpi": [{"month": m, "nt_yoy": -1} for m in months],
        "cn_ppi": [{"month": m, "ppi_yoy": 0} for m in months],
        "cn_pmi": [{"month": m, "pmi010000": 50} for m in months],
        "cn_repo_fixing": [{"trade_date": OPEN[-1], "rate_code": "FDR007", "rate_pct": 1.3}],
        "global_asset_daily": [{"trade_date": OPEN[-1], "ts_code": code, "close": 45} for code in ("OIL", "BTCUSD")],
        "moneyflow_ind_dc": [{"trade_date": OPEN[-1], "content_type": "行业", "ts_code": "BK0001", "net_amount": 0}],
        "daily_basic": [{"ts_code": "000001.SZ", "trade_date": day, "pe_ttm": 10} for day in OPEN],
        "index_weight": [{"index_code": code, "con_code": "000001.SZ", "trade_date": "20261021"}
                         for code in EW_CODES],
        "index_ew_pe": [{"ts_code": code, "trade_date": day, "member_date": "20261021", "pe_ttm_ew": 10}
                        for code in EW_CODES for day in OPEN],
        "index_member_all": [{"ts_code": f"{i:06}.SZ", "l1_code": code, "in_date": "20220101"}
                             for i, code in enumerate(industries)],
        "industry_peer_valuation": [{"trade_date": day, "level": "L1", "ind_code": code,
                                     "n_constituents": 1, "n_members": 1, "pe_ttm_valid_count": 1,
                                     "pe_count": 1, "pe_median": 12.3,
                                     "pe_ttm_aggregate": 12.3, "pb_valid_count": 0, "pb_aggregate": None}
                                    for day in OPEN for code in industries],
    }


class DashboardRepairChecksTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profiles = load_profiles()

    def setUp(self):
        self.store = Store("sqlite:///:memory:")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.rows = fixture()

    def check(self):
        for dataset, rows in self.rows.items():
            if rows:
                self.store.apply_business_rows(self.profiles[dataset], rows)
        return verify_dashboard_repair(self.store, start=START, end=END, cancelled=lambda: False)

    def test_valid_and_explicit_us_holiday(self):
        self.assertEqual({}, self.check())

    def test_missing_month_and_null_reading_are_separate_from_zero(self):
        self.rows["cn_m"].pop()
        self.rows["cn_m"][-1]["m2_yoy"] = None
        self.rows["cn_m"][-2]["m2_yoy"] = 0
        result = self.check()
        self.assertEqual({"cn_m"}, result.keys())
        self.assertEqual(len(result["cn_m"]), 2)
        self.assertIn("最近缺少 2026-11", result["cn_m"][0])
        self.assertIn("缺少有效值，最近为 2026-10", result["cn_m"][1])

    def test_missing_friday_has_different_treatment_for_gold_and_indices(self):
        for ds, code in (("index_daily", INDEX_CODES["sse"]), ("index_global", GLOBAL_CODES["spx"]),
                         ("fx_daily", GOLD_CODE)):
            day = "20261204" if ds == "fx_daily" else "20261127"
            self.rows[ds] = [r for r in self.rows[ds] if (r["ts_code"], r["trade_date"]) != (code, day)]
        result = self.check()
        self.assertEqual({"index_daily", "index_global", "warnings"}, set(result))
        self.assertIn("2026-11-27", result["index_daily"][0])
        self.assertIn("1 个周五", result["warnings"][0])

    def test_only_known_days_are_required_and_bond_has_no_exchange_calendar(self):
        self.rows["trade_cal"] = [row for row in self.rows["trade_cal"] if row["cal_date"] != "20261120"]
        self.rows["index_daily"] = [row for row in self.rows["index_daily"] if row["trade_date"] != "20261120"
                                    and (row["ts_code"], row["trade_date"]) != ("H11001.CSI", "20261204")]
        result = self.check()
        self.assertEqual({"warnings"}, set(result))
        self.assertTrue(any("中证全债" in text for text in result["warnings"]))

    def test_invalid_prices_date_and_derived_change(self):
        for row in self.rows["fx_daily"]:
            if row["ts_code"] == GOLD_CODE:
                row["bid_close"] = 0.0
        self.rows["usd_index_daily"][-1]["dxy_pct_chg"] = 3
        self.rows["cn_m"].pop()
        self.rows["yc_cb"][-1]["curve_type"] = 1
        self.rows["cn_credit_curve"][0]["curve_id"] = "mtn_aaplus"
        result = self.check()
        self.assertEqual({"fx_daily", "cn_m", "yc_cb", "cn_credit_curve", "usd_index_daily"}, set(result))
        self.assertIn("2026-11", result["cn_m"][0])
        self.assertIn("10 年期", result["yc_cb"][0])

    def test_six_fx_pairs_missing_one_does_not_require_an_index_value(self):
        self.rows["usd_index_daily"].pop()
        self.rows["fx_daily"] = [row for row in self.rows["fx_daily"]
                                 if (row["ts_code"], row["trade_date"]) != ("USDSEK.FXCM", OPEN[-1])]
        result = self.check()
        self.assertEqual({"warnings"}, set(result))
        self.assertIn("USDSEK.FXCM", result["warnings"][0])

    def test_index_weight_snapshot_and_old_or_missing_industry_rows(self):
        self.rows["industry_peer_valuation"][0]["pe_ttm_valid_count"] = None
        self.rows["industry_peer_valuation"].pop()
        self.rows["index_ew_pe"][-1]["member_date"] = "20261215"
        self.rows["index_weight"].pop(0)
        result = self.check()
        self.assertEqual({"industry_peer_valuation", "index_weight", "index_ew_pe"}, set(result))
        self.assertIn("2 天", result["industry_peer_valuation"][0])

    def test_cancellation_does_not_report_success(self):
        with self.assertRaises(IngestCancelled):
            verify_dashboard_repair(self.store, start=START, end=END, cancelled=lambda: True)

    def test_fixed_anchor_and_two_stale_curves_are_not_a_success(self):
        for dataset in ("yc_cb", "cn_credit_curve"):
            for row in self.rows[dataset]:
                row["trade_date"] = OPEN[-2]
        self.rows["trade_cal"] = [row for row in self.rows["trade_cal"] if row["cal_date"] != "20261127"]
        self.rows["index_daily"] = [row for row in self.rows["index_daily"] if row["trade_date"] != "20261127"]
        result = self.check()
        self.assertEqual({"index_daily", "yc_cb", "cn_credit_curve", "warnings"}, set(result))
        self.assertEqual(3, len(result["index_daily"]))
        for dataset in ("yc_cb", "cn_credit_curve"):
            self.assertIn("2026-12-14", result[dataset][0])

    def test_effectively_missing_portfolio_and_empty_secondary_inputs_block_retry(self):
        self.rows["fx_daily"] = [row for row in self.rows["fx_daily"] if row["ts_code"] != GOLD_CODE
                                 or row["trade_date"] == OPEN[-1]]
        self.rows["cn_repo_fixing"][0]["rate_code"] = "DR007"
        self.rows["global_asset_daily"].pop()
        self.rows["cn_cpi"].pop(1)
        self.rows["moneyflow_ind_dc"][0]["content_type"] = "概念"
        self.assertEqual({"fx_daily", "cn_repo_fixing", "global_asset_daily", "cn_cpi", "moneyflow_ind_dc", "warnings"},
                         set(self.check()))

    def test_reopen_the_empty_input_and_check_members_at_the_valuation_date(self):
        self.rows["daily_basic"].pop(2)
        # A former member and its replacement share the day of reclassification.
        original = self.rows["index_member_all"][0]
        self.rows["index_member_all"].append(dict(original, l1_code="801111.SI", in_date="20261130"))
        for row in self.rows["industry_peer_valuation"]:
            if row["ind_code"] == original["l1_code"] and row["trade_date"] >= "20261130":
                row["ind_code"] = "801111.SI"
        self.assertEqual({"daily_basic"}, set(self.check()))
