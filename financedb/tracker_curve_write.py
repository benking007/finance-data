"""Order entire ETF-day observations for both live collection and repair."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json

from .business_tables import BusinessFieldError
from .tracker_grid import CLOSE_TIME, LIVE_SOURCE, MINUTES, complete, decode_intraday


BEIJING = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class CurveVersion:
    live: bool
    collected: datetime
    points: list[float]
    total: Decimal | None

    def supersedes(self, old, *, skip_unchanged=False):
        # An explicit repair owns the final close. No live retry may undo it.
        if self.live != old.live:
            return not self.live
        if (self.total is None) != (old.total is None):
            return self.total is not None
        # Resolve duplicate observations in the batch by time before dropping
        # timestamp-only changes against the stored row.
        if skip_unchanged and self.points == old.points and self.total == old.total:
            return False
        return self.collected > old.collected and len(self.points) >= len(old.points)


def curve_version(row):
    """Validate the projected record, without filling gaps from another observation."""
    try:
        live = row["source"] == LIVE_SOURCE
        stamp = datetime.fromisoformat(row["collected_at"])
        day = date.fromisoformat(row["trade_date"])
        if (not row["ts_code"] or not (live or row["source"] == "tencent") or not stamp.tzinfo
                or day.strftime("%Y%m%d") != row["trade_date"]):
            raise ValueError
        local = stamp.astimezone(BEIJING)
        if live and local.date() != day:
            raise ValueError
        if row["amount_1500"] is None:
            points = decode_intraday(row["progress"])
            if not live or local.hour * 60 + local.minute < MINUTES[len(points) - 1]:
                raise ValueError
            return CurveVersion(live, local, points, None)
        total = Decimal(row["amount_1500"])
        points = json.loads(row["progress"])
        if (not total.is_finite() or total <= 0 or not complete(points)
                or local < datetime.combine(day, CLOSE_TIME, BEIJING)):
            raise ValueError
        return CurveVersion(live, local, points, total)
    except (TypeError, ValueError, OverflowError, RecursionError, InvalidOperation) as exc:
        raise BusinessFieldError("etf_tracker_curve 的来源、交易日期、采集时间或成交曲线无效") from exc
