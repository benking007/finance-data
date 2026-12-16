"""Offline tests of official Fed speech metadata. No live URLs are requested."""
import json
import unittest
from datetime import date
from html import escape
from unittest.mock import patch

import httpx

from financedb import official_fed_speeches as speeches
from financedb.catalog import load_profiles
from financedb.ingest import IngestCancelled, RequestError
from financedb.official_sources import OfficialClient


DATASET = "fed_official_speeches"
BOARD = "https://www.federalreserve.gov"
ARTICLE = BOARD + "/newsevents/testimony/bowman20261215a.htm"
RSS = BOARD + "/feeds/speeches_and_testimony.xml"
YEAR = BOARD + "/newsevents/testimony/2026-testimony.htm"
FEED = f"""<rss><channel>
<item><title>Bowman, Test title</title><link><![CDATA[{ARTICLE}]]></link>
<pubDate>Mon, 14 Dec 2026 16:00:00 -0500</pubDate></item>
<item><title>Other, Wrong date</title><link>{BOARD}/newsevents/speech/example20260230a.htm</link></item>
<item><title>Other, Invalid link</title><link>https://example.org/news</link></item>
</channel></rss>"""
ANNUAL = """<div class="col-sm-6 eventlist__event">
<p><a href="/newsevents/testimony/bowman20261215a.htm"><em>Updated &amp; verified</em></a></p>
<p><a class="watchLive" href="/newsevents/testimony/bowman20261215a.htm">Watch Live</a></p>
<p class="news__speaker">Vice Chair for Supervision Michelle W. Bowman</p>
<p>Body must not be stored</p></div>"""


def listing(site):
    return site.origin + site.listing


