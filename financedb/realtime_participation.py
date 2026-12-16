"""Optional Shenwan L1 participation from an already-collected A-share batch.

No network I/O, no per-visitor stock queries. The snapshot is descriptive:
trading activity and price advances do not establish the direction of fund flows.
"""
from collections import defaultdict
from datetime import datetime, timezone
import math
import os
import re
from time import monotonic

from sqlalchemy.exc import SQLAlchemyError

from .computed import ROTATION_MIN_COVERAGE, _industry_on, _is_a_share, _memberships
from .ingest import SHANGHAI
from .realtime import REALTIME_INTERVAL, RESTRICTED_REALTIME, _number, _utc_stamp, _version, read_realtime, write_realtime
from .realtime_query import _instant
from .realtime_sector_flow import snapshot_is_fresh


DATASET = "rt_sw_participation"
ROSTER_TTL = 1800


def participation_enabled():
    return os.getenv("FINANCEDB_SW_PARTICIPATION_REALTIME", "").strip() == "1"


def _roster(store, day):
    members = _memberships(store.scan_rows(
        "index_member_all", ("ts_code", "in_date", "out_date", "l1_code", "l1_name", "l2_code", "l3_code")))
    groups = defaultdict(list)
    names = {}
    for stock, spans in members.items():
        group, name = (_industry_on(spans, day) or {}).get("L1", (None, None))
        if _is_a_share(stock) and re.fullmatch(r"[0-9]{6}\.SI", group or "") and name:
            groups[group].append(stock)
            names[group] = name
    if len(groups) != 31:
        raise ValueError(f"申万一级在册行业为 {len(groups)} 个，等待完整的 31 个行业")
    return {key: (names[key], stocks) for key, stocks in groups.items()}


def _summary(roster, quotes, now):
    # A paused stock may retain an old trade. Count only positive, timestamped
    # turnover from this session and test coverage in each industry separately.
    active = {code for code, q in quotes.items() if (_number(q.get("amount")) or 0) > 0}
    rows, stamps, amounts = {}, [], {}
    for code, (name, members) in roster.items():
        turnover, comparable, up = [], 0, 0
        for stock in members:
            if stock not in active:
                continue
            quote = quotes[stock]
            stamp = _instant(quote.get("source_time"))
            if not snapshot_is_fresh(stamp, stamp, now, {}):
                continue
            stamps.append(stamp)
            turnover.append(float(quote["amount"]))
            close, prior = _number(quote.get("close")), _number(quote.get("pre_close"))
            if close and close > 0 and prior and prior > 0:
                comparable += 1
                up += close > prior
        if len(turnover) < ROTATION_MIN_COVERAGE * len(members) or comparable < ROTATION_MIN_COVERAGE * len(turnover):
            raise ValueError(f"{name} 有效成交或可比涨跌样本不足，保留上次完整快照")
        amounts[code] = math.fsum(turnover)
        rows[code] = {"ts_code": code, "name": name, "n_members": len(members), "n_traded": len(turnover),
                      "change_count": comparable, "advancers": up, "source": "rt_k + index_member_all"}
    if not stamps or len(stamps) < ROTATION_MIN_COVERAGE * len(active):
        raise ValueError("申万行业有效样本占成交股票的比例不足，保留上次完整快照")
    if (max(stamps) - min(stamps)).total_seconds() > REALTIME_INTERVAL:
        raise ValueError("个股行情时间相差超过一轮，保留上次完整快照")
    # Give all rows a single conservative timestamp to prevent mixed-age rankings.
    source_time, collected_at = _utc_stamp(min(stamps)), _utc_stamp(now)
    total = math.fsum(amounts.values())
    for code, row in rows.items():
        row.update(amount_share=100 * (amounts[code] / total), coverage_pct=100 * len(stamps) / len(active),
                   source_time=source_time, collected_at=collected_at)
    return rows


class Participation:
    """One worker owns this small roster cache. Never reuse it across database switches."""

    def __init__(self):
        self.key = self.roster = None
        self.expires = 0

    def update(self, store, quotes, generation, cancelled, *, now=None):
        report = {"id": DATASET, "title": RESTRICTED_REALTIME[DATASET], "rows": 0, "status": "failed"}
        if not quotes:
            return report | {"message": "本轮 A 股实时快照不完整，保留上次行业快照"}
        observed = now or datetime.now(timezone.utc)
        day = observed.astimezone(SHANGHAI).date().isoformat()
        try:
            if self.key != (generation, day) or monotonic() >= self.expires:
                self.roster = _roster(store, day)
                self.key = generation, day
                self.expires = monotonic() + ROSTER_TTL
            rows = _summary(self.roster, quotes, now or datetime.now(timezone.utc))
            previous = read_realtime(store, DATASET, tuple(rows))
            if any(_version(rows[code]) < _version(old) for code, old in previous.items()):
                return report | {"message": "行情时间回退，保留上次完整快照"}
            if cancelled():
                return report | {"status": "interrupted", "message": "实时采集已停止"}
            write_realtime(store, DATASET, rows)
        except ValueError as exc:
            return report | {"message": str(exc)[:240]}
        except (SQLAlchemyError, OSError, ArithmeticError, TypeError) as exc:
            return report | {"message": f"行业参与度更新失败（{type(exc).__name__}），保留上次完整快照"}
        return report | {"status": "complete", "rows": len(rows), "message": None}
