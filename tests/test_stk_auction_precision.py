from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import BigInteger, MetaData, Text, inspect
from sqlalchemy.dialects import mysql

from financedb.business_schema import ensure_auction_price_storage
from financedb.business_tables import business_tables
from financedb.catalog import load_profiles
from financedb.ingest import Partition, _partition_id, run_ingestion
from financedb.storage import SchemaMismatch, Store


class StockAuctionPrecisionTest(unittest.TestCase):
    def test_mysql_upgrade_specs_are_exact_decimal_and_idempotent(self):
        execute = Mock()
        connection = SimpleNamespace(dialect=mysql.dialect(), exec_driver_sql=execute)
        with patch("financedb.business_schema.inspect") as inspector:
            inspector.return_value.get_columns.return_value = [{"name": "price", "type": mysql.BIGINT()}]
            ensure_auction_price_storage(connection, {"stk_auction"}, upgrade=True)
            inspector.return_value.get_columns.return_value = [{"name": "price", "type": mysql.DECIMAL(45, 18)}]
            ensure_auction_price_storage(connection, {"stk_auction"}, upgrade=True)
        execute.assert_called_once_with("ALTER TABLE `stk_auction` MODIFY COLUMN `price` DECIMAL(45, 18) NULL")

    def test_widens_existing_price_and_replays_only_the_failed_date(self):
        store = Store("sqlite://")
        self.addCleanup(store.close)
        store.initialize()
        profile = load_profiles()["stk_auction"]
        table = business_tables["stk_auction"]
        previous_day, missing_day = "20261125", "20261126"
        previous_params, missing_params = {"trade_date": previous_day}, {"trade_date": missing_day}
        previous_id = _partition_id(profile, Partition(previous_params), "history")
        missing_id = _partition_id(profile, Partition(missing_params), "history")
        legacy = table.to_metadata(MetaData())
        legacy.c.price.type = BigInteger()
        with store.engine.begin() as conn:
            table.drop(conn)
            legacy.create(conn)
        store.commit_partition(profile, previous_id, previous_params,
                               [{"ts_code": "600071.SH", "trade_date": previous_day, "price": 23}])
        store.record_failure(profile, missing_id, missing_params, "竞价均价无法写入整数列")

        with self.assertRaisesRegex(SchemaMismatch, "成交均价列需要升级"):
            store.initialize()
        store.initialize(upgrade=True)
        store.initialize(upgrade=True)
        price = next(column for column in inspect(store.engine).get_columns(table.name) if column["name"] == "price")
        self.assertIsInstance(price["type"], Text)

        calls = []

        class Client:
            def query(self, profile, params, *, cancelled=None):
                calls.append(params)
                return [{"ts_code": "159558.SZ", "trade_date": missing_day, "price": Decimal("1.211")},
                        {"ts_code": "123039.SZ", "trade_date": missing_day, "price": Decimal("119.777")}]

        report = run_ingestion(store, {"stk_auction": profile}, ["stk_auction"], client=Client(),
                               mode="history", start=previous_day, end=missing_day, today="20261127")
        self.assertEqual(report["status"], "complete")
        self.assertEqual(calls, [missing_params])
        rows = store.query_rows(profile)["rows"]
        self.assertEqual({row["ts_code"]: row["price"] for row in rows},
                         {"600071.SH": "23", "159558.SZ": "1.211", "123039.SZ": "119.777"})
        self.assertTrue(store.partition_done("stk_auction", missing_id))
