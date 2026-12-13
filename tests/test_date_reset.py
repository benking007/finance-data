"""Clearing one table's dates from the workbench so a backfill fetches them again. Temporary SQLite only."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest

from fastapi.testclient import TestClient

from financedb import date_reset
from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.ops import JobManager
from financedb.targets import WORKBENCH_JOB, WorkbenchOnly
from financedb.web import create_app


ORIGIN = "http://127.0.0.1:8765"
HEADERS = {"Origin": ORIGIN}
DAYS = ("20260629", "20260630", "20260702")
DIRECTORY = ("00001.HK", "00700.HK")


def holding(day, code, name, shares):
    return {"trade_date": day, "ts_code": code, "name": name, "shareholding": shares,
            "hold_nums": "3", "hold_ratio": "1.00"}


class CcassClient:
    """20260630 stops on the cap and is split by code; the other days fit in one response."""

    def __init__(self, rows, capped_day="20260630"):
        self.rows = rows
        self.capped_day = capped_day
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        dataset = profile["id"]
        self.calls.append((dataset, dict(params)))
        if dataset == "hk_basic":
            return [{"ts_code": code} for code in DIRECTORY]
        matched = [row for row in self.rows if row["trade_date"] == params.get("trade_date")]
        if "ts_code" in params:
            return [row for row in matched if row["ts_code"] == params["ts_code"]]
        if "offset" in params:
            return []
        return matched[:2] if params.get("trade_date") == self.capped_day else matched


class DateResetTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = temp.name
        self.url = f"sqlite:///{Path(temp.name, 'finance.sqlite3')}"
        self.manager = JobManager(self.url, client_factory=lambda token: None,
                                  runner=lambda *args, **kwargs: {"status": "complete", "datasets": []})
        self.addCleanup(self.manager.close)
        profiles = load_profiles()
        self.profiles = {"hk_basic": profiles["hk_basic"], "ccass_hold": profiles["ccass_hold"] | {"row_limit": 2}}
        self.rows = [
            holding("20260629", "00001.HK", "长和", "10"),
            holding("20260629", "00700.HK", "腾讯控股", "11"),
            holding("20260630", "603000.SH", "50ETF", "22"),
            holding("20260630", "00001.HK", "长和", "20"),
            holding("20260630", "00700.HK", "腾讯控股", "21"),
            holding("20260702", "00001.HK", "长和", "30"),
        ]
        self.collect(CcassClient(self.rows))

    def collect(self, client, start="2026-06-29", end="2026-07-02"):
        report = run_ingestion(self.manager.store, self.profiles, ["hk_basic", "ccass_hold"], client=client,
                               mode="history", start=start, end=end, today="2026-12-13")
        return next(item for item in report["datasets"] if item["dataset_id"] == "ccass_hold")

    def stored_days(self):
        rows = self.manager.store.query_rows(self.profiles["ccass_hold"], limit=50)["rows"]
        return sorted((row["trade_date"], row["ts_code"]) for row in rows)

    def checkpoints(self, day):
        return [item for item in self.manager.store.list_partitions("ccass_hold", limit=500)
                if item["params"].get("trade_date") == day]

    def test_preview_counts_only_the_selected_day_and_its_split_children(self):
        self.assertEqual(len(self.stored_days()), 6)
        self.assertGreater(len(self.checkpoints("20260630")), 1)
        plan = self.manager.preview_date_reset(dataset_id="ccass_hold", start="2026-06-30", end="2026-06-30")
        self.assertEqual(plan["rows"], 3)
        self.assertEqual(plan["partitions"], len(self.checkpoints("20260630")))
        self.assertEqual(plan["confirm_phrase"], "ccass_hold 20260630")
        self.assertNotIn("_partition_ids", plan)
        self.assertEqual(len(self.stored_days()), 6)
        wider = self.manager.preview_date_reset(dataset_id="ccass_hold", start="2026-06-29", end="2026-07-02")
        self.assertEqual(wider["rows"], 6)
        self.assertEqual(wider["confirm_phrase"], "ccass_hold 20260629-20260702")

    def test_reset_deletes_the_day_and_a_backfill_fetches_it_again(self):
        plan = self.manager.preview_date_reset(dataset_id="ccass_hold", start="2026-06-30", end="2026-06-30")
        events = []
        with patch.object(self.manager.ops_log, "emit",
                          side_effect=lambda event, *args, **fields: events.append((event, args, fields))):
            result = self.manager.reset_dates(dataset_id="ccass_hold", start="2026-06-30", end="2026-06-30",
                                              fingerprint=plan["fingerprint"], confirm="ccass_hold 20260630",
                                              user="operator")
        self.assertEqual((result["rows_deleted"], result["partitions_reset"]), (3, plan["partitions"]))
        self.assertEqual(self.stored_days(), [("20260629", "00001.HK"), ("20260629", "00700.HK"),
                                              ("20260702", "00001.HK")])
        self.assertEqual(self.checkpoints("20260630"), [])
        self.assertTrue(self.checkpoints("20260629"))
        self.assertEqual(self.manager.store.row_count("ccass_hold"), 3)
        self.assertNotIn("ccass_hold", self.manager._dataset_owners)
        cleared = [(args, fields) for event, args, fields in events if event == "data.dates_cleared"]
        self.assertEqual(len(cleared), 1)
        args, fields = cleared[0]
        self.assertEqual(args, ("WARN",))
        self.assertEqual(fields["lane"], "date_reset")
        self.assertEqual(fields["detail"]["user"], "operator")
        self.assertEqual((fields["detail"]["rows_deleted"], fields["detail"]["start"]), (3, "2026-06-30"))

        client = CcassClient(self.rows)
        report = self.collect(client, start="2026-06-30", end="2026-06-30")
        self.assertEqual(report["status"], "complete", report)
        self.assertIn(("ccass_hold", {"trade_date": "20260630"}), client.calls)
        self.assertEqual(len(self.stored_days()), 6)
        untouched = CcassClient(self.rows)
        self.collect(untouched, start="2026-06-29", end="2026-06-29")
        self.assertNotIn(("ccass_hold", {"trade_date": "20260629"}), untouched.calls)

    def test_wrong_phrase_or_changed_data_deletes_nothing(self):
        plan = self.manager.preview_date_reset(dataset_id="ccass_hold", start="2026-06-30", end="2026-06-30")
        arguments = {"dataset_id": "ccass_hold", "start": "2026-06-30", "end": "2026-06-30", "user": "operator"}
        with self.assertRaisesRegex(ValueError, "ccass_hold 20260630"):
            self.manager.reset_dates(**arguments, fingerprint=plan["fingerprint"], confirm="ccass_hold")
        with self.assertRaisesRegex(RuntimeError, "重新预览"):
            self.manager.reset_dates(**arguments, fingerprint="stale", confirm="ccass_hold 20260630")
        self.assertEqual(len(self.stored_days()), 6)
        self.assertTrue(self.checkpoints("20260630"))
        self.assertNotIn("ccass_hold", self.manager._dataset_owners)

    def test_realtime_snapshot_and_oversized_ranges_are_refused(self):
        for dataset_id in ("rt_k", "rt_precious", "hk_basic", "unknown_table"):
            with self.subTest(dataset_id=dataset_id), self.assertRaises(ValueError):
                self.manager.preview_date_reset(dataset_id=dataset_id, start="2026-06-30", end="2026-06-30")
        with self.assertRaisesRegex(ValueError, "31"):
            self.manager.preview_date_reset(dataset_id="ccass_hold", start="2026-06-01", end="2026-07-02")
        with self.assertRaises(ValueError):
            self.manager.preview_date_reset(dataset_id="ccass_hold", start="2026-07-01", end="2026-06-30")

    def test_a_table_in_a_running_job_cannot_be_cleared(self):
        plan = self.manager.preview_date_reset(dataset_id="ccass_hold", start="2026-06-30", end="2026-06-30")
        owner = type("Run", (), {"job": {"id": "x", "mode": "history", "lane": "backfill", "title": "ccass_hold"}})()
        self.manager._dataset_owners["ccass_hold"] = owner
        with self.assertRaisesRegex(RuntimeError, "请等任务结束再清除"):
            self.manager.reset_dates(dataset_id="ccass_hold", start="2026-06-30", end="2026-06-30",
                                     fingerprint=plan["fingerprint"], confirm="ccass_hold 20260630", user="operator")
        self.assertIs(self.manager._dataset_owners.pop("ccass_hold"), owner)
        self.assertEqual(len(self.stored_days()), 6)

    def test_a_long_job_blocks_only_while_the_table_is_still_ahead_of_it(self):
        plan = self.manager.preview_date_reset(dataset_id="ccass_hold", start="2026-06-30", end="2026-06-30")
        entry = {"dataset_id": "ccass_hold", "status": "queued", "dependency": False}
        run = type("Run", (), {"job": {"id": "full", "mode": "history", "is_full": True}, "datasets": {"ccass_hold": entry}})()
        arguments = {"dataset_id": "ccass_hold", "start": "2026-06-30", "end": "2026-06-30",
                     "fingerprint": plan["fingerprint"], "confirm": "ccass_hold 20260630", "user": "operator"}
        with patch.object(self.manager, "_active_runs", return_value=[run]):
            with self.assertRaisesRegex(RuntimeError, "全库离线"):
                self.manager.reset_dates(**arguments)
            entry["status"] = "complete"
            self.assertEqual(self.manager.reset_dates(**arguments)["rows_deleted"], 3)

    def test_clear_refuses_a_workbench_database_outside_the_workbench(self):
        store = self.manager.store
        store.write_operation("job_history", [])
        profile = self.profiles["ccass_hold"]
        plan = date_reset.preview(store, profile, *date_reset.parse_range("2026-06-30", "2026-06-30"))
        with self.assertRaises(WorkbenchOnly):
            date_reset.clear(store, profile, plan)
        token = WORKBENCH_JOB.set(True)
        try:
            self.assertEqual(date_reset.clear(store, profile, plan)["rows_deleted"], 3)
        finally:
            WORKBENCH_JOB.reset(token)

    def test_window_checkpoints_that_overlap_the_range_are_reset(self):
        request = {"strategy": "window", "start_param": "start_date", "end_param": "end_date"}
        span = date_reset.partition_span(request, {"start_date": "20260601", "end_date": "20260701", "ts_code": "X"})
        self.assertEqual([day.isoformat() for day in span], ["2026-06-01", "2026-07-01"])
        self.assertIsNone(date_reset.partition_span(request, {"ts_code": "X"}))
        self.assertIsNone(date_reset.date_stamps(request, *date_reset.parse_range("2026-06-30", "2026-06-30")))
        monthly = {"strategy": "date", "unit": "month", "date_param": "month", "date_format": "%Y%m"}
        self.assertEqual(date_reset.partition_span(monthly, {"month": "202606"})[0].isoformat(), "2026-06-01")
        self.assertIsNone(date_reset.date_stamps(monthly, *date_reset.parse_range("2026-06-01", "2026-06-30")))

    def test_operations_page_endpoints_need_an_admin_on_the_same_origin(self):
        accounts = str(Path(self.directory, "accounts.sqlite3"))
        admin = {"username": "reset-operator", "password": "fixture-reset-password"}
        target = {"dataset_id": "ccass_hold", "start": "2026-06-30", "end": "2026-06-30"}
        with TestClient(create_app(self.url, job_manager=self.manager, accounts_path=accounts), base_url=ORIGIN,
                        client=("127.0.0.1", 49000)) as browser:
            self.assertEqual(browser.post("/ops/date-resets/preview", json=target, headers=HEADERS).status_code, 401)
            self.assertEqual(browser.post("/auth/register", json=admin, headers=HEADERS).status_code, 200)
            elsewhere = {"Origin": "https://elsewhere.test"}
            self.assertEqual(browser.post("/ops/date-resets/preview", json=target, headers=elsewhere).status_code, 403)
            reply = browser.post("/ops/date-resets/preview", json=target, headers=HEADERS)
            self.assertEqual(reply.status_code, 200, reply.text)
            plan = reply.json()
            self.assertEqual(plan["rows"], 3)
            bad = browser.post("/ops/date-resets/preview", json=target | {"dataset_id": "rt_k"}, headers=HEADERS)
            self.assertEqual(bad.status_code, 422)
            body = target | {"fingerprint": plan["fingerprint"], "confirm": plan["confirm_phrase"]}
            self.assertEqual(browser.post("/ops/date-resets", json=body, headers=elsewhere).status_code, 403)
            self.assertEqual(browser.post("/ops/date-resets", json=body | {"confirm": "x"}, headers=HEADERS).status_code, 422)
            done = browser.post("/ops/date-resets", json=body, headers=HEADERS)
            self.assertEqual(done.status_code, 200, done.text)
            self.assertEqual(done.json()["date_reset"]["rows_deleted"], 3)
            self.assertIn("has_token", done.json())
            self.assertEqual(browser.post("/ops/date-resets", json=body, headers=HEADERS).status_code, 409)
            static = browser.get("/assets/app.js").text + browser.get("/assets/index.html").text
            self.assertIn("date-reset-open", static)
            self.assertIn("/ops/date-resets/preview", static)


if __name__ == "__main__":
    unittest.main()
