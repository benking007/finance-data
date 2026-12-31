"""Public inspect log endpoint. Temporary stores and fixture credentials only."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb.accounts import Accounts
from financedb.inspect_logs import LOG_LIMIT, redact_inspect_message, snapshot_path_for_log
from financedb.ops import JobManager
from financedb.ops_inspect import INSPECT_HEADER
from financedb.public_api import create_public_api
from financedb.storage import Store


ORIGIN = "https://api.example.test"
INSPECT_KEY = "inspect-fixture-key-01"
PASSWORD = "fixture-only-password"
TOKEN = "fixture-secret-token-0123456789"
HOST = "db.internal.example"
MYSQL_URL = f"mysql+pymysql://reader:secret-db-pass@{HOST}:3306/finance_prod"


class PublicInspectLogsTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.database_path = self.directory / "source.sqlite3"
        self.database_url = f"sqlite:///{self.database_path}"
        self.accounts_path = self.directory / "accounts.sqlite3"
        self.accounts = Accounts(self.accounts_path)
        self.user, self.session = self.accounts.register("reader", PASSWORD)
        self.key, _ = self.accounts.generate_api_key(self.user["id"])
        with closing(Store(self.database_url)) as store:
            store.initialize()
        self.workbench_url = f"sqlite:///{self.directory}/private.sqlite3"
        self.snapshot = self.directory / "private.ops-inspect-logs.json"
        environment = patch.dict(os.environ, {
            "FINANCEDB_INSPECT_KEY": INSPECT_KEY,
            "FINANCEDB_INSPECT_LOG_SNAPSHOT": str(self.snapshot),
        })
        environment.start()
        self.addCleanup(environment.stop)

    def api(self, *, inspect_key=INSPECT_KEY, snapshot=True):
        env = {
            "FINANCEDB_INSPECT_KEY": inspect_key or "",
            "FINANCEDB_INSPECT_LOG_SNAPSHOT": str(self.snapshot) if snapshot else "",
        }
        with patch.dict(os.environ, env):
            return create_public_api(origin=ORIGIN, database_url=self.database_url,
                                     accounts_path=self.accounts_path)

    def headers(self, key=INSPECT_KEY):
        return {INSPECT_HEADER: key}

    def seed_logs(self):
        manager = JobManager(self.workbench_url)
        self.addCleanup(manager.close)
        manager.set_token(TOKEN, remember=False)
        manager.ops_log.emit(
            "dataset.failed", "ERROR", kind="dataset", dataset_id="daily", run_id="run-inspect-1",
            message=(
                f"daily 采集失败 token={TOKEN} cookie=session-secret "
                f"host={HOST} port=3306 database=finance_prod {MYSQL_URL} "
                f"path={self.directory}/private.sqlite3 "
                "Traceback (most recent call last):\n  File \"/opt/finance-data/financedb/ingest.py\", line 10, in run"
            ),
        )
        manager.ops_log.flush()
        manager._refresh_inspect_log_snapshot()
        return manager

    def test_missing_wrong_or_unconfigured_inspect_key_is_401(self):
        self.seed_logs()
        with TestClient(self.api(), base_url=ORIGIN) as browser:
            self.assertEqual(browser.get("/inspect/logs").status_code, 401)
            self.assertEqual(browser.get("/inspect/logs", headers=self.headers("wrong-inspect-key-01")).status_code, 401)
            self.assertEqual(browser.get("/inspect/logs", headers={"X-API-Key": self.key}).status_code, 401)
            mixed = {"X-API-Key": self.key, INSPECT_HEADER: self.key}
            self.assertEqual(browser.get("/inspect/logs", headers=mixed).status_code, 401)
            cookie = browser.get("/inspect/logs", headers={"Cookie": f"financedb_session={self.session}"})
            self.assertEqual(cookie.status_code, 401)
        with TestClient(self.api(inspect_key=""), base_url=ORIGIN) as browser:
            self.assertEqual(browser.get("/inspect/logs", headers=self.headers()).status_code, 401)
            self.assertEqual(browser.get("/healthz").status_code, 200)

    def test_inspect_key_reads_redacted_recent_logs(self):
        self.seed_logs()
        with TestClient(self.api(), base_url=ORIGIN) as browser:
            response = browser.get("/inspect/logs", headers=self.headers())
            self.assertEqual(response.status_code, 200, response.text)
            payload = response.json()
            self.assertEqual(set(payload), {"available", "updated_at", "limit", "items", "note"})
            self.assertTrue(payload["available"])
            self.assertLessEqual(len(payload["items"]), LOG_LIMIT)
            self.assertGreaterEqual(len(payload["items"]), 1)
            item = next(row for row in payload["items"] if row.get("dataset_id") == "daily")
            self.assertEqual(set(item), {"ts", "level", "dataset_id", "run_id", "message"})
            self.assertEqual(item["level"], "ERROR")
            self.assertEqual(item["run_id"], "run-inspect-1")
            text = response.text
            message = item["message"]
            for secret in (TOKEN, INSPECT_KEY, self.key, "secret-db-pass", "session-secret",
                           HOST, "finance_prod", str(self.directory), "Traceback",
                           "ingest.py", "/opt/finance-data"):
                self.assertNotIn(secret, text)
            self.assertNotIn("3306", message)
            self.assertNotIn(HOST, message)
            self.assertNotIn("detail", item)
            self.assertNotIn("Traceback (most recent call last)", text)
            self.assertNotIn('File "', text)
            self.assertEqual(browser.get("/inspect/summary", headers=self.headers()).status_code, 404)
            self.assertEqual(browser.get("/ops/logs", headers=self.headers()).status_code, 404)

    def test_non_get_inspect_logs_is_405(self):
        with TestClient(self.api(), base_url=ORIGIN) as browser:
            for method in ("post", "put", "patch", "delete"):
                response = getattr(browser, method)("/inspect/logs", headers=self.headers())
                self.assertEqual(response.status_code, 405, f"{method} {response.text}")

    def test_limit_is_capped_and_missing_snapshot_is_empty(self):
        manager = self.seed_logs()
        for index in range(60):
            manager.ops_log.emit("job.progress", "INFO", dataset_id="daily", message=f"进度 {index}")
        manager.ops_log.flush()
        manager._refresh_inspect_log_snapshot()
        with TestClient(self.api(), base_url=ORIGIN) as browser:
            payload = browser.get("/inspect/logs", headers=self.headers()).json()
            self.assertEqual(len(payload["items"]), LOG_LIMIT)
            limited = browser.get("/inspect/logs?limit=3", headers=self.headers()).json()
            self.assertEqual(len(limited["items"]), 3)
            self.assertEqual(browser.get("/inspect/logs?limit=51", headers=self.headers()).status_code, 422)
        with TestClient(self.api(snapshot=False), base_url=ORIGIN) as browser:
            missing = browser.get("/inspect/logs", headers=self.headers())
            self.assertEqual(missing.status_code, 200, missing.text)
            self.assertFalse(missing.json()["available"])
            self.assertEqual(missing.json()["items"], [])
            self.assertNotIn(str(self.snapshot), missing.text)

    def test_default_snapshot_sits_beside_the_workbench_log(self):
        log_path = self.directory / "private.ops-log.sqlite3"
        with patch.dict(os.environ, {"FINANCEDB_INSPECT_LOG_SNAPSHOT": ""}):
            self.assertEqual(snapshot_path_for_log(log_path).name, "private.ops-inspect-logs.json")
        redacted = redact_inspect_message(f"连不上 {HOST}:3306 /var/lib/finance-data/private-v2.sqlite3")
        self.assertNotIn(HOST, redacted)
        self.assertNotIn("3306", redacted)
        self.assertNotIn("/var/lib/finance-data", redacted)
