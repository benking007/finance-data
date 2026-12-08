from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from financedb.accounts import (
    AccountConflict, AccountForbidden, AccountNotFound, Accounts, InvalidCredentials, QuotaExceeded, SESSION_SECONDS,
    SHANGHAI,
)


PASSWORD = "fixture-strong-password-for-accounts"


class AccountsTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "accounts.sqlite3"
        self.accounts = Accounts(self.path)

    def test_password_and_sessions_are_persistent_and_hashed(self):
        now = datetime(2026, 11, 25, 10, tzinfo=SHANGHAI)
        with patch("financedb.accounts._now", return_value=now):
            first, token = self.accounts.register("First.Admin", PASSWORD)
            second, _ = self.accounts.register("Reader-A", PASSWORD)
            self.assertTrue(first["is_admin"])
            self.assertFalse(second["is_admin"])
            self.assertEqual(second["daily_limit"], 3000)
            with self.assertRaises(AccountConflict):
                self.accounts.register("FIRST.ADMIN", PASSWORD)
            with self.assertRaises(InvalidCredentials):
                self.accounts.login("first.admin", "10-or-more-but-wrong")
            fresh = Accounts(self.path)
            self.assertEqual(fresh.session_user(token), first)
            user, other_token = fresh.login("FIRST.Admin", PASSWORD)
            self.assertEqual(user, first)
            self.assertNotEqual(other_token, token)
            fresh.logout(token)
            self.assertIsNone(self.accounts.session_user(token))
            with sqlite3.connect(self.path) as conn:
                password_proofs = conn.execute("SELECT password_hash, password_salt FROM account_users ORDER BY id").fetchall()
                stored_sessions = [row[0] for row in conn.execute("SELECT token_hash FROM account_sessions")]
            self.assertNotEqual(password_proofs[0], password_proofs[1])
            self.assertNotIn(PASSWORD.encode(), self.path.read_bytes())
            self.assertNotIn(other_token.encode(), stored_sessions)
        with patch("financedb.accounts._now", return_value=now + timedelta(seconds=SESSION_SECONDS)):
            self.assertIsNone(self.accounts.session_user(other_token))

    def test_key_rotation_and_shared_quota_reset_at_beijing_midnight(self):
        now = datetime(2026, 11, 25, 23, 59, 58, tzinfo=SHANGHAI)
        with patch("financedb.accounts._now", return_value=now):
            admin, _ = self.accounts.register("admin", PASSWORD)
            reader, token = self.accounts.register("reader", PASSWORD)
            with self.assertRaises(AccountForbidden):
                self.accounts.list_users(reader["id"])
            with self.assertRaises(AccountForbidden):
                self.accounts.set_daily_limit(reader["id"], admin["id"], 2)
            self.accounts.set_daily_limit(admin["id"], reader["id"], 2)
            key, user = self.accounts.generate_api_key(reader["id"])
            self.assertTrue(user["has_api_key"])
            self.assertNotIn(key, str(user))
            self.assertNotIn(key.encode(), self.path.read_bytes())
            self.assertEqual(self.accounts.api_user(key)["used_today"], 0)
            self.assertEqual(self.accounts.api_user(key, consume=True)["used_today"], 1)
            other_key, user = self.accounts.generate_api_key(reader["id"])
            self.assertIsNone(self.accounts.api_user(key, consume=True))
            self.assertEqual(user["used_today"], 1)
            self.assertEqual(self.accounts.session_user(token, consume=True)["remaining_today"], 0)
            with self.assertRaises(QuotaExceeded) as over_limit:
                self.accounts.api_user(other_key, consume=True)
            self.assertEqual(over_limit.exception.retry_after, 2)

        with patch("financedb.accounts._now", return_value=now + timedelta(seconds=2)):
            self.assertEqual(self.accounts.api_user(other_key)["quota_date"], "2026-11-26")
            self.assertEqual(self.accounts.session_user(token)["used_today"], 0)
            self.assertEqual(self.accounts.api_user(other_key, consume=True)["remaining_today"], 1)
            self.accounts.set_daily_limit(admin["id"], reader["id"], 0)
            with self.assertRaises(QuotaExceeded):
                self.accounts.session_user(token, consume=True)
            summary = self.accounts.list_users(admin["id"])[1]
            self.assertEqual(summary["daily_limit"], 0)
            self.assertEqual(summary["used_today"], 1)

    def test_concurrent_registration_and_quota_consumption(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            registered = list(pool.map(lambda index: Accounts(self.path).register(f"user{index}", PASSWORD), range(5)))
            self.assertEqual(sum(user["is_admin"] for user, _ in registered), 1)
            admin = next(user for user, _ in registered if user["is_admin"])
            member, session = next((user, token) for user, token in registered if not user["is_admin"])
            self.accounts.set_daily_limit(admin["id"], member["id"], 5)
            key, _ = self.accounts.generate_api_key(member["id"])

            def request(index):
                try:
                    if index % 2:
                        self.accounts.api_user(key, consume=True)
                    else:
                        self.accounts.session_user(session, consume=True)
                except QuotaExceeded:
                    return False
                return True

            self.assertEqual(sum(pool.map(request, range(18))), 5)
        self.assertEqual(self.accounts.session_user(session)["used_today"], 5)

    def test_public_registration_and_key_revocation(self):
        reader, token = self.accounts.register("reader", PASSWORD, first_is_admin=False)
        self.assertFalse(reader["is_admin"])
        with self.assertRaises(AccountNotFound):
            self.accounts.promote_user("unregistered")
        self.assertTrue(self.accounts.promote_user(" READER ")["is_admin"])
        self.assertTrue(self.accounts.session_user(token)["is_admin"])
        key, _ = self.accounts.generate_api_key(reader["id"])
        self.accounts.api_user(key, consume=True)
        revoked = self.accounts.revoke_api_key(reader["id"])
        self.assertFalse(revoked["has_api_key"])
        self.assertEqual(revoked["used_today"], 1)
        self.assertIsNone(self.accounts.api_user(key))

    def test_existing_account_store_gains_empty_dataset_grants(self):
        legacy = self.path.parent / "legacy-accounts.sqlite3"
        with sqlite3.connect(legacy) as conn:
            conn.execute("""
                CREATE TABLE account_users (
                    id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash BLOB NOT NULL,
                    password_salt BLOB NOT NULL, is_admin INTEGER NOT NULL CHECK (is_admin IN (0, 1)),
                    daily_limit INTEGER NOT NULL CHECK (daily_limit >= 0), quota_date TEXT NOT NULL DEFAULT '',
                    daily_used INTEGER NOT NULL DEFAULT 0, api_key_hash BLOB UNIQUE, api_key_suffix TEXT
                )
            """)
            conn.execute("CREATE TABLE account_sessions (token_hash BLOB PRIMARY KEY NOT NULL, "
                         "user_id INTEGER NOT NULL REFERENCES account_users (id) ON DELETE CASCADE, "
                         "expires_at INTEGER NOT NULL)")
            conn.execute("INSERT INTO account_users (username, password_hash, password_salt, is_admin, daily_limit) "
                         "VALUES ('veteran', x'00', x'00', 0, 3000)")
        accounts = Accounts(legacy)
        self.assertEqual(accounts.dataset_grants("veteran"), [])
        self.assertEqual(accounts.granted_datasets(1), frozenset())
        self.assertEqual(accounts.grant_summaries(),
                         [{"username": "veteran", "is_admin": False, "has_api_key": False, "dataset_count": 0}])

        self.assertEqual(accounts.set_dataset_grants(" Veteran ", ["income", "daily", "daily"]), ["daily", "income"])
        accounts.register("second", PASSWORD, first_is_admin=False)
        changed = accounts.change_dataset_grants(["veteran", "second"], ["fund_nav", "daily"])
        self.assertEqual(changed, {"veteran": ["daily", "fund_nav", "income"], "second": ["daily", "fund_nav"]})
        revoked = accounts.change_dataset_grants(["veteran"], ["daily", "unknown"], revoke=True)
        self.assertEqual(revoked, {"veteran": ["fund_nav", "income"]})
        self.assertEqual(Accounts(legacy).granted_datasets(1), frozenset({"fund_nav", "income"}))
        with self.assertRaises(AccountNotFound):
            accounts.set_dataset_grants("missing", ["daily"])
        with self.assertRaises(ValueError):
            accounts.set_dataset_grants("veteran", [""])
        with sqlite3.connect(legacy) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("DELETE FROM account_users WHERE username = 'veteran'")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM account_dataset_grants").fetchone()[0], 2)

    def test_admin_reads_and_replaces_grants_by_user_id(self):
        admin, _ = self.accounts.register("site-admin", PASSWORD)
        member, _ = self.accounts.register("member", PASSWORD)
        self.assertEqual(self.accounts.user_dataset_grants(admin["id"], member["id"]), ("member", []))
        self.assertEqual(self.accounts.set_user_dataset_grants(admin["id"], member["id"], ["rt_precious", "daily", "daily"]),
                         ("member", ["daily", "rt_precious"]))
        self.assertEqual(self.accounts.grant_counts(admin["id"]), {member["id"]: 2})
        self.assertEqual(self.accounts.set_user_dataset_grants(admin["id"], member["id"], ["daily"]), ("member", ["daily"]))
        self.assertEqual(self.accounts.granted_datasets(member["id"]), frozenset({"daily"}))
        for call in (lambda: self.accounts.user_dataset_grants(member["id"], member["id"]),
                     lambda: self.accounts.set_user_dataset_grants(member["id"], member["id"], ["income"]),
                     lambda: self.accounts.grant_counts(member["id"])):
            with self.assertRaises(AccountForbidden):
                call()
        with self.assertRaises(AccountNotFound):
            self.accounts.set_user_dataset_grants(admin["id"], 999999, ["daily"])
        with self.assertRaises(ValueError):
            self.accounts.set_user_dataset_grants(admin["id"], member["id"], [""])
        self.assertEqual(self.accounts.dataset_grants("member"), ["daily"])

    def test_account_store_uses_wal_and_rejects_business_database_untouched(self):
        with sqlite3.connect(self.path) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")

        other = self.path.parent / "business.sqlite3"
        with sqlite3.connect(other) as conn:
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.execute("CREATE TABLE schema_versions (version INTEGER PRIMARY KEY)")
        with self.assertRaisesRegex(ValueError, "独立的 SQLite 文件"):
            Accounts(other)
        with sqlite3.connect(other) as conn:
            other_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(other_mode.lower(), "delete")
