"""Add temp_cleanup_status to pending_upload_submissions for retryable temp cleanup.

Revision ID: r8e9f0a1b2c3
Revises: q7d8e9f0a1b2
Create Date: 2026-12-16 18:40:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "r8e9f0a1b2c3"
down_revision = "q7d8e9f0a1b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("pending_upload_submissions")}
    if "temp_cleanup_status" not in cols:
        op.add_column(
            "pending_upload_submissions",
            sa.Column("temp_cleanup_status", sa.String(length=32), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("pending_upload_submissions")}
    if "temp_cleanup_status" in cols:
        op.drop_column("pending_upload_submissions", "temp_cleanup_status")
