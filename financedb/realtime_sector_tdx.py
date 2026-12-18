"""Optional, isolated TdxAiData source for a verified, single-level industry roster.

The data-service Key belongs in the SDK's TdxAiData.ini on the collection host.
Only the vetted list of board codes is shared with the dashboard. The child
uses the official Python SDK, without access to the platform's DB settings.
"""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import local
from weakref import ref


CODES_ENV = "FINANCEDB_SECTOR_FLOW_TDX_CODES"
ENABLED_ENV = "FINANCEDB_SECTOR_FLOW_TDX_FALLBACK"
SDK_TIMEOUT = 8
_last_check = local()


def configured_codes():
    """Absence disables TDX. Never silently discard invalid or duplicate boards."""
    raw = os.environ.get(CODES_ENV, "").strip()
    if not raw:
        return ()
    codes = tuple(item.strip().upper() for item in raw.split(","))
    if (len(codes) > 1000 or len(set(codes)) != len(codes)
            or any(not re.fullmatch(r"88[012][0-9]{3}\.TDX", code) for code in codes)):
        raise ValueError("通达信行业名单有误，请核实板块代码和重复项")
    return codes


def fallback_enabled():
    return os.getenv(ENABLED_ENV, "").strip() == "1"


def check_enabled():
    return os.getenv(ENABLED_ENV, "").strip() == "check"


def _sdk_batch(tqs, codes):
    # Tushare calls these 88xxxx.TDX. TdxAiData uses the .SH market suffix.
    symbols = [code.replace(".TDX", ".SH") for code in codes]
    return [
        tqs.get_stock_info_batch(stock_list=symbols, field_list=["Name", "DelayMin"]),
        tqs.get_market_snapshot_batch(stock_list=symbols, field_list=["Now", "LastClose", "RefreshTime"]),
        tqs.get_more_info_batch(stock_list=symbols, field_list=["HqDate", "Zjl_HB"]),
    ]


def _run_worker():
    codes = configured_codes()
    if not codes or not (fallback_enabled() or check_enabled()):
        return 1
    # Both Python and native SDKs can print diagnostics. Only the JSON reply
    # goes back to the caller, never vendor logs, exception text or credentials.
    with os.fdopen(os.dup(1), "w", encoding="utf-8") as result:
        os.dup2(2, 1)
        try:
            from tdxaidata import tqs
        except ImportError:
            return 2
        json.dump(_sdk_batch(tqs, codes), result, allow_nan=False)
    return 0


def _fetch_batch(codes):
    environment = {key: os.environ[key] for key in (
        "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TEMP", "SYSTEMROOT", "LD_LIBRARY_PATH"
    ) if key in os.environ}
    environment[CODES_ENV] = ",".join(codes)
    environment[ENABLED_ENV] = "check" if check_enabled() else "1"
    try:
        response = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve()), "--collect"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=environment, timeout=SDK_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise ValueError("通达信行情请求超时") from None
    except OSError:
        raise ValueError("无法启动通达信行情采集进程") from None
    if response.returncode == 2:
        raise ValueError("通达信 SDK 不可用，请检查 tdxaidata 安装") from None
    if response.returncode:
        raise ValueError("通达信行情请求失败，请检查数据服务权限和 SDK 配置")
    try:
        return json.loads(response.stdout)
    except (ValueError, RecursionError):
        raise ValueError("通达信行情返回格式错误") from None


def fetch_rows(observed):
    if not fallback_enabled():
        raise ValueError("未启用通达信备用行情")
    codes = configured_codes()
    if not codes:
        raise ValueError("未配置通达信同层行业名单")
    return _rows(codes, observed)


