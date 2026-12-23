"""Dated study feeds, assembled exclusively from the dashboard's granted public API."""

from collections import defaultdict
from datetime import date, datetime, time, timedelta
from hashlib import sha256
import json
import logging
import re
from zoneinfo import ZoneInfo

from .dashboard_data import SeriesSpec, UpstreamError

NY = ZoneInfo("America/New_York")
BJ = ZoneInfo("Asia/Shanghai")
GOLD = "imf_gold_reserves"
EVENTS = "us_event_calendar"
SPEECHES = "fed_official_speeches"
BLS = "bls_release_calendar"
ACTUALS = "eco_cal"
LOG = logging.getLogger(__name__)


def feed(dataset, fields, *identity):
    return SeriesSpec("study:" + dataset, dataset, None, fields,
                      date_field=fields.split(",")[0], ident=identity)


FEEDS = (
    feed(GOLD, "month,country_code,country_name,tonnes,source,sector,retrieved_on", "country_code"),
    feed(EVENTS, "release_date,event_id,release_time_et,event_name,period,category,source,source_url,status,retrieved_on",
         "event_id"),
    feed(BLS, "release_date,release_time_et,release_name,timezone,source,retrieved_on", "release_name", "release_time_et"),
    feed(SPEECHES, "speech_date,speech_id,published_at,institution,speaker,title,kind,source_url,retrieved_on", "speech_id"),
    feed(ACTUALS, "date,time,country,currency,event,value,pre_value,fore_value"),
)
# Refresh overlapping windows even when the furthest scheduled date hasn't moved.
# Gold is monthly. Its first read includes history for the charts.
WINDOWS = {GOLD: (400, 0, 6 * 3600), EVENTS: (40, 90, 1800), BLS: (40, 90, 3600),
           SPEECHES: (90, 0, 600), ACTUALS: (14, 7, 1800)}


def day_of(value):
    value = str(value or "")
    try:
        return date.fromisoformat(value + "01" if len(value) == 6 else value)
    except ValueError:
        return None


def _us(row):
    country = str(row.get("country") or "").strip().upper()
    return country in {"美国", "US", "USA", "UNITED STATES", "UNITED STATES OF AMERICA"} and (
        str(row.get("currency") or "").upper() in {"", "USD", "美元"})


def _read(client, spec, start, end):
    result = []
    rows = client.rows(spec.dataset, start=start.strftime("%Y%m%d"), end=end.strftime("%Y%m%d"), fields=spec.fields)
    for row in rows:
        day = day_of(row.get(spec.date_field))
        if not day or not start <= day <= end or (spec.dataset == ACTUALS and not _us(row)):
            continue
        identity = [row.get(k) for k in spec.ident]
        if any(x in (None, "") for x in identity):
            continue
        # eco_cal is append-only and can have several versions of a release.
        key = sha256(json.dumps(identity or row, sort_keys=True).encode()).hexdigest()
        result.append((day.isoformat(), key, row))
    return result


def sync(service, spec, inputs):
    dataset, key, cache = spec.dataset, spec.key, service.cache
    info = service.catalog.get(dataset)
    state = cache.state(key)
    if not info or dataset in service.study_denied:
        if state.get("attempted_at") is not None:
            cache.reset(key, spec.version)
        return
    if state.get("version") != spec.version:
        cache.reset(key, spec.version)
        state = {}
    today, now = service.today(), service.clock()
    past, future, interval = WINDOWS[dataset]
    last = state.get("attempted_at")
    start, end = today - timedelta(days=past), today + timedelta(days=future)
    earlier = False
    if dataset == GOLD:
        start = start.replace(day=1)
        first = day_of(cache.first_day(key))
        floor = max(date(2015, 6, 1), day_of(info.get("min_date")) or start)
        earlier = first is None or floor < first
        if earlier:
            start = floor
    if last is not None and 0 <= now - last < (300 if state.get("error") else interval) and (
            state.get("error") or (not earlier and state.get("seen_max") == info.get("max_date"))):
        return
    try:
        rows = _read(service.client, spec, start, end)
        if not rows:
            raise UpstreamError(502, "empty", "未收到有效记录")
        if dataset == SPEECHES:
            from .official_fed_speeches import is_speech_url
            rows = [entry for entry in rows if is_speech_url(entry[2].get("source_url")) and entry[2].get("title")]
            if not rows:
                raise UpstreamError(502, "unverified", "未收到有效的官方发言链接")
        if dataset == GOLD:
            # Later revisions are per economy. A late reporter must retain its last observation.
            cache.upsert_observations(key, rows)
        else:
            cache.replace_rows(key, rows, since=start.isoformat(), keep_from=start.isoformat())
        cache.set_state(key, attempted_at=now, seen_max=info.get("max_date"))
    except Exception as exc:
        status = exc.status if isinstance(exc, UpstreamError) and type(exc.status) is int else None
        LOG.warning("Study feed not refreshed dataset=%s type=%s status=%s",
                    dataset, type(exc).__name__, status if status is not None else "-")
        if isinstance(exc, UpstreamError) and exc.status in (401, 403, 422):
            service.study_readings = {}
            service.study_denied.update(inputs if exc.status == 401 else {dataset})
            cache.reset(key, spec.version)
            return
        cache.set_state(key, attempted_at=now, seen_max=state.get("seen_max"), error="本次读取失败，保留上次记录")


def _text(value):
    if value is None or isinstance(value, (dict, list, bool)):
        return ""
    return str(value).strip()


