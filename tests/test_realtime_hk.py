import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from financedb.ingest import TushareClient
from financedb.ops import JobManager
from financedb.realtime import (REALTIME_DATASETS, _segment, fetch_realtime, initialize_realtime, read_realtime,
                                update_realtime)
from financedb.storage import Store

NO_QUERY = "参数不正确，无法拼凑出合格的查询条件"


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
            if isinstance(rows, str):
                return httpx.Response(200, json={"code": 50101, "msg": rows})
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

    def refresh_with_listing(self, upstream, listed):
        with patch.object(self.store, "instrument_values", return_value=listed):
            return self.refresh(upstream)

    def test_rejected_prefix_is_named_in_message_and_failed_segments(self):
        quotes = {"0*.HK": [("00700.HK", 400)], "3*.HK": NO_QUERY}
        report = self.refresh_with_listing(lambda selector: quotes.get(selector, []), ["00700.HK", "30001.HK"])
        self.assertEqual((report["status"], report["rows"]), ("partial", 1))
        self.assertTrue(report["message"].startswith("3*.HK · Tushare 业务状态 50101，"), report["message"])
        self.assertEqual(report["failed_segments"], [{"segment": "3*.HK", "error": f"Tushare 业务状态 50101，{NO_QUERY}"}])

    def test_no_query_prefix_without_any_known_code_is_an_empty_segment(self):
        quotes = {"0*.HK": None, "00*.HK": [("00700.HK", 400)], "05*.HK": NO_QUERY, "5*.HK": NO_QUERY}
        report = self.refresh_with_listing(lambda selector: quotes.get(selector, []), ["00700.HK", "01001.HK"])
        self.assertEqual((report["status"], report["rows"]), ("complete", 1))
        self.assertEqual(report["message"], "05*.HK、5*.HK 上游和 hk_basic 都没有代码，按空段处理")
        self.assertNotIn("failed_segments", report)

    def test_no_query_stays_partial_when_hk_basic_is_not_synced(self):
        quotes = {"0*.HK": [("00700.HK", 400)], "5*.HK": NO_QUERY}
        report = self.refresh_with_listing(lambda selector: quotes.get(selector, []), [])
        self.assertEqual(report["status"], "partial")
        self.assertIn("5*.HK · ", report["message"])

    def test_no_query_stays_partial_when_the_snapshot_had_codes_under_the_prefix(self):
        quotes = {"0*.HK": [("00700.HK", 400)], "5*.HK": [("51234.HK", 1)]}
        self.refresh_with_listing(lambda selector: quotes.get(selector, []), ["00700.HK"])
        quotes["5*.HK"] = NO_QUERY
        report = self.refresh_with_listing(lambda selector: quotes.get(selector, []), ["00700.HK"])
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["failed_segments"][0]["segment"], "5*.HK")
        self.assertEqual(read_realtime(self.store, "rt_hk_k", ["51234.HK"])["51234.HK"]["close"], 1)

    def test_other_50101_variants_are_never_treated_as_empty(self):
        quotes = {"0*.HK": [("00700.HK", 400)], "5*.HK": "必填参数, ts_code"}
        report = self.refresh_with_listing(lambda selector: quotes.get(selector, []), ["00700.HK"])
        self.assertEqual(report["status"], "partial")
        self.assertIn("5*.HK · ", report["message"])

    def test_code_batch_segment_reports_count_first_last_and_a_truncated_list(self):
        codes = [f"{number:05d}.HK" for number in range(1, 31)]
        label, segment = _segment({"ts_code": ",".join(codes)})
        self.assertEqual(label, "30 个代码 00001.HK…00030.HK")
        self.assertEqual((segment["count"], segment["first"], segment["last"]), (30, "00001.HK", "00030.HK"))
        self.assertEqual(segment["codes"], codes[:20])
        self.assertEqual(_segment({"ts_code": "00700.HK"}), ("00700.HK", {"segment": "00700.HK"}))
        self.assertEqual(_segment({})[0], "全部")

    def test_dataset_warning_event_carries_failed_segments(self):
        events = []
        manager = SimpleNamespace(ops_log=SimpleNamespace(emit=lambda event, level, **fields: events.append((event, fields))))
        segments = [{"segment": "3*.HK", "error": "Tushare 业务状态 50101，参数不正确"}]
        JobManager._log_realtime_cycle(manager, "cycle", "automatic", "partial", [
            {"id": "rt_hk_k", "title": "港股实时日线", "status": "partial", "rows": 1, "message": "3*.HK · …",
             "failed_segments": segments},
            {"id": "rt_k", "title": "A 股实时日线", "status": "failed", "rows": 0, "message": "x"},
        ], 10)
        partial, = (fields for event, fields in events if event == "realtime.dataset_partial")
        self.assertEqual(partial["detail"], {"failed_segments": segments})
        failed, = (fields for event, fields in events if event == "realtime.dataset_failed")
        self.assertIsNone(failed["detail"])

    def test_public_direct_lookup_uses_exact_codes(self):
        with self.client(lambda code: [(code, 10), ("08999.HK", 20)]) as client:
            rows = fetch_realtime(client, "rt_hk_k", ["00700.HK", "80700.HK"])
        self.assertEqual(self.requests, ["00700.HK", "80700.HK"])
        self.assertEqual(set(rows), {"00700.HK", "80700.HK"})
