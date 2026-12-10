"""Rename stored item codes after a parser changed its code scheme.

Mappings live in catalog/code_migrations.json. A preview only reads; applying
runs in a workbench job, one code per transaction, so a stop leaves every code
either fully moved or untouched and the next run picks up the rest. Codes that
are neither a mapped legacy code nor a mapping target are listed, never guessed.
"""

from __future__ import annotations

from hashlib import sha256
import json

from .business_tables import business_columns, business_tables
from .catalog import CATALOG_DIR
from .targets import WORKBENCH_JOB, WorkbenchOnly, workbench_store_owner


def load_migrations() -> dict[str, dict]:
    payload = json.loads((CATALOG_DIR / "code_migrations.json").read_text(encoding="utf-8"))
    migrations = {}
    for item in payload["migrations"]:
        if item["id"] in migrations:
            raise ValueError(f"代码迁移 ID 重复：{item['id']}")
        if item["dataset_id"] not in business_tables:
            raise ValueError(f"代码迁移 {item['id']} 的数据表不存在：{item['dataset_id']}")
        legacy = [entry["legacy"] for entry in item["mapping"]]
        targets = [entry["code"] for entry in item["mapping"]]
        if len(set(legacy)) != len(legacy) or len(set(targets)) != len(targets):
            raise ValueError(f"代码迁移 {item['id']} 的映射不是一对一")
        unchanged = {entry["legacy"] for entry in item["mapping"] if entry["legacy"] == entry["code"]}
        stray = (set(legacy) & set(targets)) - unchanged
        if stray:
            raise ValueError(f"代码迁移 {item['id']} 的旧代码与其他行的新代码重名：" + "、".join(sorted(stray)))
        migrations[item["id"]] = item | {
            "by_legacy": {entry["legacy"]: (entry["code"], entry["name"]) for entry in item["mapping"]},
            "targets": set(targets),
        }
    return migrations


def _span(dates):
    ordered = sorted(day for day in dates if day)
    return (ordered[0], ordered[-1]) if ordered else (None, None)


def preview(store, migration, *, sample_limit=20) -> dict:
    """Read the table and report what applying would do. Writes nothing."""
    dataset_id, code_field, name_field = migration["dataset_id"], migration["code_field"], migration["name_field"]
    table = business_tables[dataset_id]
    date_field = table.info["profile"]["date_field"]
    fields = [column.name for column in business_columns(table)]
    compared = [name for name in fields if name not in {code_field, name_field}]
    by_code: dict[str, dict[str, dict]] = {}
    for row in store.scan_rows(dataset_id, fields):
        by_code.setdefault(row[code_field], {})[row[date_field]] = row
    summary = {"dataset_id": dataset_id, "mapping_size": len(migration["by_legacy"]), "rows": 0,
               "pending_rows": 0, "current_rows": 0, "conflicts": 0, "conflicts_differing": 0,
               "mapped": [], "unmapped": [], "conflict_samples": []}
    for code, rows in sorted(by_code.items()):
        summary["rows"] += len(rows)
        first, last = _span(rows)
        target = migration["by_legacy"].get(code)
        if target is not None and target[0] != code:
            new_code, new_name = target
            held = by_code.get(new_code, {})
            clashes = [day for day in rows if day in held]
            differing = [day for day in clashes if any(rows[day][name] != held[day][name] for name in compared)]
            for day in differing[:max(0, sample_limit - len(summary["conflict_samples"]))]:
                changed = [name for name in compared if rows[day][name] != held[day][name]]
                summary["conflict_samples"].append({
                    "old_code": code, "new_code": new_code, "date": day, "fields": changed,
                    "old": {name: rows[day][name] for name in changed},
                    "kept": {name: held[day][name] for name in changed}})
            summary["mapped"].append({"legacy": code, "code": new_code, "name": new_name, "rows": len(rows),
                                      "min_date": first, "max_date": last, "conflicts": len(clashes),
                                      "conflicts_differing": len(differing)})
            summary["pending_rows"] += len(rows)
            summary["conflicts"] += len(clashes)
            summary["conflicts_differing"] += len(differing)
        elif code in migration["targets"]:
            summary["current_rows"] += len(rows)
        else:
            names = sorted({str(row.get(name_field) or "") for row in rows.values()})
            summary["unmapped"].append({"code": code, "rows": len(rows), "min_date": first, "max_date": last,
                                        "names": names[:5]})
    summary["legacy_codes"] = len(summary["mapped"])
    summary["unmapped_rows"] = sum(item["rows"] for item in summary["unmapped"])
    summary["fingerprint"] = sha256(json.dumps(
        [summary["mapped"], summary["unmapped"], summary["rows"]], ensure_ascii=False, sort_keys=True,
    ).encode()).hexdigest()[:16]
    return summary


def apply(store, migration, plan, *, cancelled=lambda: False, notify=None) -> dict:
    """Move each mapped legacy code in ``plan``; a date the new code already holds keeps the new row."""
    owner = workbench_store_owner(store)
    if owner and not WORKBENCH_JOB.get():
        raise WorkbenchOnly(owner)
    progress = {"total": len(plan["mapped"]), "processed": 0, "moved": 0, "dropped": 0,
                "dropped_differing": 0, "current_code": None, "samples": []}
    for item in plan["mapped"]:
        if cancelled():
            break
        progress["current_code"] = item["legacy"]
        result = store.relabel_code(
            migration["dataset_id"], code_field=migration["code_field"], name_field=migration["name_field"],
            old_code=item["legacy"], new_code=item["code"], new_name=item["name"],
            sample_limit=max(0, 20 - len(progress["samples"])))
        progress["processed"] += 1
        for key in ("moved", "dropped", "dropped_differing"):
            progress[key] += result[key]
        progress["samples"].extend(result["samples"])
        if notify is not None:
            notify(dict(progress))
    progress["current_code"] = None
    return progress
