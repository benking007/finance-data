import unittest
from datetime import date
from unittest.mock import patch

from financedb.catalog import load_profiles
from financedb.ingest import MissingSourceData, Partition, RequestError, _partition_id, run_ingestion, snapshot_scope_for
from financedb.storage import Store


TODAY = date(2026, 12, 3)
FIRST_BOARD = "885800.TI"
SECOND_BOARD = "885801.TI"


def member(board, code):
    return {"ts_code": board, "con_code": code}


def board_entry(board, count):
    return {"ts_code": board, "exchange": "A", "type": "N", "count": count}


class MembershipClient:
    def __init__(self):
        self.results = {FIRST_BOARD: [member(FIRST_BOARD, "600002.SH")],
                        SECOND_BOARD: [member(SECOND_BOARD, "600003.SH")]}
        self.counts = {FIRST_BOARD: 1, SECOND_BOARD: 1}
        self.directory_requests = 0
        self.membership_requests = []
        self.member_responses = {}

    def query(self, profile, params, *, cancelled=None):
        if profile["id"] == "ths_index":
            self.directory_requests += 1
            assert not params
            return [board_entry(board, self.counts.get(board)) for board in self.results]
        board = params["ts_code"]
        self.membership_requests.append(board)
        responses = self.member_responses.get(board)
        result = responses.pop(0) if responses else self.results[board]
        if isinstance(result, Exception):
            raise result
        return result


class THSMembershipIngestionTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        profiles = load_profiles()
        self.profiles = {name: profiles[name] for name in ("ths_member", "ths_index")}
        self.profile = self.profiles["ths_member"]
        self.client = MembershipClient()
        legacy = {key: value for key, value in self.profile.items() if key != "retention"}
        for board in (FIRST_BOARD, SECOND_BOARD):
            partition = Partition({"ts_code": board}, code=board)
            legacy_id = _partition_id(legacy, partition, f"snapshot:{TODAY.isoformat()}")
            self.store.commit_partition(legacy, legacy_id, partition.params, [member(board, "600001.SH") | {"in_date": None}])

    def run_membership(self, **options):
        options = {"mode": "incremental", "today": TODAY} | options
        result = run_ingestion(self.store, self.profiles, ["ths_member"], client=self.client, **options)
        return next(row for row in result["datasets"] if row["dataset_id"] == "ths_member")

    def stored_codes(self, board):
        return [item["con_code"] for item in self.store.query_rows(self.profile, code=board)["rows"]]

    def test_legacy_done_shards_are_replaced_and_only_failed_boards_retry(self):
        self.client.results[FIRST_BOARD] = MissingSourceData("指定数据不存在", stop_dataset=True)
        first = self.run_membership()
        self.assertEqual(first["status"], "partial", first)
        self.assertEqual(self.stored_codes(FIRST_BOARD), ["600001.SH"])
        self.assertEqual(self.stored_codes(SECOND_BOARD), ["600003.SH"])
        self.assertEqual(self.client.membership_requests, [FIRST_BOARD, SECOND_BOARD])

        self.client.results[FIRST_BOARD] = [member(FIRST_BOARD, "600002.SH")]
        result = self.run_membership()
        self.assertEqual((result["status"], result["completed"], result["skipped"]), ("complete", 1, 1), result)
        self.assertEqual(self.stored_codes(FIRST_BOARD), ["600002.SH"])
        self.assertEqual(self.client.membership_requests, [FIRST_BOARD, SECOND_BOARD, FIRST_BOARD])

    def test_empty_capped_misrouted_or_unstable_responses_preserve_the_board(self):
        self.profiles["ths_member"] = self.profile | {"row_limit": 2}
        self.client.counts[FIRST_BOARD] = 2
        cases = [([[]], "来源返回空的板块成分（板块名录标注 2 只成分）"),
                 ([[member(SECOND_BOARD, "600002.SH")]], "分片标的以外"),
                 ([[member(FIRST_BOARD, "600002.SH"), member(FIRST_BOARD, "600015.SH")]], "上限"),
                 ([[member(FIRST_BOARD, "600002.SH")], [member(FIRST_BOARD, "600004.SH")]],
                  "标注 2 只成分，实收 1 只，两次采集不一致")]
        for responses, message in cases:
            with self.subTest(message=message):
                self.client.member_responses[FIRST_BOARD] = list(responses)
                self.client.membership_requests.clear()
                report = self.run_membership()
                self.assertEqual(report["status"], "partial", report)
                self.assertIn(message, report["message"])
                self.assertEqual(self.stored_codes(FIRST_BOARD), ["600001.SH"])
                self.assertEqual(self.client.membership_requests.count(FIRST_BOARD), len(responses))

    def test_empty_board_is_rejected_without_refetch_unless_the_directory_lists_no_members(self):
        for count in (None, 3):
            with self.subTest(count=count):
                self.client.counts[FIRST_BOARD] = count
                self.client.results[FIRST_BOARD] = []
                self.client.membership_requests.clear()
                report = self.run_membership()
                self.assertEqual(report["status"], "partial", report)
                self.assertIn("来源返回空的板块成分", report["message"])
                self.assertEqual(self.client.membership_requests.count(FIRST_BOARD), 1)
                self.assertEqual(self.stored_codes(FIRST_BOARD), ["600001.SH"])

    def test_empty_board_listed_with_zero_members_is_cleared_after_two_empty_fetches(self):
        self.client.counts[FIRST_BOARD] = 0
        self.client.results[FIRST_BOARD] = []
        events = []
        with patch("financedb.ingest.ops_log.emit",
                   side_effect=lambda event, *args, **fields: events.append((event, args, fields))):
            report = self.run_membership()

        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.client.membership_requests, [FIRST_BOARD, FIRST_BOARD, SECOND_BOARD])
        self.assertEqual(self.stored_codes(FIRST_BOARD), [])
        self.assertEqual(self.stored_codes(SECOND_BOARD), ["600003.SH"])
        confirmed = [fields for event, args, fields in events if event == "data.membership_empty_confirmed"]
        self.assertEqual(len(confirmed), 1)
        self.assertEqual(confirmed[0]["detail"]["ts_code"], FIRST_BOARD)
        self.assertEqual(self.store.current_membership_observations("ths_member", [FIRST_BOARD]).keys(),
                         {FIRST_BOARD})

    def test_zero_member_board_keeps_its_list_when_the_refetch_is_not_empty(self):
        self.client.counts[FIRST_BOARD] = 0
        self.client.member_responses[FIRST_BOARD] = [[], [member(FIRST_BOARD, "600002.SH")]]
        report = self.run_membership()
        self.assertEqual(report["status"], "partial", report)
        self.assertIn("来源返回空的板块成分", report["message"])
        self.assertEqual(self.stored_codes(FIRST_BOARD), ["600001.SH"])

    def test_filtered_and_sample_runs_do_not_change_business_data_or_receipts(self):
        for options in ({"mode": "sample"}, {"codes": [FIRST_BOARD]}, {"mode": "history", "start": "2026-01-01"},
                        {"max_partitions": 1}):
            with self.subTest(options=options):
                report = self.run_membership(**options)
                self.assertEqual(report["rows"], 0)
                self.assertEqual(self.stored_codes(FIRST_BOARD), ["600001.SH"])
                self.assertEqual(len(self.store.list_partitions("ths_member")), 2)

    def test_manual_refresh_rechecks_the_directory_when_membership_changed(self):
        self.assertEqual(self.run_membership()["status"], "complete")
        self.client.counts[FIRST_BOARD] = 2
        self.client.results[FIRST_BOARD] = [member(FIRST_BOARD, "600005.SH"), member(FIRST_BOARD, "600006.SH")]

        result = self.run_membership(refresh_dataset="ths_member")
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(self.client.directory_requests, 2)
        self.assertEqual(self.stored_codes(FIRST_BOARD), ["600005.SH", "600006.SH"])

    def test_count_mismatch_is_accepted_when_two_consecutive_fetches_agree(self):
        codes = ["600002.SH", "600004.SH", "600006.SH"]
        rows = [member(FIRST_BOARD, code) for code in codes]
        self.client.member_responses[FIRST_BOARD] = [rows, list(reversed(rows))]
        events = []
        with patch("financedb.ingest.ops_log.emit",
                   side_effect=lambda event, *args, **fields: events.append((event, args, fields))):
            report = self.run_membership()

        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.client.directory_requests, 1)
        self.assertEqual(self.client.membership_requests, [FIRST_BOARD, FIRST_BOARD, SECOND_BOARD])
        self.assertEqual(self.stored_codes(FIRST_BOARD), codes)
        mismatches = [(args, fields) for event, args, fields in events if event == "data.membership_count_mismatch"]
        self.assertEqual(len(mismatches), 1)
        args, fields = mismatches[0]
        self.assertEqual(args, ("WARN",))
        self.assertEqual(fields["kind"], "data")
        self.assertEqual(fields["detail"], {"dataset_id": "ths_member", "ts_code": FIRST_BOARD,
                                            "expected_count": 1, "actual_count": 3})
        self.assertIn("标注 1 只成分，两次采集一致为 3 只", fields["message"])
        checkpoint = next(item for item in self.store.list_partitions("ths_member")
                          if item["params"] == {"ts_code": FIRST_BOARD} and item["status"] == "complete"
                          and "两次采集一致" in item["message"])
        self.assertIn("标注 1 只成分", checkpoint["message"])

    def test_matching_count_needs_no_refetch_and_no_warning(self):
        events = []
        with patch("financedb.ingest.ops_log.emit",
                   side_effect=lambda event, *args, **fields: events.append((event, args, fields))):
            report = self.run_membership()
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.client.membership_requests, [FIRST_BOARD, SECOND_BOARD])
        self.assertNotIn("data.membership_count_mismatch", [event for event, _, _ in events])

    def test_mismatch_with_nonrepeatable_duplicate_or_capped_list_retains_prior_list(self):
        first, second = member(FIRST_BOARD, "600002.SH"), member(FIRST_BOARD, "600004.SH")
        other = member(FIRST_BOARD, "600006.SH")
        self.profiles["ths_member"] = self.profile | {"row_limit": 4}
        cases = (
            ([first, first, second], [first, second]),
            ([first, second], [first, other]),
            ([first, second], [first, first]),
            ([first, second], [first, second, other, member(FIRST_BOARD, "600008.SH")]),
            ([first, second], [first, member(SECOND_BOARD, second["con_code"])]),
            ([first, second], RequestError("复核成分失败")),
        )
        for rows, confirmation in cases:
            with self.subTest(rows=rows, confirmation=confirmation):
                self.client.member_responses[FIRST_BOARD] = [rows, confirmation]
                report = self.run_membership()
                self.assertEqual(report["status"], "partial", report)
                self.assertEqual(self.stored_codes(FIRST_BOARD), ["600001.SH"])

    def test_resumed_initialization_uses_current_directory_and_observation_day(self):
        original_day = date(2026, 11, 26)
        report = self.run_membership(mode="history", today=original_day, recent_history=True, history_policy_today=TODAY)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.client.directory_requests, 1)
        partition = Partition({"ts_code": FIRST_BOARD}, code=FIRST_BOARD)
        current_id = _partition_id(self.profile, partition, snapshot_scope_for(self.profile, TODAY))
        self.assertTrue(self.store.partition_done("ths_member", current_id))
        self.assertEqual(self.stored_codes(FIRST_BOARD), ["600002.SH"])


if __name__ == "__main__":
    unittest.main()
