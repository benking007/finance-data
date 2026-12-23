from datetime import date, datetime, timezone
import unittest

from financedb.catalog import load_profiles
from financedb.ingest import SHANGHAI, incremental_date_range
from financedb.schedule_policy import table_schedule_policy, table_schedule_target


class TableSchedulePolicyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profiles = load_profiles()

    def policy(self, table):
        return table_schedule_policy(self.profiles[table])

    def target(self, table, now, **options):
        policy = self.policy(table)
        return table_schedule_target(now, policy["default_time"], policy, **options)

    def test_reviewed_defaults_are_in_beijing_time(self):
        expected = {
            "adj_factor": "09:30", "stk_auction": "09:30", "daily": "16:15",
            "daily_basic": "17:15", "index_basic": "18:00", "cb_price_chg": "18:15",
            "hk_daily": "19:15", "factor_value": "19:45", "opt_basic": "20:15",
            "us_daily": "09:30", "ths_hot": "22:40", "margin": "09:15",
        }
        for table, clock in expected.items():
            with self.subTest(table=table):
                policy = self.policy(table)
                self.assertEqual((policy["default_time"], policy["earliest_time"]), (clock, clock))

    def test_dashboard_recommendations_and_cutoffs_preserve_custom_morning_times(self):
        expected = {"sge_daily": "21:30", "yc_cb": "21:45", "nyfed_reference_rate": "22:30",
                    "us_tycr": "08:15", "us_trycr": "08:20", "fx_daily": "08:30", "usd_index_daily": "09:30"}
        for table, clock in expected.items():
            with self.subTest(table=table):
                policy = self.policy(table)
                self.assertEqual((clock, "daily"), (policy["default_time"], policy["kind"]))
                self.assertEqual("08:00" if table == "usd_index_daily" else None, policy["earliest_time"])
                at = datetime.fromisoformat(f"2026-12-23T{clock}").replace(tzinfo=SHANGHAI)
                end = incremental_date_range(self.profiles[table], at)[1]
                same = table in {"sge_daily", "yc_cb"}
                self.assertEqual(end, date(2026, 12, 23 if same else 22))
                if same:
                    early = at.replace(hour=21, minute=29)
                    self.assertEqual(incremental_date_range(self.profiles[table], early)[1], date(2026, 12, 22))

    def test_retention_and_polling_frequency_are_separate(self):
        cases = {
            "daily": ("daily", "trading_day", "history"),
            "ths_member": ("current", "daily", "current_membership"),
            "fund_basic": ("current", "daily", "current_entity"),
            "idx_anns": ("history", "daily", "history"),
            "fund_portfolio": ("history", "daily", "history"),
            "index_weight": ("history", "daily", "history"),
            "index_classify": ("history", "daily", "history"),
            "weekly": ("history", "weekly", "history"),
            "index_monthly": ("history", "monthly", "history"),
            "stk_week_month_adj": ("history", "daily", "history"),
        }
        for table, expected in cases.items():
            with self.subTest(table=table):
                policy = self.policy(table)
                self.assertEqual((policy["kind"], policy["cadence"], policy["retention"]), expected)
        for table in ("ths_member", "fund_portfolio"):
            self.assertEqual(self.policy(table)["default_time"], "21:30")
            self.assertIsNone(self.policy(table)["earliest_time"])

    def test_closed_session_suppresses_only_verified_calendar_date(self):
        friday = date(2026, 12, 4)
        saturday = date(2026, 12, 5)
        sunday = date(2026, 12, 6)
        calendar = {friday: True, saturday: False, sunday: False}

        def is_open(calendar_name, exchange, day):
            self.assertEqual((calendar_name, exchange), ("trade_cal", "SSE"))
            return calendar.get(day)

        now = datetime(2026, 12, 5, 8, tzinfo=timezone.utc)
        last = datetime(2026, 12, 4, 16, 15, tzinfo=SHANGHAI)
        upcoming = datetime(2026, 12, 7, 16, 15, tzinfo=SHANGHAI)
        self.assertEqual(self.target("daily", now, session_open=is_open), last)
        self.assertEqual(self.target("daily", now, next_run=True, session_open=is_open), upcoming)
        self.assertEqual(self.target("daily", now, next_run=True),
                         datetime(2026, 12, 5, 16, 15, tzinfo=SHANGHAI))

    def test_next_day_publication_uses_previous_market_date(self):
        checked = []

        def is_open(calendar_name, exchange, day):
            checked.append((calendar_name, exchange, day))
            return day.day == 4

        now = datetime(2026, 12, 5, 9, 30, tzinfo=SHANGHAI)
        self.assertEqual(self.target("us_daily", now, session_open=is_open), now)
        self.assertEqual(checked, [("us_tradecal", None, date(2026, 12, 4))])
        self.assertEqual(self.policy("etf_share_size")["calendar_offset"], 1)
        self.assertEqual(self.policy("etf_auction")["calendar_offset"], 0)

    def test_friday_margin_data_can_be_polled_on_monday_morning(self):
        now = datetime(2026, 12, 7, 9, 15, tzinfo=SHANGHAI)
        for table in ("margin", "margin_detail"):
            self.assertEqual(self.policy(table)["cadence"], "daily")
            self.assertEqual(self.target(table, now, session_open=lambda *args: False), now)

    def test_week_and_month_boundaries_and_exact_cutoff(self):
        now = datetime(2026, 12, 4, 21, 29, tzinfo=SHANGHAI)
        self.assertEqual(self.target("weekly", now), datetime(2026, 11, 27, 21, 30, tzinfo=SHANGHAI))
        self.assertEqual(self.target("weekly", now, next_run=True),
                         datetime(2026, 12, 4, 21, 30, tzinfo=SHANGHAI))
        now = datetime(2026, 12, 31, 21, 30, tzinfo=SHANGHAI)
        self.assertEqual(self.target("monthly", now), now)
        self.assertEqual(self.target("monthly", now, next_run=True),
                         datetime(2027, 1, 31, 21, 30, tzinfo=SHANGHAI))


if __name__ == "__main__":
    unittest.main()
