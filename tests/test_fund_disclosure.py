"""Only synthetic responses; never contact East Money or a business database."""

from datetime import date
from decimal import Decimal
import json
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import MetaData

from financedb import fund_disclosure
from financedb.business_tables import _define_table, business_tables, project_fields
from financedb.catalog import CATALOG_DIR
from financedb.ingest import IngestCancelled, IngestError, RequestError, plan_partitions
from financedb.official_sources import OfficialClient
from financedb.storage import Store


CODE = "000071.OF"
TODAY = date(2025, 2, 5)
ASSETS = "fund_asset_allocation"
INDUSTRY = "fund_industry_allocation"
FINANCIAL = "fund_financial_indicators"
STOCK = "fund_stock_holdings"
BOND = "fund_bond_holdings"
NEWS = "fund_announcements"
PROFILES = {p["id"]: p for p in json.loads(
    (CATALOG_DIR / "fund_disclosure_profiles.json").read_text(encoding="utf-8")
)["profiles"]}


def table(header, *rows):
    return "<table>" + "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"
        for cells in (header, *rows)
    ) + "</table>"


def assets():
    return "<title>合成样本(000071)</title>" + table(
        ["报告期", "股票占净比", "债券占净比", "现金占净比", "存托凭证占净比", "净资产（亿元）"],
        ["2024-12-31", "0.00%", "111.2%", "2.1%", "--", "1.23456789"],
        ["2024-09-30", "40%", "20%", "10%", "3%", "1"],
    )


def industry(*codes):
    items = [{"HYDM": code, "HYMC": "行业" + code, "ZJZBL": "3.55", "BZDM": CODE[:6], "FSRQ": "2024-12-31"}
             for code in codes]
    return {"ErrCode": 0, "Data": {"FundCode": CODE[:6], "QuarterInfos": [
        {"JZRQ": "2024-12-31", "HYPZInfo": items}, {"JZRQ": "2024-09-30", "HYPZInfo": []},
    ]}}


def financial(**overrides):
    columns = {
        "FSRQ": ["2024-06-30", "2024-12-31"], "COMPROFIT": ["--", "20"], "NETPROFIT": ["-1,000.1", "10"],
        "UNITPROFIT": ["-1.1", "0.5"], "NGROWTH": ["-1.32%", "0.2%"], "FNGROWTH": [0, "0.10%"],
        "DISPROFIT": [None, "100"], "DIFUNTIPROFIT": ["—", "0.5"], "ENDNAV": ["4,000.0", 5000],
        "ENDUNITNAV": ["1.33", "1.55"], "FCNGROWTH": ["3.3", "5.5%"],
    }
    return {"ErrCode": 0, "Data": {"years": [2023, 2024], "data": columns | overrides}}


def holdings(year=2024, *, stock=True, quarter=2, duplicate=False):
    kind = "股票" if stock else "债券"
    heading = f"<h4 class='t'>样本(000071)&nbsp;&nbsp;{year}年{quarter}季度{kind}投资明细</h4>"
    header = ["序号", kind + "代码", kind + "名称", "占净值<br>比例", "持仓市值 （万元人民币）"]
    row = ["1", "<a>00003</a>" if stock else "AB01.CB", "样本证券", "0.16%", "1,200.21"]
    if stock:
        header.append("持股数 （万股）")
        row.append("12.03")
    return heading + table(header, *([row] * (2 if duplicate else 1)))


def archive(content, year=2024):
    return "var apidata={content:" + json.dumps(content) + ",curyear:" + str(year) + "};"


def announcement(index, **overrides):
    return {"FUNDCODE": CODE[:6], "ID": f"AN{index:018d}", "PUBLISHDATE": "2024-06-30",
            "FUNDNAME": "合成样本", "TITLE": "样本公告"} | overrides


def page(*items, number=1, count=None):
    return {"ErrCode": 0, "PageIndex": number, "TotalCount": len(items) if count is None else count,
            "Data": list(items)}


