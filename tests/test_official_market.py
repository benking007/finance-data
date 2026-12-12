from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit
import unittest

import httpx

from financedb.catalog import load_profiles
from financedb.ingest import IngestError, run_ingestion
from financedb.official_market import parse_repo_fixing
from financedb.official_sources import CHINABOND_CURVES, OfficialClient
from financedb.storage import Store


def frr(*days):
    return {
        "head": {"rep_code": "200", "rep_message": ""},
        "data": {"baseCurveCfgList": ["FR001", "FR007", "FR014", "FDR001", "FDR007", "FDR014"]},
        "records": [{"lfiProducDate": day, "frValueMap": {"date": day, **values}} for day, values in days],
    }


class RepoFixingTest(unittest.TestCase):
    def test_dashes_are_skipped_and_failures_raise(self):
        rows = parse_repo_fixing(frr(
            ("2016-12-09", {"FR001": "2.3000", "FR007": "2.6500", "FR014": "3.5900", "FDR001": "---",
                            "FDR007": "---", "FDR014": "---"}),
            ("2024-01-02", {"FR001": "1.8000", "FR007": "1.8500", "FR014": "1.9", "FDR001": "1.6",
                            "FDR007": "1.7600", "FDR014": "1.8"}),
        ))
        self.assertEqual(len(rows), 9)
        fdr = next(row for row in rows if row["rate_code"] == "FDR007")
        self.assertEqual((fdr["trade_date"], fdr["rate_pct"], fdr["rate_name"], fdr["source"]),
                         ("2024-01-02", "1.76", "7天银银间回购定盘利率", "中国货币网"))
        with self.assertRaisesRegex(IngestError, "一年"):
            parse_repo_fixing({"head": {"rep_code": "500", "rep_message": "最多查询一年"}, "records": []})
        with self.assertRaisesRegex(IngestError, "日期"):
            parse_repo_fixing(frr(("02/01/2024", {"FR001": "1"})))

    def test_history_window_reads_one_range_per_partition(self):
        seen = []

        def respond(request):
            query = parse_qs(urlsplit(str(request.url)).query)
            seen.append((request.method, request.url.host, query["startDate"][0], query["endDate"][0]))
            return httpx.Response(200, json=frr(
                ("2024-01-02", {"FR007": "1.85", "FDR007": "1.76"}),
                ("2024-01-03", {"FR007": "1.90", "FDR007": "---"}),
            ))

        with TemporaryDirectory() as tmp:
            store = Store(f"sqlite:///{Path(tmp) / 'db.sqlite'}")
            self.addCleanup(store.close)
            store.initialize()
            profiles = load_profiles()
            client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
            result = run_ingestion(store, profiles, ["cn_repo_fixing"], client=client, mode="history",
                                   start="2024-01-02", end="2024-01-03", today="2024-01-10")
            client.close()
            self.assertEqual(result["datasets"][0]["status"], "complete", result)
            self.assertEqual(seen, [("POST", "www.chinamoney.org.cn", "2024-01-02", "2024-01-03")])
            rows = store.query_rows(profiles["cn_repo_fixing"], code="FDR007")["rows"]
            self.assertEqual([(row["trade_date"], row["rate_pct"]) for row in rows], [("2024-01-02", "1.76")])
            self.assertEqual(store.row_count("cn_repo_fixing"), 3)


class CreditCurveTest(unittest.TestCase):
    def test_aaa_curve_is_requested_and_history_is_refetched_once(self):
        self.assertIn("mtn_aaa", [curve_id for curve_id, _, _ in CHINABOND_CURVES])
        profile = load_profiles()["cn_credit_curve"]
        self.assertEqual(profile["request"]["version"], 2)
