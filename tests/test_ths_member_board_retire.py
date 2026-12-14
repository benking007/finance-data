from datetime import date, timedelta
import unittest
from unittest.mock import patch

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import Store

from tests.test_ths_membership_ingestion import FIRST_BOARD, SECOND_BOARD, MembershipClient, member


START = date(2026, 12, 14)
RETIRE_DAYS = 3


class BoardRetireTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        profiles = load_profiles()
        source = profiles["ths_member"]
        self.profiles = {
            "ths_index": profiles["ths_index"],
            "ths_member": source | {"request": source["request"] | {"retire_empty_membership_days": RETIRE_DAYS}},
        }
        self.client = MembershipClient()
        self.client.counts[FIRST_BOARD] = 101
        self.events = []
        emit = patch("financedb.ingest.ops_log.emit",
                     side_effect=lambda event, *args, **fields: self.events.append((event, fields)))
        emit.start()
        self.addCleanup(emit.stop)
        self.assertEqual(self.run_day(0)["status"], "complete")
        self.client.results[FIRST_BOARD] = []

    def run_day(self, offset, **options):
        options = {"mode": "incremental", "today": START + timedelta(days=offset)} | options
        result = run_ingestion(self.store, self.profiles, ["ths_member"], client=self.client, **options)
        return next(row for row in result["datasets"] if row["dataset_id"] == "ths_member")

    def stored_codes(self, board):
        return [item["con_code"] for item in self.store.query_rows(self.profiles["ths_member"], code=board)["rows"]]

    def named(self, name):
        return [fields for event, fields in self.events if event == name]

    def observed(self, board):
        return self.store.current_membership_observations("ths_member", [board]).get(board)

    def test_board_empty_on_separate_days_is_retired_and_keeps_its_list(self):
        for offset in range(1, RETIRE_DAYS):
            report = self.run_day(offset)
            self.assertEqual(report["status"], "partial", report)
            self.assertIn("来源返回空的板块成分（板块名录标注 101 只成分）", report["message"])
            # The same-day retry does not count as another day.
            self.assertEqual(self.run_day(offset)["status"], "partial")
        self.assertEqual(self.named("data.board_retired"), [])
        before = self.observed(FIRST_BOARD)
        self.assertEqual(len(self.named("partition.failed")), 2 * (RETIRE_DAYS - 1))
        self.events.clear()

        report = self.run_day(RETIRE_DAYS)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual((report["failed"], report["metrics"]["retired_partitions"]), (0, 1))
        self.assertIn("1 个板块连续 3 天返回空成分，按停用处理", report["message"])
        self.assertEqual(self.stored_codes(FIRST_BOARD), ["600002.SH"])
        self.assertGreater(self.observed(FIRST_BOARD), before)
        self.assertEqual(self.store.dataset_stats("ths_member")["partition_statuses"]["retired"], 1)
        retired = self.named("data.board_retired")
        self.assertEqual(len(retired), 1)
        self.assertEqual(retired[0]["detail"] | {}, {
            "dataset_id": "ths_member", "ts_code": FIRST_BOARD, "expected_count": 101,
            "first_empty_day": "2026-12-15", "empty_days": 3, "retire_after_days": 3,
        })
        self.assertEqual(self.named("partition.failed"), [])
        self.assertEqual([fields["partition_params"] for fields in self.named("partition.retired")],
                         [{"ts_code": FIRST_BOARD}])

        requests = len(self.client.membership_requests)
        report = self.run_day(RETIRE_DAYS + 1)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.client.membership_requests[requests:].count(FIRST_BOARD), 1)
        self.assertEqual(len(self.named("data.board_retired")), 1)

    def test_a_list_restores_a_retired_board_and_restarts_the_count(self):
        for offset in range(1, RETIRE_DAYS + 1):
            self.run_day(offset)
        self.client.results[FIRST_BOARD] = [member(FIRST_BOARD, "600009.SH")]
        self.client.counts[FIRST_BOARD] = 1
        report = self.run_day(RETIRE_DAYS + 1)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.stored_codes(FIRST_BOARD), ["600009.SH"])
        restored = self.named("data.board_restored")
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0]["detail"]["retired_on"], "2026-12-17")
        self.assertEqual(self.store.membership_empty_streaks("ths_member"), {})

        self.client.results[FIRST_BOARD] = []
        self.assertEqual(self.run_day(RETIRE_DAYS + 2)["status"], "partial")

    def test_a_list_in_between_resets_the_streak(self):
        self.run_day(1)
        self.run_day(2)
        self.client.member_responses[FIRST_BOARD] = [[member(FIRST_BOARD, "600002.SH")]]
        self.client.counts[FIRST_BOARD] = 1
        self.assertEqual(self.run_day(3)["status"], "complete")
        self.client.counts[FIRST_BOARD] = 101
        for offset in (4, 5):
            self.assertEqual(self.run_day(offset)["status"], "partial")
        self.assertEqual(self.store.membership_empty_streaks("ths_member")[FIRST_BOARD]["days"], 2)
        self.assertEqual(self.run_day(6)["status"], "complete")

    def test_freshness_is_not_held_back_by_a_retired_board(self):
        for offset in range(1, RETIRE_DAYS + 1):
            self.run_day(offset)
        observations = self.store.current_membership_observations("ths_member", [FIRST_BOARD, SECOND_BOARD])
        self.assertEqual(observations.keys(), {FIRST_BOARD, SECOND_BOARD})
        self.assertEqual(observations[FIRST_BOARD][:10], observations[SECOND_BOARD][:10])

    def test_preview_and_filtered_runs_do_not_advance_the_streak(self):
        self.run_day(1)
        for options in ({"mode": "sample"}, {"mode": "history", "start": "2026-01-01"}):
            with self.subTest(options=options):
                for offset in range(2, RETIRE_DAYS + 3):
                    self.run_day(offset, **options)
                self.assertEqual(self.store.membership_empty_streaks("ths_member")[FIRST_BOARD]["days"], 1)

    def test_retirement_is_off_without_the_profile_setting(self):
        request = dict(self.profiles["ths_member"]["request"])
        request.pop("retire_empty_membership_days")
        self.profiles["ths_member"] = self.profiles["ths_member"] | {"request": request}
        for offset in range(1, RETIRE_DAYS + 3):
            self.assertEqual(self.run_day(offset)["status"], "partial")
        self.assertEqual(self.store.membership_empty_streaks("ths_member"), {})

    def test_zero_count_boards_are_still_cleared_at_once(self):
        self.client.counts[FIRST_BOARD] = 0
        self.assertEqual(self.run_day(1)["status"], "complete")
        self.assertEqual(self.stored_codes(FIRST_BOARD), [])
        self.assertEqual(self.named("data.board_retired"), [])
        self.assertEqual(self.store.membership_empty_streaks("ths_member"), {})


class BoardRetireProfileTest(unittest.TestCase):
    def test_ths_member_retires_after_seven_days(self):
        self.assertEqual(load_profiles()["ths_member"]["request"]["retire_empty_membership_days"], 7)


if __name__ == "__main__":
    unittest.main()
