"""All upstream payloads, including the Chinese PDF, are generated in memory."""

from datetime import date, datetime
from hashlib import sha256
from io import BytesIO
import json
import unittest
from unittest.mock import Mock, patch

import httpx
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import MetaData

from financedb import fund_people
from financedb.business_tables import _define_table, project_fields
from financedb.catalog import CATALOG_DIR
from financedb.ingest import SHANGHAI, IngestCancelled, IngestError, _validated_rows, plan_partitions
from financedb.official_sources import OfficialClient


PROFILES = {p["id"]: p for p in json.loads(
    (CATALOG_DIR / "fund_people_profiles.json").read_text(encoding="utf-8"))["profiles"]}
TODAY = date(2024, 4, 1)
TITLE = "<title>合成基金(009999)</title>"
TENURES = TITLE + """
<table><tr><th>起始期</th><th>截止期</th><th>基金经理</th><th>任职期间</th><th>任职回报(%)</th></tr>
<tr><td>2023-12-29</td><td>至今</td><td><a>甲</a>、<a>乙</a></td><td>94天</td><td>-2.35%</td></tr>
<tr><td>2023-01-01</td><td>2023-12-28</td><td>甲</td><td>362天</td><td>---</td></tr></table>"""
TIERS = TITLE + """
<h4>认购费率</h4><table><tr><th>金额</th><th>费率</th></tr>
<tr><td>大于等于100万元</td><td>每笔100元</td></tr></table>
<h4>申购费率（前端）</h4><table><tr><th>金额</th><th>持有时间</th><th>原费率</th><th>优惠费率</th></tr>
<tr><td>大于等于50万元，小于100万元</td><td>小于等于7日</td><td>1.5%</td><td>0.15%</td></tr></table>
<h4>赎回费率</h4><table><tr><th>期限</th><th>费率</th></tr>
<tr><td>按约定</td><td>不收取赎回费</td></tr></table>"""
PROFILE = TITLE + "<table><tr><th>基金全称</th><td>合成示例证券投资基金</td></tr></table>"
ANN = {"ID": "AN" + "1" * 18, "FUNDCODE": "009999", "TITLE": "关于降低部分基金管理费率和托管费率的公告",
       "PUBLISHDATE": "2024-03-01 00:00:00"}
PDF_LINES = [
    "自2024年3月2日起调整下列基金年费率",
    "序号 基金名称 调整前 调整后", "管理费率 托管费率 管理费率 托管费率",
    "1 合成示例证券投资基金甲 1.0% 0.5% 0.8% 0.4%",
    "2 合成示例证券投资基金 1.50% 0.3% 1.2% 0.25%",
]


def pdf_bytes():
    writer = PdfWriter()
    page = writer.add_blank_page(800, 1000)
    font = DictionaryObject({NameObject("/" + k): NameObject("/" + v) for k, v in (
        ("Type", "Font"), ("Subtype", "Type0"), ("BaseFont", "STSong-Light"), ("Encoding", "UniGB-UCS2-H"),
    )})
    page["/Resources"][NameObject("/Font")] = DictionaryObject({NameObject("/F1"): font})
    commands = " ".join(f"<{line.encode('utf-16-be').hex()}> Tj T*" for line in PDF_LINES)
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 10 Tf 12 TL 20 850 Td {commands} ET".encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def index(*rows, page=1, total=None):
    return {"ErrCode": 0, "PageIndex": page, "TotalCount": len(rows) if total is None else total, "Data": rows}


def curves(fund, peer):
    def points(items):
        return [[int(datetime.fromisoformat(day).replace(tzinfo=SHANGHAI).timestamp()) * 1000, value]
                for day, value in items]

    data = [{"name": "合成基金", "data": points(fund)}, {"name": "同类平均", "data": points(peer)}]
    return ('var fS_code="009999";var fS_name="合成基金";var Data_grandTotal='
            + json.dumps(data, ensure_ascii=False) + ";")


