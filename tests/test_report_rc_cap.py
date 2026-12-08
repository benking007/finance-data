import unittest

from financedb.catalog import CAP_PRESETS, _expand_cap_preset, load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store, split_scope_message


DAY = "2026-12-04"
STAMP = "20261204"
DIRECTORY = ("000001.SZ", "600000.SH", "600001.SH")


def forecast(code, org="甲"):
    return {"ts_code": code, "report_date": STAMP, "org_name": org, "quarter": "2026Q4"}


class ReportClient:
    """Fixture upstream for report_rc.

    ``unpaged`` is what a request without offset returns. Offset requests read
    ``rows`` when ``paging`` is on, otherwise they repeat the unpaged batch.
    Per-code requests filter ``rows`` unless ``per_code`` overrides them.
    """

    def __init__(self, rows, *, unpaged=None, paging=True, per_code=None):
        self.rows = rows
        self.unpaged = list(rows if unpaged is None else unpaged)
        self.paging = paging
        self.per_code = per_code or {}
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        dataset = profile["id"]
        self.calls.append((dataset, params.copy()))
        if dataset == "stock_basic":
            return [{"ts_code": code} for code in DIRECTORY]
        if "ts_code" in params:
            code = params["ts_code"]
            if code in self.per_code:
                return list(self.per_code[code])
            return [row for row in self.rows if row["ts_code"] == code]
        if "offset" in params:
            if not self.paging:
                return list(self.unpaged)
            return self.rows[params["offset"]:params["offset"] + params["limit"]]
        return list(self.unpaged)

    def code_calls(self):
        return [params["ts_code"] for dataset, params in self.calls if dataset == "report_rc" and "ts_code" in params]


class ReportRcCapTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        profiles = load_profiles()
        self.profiles = {key: profiles[key] for key in ("stock_basic", "report_rc")}
        self.profiles["stock_basic"] |= {"request": {"strategy": "snapshot"}}
        self.assertEqual(self.profiles["report_rc"]["key"], [])
        self.assertEqual(self.profiles["report_rc"]["row_limit"], 3000)

    def collect(self, client, row_limit):
        self.profiles["report_rc"] = self.profiles["report_rc"] | {"row_limit": row_limit}
        report = run_ingestion(self.store, self.profiles, ["stock_basic", "report_rc"], client=client,
                               mode="incremental", start=DAY, end=DAY, today=DAY)
        return next(item for item in report["datasets"] if item["dataset_id"] == "report_rc")

    def parent(self):
        return next(item for item in self.store.list_partitions("report_rc") if "ts_code" not in item["params"])

    def stored(self):
        return sorted((row["ts_code"], row["org_name"])
                      for row in self.store.query_rows(self.profiles["report_rc"], limit=100)["rows"])

    def test_over_cap_day_completes_when_verified_pages_repeat_the_sample(self):
        rows = [forecast(code, org) for code in DIRECTORY for org in ("甲", "乙")]
        client = ReportClient(rows)
        report = self.collect(client, row_limit=4)
        self.assertEqual(report["status"], "complete", report)
        parent = self.parent()
        self.assertEqual(parent["status"], "complete")
        self.assertEqual(parent["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assertEqual(parent["source_count"], len(rows))
        self.assertEqual(self.stored(), sorted((row["ts_code"], row["org_name"]) for row in rows))
        self.assertEqual(client.code_calls(), [])

    def test_exact_cap_replayed_by_pages_is_still_split_by_code(self):
        # Three rows at a cap of three: the walk ends without new rows, which
        # does not prove the day. Directory codes are fetched one by one.
        rows = [forecast("000001.SZ"), forecast("600000.SH"), forecast("600000.SH", "乙")]
        client = ReportClient(rows)
        report = self.collect(client, row_limit=3)
        self.assertEqual(report["status"], "complete", report)
        self.assertCountEqual(client.code_calls(), DIRECTORY)
        parent = self.parent()
        self.assertEqual(parent["status"], "complete")
        self.assertEqual(parent["message"], split_scope_message(self.profiles["report_rc"], parent["params"]) or "")
        self.assertEqual(parent["source_count"], 0)
        self.assertEqual(self.stored(), sorted((row["ts_code"], row["org_name"]) for row in rows))

    def test_outside_code_is_fetched_but_does_not_block_the_day(self):
        rows = [forecast("000001.SZ"), forecast("900932.BJ"), forecast("600000.SH"), forecast("600001.SH")]
        client = ReportClient(rows, unpaged=rows[:3], paging=False)
        report = self.collect(client, row_limit=3)
        self.assertEqual(report["status"], "complete", report)
        self.assertIn("900932.BJ", client.code_calls())
        self.assertIn("600001.SH", client.code_calls())
        self.assertEqual(self.stored(), sorted((row["ts_code"], row["org_name"]) for row in rows))
        parent = self.parent()
        self.assertEqual(parent["status"], "complete")
        self.assertNotIn("名录外", parent["message"])

    def test_child_missing_a_sampled_row_keeps_the_day_open(self):
        # report_rc has no business key, so the whole sampled row must reappear.
        rows = [forecast("000001.SZ"), forecast("000001.SZ", "乙"), forecast("600000.SH")]
        client = ReportClient(rows, paging=False, per_code={"000001.SZ": [forecast("000001.SZ")]})
        report = self.collect(client, row_limit=3)
        self.assertNotEqual(report["status"], "complete", report)
        parent = self.parent()
        self.assertEqual(parent["status"], "partial")
        # The capped sample is kept while the day stays open.
        self.assertIn(("000001.SZ", "乙"), self.stored())


class CapPresetTest(unittest.TestCase):
    def test_capped_datasets_share_one_preset(self):
        profiles = load_profiles()
        preset = CAP_PRESETS["verified_code_split"]
        for dataset in ("moneyflow_dc", "ccass_hold", "report_rc"):
            request = profiles[dataset]["request"]
            self.assertNotIn("cap_preset", request)
            self.assertEqual({key: request[key] for key in preset}, preset, dataset)
        self.assertEqual(profiles["moneyflow_dc"]["request"]["cap_code_supplement"], "exchange_announcements")
        self.assertNotIn("cap_code_supplement", profiles["report_rc"]["request"])
        self.assertEqual(profiles["ccass_hold"]["request"]["cap_code_source"], "hk_basic")
        self.assertEqual(profiles["report_rc"]["request"]["cap_code_source"], "stock_basic")

    def test_preset_rejects_unknown_names_and_duplicate_fields(self):
        with self.assertRaises(ValueError):
            _expand_cap_preset({"id": "x", "request": {"cap_preset": "missing"}})
        with self.assertRaises(ValueError):
            _expand_cap_preset({"id": "x", "request": {"cap_preset": "verified_code_split", "retain_capped_rows": False}})
        profile = {"id": "x", "request": {"strategy": "date", "cap_preset": "verified_code_split"}}
        _expand_cap_preset(profile)
        profile["request"]["cap_split"].append("other")
        self.assertEqual(CAP_PRESETS["verified_code_split"]["cap_split"], ["ts_code"])


if __name__ == "__main__":
    unittest.main()
