import os
import ssl
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

from financedb.catalog import load_profiles
from financedb.ops import JobManager
from financedb.storage import Store, mysql_timeouts
from financedb.targets import DatabaseTargets, MysqlSettings, open_mysql_store
from financedb.web import create_app, parse_trusted_proxies, resolve_client_ip


ADMIN = {"username": "proxy-admin", "password": "fixture-admin-strong-pass"}
MEMBER = {"username": "proxy-member", "password": "fixture-member-strong-pass"}
ROW = {"ts_code": "000001.SZ", "trade_date": "20261124", "open": "10.25", "close": "11.02", "amount": "12003.12"}


class P1FixesTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.accounts_path = Path(self.temp.name) / "accounts.sqlite3"
        self.database_url = f"sqlite:///{Path(self.temp.name) / 'private.sqlite3'}"
        env = patch.dict(os.environ, {"FINANCEDB_ACCOUNTS_PATH": str(self.accounts_path)})
        env.start()
        self.addCleanup(env.stop)

    def test_reverse_proxy_rate_limit_isolates_forwarded_ips_and_prevents_spoofing(self):
        origin = "https://finance.example.test"
        with patch.dict(os.environ, {"FINANCEDB_SITE_ORIGIN": origin}):
            app = create_app(self.database_url)
            with TestClient(app, base_url=origin, client=("127.0.0.1", 51000)) as proxy_client:
                reg = proxy_client.post(
                    "/auth/register", json=ADMIN,
                    headers={"Origin": origin, "X-Forwarded-For": "198.51.100.10"},
                )
                self.assertEqual(reg.status_code, 200, reg.text)
                proxy_client.post("/auth/logout", headers={"Origin": origin, "X-Forwarded-For": "198.51.100.10"})

                wrong = {"username": ADMIN["username"], "password": "wrong-password-12345"}
                for _ in range(12):
                    res = proxy_client.post(
                        "/auth/login", json=wrong,
                        headers={"Origin": origin, "X-Forwarded-For": "203.0.113.99"},
                    )
                    self.assertEqual(res.status_code, 401)

                self.assertEqual(
                    proxy_client.post(
                        "/auth/login", json=wrong,
                        headers={"Origin": origin, "X-Forwarded-For": "203.0.113.99"},
                    ).status_code,
                    429,
                )
                # Spoofing a fake left-most X-Forwarded-For entry cannot bypass the proxy-appended right-most IP.
                self.assertEqual(
                    proxy_client.post(
                        "/auth/login", json=wrong,
                        headers={"Origin": origin, "X-Forwarded-For": "192.0.2.77, 203.0.113.99"},
                    ).status_code,
                    429,
                )
                # Legitimate user at a different IP is NOT locked out.
                ok = proxy_client.post(
                    "/auth/login", json=ADMIN,
                    headers={"Origin": origin, "X-Forwarded-For": "198.51.100.10"},
                )
                self.assertEqual(ok.status_code, 200, ok.text)

    def test_reverse_proxy_without_forwarded_headers_isolates_login_by_account(self):
        origin = "https://finance.example.test"
        with patch.dict(os.environ, {"FINANCEDB_SITE_ORIGIN": origin}):
            app = create_app(self.database_url)
            with TestClient(app, base_url=origin, client=("127.0.0.1", 51001)) as proxy_client:
                self.assertEqual(proxy_client.post("/auth/register", json=ADMIN, headers={"Origin": origin}).status_code, 200)
                self.assertEqual(proxy_client.post("/auth/register", json=MEMBER, headers={"Origin": origin}).status_code, 200)
                proxy_client.post("/auth/logout", headers={"Origin": origin})

                for _ in range(12):
                    res = proxy_client.post(
                        "/auth/login",
                        json={"username": MEMBER["username"], "password": "wrong-password-12345"},
                        headers={"Origin": origin},
                    )
                    self.assertEqual(res.status_code, 401)

                self.assertEqual(
                    proxy_client.post(
                        "/auth/login",
                        json={"username": MEMBER["username"], "password": "wrong-password-12345"},
                        headers={"Origin": origin},
                    ).status_code,
                    429,
                )
                self.assertEqual(
                    proxy_client.post("/auth/login", json=ADMIN, headers={"Origin": origin}).status_code,
                    200,
                )

    def test_untrusted_peer_ignores_forwarded_headers(self):
        proxies = parse_trusted_proxies("10.0.0.0/8", default_loopback=False)
        fake_request = MagicMock()
        fake_request.client.host = "192.0.2.55"
        fake_request.headers = {"x-forwarded-for": "198.51.100.1", "x-real-ip": "198.51.100.2"}
        self.assertEqual(resolve_client_ip(fake_request, proxies), ("192.0.2.55", False))

    def test_mysql_tls_cli_forwarding_and_configurable_timeouts(self):
        settings = MysqlSettings.from_url(make_url("mysql+pymysql://collector:secret@127.0.0.1:3306/finance?ssl=true"))
        self.assertTrue(settings.tls)
        disabled = MysqlSettings.from_url(make_url("mysql+pymysql://collector:secret@127.0.0.1:3306/finance?ssl=false"))
        self.assertFalse(disabled.tls)

        default_url = settings.url("secret")
        self.assertEqual(default_url.query["connect_timeout"], "10")
        self.assertEqual(default_url.query["read_timeout"], "120")
        self.assertEqual(default_url.query["write_timeout"], "120")

        with patch.dict(os.environ, {"FINANCEDB_MYSQL_READ_TIMEOUT": "300", "FINANCEDB_MYSQL_WRITE_TIMEOUT": "240"}):
            custom = settings.url("secret")
            self.assertEqual((custom.query["read_timeout"], custom.query["write_timeout"]), ("300", "240"))
        with patch.dict(os.environ, {"FINANCEDB_MYSQL_READ_TIMEOUT": "0"}):
            with self.assertRaises(ValueError):
                mysql_timeouts()

        observed_calls = []

        def fake_open(url, *, verify_tls=False, create_missing=False, pool_options=None):
            observed_calls.append((url, verify_tls, create_missing))
            store = Store("sqlite://")
            store.initialize()
            return store

        with patch("financedb.targets.open_mysql_store", side_effect=fake_open), \
                patch("financedb.targets.DEFAULT_DATABASE_URL", self.database_url):
            targets = DatabaseTargets("mysql+pymysql://collector:secret@127.0.0.1:3306/finance?ssl=true")
            self.addCleanup(targets.close)
            self.assertEqual(len(observed_calls), 1)
            self.assertTrue(observed_calls[0][1])

        captured_stores = []

        def fake_store_factory(url, pool_options=None):
            mock_store = MagicMock()
            mock_store.url = url
            mock_store.engine = MagicMock()
            mock_store.engines = (mock_store.engine, MagicMock())
            captured_stores.append(mock_store)
            return mock_store

        with patch("financedb.targets.Store", side_effect=fake_store_factory), \
                patch("financedb.targets._initialize_private"), \
                patch("financedb.targets.event.listen") as listen_mock:
            open_mysql_store(make_url("mysql+pymysql://collector:secret@127.0.0.1:3306/finance?ssl=true"), verify_tls=True)
            self.assertNotIn("ssl", captured_stores[0].url.query)
            self.assertEqual([call.args[0] for call in listen_mock.call_args_list], list(captured_stores[0].engines))
            callback = listen_mock.call_args[0][2]
            params = {}
            callback(None, None, (), params)
            self.assertIsInstance(params["ssl"], ssl.SSLContext)

            ca_params = {"ssl": {"ca": "/etc/ssl/custom-ca.pem"}}
            callback(None, None, (), ca_params)
            self.assertEqual(ca_params["ssl"]["ca"], "/etc/ssl/custom-ca.pem")
            self.assertTrue(ca_params["ssl"]["check_hostname"])

    def test_target_switch_defers_pool_dispose_until_inflight_query_completes(self):
        profile = load_profiles()["daily"]
        mysql_cfg = {
            "host": "127.0.0.1", "port": 3306, "database": "finance",
            "username": "collector", "password": "fixture-mysql-password",
        }

        def open_simulated_mysql(url, **kwargs):
            store = Store("sqlite://")
            store.initialize()
            store.commit_partition(profile, "remote-p1", {}, [ROW])
            return store

        manager = JobManager(self.database_url)
        self.addCleanup(manager.close)

        with patch("financedb.targets.open_mysql_store", side_effect=open_simulated_mysql):
            manager.initialize_target(kind="mysql", mysql=mysql_cfg)
            remote_store = manager.query_store()
            disposed = Event()
            original_dispose = remote_store.engine.dispose

            def tracked_dispose(*args, **kwargs):
                disposed.set()
                return original_dispose(*args, **kwargs)

            remote_store.engine.dispose = tracked_dispose

            borrowed = Event()
            allow_finish = Event()

            def inflight_reader():
                with manager.borrow_store() as borrowed_store:
                    borrowed.set()
                    self.assertTrue(allow_finish.wait(5))
                    return borrowed_store.query_rows(profile)["rows"]

            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(inflight_reader)
                self.assertTrue(borrowed.wait(5))

                state = manager.initialize_target(kind="sqlite")
                self.assertEqual(state["kind"], "sqlite")
                self.assertFalse(disposed.is_set(), "Pool must not be disposed while an in-flight reader holds a lease")
                self.assertEqual(manager.query_store().query_rows(profile)["rows"], [])

                allow_finish.set()
                rows = future.result(timeout=5)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["close"], "11.02")
                self.assertTrue(disposed.is_set(), "Pool must be disposed immediately once the last lease exits")

            with self.assertRaises(RuntimeError):
                with remote_store.borrow():
                    pass


if __name__ == "__main__":
    unittest.main()
