"""Offline TdxAiData contract tests. No SDK, account or production network required."""

from contextlib import closing
from datetime import datetime, timedelta
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import httpx

from financedb import realtime_sector_tdx as tdx
from financedb.ingest import SHANGHAI
from financedb.realtime import initialize_realtime, parse_realtime_codes, read_realtime
from financedb.realtime_query import RealtimeQuery
from financedb.realtime_sector_flow import snapshot_is_fresh, update_sector_flow
from financedb.storage import Store
from financedb.targets import WORKBENCH_JOB
from tests.test_realtime_sector_flow import OBSERVED, STAMP, board, clist


CODES = ("880355.TDX", "880423.TDX")
CONFIG = {tdx.CODES_ENV: ",".join(CODES), tdx.ENABLED_ENV: "1"}


def sample():
    return [
        {"880355.SH": {"Name": "日用化工", "DelayMin": "0"}, "880423.SH": {"Name": "酒店餐饮", "DelayMin": "0"}},
        {"880355.SH": {"RefreshTime": "105930", "Now": "102.5", "LastClose": "100"},
         "880423.SH": {"RefreshTime": "105921", "Now": "39.5", "LastClose": "40"}},
        {"880355.SH": {"HqDate": "20261208", "Zjl_HB": "-8.23", "Zjl": "432.1"},
         "880423.SH": {"HqDate": "20261208", "Zjl_HB": "0"}},
    ]


class SourceTest(unittest.TestCase):
    def test_roster_must_be_explicit_unique_board_codes(self):
        with patch.dict(os.environ, {tdx.CODES_ENV: "", tdx.ENABLED_ENV: ""}):
            self.assertEqual(tdx.configured_codes(), ())
            self.assertFalse(tdx.fallback_enabled())
            for codes in ("880355.TDX,", "880355.TDX,880355.tdx", "BK1234.DC", "000001.TDX", "881001.SH"):
                with self.subTest(codes=codes), patch.dict(os.environ, {tdx.CODES_ENV: codes}):
                    with self.assertRaises(ValueError):
                        tdx.configured_codes()
        with patch.dict(os.environ, {tdx.CODES_ENV: " 880355.tdx, 880423.TDX "}):
            self.assertEqual(tdx.configured_codes(), CODES)

    def test_sdk_calls_and_native_process_failure_are_bounded(self):
        sdk = Mock()
        tdx._sdk_batch(sdk, CODES)
        sdk.get_more_info_batch.assert_called_once_with(
            stock_list=["880355.SH", "880423.SH"], field_list=["HqDate", "Zjl_HB"])
        for result in (subprocess.CompletedProcess([], 0, b"secret"),
                       subprocess.CompletedProcess([], 2, b"secret"),
                       subprocess.CompletedProcess([], 1, b"secret"),
                       subprocess.TimeoutExpired("secret", 1), OSError("secret")):
            with self.subTest(result=type(result)), patch.dict(os.environ, CONFIG | {"TUSHARE_TOKEN": "secret"}):
                with patch.object(tdx.subprocess, "run") as run:
                    if isinstance(result, Exception):
                        run.side_effect = result
                    else:
                        run.return_value = result
                    with self.assertRaises(ValueError) as error:
                        tdx.fetch_rows(OBSERVED)
                    self.assertNotIn("secret", str(error.exception))
                    self.assertNotIn("TUSHARE_TOKEN", run.call_args.kwargs["env"])
                    self.assertEqual(run.call_args.kwargs["timeout"], tdx.SDK_TIMEOUT)
                    self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)

    def test_no_trading_across_lunch_or_calendar_closure(self):
        def local(hour, minute):
            return datetime(2026, 12, 8, hour, minute, tzinfo=SHANGHAI)

        lunch, noon, close = local(11, 30), local(12, 45), local(15, 0)
        self.assertTrue(snapshot_is_fresh(lunch, lunch, noon, {}))
        self.assertTrue(snapshot_is_fresh(close, close, local(18, 5), {}))
        self.assertFalse(snapshot_is_fresh(lunch, noon, noon, {}))
        self.assertFalse(snapshot_is_fresh(lunch, lunch, local(13, 1), {}))
        self.assertFalse(snapshot_is_fresh(local(14, 55), close, close, {}))
        self.assertFalse(snapshot_is_fresh(close, close, close, {"2026-12-08": False}))
        self.assertFalse(snapshot_is_fresh(close, close, close + timedelta(days=1), {}))


