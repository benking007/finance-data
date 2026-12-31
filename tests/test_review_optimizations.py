"""Review follow-ups: coverage, identity, recheck, as-of, and Tushare penetration."""

from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
import unittest

from fastapi.testclient import TestClient

from financedb.accounts import Accounts
from financedb.catalog import load_profiles
from financedb.coverage import day_coverage, table_coverage
from financedb.date_recheck import confirm_phrase, preview, recheck
from financedb.fund_identity import roles_from_rows
from financedb.public_api import create_public_api
from financedb.public_query import PublicQuery
from financedb.realtime_query import RealtimeQuery
from financedb.storage import Store
from financedb.web import fields_for


PASSWORD = "fixture-public-password"
API = "https://api.example.test"


class CoverageAndIdentityTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.profiles = load_profiles()

    def test_fund_nav_table_max_date_is_not_full_coverage(self):
        nav = self.profiles["fund_nav"]
        self.store.commit_partition(nav, "nav-a", {}, [
            {"ts_code": "000001.OF", "nav_date": "20261218", "ann_date": "20261218", "unit_nav": "1.1"},
            {"ts_code": "000002.OF", "nav_date": "20261217", "ann_date": "20261217", "unit_nav": "1.2"},
        ])
        coverage = table_coverage(self.store, "fund_nav", today=date(2026, 12, 19))
        self.assertEqual(coverage["max_date"], "2026-12-18")
        self.assertTrue(coverage["staggered"])
        self.assertLess(coverage["coverage_ratio"], 1)
        self.assertFalse(coverage["updated"])
        day = day_coverage(self.store, "fund_nav", date(2026, 12, 18))
        self.assertEqual(day["missing"], 1)
        self.assertIn("000002.OF", day["missing_codes"])

    def test_invalid_master_row_does_not_block_later_valid_code(self):
        roles = roles_from_rows([
            {"ts_code": "000001.XX", "market": "O", "fund_type": "股票型"},
            {"ts_code": "000001.OF", "market": "O", "fund_type": "股票型"},
        ])
        self.assertEqual(roles["000001"], ("000001.OF", "股票型"))

    def test_catalog_marks_keyless_undated_and_point_in_time(self):
        self.assertTrue(self.profiles["us_basic"]["keyless"])
        self.assertIn("按整行存储", self.profiles["us_basic"]["description"])
        for dataset_id in ("index_member_all", "us_basic", "report_rc"):
            self.assertEqual(self.profiles[dataset_id]["key"], [])
            self.assertIn("公开读取返回全部并存行", self.profiles[dataset_id]["description"])
        self.assertFalse(self.profiles["fx_obasic"]["date_query"])
        self.assertEqual(self.profiles["fund_nav"]["point_in_time"], "as_reported")
        self.assertTrue(self.profiles["fund_nav"]["staggered_disclosure"])
        self.assertEqual(self.profiles["cn_cfets_valuation"]["title"], "中国货币网每日估值子集（第 1 页）")
        fields = {item["name"]: item for item in fields_for(self.profiles["daily"])}
        self.assertEqual(fields["pct_chg"]["unit"], "%")
        self.assertEqual(fields["amount"]["unit"], "千元")


class RecheckAndAsOfTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.profiles = load_profiles()
        self.nav = self.profiles["fund_nav"]
        self.store.commit_partition(self.nav, "nav-day", {"nav_date": "20261218", "market": "O"}, [
            {"ts_code": "000001.OF", "nav_date": "20261218", "ann_date": "20261219", "unit_nav": "1.3"},
            {"ts_code": "000001.OF", "nav_date": "20261218", "ann_date": "20261218", "unit_nav": "1.2"},
        ])

    def test_recheck_keeps_rows_and_forgets_checkpoints(self):
        plan = preview(self.store, self.nav, date(2026, 12, 18), date(2026, 12, 18))
        self.assertEqual(plan["confirm_phrase"], confirm_phrase("fund_nav", date(2026, 12, 18), date(2026, 12, 18)))
        from financedb.targets import WORKBENCH_JOB
        token = WORKBENCH_JOB.set(True)
        try:
            result = recheck(self.store, self.nav, plan, self.profiles)
        finally:
            WORKBENCH_JOB.reset(token)
        self.assertGreaterEqual(result["partitions_reset"], 1)
        self.assertEqual(self.store.row_count("fund_nav"), 2)
        self.assertFalse(self.store.partition_done("fund_nav", "nav-day"))

    def test_as_of_filters_later_announcements(self):
        rows = self.store.query_rows(self.nav, code="000001.OF", as_of=date(2026, 12, 18))["rows"]
        self.assertEqual([row["unit_nav"] for row in rows], ["1.2"])

    def test_as_of_excludes_empty_announcement_and_reads_revisions(self):
        self.store.commit_partition(self.nav, "nav-blank", {"nav_date": "20261218", "market": "O"}, [
            {"ts_code": "000002.OF", "nav_date": "20261218", "ann_date": "", "unit_nav": "9.9"},
        ])
        blank = self.store.query_rows(self.nav, code="000002.OF", as_of=date(2026, 12, 18))["rows"]
        self.assertEqual(blank, [])
        income = self.profiles["income"]
        newer = {"ts_code": "000001.SZ", "end_date": "20260930", "report_type": "1", "comp_type": "1",
                 "f_ann_date": "20261031", "revenue": "248.13"}
        older = newer | {"f_ann_date": "20261030", "revenue": "200.10"}
        self.store.commit_partition(income, "income-new", {}, [newer])
        self.store.commit_partition(income, "income-old", {}, [older])
        current = self.store.query_rows(income, code="000001.SZ")["rows"]
        self.assertEqual(current[0]["revenue"], "248.13")
        visible = self.store.query_rows(income, code="000001.SZ", as_of=date(2026, 10, 30))["rows"]
        self.assertEqual(visible[0]["revenue"], "200.1")
        self.store.commit_partition(self.profiles["us_basic"], "us-basic", {}, [
            {"ts_code": "REUSE", "exchange": "NASDAQ", "list_date": "19920406", "list_status": "D"},
            {"ts_code": "REUSE", "exchange": "NYSE", "list_date": "20080313", "list_status": "L"},
        ])
        reused = self.store.query_rows(self.profiles["us_basic"], code="REUSE")["rows"]
        self.assertEqual(len(reused), 2)
        hidden = self.store.query_rows(income, code="000001.SZ", as_of=date(2026, 10, 29))["rows"]
        self.assertEqual(hidden, [])


class PublicRealtimePermissionTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database_url = f"sqlite:///{directory / 'realtime.sqlite3'}"
        self.accounts_path = directory / "accounts.sqlite3"
        self.accounts = Accounts(self.accounts_path)
        user, _ = self.accounts.register("realtime-reader", PASSWORD)
        self.user_id = user["id"]
        self.key, _ = self.accounts.generate_api_key(user["id"])
        self.header = {"X-API-Key": self.key}
        store = Store(self.database_url)
        self.addCleanup(store.close)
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
                                                    "TUSHARE_TOKEN": "test-server-token"}))

    def quote(self, code):
        now = datetime.now(timezone.utc).isoformat()
        return {"ts_code": code, "close": 10.4, "source_time": now, "collected_at": now}

    def test_default_public_read_does_not_call_tushare(self):
        self.snapshot.return_value = {"600000.SH": self.quote("600000.SH")}
        app = create_public_api(origin=API, database_url=self.database_url, accounts_path=self.accounts_path)
        with TestClient(app, base_url=API) as browser:
            response = browser.get("/v1/realtime/rt_k", headers=self.header, params={"codes": "600000.SH"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["rows"][0]["source_layer"], "platform")
        self.direct.assert_not_called()

    def test_admin_can_enable_tushare_penetration_for_one_user(self):
        admin, _ = self.accounts.register("site-admin", PASSWORD)
        self.accounts.promote_user("site-admin")
        self.accounts.set_user_tushare_realtime(admin["id"], self.user_id, True)
        self.direct.return_value = {"600000.SH": self.quote("600000.SH")}
        app = create_public_api(origin=API, database_url=self.database_url, accounts_path=self.accounts_path)
        with TestClient(app, base_url=API) as browser:
            response = browser.get("/v1/realtime/rt_k", headers=self.header, params={"codes": "600000.SH"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["rows"][0]["source_layer"], "tushare")
        self.direct.assert_called()


class PublicCatalogCoverageTest(unittest.TestCase):
    def test_dataset_detail_includes_units_and_coverage_fields(self):
        store = Store("sqlite://")
        self.addCleanup(store.close)
        store.initialize()
        query = PublicQuery(store, load_profiles(), b"x" * 32)
        policy = Mock(scopes=None, csv=True)
        detail = query.dataset("daily", policy)
        units = {field["name"]: field.get("unit") for field in detail["fields"]}
        self.assertEqual(units["amount"], "千元")
        self.assertEqual(detail["point_in_time"], "latest")
        self.assertIn("最新入库值", detail["point_in_time_note"])
        self.assertIn("complete_date", detail)
        self.assertIn("coverage_ratio", detail)
        self.assertIn("updated", detail)
        nav = query.dataset("fund_nav", policy)
        self.assertTrue(nav["staggered"])
        self.assertEqual(nav["coverage_basis"], "code")
        basic = query.dataset("us_basic", policy)
        self.assertTrue(basic["coexistence"])
        self.assertIn("并存行", basic["read_policy"])


class DashboardStaggeredRefreshTest(unittest.TestCase):
    def test_incomplete_coverage_does_not_advance_on_table_max_date(self):
        from financedb.dashboard import DashboardService

        service = DashboardService.__new__(DashboardService)
        service.catalog = {"fund_nav": {"staggered": True, "max_date": "2026-12-18", "complete_date": None}}
        service.clock = lambda: 1
        state = {}
        service.cache = type("Cache", (), {
            "set_state": lambda self, key, **kwargs: state.update(kwargs),
            "last_day": lambda self, key: "2026-12-17",
        })()
        spec = type("Spec", (), {"dataset": "fund_nav", "key": "nav:demo"})()
        DashboardService._sync(service, spec)
        self.assertIn("覆盖尚未完整", state.get("error", ""))
        self.assertIsNone(state.get("seen_max"))
