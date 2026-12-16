from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sqlalchemy.exc import SQLAlchemyError

from financedb.catalog import load_profiles
from financedb.public_query import PublicQuery, PublicQueryError
from financedb.storage import Store


SECRET = b"x" * 32
FULL = SimpleNamespace(scopes=None, csv=True)
LIMITED = SimpleNamespace(scopes={"daily": ("ts_code", "close")}, csv=False)


class QueryStore:
    def __init__(self, *, started=None, release=None):
        self.calls = []
        self.started = started
        self.release = release
        self.broken = False

    def query_rows(self, profile, **kwargs):
        self.calls.append(kwargs)
        if self.broken:
            raise SQLAlchemyError("private fixture connection details")
        if self.started is not None:
            self.started.set()
            if not self.release.wait(3):
                raise RuntimeError("fixture timeout")
        return {"rows": [{"ts_code": "AAC.U!AA", "trade_date": "20261124", "open": "12.75", "close": "12.5"}],
                "next_cursor": None}

    def dataset_count_summaries(self, dataset_id=None):
        return {"daily": {"dataset_id": "daily", "row_count": 1, "min_date": "2026-11-24", "max_date": "2026-11-24"}}


class PublicQueryTest(unittest.TestCase):
    def setUp(self):
        self.profiles = load_profiles()

    def query(self, store, **kwargs):
        service = PublicQuery(store, self.profiles, SECRET, **kwargs)
        self.addCleanup(service.close)
        return service

    def test_cache_preserves_projection_order_and_policy_boundaries(self):
        store = QueryStore()
        service = self.query(store)
        start = "20261124"
        first = service.rows("daily", FULL, code="AAC.U!AA", start=start, fields="close, ts_code")
        self.assertEqual(first["fields"], ["close", "ts_code"])
        self.assertEqual(list(first["rows"][0]), ["close", "ts_code"])
        first["rows"][0]["close"] = "different value"
        equivalent = service.rows("daily", FULL, code="AAC.U!AA", start="2026-11-24", fields="close,ts_code")
        self.assertEqual(equivalent["rows"][0], {"close": "12.5", "ts_code": "AAC.U!AA"})
        self.assertEqual(len(store.calls), 1)
        self.assertIsNone(store.calls[0]["visible_fields"])

        self.assertIsNotNone(service.dataset("daily", FULL)["min_date"])
        limited = service.dataset("daily", LIMITED)
        self.assertIsNone(limited["min_date"])
        self.assertEqual([field["name"] for field in limited["fields"]], ["ts_code", "close"])
        self.assertEqual(service.datasets(LIMITED)["datasets"][0]["can_export"], False)
        self.assertEqual(service.datasets(LIMITED)["datasets"][0]["visible_fields"], ["ts_code", "close"])
        self.assertNotIn("visible_fields", service.datasets(FULL)["datasets"][0])
        with self.assertRaises(PublicQueryError) as error:
            service.rows("daily", LIMITED, fields="open")
        self.assertEqual(error.exception.status, 422)
        with self.assertRaises(PublicQueryError) as error:
            service.rows("daily", LIMITED, file_format="csv")
        self.assertEqual(error.exception.status, 403)
        with self.assertRaises(PublicQueryError) as error:
            service.dataset("daily", SimpleNamespace(scopes={}, csv=False))
        self.assertEqual((error.exception.status, error.exception.error_code), (403, "dataset_forbidden"))
        with self.assertRaises(PublicQueryError) as error:
            service.rows("no_such_dataset", SimpleNamespace(scopes={}, csv=False))
        self.assertEqual(error.exception.status, 404)

        projected = service.rows("daily", LIMITED)
        self.assertEqual(projected["rows"][0], {"ts_code": "AAC.U!AA", "close": "12.5"})
        self.assertEqual(len(store.calls), 2)
        self.assertEqual(store.calls[1]["visible_fields"], ("ts_code", "close"))
        exported = service.rows("daily", FULL, fields="close", file_format="csv")
        self.assertEqual(exported.body.decode(), "\ufeffclose\r\n12.5\r\n")
        self.assertEqual(len(store.calls), 3)

    def test_cursor_binds_service_and_complete_query_and_rejects_tampering(self):
        store = Store("sqlite://")
        self.addCleanup(store.close)
        store.initialize()
        profile = self.profiles["daily"]
        store.apply_business_rows(profile, [
            {"ts_code": "000001.SZ", "trade_date": day, "close": "1.5"} for day in ("20261123", "20261124")
        ])
        current = self.query(store, cursor_seconds=10)
        restarted = self.query(store)
        with patch("financedb.public_query.time", return_value=100):
            first = current.rows("daily", FULL, fields="trade_date,close", limit=1)
            cursor = first["next_cursor"]
            second = current.rows("daily", FULL, fields="trade_date,close", limit=1, cursor=cursor)
            self.assertEqual([first["rows"][0]["trade_date"], second["rows"][0]["trade_date"]], ["20261124", "20261123"])
            self.assertIsNone(second["next_cursor"])
            for token, service, fields, status in (
                (cursor, current, "close,trade_date", 422),
                (cursor, restarted, "trade_date,close", 409),
                (cursor[:-1] + ("A" if not cursor.endswith("A") else "B"), current, "trade_date,close", 422),
            ):
                with self.assertRaises(PublicQueryError) as error:
                    service.rows("daily", FULL, fields=fields, limit=1, cursor=token)
                self.assertEqual(error.exception.status, status)
        with patch("financedb.public_query.time", return_value=110):
            with self.assertRaises(PublicQueryError) as error:
                current.rows("daily", FULL, fields="trade_date,close", limit=1, cursor=cursor)
            self.assertEqual(error.exception.status, 409)

    def test_concurrent_misses_share_one_read_and_bound_unrelated_work(self):
        started = Event()
        release = Event()
        store = QueryStore(started=started, release=release)
        service = self.query(store, max_db_queries=1)
        callers = 8
        ready = Barrier(callers)

        def read():
            ready.wait(timeout=3)
            return service.rows("daily", FULL, code="AAC.U!AA")

        with ThreadPoolExecutor(max_workers=callers) as pool:
            requests = [pool.submit(read) for _ in range(callers)]
            try:
                self.assertTrue(started.wait(3))
                with self.assertRaises(PublicQueryError) as error:
                    service.rows("daily", FULL, code="another-code")
                self.assertEqual(error.exception.error_code, "query_busy")
            finally:
                release.set()
            results = [request.result(timeout=3) for request in requests]
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(len(store.calls), 1)

    def test_cache_evicts_expired_entries_and_recovers_from_query_failure(self):
        store = QueryStore()
        service = self.query(store, cache_entries=1)
        with patch("financedb.public_query.monotonic", return_value=1) as clock:
            service.rows("daily", FULL, code="first")
            service.rows("daily", FULL, code="second")
            service.rows("daily", FULL, code="first")
            self.assertEqual(len(store.calls), 3)
            store.broken = True
            service.rows("daily", FULL, code="first")
            clock.return_value = 32
            with self.assertRaises(PublicQueryError) as error:
                service.rows("daily", FULL, code="first")
            self.assertEqual(error.exception.status, 503)
            self.assertNotIn("fixture connection", str(error.exception))
            store.broken = False
            service.rows("daily", FULL, code="first")
        self.assertEqual(len(store.calls), 5)
