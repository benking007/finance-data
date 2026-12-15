"""Extend industry distributions with aggregate multiples and coverage."""

from alembic import op
from sqlalchemy import inspect

from financedb.business_schema import ensure_industry_valuation_columns


revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    ensure_industry_valuation_columns(conn, inspect(conn).get_table_names())


def downgrade():
    raise RuntimeError("行业估值列可能已存有历史数据，无法无损自动降级")
