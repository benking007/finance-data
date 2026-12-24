"""Market dashboard data: public API client, persistent series cache and indicator maths.

The dashboard never opens the business database. Every row comes from the public API with a
dedicated account, so dataset access is governed by the grants on the public website.
"""

from bisect import bisect_left, bisect_right
import calendar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import sqlite3
from statistics import fmean, pstdev
from threading import Lock
import time
from typing import Callable

import httpx

from .api_reference import API_KEY_HEADER


ANNUAL_DAYS = 244
DAILY_FIELDS = "ts_code,trade_date,close"
MAX_RETRY_AFTER_SECONDS = 60
# Windows in months before each series' latest day; ``None`` is every cached day (the series' full history).
CHART_MONTHS = 60
POSITION_MONTHS = 120
BOND_MONTHS = 24
REPO_MONTHS = 3
MACRO_MONTHS = 60
DEVIATION_YEARS = 3


class UpstreamError(RuntimeError):
    def __init__(self, status, code, message, *, retry_after=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True)
class SeriesSpec:
    """One cached slice of a public dataset.

    ``years`` keeps a short window rolling back from today (news, sector flow). Otherwise the cache
    keeps ``keep_months`` before the series' latest day, or the table's whole history when that is
    ``None``. ``keep`` drops rows the dashboard never reads (for example other curve terms) before
    they are stored. Raising ``version`` makes existing caches drop the series and read it again,
    for example after ``fields`` gained a column.
    """

    key: str
    dataset: str
    years: float | None
    fields: str
    code: str | None = None
    ident: tuple[str, ...] = ()
    keep: Callable[[dict], bool] | None = field(default=None, compare=False)
    date_field: str = "trade_date"
    lookback_days: int = 10
    keep_months: int | None = None
    # Days per request when reading history; wide tables need short ranges to answer within the API's wait.
    window_days: int | None = None
    version: int = 1


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def iso_day(value):
    """Normalise API dates (YYYYMMDD, YYYY-MM-DD, YYYYMM) to ISO text."""
    text = str(value or "").strip()
    digits = text.replace("-", "")
    if len(digits) == 8 and digits.isdigit():
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"
    if len(digits) == 6 and digits.isdigit():
        return f"{digits[:4]}-{digits[4:]}-01"
    return None


def _same_term(value, term):
    number = _number(value)
    return number is not None and abs(number - term) < 1e-9


def _curve_rows(*terms):
    return lambda row: str(row.get("curve_type")) == "0" and any(_same_term(row.get("curve_term"), t) for t in terms)


INDEX_CODES = {"sse": "000001.SH", "hs300": "000300.SH", "cyb": "399006.SZ", "bond": "H11001.CSI"}
GLOBAL_CODES = {"nasdaq": "IXIC", "spx": "SPX"}
GOLD_CODE = "XAUUSD.FXCM"
USDCNH_CODE = "USDCNH.FXCM"
GLOBAL_ASSET_CODES = {"oil": "OIL", "btc": "BTCUSD"}
# Preferred first: AA+ stands in until the AAA curve has been backfilled.
CREDIT_CURVES = (("credit:aaa", "mtn_aaa", "AAA"), ("credit:aaplus", "mtn_aaplus", "AA+"))
REPO_CODE = "FDR007"
# Sector flow shows the last 30 sessions and their price change from the close before them.
FLOW_YEARS = 0.15
FLOW_FIELDS = "trade_date,content_type,ts_code,name,pct_change,close,net_amount,net_amount_rate"
# yc_cb carries hundreds of curve terms a day and the API can only filter by ts_code, so a page sorts
# the whole requested range; a month answers within the API's query wait where a year does not.
CURVE_WINDOW_DAYS = 31
# News only shows the latest headlines per asset, so the cache keeps about a week.
NEWS_YEARS = 0.02
NEWS_FIELDS = "news_id,pub_date,pub_time,title,url"
NEWS_PER_ASSET = 3
# Matched against titles after the NEWS_NOISE phrases are taken out.
NEWS_KEYWORDS = {
    "sse": ("A股", "沪指", "上证", "沪深两市", "两市"),
    "hs300": ("A股", "沪深300", "沪深两市", "两市"),
    "cyb": ("创业板", "A股", "两市"),
    "nasdaq": ("美股", "纳指", "纳斯达克"),
    "spx": ("美股", "标普", "道指"),
    "gold": ("黄金", "金价"),
    "bond": ("国债", "债市", "降准", "降息", "LPR", "逆回购"),
    "oil": ("原油", "油价", "布伦特", "OPEC", "欧佩克"),
    "btc": ("比特币", "加密货币", "BTC"),
}
# Phrases that contain a keyword without being about the asset (the newspaper 上证报, the holiday 黄金周).
NEWS_NOISE = re.compile(r"上证报|上证e互动|黄金周|黄金时段|黄金时间|黄金期(?!货)|黄金赛道|[资基现租]金价", re.I)


