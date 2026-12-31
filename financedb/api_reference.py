"""Human-readable reference metadata for the application's read API."""

from __future__ import annotations

import json
from urllib.parse import quote

from .catalog import is_tushare_link


API_TITLE = "金融数据库 API"
API_VERSION = "1.0"
API_KEY_HEADER = "X-API-Key"
MAX_QUERY_YEARS = 25


def dataset_paths(directory: dict) -> dict[str, list[str]]:
    """Map each registered dataset to its place in the official catalog."""
    paths = {}
    for entry in directory["entries"]:
        for dataset_id in entry.get("profile_ids", ()):
            paths.setdefault(dataset_id, entry["path"])
    return paths


def dataset_entry(profile: dict, path: list[str] | None, *, columns=None, csv_allowed=False, show_source=False) -> dict:
    def dimension(name):
        field = profile.get(name)
        return field if columns is None or field in columns else None

    result = {
        "id": profile["id"],
        "title": profile["title"],
        "category": profile["category"],
        "path": path or [profile["category"], profile["title"]],
        "description": profile.get("description") or "",
        "mode": profile.get("mode"),
        "code_field": dimension("code_field"),
        "date_field": dimension("date_field"),
        "can_export": csv_allowed,
    }
    source = profile.get("doc_url") or profile.get("source_url")
    if show_source and source:
        result["source_url"] = source
        result["source_doc_url"] = source if is_tushare_link(source) else None
    return result


def _parameter(name, description, *, kind="string", location="query", required=False, **constraints):
    return {"name": name, "location": location, "type": kind, "required": required, "description": description, **constraints}


def _field(name, kind, description):
    return {"name": name, "type": kind, "description": description}


def _operation(id, title, path, description, parameters, fields, example, **extra):
    return {"id": id, "title": title, "method": "GET", "path": path, "description": description,
            "parameters": parameters, "response_fields": fields, "response_example": example, **extra}


def _generic_dataset_parameter(example):
    return _parameter("dataset_id", "已授权的数据集 ID，可从数据集列表获取。", location="path", required=True, example=example)


def _dataset_url(dataset):
    dataset_id = quote(dataset["id"], safe="") if dataset else "{dataset_id}"
    return f"/v1/datasets/{dataset_id}"


def _coverage_fields(*, local):
    fields = [
        _field("id", "string", "数据集 ID。"),
        _field("title", "string", "数据集名称。"),
        _field("category", "string", "所属一级分类。"),
        _field("description", "string", "数据范围或含义。"),
        _field("mode", "string", "采集方式，例如 history、snapshot 或 file。"),
        _field("history_start", "string / null", "已知的上游历史起点。"),
        _field("code_field", "string / null", "可按 code 筛选的字段。"),
        _field("date_field", "string / null", "可按 start 和 end 筛选的字段。"),
        _field("row_count", "integer", "当前目标库或发布库的记录数。"),
        _field("queryable", "boolean", "数据集是否提供记录查询。"),
        _field("min_date", "string / null", "已入库记录的最早日期。"),
        _field("max_date", "string / null", "已入库记录的最新日期。表级最新日期不能证明单只股票已更新。"),
        _field("last_sync", "string / null", "最近一次成功同步的时间。"),
        _field("can_export", "boolean", "当前密钥是否具有 CSV 权限。"),
    ]
    if local:
        fields.extend((
            _field("complete_partitions", "integer", "已完成的分片数。"),
            _field("pending_partitions", "integer", "待处理的分片数。"),
            _field("source_url", "string / null", "上游来源文档。"),
            _field("source_doc_url", "string / null", "管理员可见的上游文档链接，其他用户为 null。"),
            _field("storage_table", "string / null", "管理员可见的业务物理表名。"),
        ))
    else:
        fields.extend((
            _field("point_in_time", "string", "时点口径。latest 表示最新入库值；as_reported 表示可按公告日做 as_of 筛选。"),
            _field("point_in_time_note", "string", "时点口径说明。默认返回最新入库值，不是回测时点值。"),
            _field("complete_date", "string / null", "最近一次覆盖达标的日期。陆续披露表用它判断可用日期。"),
            _field("coverage_ratio", "number / null", "最新一期的覆盖比例。"),
            _field("updated", "boolean", "最新一期覆盖是否达标。这不是单只股票已经更新。"),
            _field("coverage_pending", "boolean", "覆盖计算尚未完成时出现，下次查询再取结果。"),
            _field("coverage_unavailable", "boolean", "本次无法核对覆盖时出现。"),
            _field("staggered", "boolean", "是否为陆续披露表。"),
        ))
    return fields


def _dataset_example(dataset, csv_allowed, *, local=False):
    example = {"id": dataset["id"], "title": dataset["title"], "category": dataset["category"],
               "code_field": dataset.get("code_field"), "date_field": dataset.get("date_field"),
               "row_count": 0, "can_export": csv_allowed}
    if not local:
        example.update(min_date=None, max_date=None, point_in_time="latest",
                       complete_date=None, coverage_ratio=None, updated=False)
    return example