def _event(day, row):
    source = row.get("source")
    if source == "BLS":
        if row.get("timezone") != "America/New_York":
            return
        name = _text(row.get("release_name"))
        category = "通胀" if "Price" in name else "就业" if re.search("Employment|Labor|Job|Earnings", name) else "其他"
        url = "https://www.bls.gov/schedule/" + day[:4] + "/"
    else:
        from .official_us_calendar import is_event_url
        if source not in {"NYFed", "BEA", "FOMC"} or row.get("status") != "scheduled":
            return
        name = _text(row.get("event_name"))
        category, url = _text(row.get("category")), _text(row.get("source_url"))
        if not is_event_url(url):
            return
    if not name:
        return
    stamp = _text(row.get("release_time_et"))
    offset = None
    if stamp:
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", stamp):
            return
        et = datetime.combine(date.fromisoformat(day), time.fromisoformat(stamp), NY)
        if et.utcoffset() != et.replace(fold=1).utcoffset():
            return  # An ambiguous or nonexistent local clock reading.
        offset = int((et.astimezone(BJ).utcoffset() - et.utcoffset()).total_seconds() / 3600)
    return dict(d=day, t=stamp, off=offset, ev=name, cat=category or "其他", period=_text(row.get("period")),
                src=source, url=url, checked=_text(row.get("retrieved_on")))


# Prefer the primary issuer for the same release. Never join vendor values by a fuzzy headline.
ALIASES = (
    ("cpi", r"^Consumer Price Index\b|^消费者价格指数|^(?:美国)?CPI\b|^CPI\b"),
    ("ppi", r"^Producer Price Index\b|^生产者价格指数|^(?:美国)?PPI\b|^PPI\b"),
    ("jobs", r"^(?:The )?Employment Situation\b|^非农就业|^就业形势"),
    ("jolts", r"^Job Openings and Labor Turnover|^职位空缺与劳动力流动"),
    ("tradePrices", r"^(?:U\.S\. )?Import and Export Price|^进出口价格指数"),
    ("pce", r"^Personal Income and Outlays|^个人收入与支出"),
    ("gdp", r"^Gross Domestic Product|^国内生产总值|^GDP\b"),
)


def calendar(rows):
    schedule = {}
    latest_bls = {}
    for day, row in rows:
        event = _event(day, row)
        if not event:
            continue
        if event["src"] == "BLS":
            name = event["ev"]
            latest_bls[name] = max(event["checked"], latest_bls.get(name, ""))
        series = next((k for k, pattern in ALIASES if re.search(pattern, event["ev"], re.I)), event["ev"])
        # For a recognised release the issuing agency supersedes a distributor's old clock.
        # Unrelated day-only events and estimates for different periods remain independent.
        key = (day, series, event["t"] if series == event["ev"] else "")
        if key in schedule:
            previous = schedule[key][1]
            if (previous["period"] and event["period"] and previous["period"] != event["period"]
                    or previous["src"] == event["src"] and previous["ev"] != event["ev"]):
                key = (*key, event["period"], event["ev"])
        priority = (event["src"] != "NYFed", event["checked"], event["ev"])
        if key not in schedule or priority > schedule[key][0]:
            schedule[key] = priority, event
    return [e for _, e in sorted(schedule.values(), key=lambda x: (x[1]["d"], x[1]["t"], x[1]["ev"]))
            if e["src"] != "BLS" or e["checked"] == latest_bls[e["ev"]]]


def announcements(rows, today):
    # No verified publication timezone or revision sequence in eco_cal. Preserve source dates,
    # suppress conflicting values and never treat a forecast as an actual.
    grouped = defaultdict(list)
    for day, row in rows:
        name = _text(row.get("event"))
        if _us(row) and name and day <= today:
            grouped[day, _text(row.get("time")), name].append(row)
    result = []
    for (day, clock, name), variants in sorted(grouped.items(), reverse=True):
        def values(field):
            return {_text(x.get(field)) for x in variants} - {"", "-", "--", "—", "N/A", "null"}

        actual = values("value")
        if not actual:
            continue
        item = dict(day=day, name=name, time=clock, conflict=len(actual) > 1)
        for label, field in (("actual", "value"), ("prior", "pre_value"), ("forecast", "fore_value")):
            choices = values(field)
            item[label] = next(iter(choices)) if len(choices) == 1 else None
        result.append(item)
    return result


def speeches(rows, today):
    from .official_fed_speeches import is_speech_url
    items = []
    for day, row in rows:
        if day > today or not _text(row.get("title")) or not is_speech_url(_text(row.get("source_url"))):
            continue
        items.append({k: _text(row.get(k)) for k in (
            "speech_date", "published_at", "institution", "speaker", "title", "kind", "source_url", "retrieved_on")})
    return sorted(items, key=lambda r: (r["speech_date"], r["published_at"], r["title"]), reverse=True)


def synced(service, dataset):
    state = service.cache.state("study:" + dataset)
    stamp = state.get("last_success")
    return datetime.fromtimestamp(stamp, BJ).strftime("%Y-%m-%d %H:%M") if stamp is not None else None


def fed_readings(allowed, service):
    today = service.today().isoformat()
    events = calendar([item for dataset in (EVENTS, BLS) for item in allowed("study:" + dataset, dataset)])
    releases = announcements(allowed("study:" + ACTUALS, ACTUALS), today)
    rows = allowed("study:" + SPEECHES, SPEECHES)
    statements = speeches(rows, today) if rows else []
    if not (events or releases or statements):
        return {}
    return {"calendar": events, "announcements": releases, "speeches": statements,
            "synced": {k: synced(service, k) for k in (EVENTS, BLS, ACTUALS, SPEECHES)
                       if k in service.catalog and k not in service.study_denied},
            "feedWarnings": [k for k in (EVENTS, BLS, ACTUALS, SPEECHES)
                             if k in service.catalog and k not in service.study_denied
                             and service.cache.state("study:" + k).get("error")]}
