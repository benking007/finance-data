from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb.accounts import Accounts
from financedb.catalog import load_profiles
from financedb.public_accounts import SESSION_COOKIE
from financedb.public_api import create_public_api, personal_openapi
from financedb.public_site import create_public_site
from financedb.storage import Store
from financedb.web import grantable_datasets


ORIGIN = "https://api.example.test"
WEBSITE = "https://www.example.test"
DOCS = "https://docs.example.test"
ROWS = "/v1/datasets/daily/rows"
PASSWORD = "fixture-only-password"


class PublicApiTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.database_path = self.directory / "source.sqlite3"
        self.database_url = f"sqlite:///{self.database_path}"
        self.accounts_path = self.directory / "accounts.sqlite3"
        self.accounts = Accounts(self.accounts_path)
        self.user, self.session = self.accounts.register("reader", PASSWORD)
        self.key, _ = self.accounts.generate_api_key(self.user["id"])
        self.accounts.set_dataset_grants("reader", ["daily"])
        self.profiles = load_profiles()
        self.profile = self.profiles["daily"]
        with closing(Store(self.database_url)) as store:
            store.initialize()
            store.commit_partition(self.profile, "fixture-daily", {}, [
                {"ts_code": "000001.SZ", "trade_date": "20261123", "close": "10.25", "open": "10.2"},
                {"ts_code": "000001.SZ", "trade_date": "20261124", "close": "11.3", "open": "11"},
            ])

    def app(self, *, origin=ORIGIN, preview=False):
        return create_public_api(origin=origin, database_url=self.database_url, accounts_path=self.accounts_path,
                                 preview=preview)

    def get(self, browser, path, key=None):
        return browser.get(path, headers={"X-API-Key": self.key if key is None else key})

    def test_api_key_header_transport_and_read_only_routes(self):
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            self.assertEqual(browser.get("/healthz").status_code, 200)
            for path in ("/register", "/account/api-key", "/auth/session", "/ops/state", "/docs", "/openapi.json"):
                self.assertEqual(self.get(browser, path).status_code, 404, path)
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                self.assertEqual(browser.request(method, ROWS, headers={"X-API-Key": self.key}).status_code, 405, method)
            rejected = browser.get(ROWS, params={"api_key": self.key},
                                   headers={"Cookie": f"financedb_session={self.session}"})
            self.assertEqual(rejected.status_code, 401)
            self.assertEqual(rejected.json()["error_code"], "invalid_api_key")
            self.assertEqual(self.get(browser, ROWS, "raw").status_code, 401)
            duplicate = [("X-API-Key", self.key), ("X-API-Key", self.key)]
            self.assertEqual(browser.get(ROWS, headers=duplicate).status_code, 401)
            self.assertEqual(self.get(browser, "http://api.example.test" + ROWS).status_code, 400)
            self.assertEqual(self.get(browser, "https://other.example.test" + ROWS).status_code, 400)
        self.assertEqual(self.accounts.api_user(self.key)["used_today"], 0)

    def test_daily_quota_counts_cached_reads_and_rotation_preserves_usage(self):
        self.accounts.set_daily_limit(self.user["id"], self.user["id"], 3)
        path = ROWS + "?code=000001.SZ&limit=1&fields=ts_code,trade_date,close"
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            first = self.get(browser, path)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.json()["rows"], [{"ts_code": "000001.SZ", "trade_date": "20261124", "close": "11.3"}])
            self.assertEqual(first.headers["Cache-Control"], "private, no-store")
            with patch.object(Store, "query_rows", side_effect=AssertionError("expected cached rows")):
                cached = self.get(browser, path)
                self.assertEqual(cached.json()["rows"], first.json()["rows"])
                self.assertNotEqual(cached.headers["X-Request-ID"], first.headers["X-Request-ID"])
                self.assertEqual(self.accounts.api_user(self.key)["used_today"], 2)

                rotated, account = self.accounts.generate_api_key(self.user["id"])
                self.assertEqual(account["remaining_today"], 1)
                self.assertEqual(self.get(browser, path).status_code, 401)
                self.assertEqual(self.get(browser, path, rotated).status_code, 200)
                rejected = self.get(browser, path, rotated)
                self.assertEqual(rejected.status_code, 429)
                self.assertEqual(rejected.json()["error_code"], "daily_quota_exceeded")
                self.assertGreater(int(rejected.headers["Retry-After"]), 0)
        self.assertEqual(self.accounts.api_user(rotated)["used_today"], 3)
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            self.assertEqual(self.get(browser, path, rotated).status_code, 429)

    def test_minute_quota_is_per_account_and_preserved_on_key_rotation(self):
        other, _ = self.accounts.register("other-reader", PASSWORD)
        other_key, _ = self.accounts.generate_api_key(other["id"])
        self.accounts.set_dataset_grants("other-reader", ["daily"])
        with patch.dict("os.environ", {"FINANCEDB_ACCOUNT_REQUESTS_PER_MINUTE": "1",
                                       "FINANCEDB_UNLIMITED_MINUTE_USERS": ""}):
            with TestClient(self.app(), base_url=ORIGIN) as browser:
                self.assertEqual(self.get(browser, ROWS).status_code, 200)
                rotated, _ = self.accounts.generate_api_key(self.user["id"])
                rejected = self.get(browser, ROWS, rotated)
                self.assertEqual(rejected.status_code, 429)
                self.assertEqual(rejected.json()["error_code"], "rate_limited")
                self.assertGreater(int(rejected.headers["Retry-After"]), 0)
                self.assertEqual(self.get(browser, ROWS, other_key).status_code, 200)
        self.assertEqual(self.accounts.api_user(rotated)["used_today"], 1)
        self.assertEqual(self.accounts.api_user(other_key)["used_today"], 1)

    def test_minute_exemption_matches_username_and_preserves_daily_quota(self):
        exempt, _ = self.accounts.register("bulk-reader", PASSWORD)
        exempt_key, _ = self.accounts.generate_api_key(exempt["id"])
        self.accounts.set_dataset_grants("bulk-reader", ["daily"])
        self.accounts.set_daily_limit(self.user["id"], exempt["id"], 2)
        self.assertFalse(exempt["is_admin"])
        with patch.dict("os.environ", {"FINANCEDB_ACCOUNT_REQUESTS_PER_MINUTE": "1",
                                       "FINANCEDB_UNLIMITED_MINUTE_USERS": " , Bulk-Reader , another-reader, "}):
            with TestClient(self.app(), base_url=ORIGIN) as browser:
                self.assertEqual(self.get(browser, ROWS, exempt_key).status_code, 200)
                self.assertEqual(self.get(browser, ROWS, exempt_key).status_code, 200)
                daily = self.get(browser, ROWS, exempt_key)
                self.assertEqual(daily.status_code, 429)
                self.assertEqual(daily.json()["error_code"], "daily_quota_exceeded")
                self.assertEqual(daily.json()["message"], "今日查询额度已用完")
                self.assertGreater(int(daily.headers["Retry-After"]), 0)
                self.assertEqual(self.get(browser, ROWS).status_code, 200)
                minute = self.get(browser, ROWS)
                self.assertEqual(minute.status_code, 429)
                self.assertEqual(minute.json()["error_code"], "rate_limited")
                self.assertEqual(minute.json()["message"], "请求频率超限")
                self.assertGreater(int(minute.headers["Retry-After"]), 0)
        self.assertEqual(self.accounts.api_user(exempt_key)["used_today"], 2)
        self.assertEqual(self.accounts.api_user(self.key)["used_today"], 1)

    def test_minute_exemption_preserves_concurrent_request_cap(self):
        ready = Barrier(9, timeout=10)
        release = Event()

        def hold_query(policy):
            ready.wait()
            if not release.wait(timeout=10):
                raise AssertionError("test did not release the active queries")
            return {"datasets": []}

        path = "/v1/datasets"
        with patch.dict("os.environ", {"FINANCEDB_ACCOUNT_REQUESTS_PER_MINUTE": "1",
                                       "FINANCEDB_UNLIMITED_MINUTE_USERS": self.user["username"]}):
            app = self.app()
            with TestClient(app, base_url=ORIGIN) as browser:
                with patch.object(app.state.query, "datasets", side_effect=hold_query):
                    with ThreadPoolExecutor(max_workers=8) as pool:
                        calls = [pool.submit(self.get, browser, path) for _ in range(8)]
                        try:
                            ready.wait()
                            rejected = self.get(browser, path)
                            self.assertEqual(rejected.status_code, 429)
                            self.assertEqual(rejected.json()["error_code"], "concurrency_limited")
                            self.assertEqual(rejected.json()["message"], "此账户的并发请求已达上限")
                            self.assertEqual(rejected.headers["Retry-After"], "1")
                        finally:
                            release.set()
                        for call in calls:
                            self.assertEqual(call.result(timeout=10).status_code, 200)
                self.assertEqual(self.get(browser, path).status_code, 200)
        self.assertEqual(self.accounts.api_user(self.key)["used_today"], 9)

    def test_business_catalog_projection_and_csv(self):
        self.accounts.set_dataset_grants("reader", [item["id"] for item in grantable_datasets(self.profiles)])
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            listed = self.get(browser, "/v1/datasets")
            self.assertNotIn("tushare.pro", listed.text)
            catalog = listed.json()["datasets"]
            self.assertEqual({row["id"] for row in catalog},
                             {k for k, p in self.profiles.items() if p.get("public_enabled", True)})
            self.assertTrue(all("doc_url" not in row and "source_url" not in row for row in catalog))
            detail = self.get(browser, "/v1/datasets/daily")
            self.assertNotIn("tushare.pro", detail.text)
            self.assertNotIn("doc_url", detail.json())
            rows = self.get(browser, ROWS + "?limit=1")
            self.assertNotIn("tushare.pro", rows.text)
            for name in ("operation_state", "dataset_counts", "schema_versions"):
                self.assertEqual(self.get(browser, f"/v1/datasets/{name}/rows").status_code, 404)
            self.assertEqual(self.get(browser, "/v1/datasets/daily").json()["code_field"], "ts_code")
            self.assertEqual(self.get(browser, "/v1/datasets/us_daily").status_code, 200)
            filtered = self.get(browser, ROWS + "?fields=close,trade_date&limit=1")
            self.assertEqual(filtered.json()["fields"], ["close", "trade_date"])
            self.assertEqual(self.get(browser, ROWS + "?fields=operation_state").status_code, 422)
            csv = self.get(browser, ROWS + "?format=csv&fields=close,trade_date")
            self.assertEqual(csv.status_code, 200, csv.text)
            self.assertIn("11.3,20261124", csv.text)
            self.assertEqual(self.get(browser, ROWS + "?limit=1&limit=2").status_code, 422)
            self.assertEqual(self.get(browser, ROWS + "?unknown=1").status_code, 422)

    def test_dataset_grants_deny_by_default_and_limit_catalog_rows_and_csv(self):
        stranger, _ = self.accounts.register("stranger", PASSWORD, first_is_admin=False)
        key, _ = self.accounts.generate_api_key(stranger["id"])
        csv_path = ROWS + "?format=csv&fields=close,trade_date"
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            self.assertEqual(self.get(browser, "/v1/datasets", key).json(), {"datasets": []})
            for path in ("/v1/datasets/daily", ROWS, csv_path, "/v1/datasets/us_daily/rows"):
                denied = self.get(browser, path, key)
                self.assertEqual(denied.status_code, 403, path)
                body = denied.json()
                self.assertEqual(set(body), {"error_code", "message", "request_id"})
                self.assertEqual(body["error_code"], "dataset_forbidden")
                self.assertEqual(body["request_id"], denied.headers["X-Request-ID"])
                self.assertNotIn("20261124", denied.text)
            missing = self.get(browser, "/v1/datasets/no_such_dataset", key)
            self.assertEqual(missing.status_code, 404)
            self.assertEqual(missing.json()["error_code"], "dataset_not_found")
            self.assertEqual(self.get(browser, "/v1/datasets/operation_state/rows", key).status_code, 404)

            self.accounts.set_dataset_grants("stranger", ["daily", "cn_credit_curve"])
            listed = self.get(browser, "/v1/datasets", key).json()["datasets"]
            self.assertEqual({row["id"] for row in listed}, {"daily", "cn_credit_curve"})
            self.assertEqual(self.get(browser, "/v1/datasets/daily", key).status_code, 200)
            first = self.get(browser, ROWS + "?limit=1", key)
            self.assertEqual(first.status_code, 200, first.text)
            csv = self.get(browser, csv_path, key)
            self.assertEqual(csv.status_code, 200, csv.text)
            self.assertIn("11.3,20261124", csv.text)
            self.assertEqual(self.get(browser, "/v1/datasets/us_daily", key).status_code, 403)

            self.accounts.change_dataset_grants(["stranger"], ["daily"], revoke=True)
            next_page = ROWS + f"?limit=1&cursor={first.json()['next_cursor']}"
            self.assertEqual(self.get(browser, next_page, key).status_code, 403)
            self.assertEqual(self.get(browser, csv_path, key).status_code, 403)
            self.assertEqual([row["id"] for row in self.get(browser, "/v1/datasets", key).json()["datasets"]],
                             ["cn_credit_curve"])
            self.assertEqual(self.get(browser, "/v1/realtime", key).json()["datasets"], [])
        self.assertEqual(self.accounts.api_user(key)["used_today"], 16)

    def test_key_issued_on_website_is_accepted_by_separate_api(self):
        site = create_public_site("website", website_url=WEBSITE, docs_url=DOCS, api_url=ORIGIN,
                                  openapi=personal_openapi(ORIGIN), accounts_path=self.accounts_path)
        headers = {"Origin": WEBSITE}
        with TestClient(site, base_url=WEBSITE) as browser:
            result = browser.post("/auth/register", json={"username": "website-reader", "password": PASSWORD,
                                                         "accepted_license": True},
                                  headers=headers)
            self.assertEqual(result.status_code, 200, result.text)
            created = browser.post("/account/api-key", headers=headers)
            self.assertEqual(created.status_code, 200, created.text)
            key = created.json()["api_key"]
            with TestClient(self.app(), base_url=ORIGIN) as api:
                cookie = f"{SESSION_COOKIE}={browser.cookies[SESSION_COOKIE]}"
                self.assertEqual(api.get(ROWS, headers={"Cookie": cookie}).status_code, 401)
                self.assertEqual(self.get(api, ROWS, key).status_code, 403)
                self.accounts.set_dataset_grants("website-reader", ["daily"])
                self.assertEqual(self.get(api, ROWS, key).status_code, 200)
                self.assertEqual(browser.get("/auth/session").json()["user"]["used_today"], 2)
                self.assertEqual(browser.delete("/account/api-key", headers=headers).status_code, 200)
                self.assertEqual(self.get(api, ROWS, key).status_code, 401)

    def test_live_database_updates_are_visible_after_cache_expiry(self):
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            path = ROWS + "?code=000001.SZ&limit=1&fields=trade_date,close,open"
            with patch("financedb.public_query.monotonic", return_value=100) as clock:
                first = self.get(browser, path)
                self.assertEqual(first.status_code, 200, first.text)
                self.assertEqual(first.json()["rows"], [{"trade_date": "20261124", "close": "11.3", "open": "11"}])
                with closing(Store(self.database_url)) as store:
                    store.commit_partition(self.profile, "fixture-daily/latest", {}, [
                        {"ts_code": "000001.SZ", "trade_date": "20261125", "close": "12.4", "open": "12"},
                    ])
                self.assertEqual(self.get(browser, path).json()["rows"], first.json()["rows"])
                clock.return_value = 131
                current = self.get(browser, path)
                self.assertEqual(current.status_code, 200, current.text)
                self.assertEqual(current.json()["rows"], [{"trade_date": "20261125", "close": "12.4", "open": "12"}])
            metadata = self.get(browser, "/v1/datasets/daily").json()
            self.assertEqual((metadata["row_count"], metadata["max_date"]), (3, "2026-11-25"))

    def test_live_pagination_and_early_accounts_database_failure(self):
        accounts_backup = self.directory / "accounts-unavailable.sqlite3"
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            first = self.get(browser, ROWS + "?limit=1")
            self.assertEqual(first.status_code, 200, first.text)
            cursor = first.json()["next_cursor"]
            self.assertTrue(cursor)
            next_page = ROWS + f"?limit=1&cursor={cursor}"
            page = self.get(browser, next_page)
            self.assertEqual(page.status_code, 200, page.text)
            self.assertEqual(page.json()["rows"][0]["trade_date"], "20261123")
            self.accounts_path.rename(accounts_backup)
            try:
                self.assertEqual(self.get(browser, next_page).status_code, 503)
            finally:
                accounts_backup.rename(self.accounts_path)
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            self.assertEqual(self.get(browser, next_page).status_code, 409)

    def test_openapi_and_explicit_loopback_preview(self):
        doc = personal_openapi(ORIGIN)
        self.assertEqual(doc["servers"], [{"url": ORIGIN}])
        self.assertEqual(doc["components"]["securitySchemes"],
                         {"ApiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"}})
        for methods in doc["paths"].values():
            self.assertEqual(set(methods), {"get"})
            self.assertEqual(methods["get"]["security"], [{"ApiKey": []}])
        params = doc["paths"][ROWS.replace("daily", "{dataset_id}")]["get"]["parameters"]
        self.assertIn("limit", {item["name"] for item in params})
        self.assertIn("code", {item["name"] for item in params})
        rows_ok = doc["paths"]["/v1/datasets/{dataset_id}/rows"]["get"]["responses"]["200"]["description"]
        self.assertIn("日期窗口", rows_ok)
        limited = doc["paths"]["/v1/datasets"]["get"]["responses"]["429"]
        self.assertIn("rate_limited", limited["description"])
        self.assertIn("daily_quota_exceeded", limited["description"])
        self.assertIn("concurrency_limited", limited["description"])
        self.assertIn("limiter_saturated", limited["description"])
        self.assertIn("quota_exceeded", limited["description"])
        self.assertIn("Retry-After", limited["headers"])
        self.assertEqual(doc["paths"]["/v1/datasets"]["get"]["responses"]["403"]["description"].count("dataset_forbidden"), 1)
        self.assertIn("dataset_not_found", doc["paths"]["/v1/datasets/{dataset_id}"]["get"]["responses"]["404"]["description"])
        self.assertIn("daily_quota_exceeded", doc["paths"]["/v1/datasets"]["get"]["responses"]["429"]["content"]
                      ["application/json"]["schema"]["properties"]["error_code"]["enum"])
        here = "http://127.0.0.1:8772"
        with self.assertRaises(ValueError):
            self.app(origin=here)
        with TestClient(self.app(origin=here, preview=True), base_url=here, client=("127.0.0.1", 49000)) as browser:
            self.assertEqual(self.get(browser, ROWS).status_code, 200)
        with TestClient(self.app(origin=here, preview=True), base_url=here, client=("192.0.2.1", 49000)) as browser:
            self.assertEqual(self.get(browser, ROWS).status_code, 400)

    def test_limiter_table_full_uses_its_own_error_code(self):
        other, _ = self.accounts.register("second-reader", PASSWORD)
        other_key, _ = self.accounts.generate_api_key(other["id"])
        self.accounts.set_dataset_grants("second-reader", ["daily"])
        with patch("financedb.public_api.ATTEMPT_TABLE_LIMIT", 1):
            with TestClient(self.app(), base_url=ORIGIN) as browser:
                self.assertEqual(self.get(browser, "/v1/datasets").status_code, 200)
                rejected = self.get(browser, "/v1/datasets", other_key)
                self.assertEqual(rejected.status_code, 429)
                self.assertEqual(rejected.json()["error_code"], "limiter_saturated")
                self.assertEqual(rejected.json()["message"], "请求过多，请稍后重试")
                self.assertEqual(rejected.headers["Retry-After"], "60")

    def test_unfiltered_daily_rows_are_still_accepted(self):
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            page = self.get(browser, ROWS + "?limit=1")
            self.assertEqual(page.status_code, 200, page.text)
            self.assertEqual(page.json()["dataset_id"], "daily")

    def test_accounts_cannot_use_the_business_database_file(self):
        app = create_public_api(origin=ORIGIN, database_url=self.database_url, accounts_path=self.database_path)
        with self.assertRaisesRegex(ValueError, "账号库"):
            with TestClient(app, base_url=ORIGIN):
                pass
