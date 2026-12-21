"""Monthly dashboard calculations with a private SQLite cache and no upstream client."""
from contextlib import closing
import unittest

from financedb.dashboard import DashboardService, SERIES_DATASETS
from financedb.dashboard_data import SeriesCache


FIELDS = {"cpi": "nt_yoy", "ppi": "ppi_yoy", "pmi": "pmi010000", "m2": "m2_yoy"}


def periods(first, count):
    """Generate calendar labels independently of the dashboard window helpers."""
    year, month = map(int, first.split("-"))
    result = []
    for i in range(count):
        years, offset = divmod(month - 1 + i, 12)
        result.append(f"{year + years:04d}-{offset + 1:02d}")
    return result


class MonthlyContextTest(unittest.TestCase):
    def setUp(self):
        self.cache = self.enterContext(closing(SeriesCache(":memory:")))
        self.service = DashboardService(None, self.cache)

    def card(self, key, observations):
        self.service.catalog = {SERIES_DATASETS["macro:" + key]: {}}
        rows = [(month + "-01", "", {"month": month.replace("-", ""), FIELDS[key]: value})
                for month, value in observations]
        self.cache.replace_rows("macro:" + key, rows, since="2000-01-01", keep_from="2000-01-01")
        return next(card for card in self.service._macro()["cards"] if card["id"] == key)

    def test_rolling_five_years_preserves_both_endpoints_and_compares_last_60_months(self):
        # 26 lower values plus the current observation. Both the oldest and prior value
        # exceed the current value, so dropping just the oldest leaves the numerator intact.
        months = periods("2021-11", 61)
        values = [51] + [49] * 26 + [51] * 33 + [50]
        card = self.card("pmi", zip(months, values, strict=True))
        self.assertEqual((card["date"], card["period"], card["start"]),
                         ("2026年11月", "2026-11", "2021-11-01"))
        self.assertEqual((card["count"], card["pct"]), (61, 44.3))
        self.assertEqual((card["comparison60"]["count"], card["comparison60"]["pct"]), (60, 45.0))
        self.assertEqual(card["gaps"], [])
        self.assertIs(card["previousAdjacent"], True)
        self.assertEqual((card["v"], card["prev"], card["prevDate"], card["delta"]),
                         (50, 51, "2026-10-01", -1))

    def test_missing_interior_month_cannot_be_replaced_by_an_older_observation(self):
        # There are still 60 valid observations, but only 59 in the last 60 calendar months.
        months = periods("2021-11", 61)
        for missing in ("absent", "null"):
            with self.subTest(missing=missing):
                rows = [(month, None if month == "2024-02" else 1.0) for month in months
                        if month != "2024-02" or missing == "null"]
                card = self.card("cpi", rows)
                self.assertEqual((card["count"], card["pct"]), (60, 100.0))
                self.assertEqual(card["gaps"], ["2024-02"])
                self.assertIs(card["previousAdjacent"], True)
                self.assertEqual(card["delta"], 0)
                self.assertEqual(card["comparison60"]["count"], 59)
                self.assertIsNone(card["comparison60"]["pct"])

    def test_exactly_sixty_consecutive_months_qualify_without_a_61st_observation(self):
        rows = zip(periods("2021-12", 60), [-1] * 29 + [1] * 30 + [0], strict=True)
        card = self.card("ppi", rows)
        self.assertEqual((card["count"], card["pct"]), (60, 50.0))
        self.assertEqual((card["comparison60"]["count"], card["comparison60"]["pct"]), (60, 50.0))
        self.assertEqual((card["v"], card["prev"], card["delta"]), (0, 1, -1))
        self.assertEqual(card["gaps"], [])

    def test_gap_preserves_previous_observation_date_without_a_monthly_delta(self):
        card = self.card("m2", [("2026-07", None), ("2026-08", 6.9), ("2026-09", None),
                                ("2026-11", 7.1), ("2026-12", None)])
        self.assertEqual((card["period"], card["v"], card["prevDate"], card["prev"]),
                         ("2026-11", 7.1, "2026-08-01", 6.9))
        self.assertIs(card["previousAdjacent"], False)
        self.assertIsNone(card["delta"])
        self.assertEqual(card["gaps"], ["2026-09", "2026-10"])
        self.assertEqual(card["comparison60"]["count"], 2)
        self.assertIsNone(card["comparison60"]["pct"])

    def test_december_to_january_is_adjacent_including_a_zero_previous_value(self):
        for key, previous, current, delta in (("cpi", 0, -0.2, -0.2), ("ppi", -2.1, -1.9, 0.2),
                                              ("pmi", 49.8, 50.2, 0.4), ("m2", 7.1, 7.1, 0.0)):
            with self.subTest(key=key):
                card = self.card(key, [("2025-12", previous), ("2026-01", current)])
                self.assertEqual((card["prevDate"], card["period"]), ("2025-12-01", "2026-01"))
                self.assertEqual((card["prev"], card["v"], card["count"]), (previous, current, 2))
                self.assertIs(card["previousAdjacent"], True)
                self.assertAlmostEqual(card["delta"], delta)
                self.assertEqual(card["gaps"], [])
                self.assertIsNone(card["comparison60"]["pct"])

    def test_one_observation_is_not_an_extreme_or_a_missing_history(self):
        card = self.card("m2", [("2026-11", 7.1)])
        self.assertEqual((card["count"], card["comparison60"]["count"]), (1, 1))
        self.assertEqual(card["gaps"], [])
        self.assertIs(card["previousAdjacent"], False)
        for field in ("prev", "prevDate", "delta", "pct"):
            self.assertIsNone(card[field])
        self.assertIsNone(card["comparison60"]["pct"])


if __name__ == "__main__":
    unittest.main()