def series_specs():
    specs = [SeriesSpec(f"close:{asset}", "index_daily", None, DAILY_FIELDS, code=code)
             for asset, code in INDEX_CODES.items()]
    specs += [SeriesSpec(f"close:{asset}", "index_global", None, DAILY_FIELDS, code=code)
              for asset, code in GLOBAL_CODES.items()]
    specs += [SeriesSpec(f"close:{asset}", "global_asset_daily", None, "ts_code,trade_date,close", code=code)
              for asset, code in GLOBAL_ASSET_CODES.items()]
    specs += [
        SeriesSpec("close:gold", "fx_daily", None, "ts_code,trade_date,bid_close", code=GOLD_CODE),
        SeriesSpec("fx:usdcnh", "fx_daily", None, "ts_code,trade_date,bid_close", code=USDCNH_CODE,
                   keep_months=MACRO_MONTHS),
        SeriesSpec("dxy", "usd_index_daily", None, "trade_date,dxy,dxy_pct_chg", keep_months=MACRO_MONTHS),
        SeriesSpec("yield:cn", "yc_cb", None, "trade_date,ts_code,curve_type,curve_term,yield", code="1001.CB",
                   ident=("curve_type", "curve_term"), keep=_curve_rows(2, 3, 10), keep_months=BOND_MONTHS,
                   window_days=CURVE_WINDOW_DAYS),
        *(SeriesSpec(key, "cn_credit_curve", None, "curve_id,trade_date,term,yield_pct", code=curve,
                     ident=("term",), keep=lambda row: _same_term(row.get("term"), 3), keep_months=BOND_MONTHS)
          for key, curve, _label in CREDIT_CURVES),
        SeriesSpec("repo", "cn_repo_fixing", None, "rate_code,trade_date,rate_pct", code=REPO_CODE,
                   keep_months=REPO_MONTHS),
        SeriesSpec("macro:cpi", "cn_cpi", None, "month,nt_yoy", date_field="month", lookback_days=200,
                   keep_months=MACRO_MONTHS),
        SeriesSpec("macro:ppi", "cn_ppi", None, "month,ppi_yoy", date_field="month", lookback_days=200,
                   keep_months=MACRO_MONTHS),
        SeriesSpec("macro:pmi", "cn_pmi", None, "month,pmi010000", date_field="month", lookback_days=200,
                   keep_months=MACRO_MONTHS),
        SeriesSpec("macro:m2", "cn_m", None, "month,m2_yoy", date_field="month", lookback_days=200,
                   keep_months=MACRO_MONTHS),
        SeriesSpec("flow:industry", "moneyflow_ind_dc", FLOW_YEARS, FLOW_FIELDS, ident=("ts_code",),
                   keep=lambda row: row.get("content_type") == "行业", lookback_days=3, version=2),
    ]
    # The SSE valuation card shows the CSI 300 equal-weight PE as a proxy, so SSE needs no PE series.
    for asset in ("hs300", "cyb"):
        specs += [SeriesSpec(f"ewpe:{asset}", "index_ew_pe", None, "ts_code,trade_date,pe_ttm_ew", code=INDEX_CODES[asset]),
                  SeriesSpec(f"pe:{asset}", "index_dailybasic", None, "ts_code,trade_date,pe_ttm", code=INDEX_CODES[asset])]
    specs.append(SeriesSpec("crowding", "a_turnover_concentration", None, "trade_date,top_share"))
    specs.append(SeriesSpec("news", "sina_flash_news", NEWS_YEARS, NEWS_FIELDS, ident=("news_id",),
                            date_field="pub_date", lookback_days=1))
    return specs


