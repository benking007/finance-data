"""Storage guards for third-party fund snapshots, using isolated SQLite databases."""

import unittest
from unittest.mock import patch

from financedb.business_tables import BusinessFieldError
from financedb.catalog import load_profiles
from financedb.storage import Store


ASSETS = "fund_asset_allocation"
INDUSTRY = "fund_industry_allocation"
BULK = ("fund_purchase_status", "fund_classification")
A, B, C, D = "000001.OF", "000002.SZ", "000003.SH", "000004.OF"
ROLES = {code[:6]: (code, None) for code in (A, B, C, D)}


class FundSnapshotIntegrityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profiles = load_profiles()

    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()

    def test_asset_period_per_fund_rejects_regression_but_accepts_corrections(self):
        def save(code, period, value, checkpoint):
            row = dict(ts_code=code, end_date=period, net_assets=value)
            self.store.commit_partition(self.profiles[ASSETS], checkpoint, {"ts_code": code}, [row])

        save(A, "2024-12-31", 10, "first")
        save(B, "2024-06-30", 20, "different-fund")
        save(A, "2024-12-31", 30, "correction")
        for period in ("2024-09-30", None, "2025-02-29"):
            with self.subTest(period=period), self.assertRaisesRegex(BusinessFieldError, "报告期"):
                save(A, period, 40, "rejected")
            self.assertFalse(self.store.partition_done(ASSETS, "rejected"))
        self.assertEqual({r["ts_code"]: r["net_assets"] for r in self.store.scan_rows(
            ASSETS, ("ts_code", "net_assets"))}, {A: "30", B: "20"})

    def test_industry_newer_fetch_does_not_replace_newer_report_or_advance_watermark(self):
        def save(day, *periods):
            rows = [dict(ts_code=A, con_code=str(i), end_date=p) for i, p in enumerate(periods)]
            self.store.commit_partition(self.profiles[INDUSTRY], str(day), {"ts_code": A}, rows,
                                        status="complete" if rows else "empty",
                                        current_membership_observed_at=f"2025-01-{day:02}T12:00:00Z")

        save(1, "2024-12-31", "2024-12-31")
        for day, periods in enumerate([["2024-09-30"], ["2025-01-01", "2024-12-31"], []], 2):
            with self.subTest(day=day), self.assertRaisesRegex(BusinessFieldError, "报告期"):
                save(day, *periods)
            self.assertFalse(self.store.partition_done(INDUSTRY, str(day)))
            self.assertEqual(self.store.row_count(INDUSTRY), 2)
            self.assertEqual(self.store.current_membership_observations(INDUSTRY, [A]),
                             {A: "2025-01-01T12:00:00Z"})
        save(5, "2024-12-31")
        self.assertEqual(self.store.row_count(INDUSTRY), 1)
        self.assertEqual(self.store.current_membership_observations(INDUSTRY, [A]),
                         {A: "2025-01-05T12:00:00Z"})

    def batch(self, key, day, codes, roles=ROLES):
        profile = self.profiles[key] | {"_fund_roles": roles}
        rows = [dict(ts_code=code, fund_code=code[:6], observed_at=f"2025-01-{day:02}T09:00:00.000000+08:00",
                     name=f"基金{code}") for code in codes]
        self.store.commit_partition(profile, str(day), {}, rows)

    def test_bulk_shrink_requires_independent_recheck_without_false_receipt(self):
        for key in BULK:
            with self.subTest(key=key):
                self.batch(key, 1, [A, B])
                for _ in range(2):
                    with self.assertRaisesRegex(BusinessFieldError, "复核"):
                        self.batch(key, 2, [B])
                    self.assertEqual(self.store.instrument_codes(key), [A, B])
                    self.assertEqual(self.store.row_count(key), 2)
                    self.assertFalse(self.store.partition_done(key, "2"))
                self.batch(key, 3, [B])
                self.assertEqual(self.store.instrument_codes(key), [B])
                self.assertTrue(self.store.partition_done(key, "3"))

    def test_changed_gaps_and_recoveries_invalidate_prior_observation(self):
        key = BULK[0]
        self.batch(key, 1, [A, B, C])
        for day, codes in [(2, [A, B]), (3, [B, C]), (4, [A, B])]:
            with self.assertRaisesRegex(BusinessFieldError, "复核"):
                self.batch(key, day, codes)
        self.batch(key, 5, [A, B, C])
        with self.assertRaisesRegex(BusinessFieldError, "复核"):
            self.batch(key, 6, [A, B])
        self.assertEqual(self.store.instrument_codes(key), [A, B, C])

    def test_identity_loss_cannot_be_confirmed_by_retry_or_offset_by_new_codes(self):
        key = BULK[1]
        self.batch(key, 1, [A, B])
        with self.assertRaisesRegex(BusinessFieldError, "复核"):
            self.batch(key, 2, [A, C])
        for day, roles in enumerate([{}, {B[:6]: None}, {B[:6]: ("000002.OF", None)}], 3):
            with self.assertRaisesRegex(BusinessFieldError, "000002.SZ.*身份"):
                self.batch(key, day, [A, C], roles)
        with self.assertRaisesRegex(BusinessFieldError, "复核"):
            self.batch(key, 6, [A, C])
        self.assertEqual(self.store.instrument_codes(key), [A, B])
        self.batch(key, 7, [A, C])
        self.assertEqual(self.store.instrument_codes(key), [A, C])

    def test_majority_disappearing_stays_blocked_even_on_recheck(self):
        key = BULK[0]
        self.batch(key, 1, [A, B, C])
        for day in (2, 3):
            with self.assertRaisesRegex(BusinessFieldError, "超过半数"):
                self.batch(key, day, [A, D])
            self.assertFalse(self.store.partition_done(key, str(day)))
        self.assertEqual(self.store.instrument_codes(key), [A, B, C])

    def test_confirmation_is_atomic_with_replacement_and_receipt(self):
        key = BULK[0]
        self.batch(key, 1, [A, B])
        with self.assertRaisesRegex(BusinessFieldError, "复核"):
            self.batch(key, 2, [A])
        with patch.object(self.store, "_save_partition", side_effect=RuntimeError("write failed")):
            with self.assertRaisesRegex(RuntimeError, "write failed"):
                self.batch(key, 3, [A])
        self.assertFalse(self.store.partition_done(key, "3"))
        self.assertEqual(self.store.instrument_codes(key), [A, B])
        self.batch(key, 4, [A])
        self.assertEqual(self.store.instrument_codes(key), [A])

    def test_reverse_exposure_can_still_publish_an_em_only_sample(self):
        key = "fund_exposure_reverse"
        for day, codes in [(1, [A, B, C]), (2, [C])]:
            rows = [dict(ts_code=code, taxonomy="EM", class_code="01", status="matched",
                         observed_date=f"2025-01-{day:02}") for code in codes]
            self.store.commit_partition(self.profiles[key], str(day), {}, rows)
        self.assertEqual([r["ts_code"] for r in self.store.scan_rows(key, ("ts_code",))], [C])
