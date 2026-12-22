"""离线合成报告：HTTP、PDF 文本提取、身份/分列和目录投影。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
from threading import Event
import unittest
from unittest.mock import patch

import httpx
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import MetaData, create_engine, select

from financedb import fund_reports as reports
from financedb.business_tables import _define_table, project_fields
from financedb.catalog import CATALOG_DIR, load_profiles
from financedb.ingest import (
    IngestCancelled, IngestError, Partition, _grid, _partition_id, _validated_rows, plan_partitions, run_ingestion,
    snapshot_scope_for,
)
from financedb.official_sources import OfficialClient
from financedb.storage import Store


PROFILES = {p["id"]: p for p in json.loads((CATALOG_DIR / "fund_reports_profiles.json").read_text())["profiles"]}
PARAMS = {"ts_code": "000002.OF", "start_date": "2026-04-01", "end_date": "2026-04-30"}
QUARTER = "合成基金2026年第1季度报告"
ANNUAL = "合成基金2025年年度报告"
MULTI = """基金主代码 000001
下属分级基金的基金简称 合成A 合成C
下属分级基金的交易代码 000001 000002"""
SINGLE = "基金交易代码 000002"
FINANCIAL = """3.1 主要财务指标
单位：人民币元
合成A 合成C
1. 本期已实现收益 10 12.60
2. 本期利润 20 -2.20
3. 加权平均基金份额本期利润 0.5 -0.06
4. 期末基金资产净值 200 2,345.60
5. 期末基金份额净值 1.0 1.2
3.2 基金净值表现"""
FLOW = """§6 开放式基金份额变动
单位：份
000001 000002
报告期期初基金份额总额 10 1,023.90
报告期期间基金总申购份额 3 1.20
减：报告期期间基金总赎回份额 1 4.10
报告期期间基金拆分变动份额 - -1
报告期期末基金份额总额 12 1,020
§7 基金管理人运用固有资金"""
HOLDER = """9.1 期末基金份额持有人户数及持有人结构
份额单位：份
持有人户数（户） 户均持有份额 持有人结构
机构投资者 个人投资者
持有份额 占总份额比例 持有份额 占总份额比例
100 10 300 30% 700 70%
9.2 期末基金管理人的从业人员持有本基金的情况
项目 持有份额总数（份） 占基金总份额比例
基金管理人所有从业人员持有本基金 0.10 0.01%"""
FOF = """5.10 报告期末按公允价值占基金资产净值比例大小排序的前十名基金投资明细
序号 基金代码 基金名称 运作方式 持有份额（份） 公允价值（元） 占基金资产净值比例（%）
1 000009 合成甲 开放式 320 350.20 12.34
2 000003 合成乙 开放式 110 220 8.01
5.11 投资组合报告附注"""
TOTALS = """8.1 报告期末基金资产组合情况
金额单位：人民币元
序号 项目 金额 占基金总资产的比例（%）
1 权益投资 3,050.12 30.50
其中：股票 3,000.12 30.00
9 合计 10,000 100.00
8.2 报告期末按行业分类的股票投资组合"""
STOCK = """8.3 期末按公允价值占基金资产净值比例大小排序的所有股票投资明细
金额单位：人民币元
序号 股票代码 股票名称 数量（股） 公允价值 占基金资产净值比例（%）
1 600001.SH 合成 股甲 101 2,000.12 22.12
2 000008 合成乙 22 1,000.00 11.11
8.4 报告期内股票投资组合的重大变动
3 000012 不在表内 3 100 1.5"""


def announcement(n=1, title=QUARTER, **kwargs):
    return {"FUNDCODE": "000002", "ID": f"AN{n:018d}", "TITLE": title,
            "PUBLISHDATE": "2026-04-15", **kwargs}


def listing(*rows, page=1, total=None, **kwargs):
    return {"ErrCode": 0, "TotalCount": len(rows) if total is None else total, "PageIndex": page,
            "Data": list(rows), **kwargs}


def synthetic_pdf(text):
    """Encode synthetic glyphs with a ToUnicode map; no system font or external file."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=1600, height=1000)
    glyphs = {c: i for i, c in enumerate(sorted(set(text) - {" ", "\n"}), start=33)}
    glyphs[" "] = 32
    pairs = "\n".join(f"<{i:02x}> <{ord(c):04x}>" for c, i in glyphs.items())
    cmap = DecodedStreamObject()
    cmap.set_data(f"begincmap\n{len(glyphs)} beginbfchar\n{pairs}\nendbfchar\nendcmap".encode())
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Courier"), NameObject("/ToUnicode"): writer._add_object(cmap),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F"): writer._add_object(font)}),
    })
    body = DecodedStreamObject()
    lines = [f"<{bytes(glyphs[c] for c in line).hex()}> Tj 0 -18 Td" for line in text.splitlines()]
    body.set_data(("BT /F 10 Tf 20 980 Td\n" + "\n".join(lines) + "\nET").encode())
    page[NameObject("/Contents")] = writer._add_object(body)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


