"""Only publish a timestamp and a fixed failure category, never an upstream exception."""

import logging
import re

from sqlalchemy.exc import SQLAlchemyError

from .storage import timestamp


FLOW_TABLES = {"rt_sector_flow", "rt_market_flow"}
REASONS = {
    "timeout": "东财请求超时",
    "network": "东财连接失败",
    "incomplete": "东财板块列表不完整或重复",
    "stale": "上游时间缺失、过期或回退",
    "invalid": "上游数据未通过校验",
    "storage": "快照保存失败",
}


def _category(message):
    if status := re.match(r"东方财富 HTTP ([45]\d\d)\b", message):
        return status[1]
    if "数据库" in message or "读写失败" in message:
        return "storage"
    if "Timeout" in message:
        return "timeout"
    if any(item in message for item in ("时间", "过期", "回退")):
        return "stale"
    if any(item in message for item in ("只取到", "重复板块", "板块总数")):
        return "incomplete"
    if any(item in message for item in ("Connect", "RemoteProtocol", "Network", "ReadError")):
        return "network"
    return "invalid"


def record_attempt(store, report):
    dataset = report["id"]
    message = report.get("message") or ""
    failure = None
    if report["status"] == "failed" or "已切换到通达信" in message:
        failure = {"at": timestamp(), "category": _category(message)}
    try:
        store.write_operation("flow_attempt:" + dataset, failure)
    except (OSError, SQLAlchemyError):
        logging.getLogger(__name__).warning("Cannot record %s collection status", dataset)


def last_failure(store, dataset):
    if dataset not in FLOW_TABLES or store is None:
        return None
    try:
        value = store.read_operation("flow_attempt:" + dataset)
    except (ValueError, OSError, SQLAlchemyError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get("at"), str):
        return None
    category = str(value.get("category"))
    reason = f"东财返回 HTTP {category}" if re.fullmatch(r"[45]\d\d", category) else REASONS.get(category)
    if reason and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", value["at"]):
        return {"at": value["at"], "reason": reason}
    return None
