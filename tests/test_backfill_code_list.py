"""Single-table backfill limited to a code list. Temporary SQLite and fake clients only."""

from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.ops import (
    ACTIVE, JobManager, backfill_code_list_reason, backfill_code_param, history_backfill_tree, parse_backfill_codes,
)
from financedb.web import create_app


ORIGIN = "http://127.0.0.1:8765"
ADMIN = {"username": "codes-admin", "password": "fixture-code-list-password"}
INDEXES = {"CSI": ["000300.SH", "000905.SH"], "SZSE": ["399006.SZ"], "SSE": ["000001.SH"], "SW": []}
WANTED = ["000300.SH", "399006.SZ"]
RANGE = {"start": "2026-01-01", "end": "2026-02-28"}


class IndexClient:
    def __init__(self):
        self.calls = []
        self.lock = Lock()

    def query(self, profile, params, *, cancelled=None):
        with self.lock:
            self.calls.append((profile["id"], dict(params)))
        if profile["id"] == "index_basic":
            market = params["market"]
            return [{"ts_code": code, "market": market, "name": code} for code in INDEXES[market]]
        code = params["index_code"]
        return [{"index_code": code, "con_code": "600000.SH", "trade_date": params["start_date"], "weight": "1.5"}]

    def weight_codes(self):
        return sorted({params["index_code"] for dataset, params in self.calls if dataset == "index_weight"})


class CodeListRulesTest(unittest.TestCase):
    def setUp(self):
        self.profiles = load_profiles()

    def test_tables_that_request_by_code_accept_a_list(self):
        self.assertEqual(backfill_code_param(self.profiles["index_weight"]), "index_code")
        self.assertEqual(backfill_code_param(self.profiles["index_daily"]), "ts_code")
        self.assertEqual(backfill_code_param(self.profiles["daily"]), "ts_code")
        self.assertIsNone(backfill_code_list_reason(self.profiles["index_weight"]))

    def test_tables_that_cannot_narrow_by_code_explain_why(self):
        self.assertIsNone(backfill_code_param(self.profiles["repurchase"]))
        self.assertIn("不接受代码参数", backfill_code_list_reason(self.profiles["repurchase"]))
        self.assertIn("没有证券代码字段", backfill_code_list_reason(self.profiles["cn_gdp"]))
        with self.assertRaisesRegex(ValueError, "请清空代码清单"):
            parse_backfill_codes(self.profiles["repurchase"], ["000001.SZ"])

    def test_codes_are_split_normalized_and_validated(self):
        profile = self.profiles["index_weight"]
        self.assertEqual(parse_backfill_codes(profile, ["000300.sh, 399006.SZ\n000300.SH，399006.SZ"]), WANTED)
        self.assertEqual(parse_backfill_codes(profile, ["  ", ""]), [])
        self.assertEqual(parse_backfill_codes(profile, None), [])
        for bad in (["000300.SH'--"], ["000300.SH/1"], ["中证500"], ["../etc"], ["A" * 33]):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "代码格式不正确"):
                parse_backfill_codes(profile, bad)
        with self.assertRaisesRegex(ValueError, "最多 200 个"):
            parse_backfill_codes(profile, [f"{number:06d}.SH" for number in range(201)])
        with self.assertRaisesRegex(ValueError, "不在该表已配置的标的范围内"):
            parse_backfill_codes(self.profiles["fut_index_daily"], ["NHAI.NH", "XYZ.NH"])

    def test_backfill_tree_marks_code_list_support(self):
        profiles = {key: self.profiles[key] for key in ("index_weight", "repurchase")}
        inventory = {"entries": [{"doc_id": 1, "profile_ids": ["index_weight", "repurchase"]}],
                     "tree": [{"title": "测试", "children": [{"doc_id": 1}]}]}
        tree = history_backfill_tree(profiles, inventory)
        weight, repurchase = tree[0]["children"]
        self.assertEqual(weight["code_list"], {"param": "index_code"})
        self.assertIn("reason", repurchase["code_list"])

    def test_dataset_codes_are_history_only(self):
        with TemporaryDirectory() as directory:
            from financedb.storage import Store
            store = Store(f"sqlite:///{Path(directory, 'f.sqlite3')}")
            try:
                with self.assertRaisesRegex(ValueError, "按表指定代码"):
                    run_ingestion(store, self.profiles, ["index_weight"], client=IndexClient(), mode="incremental",
                                  dataset_codes={"index_weight": WANTED})
            finally:
                store.close()


class CodeListBackfillTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        all_profiles = load_profiles()
        self.profiles = {key: all_profiles[key] for key in ("index_basic", "index_weight", "repurchase")}
        self.enterContext(patch.dict("os.environ", {"TUSHARE_TOKEN": ""}))
        self.enterContext(patch("financedb.ops.load_profiles", return_value=self.profiles))
        self.client = IndexClient()
        self.url = f"sqlite:///{self.directory / 'finance.sqlite3'}"
        self.manager = JobManager(self.url, client_factory=lambda _: self.client)
        self.addCleanup(self.manager.close)
        self.manager.set_token("fixture-job-token")

    def finished(self):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            state = self.manager.state()
            job = state["history_backfill"]
            if job and job["status"] not in ACTIVE and not state["active_jobs"]:
                return job
            sleep(0.02)
        self.fail(f"backfill did not finish: {self.manager.state()['history_backfill']}")

    def weight_partitions(self):
        return self.manager.store.list_partitions("index_weight")

    def test_code_list_limits_partitions_and_later_runs_still_cover_other_codes(self):
        emitted = []
        original = self.manager.ops_log.emit
        self.enterContext(patch.object(self.manager.ops_log, "emit",
                                       side_effect=lambda *a, **k: (emitted.append((a, k)), original(*a, **k))[1]))
        job = self.manager.start_history_backfill(dataset_id="index_weight", codes=["000300.sh,399006.SZ"], **RANGE)
        self.assertEqual(job["codes"], WANTED)
        done = self.finished()
        self.assertEqual(done["status"], "complete", done)
        self.assertEqual(done["codes"], WANTED)
        entry, = done["datasets"]
        # 59 days in 28-day windows: 3 windows per code.
        self.assertEqual((entry["planned"], entry["completed"]), (6, 6))
        self.assertEqual(self.client.weight_codes(), WANTED)
        markets = sorted(params["market"] for dataset, params in self.client.calls if dataset == "index_basic")
        self.assertEqual(markets, sorted(INDEXES))
        self.assertEqual(sorted({item["params"]["index_code"] for item in self.weight_partitions()}), WANTED)
        started = next(k for a, k in emitted if a and a[0] == "job.started")
        self.assertEqual(started["detail"]["codes"], WANTED)
        self.assertIn("仅 000300.SH、399006.SZ", started["message"])

        self.client.calls.clear()
        self.manager.start_history_backfill(dataset_id="index_weight", codes=WANTED, **RANGE)
        resumed = self.finished()
        entry, = resumed["datasets"]
        self.assertEqual((entry["planned"], entry["skipped"], entry["completed"]), (6, 6, 0))
        self.assertEqual(self.client.weight_codes(), [])

        self.client.calls.clear()
        self.manager.start_history_backfill(dataset_id="index_weight", **RANGE)
        full = self.finished()
        self.assertNotIn("codes", full)
        entry, = full["datasets"]
        self.assertEqual((entry["planned"], entry["skipped"], entry["completed"]), (12, 6, 6))
        self.assertEqual(self.client.weight_codes(), ["000001.SH", "000905.SH"])

    def test_stopped_code_list_backfill_resumes_with_the_same_list(self):
        from threading import Event
        entered, release = Event(), Event()
        query = self.client.query

        def blocking(profile, params, *, cancelled=None):
            if profile["id"] == "index_weight" and not release.is_set():
                entered.set()
                release.wait(5)
            return query(profile, params, cancelled=cancelled)

        self.client.query = blocking
        job = self.manager.start_history_backfill(dataset_id="index_weight", codes=WANTED, **RANGE)
        self.assertTrue(entered.wait(5))
        self.manager.stop_job(expected_job_id=job["id"])
        release.set()
        stopped = self.finished()
        self.assertEqual(stopped["status"], "cancelled")
        self.assertIn("续跑时填同一代码清单", stopped["message"])
        done_before = len([item for item in self.weight_partitions() if item["status"] == "complete"])
        self.assertLess(done_before, 6)

        self.client.calls.clear()
        self.manager.start_history_backfill(dataset_id="index_weight", codes=WANTED, **RANGE)
        resumed = self.finished()
        entry, = resumed["datasets"]
        self.assertEqual(resumed["status"], "complete")
        self.assertEqual((entry["planned"], entry["skipped"], entry["completed"]), (6, done_before, 6 - done_before))
        self.assertEqual(self.client.weight_codes(), WANTED if done_before < 3 else ["399006.SZ"])

    def test_workbench_rejects_unusable_code_lists(self):
        browser = self.enterContext(TestClient(
            create_app(self.url, job_manager=self.manager, accounts_path=str(self.directory / "accounts.sqlite3")),
            base_url=ORIGIN, headers={"Origin": ORIGIN}, client=("127.0.0.1", 49000),
        ))
        self.assertEqual(browser.post("/auth/register", json=ADMIN).status_code, 200)
        cases = [
            ({"dataset_id": "repurchase", "codes": ["000001.SZ"]}, "不接受代码参数"),
            ({"dataset_id": "index_weight", "codes": ["000300.SH/1"]}, "代码格式不正确"),
            ({"group": "computed", "codes": ["000300.SH"]}, "整组回刷不能指定代码清单"),
        ]
        for body, message in cases:
            with self.subTest(body=body):
                response = browser.post("/ops/jobs/history-backfill", json=body | RANGE)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn(message, response.json()["detail"])
        self.assertEqual(self.client.calls, [])
        reset = {"dataset_id": "index_weight", "start": "2026-01-01", "end": "2026-01-05", "codes": WANTED}
        preview = browser.post("/ops/date-resets/preview", json=reset)
        self.assertEqual(preview.status_code, 422, preview.text)
        self.assertIn("请先清空代码清单", preview.json()["detail"])
        confirmed = browser.post("/ops/date-resets", json=reset | {"fingerprint": "x", "confirm": "x"})
        self.assertEqual(confirmed.status_code, 422, confirmed.text)
        self.assertEqual(browser.post("/ops/date-resets/preview", json=reset | {"codes": []}).status_code, 200)

        started = browser.post("/ops/jobs/history-backfill",
                               json={"dataset_id": "index_weight", "codes": ["000300.SH\n399006.sz"]} | RANGE)
        self.assertEqual(started.status_code, 202, started.text)
        self.assertEqual(self.finished()["codes"], WANTED)


if __name__ == "__main__":
    unittest.main()
