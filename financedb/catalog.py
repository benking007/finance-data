"""Tushare's public documentation inventory and reviewed collection profiles."""

from __future__ import annotations

import json
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit


SOURCE = "https://tushare.pro/document/2"
CATALOG_DIR = Path(__file__).resolve().parents[1] / "catalog"
FUND_SOURCES = ("market", "reports", "disclosure", "people")


def public_profiles(profiles):
    """Unreviewed data is absent even from grants, docs and stale account grants."""
    return {key: item for key, item in profiles.items() if item.get("public_enabled", True)}


def _keep_fund_tables_out_of_full_offline(profiles):
    """Collect from backfill and table schedules, not a full-library history job."""
    for profile in profiles:
        if profile.get("fund_review"):
            profile["full_offline_enabled"] = False

# A capped day first walks the same offset/limit pages. An over-cap response
# replayed by a verified walk completes the day; a sample of exactly the cap
# is split by code, and codes outside the directory do not block it.
CAP_PRESETS = {
    "verified_code_split": {
        "cap_split": ["ts_code"],
        "verify_capped_pagination": True,
        "verify_explicit_capped_pagination": True,
        "capped_pagination_date_range": False,
        "capped_pagination_fallback_to_split": True,
        "cap_include_observed": True,
        "cap_outside_optional": True,
        "cap_verified_oversize_completes": True,
        "cap_verify_observed_rows": True,
        "retain_capped_rows": True,
    },
}


def _expand_cap_preset(profile: dict) -> None:
    request = profile.get("request")
    if not isinstance(request, dict) or "cap_preset" not in request:
        return
    name = request.pop("cap_preset")
    if name not in CAP_PRESETS:
        raise ValueError(f"未知的触顶预设：{name}（{profile['id']}）")
    preset = CAP_PRESETS[name]
    overlap = sorted(set(preset).intersection(request))
    if overlap:
        raise ValueError(f"{profile['id']} 的触顶预设与显式字段重复：{', '.join(overlap)}")
    profile["request"] = {**request, **{key: list(value) if isinstance(value, list) else value
                                        for key, value in preset.items()}}


def is_tushare_link(value) -> bool:
    """True when a string is a direct tushare.pro URL, including subdomains."""
    if not isinstance(value, str) or not value.strip():
        return False
    host = (urlsplit(value.strip()).hostname or "").rstrip(".").lower()
    return host == "tushare.pro" or host.endswith(".tushare.pro")


def catalog_api_view(snapshot: dict) -> dict:
    """Copy a catalog snapshot for HTTP clients without tushare.pro links.

    ``source`` and each entry's ``document_url`` stay in the payload. A direct
    link is replaced with null. Dataset ids, ``doc_id`` and business keys are unchanged.
    """
    view = dict(snapshot)
    if "source" in view and is_tushare_link(view.get("source")):
        view["source"] = None
    entries = []
    for entry in snapshot.get("entries") or ():
        copied = dict(entry)
        if "document_url" in copied and is_tushare_link(copied.get("document_url")):
            copied["document_url"] = None
        entries.append(copied)
    view["entries"] = entries
    return view


def load_profiles() -> dict[str, dict]:
    """Return collection profiles. Public documentation hints are not runnable plans."""
    payload = json.loads((CATALOG_DIR / "profiles.json").read_text(encoding="utf-8"))
    for name in ("official_profiles.json", "computed_profiles.json"):
        path = CATALOG_DIR / name
        if path.exists():
            extra = json.loads(path.read_text(encoding="utf-8"))
            payload["profiles"].extend(extra.get("profiles", ()))
    for module in FUND_SOURCES:
        path = CATALOG_DIR / f"fund_{module}_profiles.json"
        for profile in json.loads(path.read_text(encoding="utf-8"))["profiles"]:
            if profile.get("provider") != "official" or profile["request"].get("code_source") != "fund_basic":
                raise ValueError(f"第三方基金采集必须通过 OfficialClient 和基金名录：{profile['id']}")
            profile.update(fund_review=True, fund_module=module)
            request = profile["request"]
            if request["strategy"] == "snapshot":
                profile.update(replace_snapshot=True, retention="current_entity")
            elif request["strategy"] == "code_snapshot" and "snapshot_id" in profile["key"]:
                profile["versioned_snapshot"] = True
            payload["profiles"].append(profile)
    _keep_fund_tables_out_of_full_offline(payload["profiles"])
    profiles = {}
    for profile in payload["profiles"]:
        if profile["id"] in profiles:
            raise ValueError(f"数据集 ID 重复：{profile['id']}")
        _expand_cap_preset(profile)
        _annotate_profile(profile)
        profiles[profile["id"]] = profile
    return profiles


