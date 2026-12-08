import unittest

from financedb.audit import _Audit
from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store, split_scope_message


DAY = "2026-12-04"
STAMP = "20261204"


class OverCapMoneyflowClient:
    """Unpaged response is the whole day and is longer than the configured cap."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def announcement_codes(self, *, cancelled=None):
        return ["900901.SH"]

    def query(self, profile, params, *, cancelled=None):
        dataset = profile["id"]
        self.calls.append((dataset, params.copy()))
        if dataset == "stock_basic":
            return [{"ts_code": "000001.SZ"}, {"ts_code": "600000.SH"}]
        if "ts_code" in params:
            # A per-code request that ignores the filter would cap again and
            # leave the child unfinished. The day must not depend on it.
            return list(self.rows)
        if "offset" in params:
            return self.rows[params["offset"]:params["offset"] + params["limit"]]
        return list(self.rows)


class CappedStockClient:
    def __init__(self, rows, *, offsets=False):
        self.rows = rows
        self.offsets = offsets
        self.calls = []
        self.scope_calls = 0

    def announcement_codes(self, *, cancelled=None):
        self.scope_calls += 1
        return ["200002.SZ", "900901.SH"]

    def query(self, profile, params, *, cancelled=None):
        dataset = profile["id"]
        self.calls.append((dataset, params.copy()))
        if dataset == "stock_basic":
            return [{"ts_code": code} for code in ("000001.SZ", "600000.SH")]
        if dataset == "bse_mapping":
            return [{"o_code": "838163.BJ", "n_code": "920163.BJ"}]
        if "ts_code" in params:
            return [row for row in self.rows if row["ts_code"] == params["ts_code"]]
        if self.offsets and "offset" in params:
            offset = params["offset"]
            return self.rows[offset:offset + params["limit"]]
        return self.rows[:profile["row_limit"]]


class CappedStockScopeTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        profiles = load_profiles()
        self.profiles = {key: profiles[key] for key in ("stock_basic", "bse_mapping", "share_float", "moneyflow_dc", "report_rc")}
        self.profiles["stock_basic"] |= {"request": {"strategy": "snapshot"}}
        for dataset in ("share_float", "moneyflow_dc"):
            self.profiles[dataset] |= {"row_limit": 3}

    def collect(self, dataset, client, *, auditor=None):
        report = run_ingestion(self.store, self.profiles, ["stock_basic", dataset], client=client,
                               mode="incremental", start=DAY, end=DAY, today=DAY, auditor=auditor)
        return next(item for item in report["datasets"] if item["dataset_id"] == dataset)

    def parent(self, dataset):
        return next(item for item in self.store.list_partitions(dataset) if "ts_code" not in item["params"])

    @staticmethod
    def unlock(code, holder):
        return {"ts_code": code, "ann_date": STAMP, "float_date": "20261211", "holder_name": holder}

    def test_share_float_preserves_bare_code_and_recovers_more_rows_by_exact_code(self):
        rows = [self.unlock("000001.SZ", "甲"), self.unlock("874070", "乙"), self.unlock("600000.SH", "丙"),
                self.unlock("838163.BJ", "历史代码"), self.unlock("874070", "追加股东")]
        client = CappedStockClient(rows)
        report = self.collect("share_float", client)
        self.assertEqual(report["status"], "partial", report)
        parent = self.parent("share_float")
        self.assertIn("874070", parent["message"])
        self.assertEqual(parent["status"], "partial")
        self.assertIn(("share_float", {"ann_date": STAMP, "ts_code": "874070"}), client.calls)
        self.assertCountEqual(self.store.query_rows(self.profiles["share_float"], fields=list(rows[0]))["rows"], rows)

        client.offsets = True
        self.assertEqual(self.collect("share_float", client)["status"], "complete")
        resumed = self.parent("share_float")
        self.assertEqual(resumed["partition_id"], parent["partition_id"])
        self.assertEqual(resumed["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assertEqual(self.store.row_count("share_float"), len(rows))

    def test_moneyflow_recovers_b_shares_missing_from_the_first_page(self):
        rows = [{"ts_code": code, "trade_date": STAMP, "net_amount": "2.50"}
                for code in ("000001.SZ", "200002.SZ", "600000.SH", "900901.SH")]
        client = CappedStockClient(rows)
        report = self.collect("moneyflow_dc", client)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.store.row_count("moneyflow_dc"), 4)
        self.assertIn(("moneyflow_dc", {"trade_date": STAMP, "ts_code": "900901.SH"}), client.calls)
        parent = self.parent("moneyflow_dc")
        self.assertEqual(parent["message"], split_scope_message(self.profiles["moneyflow_dc"], parent["params"]))
        self.assertEqual(client.scope_calls, 1)

    def test_moneyflow_day_completes_when_sample_codes_are_outside_the_directory(self):
        rows = [{"ts_code": code, "trade_date": STAMP, "net_amount": "2.50"}
                for code in ("000001.SZ", "600849.SH", "900933.SH", "600000.SH", "900901.SH")]
        client = CappedStockClient(rows)
        report = self.collect("moneyflow_dc", client)
        self.assertEqual(report["status"], "complete", report)
        self.assertCountEqual(
            [row["ts_code"] for row in self.store.query_rows(self.profiles["moneyflow_dc"])["rows"]],
            [row["ts_code"] for row in rows],
        )
        self.assertIn(("moneyflow_dc", {"trade_date": STAMP, "ts_code": "600849.SH"}), client.calls)
        self.assertIn(("moneyflow_dc", {"trade_date": STAMP, "ts_code": "900933.SH"}), client.calls)
        parent = self.parent("moneyflow_dc")
        self.assertEqual(parent["status"], "complete")
        self.assertNotIn("名录外", parent["message"])
        self.assertEqual(parent["message"], split_scope_message(self.profiles["moneyflow_dc"], parent["params"]))

    def test_report_rc_day_completes_when_the_sample_has_an_outside_code(self):
        self.profiles["report_rc"] = self.profiles["report_rc"] | {"row_limit": 3}
        rows = [{"ts_code": code, "report_date": STAMP, "org_name": "甲", "quarter": "2026Q4"}
                for code in ("000001.SZ", "900932.BJ", "600000.SH", "600001.SH")]
        client = CappedStockClient(rows)
        report = self.collect("report_rc", client)
        self.assertEqual(report["status"], "complete", report)
        self.assertCountEqual(
            [row["ts_code"] for row in self.store.query_rows(self.profiles["report_rc"])["rows"]],
            ["000001.SZ", "900932.BJ", "600000.SH"],
        )
        self.assertIn(("report_rc", {"report_date": STAMP, "ts_code": "900932.BJ"}), client.calls)
        parent = self.parent("report_rc")
        self.assertEqual(parent["status"], "complete")
        self.assertNotIn("名录外", parent["message"])

    def test_over_cap_day_completes_when_verified_pages_match_the_full_sample(self):
        self.profiles["moneyflow_dc"] = self.profiles["moneyflow_dc"] | {"row_limit": 4}
        rows = [{"ts_code": f"60000{index}.SH", "trade_date": STAMP, "net_amount": "1.25"} for index in range(6)]
        client = OverCapMoneyflowClient(rows)
        report = self.collect("moneyflow_dc", client)
        self.assertEqual(report["status"], "complete", report)
        parent = self.parent("moneyflow_dc")
        self.assertEqual(parent["status"], "complete")
        self.assertEqual(parent["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assertEqual(parent["source_count"], len(rows))
        self.assertCountEqual(
            [row["ts_code"] for row in self.store.query_rows(self.profiles["moneyflow_dc"])["rows"]],
            [row["ts_code"] for row in rows],
        )
        self.assertFalse(any(dataset == "moneyflow_dc" and "ts_code" in params for dataset, params in client.calls))

    def test_audit_uses_the_fresh_supplement_without_writing_its_rows(self):
        rows = [self.unlock("000001.SZ", "甲"), self.unlock("600000.SH", "乙"), self.unlock("838163.BJ", "丙")]
        targets = ["share_float", "stock_basic", "bse_mapping"]
        audit = _Audit(self.store, self.profiles, targets, ["share_float"], lambda _: None)
        report = self.collect("share_float", CappedStockClient(rows), auditor=audit)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual({item["params"]["ts_code"] for item in audit.plan}, {row["ts_code"] for row in rows})
        self.assertEqual(self.store.row_count("bse_mapping"), 0)


if __name__ == "__main__":
    unittest.main()
