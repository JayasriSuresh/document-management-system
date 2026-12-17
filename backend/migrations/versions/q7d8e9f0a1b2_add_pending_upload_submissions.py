"""Add pending_upload_submissions table for UPLOADER approval workflow.

Revision ID: q7d8e9f0a1b2
Revises: p6c7d8e9f0a1
Create Date: 2026-12-16 18:20:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "q7d8e9f0a1b2"
down_revision = "p6c7d8e9f0a1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("pending_upload_submissions"):
        return
    op.create_table(
        "pending_upload_submissions",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("company_id", sa.BigInteger(), nullable=False),
        sa.Column("branch_id", sa.BigInteger(), nullable=False),
        sa.Column("uploaded_by", sa.BigInteger(), nullable=False),
        sa.Column("original_filename", sa.String(length=500), nullable=False),
        sa.Column("mime_type", sa.String(length=128), nullable=False),
        sa.Column("file_size", sa.BigInteger(), nullable=False),
        sa.Column("file_hash", sa.String(length=64), nullable=False),
        sa.Column("temp_storage_backend", sa.String(length=32), nullable=False, server_default="local"),
        sa.Column("temp_storage_key", sa.String(length=512), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="PENDING_APPROVAL"),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("reviewed_by", sa.BigInteger(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("approved_document_id", sa.BigInteger(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('PENDING_APPROVAL', 'APPROVED', 'REJECTED', 'FAILED', 'EXPIRED')",
            name="chk_pending_upload_status",
        ),
        sa.ForeignKeyConstraint(["approved_document_id"], ["documents.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["branch_id"], ["branches.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["reviewed_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["uploaded_by"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_pending_upload_submissions_branch_id", "pending_upload_submissions", ["branch_id"])
    op.create_index("ix_pending_upload_submissions_company_id", "pending_upload_submissions", ["company_id"])
    op.create_index("ix_pending_upload_submissions_expires_at", "pending_upload_submissions", ["expires_at"])
    op.create_index("ix_pending_upload_submissions_file_hash", "pending_upload_submissions", ["file_hash"])
    op.create_index("ix_pending_upload_submissions_status", "pending_upload_submissions", ["status"])
    op.create_index("ix_pending_upload_submissions_uploaded_by", "pending_upload_submissions", ["uploaded_by"])
    op.create_index(
        "ix_pending_uploads_company_branch_status",
        "pending_upload_submissions",
        ["company_id", "branch_id", "status"],
    )


def downgrade() -> None:
    op.drop_index("ix_pending_uploads_company_branch_status", table_name="pending_upload_submissions")
    op.drop_index("ix_pending_upload_submissions_uploaded_by", table_name="pending_upload_submissions")
    op.drop_index("ix_pending_upload_submissions_status", table_name="pending_upload_submissions")
    op.drop_index("ix_pending_upload_submissions_file_hash", table_name="pending_upload_submissions")
    op.drop_index("ix_pending_upload_submissions_expires_at", table_name="pending_upload_submissions")
    op.drop_index("ix_pending_upload_submissions_company_id", table_name="pending_upload_submissions")
    op.drop_index("ix_pending_upload_submissions_branch_id", table_name="pending_upload_submissions")
    op.drop_table("pending_upload_submissions")
