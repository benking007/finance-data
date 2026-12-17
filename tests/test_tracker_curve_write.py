"""Transactional ETF-day replacement, including simultaneous live and repair writes."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from financedb.business_tables import BusinessFieldError
from financedb.catalog import load_profiles
from financedb.storage import Store
from financedb.tracker_grid import LIVE_SOURCE, TUSHARE_SOURCE


DATASET = "etf_tracker_curve"
NO_CHANGE = {"inserted": 0, "updated": 0}


def live(*amounts, stamp="10:00", day="20261217", code="510300.SH"):
    return {"trade_date": day, "ts_code": code, "amount_1500": None, "source": LIVE_SOURCE,
            "progress": json.dumps({"amounts_yuan": amounts}),
            "collected_at": f"{day[:4]}-{day[4:6]}-{day[6:]}T{stamp}:00+08:00"}


def close(total=4800, stamp="15:05", source=LIVE_SOURCE):
    return live(stamp=stamp) | {"progress": json.dumps([i / 48 for i in range(1, 49)]),
                                "amount_1500": total, "source": source}


class TrackerCurveWriteTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.url = f"sqlite:///{Path(directory, 'curves.sqlite')}"
        self.store = Store(self.url)
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.profile = load_profiles()[DATASET]

    def apply(self, *rows):
        return self.store.apply_business_rows(self.profile, list(rows))

    def rows(self):
        return self.store.query_rows(self.profile)["rows"]

    def test_delayed_truncated_and_unchanged_replies_do_not_advance(self):
        original = live(100, 200)
        self.assertEqual(self.apply(original), {"inserted": 1, "updated": 0})
        for row in (live(90, stamp="10:01"), live(20, 40, 60, stamp="09:59"), live(100, 200, stamp="10:01"),
                    live(90, 200) | {"collected_at": "2026-12-17T02:00:00Z"}):
            with self.subTest(row=row):
                self.assertEqual(self.store.compare_business_rows(self.profile, [row]), {"missing": [], "changed": []})
                self.assertEqual(self.apply(row), NO_CHANGE)
        self.assertEqual(self.rows()[0]["collected_at"], original["collected_at"])
        revised = live(95, 190) | {"collected_at": "2026-12-17T02:01:00Z"}
        self.assertEqual(self.apply(revised), {"inserted": 0, "updated": 1})
        self.assertEqual(self.rows()[0]["progress"], revised["progress"])
        self.assertEqual(self.store.list_partitions(DATASET), [])

    def test_whole_rows_are_isolated_by_code_and_day_in_one_batch(self):
        advanced = live(90, 210, stamp="10:01")
        other = live(80, code="159919.SZ")
        prior = live(15, 30, 45, day="20261216")
        self.assertEqual(self.apply(live(100), prior, advanced, other, live(10, stamp="10:02"),
                                    live(90, 210, stamp="10:04"), live(100, 200, stamp="10:03")),
                         {"inserted": 3, "updated": 0})

        def by_key(rows):
            return {(r["ts_code"], r["trade_date"]): r["progress"] for r in rows}

        self.assertEqual(by_key(self.rows()), by_key([advanced, other, prior]))
        self.assertEqual(self.store.row_count(DATASET), 3)

    def test_close_and_previous_manual_repair_are_protected(self):
        self.apply(live(100), close(), live(120, stamp="15:06"))
        self.assertEqual(self.apply(live(101, stamp="15:07")), NO_CHANGE)
        self.assertEqual(self.apply(close(4810, "15:08")), {"inserted": 0, "updated": 1})
        self.assertEqual(self.apply(close(4999, "15:07")), NO_CHANGE)
        repair = close(4900, "15:09", "tencent")
        self.store.commit_partition(self.profile, "repair", {}, [repair])
        self.assertEqual(self.apply(close(5000, "15:10"), live(100, stamp="15:10")), NO_CHANGE)
        self.assertEqual(self.apply(close(4910, "15:10", "tencent")), {"inserted": 0, "updated": 1})
        self.store.commit_partition(self.profile, "delayed", {}, [repair])
        row, = self.rows()
        self.assertEqual((row["source"], row["amount_1500"]), ("tencent", "4910"))

    def test_tushare_repairs_only_missing_or_partial_days_in_a_mixed_batch(self):
        self.apply(close(), close(4810, source="tencent") | {"ts_code": "159919.SZ"},
                   live(200, code="510310.SH"))
        batch = [close(5100, source=TUSHARE_SOURCE) | {"ts_code": code, "collected_at": "2026-12-18T10:00:00+08:00"}
                 for code in ("510300.SH", "159919.SZ", "510310.SH", "510050.SH")]
        self.store.commit_partition(self.profile, "minutes", {}, batch)
        self.assertEqual({r["ts_code"]: (r["source"], r["amount_1500"]) for r in self.rows()}, {
            "510300.SH": (LIVE_SOURCE, "4800"), "159919.SZ": ("tencent", "4810"),
            "510310.SH": (TUSHARE_SOURCE, "5100"), "510050.SH": (TUSHARE_SOURCE, "5100"),
        })
        self.assertEqual(self.apply(*batch), NO_CHANGE)

    def test_tushare_ignores_live_retries_and_accepts_revisions_or_manual_tencent_repair(self):
        self.apply(close(5000, "15:09", TUSHARE_SOURCE))
        self.assertEqual(self.apply(live(90, stamp="15:10"), close(5100, "15:11")), NO_CHANGE)
        self.assertEqual(self.apply(close(4999, "15:08", TUSHARE_SOURCE)), NO_CHANGE)
        self.assertEqual(self.apply(close(5000, "15:10", TUSHARE_SOURCE)), NO_CHANGE)
        self.assertEqual(self.apply(close(5200, "15:10", TUSHARE_SOURCE)), {"inserted": 0, "updated": 1})
        self.assertEqual(self.rows()[0]["amount_1500"], "5200")
        self.store.commit_partition(self.profile, "repair", {}, [close(5300, "15:12", "tencent")])
        row, = self.rows()
        self.assertEqual((row["source"], row["amount_1500"]), ("tencent", "5300"))

    def test_tushare_requires_a_complete_day_and_post_close_timestamp(self):
        valid = close(source=TUSHARE_SOURCE)
        for row in (live(125) | {"source": TUSHARE_SOURCE}, valid | {"amount_1500": None},
                    valid | {"progress": "[1]"}, valid | {"trade_date": "20261218"},
                    valid | {"trade_date": "20261213"}, valid | {"collected_at": "2026-12-17T07:04:59Z"}):
            with self.subTest(row=row), self.assertRaises(BusinessFieldError):
                self.apply(row)
        self.assertEqual(self.rows(), [])

    def test_invalid_observation_cannot_damage_a_valid_curve(self):
        self.apply(close())
        for invalid in (live(1, 0), live(2) | {"source": "tencent"}, live(1) | {"trade_date": "20261216"},
                        live(1, 2, stamp="09:35"), close(0), close(stamp="15:04"), close() | {"progress": "[1]"},
                        close() | {"collected_at": "2026-12-17T15:06:00"}):
            with self.subTest(invalid=invalid), self.assertRaises(BusinessFieldError):
                self.apply(live(300, code="159919.SZ"), invalid)
        self.assertEqual([r["amount_1500"] for r in self.rows()], ["4800"])

    def test_failure_after_update_rolls_back_whole_batch(self):
        original = live(100)
        self.apply(original)
        with patch.object(self.store, "_insert_rows", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.apply(close(), live(200, code="159919.SZ"))
        self.assertEqual([r["progress"] for r in self.rows()], [original["progress"]])
        self.assertEqual(self.store.row_count(DATASET), 1)

    def test_two_writers_converge_on_one_manual_close(self):
        second = Store(self.url)
        self.addCleanup(second.close)
        barrier = Barrier(2, timeout=5)

        def repair():
            barrier.wait()
            second.commit_partition(self.profile, "repair", {}, [close(source="tencent")])

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(repair)
            barrier.wait()
            self.apply(close(4900, "15:10"))
            future.result()
        self.assertEqual(self.store.row_count(DATASET), 1)
        self.assertEqual([r["source"] for r in self.rows()], ["tencent"])
