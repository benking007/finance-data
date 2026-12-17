"""Refresh the tracker's ETF-day rows from the existing realtime worker."""

from bisect import bisect_right
import logging
import os
from time import monotonic

from sqlalchemy.exc import SQLAlchemyError

from . import official_tracker_curve
from .ingest import IngestCancelled, RequestError, _check_cancelled
from .official_sources import OfficialClient
from .realtime_sessions import mainland_trading_day
from .tracker_grid import CLOSE_TIME, GRID_HHMM, MINUTES


DATASET = "etf_tracker_curve"
BUDGET_SECONDS = 15


def tracker_enabled():
    return os.getenv("FINANCEDB_TRACKER_INTRADAY", "").strip() == "1"


def target_slots(now):
    """Shanghai clock. Wait for a settled close before requesting the last point."""
    if now.weekday() >= 5:
        return 0
    if now.time() >= CLOSE_TIME:
        return len(MINUTES)
    return min(len(MINUTES) - 1, bisect_right(MINUTES, now.hour * 60 + now.minute))


class TrackerCurveSync:
    """Remember only the current five-minute slot. Every response starts at the open."""

    def __init__(self, profile):
        self.profile = profile
        self.codes = tuple(profile["request"]["fixed_codes"])
        self.window = None
        self.pending = ()
        self.attempts = 0

    def due(self, store, now, generation, manual=False, scopes=None):
        if not tracker_enabled() or not (slots := target_slots(now)):
            return 0
        if not manual and self.window == (generation, now.date(), slots):
            # Bound retries during lunch and after the close as well as during trading.
            if not self.pending or self.attempts >= 3:
                return 0
        if scopes and "rt_etf_k" in scopes:
            return slots  # The realtime calendar already confirmed this session.
        try:
            trading = mainland_trading_day(store, now.date())
        except (SQLAlchemyError, OSError, RuntimeError) as exc:
            logging.getLogger(__name__).warning("ETF calendar unavailable (%s)", type(exc).__name__)
            return None
        if trading is None:
            return None  # Ask the existing worker to fill the missing calendar.
        return slots if trading else 0

    def update(self, store, now, generation, slots, cancelled, manual=False):
        window = generation, now.date(), slots
        if self.window != window or manual:
            if manual or self.window is None or self.window[:2] != window[:2]:
                self.pending = ()
            self.window, self.attempts = window, 0
            # Prioritize omitted funds if the last round ran out of time.
            self.pending = self.pending + tuple(code for code in self.codes if code not in self.pending)
        self.attempts += 1
        deadline = monotonic() + BUDGET_SECONDS

        def stop():
            return cancelled() or monotonic() >= deadline

        rows, failures, attempted = [], [], 0
        report = {"id": DATASET, "title": self.profile["title"], "rows": 0, "status": "failed"}
        stamp = GRID_HHMM[slots - 1]
        stage = "收盘" if slots == len(MINUTES) else "盘中"
        label = f"{now:%Y-%m-%d} {stamp[:2]}:{stamp[2:]} {stage}"
        try:
            with OfficialClient(timeout=2) as client:
                for code in self.pending:
                    if stop():
                        break
                    attempted += 1
                    try:
                        rows.append(official_tracker_curve.fetch_live(
                            client, DATASET, code, now, slots, cancelled=stop))
                    except IngestCancelled:
                        break
                    except RequestError as exc:
                        failures.append(f"{code} {exc}")
                        if exc.stop_dataset:
                            break
            _check_cancelled(cancelled)
            if rows:
                # A database switch while waiting on a lock must roll the batch back.
                counts = store.apply_business_rows(self.profile, rows, check_cancelled=lambda: _check_cancelled(cancelled))
                report["rows"] = counts["inserted"] + counts["updated"]
        except IngestCancelled:
            return {**report, "status": "interrupted", "message": "已停止同步。"}
        except Exception as exc:
            # A failure here must not discard reports for other realtime tables.
            return {**report, "message": f"{label} 同步失败（{type(exc).__name__}），保留已有数据。"}

        fetched = {row["ts_code"] for row in rows}
        # A slow first symbol must not monopolize every retry at the close.
        retry = tuple(code for code in self.pending[:attempted] if code not in fetched)
        self.pending = self.pending[attempted:] + retry
        done = len(self.codes) - len(self.pending)
        report["message"] = f"{label}，已核对 {done}/{len(self.codes)} 只，{slots}/{len(MINUTES)} 个时点。"
        if self.pending:
            report["status"] = "partial" if done else "failed"
            report["failed_segments"] = len(self.pending)
            reason = failures[0] if failures else "本轮采集超时"
            report["message"] += f"未更新 {len(self.pending)} 只，保留原值。{reason}"
        else:
            report["status"] = "complete"
        return report
