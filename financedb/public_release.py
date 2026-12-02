"""Validate immutable release metadata before serving personal API data."""

from datetime import datetime
from pathlib import Path
import re

from .business_tables import business_tables
from .storage import Store


def public_manifest(manifest):
    if not isinstance(manifest, dict) or manifest.get("type") != "financedb-release-v1":
        raise ValueError("需要使用 build-release 生成独立发布快照")
    release_id = manifest.get("release_id")
    if not isinstance(release_id, str) or not re.fullmatch(r"[0-9a-f]{32}", release_id):
        raise ValueError("发布快照缺少有效版本，请用当前版本重新构建")
    created_at = manifest.get("created_at")
    try:
        if datetime.fromisoformat(created_at).tzinfo is None:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("发布快照缺少有效时间") from None
    fields = manifest.get("fields")
    if not isinstance(fields, dict) or not fields:
        raise ValueError("发布清单没有业务字段")
    for dataset_id, columns in fields.items():
        if (dataset_id not in business_tables or not isinstance(columns, list) or not columns
                or not all(isinstance(column, str) and column in business_tables[dataset_id].c for column in columns)
                or len(set(columns)) != len(columns)):
            raise ValueError("发布清单包含未登记或重复的业务字段")
    return {"type": manifest["type"], "release_id": release_id, "created_at": created_at, "fields": fields}


def read_release(store):
    store.validate_schema()
    return public_manifest(store.read_operation("release_manifest"))


def same_store(left, right):
    if left.identity == right.identity:
        return True
    if left.backend == right.backend == "sqlite":
        try:
            return Path(left.identity[1]).samefile(right.identity[1])
        except OSError:
            return False
    return False


def open_release(url, source_url):
    store = Store(url, read_only=True)
    try:
        if source_url:
            source = Store(source_url, read_only=True)
            try:
                if same_store(store, source):
                    raise ValueError("个人 API 必须使用与采集库分离的只读发布库")
            finally:
                source.close()
        return store, read_release(store)
    except BaseException:
        store.close()
        raise
