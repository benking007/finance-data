from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

from financedb.accounts import Accounts
from financedb.public_api import create_public_api, personal_openapi
from financedb.realtime import initialize_realtime, read_realtime, write_realtime
from financedb.storage import Store


ORIGIN = "https://api.example.test"
PATH = "/v1/realtime/rt_k"
SHANGHAI_CODE = "600000.SH"
SHENZHEN_CODE = "000001.SZ"
BEIJING_CODE = "920978.BJ"
MISSING_CODE = "000002.SZ"


def quote(code, *, seconds_ago=0, source_time=True, **fields):
    now = datetime.now(timezone.utc)
    observed = (now - timedelta(seconds=seconds_ago)).isoformat()
    return {"ts_code": code, "close": 10.4, "source_time": observed if source_time else None,
            "collected_at": observed, **fields}


class RealtimePublicApiTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database_url = f"sqlite:///{directory / 'realtime.sqlite3'}"
        self.accounts_path = directory / "accounts.sqlite3"
        self.accounts = Accounts(self.accounts_path)
        user, _ = self.accounts.register("realtime-reader", "fixture-only-password")
        self.user_id = user["id"]
        self.key, _ = self.accounts.generate_api_key(user["id"])
        self.header = {"X-API-Key": self.key}
        with closing(Store(self.database_url)) as store:
            store.initialize()

        self.internet = Mock()
        self.internet.fetch.return_value = {}
        self.tushare = Mock()
        self.direct = self.enterContext(patch("financedb.realtime_query.fetch_realtime", return_value={}))
        self.snapshot = self.enterContext(patch("financedb.realtime_query.read_realtime", return_value={}))
        self.enterContext(patch("financedb.public_api.InternetQuotes", return_value=self.internet))
        self.enterContext(patch("financedb.public_api.TushareClient", return_value=self.tushare))
        self.enterContext(patch.dict("os.environ", {"FINANCEDB_REALTIME_PUBLISHED_DATASETS": "rt_k",
                                                    "FINANCEDB_REALTIME_DATABASE_URL": "",
                                                    "FINANCEDB_ACCOUNT_REQUESTS_PER_MINUTE": "120",
                                                    "TUSHARE_TOKEN": "test-server-token"}))

    def browser(self):
        app = create_public_api(origin=ORIGIN, database_url=self.database_url, accounts_path=self.accounts_path)
        return TestClient(app, base_url=ORIGIN)

    def get(self, browser, codes, path=PATH):
        return browser.get(path, headers=self.header, params={"codes": ",".join(codes)})

    def allow_tushare(self):
        admin, _ = self.accounts.register("site-admin", "fixture-only-password")
        self.accounts.promote_user("site-admin")
        self.accounts.set_user_tushare_realtime(admin["id"], self.user_id, True)
        return admin["id"]

    def test_authorized_reads_refresh_only_expired_or_absent_quotes_and_honour_revocation(self):
        admin_id = self.allow_tushare()
        codes = [SHANGHAI_CODE, SHENZHEN_CODE, BEIJING_CODE, MISSING_CODE]
        self.internet.fetch.return_value = {SHANGHAI_CODE: quote(SHANGHAI_CODE)}
        self.snapshot.return_value = {SHENZHEN_CODE: quote(SHENZHEN_CODE),
                                      BEIJING_CODE: quote(BEIJING_CODE, seconds_ago=480)}
        self.direct.return_value = {BEIJING_CODE: quote(BEIJING_CODE, close=12),
                                    MISSING_CODE: quote(MISSING_CODE)}
        with self.browser() as browser:
            payload = self.get(browser, codes).json()
            self.assertEqual(self.direct.call_args.args[2], (BEIJING_CODE, MISSING_CODE))
            self.assertEqual([r["source_layer"] for r in payload["rows"]],
                             ["internet", "platform", "tushare", "tushare"])
            self.assertFalse(payload["rows"][2]["stale"])
            self.assertEqual(payload["rows"][2]["close"], 12)
            self.assertEqual(payload["missing_codes"], [])
            self.accounts.set_user_tushare_realtime(admin_id, self.user_id, False)
            payload = self.get(browser, codes).json()
            self.direct.assert_called_once()
            self.assertEqual(payload["missing_codes"], [MISSING_CODE])
            self.assertTrue(payload["rows"][2]["stale"])
            self.assertEqual(payload["rows"][2]["source_layer"], "platform")

    def test_authorized_fallback_keeps_stale_platform_snapshot_when_no_fresh_quote_arrives(self):
        self.allow_tushare()
        old = quote(SHANGHAI_CODE, seconds_ago=480)
        self.snapshot.return_value = {SHANGHAI_CODE: old}
        self.direct.side_effect = [httpx.ConnectError("offline"), {},
                                   {SHANGHAI_CODE: quote(SHANGHAI_CODE, seconds_ago=360, close=13)}]
        with self.browser() as browser:
            for _ in range(3):
                payload = self.get(browser, [SHANGHAI_CODE]).json()
                row, = payload["rows"]
                self.assertTrue(row["stale"])
                self.assertEqual(row["source_layer"], "platform")
                self.assertEqual(row["source_time"], old["source_time"])
                self.assertEqual(payload["missing_codes"], [])
            self.assertEqual(self.direct.call_count, 3)

    def test_per_user_tushare_permission_never_bypasses_bond_or_restricted_sources(self):
        self.allow_tushare()
        self.accounts.set_dataset_grants("realtime-reader", ["rt_market_flow"])
        with patch.dict("os.environ", {"FINANCEDB_REALTIME_PUBLISHED_DATASETS": "rt_cb_k"}), self.browser() as browser:
            for key, code in (("rt_cb_k", "113688.SH"), ("rt_market_flow", "SHSZ")):
                self.snapshot.return_value = {code: quote(code, seconds_ago=480)}
                row, = self.get(browser, [code], "/v1/realtime/" + key).json()["rows"]
                self.assertTrue(row["stale"])
                self.assertEqual(row["source_layer"], "platform")
            self.direct.assert_not_called()

    def test_uses_each_tier_only_for_missing_codes_and_reports_provenance(self):
        self.internet.fetch.return_value = {SHANGHAI_CODE: quote(SHANGHAI_CODE, source="tencent")}
        self.direct.return_value = {SHENZHEN_CODE: quote(SHENZHEN_CODE)}
        self.snapshot.return_value = {BEIJING_CODE: quote(BEIJING_CODE, seconds_ago=70, source_time=False)}
        with self.browser() as browser:
            response = self.get(browser, [SHANGHAI_CODE, SHENZHEN_CODE, BEIJING_CODE, MISSING_CODE])
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            payload = response.json()
            self.assertEqual(payload["status"], "partial")
            self.assertEqual(payload["platform_refresh_seconds"], 120)
            self.assertEqual(payload["missing_codes"], [SHENZHEN_CODE, MISSING_CODE])
            self.assertEqual([(row["source_layer"], row["source"]) for row in payload["rows"]],
                             [("internet", "tencent"), ("platform", "platform")])
            self.assertIsNone(payload["rows"][1]["source_time"])
        self.internet.fetch.assert_called_once_with("rt_k", (SHANGHAI_CODE, SHENZHEN_CODE, BEIJING_CODE, MISSING_CODE))
        self.direct.assert_not_called()
        self.assertEqual(self.snapshot.call_args.args[1:], ("rt_k", (SHENZHEN_CODE, BEIJING_CODE, MISSING_CODE)))
        self.internet.close.assert_called_once()
        self.tushare.close.assert_called_once()

    def test_upstream_errors_fall_back_and_old_quotes_are_marked_stale(self):
        self.internet.fetch.side_effect = httpx.ConnectError("provider down")
        self.direct.return_value = {SHANGHAI_CODE: quote(SHANGHAI_CODE, seconds_ago=360)}
        self.snapshot.return_value = {SHANGHAI_CODE: quote(SHANGHAI_CODE, seconds_ago=480)}
        self.direct.assert_not_called()
        with self.browser() as browser:
            response = self.get(browser, [SHANGHAI_CODE])
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["status"], "complete")
            item, = response.json()["rows"]
            self.assertEqual(item["source_layer"], "platform")
            self.assertTrue(item["stale"])
            self.assertGreaterEqual(item["age_seconds"], 480)

            self.snapshot.return_value = {}
            unavailable = self.get(browser, [SHANGHAI_CODE])
            self.assertEqual(unavailable.status_code, 503)
            self.assertEqual(unavailable.json()["error_code"], "realtime_unavailable")

    def test_registration_arguments_and_auth_apply_before_fetch(self):
        with self.browser() as browser:
            unauthorized = browser.get(PATH, params={"codes": SHANGHAI_CODE})
            self.assertEqual(unauthorized.status_code, 401)
            catalog = browser.get("/v1/realtime", headers=self.header)
            self.assertEqual([item["id"] for item in catalog.json()["datasets"]], ["rt_k"])
            published = catalog.json()["datasets"][0]
            self.assertIn("doc_url", published)
            self.assertIsNone(published["doc_url"])
            self.assertNotIn("tushare.pro", catalog.text)
            self.assertEqual(self.get(browser, [SHANGHAI_CODE], "/v1/realtime/rt_sw_k").status_code, 404)
            self.assertEqual(self.get(browser, ["*.SH"]).status_code, 422)
            self.assertEqual(self.get(browser, [f"000{i:03}.SZ" for i in range(21)]).status_code, 422)
            repeated = browser.get(PATH, headers=self.header, params=[("codes", SHANGHAI_CODE), ("codes", SHENZHEN_CODE)])
            self.assertEqual(repeated.status_code, 422)
        self.internet.fetch.assert_not_called()
        self.direct.assert_not_called()
        self.snapshot.assert_not_called()
        openapi = personal_openapi(ORIGIN)
        get = openapi["paths"]["/v1/realtime/{dataset_id}"]["get"]
        self.assertEqual(get["security"], [{"ApiKey": []}])
        self.assertIn("codes", [parameter["name"] for parameter in get["parameters"]])

    def test_realtime_responses_do_not_use_historical_result_cache(self):
        self.internet.fetch.side_effect = [
            {SHANGHAI_CODE: quote(SHANGHAI_CODE, close=10.4)},
            {SHANGHAI_CODE: quote(SHANGHAI_CODE, close=11.4)},
        ]
        with self.browser() as browser:
            first = self.get(browser, [SHANGHAI_CODE]).json()["rows"][0]["close"]
            second = self.get(browser, [SHANGHAI_CODE]).json()["rows"][0]["close"]
            self.assertEqual([first, second], [10.4, 11.4])
        self.direct.assert_not_called()
        self.snapshot.assert_not_called()

    def test_falls_back_to_platform_tables_in_a_separate_read_only_database(self):
        cached_path = self.accounts_path.parent / "platform-cache.sqlite3"
        cached_url = f"sqlite:///{cached_path}"
        with closing(Store(cached_url)) as writer:
            initialize_realtime(writer)
            write_realtime(writer, "rt_k", {SHANGHAI_CODE: quote(SHANGHAI_CODE, close=10.4)})
            with (
                patch.dict("os.environ", {"FINANCEDB_REALTIME_DATABASE_URL": cached_url, "TUSHARE_TOKEN": ""}),
                patch("financedb.realtime_query.read_realtime", wraps=read_realtime) as read_rows,
                self.browser() as browser,
            ):
                first = self.get(browser, [SHANGHAI_CODE])
                self.assertEqual(first.status_code, 200, first.text)
                self.assertEqual(first.json()["rows"][0]["source_layer"], "platform")
                self.assertEqual(first.json()["rows"][0]["close"], 10.4)
                write_realtime(writer, "rt_k", {SHANGHAI_CODE: quote(SHANGHAI_CODE, close=11.4)})
                second = self.get(browser, [SHANGHAI_CODE])
                self.assertEqual(second.json()["rows"][0]["close"], 11.4)
                self.assertTrue(read_rows.call_args.args[0].read_only)
        self.direct.assert_not_called()
