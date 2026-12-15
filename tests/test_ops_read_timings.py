from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
import unittest
from unittest.mock import patch

from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeoutError

from financedb.business_tables import business_tables
from financedb.storage import Store, dataset_counts, measure_ops_reads


class OpsReadTimingsTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        calendar = business_tables["trade_cal"]
        with self.store.engine.begin() as conn:
            dataset_counts.create(conn)
            calendar.create(conn)
            conn.execute(dataset_counts.insert().values(dataset_id="daily", row_count=10))
            conn.execute(calendar.insert().values(exchange="SSE", cal_date="20261214", is_open="1"))

    def test_counts_only_summary_and_calendar_queries(self):
        ticks = [0, 2_000_000, 5_000_000, 12_000_000, 13_500_000, 18_000_000]
        with patch("financedb.storage.monotonic_ns", side_effect=ticks), measure_ops_reads() as metrics:
            self.assertEqual(self.store.dataset_count_summaries("daily")["daily"]["row_count"], 10)
            self.store.stored_fields("daily")
            day = date(2026, 12, 14)
            self.assertEqual(self.store.calendar_sessions(day, day, exchange="SSE"), {day: True})
        self.assertEqual(json.loads(json.dumps(metrics)), {"connect_ms": 3.5, "query_ms": 7.5, "queries": 2})

    def test_failed_checkout_counts_only_connection_time(self):
        with (
            patch.object(self.store.engine, "connect", side_effect=PoolTimeoutError("pool busy")),
            patch("financedb.storage.monotonic_ns", side_effect=[0, 40_000_000]),
            self.assertRaises(PoolTimeoutError),
            measure_ops_reads() as metrics,
        ):
            self.store.dataset_count_summaries()
        self.assertEqual(metrics, {"connect_ms": 40, "query_ms": 0, "queries": 0})

    def test_failed_query_still_records_elapsed_time_and_resets_scope(self):
        with (
            patch("financedb.storage.monotonic_ns", side_effect=[0, 1_000_000, 9_000_000]),
            self.assertRaises(OperationalError),
            measure_ops_reads() as metrics,
        ):
            self.store.calendar_sessions("20261214", "20261214", dataset_id="us_tradecal")
        with patch("financedb.storage.monotonic_ns", side_effect=AssertionError("unexpected timing")):
            self.store.dataset_count_summaries()
        self.assertEqual(metrics, {"connect_ms": 1, "query_ms": 8, "queries": 1})

    def test_nested_and_concurrent_reads_do_not_change_outer_totals(self):
        with ThreadPoolExecutor(max_workers=1) as pool, measure_ops_reads() as outer:
            self.store.dataset_count_summaries()
            with measure_ops_reads() as inner:
                self.store.dataset_count_summaries()
                pool.submit(self.store.dataset_count_summaries).result(timeout=5)
            self.store.dataset_count_summaries()
        self.assertEqual(inner["queries"], 1)
        self.assertEqual(outer["queries"], 2)
