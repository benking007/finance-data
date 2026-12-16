"""Internet quote adapters for authorized public realtime data sources."""

from datetime import datetime, timezone
import math
import os
import re
from zoneinfo import ZoneInfo

import httpx


TENCENT_URL = "https://qt.gtimg.cn/q="
TENCENT_BATCH = 50
MAX_RESPONSE_BYTES = 256 * 1024
CHINA_TIME = ZoneInfo("Asia/Shanghai")
TENCENT_ASSIGNMENT = re.compile(r'^[ \t]*v_([a-z0-9]+)="([^"\r\n]*)";?[ \t]*\r?$', re.MULTILINE)
# The generic quote endpoint can return a different asset type for an otherwise valid symbol.
TENCENT_MAINLAND_PREFIXES = {
    "rt_k": {"SH": ("6",), "SZ": ("000", "001", "002", "003", "300", "301"), "BJ": ("920",)},
    "rt_etf_k": {
        "SH": ("510", "511", "512", "513", "515", "516", "517", "518", "520", "560",
               "561", "562", "563", "565", "566", "567", "588", "589"),
        "SZ": ("159",),
    },
    "rt_idx_k": {"SH": ("000",), "SZ": ("399",)},
    "rt_cb_k": {"SH": ("110", "111", "113", "118"), "SZ": ("123", "127", "128")},
}
TENCENT_PRICE_FIELDS = {"close": 3, "pre_close": 4, "open": 5, "high": 33, "low": 34}


def _utc_text(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _positive_number(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _tencent_symbol(dataset_id, code):
    if dataset_id == "rt_hk_k":
        return f"hk{code[:5]}" if re.fullmatch(r"[0-9]{5}\.HK", code) else None
    match = re.fullmatch(r"([0-9]{6})\.(SH|SZ|BJ)", code)
    if match is None:
        return None
    prefixes = TENCENT_MAINLAND_PREFIXES.get(dataset_id, {}).get(match[2], ())
    if not match[1].startswith(prefixes):
        return None
    return f"{match[2].lower()}{match[1]}"


def _tencent_time(value):
    value = value.strip()
    for date_format in ("%Y%m%d%H%M%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(value, date_format).replace(tzinfo=CHINA_TIME)
        except ValueError:
            continue
    return None


def _tencent_rows(payload, symbols, observed_at, *, dataset_id=None):
    rows = {}
    for match in TENCENT_ASSIGNMENT.finditer(payload):
        code = symbols.get(match[1])
        fields = match[2].split("~")
        if code is None or len(fields) <= 34:
            continue
        security_number = code.partition(".")[0]
        if fields[2].strip().zfill(len(security_number)) != security_number:
            continue
        reported_at = _tencent_time(fields[30])
        prices = {name: price for name, index in TENCENT_PRICE_FIELDS.items()
                  if (price := _positive_number(fields[index])) is not None}
        if not reported_at or reported_at > observed_at or "close" not in prices:
            continue
        if dataset_id == "rt_etf_k" and len(fields) > 37 and re.fullmatch(r"[0-9]{1,15}(?:\.[0-9]+)?", fields[37]):
            prices["amount"] = float(fields[37]) * 10000  # Tencent 万元 -> rt_etf_k 元
        rows[code] = {"ts_code": code, **prices, "source_time": _utc_text(reported_at),
                      "collected_at": _utc_text(observed_at), "source": "tencent"}
    return rows


class InternetQuotes:
    def __init__(self, *, sources=None, transport=None, timeout=2.0):
        if sources is None:
            sources = os.getenv("FINANCEDB_REALTIME_INTERNET_SOURCES", "").split(",")
        self.sources = frozenset(source.strip().lower() for source in sources if source.strip())
        self._client = httpx.Client(timeout=timeout, transport=transport)

    def close(self):
        self._client.close()

    def fetch(self, dataset_id: str, codes: tuple[str, ...]) -> dict[str, dict]:
        if "tencent" not in self.sources:
            return {}
        symbols = {}
        for code in codes:
            symbol = _tencent_symbol(dataset_id, code)
            if symbol:
                symbols[symbol] = code
        rows = {}
        requested = list(symbols)
        for offset in range(0, len(requested), TENCENT_BATCH):
            batch = requested[offset:offset + TENCENT_BATCH]
            try:
                payload = self._fetch_text(TENCENT_URL + ",".join(batch))
            except (httpx.HTTPError, UnicodeError):
                continue
            batch_symbols = {symbol: symbols[symbol] for symbol in batch}
            rows.update(_tencent_rows(payload, batch_symbols, datetime.now(timezone.utc), dataset_id=dataset_id))
        return rows

    def _fetch_text(self, url):
        with self._client.stream("GET", url) as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes():
                if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                    return ""
                data.extend(chunk)
        return data.decode("gb18030")
