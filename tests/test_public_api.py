from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb.catalog import load_profiles
from financedb.public_api import create_public_api, personal_openapi
from financedb.public_auth import PublicAuth, sign_headers
from financedb.storage import Store


ORIGIN = "https://api.example.test"
ROWS = "/v1/datasets/daily/rows"


class PublicApiTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.database_path = self.directory / "source.sqlite3"
        self.database_url = f"sqlite:///{self.database_path}"
        self.auth_path = self.directory / "auth.sqlite3"
        self.auth = PublicAuth(self.auth_path)
        self.auth.initialize()
        self.key_file = self.directory / "full.credentials.key"
        self.key_id = self.auth.issue(self.key_file, csv=True)["key_id"]
        self.profiles = load_profiles()
        self.profile = self.profiles["daily"]
        with closing(Store(self.database_url)) as store:
            store.initialize()
            store.commit_partition(self.profile, "fixture-daily", {}, [
                {"ts_code": "000001.SZ", "trade_date": "20261123", "close": "10.25", "open": "10.2"},
                {"ts_code": "000001.SZ", "trade_date": "20261124", "close": "11.3", "open": "11"},
            ])

    def app(self, *, origin=ORIGIN, preview=False):
        return create_public_api(origin=origin, database_url=self.database_url, auth_path=self.auth_path,
                                 preview=preview)

    def get(self, browser, path, key_file=None):
        url = str(browser.base_url).rstrip("/") + path
        return browser.get(url, headers=sign_headers(key_file or self.key_file, url))

    def test_signed_transport_cache_and_revocation_have_no_legacy_bypass(self):
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            self.assertEqual(browser.get("/healthz").status_code, 200)
            for path in ("/register", "/account/api-key", "/ops/state", "/docs", "/openapi.json"):
                self.assertEqual(browser.get(path).status_code, 404, path)
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                self.assertEqual(browser.request(method, ROWS).status_code, 405, method)
            self.assertEqual(browser.get(ROWS, headers={"X-API-Key": "raw"}).status_code, 401)
            self.assertEqual(browser.get(ROWS, headers={"Cookie": "financedb_session=legacy"}).status_code, 401)

            filters = ROWS + "?code=000001.SZ&limit=1&fields=ts_code,trade_date,close"
            signed = sign_headers(self.key_file, ORIGIN + filters)
            self.assertEqual(browser.get(filters + "&format=csv", headers=signed).status_code, 401)
            response = browser.get(filters, headers=signed)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["rows"], [{"ts_code": "000001.SZ", "trade_date": "20261124", "close": "11.3"}])
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            self.assertEqual(browser.get(filters, headers=signed).status_code, 401)
            again = self.get(browser, filters)
            self.assertEqual(response.json()["rows"], again.json()["rows"])
            self.assertNotEqual(again.headers["X-Request-ID"], response.headers["X-Request-ID"])
            self.auth.revoke(self.key_id)
            self.assertEqual(self.get(browser, filters).status_code, 401)

    def test_projection_signing_errors_and_csv_permissions(self):
        restricted = self.directory / "restricted.credentials.key"
        self.auth.issue(restricted, scopes={"daily": ["trade_date", "close"]})
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            catalog = self.get(browser, "/v1/datasets").json()["datasets"]
            self.assertEqual({row["id"] for row in catalog}, set(self.profiles))
            for name in ("operation_state", "dataset_counts", "schema_versions"):
                self.assertEqual(self.get(browser, f"/v1/datasets/{name}/rows").status_code, 404)
            self.assertEqual(self.get(browser, "/v1/datasets/daily", restricted).json()["code_field"], None)
            self.assertEqual(self.get(browser, "/v1/datasets/us_daily", restricted).status_code, 404)
            self.assertEqual(self.get(browser, ROWS + "?limit=1", restricted).json()["fields"], ["trade_date", "close"])
            self.assertEqual(self.get(browser, ROWS + "?fields=ts_code", restricted).status_code, 422)
            self.assertEqual(self.get(browser, ROWS + "?format=csv", restricted).status_code, 403)
            csv = self.get(browser, ROWS + "?format=csv")
            self.assertEqual(csv.status_code, 200, csv.text)
            self.assertIn("11.3", csv.text)
            self.assertEqual(self.get(browser, ROWS + "?limit=1&limit=2").status_code, 422)
            self.assertEqual(self.get(browser, ROWS + "?unknown=1").status_code, 422)
            headers = sign_headers(self.key_file, ORIGIN + ROWS)
            duplicate = [*headers.items(), ("Signature", headers["Signature"])]
            self.assertEqual(browser.get(ROWS, headers=duplicate).status_code, 401)
            self.assertEqual(browser.get("http://api.example.test" + ROWS, headers=headers).status_code, 400)
            self.assertEqual(browser.get("https://other.example.test" + ROWS, headers=headers).status_code, 400)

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

    def test_live_pagination_and_early_auth_failure(self):
        auth_backup = self.directory / "auth-unavailable.sqlite3"
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            first = self.get(browser, ROWS + "?limit=1")
            self.assertEqual(first.status_code, 200, first.text)
            cursor = first.json()["next_cursor"]
            self.assertTrue(cursor)
            next_page = ROWS + f"?limit=1&cursor={cursor}"
            page = self.get(browser, next_page)
            self.assertEqual(page.status_code, 200, page.text)
            self.assertEqual(page.json()["rows"][0]["trade_date"], "20261123")
            self.auth_path.rename(auth_backup)
            try:
                self.assertEqual(self.get(browser, next_page).status_code, 503)
            finally:
                auth_backup.rename(self.auth_path)
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            self.assertEqual(self.get(browser, next_page).status_code, 409)

    def test_openapi_and_explicit_loopback_preview(self):
        doc = personal_openapi(ORIGIN)
        self.assertEqual(doc["servers"], [{"url": ORIGIN}])
        params = doc["paths"][ROWS.replace("daily", "{dataset_id}")]["get"]["parameters"]
        self.assertTrue({"Signature", "Signature-Input", "limit"} <= {item["name"] for item in params})
        here = "http://127.0.0.1:8772"
        with self.assertRaises(ValueError):
            self.app(origin=here)
        with TestClient(self.app(origin=here, preview=True), base_url=here, client=("127.0.0.1", 49000)) as browser:
            self.assertEqual(self.get(browser, ROWS).status_code, 200)
        with TestClient(self.app(origin=here, preview=True), base_url=here, client=("192.0.2.1", 49000)) as browser:
            self.assertEqual(self.get(browser, ROWS).status_code, 400)

    def test_auth_state_cannot_use_the_business_database_file(self):
        app = create_public_api(origin=ORIGIN, database_url=self.database_url, auth_path=self.database_path)
        with self.assertRaisesRegex(ValueError, "鉴权状态库"):
            with TestClient(app, base_url=ORIGIN):
                pass