INDUSTRY_FIELDS = ("trade_date,level,ind_code,ind_name,n_constituents,n_members,"
                   "pe_ttm_aggregate,pe_ttm_valid_count,pe_median,pe_count,pb_aggregate,pb_valid_count")
OFFLINE_DATASETS = tuple(dict.fromkeys(
    [spec.dataset for spec in series_specs()] + ["industry_peer_valuation"]))
REALTIME_SOURCES = {
    "rt_idx_k": {"sse": "000001.SH", "hs300": "000300.SH", "cyb": "399006.SZ"},
    "rt_global_idx": {"nasdaq": "IXIC", "spx": "SPX"},
    "rt_precious": {"gold": "XAUUSD"},
    "rt_global_quote": {"oil": "OIL", "btc": "BTCUSD"},
}


class PublicApiClient:
    """Read-only client for the public data API, paced below the account's per-minute limit."""

    def __init__(self, base_url, api_key, *, client=None, min_interval=1.0, sleep=time.sleep, clock=time.monotonic):
        if not api_key:
            raise ValueError("请设置 FINANCEDB_DASHBOARD_API_KEY（看板专用账号的 API Key）")
        self.client = client or httpx.Client(base_url=base_url.rstrip("/"), timeout=20, follow_redirects=False)
        self.headers = {API_KEY_HEADER: api_key, "Accept": "application/json"}
        self.min_interval = min_interval
        self.sleep = sleep
        self.clock = clock
        self._next = 0.0
        self._lock = Lock()
        self.requests = 0

    def close(self):
        self.client.close()

    def _pace(self):
        with self._lock:
            now = self.clock()
            wait = self._next - now
            self._next = max(now, self._next) + self.min_interval
        if wait > 0:
            self.sleep(wait)

    def get(self, path, params=None, *, paced=True):
        for attempt in range(3):
            if paced:
                self._pace()
            self.requests += 1
            response = self.client.get(path, params=params, headers=self.headers)
            if response.status_code == 429 and attempt < 2:
                retry = _number(response.headers.get("Retry-After")) or 1
                if retry > MAX_RETRY_AFTER_SECONDS:
                    break
                self.sleep(retry)
                continue
            break
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code != 200:
            raise UpstreamError(response.status_code, body.get("error_code", "upstream_error"),
                                body.get("message") or f"公开 API 返回 HTTP {response.status_code}")
        return body

    def datasets(self):
        return {item["id"]: item for item in self.get("/v1/datasets").get("datasets", [])}

    def latest_headlines(self):
        """One bounded request. The news poller handles 429s without sleeping in a web worker."""
        self.requests += 1
        response = self.client.get("/v1/datasets/sina_flash_news/latest", headers=self.headers, timeout=6)
        if response.status_code != 200:
            raise UpstreamError(response.status_code, "headlines_unavailable", "暂时无法读取快讯",
                                retry_after=_number(response.headers.get("Retry-After")))
        return response.json()

    def rows(self, dataset, *, code=None, start=None, end=None, fields=None):
        params = {"limit": 1000}
        for name, value in (("code", code), ("start", start), ("end", end), ("fields", fields)):
            if value is not None:
                params[name] = value
        cursor = None
        while True:
            page = self.get(f"/v1/datasets/{dataset}/rows", {**params, **({"cursor": cursor} if cursor else {})})
            if not isinstance(page, dict) or not isinstance(page.get("rows"), list):
                raise UpstreamError(502, "invalid_page", "公开 API 未返回数据行列表")
            yield from page["rows"]
            cursor = page.get("next_cursor")
            if not cursor:
                return

    def realtime(self, dataset, codes):
        return self.get(f"/v1/realtime/{dataset}", {"codes": ",".join(codes)}, paced=False)


