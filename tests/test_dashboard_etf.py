"""ETF snapshots, entirely synthetic. No business DB or upstream credentials."""
import json
import unittest

from financedb.dashboard_etf import etf_flow


FRI, MON, TUE, WED = "2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16"
SESSIONS = [FRI, MON, TUE, WED]
SH, SZ = "510330.SH", "159001.SZ"


def share(day, code, shares, nav=2, **fields):
    return day, dict(ts_code=code, exchange="SSE" if code.endswith(".SH") else "SZSE",
                     total_share=shares, etf_name="测试 ETF", nav=nav, close=900, **fields)


def pair(day, shares=1000):
    return [share(day, SH, shares), share(day, SZ, 2000)]


class TestETFFlow(unittest.TestCase):
    def test_adjacent_sessions_amount_at_nav_not_turnover_or_market_price(self):
        days = pair(FRI) + [share(MON, SH, "1100.05", "1.9"), share(MON, SZ, 1800, 2.125)]
        view = etf_flow(days, SESSIONS)
        self.assertEqual((view["previous"], view["asOf"], view["checked"]), (FRI, MON, 0))
        self.assertEqual(view["totals"], {"in": 190.095, "out": -425, "net": -234.905})
        self.assertEqual(view["items"][1]["change"], 100.05)
        self.assertEqual(view["items"][0]["amount"], -425)

    def test_unchanged_shares_are_zero_even_when_nav_moves(self):
        view = etf_flow(pair(MON) + [share(TUE, SH, 1000, 2.25), share(TUE, SZ, 2000)], SESSIONS)
        self.assertEqual(view["valued"], 2)
        self.assertEqual(view["totals"], {"in": 0, "out": 0, "net": 0})

    def test_one_exchange_pending_preserves_previous_comparable_pair(self):
        data = pair(MON) + pair(TUE, 1100) + [share(WED, SZ, 1)]
        view = etf_flow(data, SESSIONS)
        self.assertEqual((view["asOf"], view["previous"], view["latest"]), (TUE, MON, WED))
        self.assertEqual(view["totals"]["net"], 200)
        self.assertIsNone(etf_flow(pair(MON) + [share(TUE, SH, 1)], SESSIONS)["asOf"])

    def test_unconfirmed_missing_weekday_vs_known_holiday(self):
        data = pair(MON) + pair(WED)
        self.assertIsNone(etf_flow(data, [MON, WED])["asOf"])
        self.assertEqual(etf_flow(data, [MON, WED], calendar={TUE: False})["asOf"], WED)
        self.assertEqual(etf_flow(pair(FRI) + pair(MON), SESSIONS)["behindIndex"], 2)

    def test_does_not_join_across_missing_day_or_closed_day(self):
        self.assertIsNone(etf_flow(pair(FRI) + pair(TUE), SESSIONS)["asOf"])
        calendar = {d: True for d in SESSIONS}
        self.assertIsNone(etf_flow(pair(MON) + pair(WED), [MON, WED], calendar=calendar)["asOf"])
        self.assertIsNone(etf_flow(pair(MON) + pair(TUE), [MON, TUE], calendar={TUE: False})["asOf"])
        self.assertEqual(etf_flow(pair(FRI) + pair(MON), [], calendar=calendar)["asOf"], MON)
        self.assertIsNone(etf_flow(pair(MON) + pair(TUE) + pair(WED), [MON, WED])["asOf"])

    def test_no_missing_nav_or_invalid_numbers_as_zero_and_no_nonfinite_json(self):
        view = etf_flow(pair(MON) + [share(TUE, SZ, 2100, None), share(TUE, SH, 1200, "NaN")], SESSIONS)
        self.assertEqual(view["valued"], 0)
        self.assertIsNone(view["totals"])
        self.assertTrue(all(item["issue"] == "nav" and item["amount"] is None for item in view["items"]))
        self.assertEqual(view["items"][0]["change"], 100)
        json.dumps(view, allow_nan=False)
        for value in [0, -1, "nan", False, "inf", ""]:
            self.assertIsNone(etf_flow(pair(MON, value) + pair(TUE), SESSIONS)["asOf"])

    def test_share_split_and_factor_change_do_not_create_fake_inflows(self):
        rows = pair(MON) + [share(TUE, SZ, 4000, 1), share(TUE, SH, 1150, 2)]
        factors = [(MON, dict(ts_code=SH, adj_factor="1.1")), (TUE, dict(ts_code=SH, adj_factor=1.2))]
        view = etf_flow(rows, SESSIONS, factor_rows=factors)
        self.assertEqual(view["checked"], 1)
        self.assertEqual([item["issue"] for item in view["items"]], ["jump", "factor"])
        self.assertEqual([item["change"] for item in view["items"]], [2000, 150])
        self.assertEqual(view["valued"], 0)
        self.assertIsNone(view["totals"])

    def test_nav_jumps_at_the_inclusive_threshold_are_reviewed(self):
        rows = pair(MON) + [share(TUE, SZ, 2200, 1.6), share(TUE, SH, 1200, 2.4)]
        self.assertEqual([item["issue"] for item in etf_flow(rows, SESSIONS)["items"]], ["jump", "jump"])

    def test_per_market_coverage_threshold_excludes_new_issues_and_unmatched_codes(self):
        def batch(day, count):
            return [share(day, f"{n:06d}.SH", n + 1000) for n in range(count)] + [share(day, SZ, 5000)]
        rows = batch(FRI, 19) + batch(MON, 20) + batch(TUE, 17)
        view = etf_flow(rows, SESSIONS)
        self.assertEqual((view["previous"], view["asOf"], view["matched"], view["unmatched"]),
                         (FRI, MON, 20, 1))
        self.assertEqual(view["totals"]["net"], 0)
        self.assertNotIn("000019.SH", {item["code"] for item in view["items"]})
        rows = batch(MON, 20) + batch(TUE, 20)[:-1] + [share(TUE, SZ, 5000, None)]
        view = etf_flow(rows, SESSIONS)
        self.assertEqual((view["matched"], view["valued"]), (21, 20))
        self.assertIsNone(view["totals"])  # all Shenzhen NAVs are missing

    def test_permission_and_calendar_missing(self):
        self.assertEqual(etf_flow([], SESSIONS, reason="未授权"), {"asOf": None, "reason": "未授权"})
        self.assertFalse(etf_flow(pair(FRI) + pair(MON), [])["asOf"])
        self.assertIsNone(etf_flow(pair(FRI) + pair(MON), [FRI])["asOf"])
        mismatched = pair(MON)
        mismatched[1][1]["exchange"] = "SSE"
        self.assertFalse(etf_flow(pair(FRI) + mismatched, SESSIONS)["asOf"])
