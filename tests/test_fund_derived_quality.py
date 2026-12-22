"""Operational diagnostics must distinguish matched codes, classification rows and benchmark intervals."""

from datetime import date, timedelta
import unittest
from unittest.mock import patch

from financedb.catalog import load_profiles
from financedb.computed import ComputedClient
from financedb.ingest import run_ingestion
from financedb.storage import Store


DAY = date(2024, 3, 31)
A, B, C = "000001.OF", "000002.OF", "000003.OF"


class FundDerivedQualityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profiles = load_profiles()

    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.client = ComputedClient(self.store)

    def seed(self, key, rows):
        self.store.apply_business_rows(self.profiles[key], rows)

    def query(self, key, **options):
        return self.client.query(dict(self.profiles[key], _observation_day=DAY, **options), {})

    def test_no_published_long_report_explains_empty_snapshot_and_keeps_old_values(self):
        self.seed("fund_report_index", [
            dict(ts_code=A, ann_id="a", ann_date="2024-02-01", end_date="2023-12-31", report_type="Q4"),
            dict(ts_code=A, ann_id="b", ann_date="2024-04-01", end_date="2023-12-31", report_type="FY"),
        ])
        key = "fund_exposure"
        self.seed(key, [dict(ts_code=A, observed_date="20240330", taxonomy="SW1", class_code="01", status="matched")])
        report = run_ingestion(self.store, self.profiles, [key], client=self.client, today=DAY, mode="incremental")
        self.assertEqual(report["status"], "failed")
        self.assertIn("fund_report_index 未见截至观察日已公告的年报或中报", report["datasets"][0]["message"])
        self.assertEqual(self.store.row_count(key), 1)

    def test_missing_details_and_ambiguous_versions_keep_reason_rows(self):
        base = dict(ann_date="2024-03-01", end_date="2023-12-31", report_type="FY")
        self.seed("fund_report_index", [dict(base, ts_code=A, ann_id="a"), dict(base, ts_code=B, ann_id="b"),
                                        dict(base, ts_code=B, ann_id="c")])
        rows = self.query("fund_exposure")
        self.assertEqual({r["status"] for r in rows}, {"missing_detail", "ambiguous_version"})
        self.assertFalse(any("weight_pct" in r for r in rows))
        summary = " ".join(rows.warnings)
        for label in ("SW1 当日 ETF 名录未核验", "THS_N 匹配 0 个代码", "未匹配 2 个",
                      "缺同版全持股明细 1", "公告版本不明确 1"):
            self.assertIn(label, summary)

    def test_only_today_em_observations_count_and_class_rows_are_not_codes(self):
        for code, day in [(A, 31), (B, 30)]:
            industry = self.profiles["fund_industry_allocation"]
            rows = [dict(ts_code=code, con_code=c, end_date="2023-12-31") for c in ("01", "02")]
            self.store.commit_partition(industry, code, {"ts_code": code}, rows,
                                        current_membership_observed_at=f"2024-03-{day}T01:00:00Z")
        reverse = self.query("fund_exposure_reverse")
        self.assertEqual({r["ts_code"] for r in reverse}, {A})
        self.assertIn("EM 库内样本 2 个代码，当日匹配 1 个（2 行），当日未匹配 1 个", reverse.warnings)
        for kind in ("SW1", "THS_N"):
            self.assertIn(f"{kind} 无当日正向暴露记录", reverse.warnings)
        self.seed("fund_exposure", [
            dict(ts_code=C, taxonomy="SW1", class_code="03", status="matched", observed_date="20240331"),
            dict(ts_code=C, taxonomy="SW1", class_code="04", status="matched", observed_date="20240331"),
            dict(ts_code=B, taxonomy="THS_N", class_code=None, status="missing_detail", observed_date="20240331"),
        ])
        rows = self.query("fund_exposure_reverse")
        self.assertEqual(len(rows), 5)
        self.assertIn("SW1 匹配 1 个代码（2 行），未匹配 0 个", rows.warnings)
        self.assertIn("THS_N 匹配 0 个代码（0 行），未匹配 1 个（缺同版全持股明细 1）", rows.warnings)

    def test_risk_distinguishes_configured_verified_and_usable_benchmarks(self):
        levels = [((DAY - timedelta(days=i)).strftime("%Y%m%d"), 100 + i % 9) for i in range(184)]
        self.seed("fund_basic", [dict(ts_code=code, market="O", fund_type="股票型", benchmark="甲*100%")
                                 for code in (A, B, C)])
        self.seed("fund_nav", [dict(ts_code=c, nav_date=d, ann_date=d, adj_nav=v)
                               for c in (A, B, C) for d, v in levels])
        self.seed("index_daily", [dict(ts_code="000100.SH", trade_date=d, close=v) for d, v in levels])
        self.assertFalse(hasattr(self.query("fund_return_snapshot"), "warnings"))
        risk = "fund_risk_snapshot"
        absolute = self.query(risk)
        self.assertIn("本批结果仅含绝对风险收益指标", absolute.warnings)
        self.assertTrue(all(row["index_code"] is None for row in absolute))
        bindings = {A: dict(benchmark="甲*100%", index_code="000100.SH"),
                    B: dict(benchmark="乙*100%", index_code="000100.SH"),
                    C: dict(benchmark="甲*100%", index_code="000200.SH")}
        rows = self.query(risk, benchmark_bindings=bindings)
        self.assertEqual({r["ts_code"] for r in rows}, {A, B})
        self.assertEqual([r["correlation"] for r in rows if "correlation" in r], [1])
        self.assertIn("基准配置 3 个代码，主档核对通过 2 个", rows.warnings[0])
        self.assertIn("有效相关系数 1 行（1 个代码）", rows.warnings[0])
        with patch("financedb.fund_metrics._risk", side_effect=lambda _days, _nav, prices, label:
                   {"correlation": 0.0} if prices and label == "6m" else {}):
            zero = self.query(risk, benchmark_bindings=bindings)
        self.assertIn("有效相关系数 1 行（1 个代码）", zero.warnings[0])