STATE_COLUMNS = {"last_success": "REAL", "head_floor": "TEXT", "head_catalog_min": "TEXT", "head_checked_at": "REAL", "head_error": "TEXT",
                 "gap_checked_at": "REAL", "gap_row_count": "INTEGER", "gap_error": "TEXT", "version": "INTEGER",
                 "repair_id": "TEXT", "repair_checked_at": "REAL", "repair_error": "TEXT"}


class SeriesCache:
    """Local SQLite copy of the slices the dashboard reads. It holds public API rows only."""

    def __init__(self, path):
        self.path = Path(path).expanduser()
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        with self._lock, self.db:
            self.db.execute("PRAGMA journal_mode=WAL") if str(path) != ":memory:" else None
            self.db.execute("""CREATE TABLE IF NOT EXISTS series_rows (
                series TEXT NOT NULL, day TEXT NOT NULL, ident TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY (series, day, ident))""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS series_state (
                series TEXT PRIMARY KEY, attempted_at REAL, seen_max TEXT, error TEXT)""")
            present = {row[1] for row in self.db.execute("PRAGMA table_info(series_state)")}
            for column, kind in STATE_COLUMNS.items():
                if column not in present:
                    self.db.execute(f"ALTER TABLE series_state ADD COLUMN {column} {kind}")
            self.db.execute("CREATE TABLE IF NOT EXISTS snapshots (name TEXT PRIMARY KEY, payload TEXT NOT NULL)")

    def close(self):
        self.db.close()

    @staticmethod
    def _encoded(series, rows):
        return [(series, day, ident, json.dumps(row, ensure_ascii=False)) for day, ident, row in rows]

    def replace_rows(self, series, rows, *, since, keep_from):
        with self._lock, self.db:
            self.db.execute("DELETE FROM series_rows WHERE series = ? AND (day >= ? OR day < ?)",
                            (series, since, keep_from))
            self.db.executemany("INSERT OR REPLACE INTO series_rows VALUES (?, ?, ?, ?)", self._encoded(series, rows))

    def upsert_observations(self, series, rows):
        """Apply only returned (date, identifier) pairs for independently released series."""
        with self._lock, self.db:
            self.db.executemany("INSERT OR REPLACE INTO series_rows VALUES (?, ?, ?, ?)", self._encoded(series, rows))

    def replace_flow_days(self, series, rows):
        """Replace individual snapshots atomically. A partial poll must not erase an earlier complete batch."""
        dates = {}
        for day, ident, _ in rows:
            dates.setdefault(day, set()).add(ident)
        if not dates:
            return
        with self._lock, self.db:
            previous = self.db.execute(
                "SELECT day, COUNT(*) FROM series_rows WHERE series = ? AND day BETWEEN ? AND ? GROUP BY day",
                (series, min(dates), max(dates))).fetchall()
            for day, size in previous:
                if day in dates and len(dates[day]) < size:
                    del dates[day]
            self.db.executemany("DELETE FROM series_rows WHERE series = ? AND day = ?",
                                [(series, day) for day in dates])
            self.db.executemany("INSERT OR REPLACE INTO series_rows VALUES (?, ?, ?, ?)",
                                self._encoded(series, (row for row in rows if row[0] in dates)))

    def merge_rows(self, series, rows, *, start, end, keep_from):
        """Replace the cached rows dated ``start``..``end`` (inclusive), leaving later rows alone."""
        with self._lock, self.db:
            self.db.execute("DELETE FROM series_rows WHERE series = ? AND ((day >= ? AND day <= ?) OR day < ?)",
                            (series, start, end, keep_from))
            self.db.executemany("INSERT OR REPLACE INTO series_rows VALUES (?, ?, ?, ?)", self._encoded(series, rows))

    def reset(self, series, version):
        """Forget a series whose spec changed shape, so the next sync reads it again from scratch."""
        with self._lock, self.db:
            self.db.execute("DELETE FROM series_rows WHERE series = ?", (series,))
            self.db.execute("DELETE FROM series_state WHERE series = ?", (series,))
            self.db.execute("INSERT INTO series_state (series, version) VALUES (?, ?)", (series, version))

    def prune(self, series, keep_from):
        with self._lock, self.db:
            self.db.execute("DELETE FROM series_rows WHERE series = ? AND day < ?", (series, keep_from))

    def first_day(self, series):
        with self._lock:
            return self.db.execute("SELECT MIN(day) FROM series_rows WHERE series = ?", (series,)).fetchone()[0]

    def days(self, series):
        with self._lock:
            found = self.db.execute("SELECT DISTINCT day FROM series_rows WHERE series = ? ORDER BY day",
                                    (series,)).fetchall()
        return [day for (day,) in found]

    def rows(self, series):
        with self._lock:
            found = self.db.execute("SELECT day, payload FROM series_rows WHERE series = ? ORDER BY day, ident",
                                    (series,)).fetchall()
        return [(day, json.loads(payload)) for day, payload in found]

    def last_day(self, series):
        with self._lock:
            return self.db.execute("SELECT MAX(day) FROM series_rows WHERE series = ?", (series,)).fetchone()[0]

    def state(self, series):
        names = ("attempted_at", "seen_max", "error", *STATE_COLUMNS)
        with self._lock:
            row = self.db.execute(f"SELECT {', '.join(names)} FROM series_state WHERE series = ?",
                                  (series,)).fetchone()
        return dict(zip(names, row)) if row else {}

    def set_state(self, series, *, attempted_at, seen_max, error=None):
        with self._lock, self.db:
            self.db.execute("INSERT INTO series_state (series, attempted_at, seen_max, error, last_success) "
                            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(series) DO UPDATE SET "
                            "last_success = coalesce(excluded.last_success, series_state.last_success), "
                            "attempted_at = excluded.attempted_at, seen_max = excluded.seen_max, error = excluded.error",
                            (series, attempted_at, seen_max, error, None if error else attempted_at))

    def set_head(self, series, *, floor, catalog_min, checked_at, error=None):
        """Remember how far back the cache was last filled, what the catalog said then and why it failed."""
        with self._lock, self.db:
            self.db.execute("INSERT INTO series_state (series, head_floor, head_catalog_min, head_checked_at, head_error) "
                            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(series) DO UPDATE SET head_floor = excluded.head_floor, "
                            "head_catalog_min = excluded.head_catalog_min, head_checked_at = excluded.head_checked_at, "
                            "head_error = excluded.head_error", (series, floor, catalog_min, checked_at, error))

    def set_gap(self, series, *, checked_at, row_count, error=None):
        """Remember when interior gaps were last probed, the table's catalog row count then and any error."""
        with self._lock, self.db:
            self.db.execute("INSERT INTO series_state (series, gap_checked_at, gap_row_count, gap_error) "
                            "VALUES (?, ?, ?, ?) ON CONFLICT(series) DO UPDATE SET "
                            "gap_checked_at = excluded.gap_checked_at, gap_row_count = excluded.gap_row_count, "
                            "gap_error = excluded.gap_error", (series, checked_at, row_count, error))

    def apply_repair(self, series, revision, *, checked_at, rows=(), error=None):
        """Commit an additive correction and its receipt together. A failed read preserves all old rows."""
        with self._lock, self.db:
            if error is None:
                self.db.executemany("INSERT OR REPLACE INTO series_rows VALUES (?, ?, ?, ?)", self._encoded(series, rows))
            self.db.execute("INSERT INTO series_state (series, repair_id, repair_checked_at, repair_error) "
                            "VALUES (?, ?, ?, ?) ON CONFLICT(series) DO UPDATE SET repair_id = excluded.repair_id, "
                            "repair_checked_at = excluded.repair_checked_at, repair_error = excluded.repair_error",
                            (series, revision, checked_at, error))

    def save_snapshot(self, name, payload):
        with self._lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO snapshots VALUES (?, ?)",
                            (name, json.dumps(payload, ensure_ascii=False)))

    def snapshot(self, name):
        with self._lock:
            row = self.db.execute("SELECT payload FROM snapshots WHERE name = ?", (name,)).fetchone()
        return json.loads(row[0]) if row else None


