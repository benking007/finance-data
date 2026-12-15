"""cn_rmb_credit code migration and the hb_labor_ss retirement. Temporary SQLite only."""

from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import sleep
import json
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

import unittest.mock

from financedb import code_migrations
from financedb.catalog import CATALOG_DIR, load_profiles
from financedb.fin_data_import import map_snapshot
from financedb.official_next import parse_credit_text
from financedb.ops import JobManager, runnable
from financedb.storage import Store, dataset_counts
from financedb.targets import WORKBENCH_JOB, WorkbenchOnly
from financedb.web import create_app


ORIGIN = "http://127.0.0.1:8765"
HEADERS = {"Origin": ORIGIN}
MIGRATION = "cn_rmb_credit_fin_data_codes"

# Every row of the 2026 PBOC table in pypdf layout form, with made-up numbers.
LABELS = [
    "一、各项存款 Total Deposits",
    "（一）境内存款 Domestic Deposits",
    "1.住户存款 Deposits of Households",
    "（1）活期存款 Demand  Deposits",
    "（2）定期及其他存款 Time  & Other Deposits",
    "2.非金融企业存款 Deposits of Non-financial Enterprises",
    "（1）活期存款 Demand  Deposits",
    "（2）定期及其他存款 Time  & Other Deposits",
    "\u3000\u3000\u3000\u30003.机关团体存款 Deposits of Government Departments & Organizations",
    "\u3000\u3000\u3000\u30004.财政性存款 Fiscal Deposits",
    "5.非银行业金融机构存款 Deposits of Non-banking Financial Institutions",
    "（二）境外存款 Overseas Deposits",
    "二、金融债券 Financial Bonds",
    "三、流通中货币 Currency in Circulation",
    "四、对国际金融机构负债 Liabilities to International Financial Institutions",
    "五、其他  Other Items",
    "资金来源总计 Total Funds Sources",
    "一、各项贷款 Total Loans",
    "（一）境内贷款 Domestic Loans",
    "1.住户贷款 Loans to Households",
    "（1）短期贷款 Short-term  Loans",
    "消费贷款 Consumption Loans",
    "\u3000\u3000经营贷款 Operating Loans",
    "\u3000\u3000（2） 中长期贷款 Mid & Long-term  Loans",
    "消费贷款 Consumption Loans",
    "\u3000\u3000经营贷款 Operating Loans",
    "2.企（事）业单位贷款 Loans to Non-financial Enterprises and Government Departments & Organizations",
    "（1）短期贷款 Short-term Loans",
    "（2）中长期贷款 Mid & Long-term Loans",
    "（3）票据融资 Paper Financing",
    "（4）融资租赁 Financial Leases",
    "（5）各项垫款 Total Advances",
    "3.非银行业金融机构贷款 Loans to Non-banking Financial Organizations",
    "（二）境外贷款 Overseas Loans",
    "二、债券投资 Portfolio Investments",
    "三、股权及其他投资 Shares and Other Investments",
    "四、黄金占款 Position for Bullion Purchase",
    "五、中央银行外汇占款Foreign Exchange",
    "六、在国际金融机构资产 Assets with International Financial Institutions",
    "资金运用总计 Total Funds Uses",
]
FULL_TABLE = "\n".join([
    "金融机构人民币信贷收支表",
    "Unit:100 Million Yuan",
    "   项目 Item        2026.01   2026.02   2026.03",
    "来源方项目\xa0Funds\xa0Sources",
    *[f"        {label.replace(' ', chr(0xa0))}        {index + 100}.5     {index + 200}" for index, label in enumerate(LABELS[:17])],
    "运用方项目\xa0Funds\xa0Uses",
    *[f"        {label.replace(' ', chr(0xa0))}        {index + 300}.5     {index + 400}" for index, label in enumerate(LABELS[17:])],
    "注：1.本表机构包括中国人民银行。",
])


def credit(code, day, value, name=None):
    return {"item_code": code, "item_name": name or code, "period_end": day, "value": value,
            "unit": "亿元", "source": "中国人民银行"}