def _definition_operation(dataset, preferred, fields=(), *, local, csv_allowed):
    entry = dataset or preferred
    example = _dataset_example(entry, csv_allowed, local=local) | {"fields": list(fields[:3]), "key": []}
    coverage = _coverage_fields(local=local)
    coverage.extend((
        _field("fields", "array<object>", "当前可读取字段的名称、类型、单位和说明。"),
        _field("key", "array<string>", "可见的业务键字段，可能为空。"),
    ))
    return _operation("definition", "数据集定义", _dataset_url(dataset),
                      "读取一个数据集的字段字典和入库覆盖范围。", [_generic_dataset_parameter(entry["id"])], coverage, example)


# Synthetic rows for the public reference. They illustrate field shape only.
_OFFICIAL_SAMPLES = {
    "sec_filing_index": {
        "query": {"code": "0000320193", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "cik": "0000320193", "company_name": "Example Issuer", "form_type": "10-K",
            "filing_date": "2024-01-02", "accession": "0000320193-24-000001",
            "filename": "edgar/data/320193/000032019324000001/0000320193-24-000001.txt",
        },
    },
    "sec_company_facts": {
        "query": {"code": "0000320193", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "cik": "0000320193", "entity_name": "Example Issuer", "taxonomy": "us-gaap", "tag": "Assets",
            "unit": "USD", "start_date": "point", "end_date": "2023-09-30", "filed_date": "2024-01-02",
            "accession": "0000320193-24-000001", "frame": "CY2023", "form": "10-K", "fy": "2023", "fp": "FY",
            "value": "100",
        },
    },
    "sec_form4_trade": {
        "query": {"code": "0000320193", "start": "2024-01-03", "end": "2024-01-03"},
        "row": {
            "accession": "0000320193-24-000002", "row_seq": "1", "filed_date": "2024-01-03",
            "issuer_cik": "0000320193", "issuer_name": "Example Issuer", "issuer_ticker": "EXM",
            "owner_cik": "0001214156", "owner_name": "Example Insider", "is_director": "1", "is_officer": "1",
            "is_ten_percent": "0", "officer_title": "CEO", "transaction_kind": "non_derivative",
            "transaction_date": "2024-01-02", "transaction_code": "S", "acquired_disposed": "D",
            "shares": "1000", "price": "180.5", "shares_owned_following": "5000", "is_10b5_1": "1",
            "security_title": "Common Stock",
        },
    },
    "sec_13f_holding": {
        "query": {"code": "0001067983", "start": "2022-11-14", "end": "2022-11-14"},
        "row": {
            "accession": "0001067983-22-000001", "row_seq": "1", "filed_date": "2022-11-14",
            "period_of_report": "2022-09-30", "filer_cik": "0001067983", "filer_name": "Example Adviser",
            "cusip": "037833100", "issuer_name": "Example Issuer", "class_title": "COM",
            "value_usd": "1000000", "value_reported": "1000", "value_unit": "USD_THOUSANDS",
            "shares": "10", "share_type": "SH", "put_call": "", "investment_discretion": "SOLE",
            "voting_sole": "10", "voting_shared": "0", "voting_none": "0",
        },
    },
    "nyfed_reference_rate": {
        "query": {"code": "SOFR", "start": "2024-01-08", "end": "2024-01-08"},
        "row": {
            "rate_code": "SOFR", "effective_date": "2024-01-08", "percent_rate": "5.31",
            "percentile_1": "5.25", "percentile_25": "5.30", "percentile_75": "5.32", "percentile_99": "5.40",
            "volume_billions": "1200", "target_rate_from": None, "target_rate_to": None, "revision_indicator": "",
        },
    },
    "treasury_auction": {
        "query": {"code": "91282CJL6", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "cusip": "91282CJL6", "auction_date": "2024-01-02", "security_type": "Note", "security_term": "10-Year",
            "issue_date": "2024-01-16", "maturity_date": "2034-01-15", "high_yield": "4.1",
            "high_discount_rate": None, "interest_rate": "4.125", "bid_to_cover_ratio": "2.5",
            "offering_amt": "40000000000", "total_accepted": "40000000000",
        },
    },
    "treasury_avg_rate": {
        "query": {"code": "Marketable", "start": "2024-01-31", "end": "2024-01-31"},
        "row": {
            "record_date": "2024-01-31", "security_type_desc": "Marketable", "security_desc": "Treasury Notes",
            "avg_interest_rate_amt": "2.85",
        },
    },
    "dol_ui_claims": {
        "query": {"code": "INITIAL_CLAIMS", "start": "2024-01-06", "end": "2024-01-06"},
        "row": {
            "series_id": "INITIAL_CLAIMS", "week_ending": "2024-01-06", "value": "200000", "unit": "人",
            "source": "DOL ETA", "retrieved_on": "2024-01-11",
        },
    },
    "bls_u6": {
        "query": {"code": "LNS13327709", "start": "2024-01-01", "end": "2024-01-01"},
        "row": {
            "series_id": "LNS13327709", "obs_date": "2024-01-01", "value": "7.2", "unit": "%",
            "seasonal": "S", "source": "BLS", "retrieved_on": "2024-01-11",
        },
    },
    "bls_release_calendar": {
        "query": {"start": "2024-01-10", "end": "2024-01-10"},
        "row": {
            "release_date": "2024-01-10", "release_time_et": "08:30", "release_name": "Employment Situation",
            "timezone": "America/New_York", "source": "BLS", "retrieved_on": "2024-01-11",
        },
    },
    "cn_credit_curve": {
        "query": {"code": "mtn_aaplus_minus_cdb", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "curve_id": "mtn_aaplus_minus_cdb", "curve_name": "AA+中票减国开（同期限，基点）",
            "trade_date": "2024-01-02", "term": "10", "yield_pct": None, "spread_bp": "50",
            "spread_basis": "mtn_aaplus - cdb, same term, basis points", "source": "中债官网-到期",
        },
    },
    "cn_repo_fixing": {
        "query": {"code": "FDR007", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "rate_code": "FDR007", "rate_name": "7天银银间回购定盘利率", "trade_date": "2024-01-02",
            "rate_pct": "1.76", "source": "中国货币网",
        },
    },
    "global_asset_daily": {
        "query": {"code": "OIL", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "ts_code": "OIL", "name": "ICE布伦特原油连续", "trade_date": "2024-01-02", "open": "77.04",
            "high": "79", "low": "75.72", "close": "75.89", "vol": "2000", "source": "新浪财经",
        },
    },
    "etf_tracker_curve": {
        "query": {"code": "510300.SH", "start": "2026-12-16", "end": "2026-12-16"},
        "row": {"ts_code": "510300.SH", "trade_date": "20261216",
                "progress": json.dumps([round(i / 48, 7) for i in range(1, 49)], separators=(",", ":")),
                "amount_1500": 120000000.0, "source": "tencent", "collected_at": "2026-12-16T15:10:00+08:00"},
    },
    "imf_gold_reserves": {
        "query": {"code": "CHN", "start": "2026-10-01", "end": "2026-10-31"},
        "row": {"month": "202610", "country_code": "CHN", "country_name": "中国", "tonnes": 2400.0,
                "source": "IRFCL", "sector": "S1XS1311", "retrieved_on": "2026-12-16"},
    },
    "us_event_calendar": {
        "query": {"start": "2026-12-17", "end": "2026-12-17"},
        "row": {"release_date": "2026-12-17", "event_id": "nyfed:example", "release_time_et": "08:30",
                "event_name": "费城联储制造业调查", "period": "2026-12", "category": "增长", "source": "NYFed",
                "source_url": "https://www.newyorkfed.org/research/calendars", "status": "scheduled",
                "retrieved_on": "2026-12-16"},
    },
    "fed_official_speeches": {
        "query": {"start": "2026-12-10", "end": "2026-12-10"},
        "row": {"speech_id": "example", "speech_date": "2026-12-10", "published_at": None,
                "institution": "Federal Reserve Board", "speaker": "Example", "title": "Economic Outlook",
                "kind": "speech", "source_url": "https://www.federalreserve.gov/newsevents/speeches.htm",
                "retrieved_on": "2026-12-10"},
    },
    "sina_flash_news": {
        "query": {"start": "2026-12-11", "end": "2026-12-11"},
        "row": {
            "news_id": "4912345", "pub_date": "2026-12-11", "pub_time": "2026-12-11 09:30:00",
            "title": "央行开展逆回购操作", "content": "今日开展 1000 亿元 7 天逆回购操作。", "tags": "焦点,宏观",
            "url": "https://finance.sina.cn/7x24/2026-12-11/detail-example.d.html", "source": "新浪财经 7×24",
        },
    },
    "fred_us_macro": {
        "query": {"code": "CPIAUCSL", "start": "2024-01-01", "end": "2024-01-01"},
        "row": {
            "series_id": "CPIAUCSL", "series_title": "美国 CPI 同比", "obs_date": "2024-01-01",
            "value": "3.1", "raw_value": "308.4", "source_obs_date": "2024-01-01", "unit": "%",
            "transform": "yoy", "source": "fredgraph.csv",
        },
    },
    "eia_weekly_petroleum": {
        "query": {"code": "WCESTUS1", "start": "2024-01-05", "end": "2024-01-05"},
        "row": {
            "series_id": "WCESTUS1", "series_title": "美国商业原油库存（不含战略储备）", "obs_date": "2024-01-05",
            "value": "420000", "unit": "千桶", "source": "EIA",
        },
    },
    "eia_monthly_supply": {
        "query": {"code": "permian", "start": "2024-01-31", "end": "2024-01-31"},
        "row": {
            "series_id": "permian", "series_title": "Permian", "obs_date": "2024-01-31",
            "value": "5.8", "unit": "百万桶/日", "vintage": "March 2024", "source": "EIA STEO",
        },
    },
    "fred_us_series": {
        "query": {"code": "BAMLC0A0CM", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "series_id": "BAMLC0A0CM", "series_title": "美国投资级期权调整利差（ICE BofA）",
            "obs_date": "2024-01-02", "value": "1.05", "raw_value": "1.05", "source_obs_date": "2024-01-02",
            "unit": "百分点", "transform": "raw", "source": "fredgraph.csv",
        },
    },
    "cn_retail": {
        "query": {"code": "110232455", "start": "2024-02-29", "end": "2024-02-29"},
        "row": {
            "indicator_code": "110232455", "indicator_name": "城镇", "period_end": "2024-02-29",
            "value": "100.1", "unit": "见指标说明", "pub_date": "2024-03-18", "source": "国家统计局",
        },
    },
    "cn_fai": {
        "query": {"code": "110115280", "start": "2024-02-29", "end": "2024-02-29"},
        "row": {
            "indicator_code": "110115280", "indicator_name": "其中：国有控股", "period_end": "2024-02-29",
            "value": "4.2", "unit": "%", "pub_date": "2024-03-18", "source": "国家统计局",
        },
    },
    "cn_goods_trade": {
        "query": {"code": "210032348", "start": "2024-02-29", "end": "2024-02-29"},
        "row": {
            "indicator_code": "210032348", "indicator_name": "当月出口减进口", "period_end": "2024-02-29",
            "value": "10", "unit": "亿元", "pub_date": "2024-03-18", "source": "国家统计局（海关总署）",
        },
    },
    "cn_dev_inv": {
        "query": {"code": "110116170", "start": "2024-02-29", "end": "2024-02-29"},
        "row": {
            "indicator_code": "110116170", "indicator_name": "房地产开发投资（亿元）累计额", "period_end": "2024-02-29",
            "value": "100", "unit": "亿元", "pub_date": "2024-03-18", "source": "国家统计局",
        },
    },
    "cn_budget_exp": {
        "query": {"code": "110002480", "start": "2024-02-29", "end": "2024-02-29"},
        "row": {
            "indicator_code": "110002480", "indicator_name": "全国一般公共预算累计支出", "period_end": "2024-02-29",
            "value": "1234.5", "unit": "亿元", "pub_date": "2024-03-18", "source": "财政部",
        },
    },
    "cn_rmb_credit": {
        "query": {"code": "各项存款", "start": "2024-01-31", "end": "2024-01-31"},
        "row": {
            "item_code": "各项存款", "item_name": "各项存款", "period_end": "2024-01-31",
            "value": "100.5", "unit": "亿元", "source": "中国人民银行",
        },
    },
    "cn_bop_bpm6": {
        "query": {"code": "110349001", "start": "2024-03-31", "end": "2024-03-31"},
        "row": {
            "indicator_code": "110349001", "indicator_name": "金融账户差额（BPM6单季）", "period_end": "2024-03-31",
            "value": "12.5", "unit": "亿美元", "pub_date": "2024-06-28", "source": "国家外汇管理局",
        },
    },
    "us_tic_ltn": {
        "query": {"code": "TIC_LT_NOTES", "start": "2024-01-31", "end": "2024-01-31"},
        "row": {
            "series_id": "TIC_LT_NOTES", "series_title": "外国及国际组织净买入美国长期国债（不含 Bills）",
            "obs_date": "2024-01-31", "value": "5000", "unit": "百万美元", "source": "美国财政部 TIC",
        },
    },
    "cn_cfets_valuation": {
        "query": {"code": "230001.IB", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "bond_code": "230001.IB", "bond_name": "示例国债", "value_date": "2024-01-02",
            "clean_price": "100.1", "dirty_price": "101.2", "yield_pct": "2.35",
            "duration": "8.1", "convexity": "80", "bpv": "0.08", "source": "中国货币网",
        },
    },
    "cftc_comex_gold": {
        "query": {"start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "report_date": "2024-01-02", "noncomm_long": "200", "noncomm_short": "80",
            "noncomm_net": "120", "open_interest": "500", "source": "CFTC",
        },
    },
    "ecb_key_rate": {
        "query": {"code": "DFR", "start": "2024-01-01", "end": "2024-01-01"},
        "row": {
            "series_id": "DFR", "series_title": "存款便利", "obs_date": "2024-01-01",
            "value": "4", "unit": "%", "source": "ECB",
        },
    },
    "ecb_yield_curve": {
        "query": {"code": "AAA", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "curve_id": "AAA", "tenor": "10Y", "obs_date": "2024-01-02",
            "value": "2.5", "unit": "%", "source": "ECB",
        },
    },
    "ecb_fx": {
        "query": {"code": "USD", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "currency": "USD", "obs_date": "2024-01-02", "rate": "1.09",
            "quote": "foreign per 1 EUR", "source": "ECB",
        },
    },
    "bis_policy_rate": {
        "query": {"code": "US", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "ref_area": "US", "area_name": "United States", "obs_date": "2024-01-02",
            "rate": "5.5", "unit": "%", "source": "BIS",
        },
    },
    "fed_h6_money": {
        "query": {"code": "M2SL", "start": "2024-01-31", "end": "2024-01-31"},
        "row": {
            "series_id": "M2SL", "series_title": "M2", "obs_date": "2024-01-31",
            "value": "21000", "multiplier": "1000000000", "unit": "Bil. of $", "source": "Federal Reserve Board",
        },
    },
    "fed_h10_fx": {
        "query": {"code": "RXI_N.A", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "series_id": "RXI_N.A", "currency": "JPY", "obs_date": "2024-01-02",
            "rate": "148.2", "quote": "JPY per 1 USD", "unit": "JPY", "source": "Federal Reserve Board",
        },
    },
    "cftc_futures_cot": {
        "query": {"code": "067651", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "market_code": "067651", "market_name": "WTI CRUDE OIL", "report_date": "2024-01-02",
            "noncomm_long": "300", "noncomm_short": "100", "noncomm_net": "200",
            "open_interest": "800", "source": "CFTC",
        },
    },
    "eia_weekly_stocks": {
        "query": {"code": "WCSSTUS1", "start": "2024-01-05", "end": "2024-01-05"},
        "row": {
            "series_id": "WCSSTUS1", "series_title": "美国战略储备原油库存", "obs_date": "2024-01-05",
            "value": "360000", "unit": "千桶", "source": "EIA",
        },
    },
    "lme_closing_stock": {
        "query": {"code": "CA", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "metal_code": "CA", "trade_date": "2024-01-02", "inventory_close": "100",
            "unit": "公吨", "source": "LME",
        },
    },
    "issuer_bullion_holding": {
        "query": {"code": "GLD", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "ticker": "GLD", "as_of": "2024-01-02", "tons": "900", "ounces": "28000000",
            "nav_usd": "60000000000", "source": "SPDR",
        },
    },
    "us_etf_constituent": {
        "query": {"code": "SPY", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "fund": "SPY", "holdings_date": "2024-01-02", "ticker": "AAPL", "name": "Apple",
            "weight": "7.1", "shares": "170000000", "source": "SSGA",
        },
    },
    "cn_sf_flow": {
        "query": {"code": "人民币贷款", "start": "2024-01-31", "end": "2024-01-31"},
        "row": {
            "item_code": "人民币贷款", "item_name": "人民币贷款", "period_end": "2024-01-31",
            "value": "4500", "unit": "亿元", "source": "中国人民银行",
        },
    },
    "cn_budget_rev": {
        "query": {"code": "rev_cum", "start": "2024-02-29", "end": "2024-02-29"},
        "row": {
            "indicator_code": "rev_cum", "indicator_name": "全国一般公共预算累计收入", "period_end": "2024-02-29",
            "value": "4500", "unit": "亿元", "pub_date": "2024-03-18", "source": "财政部",
        },
    },
    "cn_gov_fund": {
        "query": {"code": "fund_rev_cum", "start": "2024-02-29", "end": "2024-02-29"},
        "row": {
            "indicator_code": "fund_rev_cum", "indicator_name": "全国政府性基金预算收入累计", "period_end": "2024-02-29",
            "value": "800", "unit": "亿元", "pub_date": "2024-03-18", "source": "财政部",
        },
    },
    "cn_house_sales": {
        "query": {"code": "area_cum", "start": "2024-02-29", "end": "2024-02-29"},
        "row": {
            "indicator_code": "area_cum", "indicator_name": "商品房销售面积累计", "period_end": "2024-02-29",
            "value": "1200", "unit": "万平方米", "pub_date": "2024-03-18", "source": "国家统计局",
        },
    },
    "cn_cb_assets": {
        "query": {"code": "total_assets", "start": "2024-01-31", "end": "2024-01-31"},
        "row": {
            "item_code": "total_assets", "item_name": "货币当局总资产", "period_end": "2024-01-31",
            "value": "450000", "unit": "亿元", "source": "中国人民银行",
        },
    },
    "cn_annual_release": {
        "query": {"code": "fiscal_rev_year", "start": "2024-12-31", "end": "2024-12-31"},
        "row": {
            "indicator_code": "fiscal_rev_year", "indicator_name": "全年一般公共预算收入", "year": "2024",
            "period_end": "2024-12-31", "value": "210000", "unit": "亿元", "pub_date": "2025-02-01",
            "source_url": "https://gks.mof.gov.cn/example.html", "source": "财政部",
        },
    },
    "hb_labor_ss": {
        "query": {"code": "城镇新增就业", "start": "2024-06-30", "end": "2024-06-30"},
        "row": {
            "item_code": "城镇新增就业", "item_name": "城镇新增就业", "period_end": "2024-06-30",
            "value": "12.5", "unit": "万人", "pub_date": "2024-07-15",
            "source_url": "https://rst.hubei.gov.cn/example.shtml", "source": "湖北省人力资源和社会保障厅",
        },
    },
    "equity_tech_indicator": {
        "query": {"code": "600000.SH", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "ts_code": "600000.SH", "trade_date": "20240102", "ma20": "7.05", "ma_align": "mixed",
            "macd_cross": "none", "rsi14": "48.6",
        },
    },
    "metal_indicator_daily": {
        "query": {"start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "trade_date": "20240102", "xau_usd": "2060", "xag_usd": "23.5", "gsr": "87.66",
            "xau_percentile_250d": "96.4", "gsr_percentile_250d": "71.2",
        },
    },
    "gold_factor_daily": {
        "query": {"code": "gold_crowding", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "date": "2024-01-02", "factor_key": "gold_crowding", "value": "0.12",
            "percentile": "55", "state": "正常",
        },
    },
    "bullion_holding_change": {
        "query": {"code": "GLD", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "ticker": "GLD", "as_of": "2024-01-02", "tons": "900", "prev_as_of": "2023-12-29",
            "prev_tons": "898.5", "change_tons": "1.5",
        },
    },
    "usd_index_daily": {
        "query": {"start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "trade_date": "20240102", "dxy": "102.2", "dxy_pct_chg": "0.85", "eurusd": "1.094",
            "usdjpy": "142.0", "gbpusd": "1.262", "usdcad": "1.334", "usdsek": "10.15", "usdchf": "0.851",
        },
    },
    "eps_consensus": {
        "query": {"code": "600000.SH", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "ts_code": "600000.SH", "calc_date": "20240102", "year": "2024", "n_institutions": 6,
            "eps_avg": "1.52", "eps_median": "1.5", "eps_min": "1.41", "eps_max": "1.66", "np_avg": "4450000",
            "max_price": "12.5", "min_price": "9.8", "window_days": 180,
        },
    },
    "industry_peer_valuation": {
        "query": {"code": "801780.SI", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "trade_date": "20240102", "level": "L1", "ind_code": "801780.SI", "ind_name": "银行", "n_members": 42,
            "n_constituents": 42, "pe_ttm_aggregate": "5.38", "pe_ttm_valid_count": 42,
            "pb_aggregate": "0.58", "pb_valid_count": 42,
            "pe_count": 42, "pe_p25": "4.6", "pe_median": "5.1", "pe_p75": "6.3", "pb_median": "0.55",
            "roe_median": "10.2", "pe_min_code": "601169.SH", "total_mv_sum": "1050000000",
        },
    },
    "index_ew_pe": {
        "query": {"code": "000300.SH", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "trade_date": "20240102", "ts_code": "000300.SH", "name": "沪深300", "method": "index_weight",
            "member_date": "20231229", "n_members": 300, "pe_count": 291, "loss_count": 9,
            "pe_ttm_ew": "16.84", "pe_ttm_median": "19.7",
        },
    },
    "a_turnover_concentration": {
        "query": {"start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "trade_date": "20240102", "n_stocks": 5280, "top_n": 264, "total_amount": "7180.5",
            "top_amount": "2650.3", "top_share": "36.91",
        },
    },
    "sw_industry_rotation": {
        "query": {"code": "801780.SI", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "trade_date": "20240102", "ind_code": "801780.SI", "ind_name": "银行",
            "n_members": 42, "n_traded": 41, "coverage_pct": "99.4", "change_count": 41, "advancers": 21,
            "amount_share": "4.2", "turnover_count": 41, "turnover_rate": "0.64", "breadth_count": 40,
            "above_ma20": "55", "eligible_count": 40, "active_count": 5, "active_share": "2",
            "excess_share": "1.2", "hhi": "0.085", "rotation_speed": "4",
        },
    },
    "fund_premium_daily": {
        "query": {"code": "510300.SH", "start": "2024-01-02", "end": "2024-01-02"},
        "row": {
            "ts_code": "510300.SH", "trade_date": "20240102", "close": "4.01", "unit_nav": "4",
            "nav_ann_date": "20240103", "premium_pct": "0.25",
        },
    },
}


