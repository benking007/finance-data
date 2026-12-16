"""美联储公开发言索引。讲话日按官网当地日期，发布时间仅取明确标明时区的 RSS 时间，统一存 UTC。"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urlsplit
from xml.etree import ElementTree

from . import ops_log
from .ingest import SHANGHAI, RequestError, _check_cancelled


@dataclass(frozen=True)
class _Site:
    name: str
    host: str
    listing: str
    path: str
    card: str = "a"
    speaker: str = ""  # Only for a specific official's own archive.

    @property
    def origin(self):
        return "https://www." + self.host


_BOARD = _Site("美联储理事会", "federalreserve.gov", "/feeds/speeches_and_testimony.xml",
               r"/newsevents/(?:speech|testimony)/[a-z]+(20[0-9]{6})[a-z]\.htm", "div.eventlist__event")
_NY = _Site("纽约联储", "newyorkfed.org", "/newsevents/speeches/index",
            r"/newsevents/speeches/20[0-9]{2}/[a-z]+[0-9]{6}[a-z]?", "tr")
_CHI = _Site("芝加哥联储", "chicagofed.org",
             "/utilities/about-us/office-of-the-president/office-of-the-president-speaking",
             r"/publications/speeches/20[0-9]{2}/[\w-]+", "div.cyan-publication")
_MN = _Site("明尼阿波利斯联储", "minneapolisfed.org", "/people/neel-kashkari",
            r"/speeches/20[0-9]{2}/[\w-]+", "li.i9-c-related-content__group--item", "Neel Kashkari")
_STL = _Site("圣路易斯联储", "stlouisfed.org", "/from-the-president",
             r"/from-the-president/remarks/20[0-9]{2}/[\w-]+")
_BOS = _Site("波士顿联储", "bostonfed.org", "/people/bank/susan-m-collins.aspx",
             r"/news-and-events/speeches/20[0-9]{2}/[\w-]+\.aspx", "div.row", "Susan M. Collins")
_PHI = _Site("费城联储", "philadelphiafed.org", "/the-economy/speeches-anna-paulson",
             r"/the-economy/[\w-]+/([0-9]{6})-[\w-]+", speaker="Anna Paulson")
_CLE = _Site("克利夫兰联储", "clevelandfed.org", "/collections/speeches",
             r"/collections/speeches/(?:20[0-9]{2}/)?sp-[0-9]{8}-[\w-]+")
_RICH = _Site("里士满联储", "richmondfed.org", "/press_room/speeches/thomas_i_barkin",
              r"/press_room/speeches/thomas_i_barkin/20[0-9]{2}/barkin_speech_([0-9]{8})", speaker="Tom Barkin")
_ATL = _Site("亚特兰大联储", "atlantafed.org", "/news-and-events/speeches",
             r"/news-and-events/(?:speeches|media-interviews)/20[0-9]{2}/[0-9]{2}/[0-9]{2}/[\w-]+")
_KC = _Site("堪萨斯城联储", "kansascityfed.org", "/speeches/", r"/speeches/[\w-]+/", "div.card")
_DAL = _Site("达拉斯联储", "dallasfed.org", "/news/speeches/logan",
             r"/news/speeches/logan/20[0-9]{2}/lkl([0-9]{6})[a-z]?", speaker="Lorie K. Logan")
_SF = _Site("旧金山联储", "frbsf.org", "/news-and-media/speeches/mary-c-daly/",
            r"/news-and-media/speeches/mary-c-daly/20[0-9]{2}/[0-9]{2}/[\w-]+/", "li.wp-block-post", "Mary C. Daly")
_SF_SYSTEM = _Site("旧金山联储", "frbsf.org", "/news-and-media/speeches/",
                   r"/news-and-media/speeches/system-speeches/20[0-9]{2}/[0-9]{2}/[\w-]+/", "div.fwpl-result")
_REGIONS = (_NY, _CHI, _MN, _STL, _BOS, _PHI, _CLE, _RICH, _ATL, _KC, _DAL, _SF, _SF_SYSTEM)


def _canonical(site, href):
    if not isinstance(href, str) or not href.isascii() or re.search(r"[\x00-\x20\x7f\\]", href):
        return ""
    if href.startswith("/") and not href.startswith("//"):
        href = site.origin + href
    if not href.startswith(site.origin + "/"):
        return ""
    path = urlsplit(href).path
    if not re.fullmatch(site.path, path):
        return ""
    return site.origin + path


def is_speech_url(url):
    """Only canonical article URLs are safe to send to the dashboard."""
    return bool(url) and any(_canonical(site, url) == url for site in (_BOARD, *_REGIONS))


class _Cards(HTMLParser):
    """Read listing cards only. Do not execute page scripts or follow embedded resources."""
    def __init__(self, selector):
        super().__init__()
        self.tag, _, self.cls = selector.partition(".")
        self.depth = 0
        self.cards = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == self.tag:
            if not self.cls or self.cls in classes:
                self.depth = 1
                self.links, self.text, self.speaker = [], [], []
                self.link = None
                self.in_speaker = False
            elif self.depth:
                self.depth += 1
        if not self.depth:
            return
        if tag == "a" and "watchLive" not in classes:
            self.link = (attrs.get("href"), attrs.get("aria-label"), [])
        if "news__speaker" in classes:
            self.in_speaker = True

    def handle_data(self, data):
        if self.depth:
            self.text.append(data)
            if self.link:
                self.link[2].append(data)
            if self.in_speaker:
                self.speaker.append(data)

    def handle_endtag(self, tag):
        if not self.depth:
            return
        if tag == "a" and self.link:
            href, label, parts = self.link
            self.links.append((href, _text("".join(parts)), label))
            self.link = None
        if tag == "p":
            self.in_speaker = False
        if tag == self.tag:
            self.depth -= 1
            if not self.depth and self.links:
                self.cards.append((self.links, _text(" ".join(self.text)), _text("".join(self.speaker))))


def _text(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def _date(value):
    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def _english_date(text):
    match = re.search(r"\b([A-Za-z]{3})[A-Za-z]*\.? (\d{1,2}), (20\d{2})\b", text)
    if match:
        month, day, year = match.groups()
        months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
        if month in months:
            return _date(f"{year}-{months.index(month) + 1:02d}-{int(day):02d}")


def _published(raw):
    try:
        stamp = parsedate_to_datetime(raw or "")
        if stamp.tzinfo:
            return stamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _record(site, url, day, speaker, title, kind="演讲", published=None):
    return {
        "speech_id": hashlib.sha256(url.encode()).hexdigest()[:32],
        "speech_date": day.isoformat(), "institution": site.name, "speaker": speaker,
        "title": title, "kind": kind, "source_url": url,
        **({"published_at": published} if published else {}),
    }


def _rss(xml):
    if "<!DOCTYPE" in xml.upper():
        raise ValueError("unexpected DTD")
    for item in ElementTree.fromstring(xml).iter("item"):
        url = _canonical(_BOARD, _text(item.findtext("link")))
        speaker, _, title = _text(item.findtext("title")).partition(", ")
        if not url or not speaker or not title:
            continue
        # A testimony can be released the previous evening. The link encodes the hearing day.
        day = _date(re.fullmatch(_BOARD.path, urlsplit(url).path)[1])
        if day:
            kind = "证词" if "/testimony/" in url else "演讲"
            yield _record(_BOARD, url, day, speaker, title, kind, _published(item.findtext("pubDate")))


def _embedded(site, page):
    # Only the inert JSON arrays published by the banks, never JavaScript evaluation.
    if site is _CLE:
        page = unescape(page)
        marker = re.search(r'"results"\s*:\s*\[', page)
    else:
        marker = re.search(r'var feed_\w+\s*=\s*\[', page)
    if not marker:
        return
    items, _ = json.JSONDecoder().raw_decode(page, marker.end() - 1)
    for item in items:
        if not isinstance(item, dict):
            continue
        if site is _CLE:
            if item.get("contentType") != "Speech":
                continue
            url, when, title = item.get("url"), item.get("speechTime"), item.get("title")
            authors, name = item.get("authors"), "label"
        else:
            url, when, title = item.get("UrlNoLang"), item.get("Date"), item.get("Title")
            authors, name = item.get("Authors"), "FullName"
        url = _canonical(site, url)
        day = _date(_text(when)[:10])
        title = _text(unescape(re.sub("<[^>]*>", "", _text(title))))
        if url and day and title and isinstance(authors, list):
            names = [_text(a.get(name)) for a in authors if isinstance(a, dict)]
            speaker = ", ".join(filter(None, names))
            if speaker:
                yield _record(site, url, day, speaker, title, "访谈" if "/media-interviews/" in url else "演讲")


def _listed(site, page, get):
    parser = _Cards(site.card)
    parser.feed(page)
    parser.close()
    details = set()
    for links, text, byline in parser.cards:
        for href, title, label in links:
            url = _canonical(site, href)
            if not url or not title:
                continue
            kind, speaker = "演讲", site.speaker
            stamp = re.fullmatch(site.path, urlsplit(url).path).groups()
            if stamp:
                day = _date(("20" if len(stamp[0]) == 6 else "") + stamp[0])
            else:
                day = _english_date(text)
            if site is _BOARD:
                speaker = re.sub(r"^(?:Vice Chair for Supervision|Vice Chair|Chairman|Chair|Governor) ", "",
                                 byline.split(",")[0])
                kind = "证词" if "/testimony/" in url else "演讲"
            elif site is _NY:
                speaker, _, title = title.partition(": ")
            elif site is _SF_SYSTEM:
                # The system feed republishes Board and other banks' speeches too.
                if re.search(r"\bby Mary C\. Daly, president of the Federal Reserve Bank of San Francisco\b", text, re.I):
                    speaker = "Mary C. Daly"
            elif site is _CHI:
                if "Goolsbee" in text:
                    speaker = "Austan Goolsbee"
                if "Q&A" in text:
                    kind = "问答"
            elif site is _KC:
                speaker = next((name for path, name, _ in links if path == "/senior-leadership/president/"), "")
            elif site is _STL:
                # This index also features visits with no remarks. Resolve only the latest speech/interview cards.
                if not text.startswith(("Media Interviews", "Speeches and Q&A")) or url in details or len(details) >= 3:
                    continue
                details.add(url)
                detail = get(url)
                match = re.search(r'class="field-content">\s*<p>\s*<strong>([^<]+)</strong>', detail)
                day = _english_date(_text(match[1])) if match else None
                if match and "Alberto Musalem" in detail[match.end():match.end() + 800]:
                    speaker = "Alberto Musalem"
                title = _text(label)
                kind = "访谈" if text.startswith("Media Interviews") else "演讲"
            if "Q&A" in title:
                kind = "问答"
            elif re.search(r"fireside chat|moderated conversation", text if site is _CHI else title, re.I):
                kind = "对谈"
            if day and speaker and title:
                yield _record(site, url, day, speaker, title, kind)


def fetch(client, dataset_id, start, end, cancelled=None, *, rss_only=False):
    """Collect recent public listings. Partial failures must not delete previously collected speeches."""
    if dataset_id != "fed_official_speeches" or not 0 <= (end - start).days <= 366:
        raise RequestError("美联储发言数据集或采集日期范围无效。")
    retrieved_on = datetime.now(SHANGHAI).date().isoformat()
    rows = {}
    sources = [(_BOARD, _BOARD.listing)]
    if not rss_only:
        for year in range(start.year, end.year + 1):
            sources.extend([(_BOARD, f"/newsevents/speech/{year}-speeches.htm"),
                            (_BOARD, f"/newsevents/testimony/{year}-testimony.htm")])
        sources.extend((site, site.listing) for site in _REGIONS)

    def warn(url, message):
        ops_log.emit("request.failed", "WARN", kind="request", dataset_id=dataset_id, source="official",
                     upstream_host=urlsplit(url).hostname, upstream_path=urlsplit(url).path, message=message)

    def get(url):
        _check_cancelled(cancelled)
        try:
            response = client._send(dataset_id, "GET", url, cancelled=cancelled, timeout=12,
                                    follow_redirects=False, headers={"Accept": "text/html,application/rss+xml,*/*"})
            if response.status_code != 200 or not 0 < len(response.content) <= 3_500_000:
                raise RequestError(f"HTTP {response.status_code}，响应为空、过大或不可用")
            return response.text
        except RequestError as exc:
            warn(url, f"无法读取发言页面，保留已入库记录。{exc}")
            return ""

    for site, path in sources:
        url = site.origin + path
        page = get(url)
        if not page:
            continue
        try:
            if path.endswith(".xml"):
                items = list(_rss(page))
            elif site in (_ATL, _CLE):
                items = list(_embedded(site, page))
            else:
                items = list(_listed(site, page, get))
        except (ValueError, ElementTree.ParseError, RecursionError, AssertionError):
            items = []
        if not items:
            warn(url, f"{site.name}页面未识别到有效发言，请核对官网格式。")
        for row in items:
            key = row["speech_id"]
            # Annual pages carry full names. Only RSS carries a verified publication timestamp.
            rows[key] = {**rows.get(key, {}), **row, "retrieved_on": retrieved_on}
    _check_cancelled(cancelled)
    if not rows:
        if rss_only:
            raise RequestError("美联储理事会 RSS 未返回可识别的发言，保留已入库记录。")
        raise RequestError("美联储及地区联储均未返回可识别的发言，保留已入库记录。")
    return [row for row in rows.values() if start.isoformat() <= row["speech_date"] <= end.isoformat()]
