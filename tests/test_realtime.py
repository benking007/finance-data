import json
import unittest
from datetime import datetime
from unittest.mock import patch

import httpx
from sqlalchemy import inspect, select

from financedb.catalog import load_profiles
from financedb.ingest import SHANGHAI, RequestError, TushareClient
from financedb.realtime import (
    REALTIME_DATASETS, fetch_realtime, initialize_realtime, parse_realtime_codes, read_realtime,
    realtime_tables, update_realtime, write_realtime,
)
from financedb.storage import Store


class RealtimeTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()

    def test_latest_storage_uses_only_code_and_never_rolls_back_market_time(self):
        self.assertEqual(read_realtime(self.store, "rt_k", ["600000.SH"]), {})
        initialize_realtime(self.store)
        self.store.initialize()
        table = realtime_tables["rt_k"]
        common = dict.fromkeys(column.name for column in table.columns)
        common.pop("_snapshot_version")
        common["ts_code"] = "600000.SH"

        def save(close, source, collected):
            row = dict(common, close=close, source_time=f"2026-12-04T02:{source}:00.000000Z",
                       collected_at=f"2026-12-04T02:{collected}:00.000000Z")
            write_realtime(self.store, "rt_k", {row["ts_code"]: row})

        save(10, "00", "00")
        save(12, "02", "02")
        save(8, "01", "03")
        rows = read_realtime(self.store, "rt_k", ["600000.SH"])
        self.assertEqual(rows["600000.SH"]["close"], 12)
        self.assertNotIn("_snapshot_version", rows["600000.SH"])
        with self.store.engine.connect() as conn:
            self.assertEqual(len(conn.execute(select(table)).all()), 1)
            self.assertEqual(inspect(conn).get_pk_constraint(table.name)["constrained_columns"], ["ts_code"])
            self.assertNotIn("rt_min_daily", inspect(conn).get_table_names())

    def test_market_time_is_normalized_and_unrequested_symbols_are_discarded(self):
        def response(request):
            wire = json.loads(request.content)
            self.assertEqual(wire["params"], {"ts_code": "CU2601.SHF", "freq": "1MIN"})
            self.assertEqual(wire["api_name"], "rt_fut_min")
            self.assertEqual(wire["fields"], "")
            fields = ("code", "freq", "time", "open", "close", "high", "low", "vol", "amount", "oi")
            item = dict.fromkeys(fields, 7)
            item.update(code="CU2601.SHF", freq="1MIN", time="2026-12-03 21:01:00")
            extra = item | {"code": "CU2602.SHF"}
            future = item | {"time": "2099-12-03 21:01:00", "close": 99}
            return httpx.Response(200, json={"code": 0, "data": {"fields": fields, "items": [
                [row[field] for field in fields] for row in (item, extra, future)
            ]}})

        with TushareClient("fixture", transport=httpx.MockTransport(response)) as client:
            rows = fetch_realtime(client, "rt_fut_min", ["CU2601.SHF"])
        self.assertEqual(tuple(rows), ("CU2601.SHF",))
        self.assertEqual(rows["CU2601.SHF"]["source_time"], "2026-12-03T13:01:00.000000Z")
        self.assertEqual(rows["CU2601.SHF"]["oi"], 7)

    def test_futures_accepts_ts_code_only_for_valid_requested_contracts(self):
        def response(request):
            self.assertEqual(json.loads(request.content)["fields"], "")
            fields = ("ts_code", "freq", "time", "open", "close", "high", "low", "vol", "amount", "oi")
            row = ["cu2601.shf", "1min", "2026-12-03 21:01:00", 8, 9, 9, 8, 2, 17, 12]
            unrequested = ["CU2602.SHF", *row[1:]]
            wrong_frequency = [row[0], "5min", *row[2:4], 99, *row[5:]]
            return httpx.Response(200, json={"code": 0, "data": {"fields": fields, "items": [
                row, unrequested, wrong_frequency,
            ]}})

        with TushareClient("fixture", transport=httpx.MockTransport(response)) as client:
            rows = fetch_realtime(client, "rt_fut_min", ["CU2601.SHF"])
        self.assertEqual(tuple(rows), ("CU2601.SHF",))
        self.assertEqual(rows["CU2601.SHF"]["close"], 9)
        self.assertEqual(rows["CU2601.SHF"]["oi"], 12)

    def test_futures_validates_default_response_columns_and_code_agreement(self):
        fields = ("freq", "time", "open", "close", "high", "low", "vol", "amount", "oi")
        row = ["1MIN", "2026-12-03 21:01:00", 8, 9, 9, 8, 2, 17, 12]

        def fetch(names, values):
            def response(request):
                return httpx.Response(200, json={"code": 0, "data": {"fields": names, "items": [values]}})

            with TushareClient("fixture", transport=httpx.MockTransport(response)) as client:
                return fetch_realtime(client, "rt_fut_min", ["CU2601.SHF"])

        with self.assertRaisesRegex(RequestError, "缺少期货合约代码字段"):
            fetch(fields, row)
        with self.assertRaisesRegex(RequestError, "缺少已请求字段 oi"):
            fetch(("ts_code", *fields[:-1]), ["CU2601.SHF", *row[:-1]])
        self.assertEqual(fetch(("code", "ts_code", *fields), ["CU2601.SHF", "CU2602.SHF", *row]), {})

    def test_cycle_keeps_working_when_another_dataset_lacks_permission(self):
        initialize_realtime(self.store)
        stock_basic = load_profiles()["stock_basic"]
        self.store.commit_partition(stock_basic, "fixture", {}, [{
            "ts_code": "600000.SH", "list_status": "L", "list_date": "20001110",
        }])

        class Client:
            def query(self, profile, params, *, cancelled):
                dataset_id = profile["api_name"]
                if dataset_id == "rt_k":
                    raise RequestError("无权获取 A 股日线 RT", status="blocked")
                if dataset_id == "rt_hk_k" and params.get("ts_code") == "0*.HK":
                    return [{"ts_code": "00001.HK", "close": 40.5}]
                if dataset_id == "rt_min" and params.get("ts_code") == "600000.SH":
                    return [{"ts_code": "600000.SH", "time": "2026-12-04 10:09:00", "close": 24.8}]
                return []

        result = {item["id"]: item for item in update_realtime(self.store, Client())}
        self.assertEqual(set(result), set(REALTIME_DATASETS))
        self.assertEqual(result["rt_k"]["status"], "failed")
        self.assertEqual(result["rt_hk_k"]["status"], "complete")
        self.assertEqual(result["rt_min"]["status"], "partial")
        self.assertEqual(result["rt_etf_min"]["status"], "unavailable")
        self.assertIsNone(read_realtime(self.store, "rt_hk_k", ["00001.HK"])["00001.HK"]["source_time"])
        self.assertEqual(read_realtime(self.store, "rt_min", ["600000.SH"])["600000.SH"]["close"], 24.8)

    def test_automatic_futures_scope_queries_only_selected_exchanges(self):
        initialize_realtime(self.store)
        fut_basic = load_profiles()["fut_basic"]
        self.store.commit_partition(fut_basic, "contracts", {}, [
            {"ts_code": "CU2701.SHF", "list_date": "20260101", "delist_date": "20990101"},
            {"ts_code": "IF2701.CFX", "list_date": "20260101", "delist_date": "20990101"},
        ])
        calls = []

        class Client:
            def query(self, profile, params, *, cancelled):
                calls.append((profile["api_name"], params))
                return [{"code": "CU2701.SHF", "freq": "1MIN", "time": "2026-12-03 21:01:00", "close": 80.5}]

        results = update_realtime(self.store, Client(), scopes={"rt_fut_min": frozenset({"SHF"})})
        self.assertEqual(calls, [("rt_fut_min", {"ts_code": "CU2701.SHF", "freq": "1MIN"})])
        self.assertEqual([(item["id"], item["rows"]) for item in results], [("rt_fut_min", 1)])

    def test_automatic_requests_waiting_for_quota_stop_at_close(self):
        initialize_realtime(self.store)
        upstream = []

        def response(request):
            upstream.append(json.loads(request.content)["params"]["ts_code"])
            return httpx.Response(200, json={"code": 0, "data": {"fields": [], "items": []}})

        market_time = datetime.now(SHANGHAI)
        scopes = {"rt_k": None}
        with TushareClient("fixture", transport=httpx.MockTransport(response)) as client:
            with patch("financedb.realtime.active_cash_dataset", side_effect=[True, False]):
                result = update_realtime(self.store, client, scopes=scopes, market_time=market_time)
            self.assertEqual(result[0]["status"], "closed")
            self.assertEqual(upstream, [])
            update_realtime(self.store, client, scopes=scopes)
        self.assertEqual(tuple(upstream), REALTIME_DATASETS["rt_k"].selectors)

    def test_code_parsing_is_bounded_and_disallows_patterns(self):
        self.assertEqual(parse_realtime_codes(" cu2601.shf,600000.sh,600000.SH "),
                         ("CU2601.SHF", "600000.SH"))
        for value in ("", "6*.SH", "CN/000001", ",".join(map(str, range(21)))):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_realtime_codes(value)