def _fund_samples():
    # Illustrative projections only; no live pages, names or evidence hashes.
    observed = {"observed_date": "20240401"}
    version = {"observed_date": "2024-04-01", "snapshot_id": "a" * 64, "seq": 1}
    market = {"observed_at": "2024-04-01T08:30:00.000000+08:00", "fund_code": "009999"}
    announcement = {"ann_date": "2024-04-01", "ann_id": "AN" + "1" * 18}
    report = announcement | {"end_date": "2024-03-31"}
    annual = report | {"end_date": "2023-12-31"}
    exposure = observed | annual | {"taxonomy": "THS_N", "status": "matched", "class_code": "880001.TI",
                                    "weight_pct": "1.2"}
    samples = {
        "fund_share_otc": {"trade_date": "20240401", "fd_share": "1200"},
        "fund_benchmark_component": observed | {"seq": 1, "component": "示例指数", "weight_pct": "80"},
        "fund_return_snapshot": observed | {"nav_date": "20240329", "base_1m": "20240229", "return_1m": "2"},
        "fund_risk_snapshot": observed | {"period": "1y", "observations": 240, "drawdown_pct": "8.5"},
        "fund_holding_stock_return": observed | {"symbol": "600001.SH", "trade_date": "20240401", "return_ytd": "5"},
        "fund_exposure": exposure,
        "fund_exposure_reverse": exposure,
        "fund_purchase_status": market | {"subscribe_status": "限制大额申购", "subscribe_limit": "2000"},
        "fund_classification": market | {"fund_type": "混合型"},
        "fund_money_income": {"income_date": "2024-04-01", "income_per_10k": "0.35", "yield_7d_pct": "1.3"},
        "fund_split": {"ex_date": "2024-04-01", "ratio_text": "1:2", "split_ratio": "2"},
        "fund_manager_tenure": version | {"manager_team": "甲、乙", "is_incumbent": 1, "return_pct": "2.5"},
        "fund_fee_tier": version | {"fee_type": "申购费率", "fee_value": "1.5", "fee_unit": "%"},
        "fund_peer_return": version | {"period": "1m", "fund_return_pct": "2", "peer_return_pct": "1.8"},
        "fund_fee_change": announcement | {"fee_type": "管理费率", "old_rate_pct": "1.5", "new_rate_pct": "1.2"},
        "fund_asset_allocation": {"end_date": "2024-03-31", "stock_pct": "65", "net_assets": "120000000"},
        "fund_industry_allocation": {"end_date": "2024-03-31", "con_code": "C", "nav_ratio_pct": "25"},
        "fund_financial_indicators": {"end_date": "2023-12-31", "report_type": "F", "profit": "1200000"},
        "fund_stock_holdings": {"end_date": "2024-03-31", "symbol": "600001", "shares_10k": "3", "nav_ratio_pct": "1.2"},
        "fund_bond_holdings": {"end_date": "2024-03-31", "symbol": "123001", "market_value_10k": "20"},
        "fund_announcements": announcement | {"ann_types": "3", "title": "示例基金第一季度报告"},
        "fund_report_index": report | {"report_type": "Q1", "is_revision": 0},
        "fund_report_relation": report | {"related_code": "009998", "relation_type": 10},
        "fund_report_flow": report | {"begin_share": "100", "subscribe_share": "20", "redeem_share": "5", "end_share": "115"},
        "fund_report_holder": annual | {"holder_count": 50, "inst_ratio": "70", "retail_ratio": "30"},
        "fund_report_quarter": report | {"profit": "125", "realized_profit": "100", "fair_value_change": "25"},
        "fund_report_fof": report | {"holding_code": "009998", "holding_value": "30000", "holding_ratio": "3"},
        "fund_report_stock": annual | {"strategy": "default", "stock_code": "600001", "market_value": "12000",
                                        "nav_ratio": "1.2", "is_complete": 0},
    }
    return {key: {"query": {"code": row["class_code"] if key == "fund_exposure_reverse" else "009999.OF"},
                  "row": {"ts_code": "009999.OF", **row}} for key, row in samples.items()}