# ---------------------------------------------------------------- indicator maths


def pct_rank(values, current):
    """Share of ``values`` at or below ``current``, in percent with one decimal."""
    values = [value for value in values if value is not None]
    if not values or current is None:
        return None
    ordered = sorted(values)
    return round(bisect_right(ordered, current) / len(ordered) * 100, 1)


def _window(points, years, end=None):
    if not points:
        return []
    last = date.fromisoformat(end or points[-1][0])
    start = (last - timedelta(days=round(365.25 * years))).isoformat()
    return points[bisect_left([day for day, _ in points], start):]


def _value_on_or_before(points, day):
    days = [item for item, _ in points]
    position = bisect_right(days, day)
    return points[position - 1][1] if position else None


def _returns(values):
    return [values[i] / values[i - 1] - 1 for i in range(1, len(values)) if values[i - 1]]


def annual_vol(values, per_year=ANNUAL_DAYS):
    returns = _returns(values)
    if len(returns) < 2:
        return None
    mean = fmean(returns)
    variance = sum((item - mean) ** 2 for item in returns) / (len(returns) - 1)
    return math.sqrt(variance) * math.sqrt(per_year) * 100


def months_before(day, months):
    value = date.fromisoformat(day)
    year, month = divmod(value.year * 12 + value.month - 1 - months, 12)
    return date(year, month + 1, min(value.day, calendar.monthrange(year, month + 1)[1])).isoformat()


