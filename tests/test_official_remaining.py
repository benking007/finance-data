"""Remaining official batch: fixtures only, no live upstreams."""

from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from xml.sax.saxutils import escape
from zipfile import ZipFile
import json
import unittest

import httpx

from financedb.business_tables import business_tables
from financedb.catalog import load_profiles
from financedb.fin_data_import import map_snapshot
from financedb.ingest import run_ingestion
from financedb.official_remaining import (
    BIS_POLICY_AREAS, HUBEI_PINNED, QQQ_URL, SF_FLOW_ITEMS, SPY_PAGE, _today, parse_bis_policy, parse_cftc_other,
    parse_ecb_fx, parse_ecb_key_rates, parse_etf_holdings, parse_fed_package, parse_fiscal_year, parse_fx_year,
    lme_workbook_url, parse_gas_storage_page, parse_gov_fund, parse_hubei_labor, parse_invesco_holdings, parse_ishares_snapshot,
    parse_lme_stock, parse_sf_flow,
)
from financedb.official_sources import OFFICIAL_DATASET_IDS, OfficialClient
from financedb.ingest import IngestError
from financedb.public_query import PublicQuery
from financedb.storage import Store


# Synthetic values in the tag layout of the iShares fund page: label, value and
# date sit in separate elements, with React comment markers and an info bubble.
ISHARES_TAGGED_PAGE = (
    "<html><head><script>var x = 'Tonnes in Trust 1 as of Jan 1, 2000';</script></head><body>"
    '<div data-id="t"><span><span>Tonnes in<!-- --> </span><span>Trust</span>'
    '<button title="One metric tonne is 32,150.7465 troy ounces"></button></span>'
    '<span data-id="keyFundFacts-tonnes-data">12,345.67</span>'
    "<div>as of<!-- --> <!-- -->Jan 02, 2024</div></div>"
    '<div data-id="o"><span>Ounces in Trust</span><span>396,912,345.50</span>'
    "<div>as of<!-- --> <!-- -->Jan 02, 2024</div></div>"
    '<div><span>Net Assets of Fund</span><div aria-label="$9,876,543,210 as of Jan 02, 2024">'
    "<span>$9,876,543,210</span><div>as of Jan 02, 2024</div></div></div>"
    "<p>Tonnes in Trust and Ounces in Trust quoted on this webpage are based on trade date activity.</p>"
    "</body></html>"
)


# Layout of the EIA dnav weekly page nw2_epg0_swo_r48_bcfw.htm (2026-12-10),
# synthetic values: a month row, then week-ending and value cell pairs.
GAS_PAGE = (
    "<html><head><title>Lower 48 States Natural Gas Working Underground Storage (Billion Cubic Feet)</title></head>"
    "<body><table><tr><td class='B6'>&nbsp;&nbsp;2024-Jan</td>"
    "<td class='B5'>01/05&nbsp;</td><td class='B3'>3,500&nbsp;&nbsp;</td>"
    "<td class='B5'>01/12&nbsp;</td><td class='B3'>3,336&nbsp;&nbsp;</td>"
    "<td class='B5'>&nbsp;</td><td class='B3'>&nbsp;&nbsp;</td></tr></table></body></html>"
)


def page(title, body, published="2024-03-18"):
    return (
        f"<html><head><meta name=\"pubDate\" content=\"{published}\"><title>{title}</title></head>"
        f"<body>{body}</body></html>"
    )


