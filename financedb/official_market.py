"""Official and public market sources added for the market dashboard. OfficialClient does the HTTP read.

CFETS repo fixings come from the same chinamoney host as ``cn_cfets_valuation``.
Tests use fixtures and do not call these hosts.
"""

from __future__ import annotations

from urllib.parse import urlencode
import re

from .ingest import IngestError, RequestError
from .official_next import _clip, _require, _span
from .official_sources import _decimal, _num, _unique


MARKET_DATASET_IDS = (
    "cn_repo_fixing",
)

CFETS_REPO_URL = "https://www.chinamoney.org.cn/ags/ms/cm-u-bk-currency/FrrHis"
REPO_FIXINGS = {
    "FR001": "隔夜回购定盘利率",
    "FR007": "7天回购定盘利率",
    "FR014": "14天回购定盘利率",
    "FDR001": "隔夜银银间回购定盘利率",
    "FDR007": "7天银银间回购定盘利率",
    "FDR014": "14天银银间回购定盘利率",
}


def parse_repo_fixing(payload) -> list[dict]:
    """Rows of FrrHis ``records[].frValueMap``; "---" (not yet published or not fixed that day) is skipped."""
    head = payload.get("head") if isinstance(payload, dict) else None
    if not isinstance(head, dict) or str(head.get("rep_code") or "") != "200":
        message = str((head or {}).get("rep_message") or "")[:80]
        raise IngestError(f"货币网回购定盘利率接口没有成功返回{('：' + message) if message else ''}")
    records = payload.get("records")
    if not isinstance(records, list):
        raise IngestError("货币网回购定盘利率没有记录列表")
    rows = []
    for item in records:
        values = item.get("frValueMap") if isinstance(item, dict) else None
        if not isinstance(values, dict):
            raise IngestError("货币网回购定盘利率缺少 frValueMap")
        day = str(values.get("date") or "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise IngestError("货币网回购定盘利率的日期格式不对")
        for code, name in REPO_FIXINGS.items():
            number = _decimal(values.get(code))
            if number is None:
                continue
            rows.append({"rate_code": code, "rate_name": name, "trade_date": day, "rate_pct": _num(number),
                         "source": "中国货币网"})
    return _unique(rows, ("rate_code", "trade_date"))


def _repo_fixing(client, dataset_id, start, end, cancelled):
    url = CFETS_REPO_URL + "?" + urlencode({"lang": "CN", "startDate": start.isoformat(), "endDate": end.isoformat()})
    response = client._send(dataset_id, "POST", url, cancelled=cancelled, content=b"", headers={
        "Referer": "https://www.chinamoney.org.cn/",
    })
    _require(response, "货币网")
    try:
        payload = response.json()
    except ValueError as exc:
        raise RequestError("货币网回购定盘利率不是 JSON", retryable=True, stop_dataset=True) from exc
    return _clip(parse_repo_fixing(payload), "trade_date", start, end)


def query_market(client, dataset_id, api_name, profile, params, cancelled):
    """Return rows for a dashboard market dataset, or None when another module owns it."""
    if api_name not in MARKET_DATASET_IDS:
        return None
    start, end = _span(params)
    if api_name == "cn_repo_fixing":
        return _repo_fixing(client, dataset_id, start, end, cancelled)
    raise IngestError(f"未实现的市场数据集 {dataset_id}")
