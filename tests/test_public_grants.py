from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from financedb.__main__ import main
from financedb.accounts import Accounts
from financedb.catalog import load_profiles
from financedb.public_api import create_public_api
from financedb.storage import Store
from financedb.web import create_app, grantable_datasets


OPS = "http://127.0.0.1:8765"
API = "https://api.example.test"
ADMIN = {"username": "ops-admin", "password": "fixture-admin-password"}
MEMBER = {"username": "ops-reader", "password": "fixture-reader-password"}
PASSWORD = "fixture-public-password"


class PublicGrantsTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.database_url = f"sqlite:///{self.directory / 'finance.sqlite3'}"
        with closing(Store(self.database_url)) as store:
            store.initialize()
            store.commit_partition(load_profiles()["daily"], "fixture-daily", {}, [
                {"ts_code": "000001.SZ", "trade_date": "20261124", "close": "11.3"},
            ])
        self.public_path = self.directory / "public-accounts.sqlite3"
        self.public = Accounts(self.public_path)
        reader, _ = self.public.register("reader", PASSWORD, first_is_admin=False)
        self.key, _ = self.public.generate_api_key(reader["id"])
        self.public.register("analyst", PASSWORD, first_is_admin=False)
        self.ops = self.enterContext(TestClient(
            create_app(self.database_url, accounts_path=self.directory / "ops-accounts.sqlite3",
                       public_accounts=self.public_path),
            base_url=OPS, headers={"Origin": OPS}, client=("127.0.0.1", 49000),
        ))

    def login(self, account):
        response = self.ops.post("/auth/register", json=account)
        self.assertEqual(response.status_code, 200, response.text)

    def test_admin_edits_grants_by_username_and_public_api_follows(self):
        self.login(ADMIN)
        overview = self.ops.get("/ops/public-grants")
        self.assertEqual(overview.status_code, 200, overview.text)
        self.assertEqual([user["username"] for user in overview.json()["users"]], ["analyst", "reader"])
        self.assertTrue(all(user["dataset_count"] == 0 for user in overview.json()["users"]))
        catalog = overview.json()["datasets"]
        self.assertEqual(catalog, grantable_datasets(load_profiles()))
        official = [item["id"] for item in catalog if item["category"] == "官方公开数据"]
        self.assertTrue(official)
        self.assertEqual(self.ops.get("/ops/public-grants/READER").json(), {"username": "reader", "datasets": []})

        api = self.enterContext(TestClient(create_public_api(origin=API, database_url=self.database_url,
                                                             accounts_path=self.public_path), base_url=API))
        headers = {"X-API-Key": self.key}
        self.assertEqual(api.get("/v1/datasets/daily/rows", headers=headers).status_code, 403)

        saved = self.ops.put("/ops/public-grants/reader", json={"datasets": ["daily", *official]})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["datasets"], sorted({"daily", *official}))
        self.assertEqual(api.get("/v1/datasets/daily/rows", headers=headers).status_code, 200)
        listed = {row["id"] for row in api.get("/v1/datasets", headers=headers).json()["datasets"]}
        self.assertEqual(listed, {"daily", *official})
        counts = {user["username"]: user["dataset_count"] for user in self.ops.get("/ops/public-grants").json()["users"]}
        self.assertEqual(counts, {"analyst": 0, "reader": len(official) + 1})

        cleared = self.ops.put("/ops/public-grants/reader", json={"datasets": official})
        self.assertNotIn("daily", cleared.json()["datasets"])
        self.assertEqual(api.get("/v1/datasets/daily/rows?format=csv", headers=headers).status_code, 403)

        self.assertEqual(self.ops.put("/ops/public-grants/nobody", json={"datasets": []}).status_code, 404)
        self.assertEqual(self.ops.put("/ops/public-grants/reader", json={"datasets": ["operation_state"]}).status_code, 422)
        self.assertEqual(self.ops.put("/ops/public-grants/reader", json={"datasets": "daily"}).status_code, 422)
        self.assertEqual(self.ops.put("/ops/public-grants/reader", json={"datasets": ["daily"]},
                                      headers={"Origin": "https://evil.example"}).status_code, 403)
        self.assertEqual(self.public.dataset_grants("reader"), sorted(official))

    def test_only_operations_admins_can_view_or_change_grants(self):
        self.assertEqual(self.ops.get("/ops/public-grants").status_code, 401)
        self.assertEqual(self.ops.put("/ops/public-grants/reader", json={"datasets": ["daily"]}).status_code, 401)
        self.login(ADMIN)
        self.ops.post("/auth/logout")
        self.login(MEMBER)
        for response in (self.ops.get("/ops/public-grants"), self.ops.get("/ops/public-grants/reader"),
                         self.ops.put("/ops/public-grants/reader", json={"datasets": ["daily"]})):
            self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.public.dataset_grants("reader"), [])

    def test_cli_grants_categories_to_all_users_and_revokes(self):
        official = sorted(item["id"] for item in grantable_datasets(load_profiles())
                          if item["category"] == "官方公开数据")

        def run(*arguments):
            output = io.StringIO()
            with patch.dict("os.environ", {"FINANCEDB_PUBLIC_ACCOUNTS_PATH": str(self.public_path)}), \
                    patch.object(sys, "argv", ["financedb", "public-grant", *arguments]), redirect_stdout(output):
                self.assertEqual(main(), 0)
            return json.loads(output.getvalue())

        result = run("--all-users", "--category", "官方公开数据", "--dataset", "daily")
        self.assertEqual(result["reader"]["datasets"], sorted({"daily", *official}))
        self.assertEqual(result["analyst"]["dataset_count"], len(official) + 1)
        self.assertEqual(run("analyst", "--dataset", "daily", "--revoke")["analyst"]["datasets"], official)
        self.assertEqual(run("reader", "--list")["reader"]["dataset_count"], len(official) + 1)
        with patch.dict("os.environ", {"FINANCEDB_PUBLIC_ACCOUNTS_PATH": str(self.public_path)}), \
                patch.object(sys, "argv", ["financedb", "public-grant", "reader", "--dataset", "operation_state"]), \
                redirect_stdout(io.StringIO()), patch("sys.stderr", io.StringIO()):
            self.assertNotEqual(main(), 0)
        self.assertEqual(self.public.dataset_grants("analyst"), official)

        everything = set(run("analyst", "--all-datasets")["analyst"]["datasets"])
        self.assertFalse({"rt_precious", "gold_cross_spread"} & everything)
        named = run("analyst", "--dataset", "rt_precious", "--dataset", "gold_cross_spread")["analyst"]["datasets"]
        self.assertTrue({"rt_precious", "gold_cross_spread"} <= set(named))
        cleared = run("analyst", "--all-datasets", "--revoke")["analyst"]["datasets"]
        self.assertEqual(cleared, [])


if __name__ == "__main__":
    unittest.main()
