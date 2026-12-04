import json
import unittest
from dataclasses import replace
from unittest.mock import patch

import httpx

from financedb.ingest import TushareClient
from financedb.realtime import REALTIME_DATASETS, fetch_realtime, initialize_realtime, read_realtime, update_realtime
from financedb.storage import Store


class HongKongRealtimeTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        initialize_realtime(self.store)
        self.requests = []

    def client(self, upstream):
        def respond(request):
            wire = json.loads(request.content)
            self.assertEqual(wire["api_name"], "rt_hk_k")
            selector = wire["params"]["ts_code"]
            self.requests.append(selector)
            rows = upstream(selector)
            if rows is None:
                return httpx.Response(200, json={"code": 50101,
                    "msg": "单次获取数量过多，请控制ts_codes数量在6000以下！"})
            fields = wire["fields"].split(",")
            items = [[code if field == "ts_code" else price for field in fields] for code, price in rows]
            return httpx.Response(200, json={"code": 0, "data": {"fields": fields, "items": items}})

        return TushareClient("fixture", transport=httpx.MockTransport(respond), attempts=1)

    def refresh(self, upstream):
        with self.client(upstream) as client:
            report, = update_realtime(self.store, client, scopes={"rt_hk_k": None})
        return report

    def test_prefix_partition_does_not_need_historical_directory(self):
        quotes = {"0*.HK": [("00700.HK", 400)], "8*.HK": [("80700.HK", 380)]}
        report = self.refresh(lambda selector: quotes.get(selector, []))
        self.assertEqual(self.requests, [f"{digit}*.HK" for digit in range(10)])
        self.assertEqual((report["status"], report["rows"]), ("complete", 2))
        rows = read_realtime(self.store, "rt_hk_k", ["00700.HK", "80700.HK"])
        self.assertEqual(rows["80700.HK"]["close"], 380)

    def test_size_rejection_refines_only_affected_prefix_and_keeps_other_rows(self):
        quotes = {"0*.HK": None, "00*.HK": [("00700.HK", 401)],
                  "01*.HK": [("01001.HK", 10)], "8*.HK": [("80700.HK", 385)]}
        report = self.refresh(lambda selector: quotes.get(selector, []))
        self.assertEqual(self.requests[:11], ["0*.HK", *(f"0{digit}*.HK" for digit in range(10))])
        self.assertEqual(len(self.requests), 20)
        self.assertEqual((report["status"], report["rows"], report["message"]), ("complete", 3, None))

    def test_truncated_parent_preserves_samples_and_terminal_rejection_is_partial(self):
        quotes = {"0*.HK": [("00700.HK", 400), ("01001.HK", 10)],
                  "00*.HK": [("00700.HK", 401)], "01*.HK": None, "8*.HK": [("80700.HK", 385)]}
        dataset = replace(REALTIME_DATASETS["rt_hk_k"], cap=2)
        with patch.dict(REALTIME_DATASETS, {"rt_hk_k": dataset}):
            report = self.refresh(lambda selector: quotes.get(selector, []))
        self.assertEqual((report["status"], report["rows"]), ("partial", 3))
        self.assertIn("01*.HK", report["message"])
        self.assertNotIn("010*.HK", self.requests)
        rows = read_realtime(self.store, "rt_hk_k", ["00700.HK", "01001.HK"])
        self.assertEqual(rows["00700.HK"]["close"], 401)
        self.assertEqual(rows["01001.HK"]["close"], 10)

    def test_public_direct_lookup_uses_exact_codes(self):
        with self.client(lambda code: [(code, 10), ("08999.HK", 20)]) as client:
            rows = fetch_realtime(client, "rt_hk_k", ["00700.HK", "80700.HK"])
        self.assertEqual(self.requests, ["00700.HK", "80700.HK"])
        self.assertEqual(set(rows), {"00700.HK", "80700.HK"})
