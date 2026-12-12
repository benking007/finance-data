"""Market dashboard data: public API client, persistent series cache and indicator maths.

The dashboard never opens the business database. Every row comes from the public API with a
dedicated account, so dataset access is governed by the grants on the public website.
"""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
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
# Charts, percentile windows and the cache reach back at most this far from each series' latest day.
LOOKBACK_YEARS = 5
# The US valuation proxy compares the close with its 3-year mean, so those indices cache 3 more years.
DEVIATION_YEARS = 3


class UpstreamError(RuntimeError):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class SeriesSpec:
    """One cached slice of a public dataset.

    The cache starts at the dashboard's history start unless ``years`` gives a rolling window
    instead. ``keep`` drops rows the dashboard never reads (for example other curve terms) before
    they are stored.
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
    # Extra years cached before the display window, read only by indicators that need a warm-up.
    warmup_years: int = 0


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
# Sector flow only shows the last 30 sessions, so it keeps a short rolling cache.
FLOW_YEARS = 0.15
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
NEWS_NOISE = ("上证报", "上证e互动", "黄金周", "黄金时段", "黄金期")


def series_specs():
    specs = [SeriesSpec(f"close:{asset}", "index_daily", None, DAILY_FIELDS, code=code)
             for asset, code in INDEX_CODES.items()]
    specs += [SeriesSpec(f"close:{asset}", "index_global", None, DAILY_FIELDS, code=code, warmup_years=DEVIATION_YEARS)
              for asset, code in GLOBAL_CODES.items()]
    specs += [SeriesSpec(f"close:{asset}", "global_asset_daily", None, "ts_code,trade_date,close", code=code)
              for asset, code in GLOBAL_ASSET_CODES.items()]
    specs += [
        SeriesSpec("close:gold", "fx_daily", None, "ts_code,trade_date,bid_close", code=GOLD_CODE),
        SeriesSpec("fx:usdcnh", "fx_daily", None, "ts_code,trade_date,bid_close", code=USDCNH_CODE),
        SeriesSpec("dxy", "usd_index_daily", None, "trade_date,dxy,dxy_pct_chg"),
        SeriesSpec("yield:cn", "yc_cb", None, "trade_date,ts_code,curve_type,curve_term,yield", code="1001.CB",
                   ident=("curve_type", "curve_term"), keep=_curve_rows(2, 3, 10)),
        *(SeriesSpec(key, "cn_credit_curve", None, "curve_id,trade_date,term,yield_pct", code=curve,
                     ident=("term",), keep=lambda row: _same_term(row.get("term"), 3))
          for key, curve, _label in CREDIT_CURVES),
        SeriesSpec("repo", "cn_repo_fixing", None, "rate_code,trade_date,rate_pct", code=REPO_CODE),
        SeriesSpec("macro:cpi", "cn_cpi", None, "month,nt_yoy", date_field="month", lookback_days=200),
        SeriesSpec("macro:ppi", "cn_ppi", None, "month,ppi_yoy", date_field="month", lookback_days=200),
        SeriesSpec("macro:pmi", "cn_pmi", None, "month,pmi010000", date_field="month", lookback_days=200),
        SeriesSpec("macro:m2", "cn_m", None, "month,m2_yoy", date_field="month", lookback_days=200),
        SeriesSpec("flow:industry", "moneyflow_ind_dc", FLOW_YEARS,
                   "trade_date,content_type,ts_code,name,net_amount,net_amount_rate",
                   ident=("ts_code",), keep=lambda row: row.get("content_type") == "行业", lookback_days=3),
    ]
    for asset in ("sse", "hs300", "cyb"):
        specs += [SeriesSpec(f"ewpe:{asset}", "index_ew_pe", None, "ts_code,trade_date,pe_ttm_ew", code=INDEX_CODES[asset]),
                  SeriesSpec(f"pe:{asset}", "index_dailybasic", None, "ts_code,trade_date,pe_ttm", code=INDEX_CODES[asset])]
    specs.append(SeriesSpec("crowding", "a_turnover_concentration", None, "trade_date,top_share"))
    specs.append(SeriesSpec("news", "sina_flash_news", NEWS_YEARS, NEWS_FIELDS, ident=("news_id",),
                            date_field="pub_date", lookback_days=1))
    return specs


INDUSTRY_FIELDS = "trade_date,level,ind_code,ind_name,n_members,pe_median"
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

    def rows(self, dataset, *, code=None, start=None, end=None, fields=None):
        params = {"limit": 1000}
        for name, value in (("code", code), ("start", start), ("end", end), ("fields", fields)):
            if value is not None:
                params[name] = value
        cursor = None
        while True:
            page = self.get(f"/v1/datasets/{dataset}/rows", {**params, **({"cursor": cursor} if cursor else {})})
            yield from page.get("rows", [])
            cursor = page.get("next_cursor")
            if not cursor:
                return

    def realtime(self, dataset, codes):
        return self.get(f"/v1/realtime/{dataset}", {"codes": ",".join(codes)}, paced=False)


STATE_COLUMNS = {"head_floor": "TEXT", "head_catalog_min": "TEXT", "head_checked_at": "REAL", "head_error": "TEXT",
                 "gap_checked_at": "REAL", "gap_row_count": "INTEGER", "gap_error": "TEXT"}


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

    def merge_rows(self, series, rows, *, start, end, keep_from):
        """Replace the cached rows dated ``start``..``end`` (inclusive), leaving later rows alone."""
        with self._lock, self.db:
            self.db.execute("DELETE FROM series_rows WHERE series = ? AND ((day >= ? AND day <= ?) OR day < ?)",
                            (series, start, end, keep_from))
            self.db.executemany("INSERT OR REPLACE INTO series_rows VALUES (?, ?, ?, ?)", self._encoded(series, rows))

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
            self.db.execute("INSERT INTO series_state (series, attempted_at, seen_max, error) VALUES (?, ?, ?, ?) "
                            "ON CONFLICT(series) DO UPDATE SET attempted_at = excluded.attempted_at, "
                            "seen_max = excluded.seen_max, error = excluded.error",
                            (series, attempted_at, seen_max, error))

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


def years_before(day, years=LOOKBACK_YEARS):
    value = date.fromisoformat(day)
    try:
        return value.replace(year=value.year - years).isoformat()
    except ValueError:
        return value.replace(year=value.year - years, day=28).isoformat()


def recent(points, years=LOOKBACK_YEARS):
    """The points dated within ``years`` of the last one."""
    if not points:
        return points
    return points[bisect_left([day for day, _ in points], years_before(points[-1][0], years)):]


def since_label(points):
    """Window label for a percentile taken over ``points``: 「近5年」, or 「2023年以来」 for a shorter history."""
    if not points:
        return None
    full = (date.fromisoformat(years_before(points[-1][0])) + timedelta(days=31)).isoformat()
    return f"近{LOOKBACK_YEARS}年" if points[0][0] <= full else f"{points[0][0][:4]}年以来"


def position_block(points):
    last_day, last = points[-1]
    year = _window(points, 1)
    high = max(value for _, value in year)
    return {"pct": pct_rank([value for _, value in points], last), "window": since_label(points),
            "fromHigh52w": round((last / high - 1) * 100, 1), "high52w": round(high, 4)}


def volatility_block(points, per_year=ANNUAL_DAYS):
    values = [value for _, value in points]
    if len(values) < 22:
        return None
    rolling = [annual_vol(values[i - 20:i + 1], per_year) for i in range(20, len(values))]
    current = rolling[-1]
    return {"ann20": round(current, 1), "pctAll": pct_rank(rolling, current), "window": since_label(points),
            "perYear": per_year}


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
                rolling.append((points[index][1] / base - 1) * 100)
    return {"r12m": round(r12, 1), "r3m": None if r3 is None else round(r3, 1), "momPct": pct_rank(rolling, r12),
            "window": since_label(points)}


def deviation_block(points, years=DEVIATION_YEARS, since=None):
    """Close versus its ``years`` moving average; the percentile only counts days from ``since`` on."""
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
            "devPct": pct_rank([value for _, value in shown], current), "window": since_label(shown),
            "note": "美股指数没有免费 PE 源：当前价相对 3 年均线的偏离度及其历史分位"}


def holding_block(points):
    year = _window(points, 1)
    last = points[-1][1]
    buys = [value for _, value in year[:-1]]
    if not buys:
        return None
    wins = sum(1 for value in buys if last > value)
    return {"type": "exp", "label": "持有体验", "winProb1y": round(wins / len(buys) * 100, 1),
            "note": "没有市盈率概念：近 1 年任一交易日买入并持有至今的盈利概率"}


def pe_block(points, note, *, label, source):
    if not points:
        return None
    day, value = points[-1]
    return {"type": "pe", "label": label, "pe": round(value, 2),
            "pePct": pct_rank([item for _, item in points], value), "window": since_label(points),
            "date": day, "note": note, "source": source}


def crowding_block(points, sessions=20):
    """Top-5% turnover share now, its percentile since the first point, and the last ``sessions`` average."""
    if not points:
        return None
    day, value = points[-1]
    recent = [item for _, item in points[-sessions:]]
    base = points[-sessions - 1][1] if len(points) > sessions else None
    return {"share": round(value, 2), "pct": pct_rank([item for _, item in points], value),
            "window": since_label(points), "avg20": round(sum(recent) / len(recent), 2),
            "chg20": None if base is None else round(value - base, 2), "date": day}


def news_matches(rows, keywords, limit=NEWS_PER_ASSET):
    """Latest headlines whose title mentions one of ``keywords``; ``rows`` must be newest first."""
    found = []
    for row in rows:
        title = str(row.get("title") or "")
        text = title
        for phrase in NEWS_NOISE:
            text = text.replace(phrase, " ")
        if any(word in text for word in keywords):
            found.append({"title": title, "time": str(row.get("pub_time") or "")[5:16], "url": row.get("url")})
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
    """Daily rebalanced NAV on the days every component has a close, starting at 100."""
    members = [asset for asset in weights if series.get(asset)]
    if not members:
        return None
    total = sum(weights[asset] for asset in members)
    lookup = {asset: dict(series[asset]) for asset in members}
    common = sorted(set.intersection(*(set(values) for values in lookup.values())))
    if len(common) < 30:
        return None
    nav, days = [100.0], [common[0]]
    for prev, day in zip(common, common[1:]):
        step = sum(weights[a] / total * (lookup[a][day] / lookup[a][prev] - 1) for a in members)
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
