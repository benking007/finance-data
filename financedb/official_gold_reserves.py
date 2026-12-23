"""IMF SDMX monthly physical monetary gold, one observation per reporter and month."""

from collections import Counter
import csv
from datetime import datetime
from decimal import Decimal, InvalidOperation
import io
import logging
import re

from .ingest import SHANGHAI, RequestError, _check_cancelled


# The SDMX data include regional totals, the IMF and BIS. Keep named reporting
# economies and the ECB's *own* position, never totals such as G163 or GX010.
REPORTERS = {
    "ABW": "阿鲁巴", "AFG": "阿富汗", "AGO": "安哥拉", "ALB": "阿尔巴尼亚", "ARE": "阿联酋",
    "ARG": "阿根廷", "AUS": "澳大利亚", "AUT": "奥地利", "AZE": "阿塞拜疆", "BDI": "布隆迪",
    "BEL": "比利时", "BGD": "孟加拉国", "BGR": "保加利亚", "BHR": "巴林", "BIH": "波黑",
    "BLR": "白俄罗斯", "BOL": "玻利维亚", "BRA": "巴西", "BRN": "文莱", "BTN": "不丹",
    "CAN": "加拿大", "CHE": "瑞士", "CHL": "智利", "CHN": "中国", "COL": "哥伦比亚",
    "COM": "科摩罗", "CYP": "塞浦路斯", "CZE": "捷克", "DEU": "德国", "DNK": "丹麦",
    "DOM": "多米尼加", "DZA": "阿尔及利亚", "ECU": "厄瓜多尔", "EGY": "埃及", "ESP": "西班牙",
    "EST": "爱沙尼亚", "ETH": "埃塞俄比亚", "EZB": "欧洲央行", "FIN": "芬兰", "FJI": "斐济",
    "FRA": "法国", "GBR": "英国", "GEO": "格鲁吉亚", "GHA": "加纳", "GIN": "几内亚",
    "GRC": "希腊", "GTM": "危地马拉", "HKG": "中国香港", "HND": "洪都拉斯", "HTI": "海地",
    "HUN": "匈牙利", "IDN": "印度尼西亚", "IND": "印度", "IRL": "爱尔兰", "IRQ": "伊拉克",
    "ISL": "冰岛", "ITA": "意大利", "JOR": "约旦", "JPN": "日本", "KAZ": "哈萨克斯坦",
    "KEN": "肯尼亚", "KGZ": "吉尔吉斯斯坦", "KHM": "柬埔寨", "KOR": "韩国", "KOS": "科索沃",
    "KWT": "科威特", "LAO": "老挝", "LBN": "黎巴嫩", "LBY": "利比亚", "LKA": "斯里兰卡",
    "LTU": "立陶宛", "LUX": "卢森堡", "LVA": "拉脱维亚", "MAR": "摩洛哥", "MDA": "摩尔多瓦",
    "MDV": "马尔代夫", "MEX": "墨西哥", "MKD": "北马其顿", "MLT": "马耳他", "MNG": "蒙古国",
    "MOZ": "莫桑比克", "MRT": "毛里塔尼亚", "MUS": "毛里求斯", "MWI": "马拉维", "MYS": "马来西亚",
    "NGA": "尼日利亚", "NLD": "荷兰", "NPL": "尼泊尔", "OMN": "阿曼", "PAK": "巴基斯坦",
    "PER": "秘鲁", "PHL": "菲律宾", "PNG": "巴布亚新几内亚", "POL": "波兰", "PRT": "葡萄牙",
    "PRY": "巴拉圭", "QAT": "卡塔尔", "ROU": "罗马尼亚", "RUS": "俄罗斯", "SAU": "沙特阿拉伯",
    "SGP": "新加坡", "SLB": "所罗门群岛", "SLV": "萨尔瓦多", "SRB": "塞尔维亚", "SUR": "苏里南",
    "SVK": "斯洛伐克", "SVN": "斯洛文尼亚", "SWE": "瑞典", "THA": "泰国", "TJK": "塔吉克斯坦",
    "TTO": "特立尼达和多巴哥", "TUN": "突尼斯", "TUR": "土耳其", "TWN": "中国台湾", "UKR": "乌克兰",
    "URY": "乌拉圭", "USA": "美国", "UZB": "乌兹别克斯坦", "VEN": "委内瑞拉", "WSM": "萨摩亚",
    "ZAF": "南非", "ZMB": "赞比亚", "ZWE": "津巴布韦",
}
# The IRFCL sector is the consolidated monetary authorities and central
# government position. S1X and S1311 are components, not additional holdings.
SECTORS = {"IRFCL": "S1XS1311", "IL": ""}
_INDICATORS = {"IRFCL": "IRFCLDT1_IRFCL56V_FTO", "IL": "RGV_REVS"}
_BASE = "https://api.imf.org/external/sdmx/3.0/data/dataflow/IMF.STA"
_TONNES_PER_OUNCE = Decimal("0.0000311034768")
MAX_TONNES = 10_000  # Reject gross scale errors. Do not guess a divisor.
_LOG = logging.getLogger(__name__)