POINT_IN_TIME_LATEST = "latest"
POINT_IN_TIME_AS_REPORTED = "as_reported"
POINT_IN_TIME_SNAPSHOT = "snapshot"
KEYLESS_NOTE = "本表无业务键，按整行存储，修订或补字段后可能并存多行，不能按代码只留一行。公开读取返回全部并存行。"
KEY_HOLD = {
    "index_member_all": "已入库表不改业务键。同一纳入日可能并存未关闭旧行和已补 out_date 的新行，公开读取返回全部并存行。",
    "us_basic": "已入库表不改业务键。代码复用和跨市场同号必须并存，不能改成 ts_code 一行。公开读取返回全部并存行。",
    "report_rc": "已入库表不改业务键，触顶核验按整行重现。同日不同券商、作者和预测期按记录内容分别存储。公开读取返回全部并存行。",
}
UNDATED_NOTE = "本表没有日期列，公开查询不支持 start/end。"
STAGGERED_NOTE = "各标的不是同一时刻更新。表级最新日期只表示至少一只标的到达该日，是否更新完要看代码覆盖。"


def _annotate_profile(profile):
    """Fill public documentation hints without changing keys or stored columns."""
    dataset_id = profile["id"]
    if not profile.get("point_in_time"):
        if profile.get("revision_field") or dataset_id in {
            "income", "balancesheet", "cashflow", "fina_indicator", "fund_nav",
        }:
            profile["point_in_time"] = POINT_IN_TIME_AS_REPORTED
        elif profile.get("mode") == "snapshot" or profile.get("retention") in {
            "current_entity", "current_membership",
        }:
            profile["point_in_time"] = POINT_IN_TIME_SNAPSHOT
        else:
            profile["point_in_time"] = POINT_IN_TIME_LATEST
    if dataset_id in {"fund_nav", "income", "balancesheet", "cashflow", "fina_indicator", "fund_portfolio"}:
        profile["staggered_disclosure"] = True
        description = profile.get("description") or ""
        if STAGGERED_NOTE not in description:
            profile["description"] = (description + STAGGERED_NOTE).strip()
    if not profile.get("key"):
        profile["keyless"] = True
        description = profile.get("description") or ""
        if KEYLESS_NOTE not in description:
            profile["description"] = (description + KEYLESS_NOTE).strip()
        hold = KEY_HOLD.get(dataset_id)
        if hold and hold not in (profile.get("description") or ""):
            profile["description"] = ((profile.get("description") or "") + hold).strip()
    if not profile.get("date_field"):
        profile["date_query"] = False
        description = profile.get("description") or ""
        if UNDATED_NOTE not in description:
            profile["description"] = (description + UNDATED_NOTE).strip()
    else:
        profile.setdefault("date_query", True)
    if profile.get("fund_module") or dataset_id in {
        "fund_premium_daily", "fund_return_snapshot", "fund_risk_snapshot", "fund_exposure",
    }:
        profile.setdefault("identity_as_of", "采集日主档")


def needs_tushare(profile: dict) -> bool:
    """Official sources and datasets computed from local tables run without a Tushare token."""
    return profile.get("provider") not in ("official", "computed")


def retention_policy(profile: dict) -> str:
    """Return the storage policy independently of the upstream request strategy."""
    return profile.get("retention", "history")


