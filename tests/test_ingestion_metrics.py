import json
import os
import unittest
from unittest.mock import patch

import httpx

from financedb.catalog import load_profiles
from financedb.ingest import IngestCancelled, RateLimiter, RequestError, TushareClient, run_ingestion
from financedb.storage import Store


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def wait(self, seconds, cancelled=None):
        self.now += seconds


class IngestionMetricsTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        for target, replacement in [("financedb.ingest.time.monotonic", self.clock.monotonic),
                                    ("financedb.ingest._wait", self.clock.wait)]:
            mocked = patch(target, replacement)
            mocked.start()
            self.addCleanup(mocked.stop)
        self.profiles = load_profiles()

    def test_default_rolling_minute_budget_is_independent_for_each_api(self):
        with patch.dict(os.environ, {}, clear=True):
            limiter = RateLimiter.from_environment()
        monthly = self.profiles["monthly"]
        hk_cashflow = self.profiles["hk_cashflow"]
        for _ in range(450):
            limiter.acquire(monthly)
        self.assertEqual(self.clock.now, 0)

        self.clock.now = 10
        for _ in range(450):
            limiter.acquire(hk_cashflow)
        self.assertEqual(self.clock.now, 10)

        limiter.acquire(monthly)
        self.assertEqual(self.clock.now, 60)
        limiter.acquire(hk_cashflow)
        self.assertEqual(self.clock.now, 70)

    def test_high_tier_default_honors_special_endpoint_limits(self):
        budgets = {"stk_factor_pro": 450, "fund_factor_pro": 450, "idx_factor_pro": 450,
                   "ths_member": 180, "stock_basic": 45, "idx_anns": 45, "top10_cb_holders": 27}
        for dataset_id, budget in budgets.items():
            with self.subTest(dataset_id=dataset_id):
                limiter = RateLimiter()
                before = self.clock.now
                for _ in range(budget):
                    limiter.acquire(self.profiles[dataset_id])
                self.assertEqual(self.clock.now, before)
                limiter.acquire(self.profiles[dataset_id])
                self.assertEqual(self.clock.now - before, 60)

    def test_business_minute_limit_pauses_before_retrying_same_request(self):
        requests = []

        def respond(request):
            requests.append((self.clock.now, json.loads(request.content)["params"]))
            if len(requests) == 1:
                return httpx.Response(200, json={
                    "code": 40203,
                    "msg": "您访问接口(top10_cb_holders)频率超限(30次/分钟)",
                })
            return httpx.Response(200, json={"code": 0, "data": {"fields": [], "items": []}})

        profile = self.profiles["top10_cb_holders"]
        params = {"ts_code": "110059.SH"}
        with TushareClient("fixture", attempts=2, transport=httpx.MockTransport(respond)) as client:
            self.assertEqual(client.query(profile, params), [])
            self.assertEqual(client.metrics["retries"], 1)
        self.assertEqual(requests, [(0, params), (60, params)])

    def test_minute_quota_error_holds_every_caller_then_keeps_headroom(self):
        limiter = RateLimiter()
        profile = self.profiles["ccass_hold"]
        for _ in range(450):
            limiter.acquire(profile)
        self.clock.now = 5
        limiter.defer_endpoint(profile, 500)
        # Another worker, or the failed request's own retry, waits out the minute.
        limiter.acquire(profile)
        self.assertEqual(self.clock.now, 65)
        for _ in range(449):
            limiter.acquire(profile)
        self.assertEqual(self.clock.now, 65)
        limiter.acquire(profile)
        self.assertEqual(self.clock.now, 125)

    def test_minute_quota_retry_reports_the_real_wait(self):
        events = []

        def respond(request):
            if not events:
                return httpx.Response(200, json={"code": 40203, "msg": "访问接口(ccass_hold)频率超限(500次/分钟)"})
            return httpx.Response(200, json={"code": 0, "data": {"fields": [], "items": []}})

        with (patch("financedb.ingest.ops_log.emit", side_effect=lambda *args, **fields: events.append(fields)),
              patch("financedb.ingest.random.uniform", return_value=0.2),
              TushareClient("fixture", transport=httpx.MockTransport(respond)) as client):
            self.assertEqual(client.query(self.profiles["ccass_hold"], {}), [])
            self.assertEqual(client.metrics["requests"], 2)
        self.assertIn("60.0 秒后第 2 次尝试", events[0]["message"])
        self.assertEqual(self.clock.now, 60)

    def test_exhausted_request_shares_lower_limit_without_deferring_unrelated_endpoints(self):
        limiter = RateLimiter()
        limited = httpx.MockTransport(lambda _: httpx.Response(200, json={
            "code": 40203, "msg": "访问频率超限(2 次 / 分钟)",
        }))
        healthy = httpx.MockTransport(lambda _: httpx.Response(
            200, json={"code": 0, "data": {"fields": [], "items": []}},
        ))
        profile = self.profiles["top10_cb_holders"]
        with TushareClient("fixture", attempts=1, limiter=limiter, transport=limited) as client:
            with self.assertRaisesRegex(RequestError, "40203"):
                client.query(profile, {})
        with TushareClient("fixture", limiter=limiter, transport=healthy) as peer:
            self.assertEqual(peer.query(self.profiles["cb_issue"], {}), [])
            self.assertEqual(self.clock.now, 0)
            for _ in range(2):
                self.assertEqual(peer.query(profile, {}), [])
                self.assertEqual(self.clock.now, 60)
            self.assertEqual(peer.query(profile, {}), [])
            self.assertEqual(self.clock.now, 120)

    def test_clients_and_dataset_aliases_share_the_same_api_budget(self):
        limiter = RateLimiter(2)
        history = {"id": "fixture_history", "api_name": "fixture", "fields": []}
        incremental = {"id": "fixture_incremental", "api_name": "fixture", "fields": []}
        sent = []

        def respond(request):
            sent.append((self.clock.now, json.loads(request.content)["params"]))
            return httpx.Response(200, json={"code": 0, "data": {"fields": [], "items": []}})

        transport = httpx.MockTransport(respond)
        with (TushareClient("fixture", limiter=limiter, transport=transport) as history_client,
              TushareClient("fixture", limiter=limiter, transport=transport) as incremental_client):
            history_client.query(history, {"trade_date": "20261124", "ts_code": "000001.SZ"})
            incremental_client.query(incremental, {"trade_date": "20261125", "ts_code": "000002.SZ"})
            incremental_client.query(incremental, {"trade_date": "20261126", "ts_code": "000003.SZ"})
        self.assertEqual([now for now, _ in sent], [0, 0, 60])

    def test_endpoint_daily_budget_does_not_delay_other_apis(self):
        limiter = RateLimiter()
        limited = self.profiles["idx_anns"]
        # 1000 a day at 45 a minute: 22 full minutes and 10 more in the 23rd.
        for minute in range(23):
            self.clock.now = minute * 60
            for _ in range(45 if minute < 22 else 10):
                limiter.acquire(limited)
            self.assertEqual(self.clock.now, minute * 60)

        limiter.acquire(self.profiles["daily"])
        self.assertEqual(self.clock.now, 22 * 60)
        limiter.acquire(limited)
        self.assertEqual(self.clock.now, 86400)

    def test_endpoint_environment_override_and_legacy_fallback(self):
        legacy = {"FINANCEDB_TUSHARE_REQUESTS_PER_MINUTE": "2", "FINANCEDB_TUSHARE_HISTORY_REQUESTS_PER_MINUTE": "1"}
        override = legacy | {"FINANCEDB_TUSHARE_ENDPOINT_REQUESTS_PER_MINUTE": "3"}
        for environment, limit in ((legacy, 2), (override, 3)):
            with self.subTest(environment=environment), patch.dict(os.environ, environment, clear=True):
                limiter = RateLimiter.from_environment()
                before = self.clock.now
                for _ in range(limit):
                    limiter.acquire(self.profiles["stk_factor_pro"])
                    limiter.acquire(self.profiles["fund_factor_pro"])
                self.assertEqual(self.clock.now, before)
                limiter.acquire(self.profiles["stk_factor_pro"])
                self.assertEqual(self.clock.now - before, 60)

    def test_invalid_environment_budget_fails_clearly(self):
        for name in ("FINANCEDB_TUSHARE_ENDPOINT_REQUESTS_PER_MINUTE", "FINANCEDB_TUSHARE_REQUESTS_PER_MINUTE"):
            for value in ("0", "-1", "not-an-integer"):
                with self.subTest(name=name, value=value), patch.dict(os.environ, {name: value}, clear=True):
                    with self.assertRaisesRegex(ValueError, name):
                        RateLimiter.from_environment()

    def test_cancellation_during_rate_wait_does_not_consume_another_request(self):
        limiter = RateLimiter(1)
        profile = self.profiles["anns_d"]
        limiter.acquire(profile)
        self.clock.now = 30
        with patch("financedb.ingest._wait", side_effect=IngestCancelled("stopped")):
            with self.assertRaises(IngestCancelled):
                limiter.acquire(profile)
        self.clock.now = 60
        limiter.acquire(profile)
        self.assertEqual(self.clock.now, 60)

    def test_request_retry_http_and_rate_wait_are_measured_separately(self):
        responses = [503, 200]

        def respond(request):
            self.clock.now += 0.25
            return httpx.Response(responses.pop(0), json={"code": 0, "data": {"fields": [], "items": []}})

        client = TushareClient("fixture", limiter=RateLimiter(1), transport=httpx.MockTransport(respond))
        self.addCleanup(client.close)
        with patch("financedb.ingest.random.uniform", return_value=0):
            self.assertEqual(client.query({"api_name": "fixture", "fields": []}, {}), [])
        self.assertEqual(client.metrics["requests"], 2)
        self.assertEqual(client.metrics["retries"], 1)
        self.assertEqual(client.metrics["http_seconds"], 0.5)
        self.assertEqual(client.metrics["retry_wait_seconds"], 1)
        self.assertEqual(client.metrics["rate_wait_seconds"], 58.75)

    def test_dataset_metrics_are_isolated_and_resume_sends_no_requests(self):
        store = Store("sqlite://")
        self.addCleanup(store.close)
        profiles = {key: self.profiles[key] for key in ["daily", "adj_factor"]}

        def respond(request):
            self.clock.now += 0.2
            payload = json.loads(request.content)
            fields = payload["fields"].split(",")
            row = {"ts_code": "000001.SZ", "trade_date": "20261124", "close": "10"}
            items = [[row.get(name) for name in fields]] if payload["api_name"] == "daily" else []
            return httpx.Response(200, json={"code": 0, "data": {"fields": fields, "items": items}})

        client = TushareClient("fixture", limiter=RateLimiter(), transport=httpx.MockTransport(respond))
        self.addCleanup(client.close)
        events = []
        options = dict(client=client, mode="history", start="2026-11-24", end="2026-11-24", progress=events.append)
        first = run_ingestion(store, profiles, profiles, **options)
        self.assertEqual(first["status"], "complete", first)
        daily, factors = first["datasets"]
        self.assertEqual(daily["metrics"]["requests"], 1)
        self.assertEqual(factors["metrics"]["requests"], 1)
        self.assertEqual(daily["metrics"]["empty_partitions"], 0)
        self.assertEqual(factors["metrics"]["empty_partitions"], 1)
        self.assertEqual(factors["metrics"]["response_rows"], 0)
        second = run_ingestion(store, profiles, profiles, **options)
        self.assertTrue(all(item["metrics"]["requests"] == 0 and item["skipped"] == 1 for item in second["datasets"]))
        self.assertEqual(client.metrics["requests"], 2)
        self.assertTrue(all("metrics" in item for item in events))
