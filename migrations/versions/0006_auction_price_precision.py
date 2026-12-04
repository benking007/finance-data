"""Store fractional stock auction prices without truncation."""

from alembic import op
from sqlalchemy import inspect

from financedb.business_schema import ensure_auction_price_storage


revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    ensure_auction_price_storage(conn, inspect(conn).get_table_names(), upgrade=True)


def downgrade():
    raise RuntimeError("竞价均价可能包含小数，无法无损恢复整数类型")
