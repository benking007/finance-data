import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from financedb.business_tables import BusinessFieldError, business_tables
from financedb.catalog import load_profiles
from financedb.storage import Store


class MembershipStorageTest(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database_url = f"sqlite:///{Path(self.directory.name, 'membership.sqlite3')}"
        self.store = self.open_store()
        self.profile = load_profiles()["ths_member"]

    def open_store(self):
        store = Store(self.database_url)
        self.addCleanup(store.close)
        store.initialize()
        return store

    @staticmethod
    def row(board, member, in_date=None, name="样本"):
        return {"ts_code": board, "con_code": member, "con_name": name, "in_date": in_date}

    def commit(self, partition, board, rows, hour, **kwargs):
        return self.store.commit_partition(
            self.profile, partition, {"ts_code": board}, rows,
            current_membership_observed_at=f"2026-12-03T{hour:02d}:00:00.000000Z", **kwargs,
        )

    def members(self, board):
        return {row["con_code"]: row["con_name"] for row in self.store.query_rows(self.profile, code=board)["rows"]}

    def test_replaces_only_verified_board_and_updates_counts_and_dates(self):
        self.commit("original", "885800.TI", [
            self.row("885800.TI", "600001.SH", "20250101"),
            self.row("885800.TI", "600002.SH", "20251212"),
        ], 4)
        self.commit("other-board", "885801.TI", [
            self.row("885801.TI", "600001.SH", "20260201"),
        ], 4)
        changed = [self.row("885800.TI", "600002.SH", "20251212", name="新名称")]
        self.commit("replacement", "885800.TI", changed, 5)
        self.commit("same-rows", "885800.TI", changed, 6)

        self.assertEqual(self.members("885800.TI"), {"600002.SH": "新名称"})
        self.assertEqual(self.members("885801.TI"), {"600001.SH": "样本"})
        stats = next(item for item in self.store.list_stats() if item["dataset_id"] == "ths_member")
        self.assertEqual((stats["row_count"], stats["min_date"], stats["max_date"]), (2, "2025-12-12", "2026-02-01"))
        codes = [f"{index:06d}.TI" for index in range(251)] + ["885800.TI", "885801.TI"]
        self.assertEqual(self.store.current_membership_observations("ths_member", codes), {
            "885800.TI": "2026-12-03T06:00:00.000000Z",
            "885801.TI": "2026-12-03T04:00:00.000000Z",
        })

    def test_rejects_empty_partial_or_foreign_board_replacement(self):
        self.commit("original", "885800.TI", [self.row("885800.TI", "600001.SH")], 4)
        cases = (
            ("complete-without-rows", [], "complete"),
            ("empty-with-rows", [self.row("885800.TI", "600002.SH")], "empty"),
            ("partial", [self.row("885800.TI", "600002.SH")], "partial"),
            ("wrong-board", [self.row("885801.TI", "600002.SH")], "complete"),
            ("conflicting-member", [self.row("885800.TI", "600002.SH", name="A"),
                                    self.row("885800.TI", "600002.SH", name="B")], "complete"),
        )
        for partition, rows, status in cases:
            with self.subTest(partition=partition), self.assertRaises(BusinessFieldError):
                self.commit(partition, "885800.TI", rows, 5, status=status)
            self.assertFalse(self.store.partition_done("ths_member", partition))
        self.assertEqual(self.members("885800.TI"), {"600001.SH": "样本"})

    def test_confirmed_empty_board_clears_only_that_board_and_records_the_observation(self):
        self.commit("original", "885800.TI", [self.row("885800.TI", "600001.SH", "20250101"),
                                              self.row("885800.TI", "600002.SH", "20250102")], 4)
        self.commit("other-board", "885801.TI", [self.row("885801.TI", "600003.SH", "20260201")], 4)

        saved = self.commit("cleared", "885800.TI", [], 5, status="empty")

        self.assertEqual(saved["status"], "empty")
        self.assertTrue(self.store.partition_done("ths_member", "cleared"))
        self.assertEqual(self.members("885800.TI"), {})
        self.assertEqual(self.members("885801.TI"), {"600003.SH": "样本"})
        stats = self.store.dataset_stats("ths_member")
        self.assertEqual((stats["row_count"], stats["min_date"], stats["max_date"]), (1, "2026-02-01", "2026-02-01"))
        self.assertEqual(self.store.current_membership_observations("ths_member", ["885800.TI"]),
                         {"885800.TI": "2026-12-03T05:00:00.000000Z"})

    def test_existing_board_rows_without_summary_are_counted(self):
        rows = [self.row("885800.TI", "600001.SH", "20250101"),
                self.row("885801.TI", "600002.SH", "20250201")]
        with self.store.engine.begin() as conn:
            conn.execute(business_tables["ths_member"].insert(), rows)
        self.assertEqual(self.store.row_count("ths_member"), 0)

        self.commit("unchanged", "885800.TI", rows[:1], 4)
        stats = self.store.dataset_stats("ths_member")
        self.assertEqual((stats["row_count"], stats["min_date"], stats["max_date"]), (2, "2025-01-01", "2025-02-01"))

        self.commit("new-board", "885800.TI", [self.row("885800.TI", "600003.SH", "20251212")], 5)
        stats = self.store.dataset_stats("ths_member")
        self.assertEqual((stats["row_count"], stats["min_date"], stats["max_date"]), (2, "2025-02-01", "2025-12-12"))

    def test_older_request_cannot_replace_newer_membership_after_restarting(self):
        self.commit("newer", "885800.TI", [self.row("885800.TI", "600002.SH")], 6)
        self.store.close()
        self.store = self.open_store()

        stale = self.commit("older", "885800.TI", [self.row("885800.TI", "600001.SH")], 5)
        self.assertEqual((stale["row_count"], stale["updated_at"]), (0, "2026-12-03T06:00:00.000000Z"))
        self.assertEqual(self.members("885800.TI"), {"600002.SH": "样本"})

    def test_failed_checkpoint_rolls_back_membership_and_watermark(self):
        self.commit("original", "885800.TI", [self.row("885800.TI", "600001.SH")], 4)
        with patch.object(self.store, "_save_partition", side_effect=RuntimeError("fixture failure")):
            with self.assertRaisesRegex(RuntimeError, "fixture failure"):
                self.commit("failed", "885800.TI", [self.row("885800.TI", "600099.SH")], 6)
        self.assertEqual(self.members("885800.TI"), {"600001.SH": "样本"})
        self.commit("retry", "885800.TI", [self.row("885800.TI", "600002.SH")], 5)
        self.assertEqual(self.members("885800.TI"), {"600002.SH": "样本"})