class FundReportTests(unittest.TestCase):
    def fetch(self, kind, pages, pdf=None, *, params=PARAMS, cancelled=None, cache=None):
        profile = PROFILES[f"fund_report_{kind}"]
        self.requests = []

        def respond(request):
            self.requests.append(request)
            self.assertEqual(request.method, "GET")
            if str(request.url).split("?")[0] == reports.INDEX:
                self.assertEqual(request.headers["Referer"], "https://fundf10.eastmoney.com/jjgg_000002_3.html")
                page = int(request.url.params["pageIndex"])
                self.assertEqual(dict(request.url.params), {
                    "fundcode": "000002", "type": "3", "pageIndex": str(page), "pageSize": "100",
                })
                return httpx.Response(200, json=pages[page - 1])
            self.assertRegex(str(request.url), r"^https://pdf\.dfcfw\.com/pdf/H2_AN[0-9]{18}_1\.pdf$")
            self.assertIsNotNone(pdf)
            if isinstance(pdf, httpx.Response):
                return pdf
            return httpx.Response(200, content=pdf)

        with OfficialClient(transport=httpx.MockTransport(respond), min_interval=0) as client:
            rows = reports.query(client, dict(profile, _report_cache=cache), params, cancelled)
        partition, = plan_partitions(None, profile, mode="history", today=date(2026, 12, 1),
                                     start=date(2026, 4, 1), end=date(2026, 4, 30), codes=[params["ts_code"]])
        self.assertEqual(partition.params, params)
        self.assertEqual(_validated_rows(profile, partition, rows), rows)
        table = _define_table(MetaData(), profile["id"], profile)
        for row in rows:
            self.assertEqual(set(row), set(profile["fields"]))
            self.assertEqual(project_fields(table, row)["ts_code"], params["ts_code"])
        return rows

    def document(self, kind, text, *, identity=MULTI, title=None):
        if title is None:
            title = ANNUAL if kind in {"stock", "holder"} else QUARTER
        content = synthetic_pdf("\n".join((title, identity, text)))
        rows = self.fetch(kind, [listing(announcement(title=title))], content)
        for row in rows:
            self.assertEqual(row["pdf_sha256"], sha256(content).hexdigest())
        return rows

    def test_catalog_and_code_source(self):
        self.assertEqual(set(PROFILES), set(reports.PARSERS) | {"fund_report_index"})
        for p in PROFILES.values():
            self.assertEqual(p["id"], p["api_name"])
            self.assertEqual((p["provider"], p["category"]), ("official", "公募基金（第三方）"))
            self.assertEqual(set(p["fields"]), set(p["field_info"]))
            self.assertTrue(all(info["description"] for info in p["field_info"].values()))
            self.assertTrue(set(p["key"]).issubset(p["fields"]))
            self.assertIn("ann_id", p["key"])
            self.assertEqual(p["date_field"], "ann_date")
            self.assertEqual(p["request"]["strategy"], "code_window")
            self.assertEqual(p["request"]["code_source"], "fund_basic")
            parts = list(plan_partitions(None, p, mode="incremental", today=date(2026, 12, 1),
                                         universe=lambda _: ["000001.SH", "000003.SZ", "000002.OF", "000002"]))
            self.assertEqual([part.code for part in parts], ["000001.SH", "000003.SZ", "000002.OF"])

    def test_index_keeps_versions_and_uses_shanghai_announcement_days(self):
        pages = [
            listing(announcement(PUBLISHDATE="2026-03-31T16:00:00Z"),
                    announcement(2, QUARTER + "（修订版）", PUBLISHDATE="2026-04-01"),
                    announcement(3, ANNUAL), total=7),
            listing(announcement(4, ANNUAL + "摘要"), announcement(5, QUARTER + "提示性公告"),
                    announcement(6, "合成基金2025年半年度报告"),
                    announcement(7, PUBLISHDATE="2026-04-30T16:00:00Z"), page=2, total=7),
        ]
        rows = self.fetch("index", pages)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual([(r["ann_date"], r["end_date"], r["report_type"], r["is_revision"]) for r in rows], [
            ("2026-04-01", "2026-03-31", "Q1", 0), ("2026-04-01", "2026-03-31", "Q1", 1),
            ("2026-04-15", "2025-12-31", "FY", 0), ("2026-04-15", "2025-06-30", "H1", 0),
        ])
        self.assertNotEqual(rows[0]["ann_id"], rows[1]["ann_id"])
        self.assertEqual(self.fetch("index", [listing()]), [])

    def test_pagination_identity_and_protocol_fail_closed(self):
        first = listing(announcement(), total=2)
        for pages in (
            [first, listing(page=2, total=2)], [first, listing(announcement(), page=2, total=2)],
            [first, listing(announcement(2), page=2, total=3)], [listing(announcement(), page=2)],
            [listing(announcement(ID="https://invalid.test/"))], [listing(announcement(FUNDCODE="000001"))],
            [listing(announcement(title="合成基金2026年第2季度报告"))], [listing(announcement(PUBLISHDATE="bad"))],
            [listing(total=True)], [listing(ErrCode=1)], [listing(total=2001)], [listing(announcement(), total=0)],
        ):
            with self.subTest(pages=pages), self.assertRaises(IngestError):
                self.fetch("quarter", pages)

    def test_filter_old_announcements_before_title_but_always_check_identity_and_dates(self):
        old = announcement(title="合成基金2007年度报告", PUBLISHDATE="2007-04-19")
        first = listing(old, announcement(2, QUARTER + ANNUAL, PUBLISHDATE="2019-03-29"), total=3)
        current = announcement(3)
        result = self.fetch("index", [first, listing(current, page=2, total=3)])
        self.assertEqual([r["ann_id"] for r in result], [current["ID"]])
        for broken in (dict(old, PUBLISHDATE="bad"), dict(old, FUNDCODE="000001"),
                       dict(old, ID="bad"), dict(old, ID=current["ID"])):
            with self.subTest(row=broken), self.assertRaises(IngestError):
                self.fetch("index", [listing(broken, current)])

    def test_report_periods_are_unique_after_normalization(self):
        titles = [
            QUARTER + " 合成基金2026年第一季度报告（更正）",
            "合成基金2025年第二季度报告", "合成基金2025年第三季度报告", "合成基金2025年第四季度报告",
            "合成基金2025年度报告 " + ANNUAL, "合成基金2025年中期报告 合成基金2025年半年度报告",
            "合成基金2025年度报告摘要", "合成基金2026年第一季度报告提示性公告", "合成基金2025年度报告（摘要）",
        ]
        rows = self.fetch("index", [listing(*(announcement(i, title) for i, title in enumerate(titles)))])
        self.assertEqual([r["report_type"] for r in rows], ["Q1", "Q2", "Q3", "Q4", "FY", "H1"])
        self.assertEqual(rows[0]["is_revision"], 1)
        self.assertEqual(rows[4]["title"], titles[4])
        # 相同期末的四季报和年报、二季报和中报也不能合并。
        for title in [QUARTER + ANNUAL, titles[3] + titles[4], titles[1] + titles[5]]:
            with self.subTest(title=title), self.assertRaisesRegex(IngestError, "不能唯一确定"):
                self.fetch("index", [listing(announcement(title=title))])

    def test_run_cache_shares_only_validated_index_and_announcement_text_across_seven_tables(self):
        cache = reports.ReportCache()
        pages = [listing(announcement(), announcement(2, ANNUAL))]
        quarter = synthetic_pdf("\n".join((QUARTER, MULTI, FINANCIAL, FLOW, FOF)))
        annual = synthetic_pdf("\n".join((ANNUAL, SINGLE, TOTALS, STOCK, HOLDER)))
        index = self.fetch("index", pages, cache=cache)
        self.assertEqual(len(self.requests), 1)
        index[0]["title"] = "改写返回值不应影响其他表"
        for kind, expected, pdf in [
            ("relation", 1, quarter), ("quarter", 0, quarter), ("fof", 0, quarter), ("flow", 0, quarter),
            ("holder", 1, annual), ("stock", 0, annual),
        ]:
            with self.subTest(kind=kind):
                rows = self.fetch(kind, [], pdf, cache=cache)
                self.assertEqual(len(self.requests), expected)
                self.assertEqual(rows[0]["pdf_sha256"], sha256(pdf).hexdigest())
        with self.assertRaises(IngestCancelled):
            self.fetch("index", [], cache=cache, cancelled=lambda: True)
        self.assertFalse(self.requests)

    def test_workbench_batch_shares_empty_window_but_next_run_rechecks_even_on_same_client(self):
        profiles = load_profiles()
        day = date(2026, 4, 30)
        store = Store("sqlite://")
        self.addCleanup(store.close)
        store.initialize()
        master = profiles["fund_basic"]
        for params in _grid(master["request"]):
            data = [dict(ts_code=PARAMS["ts_code"], **params)] if params == {"market": "O", "status": "L"} else []
            part = _partition_id(master, Partition(params), snapshot_scope_for(master, day))
            store.commit_partition(master, part, params, data, status="complete" if data else "empty")
        replies = iter([listing(), listing(announcement())])

        def respond(request):
            self.assertEqual(str(request.url).split("?")[0], reports.INDEX)
            return httpx.Response(200, json=next(replies))

        with OfficialClient(transport=httpx.MockTransport(respond), min_interval=0) as client:
            options = dict(client=client, today=day, mode="history", start="20260401", end=day, codes=[PARAMS["ts_code"]])
            first = run_ingestion(store, profiles, ["fund_report_flow", "fund_report_relation"], **options)
            self.assertEqual(first["status"], "complete", first)
            self.assertEqual(sum(item["metrics"]["requests"] for item in first["datasets"]), 1)
            second = run_ingestion(store, profiles, ["fund_report_index"], **options)
            self.assertEqual(second["status"], "complete", second)
            self.assertEqual(store.row_count("fund_report_index"), 1)

    def test_cache_isolated_by_run_window_and_subject_and_empty_index_is_reused(self):
        cache = reports.ReportCache()
        self.assertEqual(self.fetch("index", [listing()], cache=cache), [])
        self.assertEqual(self.fetch("flow", [], cache=cache), [])
        self.assertFalse(self.requests)
        self.assertTrue(self.fetch("index", [listing(announcement())], cache=reports.ReportCache()))
        self.assertEqual(len(self.requests), 1)

        def respond(request):
            return httpx.Response(200, json=listing(announcement(FUNDCODE=request.url.params["fundcode"])))

        profile = dict(PROFILES["fund_report_index"], _report_cache=cache)
        with OfficialClient(transport=httpx.MockTransport(respond), min_interval=0) as client:
            for change in ({"start_date": "2026-04-02"}, {"end_date": "2026-04-29"},
                           {"ts_code": "000002.SZ"}, {"ts_code": "000003.OF"}):
                params = {**PARAMS, **change}
                row, = reports.query(client, profile, params)
                self.assertEqual(row["ts_code"], params["ts_code"])

    def test_cached_pdf_rechecks_share_and_title(self):
        cache = reports.ReportCache()
        pdf = synthetic_pdf(QUARTER + "\n" + MULTI)
        self.fetch("relation", [listing(announcement())], pdf, cache=cache)

        def respond(request):
            self.assertEqual(str(request.url).split("?")[0], reports.INDEX)
            code = request.url.params["fundcode"]
            title = QUARTER + "（修订版）" if code == "000004" else QUARTER
            return httpx.Response(200, json=listing(announcement(title=title, FUNDCODE=code)))

        profile = dict(PROFILES["fund_report_relation"], _report_cache=cache)
        with OfficialClient(transport=httpx.MockTransport(respond), min_interval=0) as client:
            row, = reports.query(client, profile, dict(PARAMS, ts_code="000001.OF"))
            self.assertEqual(row["related_code"], "000002")
            with self.assertRaisesRegex(IngestError, "不属于"):
                reports.query(client, profile, dict(PARAMS, ts_code="000003.OF"))
            with self.assertRaisesRegex(IngestError, "标题"):
                reports.query(client, profile, dict(PARAMS, ts_code="000004.OF"))

    def test_cache_failure_does_not_poison_retry_or_hide_request_errors(self):
        cache = reports.ReportCache()
        with self.assertRaises(IngestError):
            self.fetch("index", [listing(announcement(), total=2), listing(page=2, total=2)], cache=cache)
        with self.assertRaises(reports.RequestError) as caught:
            self.fetch("relation", [listing(announcement())], httpx.Response(401), cache=cache)
        self.assertTrue(caught.exception.stop_dataset)
        with self.assertRaisesRegex(IngestError, "标题"):
            self.fetch("relation", [], synthetic_pdf(ANNUAL + "\n" + MULTI), cache=cache)
        self.assertTrue(self.fetch("relation", [], synthetic_pdf(QUARTER + "\n" + MULTI), cache=cache))
        self.assertEqual(len(self.requests), 1)

    def test_cache_limits_results_by_total_size_and_count(self):
        cache = reports.ReportCache(index_entries=2, pdf_bytes=5)
        self.assertEqual(cache.pdf.read("a", lambda: "x", None), "x")
        self.assertEqual(cache.pdf.read("b", lambda: "y", None), "y")
        self.assertEqual(cache.pdf.read("a", lambda: "z", None), "z")
        for key in range(3):
            self.assertEqual(cache.index.read(key, lambda: [], None), [])
        self.assertEqual(cache.index.read(0, lambda: [1], None), [1])
        for _ in range(2):
            self.assertTrue(self.fetch("relation", [listing(announcement())],
                                       synthetic_pdf(QUARTER + "\n" + MULTI), cache=cache))
            self.assertIn("pdf.dfcfw.com", str(self.requests[-1].url))

    def test_cache_coalesces_concurrent_loads_and_waiters_can_cancel(self):
        started, release = Event(), Event()
        cache = reports.ReportCache()

        def load():
            started.set()
            self.assertTrue(release.wait(3))
            return [1]

        with ThreadPoolExecutor(max_workers=3) as pool:
            owner = pool.submit(cache.index.read, "a", load, None)
            try:
                self.assertTrue(started.wait(2))
                waiter = pool.submit(cache.index.read, "a", lambda: [2], None)
                checks = iter([False, True])
                with self.assertRaises(IngestCancelled):
                    cache.index.read("a", lambda: [3], lambda: next(checks))
            finally:
                release.set()
            self.assertEqual(owner.result(), [1])
            self.assertEqual(waiter.result(), [1])

    def test_invalid_codes_and_cancellation_never_request(self):
        for code in ("000002", "000002.HK", "000002.OF,000003.OF", None):
            with self.assertRaises(IngestError):
                self.fetch("index", [], params={**PARAMS, "ts_code": code})
            self.assertFalse(self.requests)
        with self.assertRaises(IngestCancelled):
            self.fetch("index", [], cancelled=lambda: True)
        self.assertFalse(self.requests)

    def test_redirect_unreadable_or_oversize_document_fails(self):
        for body in (httpx.Response(302, headers={"Location": "https://invalid.test/"}),
                     b"<html>", b"%PDF-" + b"0" * 2000, b"%PDF-" + b"0" * 20_000_000 + b"%%EOF"):
            with self.assertRaises(IngestError):
                self.fetch("quarter", [listing(announcement())], body)
            self.assertEqual(len(self.requests), 2)

    def test_period_selection_before_pdf_and_cancellation_during_parse(self):
        pages = [listing(announcement(title=ANNUAL), announcement(2, PUBLISHDATE="2026-05-01"))]
        self.assertEqual(self.fetch("quarter", pages), [])
        self.assertEqual(len(self.requests), 1)
        with self.assertRaises(IngestCancelled):
            self.fetch("quarter", [listing(announcement())], synthetic_pdf(QUARTER + "\n" + MULTI),
                       cancelled=lambda: len(self.requests) == 2)

    def test_document_identity(self):
        for identity in (SINGLE.replace("000002", "000003"), MULTI.replace("000002", "000001"), "",
                         SINGLE + "\n基金主代码 000001", MULTI.replace("000002", "-"),
                         MULTI.replace("000001 000002", "000001000002"), SINGLE + "\n下属分级基金的基金简称 A B"):
            with self.assertRaises(IngestError):
                self.document("relation", "", identity=identity)
        for title in (ANNUAL, QUARTER + "（更正版）", "其他" + QUARTER):
            with self.assertRaisesRegex(IngestError, "标题"):
                self.fetch("relation", [listing(announcement())], synthetic_pdf(title + "\n" + MULTI))

    def test_relation_is_only_a_declared_sibling(self):
        row, = self.document("relation", "本基金联接代码 000099")
        self.assertEqual((row["main_code"], row["class_codes"], row["shared_portfolio"]),
                         ("000001", "000001,000002", 1))
        self.assertEqual((row["related_code"], row["relation_type"]), ("000001", 10))
        self.assertEqual(self.document("relation", "", identity=SINGLE), [])

    def test_quarter_and_flow_select_verified_class(self):
        row, = self.document("quarter", FINANCIAL)
        self.assertEqual((row["realized_profit"], row["profit"], row["fair_value_change"]),
                         (Decimal("12.60"), Decimal("-2.20"), Decimal("-14.80")))
        self.assertEqual(row["net_assets"], Decimal("2345.60"))
        row, = self.document("flow", FLOW)
        self.assertEqual((row["begin_share"], row["subscribe_share"], row["redeem_share"], row["split_share"],
                          row["end_share"]), tuple(map(Decimal, ["1023.90", "1.2", "4.1", "-1", "1020"])))

    def test_bad_units_roles_or_amounts_rejected(self):
        for kind, text in (
            ("quarter", FINANCIAL.replace("人民币元", "人民币万元")),
            ("quarter", FINANCIAL.replace("合成A 合成C", "合成C 合成A")),
            ("quarter", FINANCIAL.replace("合成A 合成C", "合成A 合成C\n000002 000001")),
            ("quarter", FINANCIAL.replace("10 12.60", "12.60")),
            ("quarter", FINANCIAL.replace("-2.20", "-")),
            ("flow", FLOW.replace("1,020", "1,021")), ("flow", FLOW.replace("单位：份", "单位：万份")),
            ("flow", FLOW.replace("4.10", "-4.10")), ("flow", FLOW.replace("1.20", "-")),
        ):
            with self.subTest(text=text), self.assertRaises(IngestError):
                self.document(kind, text)

    def test_holder_requires_single_class_and_balanced_ratios(self):
        row, = self.document("holder", HOLDER, identity=SINGLE)
        self.assertEqual((row["holder_count"], row["inst_ratio"], row["staff_ratio"]), (100, 30, Decimal("0.01")))
        with self.assertRaises(IngestError):
            self.document("holder", HOLDER)
        with self.assertRaises(IngestError):
            self.document("holder", HOLDER.replace("70%", "69%"), identity=SINGLE)

    def test_fof_not_stocks_or_full_portfolio(self):
        first, second = self.document("fof", FOF)
        self.assertIn("前十名", first["section_title"])
        self.assertEqual((first["holding_code"], second["holding_ratio"]), ("000009", Decimal("8.01")))
        self.assertTrue(self.document("fof", STOCK).warnings)
        for changed in (FOF.replace("000003", "000009"), FOF.replace("份额（份）", "份额（万份）"),
                        FOF.replace("12.34", "12.34 3.0"), FOF.replace("（%）", ""),
                        FOF.replace("12.34", "104"), FOF.replace("2 000003", "4 000003")):
            with self.assertRaises(IngestError):
                self.document("fof", changed)

    def test_stock_scope_evidence_and_absent_total(self):
        first, second = self.document("stock", TOTALS + "\n" + STOCK)
        self.assertEqual((first["market"], first["market_evidence"], first["stock_code"]),
                         ("SH", "600001.SH", "600001"))
        self.assertEqual((second["market"], second["market_evidence"]), (None, None))
        self.assertEqual((first["market_value"], first["stock_total"], first["gross_assets"], first["is_complete"]),
                         (Decimal("2000.12"), Decimal("3000.12"), 10000, 1))
        row = self.document("stock", STOCK)[0]
        self.assertEqual((row["stock_total"], row["gross_assets"], row["is_complete"]), (None, None, 0))

    def test_sqlite_roundtrip_keeps_both_disclosure_versions(self):
        profile = PROFILES["fund_report_stock"]
        table = _define_table(MetaData(), profile["id"], profile)
        original = self.document("stock", TOTALS + "\n" + STOCK)
        title = ANNUAL + "（更正版）"
        pdf = synthetic_pdf("\n".join((title, MULTI, TOTALS, STOCK)).replace("22.12", "22.11"))
        corrected = self.fetch("stock", [listing(announcement(2, title))], pdf)
        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            table.create(conn)
            conn.execute(table.insert(), [project_fields(table, row) for row in original + corrected])
            stored = conn.execute(select(table.c.ann_id, table.c.nav_ratio, table.c.is_revision)
                                  .where(table.c.rank == 1).order_by(table.c.ann_id)).all()
            self.assertEqual(stored, [(announcement()["ID"], "22.12", 0), (announcement(2)["ID"], "22.11", 1)])
        engine.dispose()

    def test_stock_strategy_ranks_restart_only_with_explicit_subheadings(self):
        text = STOCK.replace("1 600001", "8.3.1 指数投资\n1 600001").replace(
            "2 000008", "8.3.2 积极投资\n1 600001.SH")
        rows = self.document("stock", TOTALS + "\n" + text)
        self.assertEqual([(r["strategy"], r["rank"], r["stock_code"]) for r in rows],
                         [("index", 1, "600001"), ("active", 1, "600001")])

    def test_stock_scope_gaps_duplicates_and_total_conflict(self):
        for text in (STOCK.replace("所有股票", "前十名股票"), STOCK.replace("人民币元", "人民币万元"),
                     STOCK.replace("2 000008", "3 000008"), STOCK.replace("000008", "600001"),
                     STOCK.replace("2 000008", "2 ABC"), STOCK.replace("11.11", "-1"),
                     STOCK.replace("101 2,000.12", "10 1 2,000.12"), STOCK.replace("（%）", ""),
                     STOCK.split("8.4")[0], TOTALS + "\n" + STOCK.replace("2,000.12", "2,000.11")):
            with self.subTest(text=text), self.assertRaises(IngestError):
                self.document("stock", text)

    def test_page_budget(self):
        with patch.object(reports, "PdfReader") as reader:
            reader.return_value.is_encrypted = False
            reader.return_value.pages = [None] * 201
            with self.assertRaisesRegex(IngestError, "页数"):
                reports._pdf_text(b"%PDF-" + b"0" * 2000 + b"%%EOF", None)
