"""Add optional avatar_url columns to users and master_admins.

Revision ID: p6c7d8e9f0a1
Revises: n5b6c7d8e9f0
Create Date: 2026-12-16 12:35:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "p6c7d8e9f0a1"
down_revision = "n5b6c7d8e9f0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("avatar_url", sa.Text(), nullable=True))
    op.add_column("master_admins", sa.Column("avatar_url", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("master_admins", "avatar_url")
    op.drop_column("users", "avatar_url")
