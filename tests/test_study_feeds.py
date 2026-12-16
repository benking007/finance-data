"""Integration contracts for recurring study feeds and the public dashboard cache."""

from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from financedb import dashboard_feeds as feeds
from financedb.catalog import load_profiles
from financedb.ingest import SHANGHAI, incremental_date_range, run_ingestion
from financedb.schedule_policy import table_schedule_policy, table_schedule_target, table_target_key
from financedb.schedule_state import normalize_table_schedule
from financedb.storage import Store


def event(key, day="2026-12-17", source="NYFed", name="零售销售", **changes):
    row = dict(event_id=key, release_date=day, release_time_et="08:30",
               event_name=name, category="增长", period="", source=source, status="scheduled",
               source_url="https://www.newyorkfed.org/research/calendars/i-dec26", retrieved_on="2026-12-16")
    return row | changes


class PlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profiles = load_profiles()

    def test_forward_window_does_not_shift_lookback_or_explicit_repairs(self):
        now = datetime(2026, 12, 16, 7, tzinfo=SHANGHAI)
        for key, past, future in [(feeds.EVENTS, 40, 90), (feeds.BLS, 40, 90), (feeds.ACTUALS, 10, 7),
                                  (feeds.SPEECHES, 30, 0), (feeds.GOLD, 366, 0)]:
            profile = self.profiles[key]
            self.assertEqual(incremental_date_range(profile, now),
                             (now.date() - timedelta(days=past-1), now.date() + timedelta(days=future)))
            supplied = date(2026, 11, 16)
            self.assertEqual(incremental_date_range(profile, now, end=supplied)[1], supplied)
        self.assertLess(incremental_date_range(self.profiles["daily"], now)[1], now.date())

    def test_intervals_survive_midnight_and_persist_minutes(self):
        now = datetime(2026, 12, 16, 0, 3, tzinfo=SHANGHAI)
        policy = table_schedule_policy(self.profiles[feeds.SPEECHES])
        self.assertEqual(policy["interval_minutes"], 15)
        self.assertEqual(table_schedule_policy(self.profiles[feeds.EVENTS])["interval_minutes"], 360)
        last = table_schedule_target(now, "09:10", policy)
        upcoming = table_schedule_target(now, "09:10", policy, next_run=True)
        self.assertEqual((last, upcoming), (now - timedelta(minutes=8), now + timedelta(minutes=7)))
        target = table_target_key(last, policy)
        self.assertEqual(target, "2026-12-15T23:55")
        state = normalize_table_schedule(self.profiles, {"runs": {feeds.SPEECHES: {"last_target": target}}})
        self.assertEqual(state["runs"][feeds.SPEECHES]["last_target"], target)
        self.assertEqual(table_target_key(last, {}), "2026-12-15")

    def store(self):
        folder = self.enterContext(TemporaryDirectory())
        store = Store(f"sqlite:///{Path(folder) / 'f.sqlite3'}")
        self.addCleanup(store.close)
        store.initialize()
        return store

    def test_same_day_refresh_moves_event_and_only_reconciles_a_complete_source_month(self):
        profile = self.profiles[feeds.EVENTS]
        store = self.store()
        client = Mock(spec=['query'])
        client.query.side_effect = [
            [event("a"), event("b"), event("next", day="2027-01-02"), event("bea", source="BEA")],
            [event("a", day="2026-12-18"), event("new")],
        ]
        for _ in range(2):
            outcome = run_ingestion(store, self.profiles, [feeds.EVENTS], client=client,
                                    mode="incremental", today="2026-12-16")
            self.assertEqual(outcome["status"], "complete", outcome)
        self.assertEqual(client.query.call_count, 2)
        rows = {r["event_id"]: r for r in store.query_rows(profile)["rows"]}
        self.assertEqual(rows["a"]["release_date"], "2026-12-18")
        self.assertEqual([k for k, r in rows.items() if r["status"] == "unconfirmed"], ["b"])
        store.commit_partition(profile, "partial", {"start_date": "2026-12-01", "end_date": "2026-12-31"},
                               [event("partial")], status="partial")
        self.assertEqual(sum(r["status"] == "unconfirmed" for r in store.query_rows(profile)["rows"]), 1)

    def test_official_speech_revisions_keep_known_timestamp_and_full_name(self):
        profile = self.profiles[feeds.SPEECHES]
        store = self.store()
        base = dict(speech_id="unique", speech_date="2026-12-15", speaker="Michelle W. Bowman",
                    source_url="https://www.federalreserve.gov/newsevents/testimony/bowman20261215a.htm",
                    title="Testimony", institution="美联储理事会", kind="证词", retrieved_on="2026-12-16")
        for i, row in enumerate([dict(base, published_at="2026-12-14 21:00:00"), dict(base, speaker="Bowman",
                                 title="Corrected title")]):
            store.commit_partition(profile, str(i), {}, [row])
        row, = store.query_rows(profile)["rows"]
        self.assertEqual((row["speaker"], row["title"], row["published_at"]),
                         ("Michelle W. Bowman", "Corrected title", "2026-12-14 21:00:00"))


class ReadingsTests(unittest.TestCase):
    def test_utc_offsets_ignore_unknown_times_and_untrusted_urls(self):
        rows = [event("winter"), event("summer", "2026-07-01"), event("no-time", "2026-11-10", release_time_et=""),
                event("malformed", source_url="https://www.newyorkfed.org.invalid/"),
                event("old", status="unconfirmed"), event("void", status="cancelled"),
                event("dst", "2026-03-08", release_time_et="02:30")]
        items = feeds.calendar([(r["release_date"], r) for r in rows])
        self.assertEqual([r["off"] for r in items], [12, None, 13])

    def test_issuer_overrides_duplicate_nyfed_listing(self):
        bls = dict(source="BLS", release_name="Consumer Price Index for November 2026", timezone="America/New_York",
                   release_time_et="08:30", retrieved_on="2026-12-16")
        day = "2026-12-10"
        events = feeds.calendar([(day, event("cpi", day, name="消费者价格指数（CPI）", release_time_et="08:00")), (day, bls)])
        self.assertEqual([r["src"] for r in events], ["BLS"])

    def test_actuals_have_no_fuzzy_matches_or_guesses(self):
        day = "2026-12-16"
        base = dict(country="美国", currency="USD", event="价格", value=0, pre_value="1.5%", fore_value="1.6%")
        rows = [base, dict(base, value="--"), dict(base, country="中国"), dict(base, currency="EUR"),
                dict(base, event="未公布", value="—"), dict(base, event="修订", value=1), dict(base, event="修订", value=2)]
        result = feeds.announcements([(day, row) for row in rows] + [("2026-12-17", base)], day)
        by_name = {r["name"]: r for r in result}
        self.assertEqual(set(by_name), {"价格", "修订"})
        self.assertEqual(by_name["价格"]["actual"], "0")
        self.assertEqual(by_name["价格"]["forecast"], "1.6%")
        self.assertIsNone(by_name["修订"]["actual"])
        self.assertTrue(by_name["修订"]["conflict"])
