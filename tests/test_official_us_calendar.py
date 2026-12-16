"""Offline contract tests for the Eastern-time economic calendar."""

from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import httpx

from financedb import official_us_calendar as calendar
from financedb.catalog import load_profiles
from financedb.ingest import IngestCancelled, RequestError, run_ingestion
from financedb.official_sources import OfficialClient
from financedb.storage import Store


DATASET = "us_event_calendar"
NY_PAGE = """<td class="ts-data-table-head"><div>December 2026</div></td>
<td><div>17<br/><span class="ts-accordion-content">
<a href="https://elsewhere.invalid">Initial Claims</a><br/>
<a href="a">Philadelphia Fed Manufacturing Survey</a><br/>(08:30)<br/>
<a href="b">NAR Pending Home Sales Index</a><img alt="PDF"><br/>(10:00)<br/>
<a href="b">NAR Pending Home Sales Index</a><br/>(10:00)<br/>
<a href="c">Personal Income and the PCE Deflator</a><br/>(08:30)
</span></div></td>"""
ICS = r"""BEGIN:VCALENDAR
BEGIN:VEVENT
SUMMARY:Personal Income and Outlays\, November 2026
DTSTART:20261223T133000Z
UID:pce
SEQUENCE:2
END:VEVENT
BEGIN:VEVENT
SUMMARY:Personal Income and Outlays\, November 2026
DTSTART:20261222T133000Z
UID:pce
SEQUENCE:1
END:VEVENT
BEGIN:VEVENT
SUMMARY:GDP (Third Estimate)\, 3rd Quar
 ter 2026
DTSTART;VALUE=DATE-TIME:20261223T133000Z
UID:gdp
END:VEVENT
END:VCALENDAR"""
FOMC = """<h4><a>2026 FOMC Meetings</a></h4>
<div class="fomc-meeting__month"><strong>December</strong></div>
<div class="fomc-meeting__date">8-9*</div>
<div class="fomc-meeting__minutes">(Released January 05, 2027)</div>
<h4><a>2027 FOMC Meetings</a></h4>
<div class="fomc-meeting__month"><strong>Apr/May</strong></div>
<div class="fomc-meeting__date">30-1</div>
<div class="fomc-meeting__month"><strong>August</strong></div>
<div class="fomc-meeting__date">22 (notation vote)</div>
<div class="fomc-meeting__month"><strong>October</strong></div>
<div class="fomc-meeting__date">26-27</div>
<p>Monetary Policy Strategy Meeting</p>"""


