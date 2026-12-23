"""IMF monthly quantity filters, duplicate handling and like-for-like gold comparisons."""

from datetime import date
import unittest

import httpx

from financedb.catalog import load_profiles
from financedb.dashboard_gold_reserves import build
from financedb.ingest import IngestCancelled, RequestError
from financedb.official_gold_reserves import REPORTERS
from financedb.official_sources import OfficialClient


_HEADER = "\ufeffCOUNTRY,INDICATOR,SECTOR,UNIT,FREQUENCY,TIME_PERIOD,OBS_VALUE,SCALE\n"
_IRFCL = "CHN,IRFCLDT1_IRFCL56V_FTO,S1XS1311,,M,2026-M10,78300000,6\n"
_IL = "CHN,RGV_REVS,,FTO,M,2026-M10,78000000,6\n"


class OfficialGoldTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = load_profiles()["imf_gold_reserves"]

    def query(self, irfcl=_HEADER + _IRFCL, il=_HEADER + _IL, start="2026-10-01", cancelled=None):
        self.requests = []

        def respond(request):
            self.requests.append(request)
            content = irfcl if "/IRFCL/" in request.url.path else il
            if isinstance(content, int):
                return httpx.Response(content)
            return httpx.Response(200, content=content.encode())

        with OfficialClient(transport=httpx.MockTransport(respond), min_interval=0) as client:
            return client.query(self.profile, {"start_date": start, "end_date": "2026-11-27"}, cancelled=cancelled)

    def test_consolidated_fine_ounces_then_physical_fallback_never_sector_sum(self):
        irfcl = _HEADER + _IRFCL * 2 + _IRFCL.replace("S1XS1311", "S1X") + _IRFCL.replace("S1XS1311", "S1311")
        irfcl += _IRFCL.replace("M10", "M09") + _IRFCL.replace("M10", "M12")
        irfcl += _IRFCL.replace("CHN", "BRA").replace("78300000", "5500000000")
        irfcl += _IRFCL.replace("CHN", "KAZ").replace("78300000", "0")
        il = _HEADER + _IL + "BRA,RGV_REVS,,FTO,M,2026-M10,5500000,6\n"
        il += "TWN,RGV_REVS,,FTO,M,2026-M11,13000000,6\n"
        il += "".join(_IL.replace("CHN", code) for code in ("GX010", "IMF", "BIS", "G163"))
        with self.assertLogs("financedb.official_gold_reserves", "WARNING") as logged:
            rows = self.query(irfcl, il)
        self.assertIn("BRA", logged.output[0])
        self.assertEqual(len(self.requests), 2)
        for req in self.requests:
            self.assertEqual(req.url.host, "api.imf.org")
            self.assertEqual(req.url.params["c[TIME_PERIOD]"], "ge:2026-M10+le:2026-M11")
            self.assertIn("sdmx.data+csv", req.headers["Accept"])
        self.assertTrue(self.requests[0].url.path.endswith("/*.IRFCLDT1_IRFCL56V_FTO.*.M"))
        self.assertTrue(self.requests[1].url.path.endswith("/*.RGV_REVS.FTO.M"))
        self.assertEqual([(r["country_code"], r["month"], r["source"], r["sector"]) for r in rows], [
            ("BRA", "202610", "IL", ""), ("CHN", "202610", "IRFCL", "S1XS1311"), ("TWN", "202611", "IL", ""),
        ])
        self.assertEqual(rows[0]["tonnes"], 171.069122)
        self.assertEqual(rows[1]["tonnes"], 2435.402233)
        self.assertEqual(rows[1]["country_name"], "中国")
        self.assertTrue(date.fromisoformat(rows[1]["retrieved_on"]))
        self.assertEqual(set(rows[1]), set(self.profile["fields"]))

    def test_empty_series_does_not_block_other_observations_or_physical_fallback(self):
        blank = "FIN,IRFCLDT1_IRFCL56V_FTO,S1XS1311,,M,,,6\n"
        il = _HEADER + _IL.replace("CHN", "FIN") + "BRA,RGV_REVS,,FTO,M,,,6\n"
        rows = self.query(_HEADER + blank + _IRFCL, il)
        self.assertEqual([(r["country_code"], r["month"], r["source"]) for r in rows],
                         [("CHN", "202610", "IRFCL"), ("FIN", "202610", "IL")])
        with self.assertRaisesRegex(RequestError, "未返回有效的月度实物量"):
            self.query(_HEADER + blank)

    def test_missing_period_with_a_value_and_malformed_empty_rows_still_fail(self):
        for tail, message in ((",0,6", "报告月格式错误"), (",123,6", "报告月格式错误"),
                              ("2026-M13,,6", "报告月格式错误"), (",", "CSV 行不完整")):
            with self.subTest(tail=tail), self.assertRaisesRegex(RequestError, message) as raised:
                self.query(_HEADER + _IRFCL + f"FIN,IRFCLDT1_IRFCL56V_FTO,S1XS1311,,M,{tail}\n")
            self.assertTrue(raised.exception.stop_dataset)

    def test_broken_or_partial_bulk_reply_must_not_replace_valid_observations(self):
        for bad in (404, 206, "<html>retry</html>", _HEADER, _HEADER + _IL.replace("FTO", "USD"),
                    _HEADER + _IL.replace("RGV_REVS", "RGOLDMV_REVS"), _HEADER + _IL.replace("78000000", "bad"),
                    _HEADER + _IL.replace("M10", "M13"), _HEADER + _IL + _IL.replace("78000000", "78001000")):
            with self.subTest(bad=bad), self.assertRaises(RequestError) as raised:
                self.query(il=bad)
            self.assertTrue(raised.exception.stop_dataset)
        with self.assertRaisesRegex(RequestError, "主体过少"):
            self.query(start="2025-11-27")
        with self.assertRaises(IngestCancelled):
            self.query(cancelled=lambda: bool(self.requests))
        self.assertEqual(len(self.requests), 1)


