from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient

from financedb.catalog import load_profiles
from financedb.official_sources import OFFICIAL_DATASET_IDS
from financedb.public_api import personal_openapi
from financedb.public_site import _doc_anchor, _realtime_dataset_page, create_public_site
from financedb.realtime import realtime_catalog
from financedb.web import fields_for


SOURCE_MARKS = {
    "etf_tracker_curve": "腾讯财经",
    "imf_gold_reserves": "IMF",
    "us_event_calendar": "纽约联储",
    "fed_official_speeches": "美联储",
    "sec_filing_index": "FINANCEDB_SEC_CONTACT",
    "sec_company_facts": "FINANCEDB_SEC_CONTACT",
    "sec_form4_trade": "FINANCEDB_SEC_CONTACT",
    "sec_13f_holding": "千美元",
    "nyfed_reference_rate": "Federal Reserve Bank of New York",
    "treasury_auction": "Fiscal Data",
    "treasury_avg_rate": "Fiscal Data",
    "dol_ui_claims": "Department of Labor",
    "bls_u6": "does not endorse",
    "bls_release_calendar": "does not endorse",
    "cn_credit_curve": "不写入 yc_cb",
    "fred_us_macro": "fredgraph.csv",
    "eia_weekly_petroleum": "EIA",
    "eia_monthly_supply": "EIA",
    "fred_us_series": "ICE BofA",
    "cn_retail": "国家统计局",
    "cn_fai": "国家统计局",
    "cn_goods_trade": "海关总署",
    "cn_dev_inv": "国家统计局",
    "cn_budget_exp": "财政部",
    "cn_rmb_credit": "中国人民银行",
    "cn_bop_bpm6": "国家外汇管理局",
    "us_tic_ltn": "TIC",
    "cn_cfets_valuation": "中国货币网",
    "cn_repo_fixing": "银银间回购定盘利率",
    "global_asset_daily": "新浪财经",
    "sina_flash_news": "新浪财经",
    "cftc_comex_gold": "CFTC",
    "ecb_key_rate": "ECB statistics",
    "ecb_yield_curve": "ECB statistics",
    "ecb_fx": "ECB statistics",
    "bis_policy_rate": "BIS",
    "fed_h6_money": "Federal Reserve Board",
    "fed_h10_fx": "Federal Reserve Board",
    "cftc_futures_cot": "CFTC",
    "eia_weekly_stocks": "EIA",
    "lme_closing_stock": "LME",
    "issuer_bullion_holding": "SPDR",
    "us_etf_constituent": "Invesco",
    "cn_sf_flow": "中国人民银行",
    "cn_budget_rev": "财政部",
    "cn_gov_fund": "财政部",
    "cn_house_sales": "国家统计局",
    "cn_cb_assets": "中国人民银行",
    "cn_annual_release": "fx_reserves",
    "hb_labor_ss": "不是全国城镇调查失业率",
}


WEBSITE = "https://www.example.test"
DOCS = "https://docs.example.test"
API = "https://api.example.test"