class FedSpeechTests(unittest.TestCase):
    def setUp(self):
        self.pages, self.urls = {}, []
        self.client = OfficialClient(transport=httpx.MockTransport(self.serve), min_interval=0)
        self.addCleanup(self.client.close)
        self.logs = self.enterContext(patch.object(speeches.ops_log, "emit"))

    def serve(self, request):
        self.urls.append(str(request.url))
        page = self.pages.get(self.urls[-1])
        if isinstance(page, httpx.Response):
            return page
        return httpx.Response(200, text=page) if page else httpx.Response(404)

    def query(self, start="2026-01-01", end="2026-12-15", cancelled=None):
        return self.client.query(load_profiles()[DATASET], {"start_date": start, "end_date": end}, cancelled=cancelled)

    def test_rss_and_annual_merge_on_url_and_keep_release_time_separate(self):
        self.pages = {RSS: FEED, YEAR: ANNUAL}
        row, = self.query("2026-12-15")
        self.assertEqual(row["speech_date"], "2026-12-15")
        self.assertEqual(row["published_at"], "2026-12-14 21:00:00")
        self.assertEqual(row["kind"], "证词")
        self.assertEqual(row["speaker"], "Michelle W. Bowman")
        self.assertEqual(row["title"], "Updated & verified")
        self.assertEqual(row["source_url"], ARTICLE)
        self.assertEqual(len(row["speech_id"]), 32)
        self.assertNotIn("Body", str(row))
        date.fromisoformat(row["retrieved_on"])
        self.assertEqual(self.query("2026-12-14", "2026-12-14"), [])
        self.pages.pop(RSS)
        refreshed, = self.query()
        self.assertEqual(row["speech_id"], refreshed["speech_id"])
        self.assertNotIn("published_at", refreshed)  # Preserve old UTC metadata when the RSS feed rolls.
        self.assertEqual(self.urls.count(RSS), 3)

    def test_feed_alone_cannot_infer_timezone_or_manufacture_publication(self):
        self.pages = {RSS: FEED.replace(" -0500", "")}
        row, = self.query()
        self.assertEqual(row["speaker"], "Bowman")
        self.assertNotIn("published_at", row)
        self.assertTrue(any(call.args[:2] == ("request.failed", "WARN") for call in self.logs.call_args_list))

    def test_scheduled_rss_only_reads_one_feed_and_manual_refresh_still_reads_all(self):
        self.pages = {RSS: FEED.replace(" -0500", ""), YEAR: ANNUAL}
        params = self.client, DATASET, date(2026, 12, 1), date(2026, 12, 15)
        quick, = speeches.fetch(*params, rss_only=True)
        self.assertEqual(self.urls, [RSS])
        self.assertNotIn("published_at", quick)
        self.pages[RSS] = "not an RSS document"
        with self.assertRaisesRegex(RequestError, "RSS"):
            speeches.fetch(*params, rss_only=True)
        self.assertEqual(self.urls, [RSS, RSS])
        manual, = speeches.fetch(*params)
        self.assertIn(listing(speeches._MN), self.urls)
        self.assertEqual(quick["speech_id"], manual["speech_id"])

    def test_official_cards_filter_non_speech_visits_and_external_details(self):
        detail = "/from-the-president/remarks/2026/example"
        self.pages = {
            listing(speeches._NY): """<tr><td>Dec 15, 2026</td><td>
              <a href="/newsevents/speeches/2026/wil261215">Williams: Title: Part II</a></td></tr>""",
            listing(speeches._CHI): """<div class="cyan-publication"><a href="/publications/speeches/2026/event">Event</a>
              <p>December 11, 2026</p><p>Goolsbee joined a Q&amp;A.</p></div>""",
            listing(speeches._MN): """<li class="i9-c-related-content__group--item">
              <a href="/speeches/2026/meeting">Meeting</a><div>November 18, 2026</div></li>""",
            listing(speeches._STL): f"""
              <a href="https://example.org{detail}" aria-label="Other">Speeches and Q&amp;A</a>
              <a href="{detail}-visit" aria-label="Visit">Community Engagement</a>
              <a href="{detail}" aria-label="Interview"><p>Media Interviews</p><h2>Interview</h2></a>""",
            speeches._STL.origin + detail: """<div class="field-content"><p><strong>Dec. 14, 2026</strong></p>
              <p>President Alberto Musalem attended.</p></div>""",
        }
        rows = {row["institution"]: row for row in self.query()}
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows["纽约联储"]["title"], "Title: Part II")
        self.assertEqual(rows["芝加哥联储"]["kind"], "问答")
        self.assertEqual(rows["明尼阿波利斯联储"]["speech_date"], "2026-11-18")
        self.assertEqual(rows["圣路易斯联储"]["kind"], "访谈")
        self.assertEqual(rows["圣路易斯联储"]["speech_date"], "2026-12-14")
        self.assertFalse(any("example.org" in url or "visit" in url for url in self.urls))
        self.assertTrue(all(speeches.is_speech_url(r["source_url"]) for r in rows.values()))

    def test_other_regional_metadata_republishing_and_inert_json(self):
        cle = [{"contentType": "Speech", "url": "/collections/speeches/sp-20261117-speech",
                "speechTime": "2026-11-17T09:30:00-05:00", "title": "Cleveland",
                "releaseDate": "2026-11-16", "authors": [{"label": "B. Hammack"}]}]
        atl = [{"UrlNoLang": "/news-and-events/speeches/2026/02/20/event", "Date": "2026-02-20T00:00:00",
                "Title": "Test <cite>speech</cite>", "Authors": [{"FullName": "Test Official"}]}]
        self.pages = {
            listing(speeches._BOS): """<div class="row"><a href="/news-and-events/speeches/2026/test.aspx">Test</a>
              <p>November 13, 2026</p></div>""",
            listing(speeches._PHI): """<a href="/the-economy/monetary-policy/261119-address">Title</a>
              <a href="/the-economy/monetary-policy/essay">Essay</a>""",
            listing(speeches._CLE): f'<div data-info="{escape(json.dumps({"results": cle}))}"></div>',
            listing(speeches._RICH): '<a href="/press_room/speeches/thomas_i_barkin/2026/barkin_speech_20261109">Title</a>',
            listing(speeches._ATL): f"<script>var feed_123 = {json.dumps(atl)}; invalid();</script>",
            listing(speeches._KC): """<div class="card"><div><time>November 15, 2026</time>
              <a href="/speeches/address/">Title</a></div>
              <footer><a href="/senior-leadership/president/">Schmid</a></footer></div>""",
            listing(speeches._DAL): '<a href="/news/speeches/logan/2026/lkl261113">Title</a>',
            listing(speeches._SF): """<li class="wp-block-post">
              <a href="/news-and-media/speeches/mary-c-daly/2026/04/test/">Test</a><time>April 8, 2026</time></li>""",
            listing(speeches._SF_SYSTEM): """<div class="fwpl-result">
              <a href="/news-and-media/speeches/system-speeches/2026/11/other/">Reposted</a>
              <div>November 12, 2026</div><div>Remarks by a different bank.</div></div>""",
        }
        rows = self.query()
        self.assertEqual(len(rows), 8)
        self.assertEqual(len({row["institution"] for row in rows}), 8)
        self.assertEqual(next(row for row in rows if row["title"] == "Cleveland")["speech_date"], "2026-11-17")
        self.assertIn("Test speech", [row["title"] for row in rows])
        self.assertTrue(all("published_at" not in row for row in rows))

    def test_canonical_links_only_and_no_redirect(self):
        self.assertTrue(speeches.is_speech_url(ARTICLE))
        for bad in [None, "", 123, "/newsevents/testimony/bowman20261215a.htm", ARTICLE + "#tag",
                    ARTICLE.replace("https:", "http:"), ARTICLE + "?q=evil", ARTICLE + "\n",
                    ARTICLE.replace(".gov", ".gov@evil.example"), ARTICLE.replace(".gov", ".gov.evil.example"),
                    ARTICLE.replace("testimony", "testimony/%2e%2e"), BOARD + "/other.htm"]:
            with self.subTest(bad=bad):
                self.assertFalse(speeches.is_speech_url(bad))
        self.pages = {RSS: httpx.Response(302, headers={"Location": "https://example.org/bad"}), YEAR: ANNUAL}
        self.assertEqual(len(self.query()), 1)
        self.assertNotIn("https://example.org/bad", self.urls)

    def test_failed_or_malformed_source_isolated_but_total_failure_is_visible(self):
        self.pages = {RSS: "<!DOCTYPE rss><rss/>", listing(speeches._ATL): "var feed_x = [broken",
                      listing(speeches._CLE): "<html>changed</html>"}
        with self.assertRaisesRegex(RequestError, "均未返回"):
            self.query()
        self.pages[YEAR] = ANNUAL
        self.assertEqual(len(self.query()), 1)

    def test_cancellation_propagates_and_invalid_ranges_do_not_request(self):
        with self.assertRaises(IngestCancelled):
            self.query(cancelled=lambda: len(self.urls) >= 1)
        self.assertEqual(self.urls, [RSS])
        with self.assertRaises(RequestError):
            self.query("2026-12-10", "2026-12-01")
        self.assertEqual(self.urls, [RSS])
