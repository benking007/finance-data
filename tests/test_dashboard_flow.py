"""The funds page must work on either side of a collection or permission change."""
from datetime import date, datetime, timedelta
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from financedb.dashboard import DashboardService, create_dashboard
from financedb.dashboard_data import SeriesCache, SeriesSpec, UpstreamError
from financedb.dashboard_flow import FLOW_SPECS, SHANGHAI, daily_market, rotation_readings


def at(hour=10, minute=0, day=16):
    return datetime(2026, 12, day, hour, minute, tzinfo=SHANGHAI)


def snapshot(code, timestamp, *, net=150000000, batch=None):
    return {"ts_code": code, "name": code, "net_amount": net, "net_amount_rate": None, "pct_change": 1.5,
            "source_time": timestamp.isoformat() if timestamp else None, "collected_at": (batch or at()).isoformat()}


def industries(day, count=31, value=5):
    for i in range(count):
        yield day, dict(ind_code=f"{801000+i}.SI", ind_name=f"行业{i}", amount_share=value, turnover_rate=1,
                        above_ma20=0 if i else 35, excess_share=-0.5, hhi=0.05, rotation_speed=None, coverage_pct=99)


class DashboardFlowTest(unittest.TestCase):
    def setUp(self):
        self.cache = SeriesCache(":memory:")
        self.addCleanup(self.cache.close)
        self.api = Mock()
        self.now = at()
        self.api.realtime.side_effect = lambda dataset, codes: {"rows": [self.rows[c] for c in codes if c in self.rows]}
        self.service = DashboardService(self.api, self.cache, clock=lambda: self.now.timestamp(),
                                        today=lambda: self.now.date())
        self.service._flow_codes = ("BK0001.DC", "BK0002.DC")
        self.rows = {c: snapshot(c, self.now) for c in self.service._flow_codes}

    def test_incomplete_or_old_sector_feed_does_not_request_another_source(self):
        self.rows.pop("BK0002.DC")
        self.rows["BK0001.DC"] = snapshot("BK0001.DC", at(11, 3, 15))
        view = self.service.flow_live()
        self.assertEqual((view["source"], view["state"], view["missing"]), ("东财", "archived", 1))
        self.api.realtime.assert_called_once_with("rt_sector_flow", list(self.service._flow_codes))
        self.rows = {code: snapshot(code, self.now) for code in self.service._flow_codes}
        self.service._flow_live_at = -1000
        view = self.service.flow_live()
        self.assertEqual((view["source"], view["state"], view["total"]), ("东财", "live", 2))

    def test_cross_date_rechecks_cache_and_missing_clock_never_implies_current(self):
        self.assertFalse(self.service.flow_live()["stale"])
        self.now += timedelta(days=1)
        view = self.service.flow_live()
        self.assertEqual(self.api.realtime.call_count, 1)
        self.assertEqual((view["stale"], view["state"], view["asOf"]), (True, "archived", "2026-12-16 10:00"))
        self.rows["BK0002.DC"]["source_time"] = None
        self.service._flow_live_at = -1000
        self.assertTrue(self.service.flow_live()["timeIsCollection"])
        self.assertTrue(self.service.flow_live()["stale"])

    def test_lunch_close_and_holiday(self):
        for now, when, expected in [(at(12), at(11, 30), "lunch"), (at(12), at(11, 3), "archived"),
                                    (at(13, 2), at(11, 30), "archived"), (at(18), at(15), "close"),
                                    (at(16), at(14,59), "archived"), (at(16), at(12), "archived"), (at(10), at(10, 5), "archived")]:
            self.now = now
            self.service._flow_live_at = -1000
            self.rows = {c: snapshot(c, when) for c in self.service._flow_codes}
            self.assertEqual(self.service.flow_live()["state"], expected)
        self.cache.save_snapshot("market_calendar_v1:SSE", {"2026-12-16": False})
        self.rows = {c: snapshot(c, self.now) for c in self.service._flow_codes}
        self.service._flow_live_at = -1000
        self.assertTrue(self.service.flow_live()["stale"])

    def test_sector_permission_denial_does_not_trigger_further_reads(self):
        self.api.realtime.side_effect = UpstreamError(403, "dataset_forbidden", "no")
        self.assertIn("未授权", self.service.flow_live()["reason"])
        self.api.realtime.assert_called_once()

    def test_independent_market_and_industry_times_and_missing_names(self):
        self.now = at(15, 5)
        self.rows["SHSZ"] = dict(snapshot("SHSZ", at(15), batch=at(15, 1), net=-100),
                                 buy_lg_amount=-60, buy_elg_amount=-40)
        self.service._flow_names = {"BK0002.DC": "电子"}
        self.rows.pop("BK0002.DC")
        view = self.service.flow_live()
        self.assertEqual((view["state"], view["collectedAt"]), ("archived", "2026-12-16 10:00:00"))
        self.assertEqual(view["missingBoards"], [{"code": "BK0002.DC", "name": "电子", "reason": "没有该代码的快照"}])
        market = self.service.market_live()
        self.assertEqual((market["state"], market["net"]), ("close", -100))
        self.assertEqual(market["check"]["state"], "pending")
        count = self.api.realtime.call_count
        for day, net, expected in [("2026-12-15", -100, "pending"), ("2026-12-16", -180, "different"),
                                   ("2026-12-16", -100, "matched")]:
            self.service.payloads["flow"]["market"] = {"asOf": day, "net": net}
            check = self.service.market_live()["check"]
            self.assertEqual(check["state"], expected)
            if expected == "different":
                self.assertEqual(check["difference"], 80)
        self.assertEqual(self.api.realtime.call_count, count)
        self.now += timedelta(days=1)
        self.assertEqual(self.service.market_live()["state"], "archived")
        self.assertNotIn("check", self.service.market_live())

    def test_active_market_survives_no_roster_and_no_premature_close_comparison(self):
        self.service._flow_codes = ()
        self.rows["SHSZ"] = snapshot("SHSZ", self.now, net=0)
        self.service.payloads["flow"]["market"] = {"asOf": "2026-12-16", "net": 4}
        view = self.service.flow_live()
        self.assertTrue(view["placeholder"])
        market = self.service.market_live()
        self.assertEqual((market["state"], market["net"]), ("live", 0))
        self.assertNotIn("check", market)
        self.now = at(15)
        self.assertTrue(self.service.market_live()["stale"])
        self.assertNotIn("check", self.service.market_live())

    def test_market_catalog_pending_denied_and_publication_pending_are_distinct(self):
        self.now = at(16)
        self.rows["SHSZ"] = snapshot("SHSZ", at(15), net=77)
        self.cache.replace_flow_days("flow:market", [("2026-12-16", "", {"net_amount": 77})])
        self.service.rebuild()
        cold = self.service.market_live()["check"]
        self.assertEqual(cold["state"], "pending")
        self.assertIn("正在核对", cold["reason"])
        self.assertNotIn("net", self.service.payloads["flow"]["market"])
        self.api.datasets.return_value = {}
        self.assertTrue(self.service.refresh())
        denied = self.service.market_live()["check"]
        self.assertEqual(denied["state"], "unavailable")
        self.assertIn("未授权", denied["reason"])
        self.assertNotIn("net", self.service.payloads["flow"]["market"])
        self.assertEqual(self.cache.rows("flow:market"), [])
        self.api.datasets.return_value = {"moneyflow_mkt_dc": {"max_date": None, "date_field": "trade_date"}}
        self.assertTrue(self.service.refresh())
        waiting = self.service.market_live()["check"]
        self.assertEqual(waiting["state"], "pending")
        self.assertIn("暂无沪深大盘盘后数据", waiting["reason"])

    def test_coverage_check_blocks_staggered_sync_until_available(self):
        spec = SeriesSpec("nav:test", "fund_nav", None, "ts_code,nav_date,unit_nav", date_field="nav_date")
        for flag, message in (("coverage_pending", "正在核对覆盖范围"), ("coverage_unavailable", "暂时无法核对覆盖范围")):
            self.service.catalog = {"fund_nav": {"max_date": "2026-12-16", "complete_date": "2026-12-15",
                                                 "staggered": True, flag: True}}
            self.service._sync(spec)
            state = self.cache.state(spec.key)
            self.assertEqual(state["error"], message)
            self.assertIsNone(state["seen_max"])
        self.api.rows.assert_not_called()

    def test_market_denied_or_stale_does_not_hide_fresh_sector_quotes(self):
        self.rows["SHSZ"] = snapshot("SHSZ", at(9, 51))
        view = self.service.flow_live()
        self.assertTrue(self.service.market_live()["stale"])
        self.assertFalse(view["stale"])
        self.service._flow_live_at = -1000
        self.service._market_live_at = -1000
        self.api.realtime.side_effect = [UpstreamError(403, "dataset_forbidden", "no"),
                                         {"rows": [self.rows[c] for c in self.service._flow_codes]}]
        self.assertNotIn("net", self.service.market_live())
        view = self.service.flow_live()
        self.assertEqual(view["state"], "live")

    def test_market_check_waits_for_close_and_filters_inconsistent_components(self):
        daily = daily_market([("2026-12-16", {"net_amount": -100, "buy_lg_amount": 25, "buy_elg_amount": 75})])
        self.assertEqual((daily["net"], daily["large"], daily["extraLarge"]), (-100, None, None))
        self.service.payloads["flow"]["market"] = daily
        self.now = at(15) - timedelta(seconds=16)
        self.rows["SHSZ"] = snapshot("SHSZ", at(15), net=-100)
        self.assertNotIn("check", self.service.market_live())
        self.now = at(15)
        self.assertEqual(self.service.market_live()["check"]["state"], "matched")

    def test_malformed_market_response_is_unavailable(self):
        for body in (None, {"rows": [None]}, {"rows": None}, {"rows": [snapshot("OTHER", at())]}):
            self.api.realtime.side_effect = [body]
            self.service._market_live = None
            self.assertIn("reason", self.service.market_live())

    def test_daily_market_field_revocation_and_catalog_denial_clear_cached_values(self):
        day = "2026-12-16"
        info = {"max_date": day, "row_count": 1, "date_field": "trade_date"}
        self.api.rows.return_value = [{"trade_date": "20261216", "net_amount": 77,
                                       "buy_lg_amount": 30, "buy_elg_amount": 47}]
        self.now = at(16)
        self.rows["SHSZ"] = snapshot("SHSZ", at(15), net=77)
        for denied in ({"moneyflow_mkt_dc": dict(info, visible_fields=["trade_date"])},
                       UpstreamError(403, "dataset_forbidden", "no")):
            self.api.datasets.side_effect = [{"moneyflow_mkt_dc": info}, denied]
            self.assertTrue(self.service.refresh())
            self.assertEqual(self.service.market_live()["check"]["state"], "matched")
            self.service.refresh()
            self.assertNotIn("net", self.service.payloads["flow"]["market"])
            self.assertNotIn("dailyNet", self.service.market_live()["check"])
            self.assertEqual(self.cache.rows("flow:market"), [])
            restarted = DashboardService(self.api, self.cache)
            self.assertNotIn("net", restarted.payloads["flow"]["market"])

    def test_missing_boards_explain_old_batches_and_invalid_net(self):
        self.service._flow_codes += ("BK0003.DC",)
        self.rows["BK0002.DC"]["net_amount"] = None
        self.rows["BK0003.DC"] = snapshot("BK0003.DC", at(9, 45), batch=at(9, 45))
        self.api.realtime.side_effect = lambda dataset, codes: {
            "rows": [self.rows[c] for c in codes if c in self.rows],
            "last_failure": {"at": "2026-12-16T01:59:05.123456Z", "reason": "东财返回 HTTP 502"}}
        view = self.service.flow_live()
        self.assertEqual([r["reason"] for r in view["missingBoards"]], ["缺少有效主力净额", "只有其他批次的快照"])
        self.assertEqual(view["lastFailure"], {"at": "2026-12-16 09:59:05", "reason": "东财返回 HTTP 502"})

    def test_rotation_rejects_incomplete_days_and_caps_history(self):
        day = date(2026, 12, 15)
        earlier = list(industries("2022-01-01", value=0))
        previous = [r for i in range(243) for r in industries((day - timedelta(days=i+1)).isoformat(), value=i)]
        partial = list(industries(day.isoformat(), count=30))
        report = rotation_readings(earlier + previous + partial)
        self.assertIn(day.isoformat(), report["notice"])
        self.assertIsNone(report["items"][0]["amount_share_pct"])
        view = rotation_readings(earlier + previous + list(industries(day.isoformat())))
        self.assertEqual(view["items"][0]["amount_share_n"], 244)
        self.assertEqual(view["items"][0]["amount_share_pct"], round(700/244, 1))
        self.assertEqual(len(view["dates"]), 10)
        self.assertEqual(view["items"][1]["breadth"][-1], 0)
        self.assertIsNone(view["speed"])
        self.assertIn("reason", rotation_readings(partial))

    def test_new_permissions_are_optional_and_revoke_cached_rows(self):
        day = "2026-12-15"
        self.cache.replace_rows("flow:rotation", [(d, row["ind_code"], row) for d, row in industries(day)],
                                since=day, keep_from=day)
        self.service.catalog = {"sw_industry_rotation": {"max_date": day}}
        self.service.rebuild()
        self.assertEqual(self.service.payloads["flow"]["rotation"]["asOf"], day)
        self.assertIsNone(self.service.payloads["flow"]["latest"])
        self.api.datasets.return_value = {}
        self.service.refresh()
        restarted = DashboardService(self.api, self.cache)
        for service in (self.service, restarted):
            self.assertNotIn("items", service.payloads["flow"]["rotation"])
            self.assertIn("未获授权", service.payloads["flow"]["rotation"]["reason"])

    def test_same_day_partial_release_and_empty_tail(self):
        spec = next(s for s in FLOW_SPECS if s.key == "flow:etf")
        info = {"max_date": "2026-12-15", "row_count": 1}
        self.service.catalog = {spec.dataset: info}
        row = {"ts_code":"510300.SH","trade_date":"20261215","total_share":10000}
        self.api.rows.return_value = [row]
        self.service._sync(spec)
        self.api.rows.return_value = [row, dict(row, ts_code="159919.SZ")]
        info["row_count"] = 2
        self.service._sync(spec)
        self.assertEqual(len(self.cache.rows(spec.key)), 2)
        self.api.rows.return_value = []
        info["row_count"] = 3
        self.service._sync(spec)
        self.assertEqual(len(self.cache.rows(spec.key)), 2)

    def test_retained_rotation_history_rechecks_backfill_and_protects_complete_days(self):
        spec = next(s for s in FLOW_SPECS if s.key == "flow:rotation")
        days = ["2026-01-01", "2026-02-01", "2026-12-14", "2026-12-15"]
        info = {"max_date": days[-1], "min_date": days[0], "row_count": 93}
        self.service.catalog = {spec.dataset: info}
        def rows(dataset, *, start, end, **kw):
            return [dict(r, trade_date=d) for day in available
                    for d, r in industries(day, count=sample)
                    if start <= d.replace("-", "") <= (end or "99999999")]

        available, sample = [days[0], *days[2:]], 31
        self.api.rows.side_effect = rows
        self.service._sync(spec)
        self.assertEqual(self.cache.days(spec.key), available)
        available = days
        info["row_count"] = 124
        self.service._sync(spec)
        self.assertEqual(self.cache.days(spec.key), days)
        self.now += timedelta(hours=7)
        available, sample = [days[-1]], 1
        self.service._sync(spec)
        self.assertEqual(len(self.cache.rows(spec.key)), 124)
        self.api.rows.side_effect = UpstreamError(422, "invalid_query", "fields 包含未开放字段")
        self.now += timedelta(hours=7)
        self.service._sync(spec)
        self.assertEqual(self.cache.rows(spec.key), [])

    def test_optional_sw_table_requires_complete_same_batch_and_fresh_clock(self):
        roster = [{"code": str(i + 801000) + ".SI"} for i in range(31)]
        self.service.payloads["industry"] = {"items": roster}
        self.service._participation = True
        for item in roster:
            self.rows[item["code"]] = dict(snapshot(item["code"], self.now), amount_share=100/31,
                                            advancers=0, change_count=9)
        report = self.service.flow_live()
        self.assertEqual(len(report["participation"]["items"]), 31)
        self.assertEqual(self.api.realtime.call_count, 3)
        self.now += timedelta(minutes=5)
        self.assertNotIn("items", self.service.flow_live()["participation"])
        self.now -= timedelta(minutes=5)
        self.rows[roster[1]["code"]]["collected_at"] = at(9,59).isoformat()
        self.service._flow_live_at = -100
        self.assertIn("不完整", self.service.flow_live()["participation"]["reason"])

    def test_separate_endpoints_and_assets(self):
        app = create_dashboard(origin="https://view.example.test", api_url="https://api.example.test",
                               api_key="fixture", cache_path=":memory:", refresh_seconds=0)
        with TestClient(app, base_url="https://view.example.test") as browser:
            service = app.state.service
            with patch.object(service, "flow_live", return_value={"placeholder": True}) as read:
                self.assertNotIn("live", browser.get("/api/flow?part=daily").json())
                with patch.object(service, "market_live", return_value={"net": 0}) as market:
                    self.assertEqual(browser.get("/api/flow?part=market").json(), {"market": {"net": 0}})
                    market.assert_called_once()
                read.assert_not_called()
                self.assertEqual(set(browser.get("/api/flow?part=live").json()), {"live"})
            self.assertIn("资金与行业轮动", browser.get("/").text)
            for name in ("flow.css","flow.js","flow-etf.js","flow-etf.css"):
                self.assertEqual(browser.get("/assets/" + name).status_code, 200)
