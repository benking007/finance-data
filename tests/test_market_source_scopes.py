from datetime import date
import json
import unittest

import httpx

from financedb.catalog import load_profiles
from financedb.ingest import IngestError, TushareClient, plan_partitions, run_ingestion
from financedb.storage import Store


TODAY = date(2026, 11, 30)


class MarketSourceScopeTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        profiles = load_profiles()
        stock = profiles["stock_basic"]
        self.profiles = {
            "stock_basic": stock | {"request": {"strategy": "snapshot", "require_nonempty": True}},
            "cyq_chips": profiles["cyq_chips"],
            "fut_index_daily": profiles["fut_index_daily"],
        }
        self.calls = []

    def client(self, error_message):
        listings = [
            {"ts_code": "600000.SH", "list_date": "20261010", "delist_date": "20261022"},
            {"ts_code": "900901.SH", "list_date": "20200101"},
            {"ts_code": "689009.SH", "list_date": "20200101"},
            {"ts_code": "200002.SZ", "list_date": "20200101"},
            {"ts_code": "301000.SZ", "list_date": "20261102"},
        ]

        def post(request):
            body = json.loads(request.content)
            dataset_id, params = body["api_name"], body["params"]
            self.calls.append((dataset_id, params))
            if dataset_id == "stock_basic":
                fields = body["fields"].split(",")
                return httpx.Response(200, json={
                    "code": 0, "data": {"fields": fields, "items": [
                        [listing.get(field) for field in fields] for listing in listings
                    ]},
                })
            return httpx.Response(200, json={"code": 50101, "msg": error_message})

        return TushareClient("fake-token", transport=httpx.MockTransport(post), workers=1)

    def run_chips(self, client, *, codes=None):
        return run_ingestion(self.store, self.profiles, ["stock_basic", "cyq_chips"], client=client,
                             mode="history", start="2026-10-01", end="2026-10-31", today=TODAY, codes=codes)

    def test_verified_a_share_no_data_is_empty_and_resume_skips_it(self):
        with self.client("指定数据不存在，请确认参数！") as client:
            result = self.run_chips(client)
            self.assertEqual(result["status"], "complete")
            self.assertEqual(self.calls, [
                ("stock_basic", {}),
                ("cyq_chips", {"ts_code": "600000.SH", "start_date": "20261010", "end_date": "20261022"}),
            ])
            self.assertEqual([row["status"] for row in self.store.list_partitions("cyq_chips")], ["empty"])
            self.calls.clear()
            repeated = self.run_chips(client)
            self.assertEqual(repeated["datasets"][-1]["skipped"], 1)
            self.assertEqual(self.calls, [])

    def test_unverified_explicit_code_does_not_turn_50101_into_empty(self):
        with self.client("指定数据不存在, 请确认参数。") as client:
            result = self.run_chips(client, codes=["600999.SH"])
        self.assertEqual(result["datasets"][-1]["status"], "failed")
        self.assertEqual([row["status"] for row in self.store.list_partitions("cyq_chips")], ["failed"])

    def test_missing_parameter_50101_is_not_mistaken_for_no_data(self):
        with self.client("必填参数, ts_code") as client:
            result = self.run_chips(client)
        chips = result["datasets"][-1]
        self.assertEqual(chips["status"], "failed")
        self.assertIn("必填参数", chips["message"])
        self.assertEqual([row["status"] for row in self.store.list_partitions("cyq_chips")], ["failed"])

    def test_nanhua_uses_the_full_documented_roster_and_requires_a_valid_code(self):
        profile = self.profiles["fut_index_daily"]
        options = {"mode": "history", "today": TODAY, "start": date(2026, 10, 1), "end": date(2026, 10, 31)}
        partitions = list(plan_partitions(self.store, profile, **options))
        self.assertEqual(len(partitions), 56)
        self.assertEqual({part.code for part in partitions}, set(profile["request"]["fixed_codes"]))
        self.assertTrue({"CU.NH", "NHCI.NH", "ER.NH", "RO.NH", "WS.NH"} <= {part.code for part in partitions})
        selected = list(plan_partitions(self.store, profile, **options, codes=["CU.NH"]))
        self.assertEqual([part.params for part in selected], [
            {"ts_code": "CU.NH", "start_date": "20261001", "end_date": "20261031"},
        ])
        with self.assertRaisesRegex(IngestError, "已配置的标的范围"):
            list(plan_partitions(self.store, profile, **options, codes=["CU.SH"]))
        with self.client("指定数据不存在, 请确认参数。") as client:
            result = run_ingestion(self.store, self.profiles, ["fut_index_daily"], client=client, codes=["ER.NH"], **options)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(self.calls, [
            ("fut_index_daily", {"ts_code": "ER.NH", "start_date": "20261001", "end_date": "20261031"}),
        ])
        self.assertEqual([row["status"] for row in self.store.list_partitions("fut_index_daily")], ["empty"])


if __name__ == "__main__":
    unittest.main()