def _invalid(source, message):
    return RequestError(f"IMF {source} 黄金储备{message}", stop_dataset=True)


def _parse(source, content, start, end, cancelled):
    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")), strict=True)
    required = {"COUNTRY", "INDICATOR", "FREQUENCY", "TIME_PERIOD", "OBS_VALUE"}
    required.add("SECTOR" if source == "IRFCL" else "UNIT")
    if not required.issubset(reader.fieldnames or ()):
        raise _invalid(source, "缺少必要的 CSV 字段")
    amounts, rejected = {}, Counter()
    for i, row in enumerate(reader):
        if i % 500 == 0:
            _check_cancelled(cancelled)
        if None in row or None in row.values():
            raise _invalid(source, "CSV 行不完整")
        if row["INDICATOR"] != _INDICATORS[source] or row["FREQUENCY"] != "M":
            raise _invalid(source, "指标或频率不符")
        # IRFCL encodes FTO in the indicator name. Its UNIT column may be empty.
        if row.get("UNIT", "") not in ({"FTO", ""} if source == "IRFCL" else {"FTO"}):
            raise _invalid(source, "实物量单位不符")
        code = row["COUNTRY"]
        if code not in REPORTERS or row.get("SECTOR", "") != SECTORS[source]:
            continue
        period = row["TIME_PERIOD"]
        # SDMX can return just the series dimensions, with no observation.
        # Only a complete CSV row with both observation fields empty qualifies.
        if period == "" and row["OBS_VALUE"] == "":
            _LOG.info("IMF %s 黄金储备跳过空序列（%s，%s 至 %s）", source, code, start, end)
            continue
        if not re.fullmatch(r"\d{4}-M(0[1-9]|1[0-2])", period):
            raise _invalid(source, f"报告月格式错误（{code}，CSV 第 {reader.line_num} 行）")
        month = period.replace("-M", "")
        if not start <= month <= end or not row["OBS_VALUE"]:
            continue
        # The SDMX 3.0 response has already expanded SCALE=6 to fine troy ounces.
        ounces = Decimal(row["OBS_VALUE"])
        if not ounces.is_finite() or not 0 < ounces <= MAX_TONNES / _TONNES_PER_OUNCE:
            if ounces != 0:
                rejected[code] += 1
            continue
        tonnes = (ounces * _TONNES_PER_OUNCE).quantize(Decimal("0.000001"))
        if tonnes and amounts.setdefault((month, code), tonnes) != tonnes:
            raise _invalid(source, f"同一报告月的实物量冲突（{code}，{month}）")
    if rejected:
        _LOG.warning("IMF %s 黄金储备剔除超出合理范围的观测（按主体统计）%s", source, dict(rejected))
    if not amounts:
        raise _invalid(source, "未返回有效的月度实物量")
    return amounts


def fetch(client, dataset_id, start, end, cancelled):
    """Fetch both sources before returning any rows. Never replace a failed feed with the other."""
    retrieved = datetime.now(SHANGHAI).date().isoformat()
    selected = {}
    for source, indicator in _INDICATORS.items():
        _check_cancelled(cancelled)
        dimension = "*" if source == "IRFCL" else "FTO"
        response = client._send(
            dataset_id, "GET", f"{_BASE}/{source}/~/*.{indicator}.{dimension}.M",
            headers={"Accept": "application/vnd.sdmx.data+csv;version=2.0.0"},
            params={"c[TIME_PERIOD]": f"ge:{start:%Y-M%m}+le:{end:%Y-M%m}"}, cancelled=cancelled,
        )
        if response.status_code != 200:
            raise _invalid(source, f"请求失败（HTTP {response.status_code}）")
        try:
            amounts = _parse(source, response.content, start.strftime("%Y%m"), end.strftime("%Y%m"), cancelled)
        except (csv.Error, UnicodeDecodeError, InvalidOperation) as exc:
            raise _invalid(source, "实物量或 CSV 格式错误") from exc
        # Partial bulk replies can silently replace IRFCL with IL for the missing
        # reporters. A year-long request should include many closed months.
        if (end - start).days >= 330 and max(Counter(m for m, _ in amounts).values()) < 50:
            raise _invalid(source, "返回的主体过少，请检查上游数据是否完整")
        for key, tonnes in amounts.items():
            selected.setdefault(key, (source, tonnes))
    return [
        {"month": month, "country_code": code, "country_name": REPORTERS[code],
         "tonnes": float(tonnes), "source": source, "sector": SECTORS[source], "retrieved_on": retrieved}
        for (month, code), (source, tonnes) in sorted(selected.items())
    ]