class FundPeopleTest(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.enterContext(patch.object(fund_people, "_today", return_value=TODAY))

    def read(self, dataset_id, *payloads, code="009999.OF", cancelled=None):
        responses = iter(payloads)

        def respond(request):
            self.requests.append(request)
            payload = next(responses)
            if isinstance(payload, httpx.Response):
                return payload
            if isinstance(payload, dict):
                return httpx.Response(200, json=payload)
            return httpx.Response(200, content=payload)

        profile = PROFILES[dataset_id]
        params = {"ts_code": code}
        if dataset_id == "fund_fee_change":
            params.update(start_date="2024-03-01", end_date="2024-03-01")
        with OfficialClient(transport=httpx.MockTransport(respond), min_interval=0) as client:
            rows = fund_people.query(client, profile, params, cancelled)
        partition, = plan_partitions(None, profile, mode="history", today=TODAY,
                                     start=date(2024, 3, 1), end=date(2024, 3, 1), codes=[code])
        self.assertEqual(partition.params, params)
        self.assertEqual(_validated_rows(profile, partition, rows), rows)
        table = _define_table(MetaData(), dataset_id, profile)
        for row in rows:
            self.assertLessEqual(set(row), set(profile["fields"]))
            self.assertEqual(project_fields(table, row)["ts_code"], code)
        return rows

    def test_profiles_and_planning(self):
        self.assertEqual(set(PROFILES), set(fund_people.DATASET_IDS))
        for dataset_id, profile in PROFILES.items():
            self.assertEqual(profile["provider"], "official")
            self.assertEqual(profile["category"], "公募基金（第三方）")
            self.assertEqual(profile["fields"], list(profile["field_info"]))
            self.assertTrue(set(profile["key"]) <= set(profile["fields"]))
            self.assertEqual(profile["request"]["code_source"], "fund_basic")
            store = Mock(spec=["instrument_values", "instrument_codes"])
            store.instrument_values.return_value = store.instrument_codes.return_value = ["009999.OF", "009999"]
            part, = plan_partitions(store, profile, mode="history", today=TODAY)
            self.assertEqual(part.params["ts_code"], "009999.OF")
            if dataset_id == "fund_fee_change":
                self.assertEqual(part.params["start_date"], "2000-01-01")
            else:
                self.assertEqual(part.params, {"ts_code": "009999.OF"})
                store.instrument_values.assert_called_once()

    def test_no_unqualified_codes_redirects_or_cancelled_requests(self):
        for code in ("009999", "009999.HK", "009999.SH?a", "009999.OF,009998.OF", None):
            with self.subTest(code=code), self.assertRaises(IngestError):
                self.read("fund_fee_tier", code=code)
        with self.assertRaises(IngestCancelled):
            self.read("fund_manager_tenure", cancelled=lambda: True)
        self.assertFalse(self.requests)
        with self.assertRaisesRegex(IngestError, "302"):
            self.read("fund_fee_tier", httpx.Response(302, headers={"Location": "https://example.invalid/"}))
        self.assertEqual(len(self.requests), 1)
        with self.assertRaisesRegex(IngestError, "404"):
            self.read("fund_fee_tier", httpx.Response(404))

    def test_known_missing_curve_redirect_only_marks_that_fund_pending(self):
        missing = "https://fund.eastmoney.com/notfound.html"
        result = self.read("fund_peer_return", httpx.Response(301, headers={"Location": missing}))
        self.assertEqual(result, [])
        self.assertIn("301", result.pending)
        for location in ("https://fund.eastmoney.com/pingzhongdata/009998.js",
                         "https://other.invalid/notfound.html", missing + "?other=1", "http:" + missing[6:]):
            with self.subTest(location=location), self.assertRaisesRegex(IngestError, "301"):
                self.read("fund_peer_return", httpx.Response(301, headers={"Location": location}))
        with self.assertRaisesRegex(IngestError, "301"):
            self.read("fund_fee_tier", httpx.Response(301, headers={"Location": missing}))
        self.assertEqual(len(self.requests), 6)

    def test_team_whole_and_unreported_return(self):
        current, former = self.read("fund_manager_tenure", TENURES, code="009999.SZ")
        self.assertEqual(str(self.requests[0].url), "https://fundf10.eastmoney.com/jjjl_009999.html")
        self.assertEqual((current["manager_team"], current["return_pct"], current["is_incumbent"]),
                         ("甲、乙", "-2.35", 1))
        self.assertIsNone(current["end_date"])
        self.assertEqual((former["end_date"], former["is_incumbent"], former["return_pct"]),
                         ("2023-12-28", 0, None))
        self.assertEqual(current["snapshot_id"], former["snapshot_id"])
        self.assertEqual(current["observed_date"], "2024-04-01")

    def test_tenure_ambiguities_fail_as_a_group(self):
        for page in (TENURES.replace("009999", "009998"), TENURES.replace("至今", "2024-01-01"),
                     TENURES.replace("2023-12-28", "至今"), TENURES.replace("2023-12-29", "2023-01-01"),
                     TENURES.replace("2023-12-29", "2024-04-02"), TENURES.replace("-2.35%", "NaN"),
                     TENURES.replace("</tr></table>", "</table>"),
                     TENURES + TENURES.removeprefix(TITLE)):
            with self.subTest(page=page), self.assertRaises(IngestError):
                self.read("fund_manager_tenure", page)

    def test_original_fee_tiers_units_bounds_and_versions(self):
        buy, subscribe, sell = self.read("fund_fee_tier", TIERS)
        self.assertEqual(str(self.requests[0].url), "https://fundf10.eastmoney.com/jjfl_009999.html")
        self.assertEqual((buy["fee_value"], buy["fee_unit"]), ("100", "元"))
        self.assertEqual((subscribe["fee_type"], subscribe["fee_value"], subscribe["fee_unit"]),
                         ("申购费率（前端）", "1.5", "%"))
        fields = ("unit", "min", "min_inclusive", "max", "max_inclusive")
        self.assertEqual([subscribe["criterion1_" + k] for k in fields], ["万元", "50", 1, "100", 0])
        self.assertEqual((subscribe["criterion2_unit"], subscribe["criterion2_max_inclusive"]), ("天", 1))
        self.assertEqual((sell["fee_value"], sell["criterion1"]), ("0", "按约定"))
        self.assertNotIn("criterion1_min", sell)
        self.assertEqual(self.read("fund_fee_tier", TIERS)[0], buy)
        shortened = self.read("fund_fee_tier", TIERS.split("<h4>赎回")[0])
        self.assertNotEqual(shortened[0]["snapshot_id"], buy["snapshot_id"])

    def test_discounts_never_backfill_original_fees(self):
        for page in (TIERS.replace("009999", "009998"), TIERS.replace("原费率", "优惠费率"),
                     TIERS.replace("1.5%", "--"), TIERS.replace("每笔100元", "100"),
                     TIERS.replace("小于100万元", "小于100元"), TIERS.replace("小于100万元", "大于100万元"),
                     TIERS.replace("小于100万元", "小于50万元"), TIERS.replace("<td>0.15%</td>", "")):
            with self.subTest(page=page), self.assertRaises(IngestError):
                self.read("fund_fee_tier", page)

    def test_tier_tooltip_and_optional_operating_cost_row_end_do_not_hide_fee_categories(self):
        tip = ('<div id="gzpmTips" class="FLTip"><div>◆</div>'
               '<div>后端收费说明<a>[×关闭]</a></div></div>')
        operating = "<h4>运作费用</h4><table><tbody><tr><td>管理费率</td><td>1%</td></tbody></table>"
        html = TIERS.replace(TITLE, TITLE + operating).replace("申购费率（前端）", "申购费率(后端)" + tip)
        rows = self.read("fund_fee_tier", html)
        self.assertEqual((rows[1]["fee_type"], rows[1]["fee_value"]), ("申购费率（后端）", "1.5"))
        for bad in ("前端申购费率", "其他收费", "申购费率（后端）" + tip.removesuffix("</div>")):
            with self.subTest(bad=bad), self.assertRaisesRegex(IngestError, "标题"):
                self.read("fund_fee_tier", TIERS.replace("申购费率（前端）", bad))
        with self.assertRaisesRegex(IngestError, "未闭合"):
            self.read("fund_fee_tier", TIERS.replace("<td>1.5%</td>", "<td>1.5%"))

    def test_explicit_missing_section_does_not_publish_a_partial_tier_snapshot(self):
        partial = TIERS.split("<h4>赎回")[0] + "<h4>赎回费率</h4>"
        rows = self.read("fund_fee_tier", partial + "<div><label class='tbnull'>暂无数据!</label></div>")
        self.assertEqual(rows, [])
        self.assertIn("赎回费率暂无数据", rows.pending)
        with self.assertRaisesRegex(IngestError, "缺失"):
            self.read("fund_fee_tier", partial)

    def test_common_base_shanghai_leap_month_and_seven_day_limit(self):
        fund = [("2024-01-01", 0), ("2024-02-29", 10), ("2024-03-17", 20),
                ("2024-03-24", 30), ("2024-03-31", 32)]
        peer = [("2024-01-01", 5), ("2024-02-29", 0), ("2024-03-17", 5), ("2024-03-31", -4)]
        rows = {row["period"]: row for row in self.read("fund_peer_return", curves(fund, peer), code="009999.SH")}
        self.assertEqual(str(self.requests[0].url), "https://fund.eastmoney.com/pingzhongdata/009999.js")
        self.assertEqual(set(rows), {"ytd", "1m", "1w"})
        self.assertEqual((rows["1m"]["base_date"], rows["1m"]["end_date"]), ("2024-02-29", "2024-03-31"))
        self.assertEqual((rows["1m"]["fund_return_pct"], rows["1m"]["peer_return_pct"]), ("20", "-4"))
        self.assertEqual((rows["1w"]["base_date"], rows["1w"]["fund_return_pct"]), ("2024-03-17", "10"))
        self.assertEqual(rows["ytd"]["base_date"], "2024-01-01")
        fund[2] = ("2024-03-16", 20)
        peer[2] = ("2024-03-16", 5)
        older = curves(fund, peer)
        self.assertNotIn("1w", [row["period"] for row in self.read("fund_peer_return", older)])

    def test_all_peer_intervals_including_month_end_anchors(self):
        points = [(day, 0) for day in ("2019-03-31", "2021-03-31", "2023-03-31", "2023-09-30",
                                      "2023-12-31", "2024-01-01", "2024-02-29", "2024-03-24", "2024-03-31")]
        rows = self.read("fund_peer_return", curves(points, points))
        self.assertEqual({row["period"] for row in rows}, {"1w", "ytd", "1m", "3m", "6m", "1y", "3y", "5y"})
        self.assertTrue(all(row["peer_return_pct"] == row["fund_return_pct"] == "0" for row in rows))

    def test_invalid_or_ambiguous_peer_data(self):
        points = [("2024-03-24", 1), ("2024-03-31", 2)]
        valid = curves(points, points)
        for script in (valid.replace("009999", "000000"), valid.replace("同类平均", "参考指数"),
                       valid.replace("合成基金", "同类平均"),
                       valid.replace('"name": "合成基金"', '"name": "参考指数"'),
                       valid.replace('var fS_name="合成基金";', ""), valid.replace("合成基金", "--"),
                       valid.replace("];", ', {"name": "合成基金"}];'),
                       valid + valid, valid[:-1] + ".reverse();", curves(points, points[:-1]),
                       curves(points, points * 2), curves(points, [("2024-03-31", -100)]),
                       curves(points[-1:], points[-1:])):
            with self.subTest(script=script), self.assertRaises(IngestError):
                self.read("fund_peer_return", script)

    def test_fee_amendment_full_index_window_profile_and_original_pdf(self):
        pdf = pdf_bytes()
        old = dict(ANN, ID="AN" + "2" * 18, PUBLISHDATE="2024-02-29")
        candidate = dict(ANN, PUBLISHDATE="2024-02-29T16:00:00Z")
        management, custody = self.read("fund_fee_change", index(old, total=2), index(candidate, page=2, total=2),
                                        PROFILE, pdf)
        self.assertEqual([req.url.params["pageIndex"] for req in self.requests[:2]], ["1", "2"])
        self.assertEqual(self.requests[0].headers["Referer"], "https://fundf10.eastmoney.com/jjgg_009999.html")
        self.assertEqual(str(self.requests[2].url), "https://fundf10.eastmoney.com/jbgk_009999.html")
        self.assertEqual(str(self.requests[3].url), f"https://pdf.dfcfw.com/pdf/H2_{ANN['ID']}_1.pdf")
        self.assertEqual((management["ann_date"], management["execute_date"]), ("2024-03-01", "2024-03-02"))
        self.assertEqual((management["fee_type"], management["old_rate_pct"], management["new_rate_pct"]),
                         ("管理费率", "1.5", "1.2"))
        self.assertEqual((custody["fee_type"], custody["old_rate_pct"], custody["new_rate_pct"]),
                         ("托管费率", "0.3", "0.25"))
        self.assertEqual(custody["pdf_sha256"], sha256(pdf).hexdigest())

    def test_amendment_reverse_title_and_only_known_profile_cell_can_omit_closing_tag(self):
        candidate = dict(ANN, TITLE="关于管理费率及托管费率调整的公告")
        row = "<tr><th>基金代码</th><td>009999（前端）、009998（后端）<th>基金类型</th><td>债券型</td></tr>"
        assets = "<tr><th>净资产规模</th><td>1.00亿元<th>份额规模</th><td>2.00亿份</td></tr>"
        profile = PROFILE.replace("</table>", row + assets + "</table>")
        rates = self.read("fund_fee_change", index(candidate), profile, pdf_bytes())
        self.assertEqual([r["fee_type"] for r in rates], ["管理费率", "托管费率"])
        for invalid in (profile.replace("009999（前端）", "000001（前端）"),
                        profile.replace("009999（前端）", "000001（前端）").replace("（后端）<th>", "（后端）</td><th>"),
                        profile.replace("基金代码", "基金全称"), profile.replace("基金代码", "未知栏")):
            with self.subTest(invalid=invalid), self.assertRaises(IngestError):
                self.read("fund_fee_change", index(candidate), invalid)
        with self.assertRaisesRegex(IngestError, "PDF"):
            self.read("fund_fee_change", index(candidate), profile, b"html")

    def test_empty_requires_complete_index_and_unknown_candidates_fail(self):
        self.assertEqual(self.read("fund_fee_change", index(dict(ANN, TITLE="其他公告"))), [])
        self.assertEqual(len(self.requests), 1)
        for payloads in ((index(ANN, total=2), index(ANN, total=2, page=2)),
                         (index(ANN, total=2), index(total=2, page=2)),
                         (index(ANN, total=2), index(total=1, page=2)), (index(ANN, page=2),),
                         (index(dict(ANN, FUNDCODE="009998")),), (index(dict(ANN, ID="../wrong")),),
                         (index(ANN), PROFILE.replace("009999", "009998")), (index(ANN), PROFILE, b"html")):
            with self.subTest(payloads=payloads), self.assertRaises(IngestError):
                self.read("fund_fee_change", *payloads)

    def test_index_respects_pdf_cap_and_cancellation_between_pages(self):
        rows = [dict(ANN, ID=f"AN{i:018d}") for i in range(51)]
        with self.assertRaisesRegex(IngestError, "50"):
            self.read("fund_fee_change", index(*rows))
        self.assertEqual(len(self.requests), 1)
        with self.assertRaises(IngestCancelled):
            self.read("fund_fee_change", index(ANN, total=2), cancelled=lambda: len(self.requests) == 2)
        self.assertEqual(len(self.requests), 2)

    def test_announcement_requires_unique_name_exact_units_header_and_date(self):
        text = "\n".join(PDF_LINES)
        for document in (text + "\n" + PDF_LINES[-1], text.replace("基金 1.50%", "基金乙 1.50%"),
                         text.replace("0.25%", "0.25元"), text.replace("1.2%", "102%"),
                         text.replace("调整前 调整后", "调整后 调整前"), text.replace("3月2日", "2月28日"),
                         text + "\n自2024年3月3日起", text.replace("日起", "日发布")):
            with self.subTest(document=document), self.assertRaises(IngestError):
                fund_people._amendment([document], "合成示例证券投资基金", date(2024, 3, 1))