_OFFICIAL_SAMPLES.update(_fund_samples())


def _rows_example(entry, fields):
    sample = _OFFICIAL_SAMPLES.get(entry["id"])
    if sample:
        row = sample["row"]
        return {"dataset_id": entry["id"], "rows": [row], "fields": list(row), "next_cursor": None, "page_count": 1}
    example = {}
    for field in fields:
        name, kind = field["name"], (field.get("type") or "").lower()
        if name == entry.get("date_field"):
            example[name] = "20261124"
        elif entry["id"] == "daily" and name == entry.get("code_field"):
            example[name] = "600000.SH"
        elif kind.startswith(("float", "double", "decimal")):
            example[name] = "10.25"
        elif kind.startswith("int"):
            example[name] = 100
        else:
            example[name] = None
    rows = [example] if example else []
    return {"dataset_id": entry["id"], "rows": rows, "fields": list(example), "next_cursor": None, "page_count": len(rows)}


def _rows_operation(dataset, preferred, fields=(), *, csv_allowed, code_supported=True, date_supported=True,
                    as_of_field=None):
    entry = dataset or preferred
    params = [_generic_dataset_parameter(entry["id"])]
    show_code = bool(dataset.get("code_field")) if dataset else code_supported
    show_date = bool(dataset.get("date_field")) if dataset else date_supported
    if show_code:
        scope = f"按 {dataset['code_field']} 精确匹配。" if dataset else "按数据集的 code_field 精确匹配。仅支持定义了代码字段的数据集。"
        params.append(_parameter("code", f"{scope} 最长 40 字符，可用字母、数字、下划线、点和连字符。",
                                 example="600000.SH" if entry["id"] == "daily" else None))
    if show_date:
        scope = f"按 {dataset['date_field']} 筛选。" if dataset else "仅支持定义了日期字段的数据集。"
        formats = "支持 YYYY-MM-DD、YYYYMMDD、YYYYMM 和 YYYYQn，月和季度按首日解析。"
        params.extend((
            _parameter("start", f"含起点。{scope}{formats}", example="2026-11-01"),
            _parameter("end", f"含终点。{scope}{formats} 两端同时填写时跨度上限为 {MAX_QUERY_YEARS} 年。", example="2026-11-25"),
        ))
    if as_of_field:
        params.append(_parameter(
            "as_of", f"按 {as_of_field} 截至指定日期筛选，含当日。默认返回最新入库值。"
            "有修订记录时尝试还原当时可见的版本，未找到可见版本的记录不占用分页名额。"
            "翻页时须保留相同的 as_of。", example="2026-08-01"))
    params.extend((
        _parameter("fields", "以逗号分隔的字段名，最长 4000 字符。字段须在当前数据集的字段字典中，省略时返回可见字段。", example=",".join(item["name"] for item in fields[:3]) or None),
        _parameter("cursor", "把上一页返回的 next_cursor 原样传入，并保持数据集、代码和日期筛选一致。首屏省略，最长 1000 字符。大表须先带代码或日期窗口，再用游标翻页。"),
        _parameter("limit", "每页记录数，范围 1 至 1000。", kind="integer", default=100, example=5),
        _parameter("format", "json 返回分页对象，csv 下载本页并要求密钥具有 CSV 权限。分页游标通过 JSON 响应获取。" if csv_allowed else "当前访问权限提供 JSON 查询。",
                   default="json", options=["json", "csv"] if csv_allowed else ["json"]),
    ))
    columns = [item["name"] for item in fields[:3]]
    example = _rows_example(entry, fields[:3])
    example_query = {"limit": "5"}
    sample = _OFFICIAL_SAMPLES.get(entry["id"])
    if sample:
        example_query.update(sample["query"])
        example_query["fields"] = ",".join(example["fields"])
    elif entry["id"] == "daily" and dataset:
        if dataset.get("code_field"):
            example_query["code"] = "600000.SH"
        if dataset.get("date_field"):
            example_query.update(start="2026-11-01", end="2026-11-25")
    if columns and not sample:
        example_query["fields"] = ",".join(columns)
    return _operation("rows", "读取数据记录", _dataset_url(dataset) + "/rows",
                      "查询当前数据库内的记录。有日期的记录按日期倒序排列，保留精度的十进制值可能以 JSON 字符串返回。"
                      "大表须带 code 或 start/end 日期窗口，禁止无筛选扫全表；继续用 next_cursor 翻页，CSV 只下载当前页。",
                      params, [
                          _field("dataset_id", "string", "数据集 ID。"),
                          _field("rows", "array<object>", "本页记录。字段见数据集的字段字典。"),
                          _field("fields", "array<string>", "本次查询的字段列表。"),
                          _field("next_cursor", "string / null", "下一页的游标。null 表示已到末页。"),
                          _field("page_count", "integer", "本页实际记录数。"),
                      ], example, example_query=example_query)