def years_before(day, years):
    return months_before(day, round(years * 12))


def within(points, months):
    """The points dated within ``months`` of the last one; ``None`` keeps them all."""
    if not points or months is None:
        return points
    return points[bisect_left([day for day, _ in points], months_before(points[-1][0], months)):]


def window_label(points, months=None):
    """The window a statistic over ``points`` really covers.

    「近10年」「近3月」 when the points reach back to the start of a ``months`` window; otherwise, and
    for a full-history statistic (``months`` is ``None``), the first day the points have: 「2016年以来」,
    or 「2026-10-09以来」 for a window shorter than a year.
    """
    if not points:
        return None
    first, last = points[0][0], points[-1][0]
    if months is not None:
        grace = 31 if months >= 12 else 10
        start = date.fromisoformat(months_before(last, months)) + timedelta(days=grace)
        if first <= start.isoformat():
            return f"近{months // 12}年" if months % 12 == 0 else f"近{months}月"
        if months < 12:
            return f"{first}以来"
    return f"{first[:4]}年以来"


def position_block(points, months=POSITION_MONTHS):
    """Where the last close sits among the closes of the last ``months`` (the 52-week high is always one year)."""
    last_day, last = points[-1]
    shown = within(points, months)
    high = max(value for _, value in _window(points, 1))
    return {"pct": pct_rank([value for _, value in shown], last), "window": window_label(shown, months),
            "start": shown[0][0], "count": len(shown), "fromHigh52w": round((last / high - 1) * 100, 1), "high52w": round(high, 4)}


def volatility_block(points, per_year=ANNUAL_DAYS):
    """Current 20-day volatility and its percentile among every 20-day window in ``points``."""
    values = [value for _, value in points]
    if len(values) < 21:
        return None
    rolling = [annual_vol(values[i - 20:i + 1], per_year) for i in range(20, len(values))]
    current = rolling[-1]
    return {"ann20": round(current, 1), "pctAll": pct_rank(rolling, current) if len(rolling) > 1 else None,
            "window": window_label(points), "start": points[0][0], "perYear": per_year,
            "count": len(rolling), "firstWindow": points[20][0], "base": points[-21][0]}