class CalendarTests(unittest.TestCase):
    def client(self, pages):
        def respond(request):
            self.assertEqual(request.method, "GET")
            page = pages.get(str(request.url))
            return httpx.Response(200, text=page) if page is not None else httpx.Response(404)

        client = OfficialClient(transport=httpx.MockTransport(respond), min_interval=0)
        self.addCleanup(client.close)
        return client

    def test_nyfed_day_cell_times_dedup_and_source_urls(self):
        url = calendar._NYFED + "dec26"
        day = date(2026, 12, 17)
        rows = calendar.fetch(self.client({url: NY_PAGE}), DATASET, day, day)
        self.assertEqual([(row["event_name"], row["release_time_et"]) for row in rows],
                         [("费城联储制造业指数", "08:30"), ("成屋签约销售指数", "10:00"), ("初请失业金人数", "")])
        self.assertTrue(all(row["source_url"] == url and row["source"] == "NYFed" for row in rows))
        self.assertTrue(all(len(row["event_id"]) < 100 and row["release_date"] == str(day) for row in rows))
        changed = calendar.fetch(self.client({url: NY_PAGE.replace("08:30", "08:45")}), DATASET, day, day)
        self.assertEqual(rows[0]["event_id"], changed[0]["event_id"])
        for safe in (url, calendar._BEA, calendar._FOMC):
            self.assertTrue(calendar.is_event_url(safe))
        for unsafe in (None, url + "/../redirect", url + "?next=x", "javascript:alert(1)",
                       calendar._BEA.replace("www.bea.gov", "www.bea.gov.invalid")):
            self.assertFalse(calendar.is_event_url(unsafe))

    def test_bea_revisions_dst_dates_and_cancellation(self):
        rows = calendar._bea(ICS.replace("\n", "\r\n"))
        self.assertEqual([(r["release_date"], r["release_time_et"], r["period"]) for r in rows],
                         [("2026-12-23", "08:30", "2026-11"), ("2026-12-23", "08:30", "2026-Q3")])
        no_old_version = calendar.fetch(self.client({calendar._ICS: ICS}), DATASET,
                                        date(2026, 12, 21), date(2026, 12, 22))
        self.assertEqual(no_old_version, [])
        revised = ICS.replace("20261223T133000Z", "20260721T123000Z").replace(
            "SEQUENCE:2", "SEQUENCE:3\nSTATUS:CANCELLED")
        first = calendar._bea(revised)[0]
        self.assertEqual(first["event_id"], rows[0]["event_id"])
        self.assertEqual((first["status"], first["release_time_et"]), ("cancelled", "08:30"))
        self.assertEqual(calendar._et_start("DTSTART", "20270101T023000Z"), (date(2026, 12, 31), "21:30"))
        self.assertEqual(calendar._et_start("DTSTART;VALUE=DATE", "20261231"), (date(2026, 12, 31), ""))
        self.assertEqual(calendar._et_start("DTSTART;TZID=America/Chicago", "20261231T073000"),
                         (date(2026, 12, 31), "08:30"))

    def test_fomc_cross_month_minutes_and_non_decision_meetings(self):
        rows = calendar._fomc(FOMC)
        self.assertEqual([r["release_date"] for r in rows],
                         ["2026-12-08", "2026-12-09", "2027-01-05", "2027-04-30", "2027-05-01", "2027-10-26"])
        self.assertEqual([r["release_date"] for r in rows if "利率决议" in r["event_name"]],
                         ["2026-12-09", "2027-05-01"])
        self.assertTrue(all(not r["release_time_et"] for r in rows))
        self.assertIn("不议息", rows[-1]["event_name"])
        self.assertEqual(rows[2]["period"], "2026-12-09")

    def test_unpublished_nyfed_month_does_not_fail_ingestion(self):
        pages = {calendar._NYFED + "dec26": NY_PAGE, calendar._ICS: ICS, calendar._FOMC: FOMC}
        with TemporaryDirectory() as directory:
            store = Store(f"sqlite:///{Path(directory) / 'events.sqlite3'}")
            try:
                store.initialize()
                result = run_ingestion(store, load_profiles(), [DATASET], client=self.client(pages),
                                       mode="incremental", today="2026-12-16")
                self.assertEqual(result["datasets"][0]["status"], "complete", result)
                self.assertEqual(store.row_count(DATASET), 8)
                self.assertIn("NYFed 2027-01", store.list_partitions(DATASET, 1)[0]["message"])
            finally:
                store.close()

    def test_broken_sources_are_isolated_but_total_failure_and_cancellation_propagate(self):
        day = date(2026, 12, 23)
        pages = {calendar._NYFED + "dec26": NY_PAGE.replace("December", "November"),
                 calendar._ICS: ICS, calendar._FOMC: "<html>please wait</html>"}
        rows = calendar.fetch(self.client(pages), DATASET, day, day)
        self.assertEqual([row["source"] for row in rows], ["BEA", "BEA"])
        self.assertEqual(len(rows.warnings), 2)
        pages[calendar._ICS] = ICS.replace("END:VCALENDAR", "")
        with self.assertRaises(RequestError):
            calendar.fetch(self.client(pages), DATASET, day, day)
        with self.assertRaises(IngestCancelled):
            calendar.fetch(self.client({}), DATASET, day, day, lambda: True)