class FallbackTest(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.store = self.enterContext(closing(Store(f"sqlite:///{Path(temporary) / 'fallback.sqlite'}")))
        initialize_realtime(self.store)
        self.enterContext(patch.dict(os.environ, CONFIG))
        self.fetch = self.enterContext(patch.object(tdx, "_fetch_batch", return_value=sample()))

    def collect(self, primary=None):
        response = httpx.Response(502) if primary is None else httpx.Response(200, json=primary)
        return update_sector_flow(self.store, transport=httpx.MockTransport(lambda _: response), now=OBSERVED)

    def test_network_failure_publishes_whole_tdx_group_then_primary_recovers(self):
        result = self.collect()
        self.assertEqual((result["status"], result["rows"]), ("complete", 2))
        self.assertIn("通达信", result["message"])
        self.fetch.assert_called_once_with(CODES)
        codes = parse_realtime_codes(",".join(CODES))
        response = RealtimeQuery(self.store, None, None).quotes("rt_sector_flow", codes)
        self.assertEqual(response["status"], "complete")
        first, second = response["rows"]
        self.assertEqual((first["ts_code"], first["name"], first["pct_change"]), (CODES[0], "日用化工", 2.5))
        self.assertEqual((first["net_amount"], first["net_amount_rate"], first["flow_rank"]), (-82300, None, 2))
        self.assertEqual((second["net_amount"], second["flow_rank"], second["pct_change"]), (0, 1, -1.25))
        self.assertEqual(first["source_time"], "2026-12-08T02:59:30.000000Z")
        self.assertEqual(first["collected_at"], second["collected_at"])
        self.fetch.reset_mock()
        result = self.collect(clist([board("BK0428", "电力", 99)]))
        self.fetch.assert_not_called()
        self.assertEqual((result["status"], result["rows"], result["message"]), ("complete", 1, None))

    def test_no_sdk_without_explicit_flag_and_roster(self):
        for key in (tdx.CODES_ENV, tdx.ENABLED_ENV):
            with self.subTest(key=key), patch.dict(os.environ, {key: ""}):
                self.assertEqual(self.collect()["status"], "failed")
                self.fetch.assert_not_called()

    def test_short_or_stale_primary_is_not_stitched_into_fallback(self):
        item = board("BK0428", "电力", 123)
        for primary in (clist([item, board("BK1036", "半导体", "-")]),
                        clist([item, board("BK1036", "半导体", 66) | {"f124": STAMP - 86400}]),
                        clist([item | {"f124": None}])):
            with self.subTest(primary=primary):
                result = self.collect(primary)
                self.assertEqual((result["status"], result["rows"]), ("complete", 2))
                self.assertFalse(read_realtime(self.store, "rt_sector_flow", ["BK0428.DC", "BK1036.DC"]))

    def test_invalid_alternate_group_never_overwrites_last_good_snapshot(self):
        self.collect()
        previous = read_realtime(self.store, "rt_sector_flow", CODES)
        for part, key, value in (
            (0, "Name", ""), (0, "DelayMin", 5), (0, "DelayMin", None), (1, "Now", "-"), (1, "LastClose", 0),
            (1, "RefreshTime", None), (1, "RefreshTime", "105500"), (1, "RefreshTime", "110100"),
            (2, "Zjl_HB", "-"), (2, "Zjl_HB", "NaN"), (2, "Zjl_HB", None),
            (2, "HqDate", "20261207"), (2, "HqDate", "20261299"), (2, None, None),
        ):
            with self.subTest(part=part, key=key, value=value):
                data = sample()
                data[2]["880423.SH"]["Zjl_HB"] = "123.5"
                if key:
                    data[part]["880355.SH"][key] = value
                else:
                    del data[part]["880355.SH"]
                self.fetch.return_value = data
                result = self.collect(clist([board("BK0428", "电力", 30) | {"f124": STAMP - 86400}]))
                self.assertEqual((result["status"], result["rows"]), ("failed", 0))
                self.assertEqual(read_realtime(self.store, "rt_sector_flow", CODES), previous)

    def test_one_regressing_quote_rejects_entire_batch(self):
        self.collect()
        previous = read_realtime(self.store, "rt_sector_flow", CODES)
        data = sample()
        data[1]["880355.SH"]["RefreshTime"] = "105925"
        data[1]["880423.SH"]["RefreshTime"] = "105935"
        data[2]["880423.SH"]["Zjl_HB"] = "423"
        self.fetch.return_value = data
        result = self.collect()
        self.assertEqual(result["status"], "failed")
        self.assertIn("时间回退", result["message"])
        self.assertEqual(read_realtime(self.store, "rt_sector_flow", CODES), previous)


class ObservationTest(unittest.TestCase):
    def setUp(self):
        self.store = self.enterContext(closing(Store("sqlite://")))
        initialize_realtime(self.store)
        self.enterContext(patch.dict(os.environ, CONFIG | {tdx.ENABLED_ENV: "check", "FINANCEDB_SECTOR_FLOW_REALTIME": "1"}))
        self.fetch = self.enterContext(patch.object(tdx, "_fetch_batch", return_value=sample()))
        self.emit = self.enterContext(patch("financedb.ops_log.emit"))
        self.addCleanup(WORKBENCH_JOB.reset, WORKBENCH_JOB.set(True))

    def collect(self, *, store=None, now=OBSERVED, failed=False):
        self.emit.reset_mock()
        response = httpx.Response(502) if failed else httpx.Response(200, json=clist(
            [board("BK0428", "电力", 25) | {"f124": int(now.timestamp())}]))
        return update_sector_flow(store or self.store, transport=httpx.MockTransport(lambda _: response), now=now)

    def details(self):
        event, = (call.kwargs for call in self.emit.call_args_list if call.args[0] == "realtime.tdx_check")
        self.assertEqual(event["dataset_id"], "rt_sector_flow")
        return event["detail"]

    def test_check_is_observational_even_if_primary_fails(self):
        self.assertFalse(tdx.fallback_enabled())
        report = self.collect()
        self.assertEqual((report["status"], report["rows"], report["message"]), ("complete", 1, None))
        self.fetch.assert_called_once_with(CODES)
        self.assertEqual(self.details(), {"expected": 2, "valid": 2, "quote_start": "2026-12-08T10:59:21+08:00",
                                          "quote_end": "2026-12-08T10:59:30+08:00", "net_changed": None,
                                          "comparable": 0, "primary_status": "complete", "primary_rows": 1})
        self.fetch.return_value[2]["880355.SH"]["Zjl_HB"] = "9860.78"
        report = self.collect(failed=True)
        self.assertEqual((report["status"], report["rows"], report["message"]), ("failed", 0, "东方财富 HTTP 502"))
        detail = self.details()
        self.assertEqual((detail["net_changed"], detail["comparable"], detail["primary_status"]), (1, 2, "failed"))
        self.assertNotIn("9860", str(self.emit.call_args_list))
        self.assertNotIn("日用化工", str(self.emit.call_args_list))
        self.assertFalse(read_realtime(self.store, "rt_sector_flow", CODES))
        self.assertTrue(read_realtime(self.store, "rt_sector_flow", ["BK0428.DC"]))

    def test_invalid_or_late_board_and_sdk_outage_do_not_change_report(self):
        expected = self.collect()
        data = self.fetch.return_value
        del data[2]["880355.SH"]["Zjl_HB"]
        self.assertEqual(self.collect(), expected)
        self.assertEqual(self.details()["valid"], 1)
        data[1]["880423.SH"]["RefreshTime"] = "104000"
        self.assertEqual(self.collect(), expected)
        self.assertEqual(self.details()["valid"], 0)
        self.fetch.side_effect = RuntimeError("sensitive-sdk-key")
        self.assertEqual(self.collect(), expected)
        self.assertEqual(self.details()["valid"], 0)
        self.assertNotIn("sensitive-sdk-key", str(self.emit.call_args_list))

    def test_checks_are_gated_and_reset_baseline_on_day_store_or_roster_change(self):
        for env in ({"FINANCEDB_SECTOR_FLOW_REALTIME": ""}, {tdx.ENABLED_ENV: ""}, {tdx.ENABLED_ENV: "invalid"}):
            with patch.dict(os.environ, env):
                self.collect()
        self.collect(now=OBSERVED + timedelta(hours=5))
        token = WORKBENCH_JOB.set(False)
        try:
            self.collect()
        finally:
            WORKBENCH_JOB.reset(token)
        self.fetch.assert_not_called()
        self.collect()
        self.collect()
        self.assertEqual(self.details()["net_changed"], 0)
        with closing(Store("sqlite://")) as other:
            initialize_realtime(other)
            self.collect(store=other)
            self.assertIsNone(self.details()["net_changed"])
        self.collect()
        self.assertIsNone(self.details()["net_changed"])
        with patch.dict(os.environ, {tdx.CODES_ENV: ",".join(reversed(CODES))}):
            self.collect()
            self.assertIsNone(self.details()["net_changed"])
            for flow in self.fetch.return_value[2].values():
                flow["HqDate"] = "20261209"
            self.collect(now=OBSERVED + timedelta(days=1))
            self.assertEqual(self.details()["valid"], 2)
            self.assertIsNone(self.details()["net_changed"])


if __name__ == "__main__":
    unittest.main()