def observation(code, month, tonnes, source="IRFCL"):
    return {"country_code": code, "month": month, "tonnes": tonnes, "source": source,
            "sector": "S1XS1311" if source == "IRFCL" else ""}


def history():
    codes = ["USA", "DEU", "ITA", "FRA", "CHN", "RUS", "CHE", "IND", "JPN", "TUR", "NLD", "EZB", "POL"]
    codes += [code for code in REPORTERS if code not in codes][:52]
    return [
        observation(code, month, 1000 - i * 10 + (j if code == "CHN" else 0))
        for i, code in enumerate(codes) for j, month in enumerate(("202608", "202609", "202610"))
    ]


class GoldDashboardTest(unittest.TestCase):
    def test_net_uses_all_comparable_rows_of_one_month_and_bars_keep_report_dates(self):
        rows = history()
        rows[-1]["tonnes"] = "362.500001"  # Outside top 15.
        rows.append(observation("USA", "2026-11", 999))
        rows.append(observation("POL", "202611", 885, "IL"))
        rows.append(observation("TUR", "202612", 892))
        rows.extend([rows[0], observation("G163", "202610", 8000), observation("GBR", "202611", 999999)])
        result = build(list(reversed(rows)))
        self.assertEqual(result["latest_month"], "2026-10")
        self.assertEqual((result["reporting_count"], result["reported_count"]), (65, 65))
        self.assertEqual(result["reported_net"], 3.500001)
        self.assertEqual(len(result["bars"]), 15)
        bars = {r["code"]: r for r in result["bars"]}
        self.assertEqual(bars["USA"]["month"], "2026-11")
        self.assertEqual(bars["USA"]["diff"], -1)
        self.assertEqual(bars["CHN"]["month"], "2026-10")
        self.assertEqual(bars["CHN"]["streak"], 2)
        self.assertEqual(result["hist"]["CHN"], [["2026-08", 960], ["2026-09", 961], ["2026-10", 962]])
        self.assertIsNone(bars["TUR"]["diff"])
        self.assertIsNone(bars["POL"]["diff"])
        self.assertEqual(result["breaks"]["POL"], ["2026-11"])
        self.assertNotIn("G163", bars)

    def test_coverage_and_consistency_guards(self):
        rows = history()
        self.assertFalse(build([]))
        self.assertFalse(build(rows[:45]))
        self.assertFalse(build(rows + [observation("CHN", "202610", 1200)]))
        self.assertFalse(build(rows + [observation("USA", "202704", 910)]))
        self.assertFalse(build([r for r in rows if r["country_code"] != "JPN"]))
        self.assertFalse(build([r for r in rows if r["month"] != "202609"]))
        for row in rows:
            if row["country_code"] == "CHN" and row["month"] == "202610":
                row.update(source="IL", sector="")
        result = build(rows)
        self.assertEqual((result["reported_count"], result["reported_net"]), (64, 0))
        self.assertEqual(result["bars"][4]["streak"], 0)

    def test_coverage_is_independent_of_top_fifteen_membership(self):
        rows = history()
        for row in rows:
            if row["country_code"] == "CHN":
                row["tonnes"] = 1
        result = build(rows)
        self.assertEqual(len(result["bars"]), 15)
        self.assertNotIn("CHN", result["hist"])