def change_over(points, days, end_index=None):
    end_index = len(points) - 1 if end_index is None else end_index
    day, value = points[end_index]
    anchor = (date.fromisoformat(day) - timedelta(days=days)).isoformat()
    base = _value_on_or_before(points[:end_index + 1], anchor)
    if base is None or base == 0 or points[0][0] > anchor:
        return None
    return (value / base - 1) * 100


def trend_block(points):
    r12 = change_over(points, 365)
    r3 = change_over(points, 91)
    if r12 is None:
        return None
    days = [day for day, _ in points]
    rolling = []
    for index in range(len(points)):
        anchor = (date.fromisoformat(days[index]) - timedelta(days=365)).isoformat()
        if anchor < days[0]:
            continue
        position = bisect_right(days, anchor, 0, index + 1)
        if position:
            base = points[position - 1][1]
            if base:
                rolling.append((days[index], (points[index][1] / base - 1) * 100))
    def base_date(distance):
        cutoff = (date.fromisoformat(days[-1]) - timedelta(days=distance)).isoformat()
        offset = bisect_right(days, cutoff)
        return days[offset - 1] if offset else None

    return {"r12m": round(r12, 1), "r3m": None if r3 is None else round(r3, 1),
            "momPct": pct_rank([value for _, value in rolling], r12) if len(rolling) > 1 else None,
            "window": window_label(rolling), "start": rolling[0][0], "count": len(rolling),
            "base3m": base_date(91), "base12m": base_date(365)}


def deviation_block(points, years=DEVIATION_YEARS, since=None):
    """Close versus its ``years`` moving average; the percentile counts every day from ``since`` on
    (by default every day after the warm-up)."""
    values = [value for _, value in points]
    span = round(ANNUAL_DAYS * years)
    if len(values) <= span:
        return None
    total = sum(values[:span])
    history = []
    for index in range(span, len(values)):
        total += values[index] - values[index - span]
        history.append((points[index][0], (values[index] / (total / span) - 1) * 100))
    shown = [item for item in history if since is None or item[0] >= since] or history[-1:]
    current = shown[-1][1]
    return {"type": "dev", "label": "估值代理 · 价格偏离度", "dev": round(current, 1),
            "devPct": pct_rank([value for _, value in shown], current) if len(shown) > 1 else None,
            "window": window_label(shown),
            "start": shown[0][0], "count": len(shown), "span": span,
            "note": f"收盘价相对最近 {span} 个收盘价均值的偏离程度"}


def holding_block(points):
    year = _window(points, 1)
    last = points[-1][1]
    buys = [value for _, value in year[:-1]]
    if not buys:
        return None
    wins = sum(1 for value in buys if last > value)
    return {"type": "exp", "label": "持有体验", "winProb1y": round(wins / len(buys) * 100, 1),
            "count": len(buys), "start": year[0][0], "wins": wins,
            "note": "按过去一年各日收盘价买入并持有至本期收盘的盈利样本占比"}


def pe_block(points, note, *, label, source, proxy=None):
    """Latest PE and its percentile over every point (the series' full cached history)."""
    if not points:
        return None
    day, value = points[-1]
    return {"type": "pe", "label": label, "pe": round(value, 2),
            "pePct": pct_rank([item for _, item in points], value) if len(points) > 1 else None,
            "window": window_label(points), "count": len(points),
            "start": points[0][0], "date": day, "note": note, "source": source, "proxy": proxy}


def month_ends(points):
    """The last point of each calendar month, oldest first."""
    ends = {}
    for day, value in points:
        ends[day[:7]] = (day, value)
    return [ends[month] for month in sorted(ends)]


