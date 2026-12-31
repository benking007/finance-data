"""Read-only inspect endpoints. Temporary stores and fixture credentials only."""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import json
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb.ops import FRESHNESS_LOG_INTERVAL, JobManager
from financedb.ops_inspect import FORBIDDEN_KEYS, INSPECT_HEADER
from financedb.storage import Store
from financedb.transfer import build_release
from financedb.web import create_app


ORIGIN = "http://127.0.0.1:8765"
ORIGIN_HEADER = {"Origin": ORIGIN}
ADMIN = {"username": "inspect-admin", "password": "fixture-admin-password"}
INSPECT_KEY = "inspect-fixture-key-01"
PUBLIC_KEY = "public-fixture-key-01"
TOKEN = "fixture-tushare-token-secret"


def _walk_keys(value, found=None):
    found = found if found is not None else set()
    if isinstance(value, dict):
        found.update(value)
        for item in value.values():
            _walk_keys(item, found)
    elif isinstance(value, list):
        for item in value:
            _walk_keys(item, found)
    return found


class InspectApiTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        environment = patch.dict(os.environ, {
            "FINANCEDB_ACCOUNTS_PATH": str(self.root / "accounts.sqlite3"),
            "FINANCEDB_INSPECT_KEY": INSPECT_KEY,
            "FINANCEDB_API_KEYS_JSON": json.dumps({
                "reader": {"key": PUBLIC_KEY, "datasets": ["daily"], "admin": True},
            }),
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.database_url = f"sqlite:///{self.root}/private.sqlite3"
        self.manager = JobManager(self.database_url)
        self.addCleanup(self.manager.close)
        self.manager.set_token(TOKEN, remember=False)

    def browser(self, *, inspect_key=INSPECT_KEY):
        env = {"FINANCEDB_INSPECT_KEY": inspect_key} if inspect_key is not None else {"FINANCEDB_INSPECT_KEY": ""}
        with patch.dict(os.environ, env):
            app = create_app(self.database_url, job_manager=self.manager,
                             accounts_path=str(self.root / "accounts.sqlite3"))
            client = TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 49000))
            self.addCleanup(client.close)
            client.__enter__()
            return client

    def register(self, browser):
        result = browser.post("/auth/register", json=ADMIN, headers=ORIGIN_HEADER)
        self.assertEqual(result.status_code, 200, result.text)

    def inspect_headers(self, key=INSPECT_KEY):
        return {INSPECT_HEADER: key}

    def test_healthz_only_reports_the_process(self):
        browser = self.browser()
        response = browser.get("/healthz")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_missing_or_wrong_inspect_key_is_401(self):
        browser = self.browser()
        for path in ("/ops/inspect/health", "/ops/inspect/summary"):
            self.assertEqual(browser.get(path).status_code, 401, path)
            self.assertEqual(browser.get(path, headers=self.inspect_headers("wrong-inspect-key-01")).status_code, 401)

    def test_unconfigured_inspect_key_is_401(self):
        browser = self.browser(inspect_key="")
        self.assertEqual(browser.get("/ops/inspect/summary", headers=self.inspect_headers()).status_code, 401)
        self.assertEqual(browser.get("/healthz").status_code, 200)

    def test_public_api_key_cannot_read_inspect_or_replace_the_inspect_key(self):
        browser = self.browser()
        headers = {"X-API-Key": PUBLIC_KEY}
        self.assertEqual(browser.get("/ops/inspect/summary", headers=headers).status_code, 401)
        self.assertEqual(browser.get("/ops/inspect/health", headers=headers).status_code, 401)
        self.assertEqual(browser.get("/ops/state", headers=headers).status_code, 401)
        mixed = headers | self.inspect_headers(PUBLIC_KEY)
        self.assertEqual(browser.get("/ops/inspect/summary", headers=mixed).status_code, 401)

    def test_admin_session_cannot_replace_the_inspect_key(self):
        browser = self.browser()
        self.register(browser)
        self.assertEqual(browser.get("/ops/state").status_code, 200)
        self.assertEqual(browser.get("/ops/inspect/summary").status_code, 401)
        self.assertEqual(browser.get("/ops/logs").status_code, 200)

    def test_inspect_key_cannot_read_logs_state_or_call_writes(self):
        browser = self.browser()
        headers = self.inspect_headers()
        self.assertEqual(browser.get("/ops/inspect/summary", headers=headers).status_code, 200)
        for path in ("/ops/state", "/ops/progress", "/ops/logs", "/ops/logs/summary",
                     "/ops/logs/export", "/ops/alerts", "/ops/freshness"):
            self.assertEqual(browser.get(path, headers=headers).status_code, 401, path)
        self.assertEqual(browser.post("/ops/jobs", headers=headers | ORIGIN_HEADER,
                                      json={"mode": "incremental"}).status_code, 401)
        self.assertEqual(browser.post("/ops/jobs/table-refresh", headers=headers | ORIGIN_HEADER,
                                      json={"dataset_id": "daily"}).status_code, 401)
        self.assertEqual(browser.post("/ops/alerts/acknowledge", headers=headers | ORIGIN_HEADER).status_code, 401)

    def test_non_get_inspect_methods_are_405(self):
        browser = self.browser()
        headers = self.inspect_headers()
        for method in ("post", "put", "patch", "delete"):
            for path in ("/ops/inspect/health", "/ops/inspect/summary", "/healthz"):
                response = getattr(browser, method)(path, headers=headers)
                self.assertEqual(response.status_code, 405, f"{method} {path} {response.text}")

    def test_summary_omits_secrets_hosts_logs_and_rows(self):
        browser = self.browser()
        self.manager.freshness_report()
        response = browser.get("/ops/inspect/summary", headers=self.inspect_headers())
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        text = response.text
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(INSPECT_KEY, text)
        self.assertNotIn(PUBLIC_KEY, text)
        self.assertNotIn(str(self.root), text)
        self.assertNotIn("sqlite_path", text)
        self.assertNotIn("mysql", text)
        keys = _walk_keys(payload)
        self.assertFalse(keys & FORBIDDEN_KEYS, keys & FORBIDDEN_KEYS)
        self.assertEqual(set(payload), {
            "status", "started_at", "code_version", "target", "token_saved", "ops_log",
            "coverage", "freshness", "jobs", "alerts",
        })
        self.assertEqual(set(payload["target"]), {"status", "note"})
        self.assertNotIn("file", payload["ops_log"])
        self.assertIn("freshness_checked_at", payload["freshness"])
        self.assertIn("freshness_stale_cache", payload["freshness"])
        self.assertIn("表级最新日期不等于每个代码都已更新", payload["coverage"]["note"])
        health = browser.get("/ops/inspect/health", headers=self.inspect_headers())
        self.assertEqual(health.status_code, 200, health.text)
        self.assertEqual(set(health.json()), {
            "status", "started_at", "code_version", "target", "token_saved", "ops_log",
        })
        self.assertNotIn(TOKEN, health.text)

    def test_inspect_reads_cached_freshness_without_running_another_check(self):
        browser = self.browser()
        first = browser.get("/ops/inspect/summary", headers=self.inspect_headers()).json()
        self.assertTrue(first["freshness"]["freshness_stale_cache"])
        self.assertIsNone(first["freshness"]["freshness_checked_at"])
        with patch.object(self.manager, "freshness_report", wraps=self.manager.freshness_report) as report:
            self.manager.freshness_report()
            report.reset_mock()
            cached = browser.get("/ops/inspect/summary", headers=self.inspect_headers()).json()
            report.assert_not_called()
        self.assertFalse(cached["freshness"]["freshness_stale_cache"])
        self.assertTrue(cached["freshness"]["freshness_checked_at"])
        self.manager._freshness_cached_at = monotonic() - FRESHNESS_LOG_INTERVAL - 1
        stale = browser.get("/ops/inspect/summary", headers=self.inspect_headers()).json()
        self.assertTrue(stale["freshness"]["freshness_stale_cache"])
        self.assertEqual(stale["freshness"]["freshness_checked_at"], cached["freshness"]["freshness_checked_at"])

    def test_published_mode_has_healthz_but_no_inspect_routes(self):
        released = f"sqlite:///{self.root}/release.sqlite3"
        store = Store(self.database_url)
        store.initialize()
        store.close()
        build_release(self.database_url, released, {"daily": ["trade_date", "close"]})
        published = {
            "FINANCEDB_WEB_MODE": "published",
            "FINANCEDB_PUBLISH_DATABASE_URL": released,
            "FINANCEDB_PUBLISHED_DATASETS": "daily",
            "FINANCEDB_PUBLISHED_FIELDS_JSON": '{"daily":["trade_date","close"]}',
            "FINANCEDB_API_KEYS_JSON": json.dumps({"reader": {"key": PUBLIC_KEY, "datasets": ["daily"]}}),
            "FINANCEDB_INSPECT_KEY": INSPECT_KEY,
        }
        with patch.dict(os.environ, published):
            app = create_app(self.database_url, accounts_path=str(self.root / "published-accounts.sqlite3"))
            with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 49000)) as browser:
                self.assertEqual(browser.get("/healthz").json(), {"status": "ok"})
                self.assertEqual(browser.get("/ops/inspect/summary", headers=self.inspect_headers()).status_code, 404)
