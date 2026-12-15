from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sqlalchemy.exc import SQLAlchemyError

from financedb.catalog import load_profiles
from financedb.dashboard import DashboardService, HEAD_RECHECK_SECONDS, PORTFOLIO_WEIGHTS
from financedb.dashboard_data import PublicApiClient, SeriesCache, UpstreamError, portfolio, series_specs
from financedb.dashboard_repair import notify_dashboard
from financedb.public_query import PublicQuery
from financedb.storage import Store


REVISION = "a" * 32
FIRST, GAP, LAST = "2026-11-26", "2026-11-27", "2026-11-30"


def notice(first=GAP, last=GAP, revision=REVISION):
    return {"id": revision, "start": first, "end": last}


class RepairCatalogTest(unittest.TestCase):
    def test_change_projection_is_validated_and_never_exposes_untrusted_fields(self):
        store = Mock(read_only=False)
        store.dataset_count_summaries.return_value = {}
        api = self.enterContext(closing(PublicQuery(store, load_profiles(), b"x" * 32)))
        cumulative = notice(FIRST, LAST)
        changed = dict(cumulative, previous_id="b" * 32, change_start=GAP, change_end=GAP)
        spans = {
            "index_daily": dict(changed, message="private"),
            "index_global": dict(cumulative, change_start=GAP, change_end=GAP),
            "fx_daily": dict(changed, previous_id="private"),
            "yc_cb": dict(changed, change_start="2026-11-25"),
            "cn_m": dict(changed, change_end="2026-11-31"),
            "cn_pmi": dict(changed, previous_id=REVISION),
            "cn_cpi": dict(changed, change_end=FIRST),
            "cn_ppi": dict(changed, change_start="20261127"),
            "cn_repo_fixing": dict(changed, start="20261126"),
        }
        store.read_operation.return_value = {"datasets": spans, "private": "secret"}
        scope = SimpleNamespace(scopes=dict.fromkeys(spans), csv=False)
        result = {d["id"]: d.get("dashboard_repair") for d in api.datasets(scope)["datasets"]}
        self.assertEqual(result.pop("index_daily"), changed)
        self.assertEqual(result.pop("index_global"), spans["index_global"])
        self.assertIsNone(result.pop("cn_repo_fixing"))
        remaining = set(spans) - {"index_daily", "index_global", "cn_repo_fixing"}
        self.assertEqual(result, dict.fromkeys(remaining, cumulative))

    def test_notice_is_projected_by_dataset_and_date_access_and_invalidates_hot_rows(self):
        store = self.enterContext(closing(Store("sqlite://")))
        store.initialize()
        profiles = load_profiles()
        api = self.enterContext(closing(PublicQuery(store, profiles, b"x" * 32)))
        scope = SimpleNamespace(scopes={"index_daily": None, "index_global": ("ts_code",), "cn_m": None}, csv=False)
        row = {"ts_code": "000001.SH", "trade_date": "20261127", "close": "10"}
        store.apply_business_rows(profiles["index_daily"], [row])
        self.assertEqual(float(api.rows("index_daily", scope)["rows"][0]["close"]), 10)
        store.apply_business_rows(profiles["index_daily"], [dict(row, close="11")])
        spans = {name: {"start": GAP, "end": GAP, "log": "private"}
                 for name in ("index_daily", "index_global", "yc_cb")}
        spans["cn_m"] = notice(revision="b" * 32)
        store.write_operation("dashboard_repair_notice", {"id": REVISION, "secret": "private", "datasets": spans})
        with patch.object(store, "read_operation", wraps=store.read_operation) as read:
            listed = {item["id"]: item for item in api.datasets(scope)["datasets"]}
            api.datasets(scope)
            read.assert_called_once_with("dashboard_repair_notice")
        self.assertEqual(set(listed), {"index_daily", "index_global", "cn_m"})
        self.assertEqual(listed["cn_m"]["dashboard_repair"], spans["cn_m"])
        self.assertEqual(listed["index_daily"]["dashboard_repair"], notice())
        self.assertNotIn("dashboard_repair", listed["index_global"])
        self.assertNotIn("private", str(listed))
        self.assertEqual(api.dataset("index_daily", scope)["dashboard_repair"], notice())
        self.assertEqual(float(api.rows("index_daily", scope)["rows"][0]["close"]), 11)

    def test_missing_table_and_malformed_notices_do_not_break_catalog(self):
        store = Mock(read_only=False)
        store.dataset_count_summaries.return_value = {}
        scope = SimpleNamespace(scopes={"index_daily": None}, csv=False)
        api = self.enterContext(closing(PublicQuery(store, load_profiles(), b"x" * 32)))
        store.read_operation.side_effect = [
            SQLAlchemyError("no such table"), None,
            {"id": "private", "datasets": {"index_daily": {"start": GAP, "end": LAST}}},
            {"id": REVISION, "datasets": {"index_daily": {"start": "2026-02-30", "end": LAST}}},
        ]
        for i in range(4):
            with patch("financedb.public_query.monotonic", return_value=i * 400):
                self.assertNotIn("dashboard_repair", api.datasets(scope)["datasets"][0])


class DashboardRepairRefreshTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "cache.sqlite"
        self.now = 100000
        self.client = Mock()
        self.specs = {spec.key: spec for spec in series_specs()}

    def service(self, dataset, *, first=FIRST, last=LAST, **extra):
        service = DashboardService(self.client, SeriesCache(self.path), clock=lambda: self.now)
        self.addCleanup(service.cache.close)
        service.catalog = {dataset: {"min_date": first, "max_date": last, **extra}}
        return service

    def test_additive_repair_fills_one_day_corrects_another_preserves_later_rows_and_survives_restart(self):
        spec = self.specs["close:sse"]
        service = self.service(spec.dataset)
        self.client.rows.return_value = [{"trade_date": day, "close": 10} for day in (FIRST, LAST)]
        service._sync(spec)
        self.client.rows.reset_mock()
        service.catalog[spec.dataset]["dashboard_repair"] = notice(FIRST, GAP)
        self.client.rows.return_value = [{"trade_date": FIRST, "close": 11}, {"trade_date": GAP, "close": 12}]
        service._sync(spec)
        self.client.rows.assert_called_once_with(spec.dataset, code=spec.code, fields=spec.fields,
                                                 start="20261126", end="20261127")
        self.assertEqual(service._points(spec.key, "close"), [(FIRST, 11), (GAP, 12), (LAST, 10)])
        restarted = self.service(spec.dataset, dashboard_repair=notice(FIRST, GAP))
        restarted._sync(spec)
        self.assertEqual(self.client.rows.call_count, 1)
        restarted.catalog[spec.dataset]["dashboard_repair"] = notice(revision="b" * 32)
        self.client.rows.return_value = [{"trade_date": GAP, "close": 13}]
        restarted._sync(spec)
        self.assertEqual(restarted._points(spec.key, "close")[1], (GAP, 13))

    def test_direct_successor_reads_change_but_missed_revisions_replay_cumulative_bounds(self):
        spec = self.specs["close:sse"]
        service = self.service(spec.dataset, dashboard_repair=notice(FIRST, LAST))
        self.client.rows.return_value = [{"trade_date": day, "close": 10} for day in (FIRST, LAST)]
        service._sync(spec)
        for previous, revision, first, last in (("a", "b", "20261127", "20261127"),
                                                 ("c", "d", "20261126", "20261130")):
            self.client.rows.reset_mock()
            self.client.rows.return_value = [{"trade_date": FIRST, "close": 20}, {"trade_date": GAP, "close": 11}]
            update = dict(notice(FIRST, LAST, revision * 32), previous_id=previous * 32,
                          change_start=GAP, change_end=GAP)
            service = self.service(spec.dataset, dashboard_repair=update)
            service._sync(spec)
            service._sync(spec)
            self.client.rows.assert_called_once_with(spec.dataset, code=spec.code, fields=spec.fields,
                                                     start=first, end=last)
            self.assertEqual(service._points(spec.key, "close"),
                             [(FIRST, 10 if previous == "a" else 20), (GAP, 11), (LAST, 10)])
            self.assertEqual(service.catalog[spec.dataset]["dashboard_repair"]["start"], FIRST)

    def test_workbench_writes_twice_between_catalog_polls(self):
        spec = self.specs["close:sse"]
        scope = SimpleNamespace(scopes={spec.dataset: None}, csv=False)
        store = self.enterContext(closing(Store("sqlite://")))
        store.initialize()
        profiles = load_profiles()
        api = self.enterContext(closing(PublicQuery(store, profiles, b"x" * 32)))
        service = self.service(spec.dataset)
        self.client.rows.side_effect = lambda name, **kw: api.rows(name, scope, **kw)["rows"]

        def publish(day, close, revision):
            store.apply_business_rows(profiles[spec.dataset], [
                {"ts_code": spec.code, "trade_date": day.replace("-", ""), "close": str(close)}])
            notify_dashboard(store, {spec.dataset: notice(day, day, revision * 32)})

        def sync():
            service.catalog[spec.dataset] = api.datasets(scope)["datasets"][0]
            service._sync(spec)

        with patch("financedb.public_query.monotonic", return_value=1) as clock:
            publish(FIRST, 10, "a")
            publish(LAST, 11, "b")
            sync()
            self.client.rows.reset_mock()
            publish(GAP, 12, "c")
            publish(LAST, 13, "d")
            sync()  # Cached catalog cannot yet see either correction.
            self.client.rows.assert_not_called()
            clock.return_value = 302
            sync()
            self.client.rows.assert_called_once_with(spec.dataset, code=spec.code, fields=spec.fields,
                                                     start="20261126", end="20261130")
            self.assertEqual(service._points(spec.key, "close"), [(FIRST, 10), (GAP, 12), (LAST, 13)])
            publish(GAP, 14, "e")
            clock.return_value = 603
            sync()
            self.client.rows.assert_called_with(spec.dataset, code=spec.code, fields=spec.fields,
                                                start="20261127", end="20261127")
            self.assertEqual(service._points(spec.key, "close")[1], (GAP, 14))

    def test_failed_previous_revision_cannot_enable_incremental_replay(self):
        spec = self.specs["close:sse"]
        service = self.service(spec.dataset, dashboard_repair=notice(FIRST, LAST))
        service.cache.merge_rows(spec.key, [(LAST, "", {"close": 10})], start=FIRST, end=LAST, keep_from=FIRST)
        self.client.rows.side_effect = UpstreamError(500, "failure", "fixture")
        service._sync(spec)
        self.client.rows.reset_mock(side_effect=True)
        self.client.rows.return_value = [{"trade_date": FIRST, "close": 11}, {"trade_date": GAP, "close": 12}]
        update = dict(notice(FIRST, LAST, "b" * 32), previous_id=REVISION, change_start=GAP, change_end=GAP)
        service.catalog[spec.dataset]["dashboard_repair"] = update
        service._sync(spec)
        self.client.rows.assert_called_once_with(spec.dataset, code=spec.code, fields=spec.fields,
                                                 start="20261126", end="20261130")
        self.assertEqual(service._points(spec.key, "close"), [(FIRST, 11), (GAP, 12), (LAST, 10)])
        self.assertIsNone(service.cache.state(spec.key)["repair_error"])

    def test_repair_respects_retention_and_does_not_reread_cold_start(self):
        spec = self.specs["macro:m2"]
        service = self.service(spec.dataset, first="2000-01-01", last="2026-11-01",
                               dashboard_repair=notice("2020-01-01", "2026-11-01"))
        self.client.rows.return_value = [{"month": "202611", "m2_yoy": 7.1}]
        service._sync(spec)
        service._sync(spec)
        self.assertEqual(self.client.rows.call_count, 1)
        service.catalog[spec.dataset]["dashboard_repair"] = notice("2020-01-01", "2026-12-01", revision="c" * 32)
        service._sync(spec)
        self.client.rows.assert_called_with(spec.dataset, code=None, fields=spec.fields,
                                            start="20211101", end="20261101")

    def test_replay_including_the_latest_month_also_covers_the_tail(self):
        spec = self.specs["macro:m2"]
        service = self.service(spec.dataset, first="2026-10-01", last="2026-11-01",
                               dashboard_repair=notice("2026-10-01", "2026-11-30"))
        oct_row = {"month": "202610", "m2_yoy": 7.1}
        service.cache.merge_rows(spec.key, [("2026-10-01", "", oct_row)], start=FIRST, end=LAST, keep_from="2026-01-01")
        self.client.rows.return_value = [oct_row, {"month": "202611", "m2_yoy": 7.1}]
        service._sync(spec)
        self.assertEqual(service.cache.last_day(spec.key), "2026-11-01")
        self.assertEqual(self.client.rows.call_count, 1)

    def test_invalid_response_does_not_consume_a_repair(self):
        spec = self.specs["close:sse"]
        service = self.service(spec.dataset, dashboard_repair=notice())
        service.cache.merge_rows(spec.key, [(LAST, "", {"close": 10})], start=FIRST, end=LAST, keep_from=FIRST)
        service.client = PublicApiClient("https://fixture.example.test", "fixture", client=Mock(), min_interval=0)
        with patch.object(service.client, "get", return_value={}):
            service._sync(spec)
        self.assertIsNotNone(service.cache.state(spec.key)["repair_error"])
        self.assertEqual(service._points(spec.key, "close"), [(LAST, 10)])

    def test_failed_window_keeps_history_backs_off_and_retries_after_restart(self):
        spec = self.specs["yield:cn"]
        service = self.service(spec.dataset, first="2026-10-01", dashboard_repair=notice("2026-10-01", LAST))
        curve = {"trade_date": LAST, "curve_type": "0", "curve_term": 10, "yield": 1.5}
        service.cache.merge_rows(spec.key, [(LAST, "0|10", curve)], start=LAST, end=LAST, keep_from=FIRST)
        corrected = dict(curve, **{"yield": 1.6})
        self.client.rows.side_effect = [[corrected], UpstreamError(500, "failure", "fixture")]
        service._sync(spec)
        self.assertEqual(service.cache.rows(spec.key), [(LAST, curve)])
        self.assertEqual(service.status()["series"][spec.key]["repair_error"], "fixture")
        self.now += 600
        restarted = self.service(spec.dataset, first="2026-10-01", dashboard_repair=notice("2026-10-01", LAST))
        restarted._sync(spec)
        self.assertEqual(self.client.rows.call_count, 2)
        self.now += HEAD_RECHECK_SECONDS
        self.client.rows.side_effect = [[corrected], []]
        restarted._sync(spec)
        self.assertEqual(restarted.cache.rows(spec.key), [(LAST, corrected)])
        self.assertIsNone(restarted.status()["series"][spec.key]["repair_error"])
        for call in self.client.rows.call_args_list:
            first, last = date.fromisoformat(call.kwargs["start"]), date.fromisoformat(call.kwargs["end"])
            self.assertLess((last - first).days, 31)

    def test_industry_repair_updates_legacy_history_and_latest_without_catalog_date_change(self):
        dataset = "industry_peer_valuation"
        service = self.service(dataset)
        code = "801780.SI"
        rows = [{"trade_date": day, "level": "L1", "ind_code": code, "pe_ttm_aggregate": 10,
                 "pe_ttm_valid_count": 3, "pb_valid_count": 2} for day in (FIRST, LAST)]
        self.client.rows.side_effect = lambda *a, **kw: rows if kw.get("code") else [rows[-1]]
        service._sync_industry()
        service.catalog[dataset]["dashboard_repair"] = notice(FIRST, LAST)
        rows[0]["pe_ttm_aggregate"], rows[1]["pe_ttm_aggregate"] = 11, 12
        self.client.rows.reset_mock()
        service._sync_industry()
        service._sync_industry()
        self.assertEqual(self.client.rows.call_count, 2)
        self.assertEqual(service._points("industry:" + code, "pe_ttm_aggregate"), [(FIRST, 11), (LAST, 12)])

    def test_missing_series_never_changes_the_composition(self):
        days = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(31)]
        series = {k: [(day, 110 if k == "bond" and day == days[-1] else 100) for day in days]
                  for k in PORTFOLIO_WEIGHTS}
        self.assertEqual(portfolio(series, PORTFOLIO_WEIGHTS)["stats"]["nav"], 105)
        series["gold"].pop()
        self.assertEqual(portfolio(series, PORTFOLIO_WEIGHTS)["stats"]["date"], days[-2])
        del series["gold"]
        self.assertIsNone(portfolio(series, PORTFOLIO_WEIGHTS))
