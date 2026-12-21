"""SEC Form 4 and 13F days are written, audited and repaired one filing at a time."""

from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest
from unittest.mock import patch

import httpx

from financedb.audit import compare_category, repair_category
from financedb.catalog import load_profiles
from financedb.ingest import SHANGHAI, run_ingestion
from financedb.official_sources import OfficialClient
from financedb.storage import Store


CONTACT = {"FINANCEDB_SEC_CONTACT": "Test Contact tester@example.com"}
FILINGS = 6


def previous_weekday():
    # SEC daily indexes exclude weekends, including the day before a Monday run.
    day = datetime.now(SHANGHAI).replace(tzinfo=None) - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def accession(number):
    return f"0000900000-24-{number:06d}"


def index_text(stamp, form):
    lines = ["Description: Daily Index", "CIK|Company Name|Form Type|Date Filed|File Name", "-" * 80]
    for number in range(1, FILINGS + 1):
        cik = 900000 + number
        lines.append(f"{cik}|Filer {number}|{form}|{stamp}|edgar/data/{cik}/{accession(number).replace('-', '')}/{accession(number)}.txt")
    lines.append(f"320193|Apple Inc|10-K|{stamp}|edgar/data/320193/000032019324000001/0000320193-24-000001.txt")
    return "\n".join(lines) + "\n"


def form4_text(number, shares):
    trades = "".join(
        "<nonDerivativeTransaction><securityTitle><value>Common Stock</value></securityTitle>"
        "<transactionDate><value>2024-01-02</value></transactionDate>"
        "<transactionCoding><transactionCode>S</transactionCode></transactionCoding>"
        f"<transactionAmounts><transactionShares><value>{shares + line}</value></transactionShares>"
        "<transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode></transactionAmounts>"
        "</nonDerivativeTransaction>"
        for line in range(3)
    )
    return (
        f"ACCESSION NUMBER: {accession(number)}\n<XML><ownershipDocument>"
        f"<issuer><issuerCik>{900000 + number:010d}</issuerCik><issuerName>Filer {number}</issuerName></issuer>"
        "<reportingOwner><reportingOwnerId><rptOwnerCik>0001214156</rptOwnerCik>"
        "<rptOwnerName>OWNER</rptOwnerName></reportingOwnerId></reportingOwner>"
        f"<nonDerivativeTable>{trades}</nonDerivativeTable></ownershipDocument></XML>\n"
    )


def form13_text(number, value):
    holdings = "".join(
        f"<infoTable><nameOfIssuer>ISSUER {line}</nameOfIssuer><titleOfClass>COM</titleOfClass>"
        f"<cusip>0378331{line:02d}</cusip><value>{value + line}</value>"
        "<shrsOrPrnAmt><sshPrnamt>10</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt></infoTable>"
        for line in range(4)
    )
    return (
        f"COMPANY CONFORMED NAME: FILER {number}\nCONFORMED PERIOD OF REPORT: 20231231\n"
        f"<XML><informationTable>{holdings}</informationTable></XML>\n"
    )


class SecFilingStreamTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.profiles = load_profiles()
        self.store = Store(f"sqlite:///{Path(temp.name, 'finance.sqlite3')}")
        self.addCleanup(self.store.close)
        self.store.initialize()

    def serve(self, day, form, document, values, downloads):
        stamp = day.strftime("%Y%m%d")

        def respond(request):
            path = request.url.path
            if path.endswith(".idx"):
                if path.endswith(f"master.{stamp}.idx"):
                    return httpx.Response(200, text=index_text(stamp, form))
                return httpx.Response(404)
            for number in range(1, FILINGS + 1):
                if path.endswith(f"{accession(number)}.txt"):
                    downloads.append(number)
                    return httpx.Response(200, text=document(number, values[number]))
            raise AssertionError(request.url)

        return respond

    def instrument(self, dataset_id, rows_per_filing, downloads):
        writes, commits, peaks = [], [], []
        original_apply = self.store.apply_business_rows
        original_commit = self.store.commit_partition

        def apply(profile, rows):
            if profile.get("id") == dataset_id:
                writes.append(sorted({row["accession"] for row in rows}))
                # Every earlier filing is already in the table before this one is written.
                peaks.append(len(rows))
                self.assertEqual(self.store.row_count(dataset_id), rows_per_filing * (len(downloads) - 1))
            return original_apply(profile, rows)

        def commit(profile, partition_id, params, rows, **kwargs):
            if profile.get("id") == dataset_id:
                commits.append((len(rows), kwargs.get("source_count"), kwargs.get("row_count"), kwargs.get("status")))
            return original_commit(profile, partition_id, params, rows, **kwargs)

        self.store.apply_business_rows = apply
        self.store.commit_partition = commit
        return writes, commits, peaks

    def check_day_streams(self, dataset_id, form, document, rows_per_filing):
        day = datetime(2024, 1, 2)
        downloads = []
        values = {number: 100 * number for number in range(1, FILINGS + 1)}
        writes, commits, peaks = self.instrument(dataset_id, rows_per_filing, downloads)
        with patch.dict(os.environ, CONTACT, clear=False), \
                patch.object(OfficialClient, "query", side_effect=AssertionError("query() 会把整天攒进内存")):
            client = OfficialClient(transport=httpx.MockTransport(self.serve(day, form, document, values, downloads)),
                                    min_interval=0)
            result = run_ingestion(self.store, self.profiles, [dataset_id], client=client, mode="history",
                                   start="2024-01-02", end="2024-01-02", today="2024-01-03")
            client.close()
        total = FILINGS * rows_per_filing
        self.assertEqual(result["datasets"][0]["status"], "complete", result)
        self.assertEqual(writes, [[accession(number)] for number in range(1, FILINGS + 1)])
        self.assertEqual(max(peaks), rows_per_filing)
        self.assertEqual(commits, [(0, total, total, "complete")])
        self.assertEqual(self.store.row_count(dataset_id), total)
        self.assertEqual(result["datasets"][0]["rows"], total)

    def test_form4_day_is_written_one_filing_at_a_time(self):
        self.check_day_streams("sec_form4_trade", "4", form4_text, 3)

    def test_13f_day_is_written_one_filing_at_a_time(self):
        self.check_day_streams("sec_13f_holding", "13F-HR", form13_text, 4)

    def test_empty_streamed_day_records_an_empty_checkpoint(self):
        commits = []
        original_commit = self.store.commit_partition

        def commit(profile, partition_id, params, rows, **kwargs):
            commits.append((len(rows), kwargs.get("row_count"), kwargs.get("status")))
            return original_commit(profile, partition_id, params, rows, **kwargs)

        self.store.commit_partition = commit
        with patch.dict(os.environ, CONTACT, clear=False):
            client = OfficialClient(transport=httpx.MockTransport(lambda request: httpx.Response(404)), min_interval=0)
            result = run_ingestion(self.store, self.profiles, ["sec_13f_holding"], client=client, mode="history",
                                   start="2024-01-02", end="2024-01-02", today="2024-01-03")
            client.close()
        self.assertEqual(result["datasets"][0]["status"], "complete", result)
        self.assertEqual(commits, [(0, 0, "empty")])

    def test_audit_and_repair_compare_one_filing_at_a_time(self):
        dataset_id = "sec_13f_holding"
        day = previous_weekday()
        stamp = day.strftime("%Y-%m-%d")
        values = {number: 100 * number for number in range(1, FILINGS + 1)}
        downloads = []
        respond = self.serve(day, "13F-HR", form13_text, values, downloads)
        with patch.dict(os.environ, CONTACT, clear=False):
            client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
            seeded = run_ingestion(self.store, self.profiles, [dataset_id], client=client, mode="history",
                                   start=stamp, end=stamp, today=(day + timedelta(days=1)).strftime("%Y-%m-%d"))
            client.close()
        self.assertEqual(seeded["datasets"][0]["status"], "complete", seeded)

        values[4] = 9000
        downloads.clear()
        compared = []
        original_compare = self.store.compare_business_rows

        def compare(profile, rows):
            compared.append(len(rows))
            return original_compare(profile, rows)

        self.store.compare_business_rows = compare
        with patch.dict(os.environ, CONTACT, clear=False), \
                patch.object(OfficialClient, "query", side_effect=AssertionError("走查不应回落到 query()")):
            client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
            status, plan = compare_category(self.store, self.profiles, [dataset_id], [dataset_id], client=client,
                                            cancelled=lambda: False, notify=lambda result: None)
            self.assertEqual(status, "complete")
            self.assertEqual([item["batch"] for item in plan], [accession(4)])
            self.assertTrue(compared)
            self.assertLessEqual(max(compared), 4)

            downloads.clear()
            report = repair_category(self.store, self.profiles, plan, client=client,
                                     cancelled=lambda: False, notify=lambda progress: None)
            client.close()
        self.assertEqual(downloads, [4])
        self.assertEqual(report["written"], 4)
        self.assertEqual(report["failed"], 0)
        stored = self.store.query_rows(self.profiles[dataset_id], code=f"{900004:010d}")["rows"]
        self.assertEqual(sorted(row["value_reported"] for row in stored), ["9000", "9001", "9002", "9003"])

    def test_company_facts_audit_plans_one_company(self):
        day = previous_weekday()
        filed = day.strftime("%Y-%m-%d")
        stamp = day.strftime("%Y%m%d")
        values = {"0000320193": 1, "0000789019": 2}
        index = (
            "Description: Daily Index\nCIK|Company Name|Form Type|Date Filed|File Name\n" + "-" * 80 + "\n"
            f"320193|Apple Inc|10-K|{stamp}|edgar/data/320193/000032019324000001/0000320193-24-000001.txt\n"
            f"789019|Microsoft Corp|10-Q|{stamp}|edgar/data/789019/000078901924000001/0000789019-24-000001.txt\n"
        )
        fetched = []

        def respond(request):
            path = request.url.path
            if path.endswith(f"master.{stamp}.idx"):
                return httpx.Response(200, text=index)
            if path.endswith(".idx"):
                return httpx.Response(404)
            cik = path.rsplit("CIK", 1)[1].removesuffix(".json")
            fetched.append(cik)
            return httpx.Response(200, json={"entityName": cik, "facts": {"us-gaap": {"Assets": {"units": {"USD": [
                {"end": "2023-09-30", "val": values[cik], "accn": f"{cik}-24-000001", "filed": filed, "form": "10-K"},
            ]}}}}})

        with patch.dict(os.environ, CONTACT, clear=False):
            client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
            run_ingestion(self.store, self.profiles, ["sec_company_facts"], client=client, mode="history",
                          start=filed, end=filed, today=(day + timedelta(days=1)).strftime("%Y-%m-%d"))
            values["0000789019"] = 5
            with patch.object(OfficialClient, "query", side_effect=AssertionError("走查不应回落到 query()")):
                status, plan = compare_category(self.store, self.profiles, ["sec_company_facts"], ["sec_company_facts"],
                                                client=client, cancelled=lambda: False, notify=lambda result: None)
                fetched.clear()
                report = repair_category(self.store, self.profiles, plan, client=client,
                                         cancelled=lambda: False, notify=lambda progress: None)
            client.close()
        self.assertEqual(status, "complete")
        self.assertEqual([item["batch"] for item in plan], ["0000789019"])
        self.assertEqual(fetched, ["0000789019"])
        self.assertEqual(report["written"], 1)
        rows = self.store.query_rows(self.profiles["sec_company_facts"], code="0000789019")["rows"]
        self.assertEqual(rows[0]["value"], "5")

    def test_legacy_plan_without_batch_is_rejected(self):
        report = repair_category(self.store, self.profiles, [{
            "dataset_id": "sec_company_facts", "partition_id": "x", "params": {"filed_date": "2024-01-02"},
            "code": None, "api_name": None, "start": None, "end": None, "source_digest": "", "digest": "",
        }], client=None, cancelled=lambda: False, notify=lambda progress: None)
        self.assertEqual(report["failed"], 1)


if __name__ == "__main__":
    unittest.main()
