from datetime import datetime, timedelta
from email.utils import format_datetime
import unittest
from unittest.mock import Mock, patch

import httpx

from financedb.ingest import SHANGHAI
from financedb.realtime_flow_poll import FlowPoll
from financedb.realtime_market_flow import update_market_flow
from financedb.realtime_sector_flow import update_sector_flow


MARKET = "rt_market_flow"
SECTOR = "rt_sector_flow"


def success(key):
    return {"id": key, "status": "complete", "rows": 1}


class FlowPollTest(unittest.TestCase):
    def setUp(self):
        self.store = Mock()
        self.poll = FlowPoll()
        self.market = Mock(return_value=success(MARKET))
        self.sector = Mock(return_value=success(SECTOR))
        self.now = datetime(2026, 12, 18, 9, 30, tzinfo=SHANGHAI)
        self.log = self.enterContext(patch("financedb.realtime_flow_poll.ops_log.emit"))

    def collect(self, manual=False):
        with patch("financedb.realtime_flow_poll.datetime") as clock:
            clock.now.side_effect = lambda _: self.now
            return self.poll.collect(self.store, [(MARKET, self.market), (SECTOR, self.sector)], lambda: False, manual)

    def test_attempt_log_distinguishes_source_and_collection_times(self):
        fields = {"source_start": "2026-12-18T01:29:00Z", "source_end": "2026-12-18T01:29:30Z",
                  "collected_at": "2026-12-18T01:30:00Z"}
        self.sector.return_value = dict(success(SECTOR), **fields)
        self.collect()
        event = self.log.call_args
        self.assertEqual(event.args[0], "realtime.flow_attempt")
        self.assertEqual(event.kwargs["dataset_id"], SECTOR)
        self.assertEqual({k: event.kwargs["detail"][k] for k in fields}, fields)

    def test_slow_first_source_does_not_shorten_the_second_sources_interval(self):
        def slow_market(store):
            self.now += timedelta(seconds=5)
            return success(MARKET)

        start = self.now
        self.market.side_effect = slow_market
        self.collect()
        self.market.side_effect = None
        self.now = start + timedelta(seconds=180)
        self.assertEqual(self.collect(), [success(MARKET)])
        self.assertEqual(self.poll.remaining(self.now), 5)
        self.assertEqual(self.collect(manual=True)[1]["status"], "quota_wait")
        self.now += timedelta(seconds=5)
        self.assertEqual(self.collect(), [success(SECTOR)])
        self.assertEqual(self.sector.call_count, 2)

    def test_second_source_becoming_due_while_first_returns_a_stale_close_is_not_skipped(self):
        def stale_market(store):
            self.now += timedelta(seconds=2)
            return {"id": MARKET, "status": "failed", "rows": 0, "message": "行情时间已过期"}

        self.now = self.now.replace(hour=14, minute=59, second=59)
        self.poll.due[SECTOR] = self.now + timedelta(seconds=1)
        self.market.side_effect = stale_market
        self.sector.return_value = {"id": SECTOR, "status": "failed", "rows": 0, "http_status": 502}
        self.poll.failures[SECTOR] = 3
        self.assertEqual([r["id"] for r in self.collect()], [MARKET, SECTOR])
        self.assertEqual(self.poll.due[SECTOR], self.now.replace(minute=3))
        self.now = self.poll.due[SECTOR]
        self.market.side_effect = None
        self.collect()
        # No more three-minute slots fit before the collector stops at 15:06.
        self.assertEqual(self.poll.due[SECTOR], self.now + timedelta(minutes=30))

    def test_failure_crossing_a_close_leaves_one_retry_unless_upstream_requests_wait(self):
        def delayed_error(store):
            self.now += timedelta(seconds=2)
            return {"id": MARKET, "status": "failed", "rows": 0, **failure}

        self.market.side_effect = delayed_error
        for hour, minute in ((11, 29), (14, 59)):
            for failure, delay in (({"http_status": 502}, 180), ({"network_error": True}, 180),
                                   ({"http_status": 429}, 1800), ({"http_status": 503,
                                                                    "retry_after_seconds": 2100}, 2100)):
                with self.subTest(hour=hour, failure=failure):
                    self.poll = FlowPoll()
                    self.poll.failures[MARKET] = 3
                    self.now = self.now.replace(hour=hour, minute=minute, second=59)
                    self.collect()
                    self.assertEqual(self.poll.due[MARKET], self.now + timedelta(seconds=delay))

    def test_gateway_errors_back_off_independently_then_recover(self):
        self.sector.side_effect = lambda store: update_sector_flow(
            store, transport=httpx.MockTransport(lambda _: httpx.Response(502, text="private-body")))
        for attempt, delay in enumerate((300, 600, 1200, 1800, 1800), 1):
            with self.subTest(attempt=attempt):
                self.collect()
                self.assertEqual(self.poll.due[SECTOR], self.now + timedelta(seconds=delay))
                event = self.log.call_args
                self.assertEqual(event.args[0], "realtime.flow_attempt")
                self.assertEqual(event.kwargs["detail"]["delay_seconds"], delay)
                self.assertEqual(event.kwargs["detail"]["consecutive_transport_failures"], attempt)
                self.assertEqual(event.kwargs["http_status"], 502)
                self.assertNotIn("private-body", str(self.log.call_args_list))
                self.assertNotIn("ut=", str(self.log.call_args_list))
                self.now += timedelta(seconds=180)
                self.assertEqual(self.collect(), [success(MARKET)])
                self.assertEqual(self.sector.call_count, attempt)
                self.now = self.poll.due[SECTOR]
        self.sector.side_effect = None
        self.collect()
        self.assertEqual(self.poll.failures[SECTOR], 0)
        self.assertEqual(self.poll.due[SECTOR], self.now + timedelta(seconds=180))
        self.store.write_operation.assert_any_call("flow_attempt:" + SECTOR, None)

    def test_manual_refresh_cannot_bypass_normal_interval_or_clear_last_attempt(self):
        self.collect()
        self.now += timedelta(seconds=179)
        self.assertEqual(self.poll.remaining(self.now), 1)
        self.assertEqual([item["status"] for item in self.collect(manual=True)], ["quota_wait", "quota_wait"])
        self.assertEqual(self.store.write_operation.call_count, 2)
        self.assertEqual(self.log.call_args.args[0], "realtime.flow_deferred")
        self.now += timedelta(seconds=1)
        self.assertEqual(self.collect(manual=True), [success(MARKET), success(SECTOR)])
        self.assertEqual(self.market.call_count, 2)
        self.assertEqual(self.sector.call_count, 2)

    def test_retry_after_blocks_both_paths_including_manual_and_close(self):
        self.now = self.now.replace(hour=14, minute=58)
        for value, seconds in (("2400", 2400), (format_datetime(self.now + timedelta(minutes=12)), 720),
                               ("invalid-header", 300), ("30", 300)):
            with self.subTest(header=value):
                self.poll = FlowPoll()
                transport = httpx.MockTransport(lambda _: httpx.Response(429, headers={"Retry-After": value}))
                self.market.side_effect = lambda store: update_market_flow(store, transport=transport, now=self.now)
                self.assertEqual([item["status"] for item in self.collect()], ["failed", "quota_wait"])
                self.assertEqual(self.poll.remaining(self.now), seconds)
                self.assertEqual([item["status"] for item in self.collect(manual=True)], ["quota_wait", "quota_wait"])
                self.sector.assert_not_called()
                self.assertNotIn("invalid-header", str(self.log.call_args_list))

    def test_network_failures_leave_a_closing_probe_but_do_not_leak_the_url(self):
        def timeout(request):
            raise httpx.ReadTimeout("private-url", request=request)

        self.market.side_effect = lambda store: update_market_flow(store, transport=httpx.MockTransport(timeout))
        for hour, minute, delay in ((11, 26, 240), (14, 59, 180)):
            self.now = self.now.replace(hour=hour, minute=minute)
            reports = self.collect()
            self.assertEqual(self.poll.due[MARKET], self.now + timedelta(seconds=delay))
            self.assertNotIn("private-url", str(reports) + str(self.log.call_args_list))
            self.assertIn("ReadTimeout", reports[0]["message"])
