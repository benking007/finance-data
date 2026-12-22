"""Offline Eastmoney market adapter tests; all identities and payloads are synthetic."""

from datetime import date, datetime, time
from decimal import Decimal
import json
import unittest
from unittest.mock import Mock, patch

import httpx

from financedb import fund_market
from financedb.catalog import CATALOG_DIR
from financedb.ingest import SHANGHAI, IngestCancelled, IngestError, RequestError, plan_partitions
from financedb.official_sources import OfficialClient


PROFILES = {p["id"]: p for p in json.loads(
    (CATALOG_DIR / "fund_market_profiles.json").read_text(encoding="utf-8")
)["profiles"]}
WINDOW = {"ts_code": "000012.OF", "start_date": "2024-02-01", "end_date": "2024-02-29"}


def purchase(code="000012", limit="￥12,345.67"):
    return [code, "合成基金A", "类型", "1", "2024-01-31", "限制大额申购", "开放赎回", "", "5", limit, "", "", ""]


def purchase_index(*rows):
    return 'var reData = {record:"%d",pages:"1",curpage:"1",datas:%s};' % (len(rows), json.dumps(rows))


def income(day, **changes):
    return {"FSRQ": f"2024-02-{day:02d}", "DWJZ": "0.4123", "LJJZ": "1.532%", **changes}


def income_page(rows, **changes):
    return json.dumps({"Data": {"LSJZList": rows}, "TotalCount": len(rows), "ErrCode": 0, **changes})


def split_page(*events):
    rows = "".join("<tr>" + "".join(f"<td>{value}</td>" for value in row) + "</tr>" for row in events)
    return ("<title>合成基金A(000012)分红拆分</title>"
            "<table><tr><th>分红</th></tr><tr><td>现金</td></tr></table>"
            "<table><tr><th>年份</th><th>拆分折算日</th><th>拆分类型</th><th>拆分折算比例</th></tr>"
            + rows + "</table>")


