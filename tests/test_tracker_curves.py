"""Offline five-minute rollup tests. Use only the dashboard cache and fake API."""

from datetime import datetime, timedelta, timezone
import os
from threading import Event
import unittest
from unittest.mock import Mock, patch

from financedb.dashboard_data import SeriesCache, UpstreamError
from financedb.tracker_curves import BEIJING, HISTORY, MINUTES, WORKING, TrackerCurves


CODES = tuple(f"510{i:03d}.SH" for i in range(20)) + tuple(f"159{i:03d}.SZ" for i in range(4))
DAY = datetime(2026, 12, 16, tzinfo=BEIJING)
FLAG = "FINANCEDB_TRACKER_INTRADAY"


class TrackerCurvesTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {FLAG: "1"}))
        self.cache = SeriesCache(":memory:")
        self.addCleanup(self.cache.close)
        self.api = Mock()
        self.api.realtime.side_effect = self.fetch
        self.curves = TrackerCurves(self.api, self.cache, CODES)

    def fetch(self, dataset, codes):
        self.assertEqual(dataset, "rt_etf_k")
        self.assertLessEqual(len(codes), 20)
        return {"rows": [{"ts_code": code, "amount": 100 * (self.pos + 1), "source": "internet",
                          "source_time": self.stamp.astimezone(timezone.utc).isoformat()} for code in codes]}

    def sample(self, pos, day=DAY, lag=0):
        self.pos = pos
        target = day + timedelta(minutes=MINUTES[pos])
        self.stamp = target - timedelta(seconds=lag)
        self.curves.sample(target + timedelta(seconds=5))

    def test_grid_batching_restart_and_complete_cumulative_curves(self):
        self.assertEqual(len(MINUTES), 48)
        self.assertEqual((MINUTES[0], MINUTES[23], MINUTES[24], MINUTES[41], MINUTES[47]),
                         (575, 690, 785, 870, 900))
        for i in range(47):
            self.sample(i, lag=0 if i == 23 else 60)
            self.sample(i)
            if i == 22:
                self.curves = TrackerCurves(self.api, self.cache, CODES)
            self.assertEqual(self.curves.data(), {})
        self.sample(47, lag=20)  # pre-close quote cannot establish daily turnover
        self.assertEqual(self.curves.data(), {})
        self.sample(47)
        self.assertEqual(self.api.realtime.call_count, 49 * 2)
        self.assertEqual(self.api.realtime.call_args_list[0].args[1], list(CODES[:20]))
        self.assertEqual(self.api.realtime.call_args_list[1].args[1], list(CODES[20:]))
        restored = TrackerCurves(self.api, self.cache, CODES)
        rows = restored.data()["20261216"]
        self.assertEqual(set(rows), {c[:6] for c in CODES})
        self.assertEqual(rows["159003"], [round(i / 48, 7) for i in range(1, 49)])
        self.assertAlmostEqual(1 - rows["510002"][41], 0.125)
        restricted = TrackerCurves(self.api, self.cache, CODES[:1])
        self.assertEqual(set(restricted.data()["20261216"]), {"510000"})

    def test_retry_only_unusable_points_without_rolling_back_turnover(self):
        self.sample(0)
        self.api.realtime.side_effect = lambda dataset, codes: {
            "rows": [dict(row, amount=50) if row["ts_code"] == CODES[0] else row
                     for row in self.fetch(dataset, codes)["rows"]]}
        self.sample(1)
        self.api.realtime.side_effect = self.fetch
        self.sample(1)
        self.api.realtime.assert_called_with("rt_etf_k", [CODES[0]])
        self.assertEqual(self.cache.snapshot(WORKING)[CODES[0]]["points"][:2], [100, 200])

    def test_rejects_missing_mixed_invalid_or_regressing_points_per_etf(self):
        def corrupt(dataset, codes):
            data = self.fetch(dataset, codes)
            if self.pos == 8 and codes[0] == CODES[0]:
                rows = data["rows"]
                rows[0]["source_time"] = None
                rows[0]["collected_at"] = self.stamp.isoformat()
                rows[1]["source_time"] = (self.stamp - timedelta(days=1)).isoformat()
                rows[2]["source_time"] = (self.stamp + timedelta(seconds=40)).isoformat()
                rows[3]["source_time"] = (self.stamp - timedelta(seconds=121)).isoformat()
                rows[4]["stale"] = True
                rows[5]["amount"] = float("nan")
                rows[6]["amount"] = -1
                rows[7]["amount"] = 10  # cumulative amount regresses
                rows[8]["source"] = "tushare"
                rows[9]["ts_code"] = CODES[10]  # duplicate code
                rows[11]["amount"] = True
                rows[12]["source_time"] = self.stamp.replace(tzinfo=None).isoformat()
                rows[13]["ts_code"] = CODES[21]  # returned in the wrong batch
                rows[14].pop("amount")
            return data

        self.api.realtime.side_effect = corrupt
        for i in range(48):
            self.sample(i)
        self.assertEqual(set(self.curves.data()["20261216"]), {c[:6] for c in CODES[15:]})
        # A new day cannot inherit yesterday's missing cells or unfinished total.
        self.sample(47, DAY + timedelta(days=1))
        self.assertNotIn("20261217", self.curves.data())

    def test_access_disabled_revoked_and_resumed(self):
        for i in range(48):
            self.sample(i)
        self.assertIn("20261216", self.curves.data())
        with patch.dict(os.environ, {FLAG: ""}):
            inactive = TrackerCurves(self.api, self.cache, CODES)
            inactive.run(Event())
            self.assertEqual(inactive.data(), {})
        for status in (403, 404):
            with self.subTest(status=status):
                self.cache.save_snapshot(HISTORY, {"20261216": {"510000": [1.0] * 48}})
                self.curves = TrackerCurves(self.api, self.cache, CODES)
                self.api.realtime.side_effect = [{"rows": []}, UpstreamError(status, "denied", "不可用")]
                self.sample(0, DAY + timedelta(days=1))
                self.assertEqual(self.curves.data(), {})
                self.assertEqual(self.cache.snapshot(WORKING), {})
                self.assertEqual(TrackerCurves(self.api, self.cache, CODES).data(), {})
        self.api.realtime.side_effect = self.fetch
        for i in range(48):
            self.sample(i, DAY + timedelta(days=2))
        self.assertEqual(list(self.curves.data()), ["20261218"])

    def test_no_requests_on_closed_days_outside_windows_or_after_stop(self):
        for minute in (570, 574, 578, 730, 780, 784, 903, 950):
            self.curves.sample(DAY + timedelta(minutes=minute))
        self.sample(0, DAY + timedelta(days=3))  # Saturday
        self.cache.save_snapshot("market_calendar_v1:SSE", {"2026-12-16": False})
        self.sample(0)
        stop = Event()
        stop.set()
        self.curves.run(stop)
        self.curves.sample(DAY + timedelta(days=1, minutes=575), stop)
        self.api.realtime.assert_not_called()

    def test_last_30_complete_sessions_only(self):
        self.curves = TrackerCurves(self.api, self.cache, CODES[:1])
        day = DAY - timedelta(days=60)
        completed = []
        while day <= DAY:
            if day.weekday() < 5:
                for i in range(48):
                    self.sample(i, day)
                completed.append(day.strftime("%Y%m%d"))
            day += timedelta(days=1)
        self.assertEqual(list(self.curves.data()), completed[-30:])
        self.assertEqual(list(self.cache.snapshot(HISTORY)), completed[-30:])
