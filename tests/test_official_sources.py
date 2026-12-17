"""Official incremental datasets: profiles, fixtures, ops and the public catalog."""

import argparse
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from zipfile import ZipFile
import json
import os
import time
import unittest
from unittest.mock import patch

import httpx

from financedb import official_sources
from financedb.__main__ import database_command
from financedb.catalog import catalog_snapshot, load_profiles
from financedb.ingest import RequestError, plan_partitions, run_ingestion
from financedb.official_sources import (
    BLS_NOTICE, CHINABOND_NOTICE, DOL_NOTICE, FRED_NOTICE, NYFED_NOTICE, OFFICIAL_DATASET_IDS,
    SEC_INDEX_CACHE_LIMIT, SEC_NOTICE, TREASURY_NOTICE, OfficialClient, apply_fred_transform,
    credit_curve_rows, normalize_13f_value, parse_13f_submission, parse_bls_schedule, parse_bls_series,
    parse_claims_csv, parse_company_facts, parse_form4_submission, parse_master_index,
    rows_from_company_facts,
)
from financedb.ops import JobManager, history_backfill_tree, runnable
from financedb.public_query import PublicQuery
from financedb.storage import Store


INDEX = """Description: Daily Index
CIK|Company Name|Form Type|Date Filed|File Name
--------------------------------------------------------------------------------
320193|Apple Inc|10-K|20240102|edgar/data/320193/000032019324000001/0000320193-24-000001.txt
320193|Apple Inc|4|20240102|edgar/data/320193/000032019324000002/0000320193-24-000002.txt
100|Not A Row|4|20240102|missing
"""
FORM4 = """ACCESSION NUMBER: 0000320193-24-000002
<XML>
<ownershipDocument>
  <issuer><issuerCik>0000320193</issuerCik><issuerName>Apple Inc</issuerName><issuerTradingSymbol>AAPL</issuerTradingSymbol></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerCik>0001214156</rptOwnerCik><rptOwnerName>COOK TIMOTHY D</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isDirector>1</isDirector><isOfficer>1</isOfficer><isTenPercentOwner>0</isTenPercentOwner><officerTitle>CEO</officerTitle></reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2024-01-02</value></transactionDate>
      <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>1000</value></transactionShares>
        <transactionPricePerShare><value>180.5</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>5000</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
      <aff10b5One>1</aff10b5One>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>
</XML>
"""
FORM13 = """COMPANY CONFORMED NAME: BERKSHIRE HATHAWAY
CONFORMED PERIOD OF REPORT: 20220930
FILED AS OF DATE: 20221114
<XML>
<informationTable>
  <infoTable>
    <nameOfIssuer>APPLE INC</nameOfIssuer><titleOfClass>COM</titleOfClass><cusip>037833100</cusip><value>1000</value>
    <shrsOrPrnAmt><sshPrnamt>10</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt>
    <investmentDiscretion>SOLE</investmentDiscretion>
    <votingAuthority><Sole>10</Sole><Shared>0</Shared><None>0</None></votingAuthority>
  </infoTable>
</informationTable>
</XML>
"""
FACTS = {
    "entityName": "Apple Inc.",
    "facts": {"us-gaap": {"Assets": {"units": {"USD": [
        {"end": "2023-09-30", "val": 123, "accn": "0000320193-24-000001", "fy": 2023, "fp": "FY",
         "form": "10-K", "filed": "2024-01-02"},
        {"end": "2022-09-24", "val": 100, "accn": "0000320193-23-000001", "fy": 2022, "fp": "FY",
         "form": "10-K", "filed": "2023-11-03"},
    ]}}}},
}
CLAIM_UNITS = [f"S{index:02d}" for index in range(51)] + ["PR", "VI"]


def claims_csv():
    """ETA 539 layout of ar539.csv (2026-12-10): one row per state and week.

    The 2024-01-06 week has all 53 reporting units; 2024-01-13 is missing one.
    """
    header = '"st","rptdate","c1","c2",' + ",".join(f'"c{index}"' for index in range(3, 24))
    lines = [header]
    for filed, reflected, units in (("2024-01-06", "2023-12-30", CLAIM_UNITS), ("2024-01-13", "2024-01-06", CLAIM_UNITS[:-1])):
        for unit in units:
            # c3 IC=100, c7 WSEIC=2, c8 CW=1000, c12 WSECW=10; other columns are noise.
            cells = ["100", "5", "6", "7", "2", "1000", "50", "60", "70", "10", *["0"] * 6, "1.0", "1.0", "100", '"B"', "2023-12-31"]
            lines.append(f'"{unit}","{filed}",1,{reflected},' + ",".join(cells))
    return "\n".join(lines) + "\n"


CLAIMS = claims_csv()
BLS = {"status": "REQUEST_SUCCEEDED", "Results": {"series": [{"seriesID": "LNS13327709", "data": [
    {"year": "2024", "period": "M01", "value": "7.2"},
    {"year": "2024", "period": "M13", "value": "7.0"},
]}]}}
SCHEDULE = """<table><tr><td>January 10, 2024</td><td>08:30 AM</td><td>Employment Situation</td></tr>
<tr><td>Header</td><td>Time</td><td>Name</td></tr></table>"""