class PublicSiteTest(unittest.TestCase):
    def setUp(self):
        self.accounts_path = Path(self.enterContext(TemporaryDirectory())) / "public-accounts.sqlite3"

    def app(self, role):
        return create_public_site(role, website_url=WEBSITE, docs_url=DOCS, api_url=API,
                                  openapi=personal_openapi(API), accounts_path=self.accounts_path)

    def test_website_serves_accounts_without_exposing_data_or_acquisition(self):
        with TestClient(self.app("website"), base_url=WEBSITE) as browser:
            homepage = browser.get("/")
            self.assertEqual(homepage.status_code, 200)
            self.assertIn("金融数据库", homepage.text)
            self.assertIn(DOCS, homepage.text)
            self.assertIn('href="/register"', homepage.text)
            self.assertIn('href="/license"', homepage.text)
            self.assertIn("许可与使用说明", homepage.text)
            self.assertIn('href="/mit"', homepage.text)
            self.assertIn(f'href="{WEBSITE}/account"', homepage.text)
            self.assertIn("connect-src 'none'", homepage.headers["Content-Security-Policy"])
            register = browser.get("/register")
            self.assertEqual(register.status_code, 200)
            self.assertIn("许可与使用说明", register.text)
            self.assertIn('id="account-register-accept"', register.text)
            self.assertIn("connect-src 'self'", register.headers["Content-Security-Policy"])
            self.assertIn("no-store", register.headers["Cache-Control"])
            login = browser.get("/login")
            self.assertEqual(login.status_code, 200)
            self.assertNotIn("穿透", login.text)
            self.assertNotIn("Tushare", login.text)
            account_js = browser.get("/assets/account.js")
            self.assertEqual(account_js.status_code, 200)
            self.assertNotIn("穿透", account_js.text)
            self.assertNotIn("Tushare", account_js.text)
            self.assertIn("实时补查", account_js.text)
            for asset in ("public.css", "public.js", "account.css", "account.js", "app.css"):
                self.assertEqual(browser.get(f"/assets/{asset}").status_code, 200, asset)
            for path in ("/assets/key.json", "/downloads/financedb_client.py", "/openapi.json", "/v1/datasets",
                         "/operations", "/app-config", "/realtime", "/realtime/rt_k", "/agent", "/llms.txt"):
                self.assertEqual(browser.get(path).status_code, 404, path)

    def test_docs_only_describe_schema_and_synthetic_examples(self):
        with TestClient(self.app("docs"), base_url=DOCS) as browser:
            index = browser.get("/")
            self.assertEqual(index.status_code, 200)
            self.assertIn("X-API-Key", index.text)
            self.assertIn(f'href="{WEBSITE}/register"', index.text)
            self.assertIn('href="/license"', index.text)
            self.assertIn("许可与使用说明", index.text)
            self.assertIn("FINANCEDB_API_KEY", index.text)
            self.assertIn("curl --fail-with-body", index.text)
            self.assertNotIn("Signature-Input", index.text)
            for path in ("/register", "/account", "/downloads/financedb_client.py"):
                self.assertEqual(browser.get(path).status_code, 404, path)
            self.assertFalse(self.accounts_path.exists())
            self.assertIn("/datasets/daily", index.text)
            self.assertIn("/datasets/fund_nav", index.text)
            self.assertIn("/v1/realtime/rt_k?codes=600000.SH,000001.SZ", index.text)
            self.assertIn("推荐取数顺序", index.text)
            self.assertIn("大表查询纪律", index.text)
            self.assertIn("complete_date", index.text)
            self.assertIn("coverage_ratio", index.text)
            self.assertIn("point_in_time", index.text)
            self.assertIn("不是单只股票已经更新", index.text)
            self.assertIn("dataset_forbidden", index.text)
            self.assertIn("dataset_not_found", index.text)
            self.assertIn("rate_limited", index.text)
            self.assertIn("daily_quota_exceeded", index.text)
            self.assertIn("concurrency_limited", index.text)
            self.assertIn("limiter_saturated", index.text)
            self.assertIn("quota_exceeded", index.text)
            self.assertIn("Retry-After", index.text)
            self.assertNotIn("数据集授权只在开放站点", index.text)
            self.assertNotIn("https://open-api.invstbot.com/admin/users", index.text)
            self.assertIn("我的账户显示今日用量和剩余额度", index.text)
            self.assertIn("从目录选择数据集", index.text)
            self.assertIn('href="/agent"', index.text)
            self.assertIn('href="/llms.txt"', index.text)
            self.assertIn("默认读取互联网行情和本库平台快照", index.text)
            self.assertNotIn("穿透", index.text)
            self.assertNotIn("Tushare", index.text)
            guide = browser.get("/agent")
            self.assertEqual(guide.status_code, 200)
            self.assertIn("外部 Agent 与脚本取数说明", guide.text)
            self.assertIn("GET /v1/datasets", guide.text)
            self.assertNotIn("穿透", guide.text)
            self.assertNotIn("Tushare", guide.text)
            machine = browser.get("/llms.txt")
            self.assertEqual(machine.status_code, 200)
            self.assertIn("GET /v1/datasets", machine.text)
            self.assertIn("next_cursor", machine.text)
            self.assertIn("最多 20 个", machine.text)
            self.assertIn("stale", machine.text)
            self.assertIn("默认读取互联网行情和本库平台快照", machine.text)
            self.assertNotIn("穿透", machine.text)
            self.assertNotIn("Tushare", machine.text)
            self.assertNotIn("tushare", machine.text.lower())
            self.assertIn("不要补零", machine.text)
            self.assertIn("403", machine.text)
            self.assertIn("404", machine.text)
            self.assertIn("daily_quota_exceeded", machine.text)
            self.assertNotIn("hithink", machine.text.lower())
            self.assertNotIn("Financial-API", machine.text)
            daily = browser.get("/datasets/daily")
            self.assertEqual(daily.status_code, 200)
            self.assertIn("/v1/datasets/daily/rows", daily.text)
            self.assertIn("合成响应示例", daily.text)
            self.assertIn("X-API-Key", daily.text)
            self.assertIn("<code>close</code>", daily.text)
            self.assertIn("<code>open</code>", daily.text)
            self.assertIn("<code>complete_date</code>", daily.text)
            self.assertIn("<code>coverage_ratio</code>", daily.text)
            self.assertIn("<code>point_in_time</code>", daily.text)
            self.assertIn("<code>updated</code>", daily.text)
            self.assertIn("不是单只股票已经更新", daily.text)
            self.assertIn("返回字段", daily.text)
            self.assertNotIn("<code>as_of</code>", daily.text)
            self.assertNotIn("complete_partitions", daily.text)
            income = browser.get("/datasets/income")
            self.assertIn("<code>as_of</code>", income.text)
            self.assertIn("按 f_ann_date 截至指定日期筛选", income.text)
            openapi_text = browser.get("/openapi.json").text
            self.assertIn("429", openapi_text)
            self.assertIn("rate_limited", openapi_text)
            self.assertIn("默认读取互联网行情和本库平台快照", openapi_text)
            self.assertNotIn("穿透", openapi_text)
            self.assertNotIn("Tushare", openapi_text)
            self.assertEqual(browser.get("/datasets/fund_nav").status_code, 200)
            for dataset_id in ("fund_share_otc", "fut_index_daily", "cn_schedule",
                               "index_ew_pe", "etf_tracker_curve"):
                page = browser.get(f"/datasets/{dataset_id}")
                self.assertEqual(page.status_code, 200, dataset_id)
                self.assertNotIn("穿透", page.text)
                self.assertNotIn("Tushare", page.text)
            self.assertEqual(browser.get("/datasets/schema_versions").status_code, 404)
            self.assertEqual(browser.get("/v1/datasets/daily/rows").status_code, 404)
            schema = browser.get("/openapi.json").json()
            self.assertEqual(schema["servers"], [{"url": API}])
            self.assertEqual(set(schema["paths"]), {
                "/v1/datasets", "/v1/datasets/{dataset_id}", "/v1/datasets/{dataset_id}/rows",
                "/v1/datasets/sina_flash_news/latest",
                "/v1/realtime", "/v1/realtime/{dataset_id}",
            })
            self.assertTrue(any(scheme.get("name") == "X-API-Key" and scheme.get("in") == "header"
                                for scheme in schema["components"]["securitySchemes"].values()))

    def test_realtime_guide_lists_every_dataset_and_explains_the_query(self):
        with TestClient(self.app("docs"), base_url=DOCS) as browser:
            self.assertIn('href="/realtime"', browser.get("/").text)
            guide = browser.get("/realtime")
            self.assertEqual(guide.status_code, 200)
            for dataset in realtime_catalog():
                with self.subTest(dataset=dataset["id"]):
                    self.assertIn(f'href="/realtime/{dataset["id"]}"', guide.text)
                    self.assertIn(dataset["title"], guide.text)
            for phrase in (f"{API}/v1/realtime", "X-API-Key", "codes=", "合成响应示例",
                           "source_time", "stale", "missing_codes", "&quot;doc_url&quot;: null"):
                self.assertIn(phrase, guide.text)
            self.assertNotIn("tushare.pro", guide.text)
            self.assertIn("先看", guide.text)
            self.assertIn("/v1/realtime", guide.text)
            self.assertIn("最多 20 个", guide.text)
            self.assertIn("必须读", guide.text)
            self.assertIn("默认读取互联网行情和本库平台快照", guide.text)
            self.assertNotIn("穿透", guide.text)
            self.assertNotIn("Tushare", guide.text)
            self.assertIn("保留已有的平台快照", guide.text)
            self.assertFalse(self.accounts_path.exists())

    def test_unit_labels_preserve_scales_and_never_use_words_as_units(self):
        profiles = load_profiles()
        for key, expected in {
            "stock_basic": {"name": None, "symbol": None},
            "daily": {"ts_code": None, "amount": "千元", "vol": "手", "pct_chg": "%"},
            "daily_basic": {"turnover_rate": "%", "dv_ratio": "%", "total_share": "万股"},
            "income": {"comp_type": None, "comm_income": None, "basic_eps": None},
            "sge_daily": {"close": "元/克", "vol": "千克"},
            "gold_reserves": {"gold_usd": "亿美元", "gold_sdr": "亿SDR", "gold_oz": "万盎司"},
            "moneyflow_ind_dc": {"buy_sm_amount_stock": None, "net_amount_rate": "%"},
        }.items():
            with self.subTest(dataset=key):
                actual = {f["name"]: f["unit"] for f in fields_for(profiles[key])}
                self.assertEqual({name: actual[name] for name in expected}, expected)
        field, = fields_for({"fields": [{"name": "close", "description": "收盘价（元）", "unit": "港元"}]})
        self.assertEqual(field["unit"], "港元")
        with TestClient(self.app("docs"), base_url=DOCS) as browser:
            self.assertIn("<td>万股</td>", browser.get("/datasets/daily_basic").text)
            self.assertIn("<td>亿美元</td>", browser.get("/datasets/gold_reserves").text)

    def test_realtime_dataset_pages_show_code_examples_and_their_own_fields(self):
        with TestClient(self.app("docs"), base_url=DOCS) as browser:
            for dataset in realtime_catalog():
                dataset_id = dataset["id"]
                with self.subTest(dataset=dataset_id):
                    detail = browser.get(f"/realtime/{dataset_id}")
                    self.assertEqual(detail.status_code, 200)
                    self.assertIn(dataset["title"], detail.text)
                    self.assertIn("字段字典", detail.text)
                    self.assertIn("curl --fail-with-body", detail.text)
                    self.assertIn(f"{API}/v1/realtime/{dataset_id}?codes=", detail.text)
                    for field in dataset["fields"]:
                        self.assertIn(f"<code>{field}</code>", detail.text)
                    self.assertNotIn("tushare.pro", detail.text)
                    self.assertNotIn("穿透", detail.text)
                    self.assertNotIn("Tushare", detail.text)
                    self.assertNotIn("tushare", detail.text.lower())
            self.assertEqual(browser.get("/realtime/daily").status_code, 404)

    def test_realtime_doc_page_keeps_working_without_a_doc_url(self):
        self.assertEqual(_doc_anchor(None), "")
        self.assertEqual(_doc_anchor("https://tushare.pro/document/2?doc_id=372"), "")
        self.assertIn("https://www.sec.gov/edgar", _doc_anchor("https://www.sec.gov/edgar"))
        item = realtime_catalog()[0]
        self.assertIn("doc_url", item)
        self.assertIsNone(item["doc_url"])
        rendered = _realtime_dataset_page({}, item, API)
        self.assertNotIn("tushare.pro", rendered)
        self.assertIn(item["title"], rendered)
        missing = {key: value for key, value in item.items() if key != "doc_url"}
        without_field = _realtime_dataset_page({}, missing, API)
        self.assertEqual(without_field.count(item["title"]), rendered.count(item["title"]))
        self.assertNotIn("tushare.pro", without_field)

    def test_docs_cover_official_datasets_with_fields_examples_and_source_notices(self):
        with TestClient(self.app("docs"), base_url=DOCS) as browser:
            index = browser.get("/")
            self.assertEqual(index.status_code, 200)
            self.assertIn("官方公开数据", index.text)
            for dataset_id in OFFICIAL_DATASET_IDS:
                with self.subTest(dataset=dataset_id):
                    self.assertIn(f'href="/datasets/{dataset_id}"', index.text)
                    page = browser.get(f"/datasets/{dataset_id}")
                    self.assertEqual(page.status_code, 200, page.text)
                    self.assertIn("字段字典", page.text)
                    self.assertIn("合成响应示例", page.text)
                    self.assertIn(SOURCE_MARKS[dataset_id], page.text)
                    self.assertIn(f"/v1/datasets/{dataset_id}/rows", page.text)
                    self.assertNotIn('"cik": null', page.text)
                    self.assertNotIn('"series_id": null', page.text)
                    self.assertNotIn('"rate_code": null', page.text)
                    self.assertNotIn('"curve_id": null', page.text)

    def test_license_pages_and_registration_require_consent(self):
        forbidden = ("Tushare", "tushare", "穿透", "SEC", "国家统计局")
        for role, origin in (("website", WEBSITE), ("docs", DOCS)):
            with self.subTest(role=role), TestClient(self.app(role), base_url=origin) as browser:
                license_page = browser.get("/license")
                self.assertEqual(license_page.status_code, 200)
                self.assertIn("许可与使用说明", license_page.text)
                self.assertIn("本站数据不可再分发", license_page.text)
                self.assertIn("页面或接口如已标明来源，请保留", license_page.text)
                self.assertIn('href="/mit"', license_page.text)
                self.assertNotIn("请保留该说明", license_page.text)
                for phrase in forbidden:
                    self.assertNotIn(phrase, license_page.text)
                mit_page = browser.get("/mit")
                self.assertEqual(mit_page.status_code, 200)
                self.assertIn("MIT License", mit_page.text)
                self.assertIn("Copyright (c) 2026 benwang", mit_page.text)
                self.assertIn("Permission is hereby granted, free of charge", mit_page.text)
                self.assertIn('href="/license"', mit_page.text)

        headers = {"Origin": WEBSITE}
        with TestClient(self.app("website"), base_url=WEBSITE) as browser:
            session = browser.get("/auth/session")
            self.assertTrue(session.json()["license_required"])
            denied = browser.post("/auth/register", json={"username": "no-consent", "password": "fixture-public-pass"},
                                  headers=headers)
            self.assertEqual(denied.status_code, 422, denied.text)
            self.assertIn("许可与使用说明", denied.json()["detail"])
            refused = browser.post("/auth/register", json={"username": "no-consent", "password": "fixture-public-pass",
                                                          "accepted_license": False},
                                   headers=headers)
            self.assertEqual(refused.status_code, 422, refused.text)
            accepted = browser.post("/auth/register", json={"username": "with-consent", "password": "fixture-public-pass",
                                                           "accepted_license": True},
                                    headers=headers)
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(accepted.json()["user"]["username"], "with-consent")

