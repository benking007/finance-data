"""Public market dashboard (serve-public dashboard).

The browser reads market prices directly. The server uses a dedicated public API account for
incrementally cached offline slices, headlines, sector flows and the legacy ``/api/live`` endpoint.
"""

from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
import re
from pathlib import Path
from threading import Event, Lock, Thread
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
import httpx

from . import dashboard_studies as studies
from .dashboard_calendars import read_calendars, sync_calendars
from .dashboard_data import (
    ANNUAL_DAYS, BOND_MONTHS, CHART_MONTHS, CREDIT_CURVES, INDUSTRY_FIELDS, MACRO_MONTHS,
    OFFLINE_DATASETS, POSITION_MONTHS, REALTIME_SOURCES, REPO_MONTHS, PublicApiClient, SeriesCache, SeriesSpec,
    UpstreamError, _number, deviation_block, holding_block, iso_day, months_before,
    now_text, portfolio, position_block, series_specs, spark, trend_block, volatility_block,
    within,
)
from .dashboard_etf import etf_flow
from .dashboard_etf_tracker import TRACKER_DATASETS, tracker_allowed, tracker_history, tracker_specs
from .dashboard_flow import (
    FLOW_DATASETS, FLOW_SPECS, FLOW_TAILS, FLOW_TOTAL_TOP, flow_block, live_participation, live_sector,
    MARKET_CODE, MARKET_DAILY, MARKET_DATASET, daily_market, live_market, market_state, rotation_readings,
    snapshot_state,
)
from .dashboard_industry import DEFAULT_WINDOW, METHOD as INDUSTRY_METHOD, WINDOWS as INDUSTRY_WINDOWS, industry_item
from .dashboard_market import crowding_calendar, daily_leader, due_dates, market_coverage, verified_crowding
from .dashboard_metals import build_metals, metal_specs
from .dashboard_news import DashboardNews, asset_headlines, focus_headlines
from .dashboard_tracker_backfill import DATASET as TRACKER_CURVE_DATASET, TrackerBackfill
from .dashboard_valuation import index_valuation, sync_index_samples
from .dashboard_readings import (dxy_change, month_context, paired_spread, portfolio_coverage, portfolio_waiting,
                                 reading)
from .public_license import LICENSE_PATH, MIT_PATH, dashboard_license_html, dashboard_mit_html
from .public_transport import matches_public_origin, public_authority
from .realtime_sector_flow import sector_flow_open


LOGGER = logging.getLogger(__name__)
ASSETS = Path(__file__).with_name("dashboard_static")
# The reviewed reference contains only numeric observations, instrument metadata and dates.
TRACKER_REFERENCE = json.loads((ASSETS / "tracker-snapshot.json").read_text(encoding="utf8"))
TRACKER_CODES = tuple(f"{item['code']}.{item['tcode'][:2].upper()}" for item in TRACKER_REFERENCE["items"])
TRACKER_SPECS = tracker_specs(TRACKER_CODES)
LIVE_SECONDS = 55
RETRY_LAGGING_SECONDS = 3600
# A later row for another code can advance the catalog before the selected close/rate arrives.
LATE_CODES = {"close:bond", "metal:effr", "study:target"}
HEAD_RECHECK_SECONDS = 86400
# Revisions to published values need not change max_date or row_count.
MACRO_RECHECK_SECONDS = 6 * 3600
MACRO_RECHECK_FIELDS = {
    "macro:cpi": "nt_yoy", "macro:ppi": "ppi_yoy", "macro:pmi": "pmi010000", "macro:m2": "m2_yoy",
    "yield:cn": "yield", "repo": "rate_pct", "dxy": "dxy", "fx:usdcnh": "bid_close",
    **{key: "yield_pct" for key, _, _ in CREDIT_CURVES},
}
# A daily series starts on the first session after the floor; within this many days it counts as complete.
HEAD_GRACE_DAYS = 31
# Cached days further apart than this are a hole (a backfill that landed after the cache was filled).
GAP_DAYS = 31
MAX_GAPS_PER_PROBE = 5
# A range that times out (503) is read again in windows of this many days, halved on each further
# timeout down to MIN_FETCH_WINDOW_DAYS. On 2026-12-14 production yc_cb timed out even for one year.
FETCH_WINDOW_DAYS = 366
MIN_FETCH_WINDOW_DAYS = 7
OPEN_END = "9999-12-31"
# Floor for a full-history series when the catalog gives no min_date.
FULL_HISTORY_FLOOR = "1990-01-01"
# Months before each series' latest day that a card's statistic covers; None is the series' full history.
WINDOW_MONTHS = {"chart": CHART_MONTHS, "position": POSITION_MONTHS, "volatility": None, "momentum": None,
                 "deviation": None, "index_pe": None, "industry_pe": INDUSTRY_WINDOWS[DEFAULT_WINDOW],
                 "crowding_monthly": None,
                 "bond": BOND_MONTHS, "repo": REPO_MONTHS, "macro": MACRO_MONTHS}
METAL_SPECS = metal_specs()
METAL_DATASETS = set(spec.dataset for spec in METAL_SPECS) - set(OFFLINE_DATASETS)
SERIES_DATASETS = {spec.key: spec.dataset for spec in [*series_specs(), *METAL_SPECS, *FLOW_SPECS, *TRACKER_SPECS]}
DEFAULT_REFRESH_SECONDS = 600
INDUSTRY_VERSION = 2
INDUSTRY_REPAIR_SECONDS = 6 * 3600
FLOW_LIVE_DATASET = "rt_sector_flow"
FLOW_LIVE_BATCH = 20
# Outside the A-share session the snapshot does not change, so it is re-read only every 10 minutes.
FLOW_IDLE_SECONDS = 600
SHANGHAI = timezone(timedelta(hours=8))
ASSET_META = [
    {"id": "sse", "name": "上证指数", "cls": "equity-cn", "unit": "", "dp": 2, "sub": None},
    {"id": "hs300", "name": "沪深300", "cls": "equity-cn", "unit": "", "dp": 2, "sub": None},
    {"id": "cyb", "name": "创业板指", "cls": "equity-cn", "unit": "", "dp": 2, "sub": None},
    {"id": "nasdaq", "name": "纳斯达克", "cls": "equity-us", "unit": "", "dp": 2, "sub": None},
    {"id": "spx", "name": "标普500", "cls": "equity-us", "unit": "", "dp": 2, "sub": None},
    {"id": "gold", "name": "黄金", "cls": "commodity", "unit": "美元/盎司", "dp": 2, "sub": "伦敦金"},
    {"id": "bond", "name": "中证全债", "cls": "bond", "unit": "", "dp": 2, "sub": "H11001"},
    {"id": "oil", "name": "原油", "cls": "commodity", "unit": "美元/桶", "dp": 2, "sub": "ICE布伦特连续"},
    {"id": "btc", "name": "比特币", "cls": "crypto", "unit": "美元", "dp": 0, "sub": "BTC/USD 指数"},
]
PORTFOLIO_WEIGHTS = {"bond": 0.5, **{asset: 0.5 / 6 for asset in ("sse", "hs300", "cyb", "nasdaq", "spx", "gold")}}
ASSET_SOURCES = {
    "sse": "index_daily", "hs300": "index_daily", "cyb": "index_daily", "bond": "index_daily",
    "nasdaq": "index_global", "spx": "index_global", "gold": "fx_daily",
    "oil": "global_asset_daily", "btc": "global_asset_daily",
}


def _round(value, digits=2):
    return None if value is None else round(value, digits)


def _compact(day):
    return day.replace("-", "")


def _month_label(day):
    return f"{day[:4]}年{int(day[5:7])}月"


def _public_error(error):
    # Older caches may still contain raw transport messages.
    if error and re.search(r"(?i)\bHTTP(?:/\d(?:\.\d)?)?\s*[45]\d{2}\b|https?://|(?:Timeout|ConnectError)\b", error):
        return "数据暂未更新"
    return error