class FundMarketTests(unittest.TestCase):
    def read(self, name, *documents, params=None, cancelled=None):
        self.requests = []

        def handle(request):
            response = documents[len(self.requests)]
            self.requests.append(request)
            self.assertEqual(request.method, "GET")
            return response if isinstance(response, httpx.Response) else httpx.Response(200, text=response)

        profile = PROFILES[name]
        if params is None:
            params = WINDOW if profile["mode"] == "history" else {}
        with OfficialClient(transport=httpx.MockTransport(handle), min_interval=0) as client:
            return fund_market.query(client, profile, params, cancelled)

    def test_profiles_and_planning(self):
        self.assertEqual(set(PROFILES), {"fund_purchase_status", "fund_classification", "fund_money_income", "fund_split"})
        for name, profile in PROFILES.items():
            self.assertEqual((profile["api_name"], profile["provider"], profile["category"]),
                             (name, "official", "公募基金（第三方）"))
            self.assertEqual(set(profile["fields"]), set(profile["field_info"]))
            self.assertTrue(set(profile["key"]) <= set(profile["fields"]))
            self.assertEqual(profile["request"]["code_source"], "fund_basic")
            universe = Mock(return_value=["000012.OF", "000012", "123456.HK"])
            parts = list(plan_partitions(None, profile, mode="history", today=date(2024, 3, 1),
                                         start=date(2024, 2, 1), universe=universe))
            if profile["mode"] == "snapshot":
                self.assertEqual([p.params for p in parts], [{}])
                self.assertEqual(profile["key"], ["ts_code", "observed_at"])
                self.assertIn("fund_code", profile["fields"])
            else:
                self.assertEqual([p.params for p in parts], [WINDOW])
                if name == "fund_money_income":
                    universe.assert_called_once_with("fund_basic", None, filters={"fund_type": ["货币型", "货币市场型"]})
                else:
                    universe.assert_called_once_with("fund_basic")

    def test_history_windows_and_next_day_incremental(self):
        for name, days in (("fund_money_income", 10), ("fund_split", 31)):
            profile = PROFILES[name]
            parts = list(plan_partitions(None, profile, mode="incremental", today=date(2024, 3, 1),
                                         current_time=time(8, 30), codes=["000012.SH"]))
            self.assertEqual(len(parts), 1)
            self.assertEqual(parts[0].params["end_date"], "2024-02-29")
            self.assertEqual((parts[0].end - parts[0].start).days + 1, days)
            with self.assertRaises(IngestError):
                list(plan_partitions(None, profile, mode="history", today=date(2024, 3, 1), codes=["000012"]))
        parts = list(plan_partitions(None, PROFILES["fund_money_income"], mode="history", today=date(2025, 1, 2),
                                     start=date(2024, 1, 1), codes=["000012.OF"]))
        self.assertEqual([part.params["end_date"] for part in parts], ["2024-12-31", "2025-01-01"])

    def test_purchase_single_full_source_batch(self):
        stamp = datetime(2024, 3, 1, 0, 1, tzinfo=SHANGHAI)
        with patch.object(fund_market, "datetime") as clock:
            clock.now.return_value = stamp
            rows = self.read("fund_purchase_status", purchase_index(
                purchase(), purchase("000013", "--"), purchase("000014", 0)))
            clock.now.assert_called_once_with(SHANGHAI)
        request, = self.requests
        self.assertEqual((request.url.host, request.url.path), ("fund.eastmoney.com", "/Data/Fund_JJJZ_Data.aspx"))
        self.assertEqual(dict(request.url.params), {"t": "8", "page": "1,50000", "js": "reData", "sort": "fcode,asc"})
        self.assertEqual({row["observed_at"] for row in rows}, {"2024-03-01T00:01:00.000000+08:00"})
        self.assertEqual([row["subscribe_limit"] for row in rows], [Decimal("12345.67"), None, 0])
        self.assertEqual(rows[0], {"fund_code": "000012", "name": "合成基金A", "subscribe_status": "限制大额申购",
                                   "redeem_status": "开放赎回", "subscribe_limit": Decimal("12345.67"),
                                   "observed_at": rows[0]["observed_at"]})

    def test_unknown_status_is_nullable_but_not_an_unusable_column(self):
        other = purchase("000013", "--")
        other[5:7] = ["", None]
        observed = self.read("fund_purchase_status", purchase_index(purchase(), other))
        for field in ("subscribe_status", "redeem_status", "subscribe_limit"):
            self.assertIsNone(observed[1][field])
        with self.assertRaisesRegex(IngestError, "整列缺失"):
            self.read("fund_purchase_status", purchase_index(other))
        other[5] = 0
        with self.assertRaises(IngestError):
            self.read("fund_purchase_status", purchase_index(purchase(), other))

    @patch("financedb.official_sources._wait")
    def test_fund_514_has_one_bounded_retry_then_stops_the_table(self, wait):
        key = "fund_purchase_status"
        rows = self.read(key, httpx.Response(514), purchase_index(purchase()))
        self.assertEqual(len(rows), 1)
        self.assertEqual(wait.call_count, 1)
        with self.assertRaises(RequestError) as caught:
            self.read(key, httpx.Response(514), httpx.Response(514))
        self.assertTrue(caught.exception.stop_dataset)
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(wait.call_count, 2)

    @patch("financedb.official_sources._fund_next_request", 0.0)
    @patch("financedb.official_sources.time.monotonic", return_value=12.0)
    @patch("financedb.official_sources._wait")
    def test_fund_clients_share_pacing_without_delaying_other_sources(self, wait, _clock):
        with OfficialClient(min_interval=.125) as a, OfficialClient(min_interval=.125) as b:
            a._pace(None, fund=True)
            b._pace(None, fund=True)
            b._pace(None)
        wait.assert_called_once_with(.125, None)

    def test_purchase_rejects_partial_ambiguous_and_nonliteral_batches(self):
        good = purchase_index(purchase())
        for bad in (good.replace('pages:"1"', 'pages:"2"'), good.replace('curpage:"1"', 'curpage:"2"'),
                    good.replace('record:"1"', 'record:"2"'), good.replace("record:", "record:1,record:"),
                    good + "foo();", good.replace("datas:", "datas:foo(),x:"), purchase_index(),
                    purchase_index(purchase(), purchase()), purchase_index(purchase()[:-1]),
                    purchase_index(purchase("12345")), purchase_index(purchase(123456)),
                    purchase_index(purchase()[:5] + [" "] + purchase()[6:]),
                    *(purchase_index(purchase(limit=value)) for value in ("23%", "-5", "1,23", "NaN", True))):
            with self.subTest(document=bad), self.assertRaises(IngestError):
                self.read("fund_purchase_status", bad)

    def test_classification_preserves_source_only(self):
        entry = ["000012", "HC", "合成FOF基金", "债券型-中短债", "hecheng"]
        document = "var r = " + json.dumps([entry, ["000013", "", "合成FOF", "--", ""]]) + ";"
        rows = self.read("fund_classification", document)
        request, = self.requests
        self.assertEqual(str(request.url), "https://fund.eastmoney.com/js/fundcode_search.js")
        self.assertEqual([row["fund_type"] for row in rows], ["债券型-中短债", None])
        self.assertEqual(rows[0]["name"], entry[2])
        self.assertNotIn("ts_code", rows[0])
        for bad in ("var r=[];", document[:-3], document + "var r=[];", "var r=" + json.dumps([entry, entry]),
                    "var r=" + json.dumps([entry[:-1]]), 'var r=[["000012","","合成FOF",null,""]];'):
            with self.subTest(document=bad), self.assertRaises(IngestError):
                self.read("fund_classification", bad)

    def test_money_income_paginates_and_preserves_units_and_calendar_days(self):
        first = [income(day) for day in range(29, 9, -1)]
        second = [income(4, DWJZ="-0.01", LJJZ="1.20"), income(1, DWJZ="0", LJJZ="--")]
        rows = self.read("fund_money_income", income_page(first, TotalCount=22, PageIndex=1),
                         income_page(second, TotalCount="22", PageIndex=2))
        self.assertEqual(len(rows), 22)
        self.assertEqual(len(self.requests), 2)
        for index, request in enumerate(self.requests, 1):
            self.assertEqual((request.url.host, request.url.path), ("api.fund.eastmoney.com", "/f10/lsjz"))
            self.assertEqual(request.headers["Referer"], "https://fundf10.eastmoney.com/jjjz_000012.html")
            self.assertEqual(dict(request.url.params), {"fundCode": "000012", "startDate": "2024-02-01",
                                                       "endDate": "2024-02-29", "pageSize": "20", "pageIndex": str(index)})
        self.assertEqual(rows[0], {"ts_code": "000012.OF", "income_date": "2024-02-29",
                                   "income_per_10k": Decimal("0.4123"), "yield_7d_pct": Decimal("1.532")})
        self.assertEqual((rows[-2]["income_per_10k"], rows[-2]["yield_7d_pct"]), (Decimal("-0.01"), Decimal("1.2")))
        self.assertEqual((rows[-1]["income_per_10k"], rows[-1]["yield_7d_pct"]), (0, None))
        self.assertEqual(self.read("fund_money_income", income_page([])), [])

    def test_money_income_rejects_error_pages_invalid_data_and_code_mismatch(self):
        for bad in ("{}", income_page([], ErrCode=1), income_page([], TotalCount=True),
                    '{"Data":{"LSJZList":[]},"TotalCount":0}', income_page([income(1, FSRQ="2024-W05-4")]),
                    income_page([], PageIndex=2), income_page([], FundCode="000013"),
                    income_page([income(1)], TotalCount=2), income_page([income(1, FCODE="000011")]),
                    income_page([income(1, FSRQ="2024-01-31")]), income_page([income(30)]),
                    income_page([{"FSRQ": "2024-02-01", "DWJZ": 1}]), income_page([income(1, LJJZ="NaN")]),
                    income_page([income(1, DWJZ=True)]), income_page([income(1, DWJZ="", LJJZ=None)])):
            with self.subTest(document=bad), self.assertRaises(IngestError):
                self.read("fund_money_income", bad)

    def test_money_income_never_returns_incomplete_pages(self):
        page = income_page([income(day) for day in range(1, 21)], TotalCount=21)
        for second in (income_page([income(20)], TotalCount=21), income_page([], TotalCount=21),
                       income_page([income(22)], TotalCount=22), income_page([income(21)], TotalCount=21, PageIndex=1)):
            with self.subTest(page=second), self.assertRaises(IngestError):
                self.read("fund_money_income", page, second)
        with self.assertRaises(IngestCancelled):
            self.read("fund_money_income", page, cancelled=lambda: bool(self.requests))
        self.assertEqual(len(self.requests), 1)

    def test_split_checks_title_ratio_and_window(self):
        events = [["2024", "2024-01-31", "拆分", "1:2"], ["2024", "2024-02-01", "折算", "1：0.5000"],
                  ["2024", "2024-03-01", "拆分", "1:3"]]
        rows = self.read("fund_split", split_page(*events), params={**WINDOW, "ts_code": "000012.SZ"})
        self.assertEqual(str(self.requests[0].url), "https://fundf10.eastmoney.com/fhsp_000012.html")
        self.assertEqual(rows, [{"ts_code": "000012.SZ", "ex_date": "2024-02-01", "split_type": "折算",
                                 "ratio_text": "1：0.5000", "split_ratio": Decimal("0.5")}])
        self.assertEqual(self.read("fund_split", split_page(["暂无拆分信息!"])), [])
        self.assertEqual(self.read("fund_split", split_page(events[0])), [])

    def test_split_only_explicit_complete_tables(self):
        event = ["2024", "2024-02-29", "折算", "1:2"]
        valid = split_page(event)
        for bad in (split_page(), valid[:-8], valid.replace("000012", "000013"), valid.replace("拆分类型", "备注"),
                    valid + valid[valid.rfind("<table>"):], split_page(["暂无分红信息!"]), split_page(event, event),
                    split_page(event[:-1]), split_page(event, ["暂无拆分信息!"]),
                    *(valid.replace("1:2", ratio) for ratio in ("1:0", "1:-2", "2:1", "2倍", "1:NaN"))):
            with self.subTest(document=bad), self.assertRaises(IngestError):
                self.read("fund_split", bad)

    def test_fixed_sources_cancel_and_reject_unknown_or_short_codes(self):
        for name in ("fund_money_income", "fund_split"):
            for code in (None, "000012", "000012.HK", "000012.of", "000012.OF/other"):
                with self.subTest(name=name, code=code), self.assertRaises(IngestError):
                    self.read(name, params={**WINDOW, "ts_code": code})
                self.assertEqual(self.requests, [])
            with self.assertRaises(IngestCancelled):
                self.read(name, cancelled=lambda: True)
            with self.assertRaises(RequestError):
                self.read(name, httpx.Response(302, headers={"Location": "https://example.invalid/"}))
            self.assertEqual(len(self.requests), 1)
        with self.assertRaises(IngestError):
            fund_market.query(None, {"id": "other"}, {}, None)