class DisclosureTest(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.responses = []
        self.client = OfficialClient(transport=httpx.MockTransport(self.handle), min_interval=0)
        self.addCleanup(self.client.close)
        self.enterContext(patch("financedb.official_sources._today", return_value=TODAY))
        metadata = MetaData()
        self.tables = {key: _define_table(metadata, key, profile) for key, profile in PROFILES.items()}

    def handle(self, request):
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.scheme, "https")
        self.assertIn(request.url.host, ("fundf10.eastmoney.com", "api.fund.eastmoney.com"))
        self.assertTrue(request.headers["Referer"].startswith("https://fundf10.eastmoney.com/"))
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, httpx.Response):
            return response
        return httpx.Response(200, json=response) if isinstance(response, dict) else httpx.Response(200, text=response)

    def query(self, dataset, *responses, code=CODE, start="2024-01-01", end="2024-12-31", cancelled=None):
        self.responses = list(responses)
        profile = PROFILES[dataset]
        params = {"ts_code": code, "url": "https://not-a-source.invalid/"}
        if profile["mode"] == "history":
            params.update(start_date=start, end_date=end)
        rows = fund_disclosure.query(self.client, profile, params, cancelled)
        self.assertFalse(self.responses)
        for row in rows:
            self.assertEqual(set(row), set(profile["fields"]))
            self.assertEqual(row["ts_code"], code)
            project_fields(self.tables[dataset], row)
        return rows

    def test_catalog_and_partitions_preserve_complete_codes(self):
        self.assertEqual(set(PROFILES), {ASSETS, FINANCIAL, STOCK, BOND, INDUSTRY, NEWS})
        for dataset, profile in PROFILES.items():
            with self.subTest(dataset=dataset):
                self.assertEqual((profile["provider"], profile["category"]), ("official", "公募基金（第三方）"))
                self.assertEqual(profile["api_name"], dataset)
                self.assertEqual(list(profile["field_info"]), profile["fields"])
                self.assertTrue(all(field["description"] and field["type"] for field in profile["field_info"].values()))
                req = profile["request"]
                self.assertEqual((req["code_source"], req["code_param"]), ("fund_basic", "ts_code"))
                snapshot = dataset in (ASSETS, INDUSTRY)
                self.assertEqual(req["strategy"], "code_snapshot" if snapshot else "code_window")
                plan = list(plan_partitions(None, profile, today=TODAY, mode="incremental",
                                            universe=lambda _: [CODE, "000072.SH", "000073.SZ", "000074"]))
                self.assertEqual([part.params["ts_code"] for part in plan], [CODE, "000072.SH", "000073.SZ"])
                self.assertEqual("start_date" in plan[0].params, not snapshot)

    def test_invalid_identity_cancel_and_redirect_never_reach_another_endpoint(self):
        for code in ("000071", "000071.HK", "000071.OF,000072.SH", "../071.OF", None):
            with self.subTest(code=code), self.assertRaises(IngestError):
                self.query(ASSETS, code=code)
        with self.assertRaises(IngestCancelled):
            self.query(ASSETS, cancelled=lambda: True)
        self.assertFalse(self.requests)
        with self.assertRaises(RequestError):
            self.query(ASSETS, httpx.Response(302, headers={"location": "https://not-a-source.invalid/"}))
        self.assertEqual(len(self.requests), 1)

    def test_latest_asset_values_units_and_missing(self):
        row, = self.query(ASSETS, assets(), code="000071.SH")
        self.assertEqual(self.requests[0].url.path, "/zcpz_000071.html")
        self.assertEqual(row["end_date"], "2024-12-31")
        self.assertEqual(row["stock_pct"], 0)
        self.assertEqual(row["bond_pct"], Decimal("111.2"))
        self.assertEqual(row["net_assets"], 123456789)
        self.assertIsNone(row["depositary_receipt_pct"])

    def test_asset_schema_identity_and_period_fail_closed(self):
        for old, new in [("000071", "000072"), ("亿元", "万元"), ("111.2%", "NaN"), ("1.23456789", "1,2"),
                         ("2024-09-30", "2024-12-31"), ("2024-09-30", "2025-03-31")]:
            with self.subTest(new=new), self.assertRaises(IngestError):
                self.query(ASSETS, assets().replace(old, new))

    def test_industry_native_codes_and_whole_snapshot_replacement(self):
        first = self.query(INDUSTRY, industry("01", "AB"))
        self.assertEqual(self.requests[0].url.path, "/f10/HYPZ/")
        self.assertEqual(dict(self.requests[0].url.params), {"fundCode": CODE[:6], "year": "2025"})
        self.assertEqual([row["con_code"] for row in first], ["01", "AB"])
        self.assertEqual(first[0]["nav_ratio_pct"], Decimal("3.55"))
        store = Store("sqlite://")
        self.addCleanup(store.close)
        store.initialize()
        if INDUSTRY not in business_tables:
            self.tables[INDUSTRY].create(store.engine)
            self.enterContext(patch.dict(business_tables, {INDUSTRY: self.tables[INDUSTRY]}))
        for index, rows in enumerate((first, self.query(INDUSTRY, industry("AB")))):
            store.commit_partition(PROFILES[INDUSTRY], str(index), {"ts_code": CODE}, rows,
                                   current_membership_observed_at=f"2025-02-0{index + 1}T00:00:00Z")
        self.assertEqual([r["con_code"] for r in store.query_rows(PROFILES[INDUSTRY])["rows"]], ["AB"])

    def test_industry_no_cross_fund_period_duplicate_or_empty_zero(self):
        for payload in (industry(), industry("01", "01"), industry("01") | {"ErrCode": 1}):
            with self.assertRaises(IngestError):
                self.query(INDUSTRY, payload)
        for key, value in [("FSRQ", "2024-09-30"), ("BZDM", "000072"), ("ZJZBL", "101"), ("HYDM", None)]:
            payload = industry("01")
            payload["Data"]["QuarterInfos"][0]["HYPZInfo"][0][key] = value
            with self.subTest(key=key), self.assertRaises(IngestError):
                self.query(INDUSTRY, payload)

    def test_financial_history_year_selection_dedup_and_date_filter(self):
        rows = self.query(FINANCIAL, financial(), financial())
        self.assertEqual([r.url.params["year"] for r in self.requests], ["", "2024"])
        self.assertTrue(all(r.url.path == "/f10/GetArrayCwzb" for r in self.requests))
        self.assertEqual([r["report_type"] for r in rows], ["I", "F"])
        self.assertEqual((rows[0]["profit"], rows[0]["weighted_nav_return_pct"]),
                         (Decimal("-1000.1"), Decimal("-1.32")))
        self.assertIsNone(rows[0]["realized_profit"])
        self.assertEqual(rows[1]["net_assets"], 5000)
        self.assertEqual(self.query(FINANCIAL, financial(), financial(), start="2024-07-01"), [rows[1]])

    def test_financial_alignment_unsupported_period_and_conflicts(self):
        for payload in (financial(ENDNAV=[]), financial(FSRQ=["2024-03-31", "2024-12-31"]),
                        financial(FCODE=["000072", CODE[:6]]), financial(ENDNAV=["0.1%", "2"]),
                        financial() | {"ErrCode": False}):
            with self.assertRaises(IngestError):
                self.query(FINANCIAL, payload)
        with self.assertRaisesRegex(IngestError, "版本冲突"):
            self.query(FINANCIAL, financial(), financial(NETPROFIT=[1, 2]))
        with self.assertRaises(IngestError):
            self.query(FINANCIAL, financial(), financial() | {"FundCode": "000072"})

    def test_advertised_financial_year_requires_matching_rows(self):
        empty = financial()
        empty["Data"]["data"] = {key: [] for key in empty["Data"]["data"]}
        with self.assertRaisesRegex(IngestError, "没有明细"):
            self.query(FINANCIAL, financial(), empty)
        with self.assertRaisesRegex(IngestError, "其他年份"):
            self.query(FINANCIAL, financial(), financial(FSRQ=["2023-06-30", "2023-12-31"]))
        with self.assertRaisesRegex(IngestError, "年份列表"):
            self.query(FINANCIAL, {"ErrCode": 0, "Data": {"years": [True]}})
        with self.assertRaisesRegex(IngestError, "字段重复"):
            self.query(FINANCIAL, '{"ErrCode":0,"FundCode":"000072","FundCode":"000071"}')

    def test_holdings_request_separation_quarters_and_units(self):
        stock, = self.query(STOCK, archive(holdings() + holdings(quarter=1)), start="2024-04-01", code="000071.SZ")
        bond, = self.query(BOND, archive(holdings(stock=False)))
        self.assertEqual([r.url.path for r in self.requests], ["/FundArchivesDatas.aspx"] * 2)
        self.assertEqual(dict(self.requests[0].url.params),
                         {"code": CODE[:6], "type": "jjcc", "topline": "100", "year": "2024", "month": ""})
        self.assertEqual(dict(self.requests[1].url.params), {"code": CODE[:6], "year": "2024", "type": "zqcc"})
        self.assertEqual((stock["end_date"], stock["symbol"], stock["shares_10k"]),
                         ("2024-06-30", "00003", Decimal("12.03")))
        self.assertEqual((bond["symbol"], bond["nav_ratio_pct"], bond["market_value_10k"]),
                         ("AB01.CB", Decimal("0.16"), Decimal("1200.21")))
        self.assertNotIn("shares_10k", bond)

    def test_holdings_cover_year_boundary_without_guessing_missing_quarters(self):
        rows = self.query(BOND, archive(holdings(2023, stock=False, quarter=4), 2023),
                          archive(holdings(stock=False, quarter=1)), start="2023-12-31", end="2024-03-31")
        self.assertEqual([r["end_date"] for r in rows], ["2023-12-31", "2024-03-31"])
        self.assertEqual(self.query(STOCK, start="2024-02-01", end="2024-02-29"), [])

    def test_holdings_schema_empty_identity_duplicates_and_nonliteral_input(self):
        for raw in [archive("暂无数据"), archive(holdings(2023)), archive(holdings(stock=False)),
                    archive(holdings(duplicate=True)), archive(holdings().replace("000071", "000072")),
                    archive(holdings().replace("净值", "股票市值")), archive(holdings().replace("万股", "股")),
                    archive(holdings()) + "run();", "var apidata={content:run()};", archive(holdings(), 2023)]:
            with self.assertRaises(IngestError):
                self.query(STOCK, raw)

    def test_holdings_without_fund_echo_require_exact_request_and_quarter(self):
        html = holdings().replace("(000071)", "")
        row, = self.query(STOCK, archive(html))
        self.assertEqual((row["ts_code"], row["end_date"]), (CODE, "2024-06-30"))
        with self.assertRaises(IngestError):
            self.query(STOCK, archive(html).replace("curyear:", 'code:"000072",curyear:'))
        with self.assertRaises(IngestError):
            self.query(STOCK, archive(html.replace("</h4>", "截止至：2024-03-31</h4>")))

    def test_announcement_three_categories_page_walk_and_beijing_dates(self):
        first = announcement(1, PUBLISHDATE="2024-06-30T16:05:00Z")
        rows = self.query(NEWS, page(first), page(announcement(2), count=2),
                          page(first, number=2, count=2), page(announcement(3, PUBLISHDATE="2024-07-02")),
                          start="2024-07-01", end="2024-07-01")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["ann_id"], rows[0]["ann_types"], rows[0]["ann_date"]),
                         (first["ID"], "2,3", "2024-07-01"))
        self.assertEqual([(r.url.params["type"], r.url.params["pageIndex"]) for r in self.requests],
                         [("2", "1"), ("3", "1"), ("3", "2"), ("4", "1")])
        self.assertTrue(all(r.url.path == "/f10/JJGG" for r in self.requests))
        self.assertEqual(self.query(NEWS, page(), page(), page()), [])

    def test_announcement_bad_page_never_returns_partial_results(self):
        item = announcement(1)
        for bad in (page(item, count=2, number=2), page(announcement(2), count=3, number=2),
                    page(count=2, number=2), page(announcement(2), count=2, number=1),
                    page(announcement(2, FUNDCODE="999999"), number=2, count=2)):
            with self.assertRaises(IngestError):
                self.query(NEWS, page(item, count=2), bad)
        for bad in (page(item, count=2001), page(announcement(1, ID=1)), page() | {"TotalCount": False}):
            with self.assertRaises(IngestError):
                self.query(NEWS, bad)
        with self.assertRaises(IngestError):
            self.query(NEWS, page(item), page(item | {"TITLE": "不同标题"}))
        with self.assertRaises(IngestCancelled):
            self.query(NEWS, page(item), cancelled=lambda: bool(self.requests and not self.responses))