def xlsx(sheets, *, rooted=False):
    """Build a workbook. ``rooted`` writes "/xl/worksheets/..." targets, as LME does."""
    shared = []
    prefix = "/xl/" if rooted else ""

    def cell(column, row_number, value):
        letters = ""
        index = column
        while index:
            index, remainder = divmod(index - 1, 26)
            letters = chr(65 + remainder) + letters
        ref = f"{letters}{row_number}"
        if isinstance(value, str):
            shared.append(value)
            return f'<c r="{ref}" t="s"><v>{len(shared) - 1}</v></c>'
        return f'<c r="{ref}"><v>{value}</v></c>'

    payload = BytesIO()
    with ZipFile(payload, "w") as archive:
        overrides = "".join(
            f'<Override PartName="/xl/worksheets/sheet{index}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for index in range(1, len(sheets) + 1)
        )
        archive.writestr("[Content_Types].xml", "<?xml version=\"1.0\"?><Types xmlns=\"http://schemas.openxmlformats.org/package/2006/content-types\">"
                         "<Default Extension=\"xml\" ContentType=\"application/xml\"/>" + overrides + "</Types>")
        rels = "".join(
            f'<Relationship Id="rId{index}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="{prefix}worksheets/sheet{index}.xml"/>'
            for index in range(1, len(sheets) + 1)
        )
        archive.writestr("xl/_rels/workbook.xml.rels", "<?xml version=\"1.0\"?><Relationships xmlns=\"http://schemas.openxmlformats.org/package/2006/relationships\">"
                         + rels + "</Relationships>")
        sheet_nodes = "".join(
            f'<sheet name="{escape(name)}" sheetId="{index}" r:id="rId{index}"/>'
            for index, (name, _rows) in enumerate(sheets, 1)
        )
        archive.writestr("xl/workbook.xml", "<?xml version=\"1.0\"?><workbook xmlns=\"http://schemas.openxmlformats.org/spreadsheetml/2006/main\" "
                         "xmlns:r=\"http://schemas.openxmlformats.org/officeDocument/2006/relationships\"><sheets>"
                         + sheet_nodes + "</sheets></workbook>")
        for index, (_name, rows) in enumerate(sheets, 1):
            body = ["<?xml version=\"1.0\"?><worksheet xmlns=\"http://schemas.openxmlformats.org/spreadsheetml/2006/main\"><sheetData>"]
            for row_number, row in enumerate(rows, 1):
                body.append(f'<row r="{row_number}">')
                for column, value in enumerate(row, 1):
                    if value is not None:
                        body.append(cell(column, row_number, value))
                body.append("</row>")
            body.append("</sheetData></worksheet>")
            archive.writestr(f"xl/worksheets/sheet{index}.xml", "".join(body))
        strings = "".join(f"<si><t>{escape(value)}</t></si>" for value in shared)
        archive.writestr("xl/sharedStrings.xml", "<?xml version=\"1.0\"?><sst xmlns=\"http://schemas.openxmlformats.org/spreadsheetml/2006/main\">"
                         + strings + "</sst>")
    return payload.getvalue()


# Layout of SSGA's holdings-daily-us-en-spy.xlsx as served on 2026-12-09:
# three label rows, the date as "As of DD-Mon-YYYY", a blank row, then the
# table. Issuers, identifiers and numbers are synthetic.
SPY_SSGA_ROWS = [
    ["Fund Name:", "Example S&P 500 ETF Trust"],
    ["Ticker Symbol:", "SPY"],
    ["Holdings:", "As of 07-Dec-2026"],
    [],
    ["Name", "Ticker", "Identifier", "SEDOL", "Weight", "Sector", "Shares Held", "Local Currency"],
    ["ALPHA CORP", "AAA", "000000001", "0000001", 7.5, "-", 1000.0, "USD"],
    ["BETA CORP CLASS B", "BBB.B", "000000002", "0000002", 0.25, "-", 200.0, "USD"],
    ["DOLLAR STORES INC", "DLR", "000000003", "0000003", 0.05, "-", 30.0, "USD"],
    ["US DOLLAR", "-", "999USDZ92", "-", 0.15, "-", 12345.67, "USD"],
    ["CONTRA GAMMA INCORPO", "0000000D", "000000004", "-", 0.000003, "-", 40.0, "USD"],
    [],
    ["Past performance does not guarantee future results."],
]

# Shape of Invesco's dng-api holdings JSON for QQQ as served on 2026-12-09.
QQQ_INVESCO_JSON = {
    "cusip": "QQQ", "effectiveDate": "2026-12-07", "effectiveBusinessDate": "2026-12-07", "totalNumberOfHoldings": 7,
    "holdings": [
        {"ticker": "AAA", "issuerName": "Alpha Corp", "units": 500, "percentageOfTotalNetAssets": 8.5,
         "securityTypeName": "Common Stock", "securityTypeCode": "COM"},
        {"ticker": "DDD", "issuerName": "Delta &amp; Sons NV", "units": 60, "percentageOfTotalNetAssets": 0.6,
         "securityTypeName": "American Depository Receipt - NY", "securityTypeCode": "DRNY"},
        {"ticker": "NQZ6", "issuerName": "CME E-Mini NASDAQ 100 Index Future", "units": 10, "percentageOfTotalNetAssets": 0.15,
         "securityTypeName": "Index Future", "securityTypeCode": "IFUT"},
        {"ticker": "USD", "issuerName": "CASH &amp; EQUIVALENTS", "units": 1000.5, "percentageOfTotalNetAssets": 0.1,
         "securityTypeName": "Currency", "securityTypeCode": "CURR"},
        {"ticker": None, "issuerName": "CASH COLLATERAL", "units": 900.1, "percentageOfTotalNetAssets": 0.02,
         "securityTypeName": "Currency Collateral", "securityTypeCode": "CURRCOL"},
        {"ticker": None, "issuerName": "CONTRA FUTURE FUTURE DEC 18 26", "units": -10, "percentageOfTotalNetAssets": -0.15,
         "securityTypeName": "Synthetic Cash", "securityTypeCode": "SYN"},
        {"ticker": "USDPDV", "issuerName": "USD Pending Dividends", "units": 5, "percentageOfTotalNetAssets": 0.001,
         "securityTypeName": "Currency", "securityTypeCode": "CURR"},
    ],
}

