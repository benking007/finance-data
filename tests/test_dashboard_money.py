"""Offline tests for month-scoped money supply repair and its run-local snapshot."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
from threading import Event
import unittest
from unittest.mock import Mock, patch

import httpx

from financedb.catalog import load_profiles
from financedb.dashboard_money import MoneySupplyClient
from financedb.dashboard_repair import Step, prepare_step
from financedb.ingest import IngestCancelled, IngestError, RequestError, TushareClient, run_ingestion
from financedb.storage import Store


MONTH = {"m": "202611"}
RANGE = {"start_m": "202611", "end_m": "202611"}
VALID = {"month": "202611", "m2_yoy": 0}


class DashboardMoneyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profiles = load_profiles()
        cls.profile = cls.profiles["cn_m"]
        cls.step = Step("cn_m", date(2026, 11, 1), date(2026, 11, 30))
        cls.scoped, _ = prepare_step(None, cls.profiles, cls.step, 1, lambda: False)
        cls.write = cls.scoped["cn_m"]

    def client(self, *results):
        inner = Mock(workers=2)
        inner.query.side_effect = results
        return MoneySupplyClient(inner, self.profile)

    def test_single_month_delegates_and_does_not_mutate_input_or_widen_other_calls(self):
        source = {**VALID, "m0": None, "m0_mom": "  ", "m1": "", "m1_mom": -1, "m2": 0}
        client = self.client([source], [], [])
        self.assertEqual(client.workers, 2)
        self.assertEqual(client.query(self.write, MONTH), [{**VALID, "m1_mom": -1, "m2": 0}])
        self.assertIn("m0", source)
        client.inner.query.assert_called_once_with(self.profile, MONTH, cancelled=None)
        self.assertNotIn("optional_response_fields", self.profile["request"])
        client.query(self.profiles["cn_cpi"], MONTH)
        client.inner.query.assert_called_with(self.profiles["cn_cpi"], MONTH, cancelled=None)
        client.query(self.write, {})
        client.inner.query.assert_called_with(self.profile, {}, cancelled=None)
        self.assertFalse(client.empty_months)

    def test_range_recovers_empty_or_invalid_primary_and_logs_no_values(self):
        for primary in ([], [{"month": "202611", "m2_yoy": None}]):
            with self.subTest(primary=primary), patch("financedb.dashboard_money.ops_log.emit") as log:
                target = {**VALID, "m2_yoy": -4.321, "m2": 98765}
                client = self.client(primary, [target])
                self.assertEqual(client.query(self.write, MONTH), [target])
                self.assertFalse(client.empty_months)
                self.assertEqual([call.args[1] for call in client.inner.query.call_args_list], [MONTH, RANGE])
                self.assertEqual([call.kwargs["detail"]["method"] for call in log.call_args_list], ["m", "start_m/end_m"])
                self.assertEqual(log.call_args.kwargs["dataset_id"], "cn_m")
                self.assertIn("2026-11", log.call_args.kwargs["message"])
                self.assertNotIn("98765", str(log.call_args_list))
                self.assertNotIn("-4.321", str(log.call_args_list))

    def test_only_three_confirmed_absences_count_and_later_success_clears_the_month(self):
        client = self.client([], [], [{"month": "202610", "m2_yoy": 5}], [], [], [VALID])
        self.assertEqual(client.query(self.write, MONTH), [])
        self.assertEqual(client.query(self.write, {"m": "202609"}), [])
        self.assertEqual(client.empty_months, {"2026-11", "2026-09"})
        self.assertEqual(client.query(self.write, MONTH), [VALID])
        self.assertEqual(client.empty_months, {"2026-09"})
        self.assertEqual(sum(call.args[1] == {} for call in client.inner.query.call_args_list), 1)

    def test_invalid_readings_never_mean_no_record(self):
        for index, value in enumerate((None, "", "   ", "bad", True, float("nan"), float("inf"))):
            with self.subTest(value=value):
                answers = [[], [], []]
                answers[index % 3] = [{"month": "202611", "m2_yoy": value}]
                client = self.client(*answers)
                with self.assertRaisesRegex(IngestError, "M2 同比无效"):
                    client.query(self.write, MONTH)
                self.assertFalse(client.empty_months)
                self.assertEqual(client.inner.query.call_count, 3)

    def test_wrong_month_duplicates_and_unverified_pages_are_not_usable_or_empty(self):
        other = {"month": "202610", "m2_yoy": 1}
        for answers in (([other],), ([], [VALID, other]), ([VALID, VALID],), ([], [], [other, other]),
                        ([], [], [VALID, {**VALID, "m2_yoy": 2}]), ([], [], [{"month": "202613"}]),
                        (None,), ([], [None]), ([], [], [{}]), ([], [], [VALID] * 5000)):
            with self.subTest(stage=len(answers)):
                client = self.client(*answers)
                with self.assertRaises(IngestError) as raised:
                    client.query(self.write, MONTH)
                if answers[-1] and len(answers[-1]) == 5000:
                    self.assertIn("行数上限", str(raised.exception))
                self.assertEqual(client.inner.query.call_count, len(answers))
                self.assertFalse(client.empty_months)

    def test_blocked_request_never_triggers_an_extra_selector(self):
        for stage in range(3):
            error = RequestError("request blocked", status="blocked", stop_dataset=True)
            client = self.client(*([[]] * stage), error)
            with self.assertRaises(RequestError) as raised:
                client.query(self.write, MONTH)
            self.assertIs(raised.exception, error)
            self.assertFalse(client.empty_months)
            self.assertEqual(client.inner.query.call_count, stage + 1)

    def test_snapshot_is_shared_between_workers_and_a_waiter_can_stop(self):
        started, release, second, cancel = Event(), Event(), Event(), Event()
        calls = []

        def respond(profile, params, *, cancelled):
            calls.append(dict(params))
            if not params:
                started.set()
                self.assertTrue(release.wait(5))
                return [VALID, {"month": "202610", "m2_yoy": -1}, {"month": "202609", "m2_yoy": 2}]
            if params.get("start_m") == "202610":
                second.set()
            return []

        client = self.client()
        client.inner.query.side_effect = respond
        with ThreadPoolExecutor(max_workers=3) as executor:
            owner = executor.submit(client.query, self.write, MONTH)
            try:
                self.assertTrue(started.wait(5))
                waiter = executor.submit(client.query, self.write, {"m": "202610"}, cancelled=cancel.is_set)
                self.assertTrue(second.wait(5))
                cancel.set()
                with self.assertRaises(IngestCancelled):
                    waiter.result(timeout=2)
                other = executor.submit(client.query, self.write, {"m": "202609"})
            finally:
                release.set()
            self.assertEqual(owner.result(timeout=2), [VALID])
            self.assertEqual(other.result(timeout=2), [{"month": "202609", "m2_yoy": 2}])
        self.assertEqual(calls.count({}), 1)
        self.assertFalse(client.empty_months)

    def test_snapshot_failure_is_shared_and_cancelled_fetch_does_not_claim_absence(self):
        error = RequestError("network", retryable=True)
        client = self.client([], [], error, [], [])
        for params in (MONTH, {"m": "202610"}):
            with self.assertRaises(RequestError):
                client.query(self.write, params)
        self.assertEqual(client.inner.query.call_count, 5)
        self.assertFalse(client.empty_months)
        stop = Event()
        client = self.client()
        client.inner.query.side_effect = lambda *args, **kwargs: stop.set() or []
        with self.assertRaises(IngestCancelled):
            client.query(self.write, MONTH, cancelled=stop.is_set)
        self.assertEqual(client.inner.query.call_count, 1)
        self.assertFalse(client.empty_months)

    def test_transport_still_requires_the_full_set_of_requested_columns(self):
        def respond(request):
            return httpx.Response(200, json={"code": 0, "data": {"fields": ["month", "m2_yoy"],
                                                                 "items": [["202611", 0]]}})

        with TushareClient("fixture", transport=httpx.MockTransport(respond)) as source:
            client = MoneySupplyClient(source, self.profile)
            with self.assertRaisesRegex(RequestError, "缺少已请求字段"):
                client.query(self.write, MONTH)
            self.assertEqual(source.metrics["requests"], 1)
            self.assertFalse(client.empty_months)

    def test_real_ingestion_keeps_rate_limits_retries_and_unrelated_values(self):
        store = Store("sqlite:///:memory:")
        self.addCleanup(store.close)
        store.initialize()
        store.apply_business_rows(self.profile, [{"month": "202610", "m2_yoy": 5}, {"month": "202611", "m0": 345}])
        calls = []
        fields = self.profile["fields"]

        def respond(request):
            body = json.loads(request.content)
            calls.append(body["params"])
            self.assertEqual(body["fields"].split(","), fields)
            if len(calls) == 1:
                return httpx.Response(503)
            rows = [] if body["params"] else [VALID, {"month": "202610", "m2_yoy": 99}]
            items = [[row.get(field) for field in fields] for row in rows]
            return httpx.Response(200, json={"code": 0, "data": {"fields": fields, "items": items}})

        limiter = Mock()
        with TushareClient("fixture", limiter=limiter, transport=httpx.MockTransport(respond), retry_backoff=0,
                           workers=1) as source:
            client = MoneySupplyClient(source, self.profile)
            result = run_ingestion(store, self.scoped, ["cn_m"], client=client, mode="history",
                                   start=self.step.start, end=self.step.end, today=date(2026, 12, 15))
            self.assertEqual(result["status"], "complete", result)
            self.assertEqual(calls, [MONTH, MONTH, RANGE, {}])
            self.assertEqual(client.metrics["retries"], 1)
            self.assertEqual(limiter.acquire.call_count, 4)
        rows = list(store.scan_rows("cn_m", ["month", "m0", "m2_yoy"]))
        self.assertEqual([(row["month"], float(row["m2_yoy"])) for row in rows], [("202610", 5), ("202611", 0)])
        self.assertIsNone(rows[0]["m0"])
        self.assertEqual(float(rows[1]["m0"]), 345)
