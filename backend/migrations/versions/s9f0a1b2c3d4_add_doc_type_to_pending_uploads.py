"""Add document_type_id and invoice_type to pending_upload_submissions.

Revision ID: s9f0a1b2c3d4
Revises: r8e9f0a1b2c3
Create Date: 2026-12-17 18:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "s9f0a1b2c3d4"
down_revision = "r8e9f0a1b2c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("pending_upload_submissions")}
    if "document_type_id" not in cols:
        op.add_column(
            "pending_upload_submissions",
            sa.Column("document_type_id", sa.BigInteger(), nullable=True),
        )
        op.create_foreign_key(
            "fk_pending_uploads_doc_type",
            "pending_upload_submissions",
            "company_document_types",
            ["document_type_id"],
            ["id"],
            ondelete="SET NULL",
        )
    if "invoice_type" not in cols:
        op.add_column(
            "pending_upload_submissions",
            sa.Column("invoice_type", sa.String(length=64), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("pending_upload_submissions")}
    if "invoice_type" in cols:
        op.drop_column("pending_upload_submissions", "invoice_type")
    if "document_type_id" in cols:
        op.drop_constraint("fk_pending_uploads_doc_type", "pending_upload_submissions", type_="foreignkey")
        op.drop_column("pending_upload_submissions", "document_type_id")
