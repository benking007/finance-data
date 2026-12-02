from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import stat
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from financedb.public_auth import PublicAuth, PublicAuthError, SHANGHAI, normalize_authority, sign_headers


TIME = int(datetime(2026, 12, 2, 23, 59, 30, tzinfo=SHANGHAI).timestamp())
URL = "https://API.example.test:443/v1/datasets/us_adjfactor/rows?code=AAC.U%21AA&limit=2"


class PublicAuthTest(TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.directory = Path(temporary)
        self.auth = PublicAuth(self.directory / "auth.sqlite3")
        self.auth.initialize()
        self.key_file = self.directory / "integration.json"

    def issue(self, **options):
        with patch("financedb.public_auth.time.time", return_value=TIME):
            return self.auth.issue(self.key_file, **options)

    def authenticate(self, headers, *, url=URL, now=TIME, auth=None):
        parsed = urlsplit(url)
        store = auth or self.auth
        return store.authenticate(
            "GET", parsed.netloc, parsed.path.encode("ascii"), parsed.query.encode("ascii"),
            headers["Signature-Input"], headers["Signature"], scheme=parsed.scheme, now=now,
        )

    def test_lifecycle_stores_public_key_only_and_protects_output_file(self):
        issued = self.issue(scopes={"daily": ["ts_code", "close"], "fund_nav": None}, csv=True)
        self.assertEqual(stat.S_IMODE(self.key_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.auth.path.stat().st_mode), 0o600)
        key_file = json.loads(self.key_file.read_text())
        self.assertEqual(key_file["key_id"], issued["key_id"])
        self.assertNotIn("private_key", issued)
        self.assertEqual(self.auth.list_keys(), [issued])
        self.assertNotIn(key_file["private_key"].encode(), self.auth.path.read_bytes())

        original = self.key_file.read_bytes()
        with self.assertRaises(FileExistsError):
            self.issue()
        self.assertEqual(self.key_file.read_bytes(), original)
        self.assertEqual(self.auth.list_keys(), [issued])

        policy = self.authenticate(sign_headers(self.key_file, URL, now=TIME))
        self.assertEqual(policy.scopes, {"daily": ("ts_code", "close"), "fund_nav": None})
        self.assertTrue(policy.csv)
        self.assertEqual(policy.key_id, issued["key_id"])
        self.assertEqual(self.auth.revoke(issued["key_id"]), self.auth.list_keys()[0])
        self.assertIsNotNone(self.auth.list_keys()[0]["revoked_at"])
        with self.assertRaises(PublicAuthError) as revoked:
            self.authenticate(sign_headers(self.key_file, URL, now=TIME))
        self.assertEqual(revoked.exception.status, 401)

    def test_signature_covers_exact_percent_encoding_and_https_authority(self):
        issued = self.issue()
        headers = sign_headers(self.key_file, URL, now=TIME, nonce="AAAAAAAAAAAAAAAAAAAAAA")
        params = (
            f'("@method" "@authority" "@path" "@query");created={TIME};expires={TIME + 60}'
            f';nonce="AAAAAAAAAAAAAAAAAAAAAA";keyid="{issued["key_id"]}";alg="ed25519"'
        )
        self.assertEqual(headers["Signature-Input"], f"fdb={params}")
        expected_base = "\n".join((
            '"@method": GET',
            '"@authority": api.example.test',
            '"@path": /v1/datasets/us_adjfactor/rows',
            '"@query": ?code=AAC.U%21AA&limit=2',
            f'"@signature-params": {params}',
        )).encode("ascii")
        connection = self.enterContext(closing(sqlite3.connect(self.auth.path)))
        public = connection.execute("SELECT public_key FROM public_api_keys").fetchone()[0]
        signature = b64decode(headers["Signature"].removeprefix("fdb=:").removesuffix(":"))
        Ed25519PublicKey.from_public_bytes(public).verify(signature, expected_base)

        for changed in (URL.replace("%21", "!"), URL.replace("limit=2", "limit=1"),
                        URL.replace("API.example.test", "second.example.test"), URL.replace("/rows", "")):
            with self.subTest(url=changed), self.assertRaises(PublicAuthError) as invalid:
                self.authenticate(headers, url=changed)
            self.assertEqual(invalid.exception.status, 401)
        self.assertEqual(self.authenticate(headers).key_id, issued["key_id"])
        with self.assertRaises(PublicAuthError) as replay:
            self.authenticate(headers, auth=PublicAuth(self.auth.path))
        self.assertEqual(replay.exception.status, 401)

    def test_failed_private_key_write_rolls_back_issuance(self):
        with patch("financedb.public_auth.os.fsync", side_effect=OSError("test failed key write")):
            with self.assertRaises(OSError):
                self.issue()
        self.assertFalse(self.key_file.exists())
        self.assertEqual(self.auth.list_keys(), [])
        self.issue()
        self.assertTrue(self.key_file.is_file())

    def test_one_use_is_atomic_across_database_connections(self):
        issued = self.issue()
        headers = sign_headers(self.key_file, URL, now=TIME)

        def try_request():
            try:
                return self.authenticate(headers, auth=PublicAuth(self.auth.path)).key_id
            except PublicAuthError as error:
                return error.status

        with ThreadPoolExecutor(max_workers=4) as executor:
            self.assertCountEqual(executor.map(lambda _: try_request(), range(4)), [issued["key_id"], 401, 401, 401])

    def test_quota_is_shared_and_resets_on_shanghai_day_boundary(self):
        self.issue(per_minute=1, per_day=1)
        self.authenticate(sign_headers(self.key_file, URL, now=TIME))
        with self.assertRaises(PublicAuthError) as day:
            self.authenticate(sign_headers(self.key_file, URL, now=TIME))
        self.assertEqual((day.exception.status, day.exception.retry_after), (429, 30))

        midnight = TIME + 30
        with self.assertRaises(PublicAuthError) as minute:
            self.authenticate(sign_headers(self.key_file, URL, now=midnight), now=midnight)
        self.assertEqual((minute.exception.status, minute.exception.retry_after), (429, 30))
        self.authenticate(sign_headers(self.key_file, URL, now=TIME + 60), now=TIME + 60)

    def test_expired_future_and_pre_issue_signatures_are_rejected(self):
        self.issue()
        for stamp, received in ((TIME, TIME + 60), (TIME + 31, TIME), (TIME - 31, TIME - 30)):
            with self.subTest(stamp=stamp, received=received), self.assertRaises(PublicAuthError) as error:
                self.authenticate(sign_headers(self.key_file, URL, now=stamp), now=received)
            self.assertEqual(error.exception.status, 401)
        fresh = sign_headers(self.key_file, URL, now=TIME + 30)
        self.authenticate(fresh)
        self.authenticate(sign_headers(self.key_file, URL, now=TIME + 60), now=TIME + 60)
        with self.assertRaises(PublicAuthError) as unavailable:
            self.authenticate(sign_headers(self.key_file, URL, now=TIME + 58), now=TIME + 59)
        self.assertEqual(unavailable.exception.status, 503)

    def test_plain_http_signing_is_limited_to_loopback(self):
        metadata = self.issue()
        for url in ("http://example.test/v1/datasets", "https://local@example.test/v1/datasets",
                    "https://example.test/v1/datasets#fragment", "https://example.test/\nno"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                sign_headers(self.key_file, url, now=TIME)
        for origin in ("http://127.0.0.1:80", "http://localhost:8772", "http://[::1]:443"):
            with self.subTest(origin=origin):
                url = origin + "/v1/datasets"
                signed = sign_headers(self.key_file, url, now=TIME)
                self.assertEqual(self.authenticate(signed, url=url).key_id, metadata["key_id"])
        self.assertEqual(normalize_authority("[::1]:443"), "[::1]")
        self.assertEqual(normalize_authority("[::1]:443", scheme="http"), "[::1]:443")
        self.key_file.chmod(0o644)
        with self.assertRaises(ValueError):
            sign_headers(self.key_file, URL, now=TIME)

    def test_state_is_isolated_and_missing_storage_fails_closed(self):
        self.issue()
        secret = self.auth.cursor_secret()
        self.assertEqual(PublicAuth(self.auth.path).cursor_secret(), secret)
        headers = sign_headers(self.key_file, URL, now=TIME)
        self.auth.path.rename(self.directory / "moved.sqlite3")
        with self.assertRaises(PublicAuthError) as unavailable:
            self.authenticate(headers)
        self.assertEqual(unavailable.exception.status, 503)
        self.assertFalse(self.auth.path.exists())
        self.auth.path.touch(mode=0o600)
        conn = sqlite3.connect(self.auth.path)
        try:
            conn.execute("CREATE TABLE account_users (id INTEGER PRIMARY KEY)")
        finally:
            conn.close()
        with self.assertRaises(ValueError):
            self.auth.initialize()
