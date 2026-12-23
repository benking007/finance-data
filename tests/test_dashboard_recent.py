"""Recent checks use only an in-memory business store, with SQLite writes disabled during detection."""

from datetime import date, datetime, timedelta
import unittest

from financedb.catalog import load_profiles
from financedb.dashboard_recent import RECENT_CHECKS, inspect_recent
from financedb.ingest import IngestCancelled, SHANGHAI
from financedb.storage import Store
from tests.test_dashboard_repair_checks import DATES, END, OPEN, US_CLOSED, fixture


START = END - timedelta(days=29)


class RecentInspectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profiles = load_profiles()

    def setUp(self):
        self.store = Store("sqlite:///:memory:")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.rows = fixture()
        self.rows["global_asset_daily"] = [
            {"trade_date": d.isoformat(), "ts_code": code, "close": 101}
            for d in DATES for code in ("OIL", "BTCUSD") if code == "BTCUSD" or d.weekday() < 5
        ]
        self.rows["moneyflow_ind_dc"] = [
            {"trade_date": day, "ts_code": "BK0001", "content_type": "行业", "net_amount": 0} for day in OPEN
        ]
        self.steps = []

    def remove(self, key, **fields):
        self.rows[key] = [row for row in self.rows[key] if not all(row[k] == v for k, v in fields.items())]

    def inspect(self, start=START, end=END, **kwargs):
        for dataset, rows in self.rows.items():
            if rows:
                self.store.apply_business_rows(self.profiles[dataset], rows)
        with self.store.engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA query_only = ON")
        gaps, warnings = inspect_recent(self.store, start=start, end=end, cancelled=lambda: False,
                                        progress=lambda *args: self.steps.append(args), **kwargs)
        indexed = {(row["dataset_id"], row["date"], row["code"]): row["reason"] for row in gaps}
        self.assertEqual(len(gaps), len(indexed))
        self.assertTrue(all(row["title"] == self.profiles[row["dataset_id"]]["title"] for row in gaps))
        self.assertEqual([i for i, _, _ in self.steps], list(range(RECENT_CHECKS + 1)))
        self.assertTrue(all(total == RECENT_CHECKS and label for _, total, label in self.steps))
        return indexed, "\n".join(warnings)

    def test_no_writes_or_false_us_holidays(self):
        self.assertNotIn(US_CLOSED, {row["trade_date"] for row in self.rows["index_global"]})
        self.assertEqual(({}, ""), self.inspect())

    def test_only_confirmed_open_days_and_known_missing_quotes(self):
        self.remove("trade_cal", cal_date="20261120")
        self.remove("index_daily", trade_date="20261120")
        self.remove("index_daily", trade_date="20261127", ts_code="000001.SH")
        self.remove("index_global", trade_date="20261202", ts_code="SPX")
        self.remove("index_global", trade_date="20261214", ts_code="IXIC")
        self.remove("index_daily", trade_date="20261201", ts_code="H11001.CSI")
        gaps, warnings = self.inspect()
        self.assertEqual({("trade_cal", "2026-11-20", ""), ("index_daily", "2026-11-27", "000001.SH"),
                          ("index_global", "2026-12-02", "SPX")}, gaps.keys())
        for market in ("SSE", "SZSE"):
            self.assertIn(market, gaps["trade_cal", "2026-11-20", ""])
        self.assertIn("中证全债", warnings)
        self.assertIn("IXIC", warnings)

    def test_fxcm_missing_single_pair_versus_unknown_session_and_derived_day(self):
        self.remove("fx_daily", ts_code="XAUUSD.FXCM", trade_date="20261127")
        self.remove("fx_daily", ts_code="USDCNH.FXCM", trade_date="20261130")
        self.remove("fx_daily", ts_code="USDSEK.FXCM", trade_date="20261201")
        self.remove("usd_index_daily", trade_date="20261201")
        self.remove("usd_index_daily", trade_date="20261202")
        for code in ("USDCHF.FXCM", "GBPUSD.FXCM"):
            self.remove("fx_daily", ts_code=code, trade_date="20261204")
        gaps, warnings = self.inspect()
        self.assertEqual({("fx_daily", "2026-12-01", "USDSEK.FXCM"), ("usd_index_daily", "2026-12-02", "")},
                         gaps.keys())
        self.assertIn("黄金周五", warnings)
        self.assertIn("离岸人民币", warnings)
        self.assertIn("多对汇率", warnings)

    def test_confirmed_curve_terms_and_missing_fixing(self):
        self.rows["yc_cb"].clear()
        self.rows["cn_credit_curve"].clear()
        self.rows["cn_repo_fixing"][0]["rate_code"] = "FDR001"
        gaps, warnings = self.inspect()
        self.assertEqual({("yc_cb", "2026-12-14", ""), ("cn_credit_curve", "2026-12-14", "")}, gaps.keys())
        self.assertIn("2、3、10", gaps["yc_cb", "2026-12-14", ""])
        self.assertIn("FDR007", warnings)

    def test_wrong_nonempty_dollar_index_and_return_are_checked_against_same_six_closes(self):
        self.rows["usd_index_daily"][-2]["dxy"] = 106.1
        self.rows["usd_index_daily"][-1]["dxy_pct_chg"] = -0.02
        gaps, _ = self.inspect()
        self.assertEqual({("usd_index_daily", "2026-12-11", ""), ("usd_index_daily", "2026-12-14", "")},
                         gaps.keys())
        self.assertIn("涨跌幅", gaps["usd_index_daily", "2026-12-14", ""])

    def test_fed_waits_after_sofr_but_detects_older_and_same_publication_missing_effr(self):
        self.rows["nyfed_reference_rate"] = [
            {"rate_code": code, "effective_date": day, "percent_rate": 4.14} for code, day in
            (("SOFR", "2026-12-10"), ("OBFR", "2026-12-11"), ("SOFR", "2026-12-14"))]
        gaps, warnings = self.inspect(now=datetime(2026, 12, 15, 21, 30, tzinfo=SHANGHAI))
        self.assertEqual({("nyfed_reference_rate", "2026-12-10", "EFFR"),
                          ("nyfed_reference_rate", "2026-12-11", "EFFR")}, gaps.keys())
        self.assertIn("EFFR 可能仍待发布", warnings)

    def test_manual_history_suggestions_never_join_the_approved_recent_gaps(self):
        self.remove("index_daily", trade_date="20261214", ts_code="H11001.CSI")
        self.rows["imf_gold_reserves"] = [
            {"month": f"2026{m:02}", "country_code": "CHN", "tonnes": 100} for m in range(1, 12)]
        self.rows["sw_industry_rotation"] = [
            {"trade_date": "20261214", "ind_code": str(i), "ind_name": f"行业{i}", "amount_share": 1,
             "turnover_rate": 2} for i in range(31)]
        first = date(2023, 12, 14)
        self.rows["trade_cal"].extend(
            {"exchange": "SSE", "cal_date": day.strftime("%Y%m%d"), "is_open": int(day.weekday() < 5)}
            for i in range((START - first).days) for day in [first + i * timedelta(days=1)])
        suggestions = []
        gaps, warnings = self.inspect(manual=suggestions)
        self.assertFalse(gaps)
        self.assertIn("index_basic 不含该代码", warnings)
        self.assertEqual([("index_daily", "H11001.CSI", "2026-12-14", "2026-12-14"),
                          ("sw_industry_rotation", "", "2023-12-14", "2026-12-11"),
                          ("imf_gold_reserves", "", "2021-11-01", "2025-12-31")],
                         [(i["dataset_id"], i["code"], i["start"], i["end"]) for i in suggestions])

    def test_btc_weekend_oil_session_and_incomplete_upstream(self):
        self.remove("global_asset_daily", trade_date="2026-11-28", ts_code="BTCUSD")
        self.remove("global_asset_daily", trade_date="2026-11-30", ts_code="OIL")
        self.remove("daily_basic", trade_date="20261127")
        self.remove("industry_peer_valuation", trade_date="20261127")
        self.remove("index_ew_pe", trade_date="20261127")
        self.remove("moneyflow_ind_dc", trade_date="20261201")
        gaps, warnings = self.inspect()
        self.assertEqual({("global_asset_daily", "2026-11-28", ""), ("daily_basic", "2026-11-27", ""),
                          ("moneyflow_ind_dc", "2026-12-01", "")}, gaps.keys())
        self.assertIn("布伦特", warnings)

    def test_derived_columns_and_coalesced_index_day(self):
        self.remove("index_ew_pe", trade_date="20261201")
        self.remove("industry_peer_valuation", trade_date="20261204")
        self.rows["industry_peer_valuation"][-1]["pe_ttm_valid_count"] = None
        gaps, _ = self.inspect()
        self.assertEqual({("index_ew_pe", "2026-12-01", ""), ("industry_peer_valuation", "2026-12-04", ""),
                          ("industry_peer_valuation", "2026-12-14", "")}, gaps.keys())
        for code in ("000300.SH", "399006.SZ"):
            self.assertIn(code, gaps["index_ew_pe", "2026-12-01", ""])

    def test_ineligible_snapshots_warn_without_recalculating(self):
        self.rows["index_weight"].clear()
        self.rows["index_member_all"].clear()
        gaps, warnings = self.inspect()
        self.assertFalse(gaps)
        self.assertIn("成分快照", warnings)
        self.assertIn("申万行业成分", warnings)

    def test_missing_derived_value_needs_a_positive_constituent(self):
        self.remove("index_ew_pe", trade_date="20261214")
        self.rows["daily_basic"][-1]["pe_ttm"] = None
        self.rows["moneyflow_ind_dc"][-1]["content_type"] = "概念"
        gaps, warnings = self.inspect()
        self.assertEqual({("moneyflow_ind_dc", "2026-12-14", "")}, gaps.keys())
        self.assertIn("没有可用的正 PE 成分股", warnings)

    def test_six_months_only_and_confirmed_publication(self):
        self.remove("cn_m", month="202611")
        self.remove("cn_pmi", month="202605")
        self.remove("cn_ppi", month="202606")
        gaps, _ = self.inspect()
        self.assertEqual({("cn_m", "2026-11", ""), ("cn_ppi", "2026-06", "")}, gaps.keys())

    def test_start_of_month_does_not_presume_last_month_was_published(self):
        self.remove("cn_m", month="202611")
        gaps, warnings = self.inspect(end=date(2026, 11, 30))
        self.assertFalse(gaps)
        self.assertIn("2026-11 M2 同比", warnings)

    def test_invalid_month_is_a_gap_even_if_publication_date_is_unknown(self):
        self.rows["cn_m"][-1]["m2_yoy"] = None
        self.rows["cn_m"][-2]["m2_yoy"] = 0
        gaps, warnings = self.inspect(end=date(2026, 11, 30))
        self.assertEqual({("cn_m", "2026-11", "")}, gaps.keys())
        self.assertIn("指标无效", gaps["cn_m", "2026-11", ""])
        self.assertNotIn("M2 同比", warnings)

    def test_stop(self):
        with self.assertRaises(IngestCancelled):
            inspect_recent(self.store, start=START, end=END, cancelled=lambda: True,
                           progress=lambda *_: self.fail("cancelled before first step"))
