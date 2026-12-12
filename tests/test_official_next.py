"""Next official batch: fixtures only, no live upstreams."""

from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from xml.sax.saxutils import escape
from zipfile import ZipFile
import unittest

import httpx

from financedb.catalog import catalog_snapshot, load_profiles
from financedb.ingest import IngestError, run_ingestion
from financedb.business_tables import business_tables, project_fields
from financedb.official_next import (
    FRED_NEXT, _fred_rows, parse_budget, parse_cfets, parse_credit_text, parse_fai, parse_retail, parse_tight_oil,
    parse_trade,
)
from financedb.official_sources import OFFICIAL_DATASET_IDS, OfficialClient
from financedb.public_query import PublicQuery
from financedb.storage import Store


def page(title, body, published="2024-03-18"):
    return (
        f"<html><head><meta name=\"pubDate\" content=\"{published}\"><title>{title}</title></head>"
        f"<body>{body}</body></html>"
    )


def xlsx(sheets, extra=()):
    shared = []

    def cell(column, row_number, value):
        ref = f"{chr(64 + column)}{row_number}"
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
            f'<Relationship Id="rId{index}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{index}.xml"/>'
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
        archive.writestr("xl/drawings/drawing1.xml", "<?xml version=\"1.0\"?><xdr:wsDr xmlns:xdr=\"http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing\">"
                         "Monthly U.S. tight oil production by formation million barrels per day</xdr:wsDr>")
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
        for name, content in extra:
            archive.writestr(name, content)
    return payload.getvalue()


RETAIL = page("2024年1—2月社会消费品零售总额增长", """
<p>社会消费品零售总额，单位亿元</p>
<table><tr><td>城镇</td><td>100.1</td><td>2.1</td><td>200.2</td><td>3.2</td></tr>
<tr><td>乡村</td><td>10</td><td>1.5</td><td>20</td><td>1.1</td></tr></table>""")
INDEX = '<html><a href="https://www.stats.gov.cn/sj/zxfb/retail.html" title="2024年1—2月社会消费品零售总额增长">2024年1—2月社会消费品零售总额增长</a></html>'
CREDIT = """金融机构人民币信贷收支表
Unit:100 Million Yuan
2024.01 2024.02
各项存款 100.5 101.2
资金运用总计 200 201
"""
# Layout of the 2026 PBOC table (pypdf layout text): Chinese and English labels,
# repeated sub-items under different parents, fewer months than columns.
CREDIT_2026 = """                金融机构人民币信贷收支表
Summary of Sources And Uses of Credit Funds of Financial Institutions（in RMB）
                                                   单位：亿元
                                       Unit:100 Million Yuan
   项目 Item                         2026.01         2026.02        2026.03
来源方项目\xa0Funds\xa0Sources
一、各项存款\xa0Total\xa0Deposits                 300     310
        （一）境内存款\xa0Domestic\xa0Deposits     290     300
                  1.住户存款\xa0Deposits\xa0of\xa0Households   150   160
                   （1）活期存款\xa0Demand\xa0\xa0Deposits       40    41
                  2.非金融企业存款\xa0Deposits\xa0of\xa0Non-financial\xa0Enterprises   80  81
                  （1）活期存款\xa0Demand\xa0\xa0Deposits       20    21
资金来源总计\xa0Total\xa0Funds\xa0Sources          500     510
运用方项目\xa0Funds\xa0Uses
一、各项贷款\xa0Total\xa0Loans                     400     410
                  （1）短期贷款\xa0Short-term\xa0\xa0Loans   30   31
消费贷款\xa0Consumption\xa0Loans                     10      11
（2）\xa0中长期贷款\xa0Mid\xa0&\xa0Long-term\xa0\xa0Loans   50   51
消费贷款\xa0Consumption\xa0Loans                     12      13
五、中央银行外汇占款Foreign Exchange                 7       8
资金运用总计\xa0Total\xa0Funds\xa0Uses            500     510
注：1.本表机构包括中国人民银行。 2026 1
"""
# The monthly NBS release since 2026: the month is only in the title, the
# table row carries the section number 六.
TRADE_MONTHLY = page("10月份国民经济运行总体平稳 - 国家统计局", """
<p>（2026年11月16日）国家统计局 10月份，货物进出口总额48683亿元。</p><table>
<tr><td>六、进出口总额（亿元）</td><td>48683</td><td>31.2</td><td>448100</td><td>20.0</td></tr>
<tr><td>出口额</td><td>27905</td><td>28.7</td><td>259866</td><td>17.6</td></tr>
<tr><td>进口额</td><td>20778</td><td>34.7</td><td>188234</td><td>23.6</td></tr></table>
<p>注：2.进出口数据来源于海关总署。</p>""", published="2026-11-16")
PBOC = '<html><table><tr><td>金融机构人民币信贷收支表</td><td><a href="https://www.pbc.gov.cn/credit.pdf">下载</a></td></tr><tr><td>存款类金融机构人民币信贷收支表</td><td><a href="https://www.pbc.gov.cn/other.pdf">下载</a></td></tr></table></html>'


