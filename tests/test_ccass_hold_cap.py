import unittest

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store


DAY = "2026-04-29"
STAMP = "20260429"
DIRECTORY = ("00001.HK", "00005.HK", "00960.HK", "00700.HK")


def hold(code, ratio):
    return {
        "trade_date": STAMP, "ts_code": code, "name": "样本",
        "shareholding": "1000", "hold_nums": "1", "hold_ratio": ratio,
    }


class OverCapCcassClient:
    """The unpaged response is the whole day and is longer than the configured cap.

    A per-code request that ignores the filter returns the same batch, so splitting
    the day cannot finish the children.
    """

    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        self.calls.append((profile["id"], params.copy()))
        if "ts_code" in params:
            return list(self.rows)
        if "offset" in params:
            return self.rows[params["offset"]:params["offset"] + params["limit"]]
        return list(self.rows)


class CappedCcassClient:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        dataset = profile["id"]
        self.calls.append((dataset, params.copy()))
        if dataset == "hk_basic":
            return [{"ts_code": code} for code in DIRECTORY]
        if "ts_code" in params:
            return [row for row in self.rows if row["ts_code"] == params["ts_code"]]
        if "offset" in params:
            return self.rows[:profile["row_limit"]]
        return self.rows[:profile["row_limit"]]


class CcassHoldCapTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        profiles = load_profiles()
        self.profiles = {key: profiles[key] for key in ("hk_basic", "ccass_hold")}
        self.assertEqual(self.profiles["ccass_hold"]["key"], ["trade_date", "ts_code"])
        self.assertEqual(self.profiles["ccass_hold"]["row_limit"], 5000)
        self.assertEqual(
            [name for name in self.profiles["ccass_hold"]["fields"]],
            ["trade_date", "ts_code", "name", "shareholding", "hold_nums", "hold_ratio"],
        )

    def collect(self, client, *, datasets=("ccass_hold",)):
        report = run_ingestion(
            self.store, self.profiles, list(datasets), client=client,
            mode="incremental", start=DAY, end=DAY, today=DAY,
        )
        return next(item for item in report["datasets"] if item["dataset_id"] == "ccass_hold")

    def parent(self):
        return next(item for item in self.store.list_partitions("ccass_hold") if "ts_code" not in item["params"])

    def test_over_cap_day_completes_when_verified_pages_repeat_the_full_sample(self):
        self.profiles["ccass_hold"] = self.profiles["ccass_hold"] | {"row_limit": 4}
        rows = [hold(f"{index:05d}.HK", f"{index}.25") for index in range(1, 7)]
        client = OverCapCcassClient(rows)
        report = self.collect(client)
        self.assertEqual(report["status"], "complete", report)
        parent = self.parent()
        self.assertEqual(parent["params"], {"trade_date": STAMP})
        self.assertEqual(parent["status"], "complete")
        self.assertEqual(parent["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assertEqual(parent["source_count"], len(rows))
        self.assertCountEqual(
            [row["ts_code"] for row in self.store.query_rows(self.profiles["ccass_hold"])["rows"]],
            [row["ts_code"] for row in rows],
        )
        self.assertFalse(any(dataset == "ccass_hold" and "ts_code" in params for dataset, params in client.calls))

    def test_exact_cap_recovers_directory_codes_missing_from_the_first_page(self):
        self.profiles["ccass_hold"] = self.profiles["ccass_hold"] | {"row_limit": 3}
        # The capped page keeps an outside code. Two directory codes sit past the cap
        # and must be fetched; accepting only the first page would drop them.
        rows = [
            hold("00001.HK", "1.10"),
            hold("09988.HK", "9.90"),
            hold("00005.HK", "2.20"),
            hold("00960.HK", "75.30"),
            hold("00700.HK", "4.40"),
        ]
        client = CappedCcassClient(rows)
        report = self.collect(client, datasets=("hk_basic", "ccass_hold"))
        self.assertEqual(report["status"], "complete", report)
        self.assertCountEqual(
            [row["ts_code"] for row in self.store.query_rows(self.profiles["ccass_hold"])["rows"]],
            [row["ts_code"] for row in rows],
        )
        self.assertIn(("ccass_hold", {"trade_date": STAMP, "ts_code": "00960.HK"}), client.calls)
        self.assertIn(("ccass_hold", {"trade_date": STAMP, "ts_code": "00700.HK"}), client.calls)
        self.assertIn(("ccass_hold", {"trade_date": STAMP, "ts_code": "09988.HK"}), client.calls)
        parent = self.parent()
        self.assertEqual(parent["status"], "complete")
        self.assertNotIn("名录外", parent["message"])
        stored = self.store.query_rows(self.profiles["ccass_hold"], code="00960.HK", limit=10)["rows"][0]
        self.assertEqual(stored["shareholding"], "1000")
        self.assertEqual(stored["hold_ratio"], "75.30")


if __name__ == "__main__":
    unittest.main()