def crowding_block(points, sessions=20):
    """Top-5% turnover share at the end of the latest complete month, with its percentile and mean over
    every complete month, plus the daily reading and its last ``sessions`` average.

    The month of the latest point counts as still open, so a month is only shown once a later day exists.
    """
    if not points:
        return None
    day, value = points[-1]
    recent = [item for _, item in points[-sessions:]]
    base = points[-sessions - 1][1] if len(points) > sessions else None
    daily = {"share": round(value, 2), "date": day, "avg20": round(sum(recent) / len(recent), 2),
             "chg20": None if base is None else round(value - base, 2)}
    months = month_ends(points)[:-1]
    if not months:
        return {"share": None, "daily": daily, "reason": "还没有完整月份"}
    month_day, share = months[-1]
    values = [item for _, item in months]
    return {"share": round(share, 2), "month": f"{month_day[:4]}年{int(month_day[5:7])}月", "monthDay": month_day,
            "pct": pct_rank(values, share), "mean": round(fmean(values), 2), "months": len(values),
            "window": window_label(months), "start": months[0][0], "daily": daily}


def news_matches(rows, keywords, limit=NEWS_PER_ASSET):
    """Latest headlines whose title mentions one of ``keywords``; ``rows`` must be newest first."""
    found = []
    titles, links = set(), set()
    for row in rows:
        title = str(row.get("title") or "")
        key = title.replace(" ", "").upper()
        url = row.get("url")
        if key in titles or (url and url in links):
            continue
        text = NEWS_NOISE.sub(" ", key)
        if any(word in text for word in keywords):
            titles.add(key)
            if url:
                links.add(url)
            found.append({"title": title, "time": str(row.get("pub_time") or "")[5:16], "url": url})
            if len(found) == limit:
                break
    return found


def spark(points, size=240):
    recent = points
    if len(recent) <= size:
        chosen = recent
    else:
        step = (len(recent) - 1) / (size - 1)
        chosen = [recent[round(i * step)] for i in range(size)]
    return [round(value, 4) for _, value in chosen], [day for day, _ in chosen]


def max_drawdown(values):
    peak, worst = None, 0.0
    for value in values:
        peak = value if peak is None or value > peak else peak
        worst = min(worst, value / peak - 1)
    return worst * 100


def portfolio(series, weights):
    """Daily rebalanced NAV on the union of member dates, starting at 100.

    A member with no quote on a union day uses its previous quoted price, so that
    day's return for the member is 0. Days before every member has at least one
    quote are skipped: prices are never invented. Member series dates are not
    rewritten, and a quote that is not yet stored is not treated as present.
    """
    members = list(weights)
    if not members or any(not series.get(asset) for asset in members):
        return None
    total = sum(weights[asset] for asset in members)
    lookup = {asset: dict(series[asset]) for asset in members}
    union = sorted(set.union(*(set(values) for values in lookup.values())))
    carried, last = {}, {asset: None for asset in members}
    usable = []
    for day in union:
        ready = True
        prices = {}
        for asset in members:
            if day in lookup[asset]:
                last[asset] = lookup[asset][day]
            if last[asset] is None:
                ready = False
                break
            prices[asset] = last[asset]
        if not ready:
            continue
        carried[day] = prices
        usable.append(day)
    if len(usable) < 30:
        return None
    nav, days = [100.0], [usable[0]]
    for prev, day in zip(usable, usable[1:]):
        step = sum(weights[a] / total * (carried[day][a] / carried[prev][a] - 1) for a in members)
        nav.append(nav[-1] * (1 + step))
        days.append(day)
    points = list(zip(days, nav))
    return {
        "d": days, "nav": [round(value, 2) for value in nav], "members": members,
        "stats": {"nav": round(nav[-1], 2), "chg": round((nav[-1] / nav[-2] - 1) * 100, 2),
                  "r12m": None if (r := change_over(points, 365)) is None else round(r, 1),
                  "vol20": None if (v := annual_vol(nav[-21:])) is None else round(v, 1),
                  "maxDD": round(max_drawdown(nav), 1), "date": days[-1]},
    }


def now_text():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