def _rows(codes, observed, *, partial=False):
    # The isolated worker runs this file as a script and needs only the SDK.
    from .ingest import SHANGHAI
    from .realtime import _number, _utc_stamp

    data = _fetch_batch(codes)
    symbols = {code.replace(".TDX", ".SH") for code in codes}
    if (not isinstance(data, list) or len(data) != 3
            or any(not isinstance(part, dict) or not part.keys() <= symbols for part in data)):
        raise ValueError("通达信板块行情与配置名单不一致")

    def parse(code):
        symbol = code.replace(".TDX", ".SH")
        info, quote, flow = (part.get(symbol) for part in data)
        if not all(isinstance(part, dict) for part in (info, quote, flow)):
            raise ValueError("通达信板块行情与配置名单不一致")
        name = info.get("Name")
        if not isinstance(name, str) or not name.strip() or len(name) > 64:
            raise ValueError(f"通达信 {code} 缺少有效行业名称")
        if _number(info.get("DelayMin")) != 0:
            raise ValueError(f"通达信 {code} 未确认实时行情权限")
        # HqDate is the date of the funds record. RefreshTime belongs to the
        # matching quote, not a separate second-level funds timestamp.
        day, clock = str(flow.get("HqDate")), str(quote.get("RefreshTime")).zfill(6)
        try:
            if not re.fullmatch(r"[0-9]{14}", day + clock) or len(day) != 8:
                raise ValueError
            stamp = datetime.strptime(day + clock, "%Y%m%d%H%M%S").replace(tzinfo=SHANGHAI)
        except ValueError:
            raise ValueError(f"通达信 {code} 的交易日或行情时间无效") from None
        net = _number(flow.get("Zjl_HB"))
        if net is None or _number(net * 10000) is None:
            raise ValueError(f"通达信 {code} 缺少有效主力净额")
        close, last = _number(quote.get("Now")), _number(quote.get("LastClose"))
        if not close or close <= 0 or not last or last <= 0 or _number(100 * (close / last - 1)) is None:
            raise ValueError(f"通达信 {code} 缺少有效指数行情")
        if stamp.date() != observed.astimezone(SHANGHAI).date():
            raise ValueError(f"通达信 {code} 的资金日期与采集日不一致")
        return {"ts_code": code, "name": name.strip(), "net_amount": round(net * 10000, 2),
                "net_amount_rate": None, "pct_change": round((close / last - 1) * 100, 2),
                "close": close, "source": "通达信 TdxAiData", "source_time": _utc_stamp(stamp),
                "collected_at": _utc_stamp(observed)}

    rows = {}
    for code in codes:
        try:
            rows[code] = parse(code)
        except ValueError:
            if not partial:
                raise
    return rows


def check_batch(store, observed, primary):
    """One aggregate log event per check. Never publish partial rows or SDK diagnostics."""
    from . import ops_log
    from .ingest import SHANGHAI
    from .realtime_sector_flow import snapshot_is_fresh

    detail = {"primary_status": primary["status"], "primary_rows": primary["rows"],
              "expected": 0, "valid": 0, "quote_start": None, "quote_end": None,
              "comparable": 0, "net_changed": None}
    status = "failed"
    message = "通达信试采未完成，请核对同层行业名单"
    previous_key, previous = getattr(_last_check, "batch", (None, {}))
    _last_check.batch = (None, {})
    try:
        codes = configured_codes()
        if not codes:
            raise ValueError("未配置通达信同层行业名单")
        detail["expected"] = len(codes)
        message = "通达信试采失败，请核对 SDK、服务权限及配置"
        rows = _rows(codes, observed, partial=True)
        # The funds record has a date only. These timestamps belong to the quotes.
        times = {code: datetime.fromisoformat(r["source_time"]).astimezone(SHANGHAI) for code, r in rows.items()}
        if times:
            detail.update(quote_start=min(times.values()).isoformat(timespec="seconds"),
                          quote_end=max(times.values()).isoformat(timespec="seconds"))
        amounts = {code: rows[code]["net_amount"] for code, stamp in times.items()
                   if snapshot_is_fresh(stamp, stamp, observed, {})}
        detail["valid"] = len(amounts)
        # Only this worker's last batch (at most 1000 amounts) lives in memory.
        key = ref(store), observed.astimezone(SHANGHAI).date(), codes
        common = amounts.keys() & previous.keys() if key == previous_key else set()
        if common:
            detail.update(comparable=len(common), net_changed=sum(amounts[c] != previous[c] for c in common))
        _last_check.batch = (key, amounts)
        status = "complete" if len(amounts) == len(codes) else "partial" if amounts else "failed"
        message = f"通达信试采有效 {len(amounts)}/{len(codes)} 个板块"
        if common:
            message += f"，与上批可比 {len(common)} 个，主力净额变化 {detail['net_changed']} 个"
    except Exception:
        # Never let a diagnostic failure interrupt the primary or disclose a native SDK error.
        pass
    ops_log.emit("realtime.tdx_check", "INFO" if status == "complete" else "WARN", kind="realtime",
                 dataset_id="rt_sector_flow", source="通达信", status=status, message=message, detail=detail)


if __name__ == "__main__" and sys.argv[1:] == ["--collect"]:
    sys.exit(_run_worker())
