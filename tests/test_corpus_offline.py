import argparse
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from financedb.__main__ import database_command
from financedb.audit import repair_category
from financedb.catalog import catalog_snapshot, load_profiles
from financedb.ingest import run_ingestion
from financedb.ops import CATEGORY_OPERATION, DATA_AUDIT_OPERATION, DEFAULT_SCHEDULE, JobManager, history_backfill_tree
from financedb.storage import Store


CORPUS_CATEGORY = "大模型语料"


class CorpusOfflineTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.url = f"sqlite:///{Path(temp.name, 'finance.sqlite3')}"
        self.profiles = load_profiles()
        self.corpus = {key for key, profile in self.profiles.items() if profile["category"] == CORPUS_CATEGORY}

    def test_corpus_remains_in_catalog_but_is_unavailable_to_collection_modes(self):
        snapshot = catalog_snapshot(self.profiles)
        entries = [entry for entry in snapshot["entries"] if entry["category"] == CORPUS_CATEGORY]
        self.assertEqual(len(entries), 10)
        self.assertEqual({key for entry in entries for key in entry["profile_ids"]}, self.corpus)
        self.assertTrue(all(entry["collection_status"] == "offline_excluded" for entry in entries))
        backfill_tree = history_backfill_tree(self.profiles, snapshot)
        self.assertNotIn(CORPUS_CATEGORY, {section["title"] for section in backfill_tree})

        manager = JobManager(self.url)
        self.addCleanup(manager.close)
        for mode in ("sample", "history", "incremental"):
            with self.subTest(mode=mode):
                selected = manager._selected(None, mode)
                self.assertTrue(self.corpus.isdisjoint(selected))
                self.assertIn("daily", selected)
                with self.assertRaisesRegex(ValueError, "anns_d"):
                    manager.start_job(mode=mode, datasets=["anns_d"])
        self.assertIn("idx_anns", manager._selected(None, "history"))
        state = manager.state()
        self.assertNotIn(CORPUS_CATEGORY, {plan["category"] for plan in state["category_schedules"]})
        self.assertNotIn(CORPUS_CATEGORY, state["data_audit_categories"])
        with self.assertRaises(ValueError):
            manager.start_category_job(category=CORPUS_CATEGORY)
        with self.assertRaises(ValueError):
            manager.start_data_audit(category=CORPUS_CATEGORY)
        with self.assertRaises(ValueError):
            manager.start_history_backfill(dataset_id="anns_d", start="2026-11-24", end="2026-11-24")

    def test_existing_rows_are_readable_and_disabled_datasets_never_call_upstream(self):
        store = Store(self.url)
        self.addCleanup(store.close)
        store.initialize()
        announcement = {
            "url": "https://example.test/announcement.pdf", "ts_code": "000001.SZ",
            "ann_date": "20261124", "title": "测试公告", "rec_time": "2026-11-24 09:00:00",
        }
        profile = self.profiles["anns_d"]
        store.commit_partition(profile, "old", {"ann_date": "20261124"}, [announcement])
        client = Mock(spec=["query"])
        client.query.side_effect = AssertionError("Disabled corpus data must not reach Tushare")
        for mode in ("sample", "history", "incremental"):
            with self.subTest(mode=mode):
                result = run_ingestion(store, self.profiles, sorted(self.corpus), client=client, mode=mode)
                self.assertEqual(result["attempted_partitions"], 0)
                self.assertEqual({item["dataset_id"]: item["status"] for item in result["datasets"]},
                                 dict.fromkeys(self.corpus, "unsupported"))

        report = repair_category(store, self.profiles, [{"dataset_id": "anns_d"}],
                                 client=client, cancelled=lambda: False, notify=lambda _: None)
        self.assertEqual((report["written"], report["skipped"], report["failed"]), (0, 1, 0))
        client.query.assert_not_called()
        self.assertEqual(store.query_rows(profile, fields=list(announcement))["rows"], [announcement])
        self.assertTrue(store.partition_done("anns_d", "old"))

    def test_persisted_schedules_and_repair_omit_disabled_corpus(self):
        store = Store(self.url)
        try:
            store.initialize()
            plan = DEFAULT_SCHEDULE | {"enabled": True, "datasets": ["anns_d"]}
            store.write_operation("schedule", plan)
            store.write_operation(CATEGORY_OPERATION, {"plans": {CORPUS_CATEGORY: plan}, "runs": {}})
            store.write_operation(DATA_AUDIT_OPERATION, {
                "report": {"id": "old-audit", "category": CORPUS_CATEGORY, "status": "complete"},
                "plan": [{"dataset_id": "anns_d"}],
            })
        finally:
            store.close()

        manager = JobManager(self.url)
        self.addCleanup(manager.close)
        state = manager.state()
        self.assertFalse(state["schedule"]["enabled"])
        self.assertNotIn(CORPUS_CATEGORY, {plan["category"] for plan in state["category_schedules"]})
        self.assertFalse(state["data_audit"]["can_repair"])

    def test_cli_rejects_explicit_corpus_selection_before_creating_a_client(self):
        args = SimpleNamespace(database_url=self.url, command="ingest", mode="history", datasets=["anns_d"])
        stderr = StringIO()
        with patch.dict("os.environ", {"TUSHARE_TOKEN": "fixture-token"}), \
             patch("financedb.ingest.TushareClient") as client, redirect_stderr(stderr), self.assertRaises(SystemExit) as exc:
            database_command(args, argparse.ArgumentParser())
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("已停止离线采集：anns_d", stderr.getvalue())
        client.assert_not_called()
