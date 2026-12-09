import unittest

from financedb.catalog import catalog_snapshot, load_profiles
from financedb.ingest import run_ingestion
from financedb.ops import runnable
from financedb.storage import Store


class FixedClient:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        self.calls.append(params.copy())
        return list(self.rows)


class Section6DatasetTest(unittest.TestCase):
    def setUp(self):
        self.profiles = load_profiles()
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)

    def test_new_tables_stay_separate_from_nearby_datasets(self):
        daily = self.profiles["ggt_daily"]
        monthly = self.profiles["ggt_monthly"]
        hold = self.profiles["ccass_hold"]
        detail = self.profiles["ccass_hold_detail"]
        concept = self.profiles["dc_concept"]
        members = self.profiles["dc_concept_cons"]
        self.assertEqual(daily["key"], ["trade_date"])
        self.assertEqual(monthly["date_field"], "month")
        self.assertNotIn("trade_date", monthly["fields"])
        self.assertEqual(hold["field_info"]["shareholding"]["type"], "str")
        self.assertEqual(detail["key"], ["trade_date", "ts_code", "col_participant_id"])
        self.assertEqual(concept["key"], ["theme_code", "trade_date"])
        self.assertFalse(set(concept["fields"]) & {"leading", "idx_type", "level"})
        self.assertEqual(members["key"], ["ts_code", "trade_date", "theme_code"])
        self.assertNotIn("con_code", members["fields"])
        linked = {entry["doc_id"]: entry["profile_ids"] for entry in catalog_snapshot(self.profiles)["entries"]}
        self.assertEqual(linked[196], ["ggt_daily"])
        self.assertEqual(linked[197], ["ggt_monthly"])
        self.assertEqual(linked[295], ["ccass_hold"])
        self.assertEqual(linked[274], ["ccass_hold_detail"])
        self.assertEqual(linked[421], ["dc_concept"])
        self.assertEqual(linked[422], ["dc_concept_cons"])

    def ingest(self, dataset_id, rows, **kwargs):
        client = FixedClient(rows)
        profile = self.profiles[dataset_id] | {"offline_enabled": True}
        result = run_ingestion(
            self.store, {dataset_id: profile}, [dataset_id],
            client=client, mode="history", today="2026-12-08", **kwargs,
        )
        self.assertEqual(result["status"], "complete", result)
        return client

    def test_daily_and_monthly_connect_use_their_own_dates(self):
        daily = self.ingest("ggt_daily", [{
            "trade_date": "20260925", "buy_amount": 31.22, "buy_volume": 5.54,
            "sell_amount": 27.07, "sell_volume": 4.55,
        }], start="2026-09-25", end="2026-09-25")
        self.assertEqual(daily.calls[0]["trade_date"], "20260925")
        row = self.store.query_rows(self.profiles["ggt_daily"], start="2026-09-25", end="2026-09-25", limit=10)["rows"][0]
        self.assertEqual(row["buy_amount"], "31.22")

        monthly = self.ingest("ggt_monthly", [{
            "month": "201908", "day_buy_amt": 37.77, "day_buy_vol": 5.2,
            "day_sell_amt": 21.1, "day_sell_vol": 4.1,
            "total_buy_amt": 800.1, "total_buy_vol": 110.2,
            "total_sell_amt": 450.97, "total_sell_vol": 96.62,
        }], start="2019-08-01", end="2019-08-31")
        self.assertEqual(monthly.calls[0]["month"], "201908")
        self.assertNotIn("trade_date", monthly.calls[0])
        stored = self.store.query_rows(self.profiles["ggt_monthly"], start="2019-08-01", end="2019-08-31", limit=10)["rows"][0]
        self.assertEqual(stored["total_sell_amt"], "450.97")

    def test_retired_ggt_monthly_keeps_history_but_is_not_collected(self):
        profile = self.profiles["ggt_monthly"]
        self.assertFalse(profile["offline_enabled"])
        self.assertFalse(runnable(profile, "history"))
        self.assertFalse(runnable(profile, "incremental"))
        self.assertTrue(runnable(self.profiles["ggt_daily"], "incremental"))
        entry = next(item for item in catalog_snapshot(self.profiles)["entries"] if item["doc_id"] == 197)
        self.assertEqual(entry["collection_status"], "offline_excluded")

        client = FixedClient([])
        result = run_ingestion(self.store, {"ggt_monthly": profile}, ["ggt_monthly"], client=client,
                               mode="incremental", today="2026-12-09")
        self.assertEqual(client.calls, [])
        self.assertEqual(result["datasets"][0]["status"], "unsupported")
        self.assertEqual(result["datasets"][0]["message"], "该数据集已停止离线采集")

    def test_ccass_and_concept_keep_source_text(self):
        self.ingest("ccass_hold", [{
            "trade_date": "20220519", "ts_code": "00960.HK", "name": "龍湖集團",
            "shareholding": "4576163843", "hold_nums": "182", "hold_ratio": "75.30",
        }], start="2022-05-19", end="2022-05-19")
        row = self.store.query_rows(self.profiles["ccass_hold"], code="00960.HK", limit=10)["rows"][0]
        self.assertEqual(row["shareholding"], "4576163843")
        self.assertEqual(row["hold_ratio"], "75.30")

        self.ingest("dc_concept", [{
            "theme_code": "000053.DC", "trade_date": "20260204", "name": "可燃冰",
            "pct_change": "3.98", "hot": "1087", "sort": "188", "strength": "1864",
            "z_t_num": "2", "main_change": "167636450.76", "lead_stock": "中集集团",
            "lead_stock_code": "000039.SZ", "lead_stock_pct_change": "10.03",
        }], start="2026-02-04", end="2026-02-04")
        concept = self.store.query_rows(self.profiles["dc_concept"], code="000053.DC", limit=10)["rows"][0]
        self.assertEqual(concept["pct_change"], "3.98")
        self.assertEqual(concept["main_change"], "167636450.76")

    def test_ggt_top10_keeps_each_connect_market(self):
        profile = self.profiles["ggt_top10"]
        self.assertEqual(profile["key"], ["trade_date", "market_type", "ts_code"])
        linked = {entry["doc_id"]: entry["profile_ids"] for entry in catalog_snapshot(self.profiles)["entries"]}
        self.assertEqual(linked[49], ["ggt_top10"])
        self.assertEqual(linked[48], ["hsgt_top10"])
        row = {"trade_date": "20180727", "ts_code": "00700.HK", "name": "腾讯控股", "close": 373.0,
               "p_change": -0.4803, "rank": "1.0", "amount": 519061900.0, "net_amount": -219372420.0,
               "sh_amount": 383183900.0, "sh_net_amount": -189541460.0, "sh_buy": 96821220.0,
               "sh_sell": 286362680.0, "sz_amount": None, "sz_net_amount": None, "sz_buy": None, "sz_sell": None}

        class PerMarket:
            def __init__(self):
                self.calls = []

            def query(self, _profile, params, *, cancelled=None):
                self.calls.append(params.copy())
                return [{**row, "market_type": int(params["market_type"]),
                         "rank": row["rank"] if params["market_type"] == "2" else None}]

        client = PerMarket()
        result = run_ingestion(self.store, {"ggt_top10": profile}, ["ggt_top10"], client=client, mode="history",
                               start="2018-07-27", end="2018-07-27", today="2026-12-08")
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(sorted(call["market_type"] for call in client.calls), ["2", "4"])
        self.assertTrue(all(call["trade_date"] == "20180727" for call in client.calls))
        stored = self.store.query_rows(profile, code="00700.HK", limit=10)["rows"]
        self.assertEqual(sorted((item["market_type"], item.get("rank")) for item in stored), [("2", "1.0"), ("4", None)])
        self.assertEqual(stored[0]["net_amount"], "-219372420")
