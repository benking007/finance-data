"""Optional, dated, read-only study exports. See docs/dashboard-study-updates.md.

These are replacements for a dated attachment only. No credentials, network
requests, user-supplied paths or access to the business database.
"""

from datetime import date
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re


LOG = logging.getLogger(__name__)
_LIMIT = 65536


@lru_cache(maxsize=2)
def _reference(topic):
    path = Path(__file__).with_name("dashboard_static") / (topic + ".json")
    data = json.loads(path.read_text(encoding="utf8"))
    if topic == "dividend":
        return data["yieldDate"], {r["name"]: r for r in data["indices"]}
    return data["policy"]["hikeProb"]["date"], {}


def _percent(x):
    return type(x) in (int, float) and 0 <= x <= 100


def _dividend(batch, indices):
    if (batch.get("metric") != "index_gross_yield_pct_5y_percentile"
            or batch.get("source") not in ("iFinD", "Wind", "iFinD + Wind")):
        return None
    rows = batch.get("indices")
    if not isinstance(rows, list) or len(rows) != len(indices):
        return None
    checked = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"name", "gross", "percentile"}:
            return None
        name, gross, rank = row["name"], row["gross"], row["percentile"]
        if not isinstance(name, str) or name not in indices or name in checked:
            return None
        original = indices[name]
        # Only keep an existing gap. Never combine dates to complete a rank.
        if not _percent(gross) and not (gross is None and original["gross"] is None):
            return None
        if not _percent(rank) and not (rank is None and original["shortHistory"]):
            return None
        if gross is None and rank is not None:
            return None
        checked[name] = {"gross": gross, "percentile": rank}
    return {"source": batch["source"], "indices": checked}


def _fedwatch(batch, day):
    if batch.get("metric") != "target_range_probability_pct" or batch.get("source") != "CME FedWatch":
        return None
    meeting = date.fromisoformat(batch["meeting"])
    rows = batch.get("ranges")
    if (meeting.isoformat() != batch["meeting"] or meeting <= day
            or not isinstance(rows, list) or not 1 <= len(rows) <= 32):
        return None
    result = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"lowerBp", "upperBp", "probability"}:
            return None
        lo, hi = row["lowerBp"], row["upperBp"]
        if (type(lo) is not int or type(hi) is not int or not -10000 <= lo < hi <= 10000
                or hi - lo != 25 or not _percent(row["probability"])):
            return None
        result.append(row)
    result.sort(key=lambda r: r["lowerBp"])
    if any(a["upperBp"] > b["lowerBp"] for a, b in zip(result, result[1:])):
        return None
    if abs(sum(r["probability"] for r in result) - 100) > 0.100001:
        return None
    return {"meeting": meeting.isoformat(), "ranges": result}


def read_export(topic, today):
    directory = os.getenv("FINANCEDB_DASHBOARD_STUDY_DIR", "").strip()
    if not directory or topic not in ("dividend", "fedscope"):
        return {}
    prefix = "dividend" if topic == "dividend" else "fedwatch"
    root = Path(directory)
    rejected = False
    try:
        if not root.is_absolute() or root.is_symlink():
            raise ValueError
        cutoff, indices = _reference(topic)
        candidates = sorted((p for p in root.iterdir()
                             if re.fullmatch(prefix + r"-[0-9]{4}-[0-9]{2}-[0-9]{2}\.json", p.name)),
                            reverse=True)
        for path in candidates:
            stamp = path.stem[-10:]
            if stamp <= cutoff:
                break
            try:
                day = date.fromisoformat(stamp)
                if day > today or path.is_symlink() or not path.is_file():
                    raise ValueError
                with path.open("rb") as handle:
                    raw = handle.read(_LIMIT + 1)
                if len(raw) > _LIMIT:
                    raise ValueError
                batch = json.loads(raw.decode("utf8"))
                if not isinstance(batch, dict) or batch.get("asOf") != stamp:
                    raise ValueError
                data = _dividend(batch, indices) if topic == "dividend" else _fedwatch(batch, day)
                if data is None:
                    raise ValueError
                return {prefix: {"asOf": stamp, **data}, "exportWarning": rejected}
            except (OSError, KeyError, TypeError, ValueError, RecursionError):
                LOG.warning("dashboard study export rejected: %s %s", prefix, stamp)
                rejected = True
    except (OSError, ValueError):
        LOG.warning("dashboard study export directory unavailable: %s", prefix)
        rejected = True
    return {"exportWarning": True} if rejected else {}
