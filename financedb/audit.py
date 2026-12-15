"""Compare verified upstream partitions and replay only approved differences."""

from collections import defaultdict
from datetime import datetime
from hashlib import sha256

from sqlalchemy.exc import SQLAlchemyError

from .business_tables import BusinessFieldError, business_tables, project_fields
from .catalog import retention_policy
from .ingest import (
    SHANGHAI,
    STREAMED_SEC_DATASETS, IngestCancelled, IngestError, Partition, RequestError, fetch_streamed_batch,
    fetch_validated_partition, profile_for_mode, roster_filter_key, run_ingestion,
)
from .storage import json_text, normalize_date


AUDIT_SCOPE = "按各表的近期增量窗口走查，快照表核对当前快照。结果按已核验分片统计。"
AUDIT_ACTIVE = {"starting", "running", "repairing", "stopping"}


def _changes_digest(profile, differences):
    table = business_tables[profile.get("id") or profile["api_name"]]
    optional = set(profile.get("request", {}).get("optional_response_fields", ()))
    content = sorted(json_text((kind, sorted(optional.difference(row)), project_fields(table, row)))
                     for kind, rows in differences.items() for row in rows)
    return sha256(json_text(content).encode()).hexdigest()


def _approved_repair_rows(profile, changes, source):
    if not profile.get("retain_conflicting_rows"):
        return changes
    table = business_tables[profile.get("id") or profile["api_name"]]
    keys = table.info["key_fields"]

    def identity(row):
        values = project_fields(table, row)
        return tuple(values[field] for field in keys)

    # The plan counts canonical business rows. Include their verified variants
    # so the storage layer can preserve the conflict in the same transaction.
    approved = {identity(row) for row in changes}
    return [row for row in source if identity(row) in approved]


class _Audit:
    def __init__(self, store, profiles, targets, visible, notify):
        self.store = store
        self.notify = notify
        self.results = {key: {"dataset_id": key, "status": "queued", "start": None, "end": None,
                              "missing": 0, "changed": 0, "source_rows": 0,
                              "checked_partitions": 0, "failed_partitions": 0, "message": None}
                        for key in visible}
        self.plan = []
        self._codes = {key: profiles[key].get("code_field") for key in targets}
        self._fields = defaultdict(set)
        self._filters = defaultdict(set)
        self._dated = set()
        self._verified = defaultdict(set)
        self._values = defaultdict(set)
        for key in targets:
            request = profile_for_mode(profiles[key], "incremental")["request"]
            for selector in ("code_source", "cap_code_source", "cap_code_supplement",
                             "date_code_source", "date_cap_code_source"):
                source = request.get(selector)
                if source in self._codes:
                    field = request.get(f"{selector}_field") or self._codes[source]
                    if field:
                        self._fields[source].add(field)
                        filters = request.get("code_source_filters") if selector == "code_source" else None
                        if filters:
                            self._filters[source].add(roster_filter_key(filters))
                    if selector.startswith("date_"):
                        self._dated.add(source)
            sources = (*request.get("cap_code_sources", ()), *request.get("cap_candidate_code_sources", ()))
            for source in sources:
                if self._codes.get(source):
                    self._fields[source].add(self._codes[source])

    def has_source(self, source):
        return source in self._fields

    def has_partition(self, source, partition_id):
        return partition_id in self._verified[source]

    def instrument_values(self, source, field, *, event_date=None, filters=None):
        return sorted(self._values[source, field or self._codes[source], event_date and event_date.isoformat(),
                                   roster_filter_key(filters)])

    def compare_batch(self, profile, batch, rows):
        """Diff one streamed SEC batch and keep only its digests, not its rows."""
        diff = self.store.compare_business_rows(profile, rows)
        counts = {kind: len(diff[kind]) for kind in ("missing", "changed")}
        if not any(counts.values()):
            return None
        return {"batch": batch, **counts, "source_digest": _changes_digest(profile, {"source": rows}),
                "digest": _changes_digest(profile, diff)}

    def observe(self, profile, partition_id, partition, rows, *, status, source_count, batches=None):
        dataset_id = profile.get("id") or profile["api_name"]
        # A completed split parent has no response of its own.
        if status == "complete" and not rows and not source_count:
            self._verified[dataset_id].add(partition_id)
            return {"row_count": 0}
        result = self.results.get(dataset_id)
        if result is not None:
            item = {"dataset_id": dataset_id, "partition_id": partition_id,
                    "params": partition.params, "code": partition.code, "api_name": partition.api_name,
                    "start": partition.start.isoformat() if partition.start else None,
                    "end": partition.end.isoformat() if partition.end else None}
            if batches is not None:
                counts = {kind: sum(batch[kind] for batch in batches) for kind in ("missing", "changed")}
                for batch in batches:
                    self.plan.append({**item, "batch": batch["batch"], "source_digest": batch["source_digest"],
                                      "digest": batch["digest"]})
            else:
                diff = self.store.compare_business_rows(profile, rows)
                counts = {kind: len(diff[kind]) for kind in ("missing", "changed")}
            if batches is None and any(counts.values()):
                item.update(source_digest=_changes_digest(profile, {"source": rows}),
                            digest=_changes_digest(profile, diff))
                if partition.batch_codes:
                    item.update(batch_codes=list(partition.batch_codes), control_codes=sorted(partition.control_codes),
                                expected_keys=[list(key) for key in sorted(partition.expected_keys, key=json_text)])
                self.plan.append(item)
            if partition.start is not None:
                start, end = partition.start.date().isoformat(), partition.end.date().isoformat()
                result["start"] = min(result["start"] or start, start)
                result["end"] = max(result["end"] or end, end)
            for kind, count in counts.items():
                result[kind] += count
            result["source_rows"] += source_count
            result["checked_partitions"] += 1
        if self.has_source(dataset_id):
            for row in rows:
                day = normalize_date(row.get(profile.get("date_field"))) if dataset_id in self._dated else None
                filters = [(), *(scope for scope in self._filters[dataset_id]
                                 if all(row.get(name) in accepted for name, accepted in scope))]
                for field in self._fields[dataset_id]:
                    value = row.get(field)
                    if value not in (None, ""):
                        for scope in filters:
                            self._values[dataset_id, field, None, scope].add(str(value))
                            if day:
                                self._values[dataset_id, field, day, scope].add(str(value))
            self._verified[dataset_id].add(partition_id)
        return {"row_count": len(rows)}

    def progress(self, event):
        result = self.results.get(event["dataset_id"])
        if result is None:
            return
        result["status"] = event["status"]
        result["failed_partitions"] = event["failed"]
        result["message"] = event["message"]
        self.notify(result.copy())


