from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient

from financedb.catalog import load_profiles
from financedb.public_api import create_public_api, personal_openapi
from financedb.public_auth import PublicAuth, sign_headers
from financedb.storage import Store
from financedb.transfer import build_release


ORIGIN = "https://api.example.test"
ROWS = "/v1/datasets/daily/rows"
DAILY_FIELDS = ["ts_code", "trade_date", "close"]


class PublicApiTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.url("source.sqlite3")
        self.release = self.url("release.sqlite3")
        self.auth_path = self.directory / "auth.sqlite3"
        self.auth = PublicAuth(self.auth_path)
        self.auth.initialize()
        self.key_file = self.directory / "full.credentials.key"
        self.key_id = self.auth.issue(self.key_file, csv=True)["key_id"]
        self.profile = load_profiles()["daily"]
        with closing(Store(self.source)) as store:
            store.initialize()
            store.commit_partition(self.profile, "fixture-daily", {}, [
                {"ts_code": "000001.SZ", "trade_date": "20261123", "close": "10.25", "open": "10.2"},
                {"ts_code": "000001.SZ", "trade_date": "20261124", "close": "11.3", "open": "11"},
            ])
        build_release(self.source, self.release, {"daily": DAILY_FIELDS})

    def url(self, name):
        return f"sqlite:///{self.directory / name}"

    def app(self, *, origin=ORIGIN, release=None, previous=None, preview=False):
        return create_public_api(origin=origin, release_url=release or self.release, auth_path=self.auth_path,
                                 source_url=self.source, previous_url=previous, preview=preview)

    def get(self, browser, path, key_file=None):
        url = str(browser.base_url).rstrip("/") + path
        return browser.get(url, headers=sign_headers(key_file or self.key_file, url))

    def test_signed_transport_cache_and_revocation_have_no_legacy_bypass(self):
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            self.assertEqual(browser.get("/healthz").status_code, 200)
            for path in ("/register", "/account/api-key", "/ops/state", "/docs", "/openapi.json"):
                self.assertEqual(browser.get(path).status_code, 404, path)
            self.assertEqual(browser.get(ROWS, headers={"X-API-Key": "raw"}).status_code, 401)
            self.assertEqual(browser.get(ROWS, headers={"Cookie": "financedb_session=legacy"}).status_code, 401)

            filters = ROWS + "?code=000001.SZ&limit=1"
            signed = sign_headers(self.key_file, ORIGIN + filters)
            self.assertEqual(browser.get(filters + "&format=csv", headers=signed).status_code, 401)
            response = browser.get(filters, headers=signed)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["rows"], [{"ts_code": "000001.SZ", "trade_date": "20261124", "close": "11.3"}])
            self.assertTrue(response.headers["X-Data-Version"])
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            self.assertEqual(browser.get(filters, headers=signed).status_code, 401)
            again = self.get(browser, filters)
            self.assertEqual(response.json(), again.json())
            self.assertNotEqual(again.headers["X-Request-ID"], response.headers["X-Request-ID"])
            self.auth.revoke(self.key_id)
            self.assertEqual(self.get(browser, filters).status_code, 401)

    def test_projection_signing_errors_and_csv_permissions(self):
        restricted = self.directory / "restricted.credentials.key"
        self.auth.issue(restricted, scopes={"daily": ["trade_date", "close"]})
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            self.assertEqual(self.get(browser, "/v1/datasets").json()["datasets"][0]["id"], "daily")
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

    def test_previous_version_pagination_and_early_auth_failure(self):
        with TestClient(self.app(), base_url=ORIGIN) as browser:
            first = self.get(browser, ROWS + "?limit=1")
        cursor = first.json()["next_cursor"]
        self.assertTrue(cursor)
        version = first.headers["X-Data-Version"]
        next_page = ROWS + f"?limit=1&cursor={cursor}"
        new_release = self.url("new-release.sqlite3")
        build_release(self.source, new_release, {"daily": DAILY_FIELDS})
        with TestClient(self.app(release=new_release, previous=self.release), base_url=ORIGIN) as browser:
            self.assertNotEqual(self.get(browser, ROWS).headers["X-Data-Version"], version)
            page = self.get(browser, next_page)
            self.assertEqual(page.status_code, 200, page.text)
            self.assertEqual(page.headers["X-Data-Version"], version)
            self.assertEqual(page.json()["rows"][0]["trade_date"], "20261123")
            self.auth_path.rename(self.directory / "auth-unavailable.sqlite3")
            self.assertEqual(self.get(browser, next_page).status_code, 503)
        self.directory.joinpath("auth-unavailable.sqlite3").rename(self.auth_path)
        with TestClient(self.app(release=new_release), base_url=ORIGIN) as browser:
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

    def test_private_store_cannot_be_used_as_release(self):
        with self.assertRaisesRegex(ValueError, "采集库分离"):
            with TestClient(self.app(release=self.source), base_url=ORIGIN):
                pass