def workbook(rows):
    sheet = ["<?xml version=\"1.0\" encoding=\"UTF-8\"?>",
             "<worksheet xmlns=\"http://schemas.openxmlformats.org/spreadsheetml/2006/main\"><sheetData>"]
    for row_number, row in enumerate(rows, 1):
        sheet.append(f"<row r=\"{row_number}\">")
        for column, value in enumerate(row):
            ref = f"{chr(ord('A') + column)}{row_number}"
            if isinstance(value, str):
                sheet.append(f"<c r=\"{ref}\" t=\"inlineStr\"><is><t>{value}</t></is></c>")
            else:
                sheet.append(f"<c r=\"{ref}\"><v>{value}</v></c>")
        sheet.append("</row>")
    sheet.append("</sheetData></worksheet>")
    payload = BytesIO()
    with ZipFile(payload, "w") as archive:
        archive.writestr("[Content_Types].xml", "<?xml version=\"1.0\"?><Types xmlns=\"http://schemas.openxmlformats.org/package/2006/content-types\"></Types>")
        archive.writestr("xl/workbook.xml", "<?xml version=\"1.0\"?><workbook xmlns=\"http://schemas.openxmlformats.org/spreadsheetml/2006/main\"><sheets/></workbook>")
        archive.writestr("xl/worksheets/sheet1.xml", "".join(sheet))
    return payload.getvalue()


def fred_csv():
    lines = ["DATE,CPIAUCSL"]
    for index in range(13):
        month = index % 12 + 1
        year = 2022 + index // 12
        value = "110" if index == 12 else "100"
        lines.append(f"{year}-{month:02d}-01,{value}")
    return "\n".join(lines)


class OfficialSourceTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.url = f"sqlite:///{Path(temp.name, 'finance.sqlite3')}"
        self.profiles = load_profiles()

    def test_profiles_register_without_changing_the_tushare_inventory(self):
        snapshot = catalog_snapshot(self.profiles)
        self.assertEqual(len(snapshot["entries"]), 281)
        self.assertEqual(snapshot["configured_count"], 243)
        self.assertEqual(snapshot["offline_excluded_count"], 19)
        self.assertEqual(len(snapshot["categories"]), 15)
        official = [self.profiles[name] for name in OFFICIAL_DATASET_IDS]
        self.assertEqual(len(official), 50)
        for profile in official:
            self.assertEqual(profile["provider"], "official")
            self.assertEqual(profile["category"], "官方公开数据")
            if profile.get("retired"):
                self.assertFalse(runnable(profile, "history"))
                self.assertFalse(runnable(profile, "incremental"))
                continue
            self.assertTrue(runnable(profile, "history"))
            manual_curve = profile["id"] == "etf_tracker_curve"
            self.assertEqual(runnable(profile, "incremental"), not manual_curve)
            self.assertIn(profile["id"], self.profiles)
            today = date(2026, 12, 12)
            start = max(date(2024, 1, 2), date.fromisoformat(profile.get("history_start", "2024-01-02")),
                        today - timedelta(days=profile["request"].get("history_lookback_days", 10000)))
            first = next(plan_partitions(Store(self.url), profile, mode="history", today=today,
                                         start=start, end=start if manual_curve else start + timedelta(days=1)))
            self.assertIsNotNone(first.params)
        notices = {
            "nyfed_reference_rate": NYFED_NOTICE,
            "treasury_auction": TREASURY_NOTICE,
            "treasury_avg_rate": TREASURY_NOTICE,
            "dol_ui_claims": DOL_NOTICE,
            "bls_u6": BLS_NOTICE,
            "bls_release_calendar": BLS_NOTICE,
            "cn_credit_curve": CHINABOND_NOTICE,
            "fred_us_macro": FRED_NOTICE,
            "sec_filing_index": SEC_NOTICE,
        }
        for dataset_id, notice in notices.items():
            self.assertIn(notice, self.profiles[dataset_id]["description"])
        self.assertNotIn("chinabond_yield_curve", json.dumps(self.profiles["cn_credit_curve"]))
        self.assertEqual(self.profiles["yc_cb"]["title"], "国债收益率曲线")

    def test_parsers_cover_units_spread_and_attribution_fields(self):
        filings = parse_master_index(INDEX)
        self.assertEqual([row["form_type"] for row in filings], ["10-K", "4"])
        trade = parse_form4_submission(FORM4, filings[1])[0]
        self.assertEqual((trade["transaction_code"], trade["acquired_disposed"], trade["is_10b5_1"], trade["shares"]),
                         ("S", "D", "1", "1000"))
        old = normalize_13f_value("1000", date(2022, 11, 14))
        new = normalize_13f_value("1000", date(2023, 1, 3))
        self.assertEqual(old, ("1000000", "1000", "USD_THOUSANDS"))
        self.assertEqual(new, ("1000", "1000", "USD"))
        holding = parse_13f_submission(FORM13, {
            "accession": "0001067983-22-000001", "filing_date": "2022-11-14", "cik": "0001067983",
            "company_name": "BERKSHIRE HATHAWAY",
        })[0]
        self.assertEqual(holding["value_usd"], "1000000")
        self.assertEqual(holding["value_unit"], "USD_THOUSANDS")
        facts = parse_company_facts(FACTS, cik="0000320193", entity_name="Apple Inc", filed_on="2024-01-02")
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0]["tag"], "Assets")
        points = [(date(2022, 1, 1), __import__("decimal").Decimal("100")),
                  *[(date(2022, month, 1), __import__("decimal").Decimal("100")) for month in range(2, 13)],
                  (date(2023, 1, 1), __import__("decimal").Decimal("110"))]
        published = apply_fred_transform(points, "m", "yoy")
        self.assertEqual(published[-1][0].isoformat(), "2023-01-01")
        self.assertEqual(published[-1][1], __import__("decimal").Decimal("10"))
        rows = credit_curve_rows("2024-01-02", {"mtn_aaplus": {"10": "3.2"}, "cdb": {"10": "2.7", "1": "2.1"}})
        spread = next(row for row in rows if row["curve_id"] == "mtn_aaplus_minus_cdb")
        self.assertEqual(spread["spread_bp"], "50")
        self.assertEqual(spread["spread_basis"], "mtn_aaplus - cdb, same term, basis points")
        claims = parse_claims_csv(CLAIMS, retrieved_on="2024-01-08")
        self.assertEqual([(row["series_id"], row["week_ending"], row["value"]) for row in claims], [
            ("INITIAL_CLAIMS", "2024-01-06", str(53 * 102)),
            ("CONTINUED_CLAIMS", "2023-12-30", str(53 * 1010)),
        ])
        with self.assertRaisesRegex(Exception, "ETA 539"):
            parse_claims_csv("Week Ending,Initial Claims,Continued Claims\n2024-01-06,1,2\n", retrieved_on="2024-01-08")
        u6 = parse_bls_series(BLS, retrieved_on="2024-01-08")
        self.assertEqual([(row["obs_date"], row["value"]) for row in u6], [("2024-01-01", "7.2")])
        calendar = parse_bls_schedule(SCHEDULE, retrieved_on="2024-01-08")
        self.assertEqual(calendar[0]["release_time_et"], "08:30")
        self.assertEqual(calendar[0]["timezone"], "America/New_York")

    def test_bls_release_calendar_reads_each_year_and_reports_http_status(self):
        pages = {
            2024: "<table><tr><td>December 20, 2024</td><td>08:30 AM</td><td>Employment Situation</td></tr></table>",
            2025: (
                "<table><tr><td>January 10, 2025</td><td>08:30 AM</td><td>Consumer Price Index</td></tr>"
                "<tr><td>December 16, 2025</td><td>10:00 AM</td><td>State Employment</td></tr></table>"
            ),
        }
        seen = []

        def respond(request):
            seen.append(request.url.path)
            self.assertNotIn("schedule.htm", request.url.path)
            year = int(request.url.path.strip("/").split("/")[-1])
            if year == 2026:
                return httpx.Response(404, text="missing")
            return httpx.Response(200, text=pages[year])

        client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        self.addCleanup(client.close)
        profile = self.profiles["bls_release_calendar"]
        rows = client.query(profile, {"start_date": "2024-12-01", "end_date": "2025-01-31"})
        self.assertEqual(seen, ["/schedule/2024/", "/schedule/2025/"])
        self.assertEqual(
            [(row["release_date"], row["release_name"]) for row in rows],
            [("2024-12-20", "Employment Situation"), ("2025-01-10", "Consumer Price Index")],
        )
        with self.assertRaisesRegex(RequestError, "BLS 发布日程 HTTP 404"):
            client.query(profile, {"start_date": "2026-01-01", "end_date": "2026-01-31"})
        self.assertIn("/schedule/2026/", seen)

    @patch.object(official_sources, "_today", return_value=date(2026, 12, 16))
    def test_bls_new_year_404_requires_a_valid_current_year(self, _today):
        page = SCHEDULE.replace("January 10, 2024", "December 10, 2026")
        responses = {2026: (200, page), 2027: (404, "")}

        def respond(request):
            year = int(request.url.path.strip("/").split("/")[-1])
            status, body = responses[year]
            return httpx.Response(status, text=body)

        client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        self.addCleanup(client.close)
        profile = self.profiles["bls_release_calendar"]
        window = {"start_date": "2026-12-01", "end_date": "2027-01-31"}
        rows = client.query(profile, window)
        self.assertEqual([row["release_date"] for row in rows], ["2026-12-10"])
        self.assertIn("2027", rows.warnings[0])
        self.assertIn("HTTP 404", rows.warnings[0])
        with self.assertRaisesRegex(RequestError, "HTTP 404"):
            client.query(profile, {**window, "start_date": "2027-01-01"})
        for body in ("<html>loading</html>", SCHEDULE):
            responses[2026] = (200, body)
            with self.assertRaisesRegex(RequestError, "BLS 2026"):
                client.query(profile, window)
        responses[2026], responses[2027] = (200, page), (403, "")
        with self.assertRaisesRegex(RequestError, "403"):
            client.query(profile, window)
        responses[2025] = (404, "")
        with self.assertRaisesRegex(RequestError, "HTTP 404"):
            client.query(profile, {"start_date": "2025-12-01", "end_date": "2026-01-31"})
        responses[2025], responses[2026] = (200, page.replace("2026", "2025")), (404, "")
        with self.assertRaisesRegex(RequestError, "HTTP 404"):
            client.query(profile, {"start_date": "2025-12-01", "end_date": "2026-01-31"})

    def test_history_can_resume_and_incremental_can_start_from_fixtures(self):
        calls = []

        def respond(request):
            calls.append(request.url.path)
            if request.url.path.endswith("master.20240102.idx"):
                return httpx.Response(200, text=INDEX)
            if "sofrai" in request.url.path or request.url.path.endswith("/search.json"):
                return httpx.Response(200, json={"refRates": [{
                    "effectiveDate": "2024-01-08", "type": "SOFR", "percentRate": "5.31",
                    "percentPercentile1": "5.25", "percentPercentile25": "5.30",
                    "percentPercentile75": "5.32", "percentPercentile99": "5.40",
                    "volumeInBillions": "1200",
                }]})
            if "fredgraph.csv" in str(request.url):
                return httpx.Response(200, text=fred_csv())
            if "downBzqxDetail" in str(request.url):
                term = "3.2" if "2c90818811d3f4ae0111e8b341f560e0" in str(request.url) else "2.7"
                return httpx.Response(200, content=workbook([("date", "term", "yield"), ("2024-01-02", 10, term)]))
            raise AssertionError(request.url)

        store = Store(self.url)
        self.addCleanup(store.close)
        store.initialize()
        with patch.dict(os.environ, {"FINANCEDB_SEC_CONTACT": "Test Contact tester@example.com"}, clear=False):
            client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
            result = run_ingestion(
                store, self.profiles, ["sec_filing_index"], client=client, mode="history",
                start="2024-01-02", end="2024-01-02", today="2024-01-03",
            )
            client.close()
        self.assertEqual(result["datasets"][0]["status"], "complete", result)
        self.assertEqual(store.row_count("sec_filing_index"), 2)
        self.assertTrue(store.partition_done("sec_filing_index", store.list_partitions("sec_filing_index", 1)[0]["partition_id"])
                        or store.row_count("sec_filing_index") == 2)

        def fail(request):
            raise AssertionError(f"completed partition was requested again: {request.url}")

        with patch.dict(os.environ, {"FINANCEDB_SEC_CONTACT": "Test Contact tester@example.com"}, clear=False):
            again = OfficialClient(transport=httpx.MockTransport(fail), min_interval=0)
            resumed = run_ingestion(
                store, self.profiles, ["sec_filing_index"], client=again, mode="history",
                start="2024-01-02", end="2024-01-02", today="2024-01-03",
            )
            again.close()
        self.assertEqual(resumed["datasets"][0]["status"], "complete", resumed)
        self.assertEqual(resumed["attempted_partitions"], 0)

        rates = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        incremental = run_ingestion(
            store, self.profiles, ["nyfed_reference_rate"], client=rates, mode="incremental", today="2024-01-10",
        )
        rates.close()
        self.assertEqual(incremental["datasets"][0]["status"], "complete", incremental)
        stored = store.query_rows(self.profiles["nyfed_reference_rate"], code="SOFR")
        self.assertEqual(stored["rows"][0]["percent_rate"], "5.31")
        self.assertEqual(stored["rows"][0]["volume_billions"], "1200")

        fred = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        macro = run_ingestion(
            store, self.profiles, ["fred_us_macro"], client=fred, mode="history",
            start="2023-01-01", end="2023-01-31", today="2024-01-03",
        )
        fred.close()
        self.assertEqual(macro["datasets"][0]["status"], "complete", macro)
        cpi = store.query_rows(self.profiles["fred_us_macro"], code="CPIAUCSL")["rows"]
        self.assertEqual(cpi[0]["value"], "10")
        self.assertEqual(cpi[0]["transform"], "yoy")

        curve = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        credit = run_ingestion(
            store, self.profiles, ["cn_credit_curve"], client=curve, mode="history",
            start="2024-01-02", end="2024-01-02", today="2024-01-03",
        )
        curve.close()
        self.assertEqual(credit["datasets"][0]["status"], "complete", credit)
        spread = store.query_rows(self.profiles["cn_credit_curve"], code="mtn_aaplus_minus_cdb")["rows"]
        self.assertEqual(spread[0]["spread_bp"], "50")
        self.assertNotIn("yc_cb", {row["curve_id"] for row in store.query_rows(self.profiles["cn_credit_curve"])["rows"]})

    def test_fred_yoy_matches_the_same_month_a_year_earlier_and_fits_storage(self):
        from decimal import Decimal
        from financedb.business_tables import business_tables, project_fields

        # FRED has no October 2025 CPI. Counting back 12 observations would
        # compare every later month with the month before its true base.
        points = [(date(2024, month, 1), Decimal("300") + month) for month in range(1, 13)]
        points += [(date(2025, month, 1), Decimal("310.123") + month) for month in range(1, 13) if month != 10]
        published = {observed: value for observed, value, _source, _raw in apply_fred_transform(points, "m", "yoy")}
        self.assertNotIn(date(2025, 10, 1), published)
        expected = ((Decimal("321.123") / Decimal("311") - 1) * 100).quantize(Decimal("1e-18"))
        self.assertEqual(published[date(2025, 11, 1)], expected)
        self.assertEqual(sorted(published), [date(2025, month, 1) for month in (1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12)])
        later = points + [(date(2026, month, 1), Decimal("320")) for month in (10, 11)]
        shifted = {observed for observed, *_rest in apply_fred_transform(later, "m", "yoy")}
        self.assertNotIn(date(2026, 10, 1), shifted)
        self.assertIn(date(2026, 11, 1), shifted)

        def respond(request):
            lines = ["observation_date,CPIAUCSL"] + [f"{day.isoformat()},{value}" for day, value in points]
            lines.insert(22, "2025-10-01,")
            return httpx.Response(200, text="\n".join(lines) + "\n")

        client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        self.addCleanup(client.close)
        rows = client.query(self.profiles["fred_us_macro"], {
            "series_id": "CPIAUCSL", "start_date": "2025-01-01", "end_date": "2025-12-31",
        })
        self.assertEqual(len(rows), 11)
        for row in rows:
            self.assertLessEqual(len(row["value"].partition(".")[2]), 18)
            stored = project_fields(business_tables["fred_us_macro"], row)
            self.assertEqual(stored["value"], row["value"])

    def test_forbidden_messages_name_the_upstream_and_the_cause(self):
        undeclared = "<title>SEC.gov | Your Request Originates from an Undeclared Automated Tool</title>"
        throttled = "<title>SEC.gov | Request Rate Threshold Exceeded</title>"

        def respond(request):
            host = request.url.host
            if host == "www.sec.gov":
                return httpx.Response(403, text=throttled if "throttle" in request.url.path else undeclared)
            if host == "www.lme.com":
                return httpx.Response(403, headers={"cf-mitigated": "challenge"}, text="Just a moment...")
            return httpx.Response(403, text="denied")

        client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        self.addCleanup(client.close)
        cases = (
            ("https://www.sec.gov/Archives/edgar/daily-index/x.idx", "未声明的自动化工具.*FINANCEDB_SEC_CONTACT.*出口 IP"),
            ("https://www.sec.gov/throttle", "每秒 10 次"),
            ("https://www.lme.com/x", "www.lme.com 返回 Cloudflare 人机验证"),
            ("https://example.org/x", r"上游拒绝访问（HTTP 403，example.org）"),
        )
        for url, message in cases:
            with self.subTest(url=url), self.assertRaisesRegex(RequestError, message) as caught:
                client._send("sec_filing_index", "GET", url)
            self.assertNotIn("BLS", str(caught.exception))

    def test_misdirected_request_is_retried_on_a_new_connection(self):
        seen = []

        def respond(request):
            seen.append(request.url.host)
            if len(seen) == 1:
                return httpx.Response(421, text="Misdirected Request")
            return httpx.Response(200, json={"head": {"rep_code": "200"}, "data": {"total": 0}})

        client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        self.addCleanup(client.close)
        picked = []
        choose = client._cfets_client

        def track(*, direct_ipv4=False):
            picked.append(direct_ipv4)
            return choose(direct_ipv4=direct_ipv4)

        with patch("financedb.official_sources._wait"), patch.object(client, "_cfets_client", track):
            response = client._send("cn_cfets_valuation", "POST", "https://www.chinamoney.org.cn/ags/ms/x", content=b"")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen, ["www.chinamoney.org.cn"] * 2)
        self.assertEqual(picked, [False, True])
        self.assertEqual(client.dataset_metrics("cn_cfets_valuation")["retries"], 1)

    def test_persistent_misdirected_request_names_the_answering_hop(self):
        from financedb.official_next import _require

        def respond(request):
            return httpx.Response(421, headers={"Server": "squid/5.7", "Via": "1.1 gw (squid/5.7)"}, text="no")

        client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        self.addCleanup(client.close)
        with patch("financedb.official_sources._wait"):
            response = client._send("cn_cfets_valuation", "POST", "https://www.chinamoney.org.cn/ags/ms/x", content=b"")
        self.assertEqual(response.status_code, 421)
        self.assertIsNotNone(client._cfets_direct)
        with self.assertRaises(RequestError) as caught:
            _require(response, "货币网")
        message = str(caught.exception)
        self.assertIn("货币网 HTTP 421", message)
        self.assertIn("Server squid/5.7", message)
        self.assertIn("Via 1.1 gw (squid/5.7)", message)
        self.assertIn("未经代理", message)

    def test_misdirected_fallback_binds_ipv4_and_ignores_environment_proxies(self):
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.invalid:3128", "NO_PROXY": ""}):
            client = OfficialClient()
            self.addCleanup(client.close)
            default = client._cfets_client()
            direct = client._cfets_client(direct_ipv4=True)
            url = "https://www.chinamoney.org.cn/ags/ms/x"
            self.assertTrue(official_sources._env_proxied(url))
        self.assertIs(client._cfets_client(direct_ipv4=True), direct)
        self.assertIsNot(default, direct)
        self.assertTrue(default._mounts, "the normal client still honours HTTPS_PROXY")
        self.assertEqual(direct._mounts, {})
        self.assertEqual(direct._transport._pool._local_address, "0.0.0.0")
        self.assertEqual(direct._transport._pool._max_keepalive_connections, 0)

    def test_misdirected_detail_without_headers_or_peer(self):
        response = httpx.Response(421)
        self.assertEqual(official_sources.misdirected_detail(response, None, proxied=True), "对端地址未知，经环境变量代理")
        self.assertEqual(official_sources.misdirected_detail(response, "240e:e5:8f06::7", proxied=False),
                         "对端 240e:e5:8f06::7，未经代理")

    def test_sec_pace_is_shared_by_every_client_in_the_process(self):
        from financedb import official_sources

        stamps = []

        def respond(request):
            stamps.append(time.monotonic())
            return httpx.Response(404)

        first = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0.001)
        second = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0.001)
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        with patch.object(official_sources, "SEC_MIN_INTERVAL", 0.05):
            for client in (first, second, first, second):
                client._send("sec_filing_index", "GET", "https://www.sec.gov/x", headers={"User-Agent": "t a@b.co"})
        gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:])]
        self.assertTrue(all(gap >= 0.045 for gap in gaps), gaps)

    def test_sec_contact_is_required_before_any_request(self):
        def fail(request):
            raise AssertionError(request.url)

        store = Store(self.url)
        self.addCleanup(store.close)
        store.initialize()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FINANCEDB_SEC_CONTACT", None)
            os.environ.pop("SEC_CONTACT", None)
            client = OfficialClient(transport=httpx.MockTransport(fail), min_interval=0)
            result = run_ingestion(
                store, self.profiles, ["sec_form4_trade"], client=client, mode="history",
                start="2024-01-02", end="2024-01-02", today="2024-01-03",
            )
            client.close()
        self.assertEqual(result["datasets"][0]["status"], "failed")
        self.assertIn("FINANCEDB_SEC_CONTACT", result["datasets"][0]["message"])

    def test_company_facts_keep_only_the_filing_window(self):
        skipped = "x" * 200_000
        payload = {
            "facts": {
                "dei": {"EntityRegistrantName": {"label": skipped, "units": {"pure": [
                    {"end": "2024-01-02", "val": 9, "accn": "0000000000-24-000009", "filed": "2024-01-02"},
                ]}}},
                "us-gaap": {"Assets": {
                    "label": skipped,
                    "description": skipped,
                    "units": {"USD": [
                        {"end": "2022-09-24", "val": 1, "accn": "0000320193-23-000001", "fy": 2022, "fp": "FY",
                         "form": "10-K", "filed": "2023-11-03"},
                        {"end": "2023-09-30", "val": 123.5, "accn": "0000320193-24-000001", "fy": 2023, "fp": "FY",
                         "form": "10-K", "filed": "2024-01-02", "frame": "CY2023", "start": "2022-10-01"},
                        {"end": "2023-12-30", "val": 130, "accn": "0000320193-24-000004", "fy": 2024, "fp": "Q1",
                         "form": "10-Q", "filed": "2024-01-03"},
                    ], "shares": [
                        {"end": "2023-09-30", "val": 1000, "accn": "0000320193-24-000001", "filed": "2024-01-02"},
                    ]},
                }},
            },
            "entityName": "Soci\u00e9t\u00e9",
        }
        encoded = json.dumps(payload).encode()
        self.assertGreater(len(encoded), len(skipped))
        rows = rows_from_company_facts(
            encoded, cik="0000320193", entity_name="Fallback", filed_start="2024-01-02", filed_end="2024-01-02",
        )
        self.assertEqual([(row["tag"], row["unit"], row["value"], row["filed_date"]) for row in rows], [
            ("Assets", "USD", "123.5", "2024-01-02"),
            ("Assets", "shares", "1000", "2024-01-02"),
        ])
        self.assertEqual(rows[0]["entity_name"], "Société")
        self.assertEqual(rows[0]["start_date"], "2022-10-01")
        self.assertNotIn(skipped, json.dumps(rows))
        window = rows_from_company_facts(
            encoded, cik="0000320193", entity_name="Fallback", filed_start="2024-01-02", filed_end="2024-01-03",
        )
        self.assertEqual([row["filed_date"] for row in window], ["2024-01-02", "2024-01-03", "2024-01-02"])
        same = parse_company_facts(FACTS, cik="0000320193", entity_name="Apple Inc", filed_on="2024-01-02")
        streamed = rows_from_company_facts(
            json.dumps(FACTS).encode(), cik="0000320193", entity_name="Apple Inc", filed_start="2024-01-02",
        )
        self.assertEqual(streamed, same)
        self.assertEqual(rows_from_company_facts(b"[]", cik="1", entity_name="", filed_start="2024-01-02"), [])
        with self.assertRaises(ValueError):
            rows_from_company_facts(b"{", cik="1", entity_name="", filed_start="2024-01-02")

    def test_company_facts_are_written_one_company_at_a_time(self):
        index = """Description: Daily Index
CIK|Company Name|Form Type|Date Filed|File Name
--------------------------------------------------------------------------------
320193|Apple Inc|10-K|20240102|edgar/data/320193/000032019324000001/0000320193-24-000001.txt
320193|Apple Inc|10-Q|20240102|edgar/data/320193/000032019324000003/0000320193-24-000003.txt
789019|Microsoft Corp|10-Q|20240102|edgar/data/789019/000078901924000001/0000789019-24-000001.txt
999999|Skip Co|8-K|20240102|edgar/data/999999/000099999924000001/0000999999-24-000001.txt
"""
        apple_value = {"current": 123.5}

        def payload(name, tag, value, accession, form):
            return json.dumps({
                "facts": {
                    "dei": {"Ignored": {"label": "y" * 10000, "units": {"pure": [
                        {"end": "2024-01-02", "val": 1, "accn": "0000000000-24-000009", "filed": "2024-01-02"},
                    ]}}},
                    "us-gaap": {tag: {"units": {"USD": [
                        {"end": "2020-09-26", "val": 1, "accn": "0000000000-20-000001", "filed": "2020-11-01",
                         "form": form, "fy": 2020, "fp": "FY"},
                        {"end": "2023-09-30", "val": value, "accn": accession, "filed": "2024-01-02",
                         "form": form, "fy": 2023, "fp": "FY", "frame": "CY2023"},
                    ]}}},
                },
                "entityName": name,
            }).encode()

        paths = []

        def respond(request):
            paths.append(request.url.path)
            if request.url.path.endswith("master.20240102.idx"):
                return httpx.Response(200, text=index)
            if request.url.path.endswith("CIK0000320193.json"):
                return httpx.Response(200, content=payload(
                    "Apple Inc.", "Assets", apple_value["current"], "0000320193-24-000001", "10-K",
                ))
            if request.url.path.endswith("CIK0000789019.json"):
                return httpx.Response(200, content=payload(
                    "Microsoft Corporation", "Liabilities", 50, "0000789019-24-000001", "10-Q",
                ))
            raise AssertionError(request.url)

        store = Store(self.url)
        self.addCleanup(store.close)
        store.initialize()
        batches = []
        commits = []
        original_apply = store.apply_business_rows
        original_commit = store.commit_partition

        def apply(profile, rows):
            batches.append(sorted({row["cik"] for row in rows}))
            return original_apply(profile, rows)

        def commit(profile, partition_id, params, rows, **kwargs):
            if profile.get("id") == "sec_company_facts":
                commits.append((len(rows), kwargs.get("source_count"), kwargs.get("row_count"), kwargs.get("status")))
            return original_commit(profile, partition_id, params, rows, **kwargs)

        store.apply_business_rows = apply
        store.commit_partition = commit
        profile = self.profiles["sec_company_facts"]
        with patch.dict(os.environ, {"FINANCEDB_SEC_CONTACT": "Test Contact tester@example.com"}, clear=False):
            client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
            result = run_ingestion(
                store, self.profiles, ["sec_company_facts"], client=client, mode="history",
                start="2024-01-02", end="2024-01-02", today="2024-01-03",
            )
            queried = client.query(profile, {"filed_date": "2024-01-02"})
            client.close()
        self.assertEqual(result["datasets"][0]["status"], "complete", result)
        self.assertEqual(batches, [["0000320193"], ["0000789019"]])
        self.assertEqual(commits, [(0, 2, 2, "complete")])
        self.assertEqual(store.row_count("sec_company_facts"), 2)
        apple = store.query_rows(profile, code="0000320193")["rows"]
        self.assertEqual([(row["tag"], row["value"], row["entity_name"]) for row in apple], [
            ("Assets", "123.5", "Apple Inc."),
        ])
        microsoft = store.query_rows(profile, code="0000789019")["rows"]
        self.assertEqual(microsoft[0]["entity_name"], "Microsoft Corporation")
        self.assertEqual(microsoft[0]["value"], "50")
        self.assertEqual([row["tag"] for row in queried], ["Assets", "Liabilities"])
        self.assertEqual(sum(path.endswith("CIK0000320193.json") for path in paths), 2)
        self.assertFalse(any("CIK0000999999" in path for path in paths))

        apple_value["current"] = 200
        paths.clear()
        batches.clear()
        with patch.dict(os.environ, {"FINANCEDB_SEC_CONTACT": "Test Contact tester@example.com"}, clear=False):
            again = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
            refreshed = run_ingestion(
                store, self.profiles, ["sec_company_facts"], client=again, mode="history",
                start="2024-01-02", end="2024-01-02", today="2024-01-03", refresh_dataset="sec_company_facts",
            )
            again.close()
        self.assertEqual(refreshed["datasets"][0]["status"], "complete", refreshed)
        self.assertEqual(store.row_count("sec_company_facts"), 2)
        self.assertEqual(store.query_rows(profile, code="0000320193")["rows"][0]["value"], "200")
        self.assertEqual(batches, [["0000320193"], ["0000789019"]])

    def test_sec_index_cache_drops_the_oldest_day(self):
        calls = []

        def respond(request):
            calls.append(request.url.path)
            return httpx.Response(404)

        with patch.dict(os.environ, {"FINANCEDB_SEC_CONTACT": "Test Contact tester@example.com"}, clear=False):
            client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
            self.addCleanup(client.close)
            days = []
            day = date(2024, 1, 2)
            while len(days) < SEC_INDEX_CACHE_LIMIT + 3:
                if day.weekday() < 5:
                    days.append(day)
                day += timedelta(days=1)
            for item in days:
                self.assertEqual(client._master_index("sec_filing_index", item, None), [])
            self.assertEqual(len(client._index_cache), SEC_INDEX_CACHE_LIMIT)
            self.assertNotIn(days[0].isoformat(), client._index_cache)
            self.assertIn(days[-1].isoformat(), client._index_cache)
            before = len(calls)
            self.assertEqual(client._master_index("sec_filing_index", days[3], None), [])
            self.assertEqual(len(calls), before)
            extra = days[-1] + timedelta(days=1)
            while extra.weekday() >= 5:
                extra += timedelta(days=1)
            client._master_index("sec_filing_index", extra, None)
            self.assertEqual(len(client._index_cache), SEC_INDEX_CACHE_LIMIT)
            self.assertIn(days[3].isoformat(), client._index_cache)
            self.assertNotIn(days[4].isoformat(), client._index_cache)
            self.assertEqual(SEC_INDEX_CACHE_LIMIT, 32)

    def test_operations_and_public_api_list_the_new_datasets(self):
        snapshot = catalog_snapshot(self.profiles)
        listed = set()

        def walk(nodes):
            for node in nodes:
                if node.get("dataset_id"):
                    listed.add(node["dataset_id"])
                walk(node.get("children") or [])

        walk(history_backfill_tree(self.profiles, snapshot))
        retired = {key for key in OFFICIAL_DATASET_IDS if self.profiles[key].get("retired")}
        self.assertEqual(retired, {"hb_labor_ss"})
        self.assertTrue(set(OFFICIAL_DATASET_IDS) - retired <= listed)
        self.assertFalse(retired & listed)

        manager = JobManager(self.url, client_factory=lambda token: (_ for _ in ()).throw(AssertionError("tushare")),
                             runner=lambda *args, **kwargs: {"status": "complete", "datasets": []})
        self.addCleanup(manager.close)
        with self.assertRaises(ValueError):
            manager.start_job(mode="history", datasets=["daily"], start="2024-01-02", end="2024-01-02")
        job = manager.start_job(mode="incremental", datasets=["fred_us_macro"])
        for _ in range(50):
            state = manager.state()
            if state["job"] and state["job"]["id"] == job["id"] and state["job"]["status"] == "complete":
                break
            time.sleep(0.05)
        else:
            self.fail(state["job"])
        categories = {plan["category"] for plan in state["category_schedules"]}
        self.assertIn("官方公开数据", categories)

        store = Store(self.url)
        self.addCleanup(store.close)
        store.initialize()
        query = PublicQuery(store, self.profiles, b"x" * 32)
        self.addCleanup(query.close)
        catalog = query.datasets(SimpleNamespace(scopes=None, csv=False))
        ids = {item["id"] for item in catalog["datasets"]}
        self.assertTrue(set(OFFICIAL_DATASET_IDS) <= ids)
        nyfed = next(item for item in catalog["datasets"] if item["id"] == "nyfed_reference_rate")
        self.assertIn(NYFED_NOTICE, nyfed["description"])
        definition = query.dataset("cn_credit_curve", SimpleNamespace(scopes=None, csv=False))
        self.assertIn("spread_bp", {field["name"] for field in definition["fields"]})

    def test_cli_starts_an_official_incremental_job_without_a_tushare_token(self):
        args = SimpleNamespace(
            database_url=self.url, command="ingest", mode="incremental", datasets=["bls_u6"],
            start=None, end=None, codes=None, max_partitions=1,
        )
        env = os.environ.copy()
        env.pop("TUSHARE_TOKEN", None)
        with patch.dict(os.environ, env, clear=True), \
             patch("financedb.ingest.TushareClient", side_effect=AssertionError("tushare token was required")), \
             patch("financedb.ingest.run_ingestion", return_value={"status": "complete", "datasets": {"bls_u6": {"status": "complete"}}}) as run:
            result = database_command(args, argparse.ArgumentParser())
        self.assertEqual(result["status"], "complete")
        self.assertEqual(run.call_args.kwargs["mode"], "incremental")
        self.assertEqual(list(run.call_args.args[2]), ["bls_u6"])


if __name__ == "__main__":
    unittest.main()
