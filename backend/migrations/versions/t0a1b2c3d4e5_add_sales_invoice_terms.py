"""Add nullable payment_terms and terms_and_conditions to outbound_sales_invoices.

Revision ID: t0a1b2c3d4e5
Revises: s9f0a1b2c3d4
Create Date: 2026-12-22 18:30:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "t0a1b2c3d4e5"
down_revision = "s9f0a1b2c3d4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("outbound_sales_invoices")}
    if "payment_terms" not in cols:
        op.add_column(
            "outbound_sales_invoices",
            sa.Column("payment_terms", sa.String(100), nullable=True),
        )
    if "terms_and_conditions" not in cols:
        op.add_column(
            "outbound_sales_invoices",
            sa.Column("terms_and_conditions", sa.Text(), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("outbound_sales_invoices")}
    if "terms_and_conditions" in cols:
        op.drop_column("outbound_sales_invoices", "terms_and_conditions")
    if "payment_terms" in cols:
        op.drop_column("outbound_sales_invoices", "payment_terms")
