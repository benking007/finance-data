import unittest

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import Store


DATASET = "dc_concept_cons"
DAY = "2026-12-09"
STAMP = "20261209"


def member(stock, theme, stamp=STAMP):
    return {"ts_code": stock, "trade_date": stamp, "name": f"股票{stock[:6]}", "theme_code": theme,
            "industry_code": "BK0001", "industry": "行业", "reason": "入选原因", "hot_num": "1"}


def concept(theme, stamp=STAMP):
    return {"theme_code": theme, "trade_date": stamp, "name": f"题材{theme[:6]}"}


class ThemeClient:
    def __init__(self, members, themes, *, cap):
        self.members = members
        self.themes = themes
        self.cap = cap
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        dataset = profile["id"]
        self.calls.append((dataset, params.copy()))
        if dataset == "trade_cal":
            return [{"exchange": "SSE", "cal_date": STAMP, "is_open": 1, "pretrade_date": "20261208"}]
        if dataset == "dc_concept":
            return [row for row in self.themes if row["trade_date"] == params["trade_date"]]
        rows = [row for row in self.members if row["trade_date"] == params["trade_date"]]
        if "theme_code" in params:
            rows = [row for row in rows if row["theme_code"] == params["theme_code"]]
        return rows[:self.cap]

    def member_calls(self):
        return [params for dataset, params in self.calls if dataset == DATASET]


class DcConceptConsCapTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        profiles = load_profiles()
        self.profiles = {key: profiles[key] for key in ("trade_cal", "dc_concept", DATASET)}
        self.profiles[DATASET] = self.profiles[DATASET] | {"row_limit": 3}
        self.members = [
            member("000001.SZ", "000053.DC"),
            member("000002.SZ", "000053.DC"),
            member("000001.SZ", "000088.DC"),
            member("600000.SH", "000088.DC"),
            member("300750.SZ", "000120.DC"),
        ]
        self.themes = [concept("000053.DC"), concept("000088.DC"), concept("000120.DC")]

    def collect(self, client):
        result = run_ingestion(self.store, self.profiles, [DATASET], client=client, mode="history",
                               start=DAY, end=DAY, today="2026-12-10")
        return next(report for report in result["datasets"] if report["dataset_id"] == DATASET)

    def parent(self):
        return next(checkpoint for checkpoint in self.store.list_partitions(DATASET)
                    if checkpoint["params"] == {"trade_date": STAMP})

    def stored(self):
        rows = self.store.query_rows(self.profiles[DATASET], fields=["ts_code", "theme_code"], limit=100)["rows"]
        return sorted((row["ts_code"], row["theme_code"]) for row in rows)

    def test_profile_splits_capped_days_by_the_same_day_concept_list(self):
        request = load_profiles()[DATASET]["request"]
        self.assertEqual(request["cap_split"], ["theme_code"])
        self.assertEqual(request["code_param"], "theme_code")
        self.assertEqual(request["partition_code_field"], "theme_code")
        self.assertEqual(request["date_cap_code_source"], "dc_concept")
        self.assertFalse(request.get("cap_include_observed") or request.get("cap_outside_optional")
                         or request.get("retain_capped_rows"))

    def test_capped_day_completes_by_fetching_every_listed_theme(self):
        client = ThemeClient(self.members, self.themes, cap=3)
        report = self.collect(client)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.parent()["status"], "complete")
        self.assertEqual(self.stored(), sorted((row["ts_code"], row["theme_code"]) for row in self.members))
        calls = client.member_calls()
        self.assertEqual(calls[0], {"trade_date": STAMP})
        self.assertCountEqual([params["theme_code"] for params in calls[1:]], ["000053.DC", "000088.DC", "000120.DC"])
        self.assertTrue(all(params["trade_date"] == STAMP for params in calls))

    def test_uncapped_day_uses_one_request(self):
        client = ThemeClient(self.members[:2], self.themes, cap=3)
        report = self.collect(client)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(client.member_calls(), [{"trade_date": STAMP}])

    def test_capped_theme_still_rejects_the_day(self):
        crowded = [member(f"00000{index}.SZ", "000053.DC") for index in range(1, 5)]
        client = ThemeClient([*crowded, member("300750.SZ", "000120.DC")], self.themes, cap=3)
        report = self.collect(client)
        self.assertNotEqual(report["status"], "complete", report)
        self.assertEqual(self.parent()["status"], "failed")
        child = next(checkpoint for checkpoint in self.store.list_partitions(DATASET)
                     if checkpoint["params"].get("theme_code") == "000053.DC")
        self.assertEqual(child["status"], "failed")
        self.assertIn("达到单次行数上限 3", child["message"])
        self.assertNotIn(("000004.SZ", "000053.DC"), self.stored())

    def test_sample_theme_missing_from_concept_list_rejects_the_day(self):
        client = ThemeClient(self.members, self.themes[1:], cap=3)
        report = self.collect(client)
        self.assertNotEqual(report["status"], "complete", report)
        failed = self.parent()
        self.assertEqual(failed["status"], "failed")
        self.assertIn("名录外 theme_code 共 1 个（000053.DC）", failed["message"])
        self.assertEqual(self.stored(), [])

    def test_empty_concept_list_does_not_complete_a_capped_day(self):
        client = ThemeClient(self.members, [], cap=3)
        report = self.collect(client)
        self.assertNotEqual(report["status"], "complete", report)
        self.assertNotEqual(self.parent()["status"], "complete")
        self.assertEqual(self.stored(), [])

    def test_empty_upstream_concept_day_is_not_checkpointed_as_empty(self):
        self.assertTrue(load_profiles()["dc_concept"]["request"]["require_nonempty"])
        self.collect(ThemeClient(self.members, [], cap=3))
        concept_day = next(checkpoint for checkpoint in self.store.list_partitions("dc_concept")
                           if checkpoint["params"] == {"trade_date": STAMP})
        self.assertEqual(concept_day["status"], "failed")
        self.assertIn("dc_concept 的 2026-12-09 标的目录尚未完整采集", self.parent()["message"])

    def legacy_empty_concept_day(self):
        # Checkpoints written before dc_concept required rows could record an empty day.
        legacy = dict(self.profiles)
        legacy["dc_concept"] = self.profiles["dc_concept"] | {
            "request": {key: value for key, value in self.profiles["dc_concept"]["request"].items()
                        if key != "require_nonempty"},
        }
        run_ingestion(self.store, legacy, ["dc_concept"], client=ThemeClient([], [], cap=3), mode="history",
                      start=DAY, end=DAY, today="2026-12-10")
        statuses = [checkpoint["status"] for checkpoint in self.store.list_partitions("dc_concept")]
        self.assertEqual(statuses, ["empty"])
        # Later days hold themes, so the table as a whole is not empty.
        self.store.apply_business_rows(self.profiles["dc_concept"], [concept("000053.DC", "20261210")])
        return legacy

    def test_empty_concept_checkpoint_names_the_empty_directory(self):
        legacy = self.legacy_empty_concept_day()
        result = run_ingestion(self.store, legacy, [DATASET], client=ThemeClient(self.members, [], cap=3),
                               mode="history", start=DAY, end=DAY, today="2026-12-10")
        report = next(item for item in result["datasets"] if item["dataset_id"] == DATASET)
        self.assertNotEqual(report["status"], "complete", report)
        message = self.parent()["message"]
        self.assertIn("dc_concept 的 2026-12-09 标的目录为空", message)
        self.assertNotIn("名录外", message)
        self.assertEqual(self.stored(), [])

    def test_backfill_refetches_a_legacy_empty_concept_day(self):
        self.legacy_empty_concept_day()
        client = ThemeClient(self.members, self.themes, cap=3)
        report = self.collect(client)
        self.assertEqual(report["status"], "complete", report)
        self.assertIn(("dc_concept", {"trade_date": STAMP}), client.calls)
        self.assertEqual(self.stored(), sorted((row["ts_code"], row["theme_code"]) for row in self.members))

    def test_concept_day_with_rows_is_not_refetched(self):
        self.collect(ThemeClient(self.members, self.themes, cap=3))
        client = ThemeClient(self.members, self.themes, cap=3)
        self.collect(client)
        self.assertNotIn("dc_concept", [dataset for dataset, _ in client.calls])


if __name__ == "__main__":
    unittest.main()