def catalog_snapshot(profiles: dict[str, dict] | None = None) -> dict:
    """Keep the official hierarchy independent from the registered ingestion profiles."""
    snapshot = json.loads((CATALOG_DIR / "tushare.json").read_text(encoding="utf-8"))
    if profiles is None:
        profiles = load_profiles()

    profiles_by_doc: dict[int, list[str]] = {}
    for name, profile in profiles.items():
        link = urlsplit(profile.get("doc_url") or profile.get("source_url") or "")
        doc = parse_qs(link.query).get("doc_id", [""])[0]
        if link.hostname == "tushare.pro" and doc.isdecimal():
            profiles_by_doc.setdefault(int(doc), []).append(name)

    counts = {name: {"total": 0, "configured": 0, "offline_excluded": 0, "pending_review": 0, "other": 0}
              for name in snapshot["categories"]}
    tree: list[dict] = []
    branches: dict[tuple[str, ...], dict] = {}
    for entry in snapshot["entries"]:
        linked = list(dict.fromkeys(name for name in [*entry.get("profile_ids", []), *profiles_by_doc.get(entry["doc_id"], [])]
                                    if name in profiles))
        entry["profile_ids"] = linked
        if linked and not entry.get("output_fields"):
            entry["output_fields"] = profiles[linked[0]].get("fields", [])
        mode = entry["mode"]
        if linked and mode == "pending_review":
            mode = profiles[linked[0]].get("mode", mode)
            entry["mode"] = mode
        registered = [profiles[name] for name in linked
                      if profiles[name].get("api_name") and profiles[name].get("mode") in {"history", "snapshot"}
                      and profiles[name].get("request", {}).get("strategy") != "unsupported"]
        configured = any(profile.get("offline_enabled", True) for profile in registered)
        if registered:
            entry["offline_enabled"] = configured
            status = "configured" if configured else "offline_excluded"
        else:
            status = mode
        entry["collection_status"] = status
        category_counts = counts[entry["category"]]
        category_counts["total"] += 1
        bucket = status if status in {"configured", "offline_excluded", "pending_review"} else "other"
        category_counts[bucket] += 1

        children = tree
        for index, title in enumerate(entry["path"][:-1], 1):
            path = tuple(entry["path"][:index])
            branch = branches.get(path)
            if branch is None:
                branch = {"title": title, "children": [], "entry_count": 0}
                branches[path] = branch
                children.append(branch)
            branch["entry_count"] += 1
            children = branch["children"]
        children.append({"title": entry["title"], "doc_id": entry["doc_id"]})

    snapshot["configured_count"] = sum(item["configured"] for item in counts.values())
    snapshot["offline_excluded_count"] = sum(item["offline_excluded"] for item in counts.values())
    snapshot["coverage"] = counts
    snapshot["tree"] = tree
    return snapshot


class _CatalogTree(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.sidebar = False
        self.levels: list[dict] = []
        self.title_parts: list[str] | None = None
        self.entries: list[dict] = []

    def handle_starttag(self, tag: str, attributes: list[tuple[str, str | None]]) -> None:
        attrs = dict(attributes)
        if tag == "nav" and "sidebar" in (attrs.get("class") or "").split():
            self.sidebar = True
        if not self.sidebar:
            return
        if tag == "li":
            if self.levels:
                self.levels[-1]["has_children"] = True
            self.levels.append({"has_children": False})
        if tag == "a" and self.levels:
            path = urlsplit(urljoin(SOURCE, attrs.get("href") or ""))
            doc_id = parse_qs(path.query).get("doc_id", [""])[0]
            if (path.scheme, path.netloc, path.path) == ("https", "tushare.pro", "/document/2") and doc_id.isdecimal():
                self.levels[-1]["doc_id"] = int(doc_id)
                self.title_parts = []

    def handle_data(self, data: str) -> None:
        if self.title_parts is not None:
            self.title_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if not self.sidebar:
            return
        if tag == "a" and self.title_parts is not None and self.levels:
            self.levels[-1]["title"] = " ".join("".join(self.title_parts).split())
            self.title_parts = None
        if tag == "li" and self.levels:
            entry = self.levels.pop()
            if not entry["has_children"] and "doc_id" in entry and "title" in entry:
                path = [ancestor["title"] for ancestor in self.levels if "title" in ancestor]
                if path:
                    self.entries.append({
                        "doc_id": entry["doc_id"],
                        "title": entry["title"],
                        "category": path[0],
                        "path": [*path, entry["title"]],
                        "document_url": f"{SOURCE}?doc_id={entry['doc_id']}",
                    })
        if tag == "nav":
            self.sidebar = False


def discover_catalog(html: str) -> dict:
    """Parse the official sidebar, preserving occurrences and their hierarchy."""
    tree = _CatalogTree()
    tree.feed(html)
    tree.close()
    if not tree.entries:
        raise ValueError("No public data documentation entries found in the Tushare sidebar")
    return {
        "source": SOURCE,
        "entry_count": len(tree.entries),
        "categories": dict(Counter(entry["category"] for entry in tree.entries)),
        "entries": tree.entries,
    }
