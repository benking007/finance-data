from datetime import date, datetime, time, timedelta
import unittest

from financedb.catalog import load_profiles
from financedb.ingest import SHANGHAI, plan_partitions, run_ingestion
from financedb.schedule_policy import table_schedule_policy, table_schedule_target
from financedb.storage import Store


SUNDAY = date(2026, 12, 13)
SYNCED_THROUGH = date(2026, 12, 12)


def calendar_rows(exchange, first, last):
    rows, day = [], first
    while day <= last:
        rows.append({"exchange": exchange, "cal_date": day.strftime("%Y%m%d"),
                     "is_open": int(day.weekday() < 5), "pretrade_date": None})
        day += timedelta(days=1)
    return rows


class ConceptClient:
    def __init__(self):
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        self.calls.append((profile["id"], dict(params)))
        if profile["id"] == "trade_cal":
            first = datetime.strptime(params["start_date"], "%Y%m%d").date()
            last = min(datetime.strptime(params["end_date"], "%Y%m%d").date(), SYNCED_THROUGH)
            return calendar_rows(params["exchange"], first, last)
        day = datetime.strptime(params["trade_date"], "%Y%m%d").date()
        if day.weekday() >= 5:
            return []
        return [{"theme_code": "000001.DC", "trade_date": params["trade_date"], "name": "题材"}]

    def concept_days(self):
        return [params["trade_date"] for dataset, params in self.calls if dataset == "dc_concept"]


class WeekendCalendarTest(unittest.TestCase):
    """trade_cal is synced through yesterday, so today's slot is never in it."""

    def setUp(self):
        self.profiles = {key: value for key, value in load_profiles().items() if key in ("trade_cal", "dc_concept")}
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.store.commit_partition(self.profiles["trade_cal"], "fixture", {},
                                    calendar_rows("SSE", date(2026, 11, 1), SYNCED_THROUGH))

    def planned(self, mode, **options):
        return [partition.params["trade_date"] for partition in plan_partitions(
            self.store, self.profiles["dc_concept"], mode=mode, today=SUNDAY, **options)]

    def test_sunday_evening_incremental_does_not_request_the_unsynced_sunday(self):
        days = self.planned("incremental", current_time=time(21, 9))
        self.assertEqual(days, ["20261207", "20261208", "20261209", "20261210", "20261211"])

    def test_require_nonempty_concept_completes_on_a_weekend_run(self):
        client = ConceptClient()
        result = run_ingestion(self.store, self.profiles, ["dc_concept"], client=client, mode="incremental",
                               start=date(2026, 12, 7), end=SUNDAY, today=SUNDAY)
        self.assertEqual(result["status"], "complete", result)
        self.assertNotIn("20261213", client.concept_days())
        self.assertNotIn("20261212", client.concept_days())

    def test_a_synced_calendar_still_decides(self):
        self.store.commit_partition(self.profiles["trade_cal"], "weekend-session", {},
                                    [{"exchange": "SSE", "cal_date": "20261213", "is_open": 1, "pretrade_date": None}])
        self.assertEqual(self.planned("incremental", current_time=time(21, 9))[-1], "20261213")

    def test_history_plans_keep_unsynced_weekends(self):
        days = self.planned("history", start=date(2026, 12, 7), end=SUNDAY)
        self.assertEqual(days[-1], "20261213")

    def test_weekday_today_is_still_collected_before_the_calendar_syncs(self):
        monday = date(2026, 12, 14)
        days = [partition.params["trade_date"] for partition in plan_partitions(
            self.store, self.profiles["dc_concept"], mode="incremental", today=monday, current_time=time(20, 30))]
        self.assertEqual(days[-1], "20261214")
        self.assertNotIn("20261213", days)


class WeekendScheduleTest(unittest.TestCase):
    def setUp(self):
        self.policy = table_schedule_policy(load_profiles()["dc_concept"])
        sessions = {day: day.weekday() < 5 for day in
                    (date(2026, 12, 7) + timedelta(days=offset) for offset in range(6))}
        self.session_open = lambda calendar, exchange, day: sessions.get(day)

    def target(self, now, **options):
        return table_schedule_target(now, self.policy["default_time"], self.policy,
                                     session_open=self.session_open, **options)

    def test_unsynced_weekend_is_not_a_trading_day_slot(self):
        self.assertEqual((self.policy["cadence"], self.policy["calendar_offset"]), ("trading_day", 0))
        sunday_evening = datetime(2026, 12, 13, 21, 9, tzinfo=SHANGHAI)
        self.assertEqual(self.target(sunday_evening), datetime(2026, 12, 11, 20, 15, tzinfo=SHANGHAI))
        self.assertEqual(self.target(sunday_evening, next_run=True), datetime(2026, 12, 14, 20, 15, tzinfo=SHANGHAI))

    def test_unsynced_weekday_keeps_its_slot(self):
        monday_evening = datetime(2026, 12, 14, 20, 30, tzinfo=SHANGHAI)
        self.assertEqual(self.target(monday_evening), datetime(2026, 12, 14, 20, 15, tzinfo=SHANGHAI))

    def test_other_calendars_are_unchanged(self):
        policy = table_schedule_policy(load_profiles()["hk_daily"])
        self.assertEqual(policy["calendar"], "hk_tradecal")
        sunday_evening = datetime(2026, 12, 13, 23, 0, tzinfo=SHANGHAI)
        target = table_schedule_target(sunday_evening, policy["default_time"], policy,
                                       session_open=lambda calendar, exchange, day: None)
        self.assertEqual(target.date(), SUNDAY)


if __name__ == "__main__":
    unittest.main()
