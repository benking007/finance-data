"""Per-table diagnostics for a single East Money collection run."""

from collections import Counter
import re

from . import ops_log


class FundQuality:
    def __init__(self):
        self.pending = 0
        self.isolated = 0
        self.transient = 0
        self.unmatched = 0
        self.causes = Counter()
        self.examples = {}

    def note(self, message, code, *, transient=False):
        # Keep each cause bounded even for errors that include IDs, dates or URLs.
        reason = re.sub(r"AN[0-9]{18}：|[0-9]{6}\.(?:SZ|SH|OF) ?", "", message)
        reason = re.sub(r"\d{4}-\d\d-\d\d|\d{4,}", "…", reason)[:56]
        if reason not in self.causes and len(self.causes) >= 20:
            reason = "其他，详见分片日志"
        self.causes[reason] += 1
        self.examples.setdefault(reason, code)
        self.transient += int(transient)

    @property
    def deferred(self):
        return self.pending + self.isolated

    def metrics(self):
        return {"pending_partitions": self.pending, "identity_partitions": self.isolated,
                "unmatched_subjects": self.unmatched, "transient_failures": self.transient}

    def finish(self, meter):
        if meter.status == "cancelled":
            return
        parts = []
        if meter.empty_partitions:
            parts.append(f"完成 {meter.completed} 片，其中空 {meter.empty_partitions} 片，写入 {meter.rows} 行")
        if not self.causes:
            if parts:
                meter.message = " · ".join(filter(None, [*parts, meter.message]))
            return
        reasons = [{"reason": reason, "count": n, "example": self.examples[reason]}
                   for reason, n in self.causes.most_common()]
        ops_log.emit("fund.quality", "WARN", kind="data", dataset_id=meter.dataset_id,
                     message="基金分片核对结果", detail={**self.metrics(), "reasons": reasons})
        if self.isolated:
            parts.append(f"身份待核 {self.isolated} 片")
        if self.pending:
            parts.append(f"披露待核 {self.pending} 片")
        if meter.failed:
            parts.append(f"失败 {meter.failed} 片")
        if meter.planned:
            left = meter.planned - meter.completed - meter.skipped - meter.failed - self.deferred
            if left > 0:
                parts.append(f"未执行 {left} 片")
        if (self.transient or len(reasons) == 1 and meter.failed == 1) and meter.message:
            parts.append(meter.message)
        for item in reasons[:3]:
            if item["reason"] in parts or (len(reasons) == 1 and meter.failed == 1 and not self.deferred):
                continue
            example = f"（如 {item['example']}）" if item["example"] else ""
            parts.append(f"{item['reason']} × {item['count']}{example}")
        meter.message = " · ".join(parts)
