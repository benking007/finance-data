"""Mapping fixtures for the one-shot fin-data export. No live fin-data database."""

from pathlib import Path
from tempfile import TemporaryDirectory
import json
import sqlite3
import unittest

from sqlalchemy import select

from financedb.business_tables import business_tables
from financedb.catalog import load_profiles
from financedb.fin_data_import import import_fin_data_history, load_sqlite, map_snapshot
from financedb.storage import Store


def batch(batch_id, product, scope, start, end, recorded=1):
    return {
        "batch_id": batch_id, "product_id": product, "scope_kind": "indicator", "scope_key": scope,
        "window_start": start, "window_end": end, "source_name": "official", "method_version": "v1",
        "recorded_at": recorded,
    }


def fact(batch_id, code, observed, value, **extra):
    payload = {"indicatorCode": int(code), "endDate": observed, "dataValue": value, "pubDate": "2024-03-18"}
    payload.update(extra)
    return {
        "batch_id": batch_id, "record_key": f"{code}:{observed}", "event_date": observed,
        "indicator_code": code, "payload_json": json.dumps(payload),
    }


class FinDataImportTest(unittest.TestCase):
    def test_maps_export_rows_and_drops_the_two_excluded_series(self):
        snapshot = {
            "us_macro_monthly": [
                {"indicator": "mortgage_30y", "obs_date": "2024-03-31", "value": 6.8, "unit": "%", "source": "FRED"},
                {"indicator": "avg_hourly_yoy", "obs_date": "2024-03-01", "value": 4.1, "unit": "%", "source": "FRED"},
                {"indicator": "ig_spread", "obs_date": "2024-03-01", "value": 1.2, "unit": "pp", "source": "fredgraph.csv"},
                {"indicator": "cpi_yoy", "obs_date": "2024-03-01", "value": 3, "source": "FRED"},
            ],
            "gold_cot_weekly": [{
                "report_date": "2024-01-02", "noncomm_long": 200, "noncomm_short": 80,
                "noncomm_net": 999, "open_interest": 500, "net_pct_in_window": 12,
                "weekly_net_change": 4, "window_samples": 20, "source": "socrata",
            }],
            "open_supplementary_batch": [
                batch("old", 219, "990900001", "2024-01-01", "2024-03-31", 1),
                batch("new", 219, "990900001", "2024-03-01", "2024-03-31", 2),
                batch("spot", 220, "990900004", "2024-01-01", "2024-03-31", 3),
                batch("tight", 216, "150011054", "2024-01-01", "2024-01-31", 1),
                batch("crude", 215, "150011055", "2024-01-01", "2024-01-31", 1),
                batch("retail", 192, "110232455", "2024-02-01", "2024-02-29", 1),
                batch("fai", 194, "110114485", "2024-02-01", "2024-02-29", 1),
                batch("credit", 199, "100000001", "2024-02-01", "2024-02-29", 1),
                batch("bond", 298, "230001.IB", "2024-03-01", "2024-03-01", 1),
            ],
            "open_supplementary_fact": [
                fact("old", "990900001", "2024-01-26", 10),
                fact("old", "990900001", "2024-03-29", 12),
                fact("new", "990900001", "2024-03-29", 99),
                fact("spot", "990900004", "2024-01-26", 70),
                fact("tight", "150011054", "2024-01-31", 8),
                fact("crude", "150011055", "2024-01-31", 13000),
                fact("retail", "110232455", "2024-02-29", 3500),
                fact("fai", "110114485", "2024-02-29", 9),
                fact("credit", "100000001", "2024-02-29", 88, indName="资金运用总计", dataVal=88),
                {
                    "batch_id": "bond", "record_key": "230001.IB:2024-03-01", "event_date": "2024-03-01",
                    "security_code": "230001.IB", "payload_json": json.dumps({
                        "publishDate": "2024-03-01", "bondCode": "230001.IB", "bondName": "示例债",
                        "dirtyPrice": 101.2, "cleanPrice": 100.1, "yieldRate": 2.5,
                        "modifiedDuration": 4.2, "convexity": 0.3, "basisPointValue": 0.04,
                    }),
                },
            ],
            "cn_macro_monthly": [{"indicator": "retail_yoy", "obs_date": "2024-02-01", "value": 5}],
        }
        mapped, summary = map_snapshot(snapshot)
        fred = {row["series_id"]: row for row in mapped["fred_us_series"]}
        self.assertNotIn("MORTGAGE30US", fred)
        self.assertNotIn("CPIAUCSL", fred)
        self.assertNotIn("raw_value", fred["AHETPI"])
        self.assertEqual(fred["AHETPI"]["transform"], "yoy")
        self.assertEqual(fred["BAMLC0A0CM"]["unit"], "百分点")
        self.assertEqual(fred["BAMLC0A0CM"]["raw_value"], "1.2")
        weekly = {(row["series_id"], row["obs_date"]): row["value"] for row in mapped["eia_weekly_petroleum"]}
        self.assertEqual(weekly, {("WCESTUS1", "2024-01-26"): "10", ("WCESTUS1", "2024-03-29"): "99"})
        self.assertEqual(mapped["eia_monthly_supply"], [{
            "series_id": "MCRFPUS2", "series_title": "美国原油月度日均产量", "obs_date": "2024-01-31",
            "value": "13000", "unit": "千桶/日", "vintage": "", "source": "EIA",
        }])
        self.assertEqual(mapped["cn_retail"][0]["indicator_name"], "城镇")
        self.assertEqual(mapped["cn_retail"][0]["unit"], "见指标说明")
        self.assertEqual(mapped["cn_fai"], [])
        self.assertEqual(mapped["cn_rmb_credit"][0]["item_code"], "资金运用总计")
        bond = mapped["cn_cfets_valuation"][0]
        self.assertEqual(bond["bond_code"], "230001.IB")
        self.assertEqual(bond["clean_price"], "100.1")
        self.assertEqual(bond["yield_pct"], "2.5")
        self.assertEqual(bond["bpv"], "0.04")
        self.assertEqual(bond["source"], "中国货币网")
        cot = mapped["cftc_comex_gold"][0]
        self.assertEqual(cot["noncomm_net"], "120")
        self.assertEqual(cot["source"], "CFTC")
        self.assertNotIn("net_pct_in_window", cot)
        self.assertEqual(summary["not_imported"], ["MORTGAGE30US", "致密油八个产区"])
        self.assertEqual(summary["skipped"]["MORTGAGE30US"], 1)
        self.assertEqual(summary["skipped"]["致密油八个产区"], 1)
        self.assertEqual(summary["skipped"]["RWTC"], 1)
        self.assertEqual(summary["skipped"]["问财口径"], 0)

    def test_sqlite_export_writes_empty_tables_and_leaves_checkpoints(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        export = Path(temp.name, "fin-data.sqlite")
        connection = sqlite3.connect(export)
        connection.execute("CREATE TABLE us_macro_monthly(indicator, obs_date, value, unit, source, collected_at)")
        connection.execute("CREATE TABLE gold_cot_weekly(report_date, noncomm_long, noncomm_short, noncomm_net, open_interest, source, updated_at)")
        connection.execute(
            "CREATE TABLE open_supplementary_batch(batch_id, product_id, scope_kind, scope_key, window_start, window_end, source_name, method_version, recorded_at)"
        )
        connection.execute(
            "CREATE TABLE open_supplementary_fact(batch_id, record_key, event_date, security_code, indicator_code, payload_json)"
        )
        connection.execute("CREATE TABLE cn_macro_monthly(indicator, obs_date, value)")
        connection.execute("INSERT INTO cn_macro_monthly VALUES ('retail_yoy', '2024-02-01', 5)")
        connection.execute("INSERT INTO us_macro_monthly VALUES ('mortgage_30y', '2024-03-31', 6.8, '%', 'FRED', '2024-04-01')")
        connection.execute("INSERT INTO us_macro_monthly VALUES ('labor_force_part', '2024-03-01', 62.5, '%', 'FRED', '2024-04-01')")
        connection.execute("INSERT INTO gold_cot_weekly VALUES ('2024-01-02', 200, 80, 120, 500, 'socrata', '2024-01-03')")
        connection.execute(
            "INSERT INTO open_supplementary_batch VALUES ('crude', 215, 'indicator', '150011055', '2024-01-01', '2024-01-31', 'EIA', 'v1', 1)"
        )
        connection.execute(
            "INSERT INTO open_supplementary_fact VALUES ('crude', '150011055:2024-01-31', '2024-01-31', NULL, '150011055', ?)",
            (json.dumps({"indicatorCode": 150011055, "endDate": "2024-01-31", "dataValue": 13000}),),
        )
        connection.commit()
        connection.close()
        loaded = load_sqlite(export)
        self.assertNotIn("cn_macro_monthly", loaded)
        self.assertEqual(len(loaded["gold_cot_weekly"]), 1)

        url = f"sqlite:///{Path(temp.name, 'finance.sqlite3')}"
        store = Store(url)
        self.addCleanup(store.close)
        store.initialize()
        first = import_fin_data_history(store, export, load_profiles())
        self.assertEqual(first["written"]["cftc_comex_gold"]["inserted"], 1)
        self.assertEqual(first["written"]["eia_monthly_supply"]["inserted"], 1)
        self.assertEqual(first["written"]["fred_us_series"]["inserted"], 1)
        self.assertEqual(first["checkpoints"], "unchanged")
        self.assertEqual(first["incremental"], "official")
        self.assertEqual(store.list_partitions(), [])
        with store._read_connection() as conn:
            saved = dict(conn.execute(select(business_tables["cftc_comex_gold"])).mappings().one())
            fred = dict(conn.execute(select(business_tables["fred_us_series"])).mappings().one())
        self.assertEqual(saved["source"], "CFTC")
        self.assertEqual(fred["series_id"], "CIVPART")
        self.assertEqual(fred["raw_value"], "62.5")
        with self.assertRaises(ValueError):
            import_fin_data_history(store, export, load_profiles())

    def test_database_url_is_refused(self):
        with self.assertRaises(ValueError):
            load_sqlite(Path("mysql://fin-data.example/fin"))