class DashboardService:
    def __init__(self, client, cache, *, history_start=None, clock=time.time, today=None):
        self.client = client
        self.cache = cache
        self.history_start = history_start
        self.clock = clock
        self.today = today or (lambda: datetime.now(SHANGHAI).date())
        self.catalog = {}
        self._last_grants = cache.snapshot("reading_grants")
        self.refreshed_at = None
        self.refresh_error = None
        self._readings_revoked = False
        self._industry_error = None
        self.payloads = {}
        self._refresh_lock = Lock()
        self._live_lock = Lock()
        self._live = None
        self._live_at = 0.0
        self._flow_codes = ()
        self._flow_names = {}
        self._flow_roster_date = None
        self._participation = os.getenv("FINANCEDB_SW_PARTICIPATION_REALTIME", "").strip() == "1"
        self._flow_live = None
        self._flow_live_at = 0.0
        self._flow_lock = Lock()
        self._market_live = None
        self._market_live_at = 0.0
        self._market_lock = Lock()
        self.metal_news = DashboardNews(self)
        self.tracker_curves = None
        self.tracker_backfill = TrackerBackfill(cache, TRACKER_CODES)
        self._tracker_catalog_ok = False
        self._tracker_denied = set()
        self.study_denied = set()
        self.study_readings = {}
        self.rebuild()
        self._publish_tracker()

    # ------------------------------------------------------------ offline sync

    def refresh(self):
        if not self._refresh_lock.acquire(blocking=False):
            return False
        try:
            try:
                self.catalog = dict(self.client.datasets())
                self.refresh_error = None
            except (UpstreamError, httpx.HTTPError) as exc:
                self.refresh_error = str(exc)
                if isinstance(exc, UpstreamError) and exc.status in (401, 403):
                    self._readings_revoked = True
                    self._clear_market()
                    self._flow_live = None
                    self.study_readings = {}
                    self.study_denied.update(studies.INPUTS)
                    self._tracker_catalog_ok = False
                    self._deny_tracker(*TRACKER_DATASETS)
                elif isinstance(exc, UpstreamError) and exc.status == 422:
                    self.tracker_backfill.catalog(None)
                LOGGER.warning("dashboard catalog refresh failed: %s", exc)
                return False
            market = self.catalog.get(MARKET_DAILY.dataset)
            visible = (market or {}).get("visible_fields")
            if (market is not None and not market.get("date_field", True)
                    or visible is not None and not set(MARKET_DAILY.fields.split(",")).issubset(visible)
                    or market is None and (MARKET_DAILY.dataset in (self._last_grants or ())
                                           or self.cache.last_day(MARKET_DAILY.key))):
                self._clear_market()
            self.tracker_backfill.catalog(self.catalog.get(TRACKER_CURVE_DATASET))
            self._tracker_catalog_ok = True
            self.study_denied = {
                k for k, info in self.catalog.items() if k in studies.INPUTS and
                (not info.get("date_field", True) or (k in studies.CODE_REQUIRED and not info.get("code_field", True)))
            }
            for spec in (*studies.SPECS, *studies.feeds.FEEDS, *METAL_SPECS):
                if spec.dataset not in studies.INPUTS:
                    continue
                visible = self.catalog.get(spec.dataset, {}).get("visible_fields")
                if visible is not None and not set(spec.fields.split(",")).issubset(visible):
                    self.study_denied.add(spec.dataset)
            if "gold_reserves" in self.study_denied:
                self.payloads.pop("metals", None)
                self.cache.reset("metal:reserves", 1)
            previous = set(self._last_grants or ())
            if self.study_denied or (previous & studies.INPUTS) - self.catalog.keys():
                self.study_readings = {}
            self._tracker_denied.clear()
            for dataset in TRACKER_DATASETS:
                info = self.catalog.get(dataset)
                if info and not tracker_allowed(dataset, info):
                    self._deny_tracker(dataset)
            grants = sorted((set(OFFLINE_DATASETS) | METAL_DATASETS | FLOW_DATASETS | TRACKER_DATASETS | studies.DATASETS)
                            & (self.catalog.keys() - self._tracker_denied))
            if grants != self._last_grants:
                if set(self._last_grants or ()) - set(grants):
                    self._readings_revoked = True
                    self.payloads = {k: v for k, v in self.payloads.items() if k not in {"metals", "flow", "tracker"}}
                    self._flow_codes = ()
                    self._flow_live = None
                self._last_grants = grants
                self.cache.save_snapshot("reading_grants", grants)
            for spec in series_specs():
                self._sync(spec)
            self._sync_industry()
            sync_calendars(self.client, self.cache, self.catalog, self.today(), self.clock())
            sync_index_samples(self)
            self.refreshed_at = now_text()
            self.rebuild(sync_metals=True)
            # Delay optional histories until prices, existing flow and metals are published.
            for spec in FLOW_SPECS:
                if spec.dataset in self.catalog and spec.dataset not in self._tracker_denied:
                    fields = self.catalog[spec.dataset].get("visible_fields")
                    if spec.key == "flow:etf" and fields is not None and not set(spec.fields.split(",")).issubset(fields):
                        self.cache.reset(spec.key, spec.version)
                        continue
                    self._sync(spec)
            if "flow" not in self.payloads:
                self.payloads = {**self.payloads, "flow": self._flow()}
            self._publish_flow_extras()
            self._sync_studies()
            # Keep tracker backfills out of the other pages' first paint and out of browser requests.
            fields = self.catalog.get("etf_share_size", {}).get("visible_fields")
            for spec in tracker_specs(TRACKER_CODES, with_nav=fields is None or "nav" in fields):
                info = self.catalog.get(spec.dataset)
                if info and spec.dataset not in self._tracker_denied:
                    self._sync(spec)
            self._publish_tracker()
            self.tracker_backfill.sync(self.client, self.today(), self.clock())
            return True
        finally:
            self._refresh_lock.release()

    def _sync_studies(self):
        # Optional columns and dated archives must not delay the first paint of the main views.
        for spec in studies.SPECS:
            info = self.catalog.get(spec.dataset)
            if not info:
                continue
            if spec.dataset in self.study_denied:
                self.cache.reset(spec.key, spec.version)
                continue
            try:
                self._sync(spec)
            except Exception:
                LOGGER.exception("dashboard optional study sync failed: %s", spec.key)
        for spec in studies.feeds.FEEDS:
            studies.feeds.sync(self, spec, studies.INPUTS)
        results = {}
        for topic in studies.TOPICS:
            try:
                results[topic] = studies.readings(self, topic)
            except Exception:
                LOGGER.exception("dashboard study unavailable: %s", topic)
        self.study_readings = results

    def _publish_tracker(self):
        try:
            history = tracker_history(self, TRACKER_CODES)
        except Exception:
            LOGGER.exception("ETF tracker history unavailable")
            history = {"warnings": ["暂时无法读取 ETF 历史数据。"]}
        self.payloads = {**self.payloads, "tracker": history}

    def _deny_tracker(self, *datasets):
        if not self._tracker_catalog_ok:
            self.tracker_backfill.catalog(None)
        denied = set(datasets) - self._tracker_denied
        if not denied:
            return
        self._tracker_denied.update(denied)
        # Revoke the published values before clearing any of their cached inputs.
        # The flow tab shares the ETF balances but its other sections are independent.
        published = {k: v for k, v in self.payloads.items() if k != "tracker"}
        if "etf_share_size" in denied and "flow" in published:
            published["flow"] = {**published["flow"], "etf": {"asOf": None, "reason": "看板暂无 ETF 份额读取权限。"}}
        self.payloads = published
        if self._last_grants is not None:
            self._last_grants = sorted(set(self._last_grants) - denied)
            self.cache.save_snapshot("reading_grants", self._last_grants)
        for spec in (*TRACKER_SPECS, *FLOW_SPECS):
            if spec.dataset in denied:
                self.cache.reset(spec.key, spec.version)

    def _sync(self, spec):
        info = self.catalog.get(spec.dataset)
        now = self.clock()
        if info is None:
            self.cache.set_state(spec.key, attempted_at=now, seen_max=None, error="未授权或未开放")
            return
        if info.get("staggered"):
            # Table max_date only means at least one instrument reached that day.
            if info.get("coverage_pending") or info.get("coverage_unavailable"):
                reason = "暂时无法核对覆盖范围" if info.get("coverage_unavailable") else "正在核对覆盖范围"
                self.cache.set_state(spec.key, attempted_at=now, seen_max=None, error=reason)
                return
            latest = iso_day(info.get("complete_date"))
            if latest is None:
                self.cache.set_state(spec.key, attempted_at=now, seen_max=None,
                                     error="覆盖尚未完整，表级最新日期不能代表已更新")
                return
        else:
            latest = iso_day(info.get("max_date"))
        if latest is None:
            if spec.key in FLOW_TAILS and "date_field" in info and not info["date_field"]:
                self.cache.reset(spec.key, spec.version)
            self.cache.set_state(spec.key, attempted_at=now, seen_max=None, error="数据集暂无数据")
            return
        if (self.cache.state(spec.key).get("version") or 1) != spec.version:
            self.cache.reset(spec.key, spec.version)
        catalog_min = iso_day(info.get("min_date"))
        floor = self._floor(spec, latest, catalog_min)
        self.cache.prune(spec.key, floor)
        last = self.cache.last_day(spec.key)
        state = self.cache.state(spec.key)
        notice = info.get("dashboard_repair")
        revision = notice and notice["id"]
        pending = revision and (state.get("repair_id") != revision or state.get("repair_error") is not None)
        waiting = (pending and state.get("repair_id") == revision
                   and now - state["repair_checked_at"] < HEAD_RECHECK_SECONDS)
        if last is None:
            # A code the table does not carry yet (say, before its backfill) is asked again hourly or on a new max_date.
            if waiting or (not pending and state.get("head_floor") == floor and self._recently_seen(state, latest, now)):
                return
            try:
                self._fetch_range(spec, floor, None, floor=floor)
            except (UpstreamError, httpx.HTTPError) as exc:
                LOGGER.warning("dashboard sync %s failed: %s", spec.key, exc)
                if pending:
                    self.cache.apply_repair(spec.key, revision, checked_at=now, error=str(exc))
                self.cache.set_state(spec.key, attempted_at=now, seen_max=latest, error=str(exc))
                return
            if pending:
                # A cold start has already read the full retained history.
                self.cache.apply_repair(spec.key, revision, checked_at=now)
            self.cache.set_state(spec.key, attempted_at=now, seen_max=latest)
            self.cache.set_head(spec.key, floor=floor, catalog_min=catalog_min, checked_at=now)
            self.cache.set_gap(spec.key, checked_at=now, row_count=info.get("row_count"))
            return
        if not pending:
            self._fill_head(spec, floor, catalog_min, latest, now)
            if spec.key != "flow:rotation":
                self._fill_gaps(spec, floor, info.get("row_count"), latest, now)
        elif not waiting:
            # A prior receipt can be missing (offline, newly granted) or record a failed read.
            # Only a successful direct predecessor permits replaying just the latest change.
            if (notice.get("previous_id") and state.get("repair_id") == notice["previous_id"]
                    and state.get("repair_error") is None and not state.get("error")
                    and notice.get("change_start") and notice.get("change_end")):
                notice = {**notice, "start": notice["change_start"], "end": notice["change_end"]}
            checked_tail = self._sync_repair(spec, notice, floor, latest, now)
            if notice["start"] <= last:
                # A replay that also advanced this series can cover the entire tail.
                last = self.cache.last_day(spec.key)
                if spec.key in MACRO_RECHECK_FIELDS and checked_tail:
                    self.cache.set_state(spec.key, attempted_at=now, seen_max=latest)
        state = self.cache.state(spec.key)
        # News is keyed by item, not by day. Another run can append or correct today's
        # headlines without advancing max_date. Re-read only the rolling two-day tail.
        recheck_news = (spec.key == "news" and last == latest and not pending and
                        (info.get("row_count") != state.get("gap_row_count")
                         or now - (state.get("attempted_at") or 0) >= DEFAULT_REFRESH_SECONDS))
        # Backfills can fill any historical session without moving the newest date.
        # Only a changed catalog count, not a routine six-hour probe, re-reads the retained history.
        if (spec.key == "flow:rotation" and last == latest and not pending
                and info.get("row_count") != state.get("gap_row_count")):
            try:
                self._fetch_range(spec, floor, None, floor=floor)
            except (UpstreamError, httpx.HTTPError) as error:
                self.cache.set_state(spec.key, attempted_at=now, seen_max=latest, error=str(error))
                return
            self.cache.set_state(spec.key, attempted_at=now, seen_max=latest)
            self.cache.set_gap(spec.key, checked_at=now, row_count=info.get("row_count"))
            return
        # A balance sheet observation can predate a CPI revision while sharing the same table.
        recheck_tail = ((spec.key in FLOW_TAILS or spec.key == "study:fred") and last == latest and not pending and
                        (info.get("row_count") != state.get("gap_row_count") or
                         now - (state.get("attempted_at") or 0) >= MACRO_RECHECK_SECONDS))
        if last == latest and spec.key in MACRO_RECHECK_FIELDS:
            if not pending:
                self._recheck_macro_tail(spec, floor, latest, state, now)
            return
        retry_after = DEFAULT_REFRESH_SECONDS if spec.key in LATE_CODES else RETRY_LAGGING_SECONDS
        if not (recheck_news or recheck_tail) and (
                (last >= latest and not state.get("error")) or self._recently_seen(state, latest, now, retry_after)):
            return
        since = max(floor, (date.fromisoformat(last) - timedelta(days=spec.lookback_days)).isoformat())
        rows = self._fetch(spec, since, None, latest, now, replace_from=since, floor=floor)
        if (spec.key in {"news", "study:fred"} or spec.key in FLOW_TAILS) and rows is not None:
            self.cache.set_gap(spec.key, checked_at=now, row_count=info.get("row_count"))

    def _recheck_macro_tail(self, spec, floor, latest, state, now):
        """Bound both successful probes and failed retries across process restarts."""
        attempted = state.get("attempted_at")
        if (state.get("seen_max") == latest and attempted is not None
                and 0 <= now - attempted < MACRO_RECHECK_SECONDS):
            return
        first = max(floor, (date.fromisoformat(latest) - timedelta(days=spec.lookback_days)).isoformat())
        self._fetch(spec, first, latest, latest, now, replace_from=first, floor=floor)

    def _macro_updates(self, spec, rows, first, last, *, required_day=None):
        """A sparse update is not a deletion. Validate every day and tenor before replacing any rows."""
        field = MACRO_RECHECK_FIELDS[spec.key]
        fresh, seen = {}, set()
        for day, ident, row in rows:
            key = day, _number(row.get("curve_term"))
            if key in seen:
                raise UpstreamError(502, "duplicate_observation", "宏观复核返回重复读数")
            seen.add(key)
            value = _number(row.get(field))
            if value is not None and not isinstance(row[field], bool) and (
                    spec.key not in ("fx:usdcnh", "dxy") or value > 0):
                fresh[key] = (day, ident, row)
        if not fresh or (required_day and not any(day == required_day for day, _ in fresh)):
            raise UpstreamError(502, "missing_observation", "宏观复核未返回所需的有效读数")
        for day, row in self.cache.rows(spec.key):
            if first <= day <= last:
                # Providers may spell 3Y as either 3 or 3.0. Keep the stored key for additive repairs.
                key = day, _number(row.get("curve_term"))
                ident = "|".join(str(row.get(name)) for name in spec.ident)
                fresh[key] = (day, ident, fresh[key][2] if key in fresh else row)
        return list(fresh.values())

    def _sync_repair(self, spec, notice, floor, latest, now):
        """Replay a workbench correction and report whether it included the latest observation."""
        first, last = max(floor, notice["start"]), min(latest, notice["end"])
        rows = []
        if first <= last:
            try:
                # Keep the previous readings until every window for this series is available.
                for _, _, page in self._read_windows(spec, first, last, spec.window_days):
                    rows.extend(page)
                if spec.key in MACRO_RECHECK_FIELDS:
                    required = latest if spec.date_field == "month" and latest == last else None
                    rows = self._macro_updates(spec, rows, first, last, required_day=required)
            except (UpstreamError, httpx.HTTPError) as exc:
                LOGGER.warning("dashboard repair %s failed: %s", spec.key, exc)
                self.cache.apply_repair(spec.key, notice["id"], checked_at=now, error=str(exc))
                return False
        self.cache.apply_repair(spec.key, notice["id"], checked_at=now, rows=rows)
        return any(day == latest for day, _, _ in rows)

    @staticmethod
    def _recently_seen(state, latest, now, interval=RETRY_LAGGING_SECONDS):
        return (state.get("seen_max") == latest and not state.get("error")
                and now - (state.get("attempted_at") or 0) < interval)

    def _floor(self, spec, latest, catalog_min):
        """First day kept: ``keep_months`` before the series' latest day, or the table's ``min_date``
        for a full-history series. A configured ``history_start`` replaces both.
        """
        if spec.years is not None:
            return (self.today() - timedelta(days=round(365.25 * spec.years))).isoformat()
        if self.history_start:
            return self.history_start
        if spec.keep_months is None:
            return catalog_min or FULL_HISTORY_FLOOR
        return months_before(self.cache.last_day(spec.key) or latest, spec.keep_months)

    def _read(self, spec, start, end):
        try:
            return self._read_page_rows(spec, start, end)
        except UpstreamError as exc:
            denied = exc.status in (401, 403) or (exc.status == 422 and "未开放字段" in str(exc))
            if denied and (exc.status == 401 or spec.dataset in studies.INPUTS):
                self.study_readings = {}
                self.study_denied.update(studies.INPUTS if exc.status == 401 else {spec.dataset})
                if spec.key.startswith("study:"):
                    self.cache.reset(spec.key, spec.version)
            if denied and spec.dataset in TRACKER_DATASETS:
                if exc.status == 401:
                    self._tracker_catalog_ok = False
                    self._deny_tracker(*TRACKER_DATASETS)
                else:
                    self._deny_tracker(spec.dataset)
            elif spec.key == MARKET_DAILY.key and denied:
                self._clear_market()
            elif spec.key in FLOW_TAILS and denied:
                self.cache.reset(spec.key, spec.version)
                self.payloads = {k: v for k, v in self.payloads.items() if k != "flow"}
                if spec.key == "flow:industry":
                    self._flow_codes = ()
                    self._flow_live = None
            raise

    def _read_page_rows(self, spec, start, end):
        rows = []
        for row in self.client.rows(spec.dataset, code=spec.code, start=_compact(start),
                                    end=None if end is None else _compact(end), fields=spec.fields):
            if not isinstance(row, dict):
                raise UpstreamError(502, "invalid_row", "公开 API 返回的数据行格式无效")
            day = iso_day(row.get(spec.date_field))
            if day is None or day < start or (end and day > end) or (spec.keep and not spec.keep(row)):
                continue
            if spec.key == "close:bond" and (row.get("ts_code") != spec.code or (_number(row.get("close")) or 0) <= 0):
                continue
            if spec.key == "metal:effr" and _number(row.get("percent_rate")) is None:
                continue
            if spec.key == "study:target":
                low, high = _number(row.get("target_rate_from")), _number(row.get("target_rate_to"))
                if low is None or high is None or low > high:
                    continue
            rows.append((day, "|".join(str(row.get(name)) for name in spec.ident), row))
        return rows

    def _fetch(self, spec, start, end, latest, now, *, replace_from, floor):
        try:
            rows = self._read(spec, start, end)
            if spec.key.startswith("study:") and end is None and not rows:
                raise UpstreamError(502, "missing_study_tail", "专题读数未返回有效记录，保留上次数据")
            if (spec.key in FLOW_TAILS or spec.key.startswith("tracker:")) and end is None and not any(day >= latest for day, _, _ in rows):
                raise UpstreamError(502, "missing_flow_tail", "未读到目录最新日，保留上次数据")
            if spec.key == "news" and not any(day >= latest for day, _, _ in rows):
                raise UpstreamError(502, "missing_headlines", "快讯未返回目录最新日，保留原记录")
            if spec.key in MACRO_RECHECK_FIELDS:
                required = latest if end == latest or spec.date_field == "month" else None
                rows = self._macro_updates(spec, rows, start, end or OPEN_END, required_day=required)
        except (UpstreamError, httpx.HTTPError) as exc:
            LOGGER.warning("dashboard sync %s failed: %s", spec.key, exc)
            self.cache.set_state(spec.key, attempted_at=now, seen_max=latest, error=str(exc))
            return None
        if spec.key.startswith("study:") or (spec.key in LATE_CODES and end is None):
            self.cache.upsert_observations(spec.key, rows)
            self.cache.set_state(spec.key, attempted_at=now, seen_max=latest)
        elif end is None:
            if spec.key in FLOW_TAILS or spec.key.startswith("tracker:"):
                self.cache.replace_flow_days(spec.key, rows)
            else:
                self.cache.replace_rows(spec.key, rows, since=replace_from, keep_from=floor)
            self.cache.set_state(spec.key, attempted_at=now, seen_max=latest)
        else:
            self.cache.merge_rows(spec.key, rows, start=start, end=end, keep_from=floor)
            self.cache.set_state(spec.key, attempted_at=now, seen_max=latest)
        return rows

    def _windows(self, start, end, days=FETCH_WINDOW_DAYS):
        """Newest-first ranges of at most ``days`` covering ``start``..``end`` (``None`` stays open)."""
        last = date.fromisoformat(end) if end else max(self.today(), date.fromisoformat(start))
        first = date.fromisoformat(start)
        windows = []
        while last >= first:
            begin = max(first, last - timedelta(days=days - 1))
            windows.append((begin.isoformat(), last.isoformat()))
            last = begin - timedelta(days=1)
        if end is None:
            windows[0] = (windows[0][0], None)
        return windows

    def _fetch_range(self, spec, start, end, *, floor):
        """Merge ``start``..``end`` (``None``: up to the latest row) into the cache; raises when a read fails.

        One API query sorts its whole date range before returning each page, so a long range of a wide
        table (``yc_cb`` keeps every curve term) can outlast the API's query wait and come back as a 503.
        A spec with ``window_days`` is read in such windows from the start; any other range is tried
        whole first. A window that times out is split in half, down to ``MIN_FETCH_WINDOW_DAYS``. Windows
        go newest first and each is merged as it arrives, so a failed attempt still moves the first cached
        day back and the next one resumes there.
        """
        for first, last, rows in self._read_windows(spec, start, end, spec.window_days):
            if spec.key.startswith("study:"):
                self.cache.upsert_observations(spec.key, rows)
            elif spec.key in FLOW_TAILS or spec.key.startswith("tracker:"):
                self.cache.replace_flow_days(spec.key, rows)
            else:
                self.cache.merge_rows(spec.key, rows, start=first, end=last or OPEN_END, keep_from=floor)

    def _read_windows(self, spec, start, end, days):
        windows = self._windows(start, end, days) if days else [(start, end)]
        for first, last in windows:
            try:
                rows = self._read(spec, first, last)
            except UpstreamError as exc:
                if exc.status != 503 or len(self._windows(first, last, MIN_FETCH_WINDOW_DAYS)) < 2:
                    raise
                smaller = max(MIN_FETCH_WINDOW_DAYS, days // 2) if days else FETCH_WINDOW_DAYS
                yield from self._read_windows(spec, first, last, smaller)
                continue
            yield first, last, rows

    def _fill_head(self, spec, floor, catalog_min, latest, now):
        """Read history older than the cache once the platform has it (for example after a backfill).

        A probe reads everything between the floor and the first cached day. It runs when the history
        start moves, when the catalog's ``min_date`` changes, or at most once every
        ``HEAD_RECHECK_SECONDS`` while the cache still starts after the floor (a backfill of one code
        does not move the table's ``min_date``). A failed probe waits as long as an empty one; its error
        stays in ``head_error`` because the tail sync clears ``error``.
        """
        state = self.cache.state(spec.key)
        first = self.cache.first_day(spec.key)
        complete = (first is None or first <= (date.fromisoformat(floor) + timedelta(days=HEAD_GRACE_DAYS)).isoformat()
                    or (catalog_min is not None and catalog_min >= first))
        if complete:
            if state.get("head_floor") != floor or state.get("head_catalog_min") != catalog_min:
                self.cache.set_head(spec.key, floor=floor, catalog_min=catalog_min, checked_at=now)
            return
        moved = state.get("head_floor") != floor or state.get("head_catalog_min") != catalog_min
        if not moved and now - (state.get("head_checked_at") or 0) < HEAD_RECHECK_SECONDS:
            return
        end = (date.fromisoformat(first) - timedelta(days=1)).isoformat()
        try:
            self._fetch_range(spec, floor, end, floor=floor)
        except (UpstreamError, httpx.HTTPError) as exc:
            LOGGER.warning("dashboard head fill %s failed: %s", spec.key, exc)
            self.cache.set_head(spec.key, floor=floor, catalog_min=catalog_min, checked_at=now, error=str(exc))
            return
        self.cache.set_head(spec.key, floor=floor, catalog_min=catalog_min, checked_at=now)

    def gaps(self, key):
        """Holes longer than ``GAP_DAYS`` between cached days, as inclusive (first, last) missing days."""
        days = self.cache.days(key)
        found = []
        for before, after in zip(days, days[1:]):
            if (date.fromisoformat(after) - date.fromisoformat(before)).days > GAP_DAYS:
                found.append(((date.fromisoformat(before) + timedelta(days=1)).isoformat(),
                              (date.fromisoformat(after) - timedelta(days=1)).isoformat()))
        return found

    def _fill_gaps(self, spec, floor, row_count, latest, now):
        """Re-read holes inside the cache once the platform may have them.

        The tail sync only reads after the last cached day and ``_fill_head`` only before the first, so a
        range backfilled after the cache was filled would never be read. A probe runs at most every
        ``HEAD_RECHECK_SECONDS``, or after ``RETRY_LAGGING_SECONDS`` once the catalog's ``row_count`` moved.
        """
        if spec.years is not None:
            return
        holes = self.gaps(spec.key)
        if not holes:
            return
        state = self.cache.state(spec.key)
        waited = now - (state.get("gap_checked_at") or 0)
        moved = row_count is not None and row_count != state.get("gap_row_count")
        if waited < HEAD_RECHECK_SECONDS and not (moved and waited >= RETRY_LAGGING_SECONDS):
            return
        longest = sorted(holes, key=lambda hole: date.fromisoformat(hole[0]) - date.fromisoformat(hole[1]))
        longest = longest[:MAX_GAPS_PER_PROBE]
        error = None
        for first, last in sorted(longest):
            try:
                self._fetch_range(spec, first, last, floor=floor)
            except (UpstreamError, httpx.HTTPError) as exc:
                LOGGER.warning("dashboard gap fill %s failed: %s", spec.key, exc)
                error = str(exc)
                break
        self.cache.set_gap(spec.key, checked_at=now, row_count=row_count, error=error)

    def _industry_spec(self, code):
        return SeriesSpec(f"industry:{code}", "industry_peer_valuation", None, INDUSTRY_FIELDS, code=code,
                          keep=lambda row: row.get("level") == "L1", version=INDUSTRY_VERSION)

    def _sync_industry(self):
        info = self.catalog.get("industry_peer_valuation")
        latest = iso_day(info.get("max_date")) if info else None
        self._industry_error = None
        if not latest:
            self._industry_error = "申万行业估值暂无数据" if info else "暂未获授权读取申万行业估值"
            return
        now = self.clock()
        roster = self.cache.snapshot("industry_roster") or {}
        revision = (info.get("dashboard_repair") or {}).get("id")
        # A same-day correction or backfill need not change max_date. Read all L1 values for
        # the latest day together, so a refresh costs one request rather than 31.
        refresh_day = (roster.get("version") != INDUSTRY_VERSION or roster.get("max_date") != latest
                       or roster.get("row_count") != info.get("row_count")
                       or roster.get("revision") != revision
                       or now - roster["checked_at"] >= DEFAULT_REFRESH_SECONDS)
        if refresh_day:
            try:
                rows = {row["ind_code"]: row for row in self.client.rows(
                    "industry_peer_valuation", start=_compact(latest), end=_compact(latest), fields=INDUSTRY_FIELDS)
                    if row.get("level") == "L1" and row.get("ind_code") and iso_day(row.get("trade_date")) == latest}
            except (UpstreamError, httpx.HTTPError) as exc:
                LOGGER.warning("dashboard industry roster failed: %s", exc)
                self._industry_error = "未能读取行业估值，请核对公开 API 的版本、授权及数据状态"
                return
            names = {item["code"]: item["name"] for item in roster.get("items", [])}
            names.update({code: row.get("ind_name") or code for code, row in rows.items()})
            roster.update(version=INDUSTRY_VERSION, max_date=latest, revision=revision,
                          checked_at=now, row_count=info.get("row_count"),
                          items=[{"code": code, "name": name} for code, name in sorted(names.items())])
        if not roster["items"]:
            self._industry_error = "最新交易日暂无申万一级行业数据"
            return
        repair = (refresh_day and any(row.get("pe_ttm_valid_count") is not None for row in rows.values())
                  and ("repair_at" not in roster or now - roster["repair_at"] >= INDUSTRY_REPAIR_SECONDS))
        for item in roster["items"]:
            code = item["code"]
            spec = self._industry_spec(code)
            self._sync(spec)
            if not refresh_day:
                continue
            # Clear an absent day as well: keeping yesterday's multiples would mix dates.
            floor = self._floor(spec, latest, iso_day(info.get("min_date")))
            day_rows = [(latest, "", rows[code])] if code in rows else []
            self.cache.merge_rows(spec.key, day_rows, start=latest, end=latest, keep_from=floor)
            if repair and self.cache.state(spec.key).get("repair_error") is None:
                self._repair_industry(spec, floor, latest)
        if refresh_day:
            if repair:
                roster["repair_at"] = now
            self.cache.save_snapshot("industry_roster", roster)

    def _repair_industry(self, spec, floor, latest):
        """An in-place history rebuild fills new columns without changing row counts or dates."""
        legacy = [day for day, row in self.cache.rows(spec.key)
                  if day < latest and (row.get("pe_ttm_valid_count") is None or row.get("pb_valid_count") is None)]
        if legacy:
            try:
                self._fetch_range(spec, legacy[0], legacy[-1], floor=floor)
            except (UpstreamError, httpx.HTTPError) as exc:
                LOGGER.warning("dashboard industry history %s failed: %s", spec.key, exc)

    # ------------------------------------------------------------ payloads

    def _granted(self, dataset):
        # On restart honour the last successful catalog, including an explicitly empty one.
        if dataset in self._tracker_denied:
            return False
        if self.catalog:
            return dataset in self.catalog
        return bool(self._last_grants) and dataset in self._last_grants

    def _points(self, key, field):
        """Every cached point of a series; each card cuts its own window."""
        if key in SERIES_DATASETS and not self._granted(SERIES_DATASETS[key]):
            return []
        points = []
        for day, row in self.cache.rows(key):
            value = _number(row.get(field))
            if value is not None and (not points or points[-1][0] != day):
                points.append((day, value))
        return points

    def _missing_reason(self, key, dataset):
        state = self.cache.state(key)
        if not self._granted(dataset):
            if key in FLOW_TAILS and not self.catalog and self._last_grants is None:
                return f"正在核对 {dataset} 读取权限"
            return f"看板账号未获授权读取 {dataset}，请在开放站点「用户管理」勾选"
        if state.get("error"):
            return f"{dataset}：{_public_error(state['error'])}"
        return f"{dataset} 暂无数据"

    def _yields(self):
        terms = {2: [], 3: [], 10: []}
        if not self._granted("yc_cb"):
            return terms
        for day, row in self.cache.rows("yield:cn"):
            term, value = _number(row.get("curve_term")), _number(row.get("yield"))
            for key in terms:
                if term is not None and value is not None and abs(term - key) < 1e-9:
                    terms[key].append((day, value))
        return {key: within(points, BOND_MONTHS) for key, points in terms.items()}

    def _bond_reads(self):
        terms = self._yields()
        y10, y2, y3 = (dict(terms[key]) for key in (10, 2, 3))
        spread = paired_spread(y10, y2, "10 年国债", "2 年国债", BOND_MONTHS)
        credit = None
        for key, _curve, label in CREDIT_CURVES:
            yields = dict(self._points(key, "yield_pct"))
            credit = paired_spread(yields, y3, f"3 年 {label} 中票", "3 年国债", BOND_MONTHS, label=label)
            if credit:
                break
        return reading(sorted(y10.items()), BOND_MONTHS), spread, credit

    def _portfolio(self, series):
        # A revoked dataset must not be exposed via a saved result.
        if any(not self._granted(ASSET_SOURCES[key]) for key in PORTFOLIO_WEIGHTS):
            return None, "组合所需数据未全部授权"
        missing = [key for key in PORTFOLIO_WEIGHTS if not series.get(key)]
        names = [item["name"] for item in ASSET_META if item["id"] in missing]
        result = portfolio(series, PORTFOLIO_WEIGHTS)
        previous = self.cache.snapshot("portfolio_seven_v1")
        if result and (not previous or result["stats"]["date"] >= previous["stats"]["date"]):
            if result != previous:
                self.cache.save_snapshot("portfolio_seven_v1", result)
            return result, None
        reason = "缺少" + "、".join(names) + "的有效日线" if names else "七项资产可计算净值的交易日不足"
        if result:
            reason = "本次估值日早于上次结果"
        if not previous:
            return None, reason
        return dict(previous, stale=True, missing=missing, reason=reason), reason

    def rebuild(self, *, sync_metals=False):
        try:
            bonds = self._bond_reads()
            previous = self.payloads.get("flow", {})
            extras = {k: previous[k] for k in ("rotation", "etf", "market") if k in previous}
            self.payloads = {**self.payloads, "assets": self._assets(bonds), "macro": self._macro(bonds),
                             "industry": self._industry(), "flow": {**self._flow(), **extras}}
            if self.catalog and self.refresh_error is None:
                self._readings_revoked = False
            if not sync_metals:
                self._publish_flow_extras()
        except Exception:
            LOGGER.exception("dashboard rebuild failed")
        try:
            if sync_metals:
                for spec in METAL_SPECS:
                    if spec.dataset in self.catalog and spec.dataset not in self.study_denied:
                        self._sync(spec)
            self.payloads = {**self.payloads, "metals": build_metals(self)}
        except Exception:
            LOGGER.exception("metals dashboard rebuild failed")
            self.payloads = {k: v for k, v in self.payloads.items() if k != "metals"}

    def _assets(self, bonds=None):
        assets, series = [], {}
        y10, spread, credit = bonds or self._bond_reads()
        headlines = focus_headlines(self)
        news = asset_headlines(headlines, None if headlines else self._missing_reason("news", "sina_flash_news"))
        calendars = read_calendars(self.cache)
        history = {}
        for meta in ASSET_META:
            asset = meta["id"]
            field = "bid_close" if asset == "gold" else "close"
            history[asset] = [(day, price) for day, price in self._points(f"close:{asset}", field) if price > 0]
        new_york_today = datetime.fromtimestamp(self.clock(), ZoneInfo("America/New_York")).date()
        through = due_dates(history, calendars, self.today(), new_york_today=new_york_today)
        coverage = market_coverage(history, calendars, through)
        for meta in ASSET_META:
            asset = meta["id"]
            points = history[asset]
            if len(points) < 2:
                assets.append({**meta, "placeholder": True,
                               "reason": self._missing_reason(f"close:{asset}", ASSET_SOURCES[asset])})
                continue
            chart = within(points, CHART_MONTHS)
            series[asset] = chart
            day, price = points[-1]
            check = coverage[asset]
            item = {**meta, "price": round(price, 4), "date": day, "previousDate": points[-2][0],
                    "chgPct": round((price / points[-2][1] - 1) * 100, 2) if check["comparable"] else None,
                    "pos": position_block(points), "coverage": check, "trend": trend_block(points),
                    "vol": volatility_block(points) if check["volatilityReady"] else None,
                    "source": ASSET_SOURCES[asset]}
            item["spark"], item["sparkD"] = spark(chart)
            item["news"] = news[asset]
            if asset in ("sse", "hs300", "cyb"):
                item["val"] = index_valuation(self, asset, day)
            elif asset in ("nasdaq", "spx"):
                item["val"] = deviation_block(points) or {"type": "placeholder", "reason": "历史不足 3 年"}
            elif asset in ("gold", "oil", "btc"):
                item["val"] = holding_block(points)
            else:
                item["val"] = {"type": "bondsuite", "window": y10 and y10["window"], "start": y10 and y10["start"],
                               "yield": _round(y10 and y10["v"]), "yieldPct": y10 and y10["pct"],
                               "temp": None if not y10 or y10["pct"] is None else round(100 - y10["pct"], 1),
                               "spread": _round(spread and spread["v"], 1), "spreadPct": spread and spread["pct"],
                               "credit": _round(credit and credit["v"], 1), "creditPct": credit and credit["pct"],
                               "creditLabel": f"3Y {credit['label'] if credit else 'AAA'}中票−国债",
                               "date": y10 and y10["date"],
                               "readings": {"y10": y10, "spread": spread, "credit": credit}}
            if asset == "hs300":
                crowd = verified_crowding(self._points("crowding", "top_share"), crowding_calendar(history, calendars),
                                          market_day=through.get("SSE"))
                if crowd:
                    crowd["basis"] = "上交所日历与指数核对" if calendars.get("SSE") else "按 A 股指数收盘日核对"
                item["top5"] = crowd or {"placeholder": True,
                                         "reason": self._missing_reason("crowding", "a_turnover_concentration")}
            assets.append(item)
        live = [item for item in assets if not item.get("placeholder")]
        # Bitcoin also closes on weekends and holidays, so it does not move the as-of trading day.
        latest = max((item["date"] for item in live if item["cls"] != "crypto"), default=None)
        banner = daily_leader(series, coverage, latest)
        result, reason = self._portfolio(series)
        self._portfolio_coverage = portfolio_coverage(series, PORTFOLIO_WEIGHTS)
        notice = None
        if result and not result.get("stale"):
            # Do not equate a stock session with a scheduled bond or FX session.
            notice = portfolio_waiting(self._portfolio_coverage, result["stats"]["date"])
        return {"asOf": latest, "updatedAt": self.refreshed_at, "banner": banner, "assets": assets,
                "portfolio": result, "portfolioReason": reason, "portfolioNotice": notice}

    def dxy_comparison(self, points):
        if not points:
            return {}
        reported = next((_number(row.get("dxy_pct_chg")) for day, row in self.cache.rows("dxy")
                         if day == points[-1][0] and _number(row.get("dxy")) == points[-1][1]), None)
        return dxy_change(points, reported)

    def _macro_card(self, key, field, *, digits=2, months=MACRO_MONTHS, **meta):
        points = self._points(key, field)
        if key in ("fx:usdcnh", "dxy"):
            points = [(day, v) for day, v in points if v > 0]
        if not points:
            return {**meta, "placeholder": True, "reason": self._missing_reason(key, meta["dataset"])}
        card = reading(points, months, **meta)
        if key == "repo":
            card["rate"], card["prevRate"] = _round(card["v"], 4), _round(card["prev"], 4)
        card["v"] = round(card["v"], digits)
        card["prev"] = _round(card["prev"], digits)
        if meta.get("monthly"):
            card.update(month_context(within(points, months)))
            card["period"] = card["date"][:7]
            card["date"] = _month_label(card["date"])
        elif key == "dxy":
            card.update(self.dxy_comparison(points))
        elif key == "fx:usdcnh":
            card["chg"] = round((points[-1][1] / points[-2][1] - 1) * 100, 2) if len(points) > 1 else None
        elif key == "repo":
            card["deltaBp"] = round((points[-1][1] - points[-2][1]) * 100, 2) if len(points) > 1 else None
        return card

    def _macro(self, bonds=None):
        y10, spread, credit = bonds or self._bond_reads()
        cards = []

        def bond_card(read, *, key, digits, **meta):
            if read is None:
                return {**meta, "placeholder": True, "reason": self._missing_reason(key, meta["dataset"])}
            scale = 100 if meta["unit"] == "%" else 1
            change = (read["v"] - read["prev"]) * scale if read["prev"] is not None else None
            return {**meta, **read, "v": round(read["v"], digits), "prev": _round(read["prev"], digits),
                    "rate": _round(read["v"], 4 if scale == 100 else 2),
                    "prevRate": _round(read["prev"], 4 if scale == 100 else 2), "deltaBp": _round(change)}

        cards.append(bond_card(y10, id="y10", name="10Y国债收益率", unit="%", digits=2, key="yield:cn",
                               dataset="yc_cb", note="10 年期国债到期收益率", src="中债国债收益率曲线"))
        cards.append(bond_card(spread, id="spread", name="期限利差 10Y−2Y", unit="bp", digits=1, key="yield:cn",
                               dataset="yc_cb", note="同日 10 年减 2 年国债收益率", src="中债国债收益率曲线"))
        label = credit["label"] if credit else CREDIT_CURVES[0][2]
        fallback = "；AAA 曲线暂无数据，先用 AA+" if label != CREDIT_CURVES[0][2] else ""
        cards.append(bond_card(credit, id="credit", name=f"信用利差 3Y {label}中票−国债", unit="bp", digits=1,
                               key=CREDIT_CURVES[0][0], dataset="cn_credit_curve",
                               note=f"同日 3 年中票减 3 年国债收益率{fallback}", src="中债官网 · 中债国债曲线"))
        repo = self._macro_card("repo", "rate_pct", months=REPO_MONTHS, id="dr007", name="资金面 FDR007", unit="%",
                                dataset="cn_repo_fixing", src="中国货币网",
                                note="7 天银银间回购定盘利率")
        cards.append(repo)
        dxy = self._macro_card("dxy", "dxy", id="dxy", name="美元指数", unit="", dataset="usd_index_daily",
                               note="六个币种同日买入收盘价复算", src="FXCM 六币种复算", digits=4)
        cards.append(dxy)
        cnh = self._macro_card("fx:usdcnh", "bid_close", id="usdcnh", name="美元兑离岸人民币", unit="",
                               dataset="fx_daily", note="数值下降＝人民币升值", src="FXCM USD/CNH 买入收盘", digits=4,
                               inverse=True)
        cards.append(cnh)
        for key, field, card_id, name, unit, dataset, note, src in (
            ("macro:cpi", "nt_yoy", "cpi", "CPI 同比", "%", "cn_cpi", "居民消费价格同比变化", "国家统计局"),
            ("macro:ppi", "ppi_yoy", "ppi", "PPI 同比", "%", "cn_ppi", "工业生产者出厂价格同比变化", "国家统计局"),
            ("macro:pmi", "pmi010000", "pmi", "制造业PMI", "", "cn_pmi", "50 为荣枯线", "国家统计局"),
            ("macro:m2", "m2_yoy", "m2", "M2 同比", "%", "cn_m", "广义货币余额同比变化", "中国人民银行"),
        ):
            cards.append(self._macro_card(key, field, id=card_id, name=name, unit=unit, dataset=dataset, note=note,
                                          src=src, monthly=True))
        latest_month = max((card["period"] for card in cards if "period" in card), default=None)
        for card in cards:
            if "period" in card and card["period"] < latest_month:
                card["timingNote"] = f'本项数据到 {card["period"]}，其他月度指标最晚到 {latest_month}。'
        dated = [card["date"] for card in cards if not card.get("placeholder") and not card.get("monthly")]
        return {"asOf": max(dated, default=None), "updatedAt": self.refreshed_at, "cards": cards}

    def _industry(self):
        roster = self.cache.snapshot("industry_roster")
        if self._industry_error or not roster or roster.get("version") != INDUSTRY_VERSION:
            return {"asOf": None, "updatedAt": self.refreshed_at, "items": [], "placeholder": True,
                    "reason": self._industry_error or "正在同步申万一级行业估值"}
        day = roster["max_date"]
        items = [industry_item(entry, day, self.cache.rows(f"industry:{entry['code']}")) for entry in roster["items"]]
        items.sort(key=lambda item: (item["pct"] is None, -(item["pct"] or 0), item["code"]))
        return {"asOf": day, "updatedAt": self.refreshed_at, "items": items,
                "method": INDUSTRY_METHOD, "defaultWindow": DEFAULT_WINDOW,
                "ranked": sum(item["pct"] is not None for item in items)}

    def _clear_market(self):
        self.catalog.pop(MARKET_DAILY.dataset, None)
        if MARKET_DAILY.dataset in (self._last_grants or ()):
            self._last_grants = [key for key in self._last_grants if key != MARKET_DAILY.dataset]
            self.cache.save_snapshot("reading_grants", self._last_grants)
        self._market_live = None
        self.cache.reset(MARKET_DAILY.key, MARKET_DAILY.version)
        if "flow" in self.payloads:
            self.payloads["flow"] = {**self.payloads["flow"], "market": daily_market([], "看板账号未授权大盘日表")}

    def _publish_flow_extras(self):
        def allowed(key):
            return self.cache.rows(key) if self._granted(SERIES_DATASETS[key]) else []

        def etfs():
            return etf_flow(allowed("flow:etf"), self.cache.days("close:sse") if self._granted("index_daily") else [],
                            factor_rows=allowed("flow:etf_adj"),
                            calendar=read_calendars(self.cache).get("SSE") if self._granted("trade_cal") else None,
                            reason=self._missing_reason("flow:etf", "etf_share_size"))

        def market():
            # No successful catalog yet. Do not read the cache or report a revocation.
            if not self.catalog and self._last_grants is None:
                return {"reason": "正在核对大盘日表读取权限", "unavailable": False}
            if not self._granted(MARKET_DAILY.dataset):
                return daily_market([], "看板账号未授权大盘日表")
            return daily_market(self.cache.rows(MARKET_DAILY.key))

        build = {
            "market": market,
            "rotation": lambda: rotation_readings(allowed("flow:rotation"),
                                                 self._missing_reason("flow:rotation", "sw_industry_rotation")),
            "etf": etfs,
        }
        flow = dict(self.payloads.get("flow", {}))
        for key, render in build.items():
            try:
                flow[key] = render()
            except Exception:
                LOGGER.exception("flow section %s unavailable", key)
                flow[key] = {"reason": "本项数据暂不可用"}
        self.payloads = {**self.payloads, "flow": flow}

    def _flow(self):
        days = {}
        if not self._granted("moneyflow_ind_dc"):
            self._flow_codes = ()
            self._flow_live = None
            return {"latest": None, "month": None, "reason": self._missing_reason("flow:industry", "moneyflow_ind_dc")}
        for day, row in self.cache.rows("flow:industry"):
            net = _number(row.get("net_amount"))
            if net is not None:
                days.setdefault(day, {})[row.get("ts_code")] = {
                    "code": row.get("ts_code"), "name": row.get("name"), "net": net,
                    "pct": _round(_number(row.get("net_amount_rate"))), "chg": _round(_number(row.get("pct_change"))),
                    "close": _number(row.get("close"))}
        if not days:
            self._flow_codes = ()
            self._flow_live = None
            return {"latest": None, "month": None,
                    "reason": self._missing_reason("flow:industry", "moneyflow_ind_dc")}
        ordered_days = sorted(days)
        latest_day = ordered_days[-1]
        # rt_sector_flow stores Tushare-style codes (BK1032.DC) whatever form the daily rows use.
        names = {(code if code.endswith(".DC") else f"{code}.DC"): item["name"]
                 for code, item in days[latest_day].items() if code}
        codes = tuple(sorted(names))
        if self._flow_codes != codes or self._flow_roster_date != latest_day or self._flow_names != names:
            self._flow_live_at = 0
            self._flow_codes = codes
            self._flow_names = names
            self._flow_roster_date = latest_day
        month_days = ordered_days[-30:]
        # The month's price change runs from the close on the session before the window to the last close.
        before = days[ordered_days[-31]] if len(ordered_days) > 30 else {}
        totals = {}
        for day in month_days:
            for code, item in days[day].items():
                entry = totals.setdefault(code, {"code": code, "name": item["name"], "net": 0.0, "chg": None})
                entry["net"] += item["net"]
                entry["name"] = item["name"] or entry["name"]
        for code, entry in totals.items():
            base = (before.get(code) or {}).get("close")
            last = (days[latest_day].get(code) or {}).get("close")
            entry["chg"] = round((last / base - 1) * 100, 2) if base and last else None
        latest = [{key: value for key, value in item.items() if key != "close"} for item in days[latest_day].values()]
        return {"latest": flow_block(latest, top=FLOW_TOTAL_TOP, asOf=latest_day),
                "month": flow_block(list(totals.values()), asOf=latest_day, days=len(month_days),
                                    range=f"{month_days[0]} ~ {month_days[-1]}"),
                "updatedAt": self.refreshed_at}

    # ------------------------------------------------------------ realtime

    def market_live(self):
        """Never queue the two-market total behind paginated industry requests."""
        now = datetime.fromtimestamp(self.clock(), SHANGHAI)
        with self._market_lock:
            ttl = LIVE_SECONDS if sector_flow_open(now) else FLOW_IDLE_SECONDS
            if self._market_live is None or time.monotonic() - self._market_live_at >= ttl:
                self._market_live = live_market(self.client)
                self._market_live_at = time.monotonic()
            market = self._market_live
        return market_state(market, datetime.fromtimestamp(self.clock(), SHANGHAI),
                            self.cache.snapshot("market_calendar_v1:SSE") or {},
                            self.payloads.get("flow", {}).get("market"))

    def flow_live(self):
        now = datetime.fromtimestamp(self.clock(), SHANGHAI)
        calendar = self.cache.snapshot("market_calendar_v1:SSE") or {}
        cached = self._flow_live
        if not self._flow_lock.acquire(blocking=cached is None):
            return snapshot_state(cached, now, calendar)
        try:
            ttl = LIVE_SECONDS if sector_flow_open(now) else FLOW_IDLE_SECONDS
            if self._flow_live is None or time.monotonic() - self._flow_live_at >= ttl:
                fresh = self._read_flow_live()
                if self._participation:
                    rotation = self.payloads.get("flow", {}).get("rotation") or {}
                    roster = rotation.get("items") or self.payloads.get("industry", {}).get("items", [])
                    fresh["participation"] = live_participation(self.client, roster, now, calendar)
                self._flow_live = fresh
                self._flow_live_at = time.monotonic()
            return snapshot_state(self._flow_live or {"placeholder": True, "reason": "正在更新行业名单"},
                                  datetime.fromtimestamp(self.clock(), SHANGHAI), calendar)
        finally:
            self._flow_lock.release()

    def _read_flow_live(self):
        now = datetime.fromtimestamp(self.clock(), SHANGHAI)
        calendar = self.cache.snapshot("market_calendar_v1:SSE") or {}
        sector = live_sector(self.client, self._flow_codes, FLOW_LIVE_BATCH, now=now, calendar=calendar,
                             names=self._flow_names)
        if self._flow_codes and self._flow_roster_date:
            sector["rosterAsOf"] = self._flow_roster_date
        return sector

    def live(self):
        if not self._live_lock.acquire(blocking=self._live is None):
            return self._live
        try:
            if self._live is not None and time.monotonic() - self._live_at < LIVE_SECONDS:
                return self._live
            quotes, errors = {}, []
            for dataset, mapping in REALTIME_SOURCES.items():
                try:
                    body = self.client.realtime(dataset, list(mapping.values()))
                except (UpstreamError, httpx.HTTPError) as exc:
                    errors.append({"dataset": dataset, "message": "报价暂未更新"})
                    continue
                rows = {row.get("ts_code"): row for row in body.get("rows", [])}
                for asset, code in mapping.items():
                    row = rows.get(code)
                    if row is None:
                        continue
                    price = _number(row.get("close", row.get("current_price")))
                    prev = _number(row.get("pre_close", row.get("last_close")))
                    change = _number(row.get("change_percent"))
                    if change is None and price and prev:
                        change = (price / prev - 1) * 100
                    if price and price > 0:
                        quotes[asset] = {"p": round(price, 4), "c": _round(change),
                                         "t": row.get("source_time") or row.get("collected_at"),
                                         "stale": bool(row.get("stale"))}
            self._live = {"ts": now_text(), "quotes": quotes, "errors": errors}
            self._live_at = time.monotonic()
            return self._live
        finally:
            self._live_lock.release()

    def status(self):
        series = {}
        specs = [*series_specs(), *METAL_SPECS, *FLOW_SPECS, *TRACKER_SPECS, *studies.SPECS, *studies.feeds.FEEDS]
        roster = self.cache.snapshot("industry_roster") or {}
        specs.extend(self._industry_spec(item["code"]) for item in roster.get("items", []))
        for spec in specs:
            state = self.cache.state(spec.key)
            keeps = (f"rolling {spec.years} years" if spec.years is not None
                     else "full" if spec.keep_months is None else f"{spec.keep_months} months")
            if spec in studies.feeds.FEEDS and spec.dataset != studies.feeds.GOLD:
                past, future, _ = studies.feeds.WINDOWS[spec.dataset]
                keeps = f"-{past} to +{future} days"
            series[spec.key] = {"dataset": spec.dataset, "code": spec.code, "keep": keeps,
                                "last_success": state.get("last_success"),
                                "first_day": self.cache.first_day(spec.key),
                                "last_day": self.cache.last_day(spec.key), "error": _public_error(state.get("error")),
                                "head_checked_at": state.get("head_checked_at"),
                                "head_error": _public_error(state.get("head_error")),
                                "gap_checked_at": state.get("gap_checked_at"),
                                "gap_error": _public_error(state.get("gap_error")),
                                "repair_checked_at": state.get("repair_checked_at"),
                                "repair_error": _public_error(state.get("repair_error")),
                                "gaps": self.gaps(spec.key)[:MAX_GAPS_PER_PROBE]}
        return {"refreshed_at": self.refreshed_at, "refresh_error": _public_error(self.refresh_error),
                "portfolio": getattr(self, "_portfolio_coverage", None),
                "history_start": self.history_start, "windows": {**WINDOW_MONTHS, "industry_windows": INDUSTRY_WINDOWS},
                "datasets": {dataset: {"granted": dataset in self.catalog,
                                       "min_date": (self.catalog.get(dataset) or {}).get("min_date"),
                                       "max_date": (self.catalog.get(dataset) or {}).get("max_date")}
                             for dataset in OFFLINE_DATASETS},
                "trackerDatasets": {dataset: {"granted": self._granted(dataset) and dataset in self.catalog,
                                              "max_date": self.catalog.get(dataset, {}).get("max_date")}
                                    for dataset in sorted(TRACKER_DATASETS)} | {
                                        TRACKER_CURVE_DATASET: self.tracker_backfill.status(self.clock())},
                # This switch only controls the dashboard's optional local sampler.
                "trackerIntraday": self.tracker_curves is not None,
                "studyDatasets": {k: {"granted": k in self.catalog and k not in self.study_denied,
                                      "max_date": self.catalog.get(k, {}).get("max_date"),
                                      "error": _public_error(self.cache.state("study:" + k).get("error"))}
                                  for k in sorted(studies.INPUTS)},
                "flowDatasets": {dataset: {"granted": dataset in self.catalog,
                                           "max_date": (self.catalog.get(dataset) or {}).get("max_date")}
                                 for dataset in sorted(FLOW_DATASETS)},
                "swParticipationEnabled": self._participation,
                "metalDatasets": {dataset: {"granted": dataset in self.catalog,
                                             "max_date": (self.catalog.get(dataset) or {}).get("max_date")}
                                  for dataset in sorted(METAL_DATASETS)},
                "realtime": {**{dataset: list(codes.values()) for dataset, codes in REALTIME_SOURCES.items()},
                             FLOW_LIVE_DATASET: list(self._flow_codes), MARKET_DATASET: [MARKET_CODE]},
                "series": series}


def _env_number(env, name, default, low, high):
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = None
    if value is None or not low <= value <= high:
        raise ValueError(f"{name} 必须在 {low} 到 {high} 之间")
    return value


def _env_day(env, name, default):
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = date.fromisoformat(raw)
    except ValueError:
        value = None
    if value is None or not date(1990, 1, 1) <= value <= date.today():
        raise ValueError(f"{name} 必须是 1990-01-01 到今天之间的日期（YYYY-MM-DD）")
    return value.isoformat()


def dashboard_settings(env):
    api_key = (env.get("FINANCEDB_DASHBOARD_API_KEY") or "").strip()
    if not api_key:
        raise ValueError("请设置 FINANCEDB_DASHBOARD_API_KEY（看板专用账号的 API Key）")
    return {
        "api_key": api_key,
        "cache_path": (env.get("FINANCEDB_DASHBOARD_CACHE_PATH") or "").strip() or "data/dashboard-cache.sqlite3",
        "refresh_seconds": _env_number(env, "FINANCEDB_DASHBOARD_REFRESH_SECONDS", DEFAULT_REFRESH_SECONDS, 60, 86400),
        "request_interval": _env_number(env, "FINANCEDB_DASHBOARD_REQUEST_INTERVAL", 1.0, 0.1, 60),
        "history_start": _env_day(env, "FINANCEDB_DASHBOARD_HISTORY_START", None),
    }


def create_dashboard(*, origin, api_url, api_key, cache_path, preview=False, client=None,
                     refresh_seconds=DEFAULT_REFRESH_SECONDS, request_interval=1.0,
                     history_start=None):
    authority = public_authority(origin, preview)
    stop = Event()

    @asynccontextmanager
    async def lifespan(app):
        api = PublicApiClient(api_url, api_key, client=client, min_interval=request_interval)
        cache = SeriesCache(cache_path)
        service = DashboardService(api, cache, history_start=history_start)
        app.state.service = service
        worker = sampler = None
        if refresh_seconds > 0:
            if os.getenv("FINANCEDB_TRACKER_INTRADAY", "").strip() == "1":
                from .tracker_curves import TrackerCurves
                service.tracker_curves = TrackerCurves(api, cache, TRACKER_CODES)
                sampler = Thread(target=service.tracker_curves.run, args=(stop,), name="etf-progress", daemon=True)
                sampler.start()

            def loop():
                while not stop.is_set():
                    try:
                        service.refresh()
                    except Exception:
                        LOGGER.exception("dashboard refresh crashed")
                    stop.wait(refresh_seconds)

            worker = Thread(target=loop, name="dashboard-refresh", daemon=True)
            worker.start()
        try:
            yield
        finally:
            stop.set()
            if worker is not None:
                worker.join(timeout=5)
            if sampler is not None:
                sampler.join(timeout=5)
            if client is None:
                api.close()
            cache.close()

    app = FastAPI(title="行情看板", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan,
                  redirect_slashes=False)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        if not matches_public_origin(request, origin, authority):
            response = JSONResponse({"error_code": "invalid_transport", "message": "请使用配置的 HTTPS 看板地址"},
                                    status_code=400)
        elif request.method not in {"GET", "HEAD"}:
            response = JSONResponse({"error_code": "method_not_allowed", "message": "看板只接受 GET"},
                                    status_code=405)
        else:
            response = await call_next(request)
        path = request.url.path
        if path == "/assets/jin-frame.html":
            response.headers["Content-Security-Policy"] = (
                "sandbox allow-scripts; default-src 'none'; script-src 'self' https://res.huangjinjiage.com.cn/jin.js; "
                "frame-ancestors 'self'; base-uri 'none'; form-action 'none'")
        else:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                "connect-src 'self' https://qt.gtimg.cn; frame-src 'self'; object-src 'none'; base-uri 'none'; "
                "frame-ancestors 'none'; form-action 'none'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Request-ID"] = uuid4().hex
        response.headers.setdefault("Cache-Control", "public, max-age=300" if path.startswith("/assets/")
                                    else "no-store" if path.startswith("/api/") else "no-cache")
        return response

    @app.get("/healthz", include_in_schema=False)
    def health():
        return {"status": "ok"}

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(ASSETS / "index.html", media_type="text/html")

    @app.get(LICENSE_PATH, include_in_schema=False)
    def license_page():
        return HTMLResponse(dashboard_license_html())

    @app.get(MIT_PATH, include_in_schema=False)
    def mit_page():
        return HTMLResponse(dashboard_mit_html())

    @app.get("/assets/{name}", include_in_schema=False)
    def asset(name: str):
        shared = {"marked-18.4.4.umd.js": "text/javascript", "agent-markdown.js": "text/javascript",
                  "agent-markdown.css": "text/css"}
        if name in shared:
            return FileResponse(ASSETS.with_name("static") / name, media_type=shared[name])
        types = {"dashboard.css": "text/css", "dashboard.js": "text/javascript", "quotes.js": "text/javascript",
                 "assistant.css": "text/css", "assistant.js": "text/javascript",
                 "tracker.css": "text/css", "tracker-charts.css": "text/css",
                 "tracker-model.js": "text/javascript", "tracker.js": "text/javascript",
                 "tracker-info.js": "text/javascript", "tracker-flows.js": "text/javascript",
                 "tracker-insights.js": "text/javascript",
                 "tracker-charts.js": "text/javascript", "tracker-quotes.js": "text/javascript",
                 "flow.css": "text/css", "flow.js": "text/javascript",
                 "studies.css": "text/css", "studies.js": "text/javascript",
                 **{topic + ".css": "text/css" for topic in studies.TOPICS},
                 **{topic + ".js": "text/javascript" for topic in studies.TOPICS},
                 "flow-etf.css": "text/css", "flow-etf.js": "text/javascript",
                 "metals.css": "text/css", "metals.js": "text/javascript", "metals-news.js": "text/javascript",
                 "license.css": "text/css",
                 "jin-frame.html": "text/html", "jin-frame.js": "text/javascript"}
        if name not in types:
            return JSONResponse({"error_code": "not_found", "message": "资源不存在"}, status_code=404)
        return FileResponse(ASSETS / name, media_type=types[name])

    def payload(request, name):
        return request.app.state.service.payloads.get(name) or {"placeholder": True, "reason": "看板数据正在准备"}

    @app.get("/api/assets")
    def assets(request: Request):
        body = payload(request, "assets")
        if request.app.state.service.metal_news.blocked and body.get("assets"):
            denied = {"items": [], "reason": "看板暂时无权读取新浪快讯 sina_flash_news"}
            return {**body, "assets": [{**item, "news": denied} for item in body["assets"]]}
        return body

    @app.get("/api/macro")
    def macro(request: Request):
        return payload(request, "macro")

    @app.get("/api/metals")
    def metals(request: Request):
        body = payload(request, "metals")
        if request.app.state.service.metal_news.blocked:
            return {**body, "news": [], "newsReason": "看板暂时无权读取新浪快讯"}
        return body

    @app.get("/api/assets/news")
    def assets_news(request: Request):
        return request.app.state.service.metal_news.read("assets")

    @app.get("/api/metals/news")
    def metals_news(request: Request):
        return request.app.state.service.metal_news.read()

    @app.get("/api/industry")
    def industry(request: Request):
        return payload(request, "industry")

    @app.get("/api/flow")
    def flow(request: Request, part: str = "all"):
        if part == "market":
            return {"market": request.app.state.service.market_live()}
        if part == "live":
            return {"live": request.app.state.service.flow_live()}
        body = payload(request, "flow")
        if part == "daily":
            return body
        if body.get("placeholder"):
            return body
        return {**body, "live": {**request.app.state.service.flow_live(),
                                 "market": request.app.state.service.market_live()}}

    @app.get("/api/studies/{topic}/reference")
    def study_reference(topic: str):
        if topic not in studies.TOPICS:
            return JSONResponse({"error_code": "not_found"}, status_code=404)
        return FileResponse(ASSETS / (topic + ".json"), media_type="application/json")

    @app.get("/api/studies/{topic}")
    def study_current(topic: str, request: Request):
        if topic not in studies.TOPICS:
            return JSONResponse({"error_code": "not_found"}, status_code=404)
        return request.app.state.service.study_readings.get(topic, {})

    @app.get("/api/tracker")
    def tracker(request: Request):
        service = request.app.state.service
        sampled = service.tracker_curves.data() if service._tracker_catalog_ok and service.tracker_curves else {}
        return {"reference": TRACKER_REFERENCE, "history": service.payloads.get("tracker", {}),
                **service.tracker_backfill.payload(sampled, service.clock())}

    @app.get("/api/live")
    def live(request: Request):
        return request.app.state.service.live()

    @app.get("/api/status")
    def status(request: Request):
        return request.app.state.service.status()

    # Published dictionaries are replaced, not mutated, by refresh. Give a reader
    # cheap opaque validators without serializing every chart or exposing the catalog.
    version_lock = Lock()
    previous, rights = (), None
    revision = scope = None

    @app.get("/api/readings-version", include_in_schema=False)
    def readings_version(request: Request):
        nonlocal previous, rights, revision, scope
        service = request.app.state.service
        if service._readings_revoked:
            return JSONResponse({}, status_code=503)
        backfill = service.tracker_backfill
        published = service.payloads
        # Use only snapshots the regular dashboard has already published. A chat
        # turn must never start an upstream news refresh or a sector polling cycle.
        recent = {}
        calendar = service.cache.snapshot("market_calendar_v1:SSE") or {}
        now = datetime.fromtimestamp(service.clock(), SHANGHAI)
        market, sector = service._market_live, service._flow_live
        if market:
            recent["market"] = market_state(market, now, calendar, published.get("flow", {}).get("market"))
        if sector:
            recent["sector"] = snapshot_state(sector, now, calendar)
        if not service.metal_news.blocked and service.metal_news._cached:
            recent["news"] = service.metal_news._cached
        current = tuple(published.get(k) for k in ("assets", "macro", "metals", "industry", "flow", "tracker")) + (
            service.study_readings, backfill.curves,
            service.tracker_curves.data() if service.tracker_curves and service._tracker_catalog_ok else None,
        )
        grants = frozenset(service._last_grants or ())
        allowed = (grants, frozenset(service.study_denied),
                   service.metal_news.blocked, service._tracker_catalog_ok, backfill.info is not None,
                   bool(market and market.get("asOf")), bool(sector and sector.get("asOf")),
                   frozenset((k, tuple(v.get("visible_fields") or ())) for k, v in service.catalog.copy().items()
                             if k in grants))
        with version_lock:
            if allowed != rights:
                rights, scope = allowed, uuid4().hex
                revision = None
            if not revision or any(a is not b for a, b in zip(current, previous)):
                previous, revision = current, uuid4().hex
            return {"version": revision, "scope": scope, "recent": recent}

    return app
