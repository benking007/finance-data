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
from financedb.public_api import personal_openapi
from financedb.public_site import create_public_site
from financedb.web import create_app, grantable_datasets


OPS = "http://127.0.0.1:8765"
WEBSITE = "https://www.example.test"
DOCS = "https://docs.example.test"
API = "https://api.example.test"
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
        self.reader, _ = self.public.register("reader", PASSWORD, first_is_admin=False)
        self.key, _ = self.public.generate_api_key(self.reader["id"])
        self.analyst, _ = self.public.register("analyst", PASSWORD, first_is_admin=False)
        self.site = self.enterContext(TestClient(
            create_public_site("website", website_url=WEBSITE, docs_url=DOCS, api_url=API,
                               openapi=personal_openapi(API), accounts_path=self.public_path),
            base_url=WEBSITE, headers={"Origin": WEBSITE},
        ))

    def login(self, username, *, admin=False):
        response = self.site.post("/auth/register", json={"username": username, "password": PASSWORD,
                                                         "accepted_license": True})
        self.assertEqual(response.status_code, 200, response.text)
        if admin:
            self.public.promote_user(username)

    def grants_path(self, user):
        return f"/auth/admin/users/{user['id']}/datasets"

    def test_site_admin_manages_grants_per_user_and_public_api_follows(self):
        self.login("site-admin", admin=True)
        self.assertTrue(self.site.get("/auth/session").json()["dataset_grants"])
        self.assertEqual(self.site.get("/admin/users").status_code, 200)
        users = {user["username"]: user for user in self.site.get("/auth/admin/users").json()["users"]}
        self.assertEqual({name: user["dataset_count"] for name, user in users.items()},
                         {"reader": 0, "analyst": 0, "site-admin": 0})
        catalog = self.site.get("/auth/admin/datasets").json()["datasets"]
        self.assertEqual(catalog, grantable_datasets(load_profiles()))
        restricted = [item["id"] for item in catalog if item.get("restricted")]
        self.assertEqual(restricted, ["rt_precious", "gold_cross_spread", "rt_global_idx", "rt_us_k", "rt_global_quote",
                                      "rt_sector_flow", "rt_market_flow", "rt_sw_participation"])
        official = [item["id"] for item in catalog if item["category"] == "官方公开数据"]
        self.assertTrue(official)
        self.assertEqual(self.site.get(self.grants_path(self.reader)).json(),
                         {"user_id": self.reader["id"], "username": "reader", "datasets": []})

        api = self.enterContext(TestClient(create_public_api(origin=API, database_url=self.database_url,
                                                             accounts_path=self.public_path), base_url=API))
        headers = {"X-API-Key": self.key}
        self.assertEqual(api.get("/v1/datasets/daily/rows", headers=headers).status_code, 403)
        self.assertEqual(api.get("/v1/realtime", headers=headers).json()["datasets"], [])

        everything = ["daily", "rt_precious", "gold_cross_spread", *official]
        saved = self.site.put(self.grants_path(self.reader), json={"datasets": everything})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["datasets"], sorted(set(everything)))
        self.assertEqual(api.get("/v1/datasets/daily/rows", headers=headers).status_code, 200)
        listed = {row["id"] for row in api.get("/v1/datasets", headers=headers).json()["datasets"]}
        self.assertEqual(listed, {"daily", *official})
        realtime = {row["id"] for row in api.get("/v1/realtime", headers=headers).json()["datasets"]}
        self.assertEqual(realtime, {"rt_precious", "gold_cross_spread"})
        counts = {user["username"]: user["dataset_count"] for user in self.site.get("/auth/admin/users").json()["users"]}
        self.assertEqual(counts, {"reader": len(set(everything)), "analyst": 0, "site-admin": 0})

        revoked = self.site.put(self.grants_path(self.reader), json={"datasets": official})
        self.assertEqual(revoked.json()["datasets"], sorted(official))
        self.assertEqual(api.get("/v1/datasets/daily/rows?format=csv", headers=headers).status_code, 403)
        self.assertEqual(api.get("/v1/realtime", headers=headers).json()["datasets"], [])
        self.assertEqual(api.get("/v1/realtime/rt_precious?codes=XAU", headers=headers).status_code, 403)

        self.assertEqual(self.site.put("/auth/admin/users/999999/datasets", json={"datasets": []}).status_code, 404)
        self.assertEqual(self.site.get("/auth/admin/users/999999/datasets").status_code, 404)
        self.assertEqual(self.site.put(self.grants_path(self.reader), json={"datasets": ["operation_state"]}).status_code, 422)
        self.assertEqual(self.site.put(self.grants_path(self.reader), json={"datasets": "daily"}).status_code, 422)
        self.assertEqual(self.site.put(self.grants_path(self.reader), content="{}",
                                       headers={"Content-Type": "text/plain"}).status_code, 415)
        self.assertEqual(self.site.put(self.grants_path(self.reader), json={"datasets": ["daily"]},
                                       headers={"Origin": "https://evil.example"}).status_code, 403)
        self.assertEqual(self.public.dataset_grants("reader"), sorted(official))
        self.assertEqual(self.public.dataset_grants("analyst"), [])

    def test_only_site_admins_can_view_or_change_grants(self):
        paths = ("/auth/admin/datasets", self.grants_path(self.reader))
        for path in paths:
            self.assertEqual(self.site.get(path).status_code, 401)
        self.assertEqual(self.site.put(self.grants_path(self.reader), json={"datasets": ["daily"]}).status_code, 401)
        self.login("plain-member")
        for response in (*(self.site.get(path) for path in paths),
                         self.site.put(self.grants_path(self.reader), json={"datasets": ["daily"]})):
            self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.public.dataset_grants("reader"), [])

    def test_operations_workbench_no_longer_manages_public_grants(self):
        ops = self.enterContext(TestClient(
            create_app(self.database_url, accounts_path=self.directory / "ops-accounts.sqlite3"),
            base_url=OPS, headers={"Origin": OPS}, client=("127.0.0.1", 49000),
        ))
        self.assertEqual(ops.post("/auth/register", json={"username": "ops-admin", "password": PASSWORD}).status_code, 200)
        self.assertNotIn("dataset_grants", ops.get("/auth/session").json())
        for response in (ops.get("/ops/public-grants"), ops.get("/ops/public-grants/reader"),
                         ops.put("/ops/public-grants/reader", json={"datasets": ["daily"]})):
            self.assertIn(response.status_code, {404, 405}, response.text)
        self.assertNotIn("grants", ops.get("/operations").text)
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
        self.assertFalse({"rt_precious", "gold_cross_spread", "rt_global_idx", "rt_us_k"} & everything)
        named = run("analyst", "--dataset", "rt_precious", "--dataset", "gold_cross_spread")["analyst"]["datasets"]
        self.assertTrue({"rt_precious", "gold_cross_spread"} <= set(named))
        cleared = run("analyst", "--all-datasets", "--revoke")["analyst"]["datasets"]
        self.assertEqual(cleared, [])


if __name__ == "__main__":
    unittest.main()