def compare_category(store, profiles, targets, visible, *, client, cancelled, notify):
    audit = _Audit(store, profiles, targets, visible, notify)
    report = run_ingestion(store, profiles, targets, client=client, mode="incremental",
                           cancelled=cancelled, progress=audit.progress, auditor=audit)
    if report["cancelled"]:
        return "cancelled", []
    statuses = {item["status"] for item in audit.results.values()}
    if statuses == {"complete"}:
        return "complete", audit.plan
    return ("partial" if any(item["checked_partitions"] for item in audit.results.values()) else "failed"), audit.plan


def repair_category(store, profiles, plan, *, client, cancelled, notify):
    progress = {"written": 0, "skipped": 0, "failed": 0, "total": len(plan), "processed": 0, "message": None}
    blocked = set()
    fund_roles = None
    for item in plan:
        if cancelled():
            break
        dataset_id = item["dataset_id"]
        if dataset_id in blocked:
            progress["processed"] += 1
            progress["failed"] += 1
            continue
        profile = profiles[dataset_id]
        effective = profile_for_mode(profile, "incremental")
        code_param = effective["request"].get("code_param", "ts_code")
        if code_param == profile["request"].get("code_param", "ts_code") or code_param in item["params"]:
            profile = effective
        current_membership = retention_policy(profile) == "current_membership"
        if not profile.get("offline_enabled", True) or current_membership or profile.get("replace_snapshot"):
            progress["skipped"] += 1
            progress["processed"] += 1
            reason = ("请在按表增量刷新完整快照" if profile.get("replace_snapshot") else
                      "请在数据完整性检测中同步完整名单" if current_membership else "已停止离线采集")
            progress["message"] = f"{dataset_id} · {reason}"
            notify(progress.copy())
            continue
        partition = Partition(item["params"], datetime.fromisoformat(item["start"]) if item["start"] else None,
                              datetime.fromisoformat(item["end"]) if item["end"] else None,
                              item["code"], item["api_name"],
                              expected_keys=frozenset(tuple(key) for key in item.get("expected_keys", ())),
                              batch_codes=tuple(item.get("batch_codes", ())),
                              control_codes=frozenset(item.get("control_codes", ())))
        try:
            if profile.get("fund_module"):
                from .fund_identity import master_roles
                if fund_roles is None:
                    fund_roles = master_roles(store, profiles.get("fund_basic"), datetime.now(SHANGHAI).date())
                profile = {**profile, "_fund_roles": fund_roles}
            if profile.get("api_name") in STREAMED_SEC_DATASETS:
                if item.get("batch") is None:
                    raise IngestError("该分片按批走查，请重新走查")
                fetched = fetch_streamed_batch(client, profile, partition, item["batch"], cancelled)
            else:
                fetched = fetch_validated_partition(client, profile, partition, cancelled)
            if fetched.verification_error:
                raise fetched.verification_error
            if fetched.incomplete_reason:
                raise IngestError(fetched.incomplete_reason)
            if fetched.capped:
                raise IngestError("该分片已无法验证完整性，请重新走查")
            differences = store.compare_business_rows(profile, fetched.rows)
            changes = [*differences["missing"], *differences["changed"]]
            if profile.get("retain_conflicting_rows") or not changes:
                if _changes_digest(profile, {"source": fetched.rows}) != item["source_digest"]:
                    raise IngestError("分片的上游记录已变化，请重新走查")
            if not changes:
                progress["skipped"] += 1
            elif _changes_digest(profile, differences) != item["digest"]:
                raise IngestError("差异已变化，请重新走查")
            elif not cancelled():
                applied = store.apply_business_rows(profile, _approved_repair_rows(profile, changes, fetched.rows))
                progress["written"] += applied["inserted"] + applied["updated"]
            else:
                break
        except IngestCancelled:
            break
        except (IngestError, BusinessFieldError, SQLAlchemyError) as exc:
            detail = "目标数据库操作失败" if isinstance(exc, SQLAlchemyError) else str(exc)
            progress["message"] = f"{dataset_id} · {detail}"
            progress["failed"] += 1
            if isinstance(exc, RequestError):
                if exc.invalid_token or exc.network_unavailable:
                    progress["processed"] += 1
                    break
                if exc.stop_dataset:
                    blocked.add(dataset_id)
        progress["processed"] += 1
        notify(progress.copy())
    return progress
