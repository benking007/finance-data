from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest
from unittest.mock import patch

import httpx

from financedb.ingest import SHANGHAI
from financedb.realtime import RESTRICTED_REALTIME, initialize_realtime, read_realtime
from financedb.realtime_sector_flow import (
    parse_clist, sector_flow_enabled, sector_flow_open, snapshot_is_fresh, update_sector_flow,
)
from financedb.storage import Store


OBSERVED = datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)
STAMP = int(datetime(2026, 12, 8, 2, 59, 30, tzinfo=timezone.utc).timestamp())


def board(code, name, net, share=1.5, pct=0.8):
    return {"f12": code, "f14": name, "f2": 1234.5, "f3": pct, "f62": net, "f184": share, "f124": STAMP}


def clist(items, total=None):
    return {"rc": 0, "data": {"total": len(items) if total is None else total, "diff": items}}


class ParseTest(unittest.TestCase):
    def test_rows_use_tushare_codes_and_skip_blanks(self):
        rows, total = parse_clist(clist([board("BK0428", "电力", 3.2e9), board("BK1201", "电子", "-"),
                                         {"f12": "000001", "f62": 1}, board("BK1036", "半导体", -1.5e9)]),
                                  observed=OBSERVED)
        self.assertEqual(total, 4)
        self.assertEqual(sorted(rows), ["BK0428.DC", "BK1036.DC"])
        power = rows["BK0428.DC"]
        self.assertEqual((power["name"], power["net_amount"], power["net_amount_rate"], power["pct_change"]),
                         ("电力", 3.2e9, 1.5, 0.8))
        self.assertEqual(power["source_time"], "2026-12-08T02:59:30.000000Z")
        with self.assertRaises(ValueError):
            parse_clist({"rc": 102, "data": None}, observed=OBSERVED)

    def test_session_and_switch(self):
        self.assertTrue(sector_flow_open(datetime(2026, 12, 8, 1, 30, tzinfo=timezone.utc)))
        for hour, minute, expected in ((11, 35, True), (11, 36, False), (12, 59, False),
                                       (13, 0, True), (15, 5, True), (15, 6, False)):
            self.assertEqual(sector_flow_open(datetime(2026, 12, 8, hour, minute, tzinfo=SHANGHAI)), expected)
        self.assertFalse(sector_flow_open(datetime(2026, 12, 8, 7, 30, tzinfo=timezone.utc)))
        self.assertFalse(sector_flow_open(datetime(2026, 12, 12, 2, 0, tzinfo=timezone.utc)))
        with patch.dict(os.environ, {"FINANCEDB_SECTOR_FLOW_REALTIME": "1"}):
            self.assertTrue(sector_flow_enabled())
        with patch.dict(os.environ, {"FINANCEDB_SECTOR_FLOW_REALTIME": ""}):
            self.assertFalse(sector_flow_enabled())

    def test_no_trading_across_lunch_or_calendar_closure(self):
        def local(hour, minute):
            return datetime(2026, 12, 8, hour, minute, tzinfo=SHANGHAI)

        lunch, noon, close = local(11, 30), local(12, 45), local(15, 0)
        self.assertTrue(snapshot_is_fresh(lunch, lunch, noon, {}))
        self.assertTrue(snapshot_is_fresh(close, close, local(18, 5), {}))
        self.assertFalse(snapshot_is_fresh(lunch, noon, noon, {}))
        self.assertFalse(snapshot_is_fresh(lunch, lunch, local(13, 1), {}))
        self.assertFalse(snapshot_is_fresh(local(14, 55), close, close, {}))
        self.assertFalse(snapshot_is_fresh(close, close, close, {"2026-12-08": False}))
        self.assertFalse(snapshot_is_fresh(close, close, close + timedelta(days=1), {}))


class UpdateTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.url = f"sqlite:///{Path(tmp.name) / 'db.sqlite'}"
        with closing(Store(self.url)) as store:
            store.initialize()
            initialize_realtime(store)

    def run_update(self, respond):
        with closing(Store(self.url)) as store:
            report = update_sector_flow(store, transport=httpx.MockTransport(respond), now=OBSERVED)
            rows = read_realtime(store, "rt_sector_flow", ["BK0428.DC", "BK1036.DC", "BK1201.DC"])
        return report, rows

    def test_pages_are_followed_and_ranked_by_inflow(self):
        pages = {1: [board("BK1036", "半导体", -1.5e9), board("BK0428", "电力", 3.2e9)],
                 2: [board("BK1201", "电子", 0.4e9)]}
        seen = []

        def respond(request):
            page = int(request.url.params["pn"])
            seen.append((page, request.url.params["fs"], request.headers.get("referer")))
            return httpx.Response(200, json=clist(pages[page], total=3))

        report, rows = self.run_update(respond)
        self.assertEqual(report, {"id": "rt_sector_flow", "title": RESTRICTED_REALTIME["rt_sector_flow"],
                                  "status": "complete", "rows": 3, "message": None,
                                  "source_start": min(r["source_time"] for r in rows.values()),
                                  "source_end": max(r["source_time"] for r in rows.values()),
                                  "collected_at": rows["BK0428.DC"]["collected_at"]})
        self.assertEqual(seen, [(1, "m:90+t:2", "https://data.eastmoney.com/"),
                                (2, "m:90+t:2", "https://data.eastmoney.com/")])
        self.assertEqual({code: row["flow_rank"] for code, row in rows.items()},
                         {"BK0428.DC": 1, "BK1201.DC": 2, "BK1036.DC": 3})

    def test_live_rank_change_does_not_skip_a_board_at_the_page_boundary(self):
        pages = []

        def moving(request):
            page = int(request.url.params["pn"])
            pages.append(page)
            items = [board(f"BK{1001+i}", f"板块{i}", -i) for i in range(415)]
            if page > 1:
                # This board was outside the first page by net inflow, then jumped to first.
                items[200]["f62"] = 1e9
            items.sort(key=lambda item: item[request.url.params["fid"]], reverse=True)
            return httpx.Response(200, json=clist(items[(page-1)*100:page*100], total=len(items)))

        with patch("financedb.realtime_sector_flow.sleep") as pause:
            report, rows = self.run_update(moving)
        self.assertEqual(pause.call_count, 4)
        pause.assert_called_with(0.4)
        self.assertEqual((report["status"], report["rows"]), ("complete", 415))
        self.assertEqual(pages, [1, 2, 3, 4, 5])
        self.assertEqual(rows["BK1201.DC"]["flow_rank"], 1)
        self.assertEqual(rows["BK1036.DC"]["net_amount"], -35)

    def test_invalid_counts_duplicates_and_missing_net_keep_previous_snapshot(self):
        good = board("BK0428", "电力", 123)
        _, previous = self.run_update(lambda request: httpx.Response(200, json=clist([good])))
        changed = good | {"f62": 999}
        other = board("BK1036", "半导体", -99)
        for pages in (
            [{"rc": 0, "data": {"diff": [changed]}}],
            [{"rc": 0, "data": None}],
            [clist([changed], True)],
            [clist([changed, other], 1)],
            [clist([changed, changed])],
            [clist([changed], 2), clist([changed, other], 2)],
            [clist([changed], 3), clist([other], 2)],
            [clist([changed, other | {"f62": "-", "f3": 100, "f6": 42}]), clist([], 2)],
        ):
            with self.subTest(pages=pages):
                report, rows = self.run_update(
                    lambda request: httpx.Response(200, json=pages[int(request.url.params["pn"]) - 1]))
                self.assertEqual((report["status"], report["rows"]), ("failed", 0))
                self.assertEqual(rows, previous)

    def test_failed_or_short_answers_keep_the_last_snapshot(self):
        _, previous = self.run_update(lambda _: httpx.Response(200, json=clist([board("BK0428", "电力", 123)])))
        self.assertEqual(previous["BK0428.DC"]["net_amount"], 123)
        with patch("financedb.realtime_sector_flow.ops_log.emit") as emit:
            report, rows = self.run_update(lambda request: httpx.Response(502))
        self.assertEqual(emit.call_args.kwargs["detail"], {"page": 1, "received": 0, "total": None})
        self.assertEqual((report["status"], report["rows"], report["message"]), ("failed", 0, "东方财富 HTTP 502"))
        self.assertEqual(rows, previous)

        def short(request):
            page = int(request.url.params["pn"])
            return httpx.Response(200, json=clist([board("BK0428", "电力", 1e9)] if page == 1 else [], total=5))

        report, rows = self.run_update(short)
        self.assertEqual(report["message"], "只取到 1/5 个板块，本轮不写")
        self.assertEqual(rows, previous)

    def test_expired_or_regressing_quote_does_not_refresh_any_board(self):
        def update(items):
            return self.run_update(lambda _: httpx.Response(200, json=clist(items)))

        first, second = board("BK0428", "电力", 123), board("BK1036", "半导体", -10)
        _, baseline = update([first, second])
        self.assertEqual(len(baseline), 2)
        for old in (None, STAMP - 86400, STAMP - 300, STAMP - 1, STAMP + 300):
            with self.subTest(stamp=old):
                report, rows = update([first | {"f124": old}, second | {"f124": STAMP + 1, "f62": 92}])
                self.assertEqual((report["status"], report["rows"]), ("failed", 0))
                self.assertIn("时间回退" if old == STAMP - 1 else "时间缺失或已过期", report["message"])
                self.assertEqual(rows, baseline)


if __name__ == "__main__":
    unittest.main()