def fred_csv():
    lines = ["DATE,VALUE"]
    for index in range(13):
        month = index % 12 + 1
        year = 2022 + index // 12
        value = "110" if index == 12 else "100"
        lines.append(f"{year}-{month:02d}-01,{value}")
    return "\n".join(lines)


def safe_book(value="12.5"):
    labels = [
        "2.2金融账户", "资产", "负债", "2.2.1.1直接投资", "2.2.1.1.1直接投资资产", "2.2.1.1.1.1股权", "2.2.1.1.1.2债务",
        "2.2.1.1.2直接投资负债", "2.2.1.1.2.1股权", "2.2.1.1.2.2债务", "2.2.1.2证券投资", "2.2.1.2.1证券投资资产",
        "2.2.1.2.1.1股权", "2.2.1.2.1.2债券", "2.2.1.2.2证券投资负债", "2.2.1.2.2.1股权", "2.2.1.2.2.2债券",
        "2.2.1.3金融衍生工具", "2.2.1.3.1资产", "2.2.1.3.2负债", "2.2.1.4其他投资", "2.2.1.4.1其他投资资产",
        "2.2.1.4.1.2货币和存款", "2.2.1.4.1.3贷款", "2.2.1.4.1.5贸易信贷", "2.2.1.4.2其他投资负债",
        "2.2.1.4.2.2货币和存款", "2.2.1.4.2.3贷款", "2.2.1.4.2.5贸易信贷", "2.2.2储备资产",
    ]
    header = ["项目", "2024Q1"]
    rows = [["封面"], ["说明"], ["单位:亿美元"], header]
    rows.append([labels[0], value])
    rows.append(["资产", value])
    rows.append(["负债", value])
    for label in labels[3:]:
        rows.append([label, value])
    return xlsx([("季度BOP（美元）", rows)])


class NextOfficialTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.url = f"sqlite:///{Path(temp.name, 'finance.sqlite3')}"
        self.profiles = load_profiles()

    def test_parsers_keep_official_units_and_drop_forecasts(self):
        retail = parse_retail(RETAIL)
        self.assertEqual(len(retail), 8)
        self.assertEqual(retail[0]["period_end"], "2024-02-29")
        self.assertEqual(parse_fai(page(
            "2024年1—2月全国固定资产投资",
            "<p>固定资产投资 %</p><table><tr><td>其中：国有控股</td><td>4.2</td></tr>"
            "<tr><td>建筑安装工程</td><td>5</td></tr><tr><td>设备工器具购置</td><td>6</td></tr>"
            "<tr><td>其他费用</td><td>1</td></tr><tr><td>新建</td><td>9</td></tr></table>",
        ))[0]["unit"], "%")
        trade = parse_trade(page(
            "2024年2月份国民经济运行情况",
            "<p>2024年2月份及1—2月。进出口数据来源于海关总署。</p><table>"
            "<tr><td>八、进出口总额（亿元）</td><td>10</td><td>1</td><td>20</td><td>2</td></tr>"
            "<tr><td>出口额</td><td>8</td><td>1</td><td>16</td><td>2</td></tr>"
            "<tr><td>进口额</td><td>2</td><td>1</td><td>4</td><td>2</td></tr></table>",
        ))
        balance = next(row for row in trade if row["indicator_code"] == "210032348")
        self.assertEqual(balance["value"], "6")
        budget = parse_budget(page("2024年1—2月财政收支情况", "<p>全国一般公共预算支出1234.5亿元，同比下降3.2%</p>"))
        self.assertEqual(next(row["value"] for row in budget if row["indicator_code"] == "110002481"), "-3.2")
        credit = parse_credit_text(CREDIT)
        self.assertEqual(credit[0]["item_code"], "各项存款")
        self.assertTrue(all(row["unit"] == "亿元" for row in credit))
        credit = parse_credit_text(CREDIT_2026)
        by_code = {(row["item_code"], row["period_end"]): row for row in credit}
        self.assertEqual({row["period_end"] for row in credit}, {"2026-01-31", "2026-02-28"})
        self.assertEqual(by_code[("各项存款/境内存款/住户存款/活期存款", "2026-02-28")]["value"], "41")
        self.assertEqual(by_code[("各项存款/境内存款/非金融企业存款/活期存款", "2026-01-31")]["value"], "20")
        self.assertEqual(by_code[("各项贷款/中长期贷款/消费贷款", "2026-01-31")]["value"], "12")
        self.assertEqual(by_code[("资金来源总计", "2026-01-31")]["item_name"], "资金来源总计")
        self.assertEqual(by_code[("资金运用总计", "2026-02-28")]["value"], "510")
        self.assertFalse(any("Deposits" in row["item_name"] for row in credit))
        monthly = {row["indicator_code"]: row for row in parse_trade(TRADE_MONTHLY)}
        self.assertEqual(monthly["210032348"]["period_end"], "2026-10-31")
        self.assertEqual(monthly["210032348"]["value"], "7127")
        self.assertEqual(parse_trade(page("新动能持续壮大 - 国家统计局", "<table><tr><td>工业增加值</td><td>1</td></tr></table>")), [])
        tight = parse_tight_oil(xlsx([("tight", [
            ["note"],
            ["Short-Term Energy Outlook, March 2024"],
            ["date", "Permian", "Bakken", "Eagle Ford", "Niobrara-Codell", "Austin Chalk", "Mississippian", "Woodford", "Rest of U.S. L48"],
            ["2024-01-15", 1, 2, 3, 4, 5, 6, 7, 8],
            ["2024-03-15", 9, 9, 9, 9, 9, 9, 9, 9],
        ])]))
        self.assertEqual({row["obs_date"] for row in tight}, {"2024-01-31"})
        self.assertEqual(len(tight), 8)
        self.assertEqual(FRED_NEXT["MORTGAGE30US"]["transform"], "raw")
        self.assertEqual(FRED_NEXT["MORTGAGE30US"]["freq"], "w")

    def test_yoy_value_is_quantized_before_storage_and_raw_level_is_unchanged(self):
        levels = [Decimal("31.79"), *([Decimal("32.00")] * 11), Decimal("32.86")]
        points = []
        for index, level in enumerate(levels):
            month = index % 12 + 1
            year = 2025 + index // 12
            points.append((date(year, month, 1), level))

        class Client:
            def _fred_points(self, dataset_id, series_id, start, cancelled):
                return points, "fredgraph.csv"

        profile = self.profiles["fred_us_series"]
        rows = _fred_rows(Client(), "fred_us_series", profile, {
            "series_id": "AHETPI", "start_date": "2026-01-01", "end_date": "2026-12-31",
        }, None)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        expected = ((Decimal("32.86") / Decimal("31.79") - 1) * 100).quantize(Decimal("1e-18"))
        text = format(expected, "f").rstrip("0").rstrip(".")
        self.assertEqual(row["value"], text or "0")
        self.assertLessEqual(len(row["value"].partition(".")[2]), 18)
        self.assertEqual(row["raw_value"], "32.86")
        self.assertEqual(row["series_id"], "AHETPI")
        self.assertEqual(row["obs_date"], "2026-01-01")
        stored = project_fields(business_tables["fred_us_series"], row)
        self.assertEqual(stored["value"], row["value"])
        self.assertEqual(stored["raw_value"], "32.86")

        class RawClient:
            def _fred_points(self, dataset_id, series_id, start, cancelled):
                return [(date(2026, 1, 2), Decimal("1.123456789012345678901234"))], "fredgraph.csv"

        raw = _fred_rows(RawClient(), "fred_us_series", profile, {
            "series_id": "NFCI", "start_date": "2026-01-01", "end_date": "2026-01-31",
        }, None)[0]
        self.assertEqual(raw["value"], "1.123456789012345678901234")
        self.assertEqual(raw["raw_value"], "1.123456789012345678901234")

    def test_profiles_do_not_change_existing_tables_and_publish_cfets_and_ice(self):
        self.assertEqual(self.profiles["fred_us_macro"]["request"]["dimensions"]["series_id"], [
            "CPIAUCSL", "CPILFESL", "A191RL1Q225SBEA", "A191RO1Q156NBEA", "WALCL",
        ])
        self.assertEqual(catalog_snapshot(self.profiles)["configured_count"], 243)
        self.assertEqual(len(OFFICIAL_DATASET_IDS), 44)
        for dataset_id in ("cn_cfets_valuation", "fred_us_series", "eia_weekly_petroleum", "cn_bop_bpm6"):
            self.assertNotIn("已获单独授权", self.profiles[dataset_id]["description"])
        self.assertIn("中国货币网", self.profiles["cn_cfets_valuation"]["description"])
        self.assertIn("ICE BofA", self.profiles["fred_us_series"]["description"])
        self.assertIn("密歇根大学", self.profiles["fred_us_series"]["description"])
        self.assertIn("Freddie Mac", self.profiles["fred_us_series"]["description"])
        self.assertIn("Case-Shiller", self.profiles["fred_us_series"]["description"])
        self.assertEqual(self.profiles["cn_retail"]["history_start"], "2016-01-01")
        self.assertEqual(self.profiles["cn_budget_exp"]["history_start"], "2016-01-01")
        self.assertEqual(self.profiles["cn_rmb_credit"]["history_start"], "2016-01-01")
        self.assertEqual(self.profiles["cn_bop_bpm6"]["request"]["incremental_days"], 800)
        store = Store(self.url)
        self.addCleanup(store.close)
        store.initialize()
        query = PublicQuery(store, self.profiles, b"x" * 32)
        self.addCleanup(query.close)
        catalog = query.datasets(SimpleNamespace(scopes=None, csv=False))
        ids = {item["id"] for item in catalog["datasets"]}
        self.assertIn("cn_cfets_valuation", ids)
        self.assertIn("fred_us_series", ids)
        self.assertIn("中国货币网", next(item["description"] for item in catalog["datasets"] if item["id"] == "cn_cfets_valuation"))

    def test_history_resumes_and_incremental_rewrites_a_revised_value(self):
        calls = []

        def respond(request):
            calls.append(request.url.path)
            url = str(request.url)
            if url.endswith("/sj/zxfb/"):
                return httpx.Response(200, text=INDEX)
            if url.endswith("index_1.html"):
                return httpx.Response(404)
            if url.endswith("retail.html"):
                return httpx.Response(200, text=RETAIL)
            if "fredgraph.csv" in url:
                return httpx.Response(200, text=fred_csv())
            if "credit.pdf" in url:
                return httpx.Response(200, content=b"FINANCEDB-PDF-TEXT\n" + CREDIT.encode())
            if url.endswith("index.html"):
                return httpx.Response(200, text=PBOC)
            if "6dca-aqww" in url:
                return httpx.Response(200, json=[{
                    "cftc_contract_market_code": "088691", "report_date_as_yyyy_mm_dd": "2024-01-02",
                    "noncomm_positions_long_all": "200", "noncomm_positions_short_all": "80", "open_interest_all": "500",
                }])
            if "ClsBndValCount" in url:
                return httpx.Response(200, json={"data": {"total": 1}})
            if "ClsBndVal" in url:
                return httpx.Response(200, json={"head": {"rep_code": "200"}, "records": [{
                    "bondcode": "230001.IB", "bondName": "示例国债", "showDate": "2024-01-02",
                    "vfullPrice": "101.2", "vnetPrice": "100.1", "vyield": "2.35",
                    "mdfdDrtn": "8.1", "vltnCnvxty": "80", "bssPntVl": "0.08",
                }]})
            if "13519.html" in url:
                return httpx.Response(200, text='<html><meta name="pubDate" content="2024-06-28"><a href="https://www.safe.gov.cn/bop.xlsx">季度表</a></html>')
            if url.endswith("bop.xlsx"):
                value = "99" if getattr(respond, "revised", False) else "12.5"
                return httpx.Response(200, content=safe_book(value))
            if "LeafHandler" in url and "WCESTUS1" in url:
                return httpx.Response(200, text=page(
                    "Weekly U.S. Ending Stocks excluding SPR of Crude Oil (Thousand Barrels)",
                    '<table><tr><td class="B6">2024-Jan</td><td class="B5">01/05</td><td class="B3">420000</td></tr></table>',
                ))
            if "WGTSTUS1" in url:
                return httpx.Response(200, text=page(
                    "Weekly U.S. Ending Stocks of Total Gasoline (Thousand Barrels)",
                    '<table><tr><td class="B6">2024-Jan</td><td class="B5">01/05</td><td class="B3">220000</td></tr></table>',
                ))
            if "WPULEUS3" in url:
                return httpx.Response(200, text=page(
                    "Weekly U.S. Percent Utilization of Refinery Operable Capacity (Percent)",
                    '<table><tr><td class="B6">2024-Jan</td><td class="B5">01/05</td><td class="B3">92.5</td></tr></table>',
                ))
            if "MCRFPUS2" in url:
                cells = "".join(f"<td>{100 + month}</td>" for month in range(12))
                return httpx.Response(200, text=page(
                    "U.S. Field Production of Crude Oil (Thousand Barrels per Day)",
                    f"<table><tr><td>2024</td>{cells}</tr></table>",
                ))
            if url.endswith("Fig42.xlsx"):
                return httpx.Response(200, content=xlsx([("tight", [
                    ["note"], ["Short-Term Energy Outlook, March 2024"],
                    ["date", "Permian", "Bakken", "Eagle Ford", "Niobrara-Codell", "Austin Chalk", "Mississippian", "Woodford", "Rest of U.S. L48"],
                    ["2024-01-15", 1, 2, 3, 4, 5, 6, 7, 8],
                    ["2024-03-15", 9, 9, 9, 9, 9, 9, 9, 9],
                ])]))
            if "slt_table1.txt" in url:
                return httpx.Response(200, text=(
                    "Millions of dollars\ncountry\tcountry_code\tdate\tfor_lt_treas_net\n"
                    "Grand Total\t99996\t2024-01\t5000\n"
                ))
            raise AssertionError(url)

        store = Store(self.url)
        self.addCleanup(store.close)
        store.initialize()
        client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        result = run_ingestion(
            store, self.profiles, ["cn_retail"], client=client, mode="history",
            start="2024-02-01", end="2024-02-29", today="2024-03-20",
        )
        client.close()
        self.assertEqual(result["datasets"][0]["status"], "complete", result)
        self.assertEqual(store.row_count("cn_retail"), 8)
        again = OfficialClient(transport=httpx.MockTransport(lambda request: (_ for _ in ()).throw(AssertionError(request.url))), min_interval=0)
        resumed = run_ingestion(
            store, self.profiles, ["cn_retail"], client=again, mode="history",
            start="2024-02-01", end="2024-02-29", today="2024-03-20",
        )
        again.close()
        self.assertEqual(resumed["attempted_partitions"], 0)

        fred = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        macro = run_ingestion(
            store, self.profiles, ["fred_us_series"], client=fred, mode="history",
            start="2023-01-01", end="2023-01-31", today="2024-02-01",
        )
        fred.close()
        self.assertEqual(macro["datasets"][0]["status"], "complete", macro)
        mortgage = store.query_rows(self.profiles["fred_us_series"], code="MORTGAGE30US")["rows"]
        self.assertEqual(mortgage[0]["obs_date"], "2023-01-01")
        self.assertEqual(mortgage[0]["transform"], "raw")
        ice = store.query_rows(self.profiles["fred_us_series"], code="BAMLC0A0CM")["rows"]
        self.assertEqual(ice[0]["series_title"].endswith("ICE BofA）") or "ICE BofA" in ice[0]["series_title"], True)
        self.assertNotIn("PCEPILFE", {row["series_id"] for row in store.query_rows(self.profiles["fred_us_series"])["rows"]})

        bop = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        first = run_ingestion(
            store, self.profiles, ["cn_bop_bpm6"], client=bop, mode="history",
            start="2024-03-01", end="2024-03-31", today="2024-07-01",
        )
        bop.close()
        self.assertEqual(first["datasets"][0]["status"], "complete", first)
        self.assertEqual(store.query_rows(self.profiles["cn_bop_bpm6"], code="110349001")["rows"][0]["value"], "12.5")
        respond.revised = True
        revised = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        second = run_ingestion(
            store, self.profiles, ["cn_bop_bpm6"], client=revised, mode="incremental", today="2024-07-01",
        )
        revised.close()
        self.assertEqual(second["datasets"][0]["status"], "complete", second)
        self.assertEqual(store.query_rows(self.profiles["cn_bop_bpm6"], code="110349001")["rows"][0]["value"], "99")

        for dataset_id, start, end in (
            ("cn_rmb_credit", "2024-01-01", "2024-02-29"),
            ("cftc_comex_gold", "2024-01-01", "2024-01-05"),
            ("cn_cfets_valuation", "2024-01-02", "2024-01-02"),
            ("eia_weekly_petroleum", "2024-01-01", "2024-01-12"),
            ("eia_monthly_supply", "2024-01-01", "2024-03-31"),
            ("us_tic_ltn", "2024-01-01", "2024-01-31"),
        ):
            worker = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
            outcome = run_ingestion(
                store, self.profiles, [dataset_id], client=worker, mode="history",
                start=start, end=end, today="2024-04-01",
            )
            worker.close()
            self.assertEqual(outcome["datasets"][0]["status"], "complete", outcome)
        self.assertEqual(store.query_rows(self.profiles["cftc_comex_gold"])["rows"][0]["noncomm_net"], "120")
        self.assertEqual(store.query_rows(self.profiles["cn_cfets_valuation"], code="230001.IB")["rows"][0]["source"], "中国货币网")
        supply = store.query_rows(self.profiles["eia_monthly_supply"])["rows"]
        self.assertTrue(any(row["series_id"] == "permian" and row["obs_date"] == "2024-01-31" for row in supply))
        self.assertFalse(any(row["obs_date"] == "2024-03-31" and row["series_id"] == "permian" for row in supply))
        self.assertIn("MCRFPUS2", {row["series_id"] for row in supply})

    def test_same_day_repeated_bond_keeps_first_priced_row_and_completes(self):
        day = "2024-01-02"
        priced = {
            "bondName": "22国开19", "showDate": day,
            "vnetPrice": "100.1", "vyield": "2.35", "vltnCnvxty": "80", "bssPntVl": "0.08",
        }
        records = [
            {"bondcode": "220219", "bondName": "22国开19", "showDate": day},
            {"bondcode": "220219", "vfullPrice": "101.2", "mdfdDrtn": "8.1", **priced},
            {"bondcode": "220219", "bondName": "22国开19-后一条", "showDate": day,
             "vfullPrice": "109.9", "vnetPrice": "108", "vyield": "1.11", "mdfdDrtn": "7.2"},
            {"bondcode": "220219", "vfullPrice": "101.2", "mdfdDrtn": "8.1", **priced},
            {"bondcode": "230001.IB", "bondName": "示例国债", "showDate": day, "vfullPrice": "99.5", "mdfdDrtn": "3"},
        ]
        rows = parse_cfets({"head": {"rep_code": "200"}, "records": records}, day)
        self.assertEqual([row["bond_code"] for row in rows], ["220219", "230001.IB"])
        self.assertEqual(rows[0]["dirty_price"], "101.2")
        self.assertEqual(rows[0]["bond_name"], "22国开19")
        self.assertEqual(rows[0]["yield_pct"], "2.35")
        self.assertEqual(rows[0]["value_date"], day)
        with self.assertRaisesRegex(IngestError, "日期对不上"):
            parse_cfets({"head": {"rep_code": "200"}, "records": [
                {"bondcode": "220219", "showDate": "2024-01-03", "vfullPrice": "101.2", "mdfdDrtn": "8.1"},
            ]}, day)

        def respond(request):
            url = str(request.url)
            self.assertIn("chinamoney.org.cn", url)
            if "ClsBndValCount" in url:
                return httpx.Response(200, json={"data": {"total": 2}})
            if "ClsBndVal" in url:
                return httpx.Response(200, json={"head": {"rep_code": "200"}, "records": records})
            raise AssertionError(url)

        store = Store(self.url)
        self.addCleanup(store.close)
        store.initialize()
        client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        outcome = run_ingestion(
            store, self.profiles, ["cn_cfets_valuation"], client=client, mode="history",
            start=day, end=day, today="2024-04-01",
        )
        client.close()
        self.assertEqual(outcome["datasets"][0]["status"], "complete", outcome)
        saved = store.query_rows(self.profiles["cn_cfets_valuation"], code="220219")["rows"]
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["dirty_price"], "101.2")
        self.assertEqual(saved[0]["bond_name"], "22国开19")
        self.assertEqual(len(store.query_rows(self.profiles["cn_cfets_valuation"])["rows"]), 2)


if __name__ == "__main__":
    unittest.main()