SF_ROW = "".join(f"<tr><td>其中：{name}</td><td>{index + 1}</td></tr>" for index, name in enumerate(SF_FLOW_ITEMS))


class RemainingParserTest(unittest.TestCase):
    def test_parsers_keep_official_values_and_drop_excluded_rows(self):
        rates = parse_ecb_key_rates(
            "KEY,TIME_PERIOD,OBS_VALUE\n"
            "B.U2.EUR.4F.KR.DFR.LEV,2024-01-01,4\n"
            "B.U2.EUR.4F.KR.MRR_FR.LEV,2024-02-01,4.5\n"
        )
        self.assertEqual({(row["series_id"], row["obs_date"]) for row in rates}, {("DFR", "2024-01-01"), ("MRR_FR", "2024-02-01")})
        self.assertNotIn(("DFR", "2024-02-01"), {(row["series_id"], row["obs_date"]) for row in rates})
        fx = parse_ecb_fx("KEY,TIME_PERIOD,OBS_VALUE\nEXR.D.USD.EUR.SP00.A,2024-01-02,1.09\nEXR.D.RUB.EUR.SP00.A,2024-01-02,90\n")
        self.assertEqual([(row["currency"], row["quote"]) for row in fx], [("USD", "foreign per 1 EUR")])
        bis = parse_bis_policy(
            "REF_AREA,TIME_PERIOD,OBS_VALUE,TITLE\n"
            "US,2024-01-02,5.5,Central bank policy rates - United States - Daily\n"
            "DE,2024-01-02,1,Central bank policy rates - Germany - Daily\n"
            "XM,2024-01-03,,Central bank policy rates - Euro area - Daily\n"
            "XM,2024-01-02,4,Central bank policy rates - Euro area - Daily\n"
        )
        self.assertEqual({row["ref_area"] for row in bis}, {"US", "XM"})
        self.assertNotIn("DE", BIS_POLICY_AREAS)
        self.assertIn("XM", BIS_POLICY_AREAS)
        h6 = parse_fed_package(
            "Series Description,M2\nUnit,Bil. of $\nMultiplier,1000000000\nCurrency,USD\nTime Period,M2SL\n2024-01,21000\n",
            "H6",
        )[0]
        self.assertEqual((h6["value"], h6["multiplier"], h6["obs_date"]), ("21000", "1000000000", "2024-01-31"))
        h10 = parse_fed_package(
            "Unit,USD,JPY\nCurrency,EUR,JPY\nTime Period,RXI$US_N.A,RXI_N.A\n2024-01-02,1.08,148.2\n",
            "H10",
        )
        self.assertEqual({row["series_id"]: row["quote"] for row in h10}, {
            "RXI$US_N.A": "USD per 1 EUR",
            "RXI_N.A": "JPY per 1 USD",
        })
        cot = parse_cftc_other([
            {"cftc_contract_market_code": "088691", "contract_market_name": "GOLD", "report_date_as_yyyy_mm_dd": "2024-01-02",
             "noncomm_positions_long_all": "9", "noncomm_positions_short_all": "1", "open_interest_all": "10"},
            {"cftc_contract_market_code": "067651", "contract_market_name": "WTI CRUDE OIL", "report_date_as_yyyy_mm_dd": "2024-01-02",
             "noncomm_positions_long_all": "300", "noncomm_positions_short_all": "100", "open_interest_all": "800"},
            {"cftc_contract_market_code": "088692", "contract_market_name": "MICRO GOLD", "report_date_as_yyyy_mm_dd": "2024-01-02",
             "noncomm_positions_long_all": "1", "noncomm_positions_short_all": "1", "open_interest_all": "2"},
        ])
        self.assertEqual([row["market_code"] for row in cot], ["067651"])
        self.assertEqual(cot[0]["noncomm_net"], "200")
        gas = parse_gas_storage_page(GAS_PAGE)
        self.assertEqual(gas, [{
            "series_id": "L48_BCF", "series_title": "美国本土48州地下工作气库存", "obs_date": "2024-01-05",
            "value": "3500", "unit": "十亿立方英尺", "source": "EIA",
        }, {
            "series_id": "L48_BCF", "series_title": "美国本土48州地下工作气库存", "obs_date": "2024-01-12",
            "value": "3336", "unit": "十亿立方英尺", "source": "EIA",
        }])
        with self.assertRaisesRegex(IngestError, "EIA 周度页面不是 L48_BCF"):
            parse_gas_storage_page(GAS_PAGE.replace("Lower 48 States", "East Region"))
        with self.assertRaises(IngestError):
            parse_lme_stock(xlsx([("Closing Stock", [
                ["BusinessDate", *["AA", "AH", "CA", "CO", "NA", "NI", "PB", "SN", "ZS"], "Total"],
                ["2024-01-02", 1, 1, 1, 1, 1, 1, 1, 1, 1, 99],
            ])]))
        self.assertEqual(parse_ishares_snapshot("Shares Outstanding 10 as of Jan 2, 2024", "IAU"), [])
        self.assertEqual(parse_ishares_snapshot(ISHARES_TAGGED_PAGE, "SLV"), [{
            "ticker": "SLV", "as_of": "2024-01-02", "source": "iShares",
            "tons": "12345.67", "ounces": "396912345.5", "nav_usd": "9876543210",
        }])
        self.assertEqual(parse_ishares_snapshot(
            '<div><span>Shares Outstanding</span><span>10</span><div>as of<!-- --> Jan 2, 2024</div></div>', "IAU"), [])
        with self.assertRaises(IngestError):
            parse_ishares_snapshot(ISHARES_TAGGED_PAGE.replace("Jan 02, 2024</div></div><div data-id=\"o\"",
                                                               "Jan 03, 2024</div></div><div data-id=\"o\""), "SLV")
        holdings = parse_etf_holdings(xlsx([("holdings", [
            ["2024-01-02"],
            ["Name", "Ticker", "Weight", "Shares Held", "Price"],
            ["Cash", "USD", 1, 10, 1],
            ["Apple", "AAPL", 7.1, 100, 190],
        ])]), "SPY")
        self.assertEqual(holdings[0]["ticker"], "AAPL")
        self.assertNotIn("price", holdings[0])
        sf = parse_sf_flow(page("2024年1—2月社会融资规模增量统计表", f"<table><tr><td>社会融资规模</td><td>9999</td></tr>{SF_ROW}</table>"))
        self.assertEqual({row["item_code"] for row in sf}, set(SF_FLOW_ITEMS))
        self.assertNotIn("社会融资规模", {row["item_code"] for row in sf})
        with self.assertRaises(IngestError):
            parse_sf_flow(page("2024年1—2月社会融资规模增量统计表", "<table><tr><td>社会融资规模</td><td>1</td></tr></table>"))
        fund = parse_gov_fund(page(
            "2024年1—2月财政收支情况",
            "全国政府性基金预算收入800亿元，同比增长3%。",
        ))
        self.assertEqual([row["indicator_code"] for row in fund], ["fund_rev_cum", "fund_rev_yoy"])
        with self.assertRaises(IngestError):
            parse_hubei_labor(page("2024年1—6月湖北就业", "<p>全国城镇调查失业率 5.0</p>"), HUBEI_PINNED)
        with self.assertRaises(IngestError):
            parse_fiscal_year(page("2024年全年财政收支情况", "全国一般公共预算收入210000亿元。"), "")
        fx_url = "https://www.safe.gov.cn/safe/2024/a.html"
        self.assertEqual(parse_fx_year(page("官方储备资产（2024年）", "项目说明。"), fx_url), [])
        fx = parse_fx_year(page("官方储备资产（2024年）", "年末外汇储备32322亿美元。"), fx_url)
        self.assertEqual(fx[0]["source_url"], fx_url)
        self.assertEqual(fx[0]["period_end"], "2024-12-31")

    def test_profiles_publish_every_new_table_without_touching_old_keys(self):
        profiles = load_profiles()
        self.assertEqual(len(OFFICIAL_DATASET_IDS), 44)
        for dataset_id in (
            "ecb_key_rate", "ecb_yield_curve", "ecb_fx", "bis_policy_rate", "fed_h6_money", "fed_h10_fx",
            "cftc_futures_cot", "eia_weekly_stocks", "lme_closing_stock", "issuer_bullion_holding",
            "us_etf_constituent", "cn_sf_flow", "cn_budget_rev", "cn_gov_fund", "cn_house_sales",
            "cn_cb_assets", "cn_annual_release", "hb_labor_ss",
        ):
            self.assertEqual(profiles[dataset_id]["provider"], "official")
            self.assertNotIn("public", profiles[dataset_id])
            self.assertNotIn("已获单独授权", profiles[dataset_id]["description"])
        self.assertEqual(profiles["cftc_comex_gold"]["key"], ["report_date"])
        self.assertEqual(profiles["eia_weekly_petroleum"]["key"], ["series_id", "obs_date"])
        self.assertEqual(business_tables["cftc_comex_gold"].name, "cftc_comex_gold")
        store = Store(self._url())
        self.addCleanup(store.close)
        store.initialize()
        catalog = PublicQuery(store, profiles, b"x" * 32).datasets(SimpleNamespace(scopes=None, csv=False))
        ids = {item["id"] for item in catalog["datasets"]}
        self.assertTrue(set(OFFICIAL_DATASET_IDS) <= ids)
        self.assertIn("LME", next(item["description"] for item in catalog["datasets"] if item["id"] == "lme_closing_stock"))

    def test_one_shot_import_keeps_only_public_lme_totals(self):
        def batch(batch_id, source):
            return {
                "batch_id": batch_id, "product_id": 289, "scope_kind": "future", "scope_key": "CA",
                "window_start": "2024-01-01", "window_end": "2024-01-31", "source_name": source,
                "method_version": "v1", "recorded_at": 1,
            }
        def fact(batch_id, metal, value):
            return {
                "batch_id": batch_id, "record_key": f"{metal}:2024-01-02", "event_date": "2024-01-02",
                "payload_json": json.dumps({"tradeDate": "2024-01-02", "futureCode": metal, "inventoryClose": value}),
            }
        mapped, _summary = map_snapshot({
            "us_macro_monthly": [],
            "gold_cot_weekly": [],
            "open_supplementary_batch": [
                batch("public", "LME:official-public-closing-stock"),
                batch("licensed", "LME:licensed-warehouse-export"),
            ],
            "open_supplementary_fact": [fact("public", "CA", 100), fact("licensed", "CA", 999)],
        })
        self.assertEqual(mapped["lme_closing_stock"], [{
            "metal_code": "CA", "trade_date": "2024-01-02", "inventory_close": "100",
            "unit": "公吨", "source": "LME",
        }])

    def test_missing_annual_index_completes_and_keeps_only_documented_rows(self):
        article = "https://gks.mof.gov.cn/tongjishuju/2024/full.html"
        fiscal = page(
            "2024年全年财政收支情况",
            "全国一般公共预算收入210000亿元。全国一般公共预算支出180000亿元。",
        )
        index = '<html><a href="2024/full.html">2024年全年财政收支情况</a></html>'

        def respond(request):
            url = str(request.url)
            if url == "https://gks.mof.gov.cn/tongjishuju/":
                return httpx.Response(200, text=index)
            if url == article:
                return httpx.Response(200, text=fiscal)
            if url in {
                "https://www.nfra.gov.cn/cn/view/pages/ItemList.html?itemId=927&itemPId=923",
                "https://www.safe.gov.cn/safe/whfx/index.html",
                "https://www.stats.gov.cn/sj/zxfb/",
            }:
                return httpx.Response(404, text="missing")
            raise AssertionError(url)

        store = Store(self._url())
        self.addCleanup(store.close)
        store.initialize()
        profiles = load_profiles()
        self.assertNotIn("public", profiles["cn_annual_release"])
        client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        report = run_ingestion(
            store, profiles, ["cn_annual_release"], client=client, mode="history",
            start="2024-01-01", end="2024-12-31", today="2025-01-15",
        )
        client.close()
        self.assertEqual(report["datasets"][0]["status"], "complete", report)
        self.assertEqual(report["datasets"][0]["failed"], 0)
        rows = store.query_rows(profiles["cn_annual_release"])["rows"]
        self.assertTrue(rows)
        self.assertTrue(all(row["source_url"] == article for row in rows))

        def unavailable(request):
            raise AssertionError(request.url)

        again = OfficialClient(transport=httpx.MockTransport(unavailable), min_interval=0)
        resumed = run_ingestion(
            store, profiles, ["cn_annual_release"], client=again, mode="history",
            start="2024-01-01", end="2024-12-31", today="2025-01-15",
        )
        again.close()
        self.assertEqual(resumed["attempted_partitions"], 0)

        empty_store = Store(self._url())
        self.addCleanup(empty_store.close)
        empty_store.initialize()

        def missing(_request):
            return httpx.Response(404, text="missing")

        empty_client = OfficialClient(transport=httpx.MockTransport(missing), min_interval=0)
        empty = run_ingestion(
            empty_store, profiles, ["cn_annual_release"], client=empty_client, mode="history",
            start="2024-01-01", end="2024-12-31", today="2025-01-15",
        )
        empty_client.close()
        self.assertEqual(empty["datasets"][0]["status"], "complete", empty)
        self.assertEqual(empty["datasets"][0]["failed"], 0)
        self.assertEqual(empty_store.row_count("cn_annual_release"), 0)
        partitions = empty_store.list_partitions("cn_annual_release")
        self.assertEqual({item["status"] for item in partitions}, {"empty"})

    def _collect(self, store, dataset, respond):
        client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        try:
            return run_ingestion(
                store, load_profiles(), [dataset], client=client, mode="history",
                start="2024-01-01", end="2024-12-31", today="2025-01-15",
            )["datasets"][0]
        finally:
            client.close()

    def _store(self):
        store = Store(self._url())
        self.addCleanup(store.close)
        store.initialize()
        return store

    def test_missing_annual_article_is_skipped_with_a_warning(self):
        good = "https://gks.mof.gov.cn/tongjishuju/2024/full.html"
        gone = "https://gks.mof.gov.cn/tongjishuju/2024/removed.html"
        fiscal = page(
            "2024年全年财政收支情况",
            "全国一般公共预算收入210000亿元。全国一般公共预算支出180000亿元。",
        )
        index = ('<html><a href="2024/removed.html">2024年全年财政收支情况（旧稿）</a>'
                 '<a href="2024/full.html">2024年全年财政收支情况</a></html>')

        def respond(request):
            url = str(request.url)
            if url == "https://gks.mof.gov.cn/tongjishuju/":
                return httpx.Response(200, text=index)
            if url == good:
                return httpx.Response(200, text=fiscal)
            if url == gone or "nfra.gov.cn" in url or "safe.gov.cn" in url or "stats.gov.cn" in url:
                return httpx.Response(404, text="missing")
            raise AssertionError(url)

        store = self._store()
        profiles = load_profiles()
        report = self._collect(store, "cn_annual_release", respond)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(report["failed"], 0)
        self.assertIn(gone, report["message"])
        rows = store.query_rows(profiles["cn_annual_release"])["rows"]
        self.assertTrue(rows)
        self.assertTrue(all(row["source_url"] == good for row in rows))
        partitions = store.list_partitions("cn_annual_release")
        self.assertEqual({item["status"] for item in partitions}, {"complete"})
        self.assertTrue(all(gone in item["message"] and "已跳过" in item["message"] for item in partitions))

        def unavailable(request):
            raise AssertionError(request.url)

        resumed = run_ingestion(
            store, profiles, ["cn_annual_release"],
            client=OfficialClient(transport=httpx.MockTransport(unavailable), min_interval=0), mode="history",
            start="2024-01-01", end="2024-12-31", today="2025-01-15",
        )
        self.assertEqual(resumed["attempted_partitions"], 0)

    def test_missing_monthly_article_does_not_stop_the_other_articles(self):
        gone = "https://gks.mof.gov.cn/tongjishuju/2024/feb.html"
        index = ('<html><a href="2024/feb.html">2024年1—2月财政收支情况</a>'
                 '<a href="2024/mar.html">2024年1—3月财政收支情况</a></html>')
        march = page("2024年1—3月财政收支情况", "全国政府性基金预算收入1200亿元，同比增长4%。")

        def respond(request):
            url = str(request.url)
            if url == "https://gks.mof.gov.cn/tongjishuju/":
                return httpx.Response(200, text=index)
            if url == "https://gks.mof.gov.cn/tongjishuju/2024/mar.html":
                return httpx.Response(200, text=march)
            if url in {gone, "https://gks.mof.gov.cn/tongjishuju/index_1.html"}:
                return httpx.Response(404, text="missing")
            raise AssertionError(url)

        store = self._store()
        report = self._collect(store, "cn_gov_fund", respond)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(report["failed"], 0)
        rows = store.query_rows(load_profiles()["cn_gov_fund"])["rows"]
        self.assertEqual({row["period_end"] for row in rows}, {"2024-03-31"})
        partitions = store.list_partitions("cn_gov_fund")
        self.assertTrue(partitions)
        self.assertTrue(all(gone in item["message"] for item in partitions))

    def test_missing_central_bank_sheet_leaves_an_empty_window_with_a_warning(self):
        index = "https://www.pbc.gov.cn/diaochatongjisi/116219/116319/2024ntjsj/index.html"
        gone = "https://www.pbc.gov.cn/diaochatongjisi/116219/116319/2024ntjsj/sheet.htm"

        def respond(request):
            url = str(request.url)
            if url == index:
                return httpx.Response(200, text='<table><tr><td>货币当局资产负债表</td><td><a href="sheet.htm">htm</a></td></tr></table>')
            if url == gone:
                return httpx.Response(404, text="missing")
            raise AssertionError(url)

        store = self._store()
        report = self._collect(store, "cn_cb_assets", respond)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(report["failed"], 0)
        self.assertEqual(store.row_count("cn_cb_assets"), 0)
        partitions = store.list_partitions("cn_cb_assets")
        self.assertEqual({item["status"] for item in partitions}, {"empty"})
        self.assertTrue(all(gone in item["message"] for item in partitions))

    def test_history_uses_fixtures_and_does_not_repeat_a_finished_partition(self):
        recent = (_today() - timedelta(days=10)).isoformat()

        def respond(request):
            url = str(request.url)
            if "data-api.ecb.europa.eu" in url and "DFR" in url:
                return httpx.Response(200, text="KEY,TIME_PERIOD,OBS_VALUE\nB.U2.EUR.4F.KR.DFR.LEV,2024-01-02,4\n")
            if "6dca-aqww" in url:
                return httpx.Response(200, json=[
                    {"cftc_contract_market_code": "088691", "contract_market_name": "GOLD", "report_date_as_yyyy_mm_dd": "2024-01-02",
                     "noncomm_positions_long_all": "9", "noncomm_positions_short_all": "1", "open_interest_all": "10"},
                    {"cftc_contract_market_code": "067651", "contract_market_name": "WTI", "report_date_as_yyyy_mm_dd": "2024-01-02",
                     "noncomm_positions_long_all": "300", "noncomm_positions_short_all": "100", "open_interest_all": "800"},
                ])
            if url == lme_workbook_url(int(recent[:4]), int(recent[5:7])):
                metals = ["AA", "AH", "CA", "CO", "NA", "NI", "PB", "SN", "ZS"]
                return httpx.Response(200, content=xlsx([("Closing Stock", [
                    ["BusinessDate", *metals, "Total"],
                    [recent, 1, 1, 1, 1, 1, 1, 1, 1, 1, 9],
                ])]))
            if "lme.com/-/media/" in url:
                return httpx.Response(302, headers={"location": "/system-pages/404-page"})
            raise AssertionError(url)

        store = Store(self._url())
        self.addCleanup(store.close)
        store.initialize()
        profiles = load_profiles()
        client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        ecb = run_ingestion(
            store, profiles, ["ecb_key_rate"], client=client, mode="history",
            start="2024-01-01", end="2024-01-05", today="2024-02-01",
        )
        self.assertEqual(ecb["datasets"][0]["status"], "complete", ecb)
        self.assertEqual(store.query_rows(profiles["ecb_key_rate"])["rows"][0]["series_id"], "DFR")
        again = OfficialClient(transport=httpx.MockTransport(lambda request: (_ for _ in ()).throw(AssertionError(request.url))), min_interval=0)
        resumed = run_ingestion(
            store, profiles, ["ecb_key_rate"], client=again, mode="history",
            start="2024-01-01", end="2024-01-05", today="2024-02-01",
        )
        again.close()
        self.assertEqual(resumed["attempted_partitions"], 0)
        cftc = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        other = run_ingestion(
            store, profiles, ["cftc_futures_cot"], client=cftc, mode="history",
            start="2024-01-01", end="2024-01-05", today="2024-02-01",
        )
        cftc.close()
        self.assertEqual(other["datasets"][0]["status"], "complete", other)
        markets = {row["market_code"] for row in store.query_rows(profiles["cftc_futures_cot"])["rows"]}
        self.assertEqual(markets, {"067651"})
        self.assertEqual(store.query_rows(profiles["cftc_comex_gold"])["rows"], [])
        lme = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        stocks = run_ingestion(
            store, profiles, ["lme_closing_stock"], client=lme, mode="history",
            start=recent, end=recent, today=recent,
        )
        lme.close()
        client.close()
        self.assertEqual(stocks["datasets"][0]["status"], "complete", stocks)
        saved = store.query_rows(profiles["lme_closing_stock"], code="CA")["rows"]
        self.assertEqual(saved[0]["inventory_close"], "1")
        self.assertEqual(len(store.query_rows(profiles["lme_closing_stock"])["rows"]), 9)

    def test_lme_reads_monthly_workbooks_by_name_and_skips_an_unposted_month(self):
        metals = ["AA", "AH", "CA", "CO", "NA", "NI", "PB", "SN", "ZS"]
        today = _today()
        this_month = (today.year, today.month)
        last_month = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
        before = (last_month[0] - 1, 12) if last_month[1] == 1 else (last_month[0], last_month[1] - 1)
        newest_day = date(*last_month, 3)
        serial = float((newest_day - date(1899, 12, 30)).days)

        def book(*rows):
            # Live layout: title rows, a header in column C, dates as Excel serials.
            return xlsx([("Closing Stock", [
                [None, None, "LME Monthly Stock Report"],
                [None, None, "BusinessDate", *metals, "Total"],
                *rows,
            ])], rooted=True)

        requested = []

        def respond(request):
            url = str(request.url)
            requested.append(url)
            if url == lme_workbook_url(*last_month):
                return httpx.Response(200, content=book([None, None, serial, *range(1, 10), 45]))
            if url in {lme_workbook_url(*this_month), lme_workbook_url(*before)}:
                return httpx.Response(302, headers={"location": "/system-pages/404-page"})
            raise AssertionError(url)

        client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        self.addCleanup(client.close)
        result = client.query(load_profiles()["lme_closing_stock"], {
            "start_date": date(*before, 1).isoformat(), "end_date": today.isoformat(),
        })
        self.assertEqual({row["trade_date"] for row in result}, {newest_day.isoformat()})
        self.assertEqual(next(row for row in result if row["metal_code"] == "CA")["inventory_close"], "3")
        self.assertEqual(len(result.warnings), 1)
        self.assertIn(lme_workbook_url(*before), result.warnings[0])
        self.assertFalse(any("404-page" in url or "Stocks-summary?" in url for url in requested))

        def challenged(request):
            return httpx.Response(403, headers={"cf-mitigated": "challenge"}, text="<title>Just a moment...</title>")

        blocked = OfficialClient(transport=httpx.MockTransport(challenged), min_interval=0)
        self.addCleanup(blocked.close)
        with self.assertRaisesRegex(Exception, "Cloudflare 人机验证"):
            blocked.query(load_profiles()["lme_closing_stock"], {
                "start_date": today.isoformat(), "end_date": today.isoformat(),
            })

    def test_etf_holdings_parse_live_layouts(self):
        spy = parse_etf_holdings(xlsx([("holdings", SPY_SSGA_ROWS)]), "SPY")
        self.assertEqual([row["ticker"] for row in spy], ["AAA", "BBB.B", "DLR"])
        self.assertEqual({row["holdings_date"] for row in spy}, {"2026-12-07"})
        self.assertEqual(spy[0], {
            "fund": "SPY", "holdings_date": "2026-12-07", "ticker": "AAA", "name": "ALPHA CORP",
            "weight": "7.5", "shares": "1000", "source": "SSGA",
        })
        qqq = parse_invesco_holdings(json.dumps(QQQ_INVESCO_JSON).encode(), "QQQ")
        self.assertEqual([row["ticker"] for row in qqq], ["AAA", "DDD"])
        self.assertEqual(qqq[1], {
            "fund": "QQQ", "holdings_date": "2026-12-07", "ticker": "DDD", "name": "Delta & Sons NV",
            "weight": "0.6", "shares": "60", "source": "Invesco",
        })
        shell = b"<!--\n* This file is created specifically ...\n-->\n<!DOCTYPE html><html></html>"
        with self.assertRaisesRegex(IngestError, "QQQ 持仓接口不是 JSON（上游返回了网页）"):
            parse_invesco_holdings(shell, "QQQ")
        with self.assertRaisesRegex(IngestError, "SPY 持仓文件不是 xlsx（上游返回了网页）"):
            parse_etf_holdings(shell, "SPY")
        undated = [row for row in SPY_SSGA_ROWS if row[:1] != ["Holdings:"]]
        with self.assertRaisesRegex(IngestError, "SPY 持仓文件前 12 行找不到持仓日"):
            parse_etf_holdings(xlsx([("holdings", undated)]), "SPY")
        with self.assertRaisesRegex(IngestError, "QQQ 持仓接口没有 effectiveDate"):
            parse_invesco_holdings(json.dumps({**QQQ_INVESCO_JSON, "effectiveDate": None}).encode(), "QQQ")

    def test_etf_constituent_ingests_both_funds_and_rejects_bad_shard_without_rows(self):
        qqq_body = {"value": json.dumps(QQQ_INVESCO_JSON)}

        def respond(request):
            url = str(request.url)
            if url == SPY_PAGE:
                return httpx.Response(200, text='<html><a href="/library-content/x/holdings-daily-us-en-spy.xlsx">Daily</a></html>')
            if url.endswith("holdings-daily-us-en-spy.xlsx"):
                return httpx.Response(200, content=xlsx([("holdings", SPY_SSGA_ROWS)]))
            if url == QQQ_URL:
                return httpx.Response(200, text=qqq_body["value"])
            raise AssertionError(url)

        store = Store(self._url())
        self.addCleanup(store.close)
        store.initialize()
        profiles = load_profiles()
        window = {"mode": "history", "start": "2026-12-07", "end": "2026-12-07", "today": "2026-12-09"}
        qqq_body["value"] = "<!DOCTYPE html><html></html>"
        client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        failed = run_ingestion(store, profiles, ["us_etf_constituent"], client=client, **window)
        self.assertEqual(failed["datasets"][0]["status"], "failed", failed)
        self.assertIn("QQQ 持仓接口不是 JSON", failed["datasets"][0]["message"])
        self.assertEqual(store.query_rows(profiles["us_etf_constituent"])["rows"], [])
        qqq_body["value"] = json.dumps(QQQ_INVESCO_JSON)
        done = run_ingestion(store, profiles, ["us_etf_constituent"], client=client, **window)
        client.close()
        self.assertEqual(done["datasets"][0]["status"], "complete", done)
        saved = store.query_rows(profiles["us_etf_constituent"], limit=50)["rows"]
        self.assertEqual(sorted((row["fund"], row["ticker"]) for row in saved),
                         [("QQQ", "AAA"), ("QQQ", "DDD"), ("SPY", "AAA"), ("SPY", "BBB.B"), ("SPY", "DLR")])

    def _url(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return f"sqlite:///{Path(temp.name, 'finance.sqlite3')}"


if __name__ == "__main__":
    unittest.main()