def _partitions_operation(dataset, preferred):
    path = _dataset_url(dataset) + "/partitions"
    return _operation("partitions", "读取采集分片", path, "管理员可以查看本地最近的采集分片及其写入状态。",
                      [_generic_dataset_parameter((dataset or preferred)["id"]),
                       _parameter("limit", "最多返回 1 至 100 条最新分片。", kind="integer", default=50)],
                      [_field("partitions", "array<object>", "分片列表，包含 partition_id、params、status、source_count、row_count 和记录时间。")],
                      {"partitions": []})


def _source_catalog_operation():
    return _operation("source-catalog", "来源目录与覆盖", "/v1/source-catalog",
                      "管理员可以查看 Tushare 目录、层级、采集适配状态和分类覆盖。", [],
                      [_field("entries", "array<object>", "官方条目，包含名称、接口名、分类路径和对应数据集。"),
                       _field("tree", "array<object>", "按一级和子分类分组的目录树。"),
                       _field("coverage", "object", "各分类的条目数和采集覆盖。")],
                      {"entries": [], "tree": [], "coverage": {}})


def reference_index(datasets, *, auth_required, rate_limit, local, admin, csv_allowed, daily_limit=None):
    preferred = next((entry for entry in datasets if entry["id"] == "daily"), None)
    preferred = preferred or next(iter(datasets), {"id": "dataset_id", "title": "数据集", "category": "分类"})
    catalog = _operation("datasets", "列出数据集", "/v1/datasets", "列出当前访问权限内的数据集、字段维度和入库覆盖。", [],
                         [_field("datasets", "array<object>", "数据集定义摘要与覆盖范围。")],
                         {"datasets": [_dataset_example(preferred, csv_allowed, local=local)]})
    groups = [
        {"id": "catalog", "title": "目录与定义", "description": "查找数据集 ID、字段和覆盖范围。",
         "operations": [catalog, _definition_operation(None, preferred, local=local, csv_allowed=csv_allowed)]},
        {"id": "query", "title": "数据查询", "description": "按字段、时间范围和游标读取入库记录。",
         "operations": [_rows_operation(None, preferred, csv_allowed=csv_allowed,
                                        code_supported=any(entry.get("code_field") for entry in datasets),
                                        date_supported=any(entry.get("date_field") for entry in datasets))]},
    ]
    if admin:
        groups.append({"id": "management", "title": "本地管理", "description": "查看上游目录与本地采集状态。",
                       "operations": [_source_catalog_operation(), _partitions_operation(None, preferred)]})
    errors = [
        {"status": 401, "description": "缺少有效的查询 API 密钥，或提供的密钥无效。"},
        {"status": 403, "description": "当前密钥没有对应的管理或 CSV 权限，或请求超出本地访问范围。"
         if local else "账号未获授权读取该数据集，error_code 为 dataset_forbidden。目录只列出已授权的表。"},
        {"status": 404, "description": "数据集不存在，或当前密钥未获授权。"
         if local else "数据集未登记或未开放，error_code 为 dataset_not_found。未授权是 403，不是 404。"},
        {"status": 422, "description": "查询参数、日期范围、字段或分页游标无效。"},
        {"status": 503, "description": "目标数据库尚未连接，或暂时无法查询。"},
    ]
    if rate_limit is not None and daily_limit is not None:
        errors.insert(-1, {"status": 429, "description": "调用受限，响应头带 Retry-After。"
                           "rate_limited 表示分钟频率超限，应降频并按秒数重试；"
                           "daily_quota_exceeded 表示今日额度用尽，应停止自动重试，等到北京时间 00:00；"
                           "concurrency_limited 表示并发上限；limiter_saturated 表示限流表打满。"
                           "旧调用方若写死 quota_exceeded，应把这四个码都视为 429。"})
    elif rate_limit is not None:
        errors.insert(-1, {"status": 429, "description": "达到当前密钥的分钟请求上限，等待 Retry-After 指定的秒数后重试。"})
    elif daily_limit is not None:
        errors.insert(-1, {"status": 429, "description": "已用完账户今日额度，北京时间 00:00 重置。"})
    return {
        "title": API_TITLE,
        "version": API_VERSION,
        "authentication": {"required": auth_required, "header": API_KEY_HEADER,
                           "description": "在「我的」创建 API Key，通过 X-API-Key 请求头调用。登录后可在站内直接查询。" if auth_required else "本机访问已开放，无需查询密钥。"},
        "limits": {"requests_per_minute": rate_limit, "requests_per_day": daily_limit},
        "groups": groups,
        "datasets": datasets,
        "errors": errors,
    }


def reference_dataset(dataset, fields, *, local, admin, as_of_field=None):
    operations = [
        _definition_operation(dataset, dataset, fields, local=local, csv_allowed=dataset["can_export"]),
        _rows_operation(dataset, dataset, fields, csv_allowed=dataset["can_export"], as_of_field=as_of_field),
    ]
    if admin:
        operations.append(_partitions_operation(dataset, dataset))
    return dataset | {"fields": fields, "operations": operations}