def stored(store):
    return {(row["item_code"], row["period_end"]): row for row in store.scan_rows(
        "cn_rmb_credit", ["item_code", "item_name", "period_end", "value", "unit", "source"])}


class CreditMappingTest(unittest.TestCase):
    def test_mapping_covers_every_row_the_parser_writes_in_fin_data_order(self):
        migration = code_migrations.load_migrations()[MIGRATION]
        parsed = parse_credit_text(FULL_TABLE)
        order = list(dict.fromkeys(row["item_code"] for row in parsed))
        names = {row["item_code"]: row["item_name"] for row in parsed}
        self.assertEqual(len(order), 40)
        self.assertEqual([entry["code"] for entry in migration["mapping"]], order)
        self.assertEqual({entry["code"]: entry["name"] for entry in migration["mapping"]}, names)
        legacy = [entry["legacy"] for entry in migration["mapping"]]
        self.assertEqual(len(set(legacy)), 40)
        self.assertEqual(len({entry["fin_data_code"] for entry in migration["mapping"]}), 40)
        self.assertEqual(migration["by_legacy"]["住户活期存款"], ("各项存款/境内存款/住户存款/活期存款", "活期存款"))
        self.assertEqual(migration["by_legacy"]["其他资金来源"], ("其他", "其他"))
        self.assertEqual(sum(entry["legacy"] != entry["code"] for entry in migration["mapping"]), 28)

    def test_catalog_rejects_mappings_that_are_not_one_to_one(self):
        payload = json.loads((CATALOG_DIR / "code_migrations.json").read_text(encoding="utf-8"))
        mapping = payload["migrations"][0]["mapping"]
        with TemporaryDirectory() as directory:
            for broken in (mapping + [mapping[3] | {"legacy": "另一个"}],
                           mapping + [mapping[3] | {"code": "新代码", "legacy": mapping[3]["legacy"]}],
                           [mapping[1] | {"legacy": "各项存款/境内存款/住户存款"}, mapping[2]]):
                Path(directory, "code_migrations.json").write_text(json.dumps(
                    {"migrations": [payload["migrations"][0] | {"mapping": broken}]}, ensure_ascii=False), encoding="utf-8")
                with self.subTest(len(broken)), unittest.mock.patch("financedb.code_migrations.CATALOG_DIR", Path(directory)):
                    with self.assertRaises(ValueError):
                        code_migrations.load_migrations()

    def test_fin_data_import_writes_path_codes_and_keeps_unknown_names(self):
        payload = lambda name: json.dumps({"indName": name, "endDt": "2024-02-29", "dataVal": 5})
        snapshot = {
            "us_macro_monthly": [], "gold_cot_weekly": [],
            "open_supplementary_batch": [{"batch_id": "credit", "product_id": 199, "scope_kind": "indicator",
                                          "scope_key": "all", "window_start": "2024-02-01",
                                          "window_end": "2024-02-29", "recorded_at": 1}],
            "open_supplementary_fact": [
                {"batch_id": "credit", "record_key": name, "event_date": "2024-02-29", "payload_json": payload(name)}
                for name in ("住户 活期存款", "其他资金来源", "资金运用总计", "未知行名")],
        }
        rows = {row["item_code"]: row for row in map_snapshot(snapshot)[0]["cn_rmb_credit"]}
        self.assertEqual(rows["各项存款/境内存款/住户存款/活期存款"]["item_name"], "活期存款")
        self.assertEqual(rows["其他"]["item_name"], "其他")
        self.assertEqual(rows["资金运用总计"]["item_name"], "资金运用总计")
        self.assertEqual(rows["未知行名"]["item_name"], "未知行名")
        self.assertEqual(len(rows), 4)


class CreditMigrationTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = temp.name
        self.url = f"sqlite:///{Path(temp.name, 'finance.sqlite3')}"
        self.profile = load_profiles()["cn_rmb_credit"]
        self.migration = code_migrations.load_migrations()[MIGRATION]

    def seed(self, store):
        store.initialize()
        store.apply_business_rows(self.profile, [
            credit("住户活期存款", "2024-01-31", "40"),
            credit("住户活期存款", "2024-02-29", "41"),
            credit("住户活期存款", "2026-01-31", "50"),
            credit("其他资金来源", "2024-01-31", "7"),
            credit("其他资金来源", "2026-01-31", "8"),
            credit("各项存款", "2024-01-31", "300"),
            credit("旧解析器的行名TotalDeposits", "2023-12-31", "1"),
            credit("各项存款/境内存款/住户存款/活期存款", "2026-01-31", "50", "活期存款"),
            credit("其他", "2026-01-31", "9", "其他"),
        ])

    def test_preview_reads_only_and_counts_mapping_conflicts_and_unmapped_codes(self):
        store = Store(self.url)
        self.addCleanup(store.close)
        self.seed(store)
        before = stored(store)
        plan = code_migrations.preview(store, self.migration)
        self.assertEqual(stored(store), before)
        self.assertEqual((plan["rows"], plan["pending_rows"], plan["current_rows"]), (9, 5, 3))
        self.assertEqual((plan["legacy_codes"], plan["mapping_size"]), (2, 40))
        self.assertEqual((plan["conflicts"], plan["conflicts_differing"]), (2, 1))
        self.assertEqual(plan["unmapped"], [{"code": "旧解析器的行名TotalDeposits", "rows": 1, "min_date": "2023-12-31",
                                             "max_date": "2023-12-31", "names": ["旧解析器的行名TotalDeposits"]}])
        self.assertEqual(plan["conflict_samples"], [{"old_code": "其他资金来源", "new_code": "其他", "date": "2026-01-31",
                                                     "fields": ["value"], "old": {"value": "8"}, "kept": {"value": "9"}}])
        self.assertEqual(code_migrations.preview(store, self.migration)["fingerprint"], plan["fingerprint"])

    def test_apply_moves_codes_keeps_new_rows_on_conflict_and_is_idempotent(self):
        store = Store(self.url)
        self.addCleanup(store.close)
        self.seed(store)
        progress = code_migrations.apply(store, self.migration, code_migrations.preview(store, self.migration))
        self.assertEqual((progress["processed"], progress["moved"], progress["dropped"], progress["dropped_differing"]),
                         (2, 3, 2, 1))
        rows = stored(store)
        self.assertEqual(sorted(rows), sorted([
            ("各项存款", "2024-01-31"), ("旧解析器的行名TotalDeposits", "2023-12-31"),
            ("各项存款/境内存款/住户存款/活期存款", "2024-01-31"), ("各项存款/境内存款/住户存款/活期存款", "2024-02-29"),
            ("各项存款/境内存款/住户存款/活期存款", "2026-01-31"), ("其他", "2024-01-31"), ("其他", "2026-01-31"),
        ]))
        self.assertEqual(rows[("各项存款/境内存款/住户存款/活期存款", "2024-02-29")]["item_name"], "活期存款")
        self.assertEqual(rows[("其他", "2026-01-31")]["value"], "9")
        self.assertEqual(rows[("其他", "2024-01-31")]["value"], "7")
        with store._read_connection() as conn:
            totals = conn.execute(select(dataset_counts).where(dataset_counts.c.dataset_id == "cn_rmb_credit")).mappings().one()
        self.assertEqual((totals["row_count"], totals["min_date"], totals["max_date"]), (7, "2023-12-31", "2026-01-31"))
        again = code_migrations.preview(store, self.migration)
        self.assertEqual((again["pending_rows"], again["mapped"], len(again["unmapped"])), (0, [], 1))
        self.assertEqual(code_migrations.apply(store, self.migration, again)["processed"], 0)
        self.assertEqual(stored(store), rows)

    def test_stop_between_codes_and_resume(self):
        store = Store(self.url)
        self.addCleanup(store.close)
        self.seed(store)
        calls = []
        first = code_migrations.apply(store, self.migration, code_migrations.preview(store, self.migration),
                                      cancelled=lambda: bool(calls), notify=calls.append)
        self.assertEqual((first["processed"], first["total"]), (1, 2))
        remaining = code_migrations.preview(store, self.migration)
        self.assertEqual(len(remaining["mapped"]), 1)
        self.assertEqual(code_migrations.apply(store, self.migration, remaining)["processed"], 1)
        self.assertEqual(code_migrations.preview(store, self.migration)["mapped"], [])

    def test_apply_refuses_a_workbench_database_outside_a_workbench_job(self):
        store = Store(self.url)
        self.addCleanup(store.close)
        self.seed(store)
        store.write_operation("job_history", [])
        plan = code_migrations.preview(store, self.migration)
        with self.assertRaises(WorkbenchOnly):
            code_migrations.apply(store, self.migration, plan)
        self.assertEqual(len(code_migrations.preview(store, self.migration)["mapped"]), 2)
        token = WORKBENCH_JOB.set(True)
        try:
            self.assertEqual(code_migrations.apply(store, self.migration, plan)["processed"], 2)
        finally:
            WORKBENCH_JOB.reset(token)


class WorkbenchMigrationTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = temp.name
        self.url = f"sqlite:///{Path(temp.name, 'finance.sqlite3')}"
        self.manager = JobManager(self.url, client_factory=lambda token: None,
                                  runner=lambda *args, **kwargs: {"status": "complete", "datasets": []})
        self.addCleanup(self.manager.close)
        self.manager.store.apply_business_rows(load_profiles()["cn_rmb_credit"], [
            credit("住户活期存款", "2024-01-31", "40"),
            credit("其他资金来源", "2024-01-31", "7"),
            credit("其他资金来源", "2026-01-31", "8"),
            credit("其他", "2026-01-31", "9", "其他"),
            credit("看不懂的行", "2024-01-31", "1"),
        ])

    def view(self, state=None):
        state = state or self.manager.state()
        return next(item for item in state["code_migrations"] if item["id"] == MIGRATION)

    def wait(self, predicate):
        for _ in range(200):
            item = self.view()
            if predicate(item):
                return item
            sleep(0.02)
        self.fail("代码迁移未进入预期状态")

    def test_preview_then_start_runs_in_the_workbench_and_updates_the_preview(self):
        self.assertEqual(self.view()["preview"], None)
        with self.assertRaises(RuntimeError):
            self.manager.start_code_migration(migration=MIGRATION, preview_id="none")
        preview = self.manager.preview_code_migration(migration=MIGRATION)["preview"]
        self.assertEqual((preview["pending_rows"], preview["conflicts"], [item["code"] for item in preview["unmapped"]]),
                         (3, 1, ["看不懂的行"]))
        self.assertEqual(len(stored(self.manager.store)), 5)
        with self.assertRaises(RuntimeError):
            self.manager.start_code_migration(migration=MIGRATION, preview_id="stale")
        with self.assertRaises(ValueError):
            self.manager.preview_code_migration(migration="unknown")
        self.manager.start_code_migration(migration=MIGRATION, preview_id=preview["fingerprint"])
        done = self.wait(lambda item: item["run"]["status"] not in {"starting", "running"})
        self.assertEqual(done["run"]["status"], "complete", done["run"]["message"])
        self.assertEqual((done["run"]["progress"]["moved"], done["run"]["progress"]["dropped"]), (2, 1))
        self.assertEqual(done["preview"]["mapped"], [])
        self.assertEqual([item["code"] for item in done["preview"]["unmapped"]], ["看不懂的行"])
        self.assertIn("未映射代码 1 个", done["run"]["message"])
        self.assertNotIn("cn_rmb_credit", self.manager._dataset_owners)
        with self.assertRaises(RuntimeError):
            self.manager.start_code_migration(migration=MIGRATION, preview_id=done["preview"]["fingerprint"])
        restored = JobManager(self.url, client_factory=lambda token: None,
                              runner=lambda *args, **kwargs: {"status": "complete", "datasets": []})
        self.addCleanup(restored.close)
        self.assertEqual(self.view(restored.state())["run"]["status"], "complete")

    def test_data_changed_after_preview_stops_the_run(self):
        preview = self.manager.preview_code_migration(migration=MIGRATION)["preview"]
        self.manager.store.apply_business_rows(load_profiles()["cn_rmb_credit"], [
            credit("各项存款/境内存款/住户存款/活期存款", "2024-01-31", "40", "活期存款")])
        self.manager.start_code_migration(migration=MIGRATION, preview_id=preview["fingerprint"])
        done = self.wait(lambda item: item["run"]["status"] not in {"starting", "running"})
        self.assertEqual(done["run"]["status"], "failed")
        self.assertIn("重新预览", done["run"]["message"])
        self.assertIn(("住户活期存款", "2024-01-31"), stored(self.manager.store))

    def test_stop_keeps_finished_codes_and_a_new_preview_resumes(self):
        preview = self.manager.preview_code_migration(migration=MIGRATION)["preview"]
        release, entered = Event(), Event()
        original = self.manager.store.relabel_code

        def slow(*args, **kwargs):
            result = original(*args, **kwargs)
            entered.set()
            release.wait(5)
            return result

        self.manager.store.relabel_code = slow
        self.manager.start_code_migration(migration=MIGRATION, preview_id=preview["fingerprint"])
        self.assertTrue(entered.wait(5))
        with self.assertRaises(RuntimeError):
            self.manager.preview_code_migration(migration=MIGRATION)
        with self.assertRaises(RuntimeError):
            self.manager.initialize_target(kind="sqlite")
        self.assertIs(self.manager._dataset_owners["cn_rmb_credit"].job["lane"], "code_migration")
        self.manager.stop_code_migration(migration=MIGRATION)
        self.assertEqual(self.view()["run"]["status"], "stopping")
        release.set()
        stopped = self.wait(lambda item: item["run"]["status"] not in {"starting", "running", "stopping"})
        self.assertEqual((stopped["run"]["status"], stopped["run"]["progress"]["processed"]), ("cancelled", 1))
        self.assertEqual(len(stopped["preview"]["mapped"]), 1)
        self.manager.store.relabel_code = original
        again = self.manager.preview_code_migration(migration=MIGRATION)["preview"]
        self.manager.start_code_migration(migration=MIGRATION, preview_id=again["fingerprint"])
        done = self.wait(lambda item: item["run"]["status"] not in {"starting", "running"})
        self.assertEqual(done["run"]["status"], "complete")
        self.assertEqual(done["preview"]["mapped"], [])

    def test_a_restart_marks_a_running_migration_interrupted(self):
        state = {MIGRATION: {"preview": None, "run": {"id": "x", "status": "running", "progress": {}}}}
        self.manager.store.write_operation("latest_code_migrations", state)
        restarted = JobManager(self.url, client_factory=lambda token: None,
                               runner=lambda *args, **kwargs: {"status": "complete", "datasets": []})
        self.addCleanup(restarted.close)
        self.assertEqual(self.view(restarted.state())["run"]["status"], "interrupted")
        self.assertFalse(restarted._migration_active())

    def test_a_table_held_by_a_collection_job_blocks_the_migration(self):
        preview = self.manager.preview_code_migration(migration=MIGRATION)["preview"]
        owner = type("Run", (), {"job": {"id": "x", "mode": "incremental", "lane": "incremental", "title": "官方公开数据"}})()
        self.manager._dataset_owners["cn_rmb_credit"] = owner
        with self.assertRaisesRegex(RuntimeError, "请等任务结束再迁移"):
            self.manager.start_code_migration(migration=MIGRATION, preview_id=preview["fingerprint"])
        del self.manager._dataset_owners["cn_rmb_credit"]

    def test_operations_page_endpoints_preview_start_and_stop(self):
        accounts = str(Path(self.directory, "accounts.sqlite3"))
        admin = {"username": "migration-operator", "password": "fixture-migration-password"}
        with TestClient(create_app(self.url, job_manager=self.manager, accounts_path=accounts), base_url=ORIGIN,
                        client=("127.0.0.1", 49000)) as browser:
            endpoint = f"/ops/code-migrations/{MIGRATION}"
            self.assertEqual(browser.post(f"{endpoint}/preview", headers=HEADERS).status_code, 401)
            self.assertEqual(browser.post("/auth/register", json=admin, headers=HEADERS).status_code, 200)
            self.assertEqual(browser.post(f"{endpoint}/preview", headers={"Origin": "https://elsewhere.test"}).status_code, 403)
            reply = browser.post(f"{endpoint}/preview", headers=HEADERS)
            self.assertEqual(reply.status_code, 200, reply.text)
            item = self.view(reply.json())
            self.assertEqual(item["mapping_size"], 40)
            self.assertEqual(browser.post(f"{endpoint}/stop", headers=HEADERS).status_code, 409)
            self.assertEqual(browser.post(f"{endpoint}/start", json={"preview_id": "stale"}, headers=HEADERS).status_code, 409)
            self.assertEqual(browser.post("/ops/code-migrations/unknown/preview", headers=HEADERS).status_code, 422)
            started = browser.post(f"{endpoint}/start", json={"preview_id": item["preview"]["fingerprint"]}, headers=HEADERS)
            self.assertEqual(started.status_code, 202, started.text)
            self.wait(lambda value: value["run"]["status"] == "complete")
            state = browser.get("/ops/state").json()
            self.assertEqual(self.view(state)["preview"]["pending_rows"], 0)
            static = browser.get("/assets/app.js").text + browser.get("/assets/index.html").text
            self.assertNotIn("code-migration-start", static)
            self.assertIn("retired-datasets", static)


class RetiredDatasetTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = temp.name
        self.url = f"sqlite:///{Path(temp.name, 'finance.sqlite3')}"
        self.profiles = load_profiles()

    def test_hb_labor_ss_leaves_scheduling_but_its_history_stays_queryable(self):
        profile = self.profiles["hb_labor_ss"]
        self.assertFalse(profile["offline_enabled"])
        self.assertEqual(profile["retired"]["since"], "2026-12-10")
        self.assertFalse(runnable(profile, "incremental"))
        self.assertFalse(runnable(profile, "history"))
        manager = JobManager(self.url, client_factory=lambda token: None,
                             runner=lambda *args, **kwargs: {"status": "complete", "datasets": []})
        self.addCleanup(manager.close)
        manager.store.apply_business_rows(profile, [{
            "item_code": "城镇新增就业", "item_name": "城镇新增就业", "period_end": "2025-06-30", "value": "40",
            "unit": "万人", "pub_date": "2025-07-20", "source_url": "https://rst.hubei.gov.cn/x.shtml",
            "source": "湖北省人力资源和社会保障厅"}])
        state = manager.state()
        self.assertNotIn("hb_labor_ss", {row["dataset_id"] for row in state["table_schedules"]})
        self.assertNotIn("hb_labor_ss", manager._category_datasets.get("官方公开数据", []))
        self.assertEqual([row["dataset_id"] for row in state["retired_datasets"]], ["hb_labor_ss"])
        self.assertEqual(state["retired_datasets"][0]["since"], "2026-12-10")
        for start in (lambda: manager.start_table_job(dataset_id="hb_labor_ss"),
                      lambda: manager.set_table_schedule(dataset_id="hb_labor_ss", enabled=True, time="09:00"),
                      lambda: manager.start_history_backfill(dataset_id="hb_labor_ss", start="2025-01-01", end="2025-12-31")):
            with self.assertRaises(ValueError):
                start()
        self.assertEqual(manager.store.query_rows(profile)["rows"][0]["value"], "40")
        app = create_app(self.url, job_manager=manager, accounts_path=str(Path(self.directory, "accounts.sqlite3")))
        admin = {"username": "retired-operator", "password": "fixture-retired-password"}
        with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 49000)) as browser:
            self.assertEqual(browser.post("/auth/register", json=admin, headers=HEADERS).status_code, 200)
            detail = browser.get("/v1/datasets/hb_labor_ss")
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual((detail.json()["retired"]["since"], detail.json()["row_count"]), ("2026-12-10", 1))
            self.assertEqual(browser.get("/v1/datasets/hb_labor_ss/rows").json()["rows"][0]["value"], "40")
            self.assertEqual(browser.get("/ops/state").json()["retired_datasets"][0]["dataset_id"], "hb_labor_ss")


if __name__ == "__main__":
    unittest.main()
