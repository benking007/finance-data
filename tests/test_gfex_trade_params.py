import unittest

from financedb.catalog import load_profiles
from financedb.ingest import Partition, _partition_id, run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store, split_scope_message


DAY = "2026-11-27"
STAMP = "20261127"
TODAY = "2026-11-30"
FUTURE = "LC2701.GFE"
CALL = "LC2701-C-100000.GFE"
PUT = "LC2701-P-100000.GFE"


def trade_row(code, category="一般", **values):
    return {"fut_code": code, "trade_date": STAMP, "exchange": "GFE", "type": category, **values}


class ContractClient:
    def __init__(self, rows, *, first_page, verified_offset=False, ignore_limit=False):
        self.rows = rows
        self.first_page = first_page
        self.verified_offset = verified_offset
        self.ignore_limit = ignore_limit
        self.verified_range_offset = False
        self.calls = []
        self.rows_by_code = {}

    def query(self, profile, params, *, cancelled=None):
        self.calls.append(params.copy())
        if "ts_code" in params:
            code = params["ts_code"]
            return self.rows_by_code.get(code, [row for row in self.rows if row["fut_code"] == code])
        if self.verified_range_offset and "start_date" in params and "offset" in params:
            self.assert_range(params)
            offset = params["offset"]
            return list(reversed(self.rows))[offset:offset + params["limit"]]
        if self.verified_offset and "offset" in params:
            offset = params["offset"]
            size = self.first_page if self.ignore_limit else params["limit"]
            return self.rows[offset:offset + size]
        return self.rows[:self.first_page]

    @staticmethod
    def assert_range(params):
        if (params["start_date"], params["end_date"]) != (STAMP, STAMP) or "trade_date" in params:
            raise AssertionError(f"错误的同日范围参数 {params}")


class GfexTradeParamsTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.profiles = load_profiles()
        self.profile = self.profiles["fut_trade_param_gfe"]

    def seed_scope(self, *, with_options=True, extra_options=(), extra_futures=()):
        def snapshot(dataset, params, rows):
            profile = self.profiles[dataset]
            checkpoint = _partition_id(profile, Partition(params), f"snapshot:{TODAY}")
            self.store.commit_partition(profile, checkpoint, params, rows, status="complete" if rows else "empty")

        snapshot("fut_basic", {"exchange": "GFEX", "fut_type": "1"}, [
            {"ts_code": FUTURE, "list_date": "20260101", "delist_date": "20270115"},
            {"ts_code": "M2701.DCE"},
            *extra_futures,
        ])
        snapshot("fut_basic", {"exchange": "GFEX", "fut_type": "2"}, [])
        if with_options:
            snapshot("opt_basic", {"exchange": "GFEX"}, [
                {"ts_code": CALL, "list_date": STAMP, "delist_date": "20261231"},
                {"ts_code": PUT, "list_date": "20260101", "delist_date": STAMP},
                {"ts_code": "LC2610-C-100000.GFE", "list_date": "20260101", "delist_date": "20261031"},
                {"ts_code": "LC2801-C-110000.GFE", "list_date": "20270101"},
                {"ts_code": "M2701-C-2200.DCE", "list_date": "20260101", "delist_date": "20270115"},
                *extra_options,
            ])

    def collect(self, client):
        return run_ingestion(self.store, self.profiles | {"fut_trade_param_gfe": self.profile},
                             ["fut_trade_param_gfe"], client=client, mode="history", start=DAY, end=DAY,
                             today=TODAY)["datasets"][0]

    def test_large_first_page_keeps_documented_cap_and_uses_verified_pagination(self):
        self.assertEqual(self.profile["row_limit"], 3000)
        rows = [trade_row(f"LC2701-C-{100000 + index * 2000}.GFE") for index in range(5004)]
        client = ContractClient(rows, first_page=5000, verified_offset=True)
        self.assertEqual(self.collect(client)["status"], "complete")
        self.assertEqual(self.store.row_count("fut_trade_param_gfe"), len(rows))
        self.assertEqual(client.calls, [{"trade_date": STAMP}, {"trade_date": STAMP, "offset": 4998, "limit": 3000}])
        partition, = self.store.list_partitions("fut_trade_param_gfe")
        self.assertEqual(partition["message"], PAGINATION_VERIFIED_MESSAGE)

    def test_ignoring_requested_page_size_still_requires_a_page_below_documented_cap(self):
        rows = [trade_row(f"LC2701-C-{100000 + index * 2000}.GFE") for index in range(10004)]
        client = ContractClient(rows, first_page=5000, verified_offset=True, ignore_limit=True)
        self.assertEqual(self.collect(client)["status"], "complete")
        self.assertEqual(self.store.row_count("fut_trade_param_gfe"), len(rows))
        self.assertEqual([call.get("offset") for call in client.calls], [None, 4998, 9996])
        self.assertTrue(all(call.get("limit", 3000) == 3000 for call in client.calls))

    def test_resumes_partial_day_with_independently_verified_date_range_pagination(self):
        self.profile = self.profile | {"row_limit": 3}
        rows = [trade_row(CALL), trade_row(PUT), trade_row(FUTURE), trade_row("LC2709-C-154000.GFE")]
        client = ContractClient(rows, first_page=3)
        self.assertEqual(self.collect(client)["status"], "partial")
        old, = self.store.list_partitions("fut_trade_param_gfe")

        client.calls.clear()
        client.verified_range_offset = True
        self.assertEqual(self.collect(client)["status"], "complete")
        updated, = self.store.list_partitions("fut_trade_param_gfe")
        self.assertEqual(updated["partition_id"], old["partition_id"])
        self.assertEqual(updated["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assertEqual(self.store.row_count("fut_trade_param_gfe"), len(rows))
        self.assertFalse(any("ts_code" in call for call in client.calls))

    def test_known_options_outside_lifetime_expand_only_affected_roster(self):
        self.profile = self.profile | {"row_limit": 3}
        call, put = "LC2709-C-154000.GFE", "LC2709-P-154000.GFE"
        next_day = "20261130"
        inactive_future = "LC2802.GFE"
        self.seed_scope(extra_options=[{"ts_code": option, "list_date": next_day} for option in (call, put)],
                        extra_futures=[{"ts_code": inactive_future, "list_date": next_day}])
        hidden = "LC2801-C-110000.GFE"
        rows = [trade_row(call), trade_row(put), trade_row(CALL), trade_row(PUT), trade_row(FUTURE), trade_row(hidden)]
        client = ContractClient(rows, first_page=3)

        self.assertEqual(self.collect(client)["status"], "complete")
        queried = {params["ts_code"] for params in client.calls if "ts_code" in params}
        self.assertTrue({call, put, hidden}.issubset(queried))
        self.assertNotIn(inactive_future, queried)
        day, = [shard for shard in self.store.list_partitions("fut_trade_param_gfe") if "ts_code" not in shard["params"]]
        self.assertEqual(day["message"], split_scope_message(self.profile, day["params"]))
        self.assertEqual(self.store.row_count("fut_trade_param_gfe"), len(rows))

    def test_failed_pagination_uses_active_futures_and_options_and_verifies_sample_variants(self):
        self.profile = self.profile | {"row_limit": 3}
        self.seed_scope()
        rows = [trade_row(CALL, "一般", spec_buy="100"), trade_row(CALL, "套保", spec_buy="120"),
                trade_row(PUT), trade_row(FUTURE)]
        client = ContractClient(rows, first_page=3)
        client.rows_by_code[CALL] = [rows[0]]

        params = {"trade_date": STAMP}
        checkpoint = _partition_id(self.profile, Partition(params), "history")
        self.store.commit_partition(self.profile, checkpoint, params, [], status="complete")

        self.assertEqual(self.collect(client)["status"], "partial")
        self.assertEqual(self.store.row_count("fut_trade_param_gfe"), 4)
        self.assertEqual({call["ts_code"] for call in client.calls if "ts_code" in call}, {FUTURE, CALL, PUT})
        failed, = [shard for shard in self.store.list_partitions("fut_trade_param_gfe") if shard["status"] == "failed"]
        self.assertIn("子分片缺少上限响应中已出现的记录", failed["message"])

        client.rows_by_code.clear()
        client.calls.clear()
        self.assertEqual(self.collect(client)["status"], "complete")
        self.assertEqual(self.store.row_count("fut_trade_param_gfe"), 4)
        self.assertEqual([call["ts_code"] for call in client.calls if "ts_code" in call], [CALL])
        self.assertTrue(self.store.partition_done("fut_trade_param_gfe", checkpoint, row_limit=3,
                                                  split_scope=split_scope_message(self.profile, params)))
        client.calls.clear()
        self.assertEqual(self.collect(client)["skipped"], 1)
        self.assertEqual(client.calls, [])

    def test_missing_option_roster_keeps_capped_rows_without_certifying_coverage(self):
        self.profile = self.profile | {"row_limit": 3}
        self.seed_scope(with_options=False)
        rows = [trade_row(CALL), trade_row(PUT), trade_row(FUTURE)]
        client = ContractClient(rows, first_page=3)
        self.assertEqual(self.collect(client)["status"], "partial")
        self.assertEqual(self.store.row_count("fut_trade_param_gfe"), 3)
        self.assertFalse(any("ts_code" in call for call in client.calls))
        partition, = self.store.list_partitions("fut_trade_param_gfe")
        self.assertIn("opt_basic（GFEX）", partition["message"])

    def test_unlisted_option_is_saved_and_collected_but_market_stays_partial(self):
        self.profile = self.profile | {"row_limit": 3}
        self.seed_scope()
        outside = "PT2702-P-288.GFE"
        rows = [trade_row(CALL), trade_row(PUT), trade_row(outside), trade_row(FUTURE)]
        client = ContractClient(rows, first_page=3)
        self.assertEqual(self.collect(client)["status"], "partial")
        self.assertEqual(self.store.row_count("fut_trade_param_gfe"), 4)
        self.assertIn(outside, [call["ts_code"] for call in client.calls if "ts_code" in call])
        day, = [shard for shard in self.store.list_partitions("fut_trade_param_gfe") if "ts_code" not in shard["params"]]
        self.assertEqual(day["status"], "partial")
        self.assertIn("整日覆盖仍待核验", day["message"])


if __name__ == "__main__":
    unittest.main()
