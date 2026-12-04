import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from financedb.web import create_app


ORIGIN = "http://127.0.0.1:8765"
HEADERS = {"Origin": ORIGIN}
MANUAL_REFRESH = "/ops/realtime/refresh"
ADMIN = {"username": "finance-admin", "password": "fixture-admin-password"}
MEMBER = {"username": "finance-reader", "password": "fixture-reader-password"}


class RealtimeManualUiTest(unittest.TestCase):
    def setUp(self):
        workspace = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"FINANCEDB_WEB_MODE": "local", "FINANCEDB_SITE_ORIGIN": ""}))
        self.jobs = Mock()
        self.jobs.state.return_value = {"has_token": True, "realtime": {"status": "queued", "datasets": []}}
        app = create_app(f"sqlite:///{workspace}/target.sqlite3", job_manager=self.jobs,
                         accounts_path=Path(workspace, "accounts.sqlite3"))
        self.browser = self.enterContext(TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 49000)))

    def test_only_same_origin_admin_can_submit_a_refresh(self):
        self.assertEqual(self.browser.post(MANUAL_REFRESH, headers=HEADERS).status_code, 401)
        self.assertEqual(self.browser.post("/auth/register", headers=HEADERS, json=ADMIN).status_code, 200)
        self.assertEqual(self.browser.post(MANUAL_REFRESH, headers={"Origin": "https://example.net"}).status_code, 403)
        self.assertEqual(self.browser.post("/auth/register", headers=HEADERS, json=MEMBER).status_code, 200)
        self.assertEqual(self.browser.post(MANUAL_REFRESH, headers=HEADERS).status_code, 403)
        self.jobs.refresh_realtime.assert_not_called()

        self.assertEqual(self.browser.post("/auth/login", headers=HEADERS, json=ADMIN).status_code, 200)
        panel = self.browser.get("/operations")
        self.assertIn('id="realtime-refresh"', panel.text)
        self.assertIn("休市可手动刷新", panel.text)
        result = self.browser.post(MANUAL_REFRESH, headers=HEADERS)
        self.assertEqual(result.status_code, 202)
        self.assertEqual(result.json()["realtime"]["status"], "queued")
        self.jobs.refresh_realtime.assert_called_once_with()

    def test_refresh_conflict_uses_existing_operation_error_response(self):
        self.assertEqual(self.browser.post("/auth/register", headers=HEADERS, json=ADMIN).status_code, 200)
        self.jobs.refresh_realtime.side_effect = RuntimeError("已有实时刷新正在执行。")
        response = self.browser.post(MANUAL_REFRESH, headers=HEADERS)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"], "已有实时刷新正在执行。")
