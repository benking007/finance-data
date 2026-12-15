from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import MetaData, inspect
from sqlalchemy.dialects import mysql

from financedb.business_schema import INDUSTRY_ADDITIONS, INDUSTRY_VALUATION, ensure_industry_valuation_columns
from financedb.business_tables import _define_table
from financedb.catalog import load_profiles
from financedb.public_query import PublicQuery, PublicQueryError
from financedb.storage import Store


class IndustrySchemaTest(unittest.TestCase):
    def setUp(self):
        self.profiles = load_profiles()
        self.profile = self.profiles[INDUSTRY_VALUATION]
        self.original = [name for name in self.profile["fields"] if name not in INDUSTRY_ADDITIONS]

    def test_only_writable_initialization_adds_fields_and_preserves_existing_data(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        url = f"sqlite:///{Path(temp.name) / 'valuation.sqlite'}"
        writer = Store(url)
        self.addCleanup(writer.close)
        writer.initialize()
        old_table = _define_table(MetaData(), INDUSTRY_VALUATION, self.profile | {"fields": self.original})
        previous = {"trade_date": "20240102", "level": "L1", "ind_code": "801780.SI", "pe_median": "7.1"}
        with writer.engine.begin() as conn:
            old_table.drop(conn)
            old_table.create(conn)
            conn.execute(old_table.insert(), previous)

        reader = Store(url, read_only=True)
        self.addCleanup(reader.close)
        reader.initialize()
        before = PublicQuery(reader, self.profiles, b"x" * 32)
        self.addCleanup(before.close)
        policy = SimpleNamespace(scopes={INDUSTRY_VALUATION: None}, csv=False)
        self.assertEqual(reader.stored_fields(INDUSTRY_VALUATION), set(self.original))
        result = before.rows(INDUSTRY_VALUATION, policy)
        self.assertEqual(result["fields"], self.original)
        self.assertEqual(result["rows"][0]["pe_median"], "7.1")
        with self.assertRaises(PublicQueryError) as error:
            before.rows(INDUSTRY_VALUATION, policy, fields="pe_ttm_aggregate")
        self.assertEqual(error.exception.status, 422)

        writer.initialize()
        writer.initialize()
        writer.initialize(upgrade=True)
        fields = inspect(writer.engine).get_columns(INDUSTRY_VALUATION)
        self.assertEqual([col["name"] for col in fields], self.profile["fields"])
        self.assertEqual(writer.query_rows(self.profile)["rows"], [previous])
        after = PublicQuery(reader, self.profiles, b"x" * 32)
        self.addCleanup(after.close)
        row, = after.rows(INDUSTRY_VALUATION, policy)["rows"]
        self.assertEqual(row["pe_median"], "7.1")
        self.assertTrue(all(row[field] is None for field in INDUSTRY_ADDITIONS))
        limited = SimpleNamespace(scopes={INDUSTRY_VALUATION: ("pe_median",)}, csv=False)
        self.assertEqual(after.rows(INDUSTRY_VALUATION, limited)["rows"], [{"pe_median": "7.1"}])

    def test_mysql_resumes_a_partial_upgrade_with_one_nullable_alter(self):
        execute = Mock()
        conn = SimpleNamespace(dialect=mysql.dialect(), exec_driver_sql=execute)
        with patch("financedb.business_schema.inspect") as inspector:
            columns = [{"name": name} for name in self.original + ["n_constituents"]]
            inspector.return_value.get_columns.return_value = columns
            ensure_industry_valuation_columns(conn, {INDUSTRY_VALUATION})
            inspector.return_value.get_columns.return_value = [{"name": name} for name in self.profile["fields"]]
            ensure_industry_valuation_columns(conn, {INDUSTRY_VALUATION})
        execute.assert_called_once_with(
            "ALTER TABLE `industry_peer_valuation` ADD COLUMN pe_ttm_aggregate DECIMAL(45, 18), "
            "ADD COLUMN pe_ttm_valid_count BIGINT, ADD COLUMN pb_aggregate DECIMAL(45, 18), "
            "ADD COLUMN pb_valid_count BIGINT")
