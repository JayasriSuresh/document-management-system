"""Document retention policy and automatic physical deletion schema.

Revision ID: n5b6c7d8e9f0
Revises: m4a5b6c7d8e9
Create Date: 2026-12-10 17:30:00.000000
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "n5b6c7d8e9f0"
down_revision = "m4a5b6c7d8e9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Company retention settings
    op.add_column(
        "companies",
        sa.Column(
            "document_retention_days",
            sa.Integer(),
            nullable=False,
            server_default="365",
        ),
    )
    op.add_column(
        "companies",
        sa.Column("document_retention_updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "companies",
        sa.Column(
            "document_retention_updated_by",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "ck_companies_document_retention_days",
        "companies",
        "document_retention_days >= 1 AND document_retention_days <= 3650",
    )

    # 2. Document upload timestamp & storage tombstone fields
    op.add_column(
        "documents",
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "documents",
        sa.Column(
            "storage_status",
            sa.String(length=32),
            nullable=False,
            server_default="active",
        ),
    )
    op.add_column(
        "documents",
        sa.Column("storage_deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "documents",
        sa.Column("storage_deletion_reason", sa.Text(), nullable=True),
    )

    # Safe backfill of uploaded_at from existing created_at (UTC) without modifying files
    op.execute(
        "UPDATE documents SET uploaded_at = created_at AT TIME ZONE 'UTC' "
        "WHERE uploaded_at IS NULL AND created_at IS NOT NULL"
    )

    op.create_index("ix_documents_uploaded_at", "documents", ["uploaded_at"])
    op.create_index("ix_documents_storage_status", "documents", ["storage_status"])
    op.create_index("ix_documents_storage_deleted_at", "documents", ["storage_deleted_at"])
    op.create_index(
        "ix_documents_company_retention_scan",
        "documents",
        ["company_id", "storage_status", "uploaded_at"],
    )

    # 3. Retention job execution history table
    op.create_table(
        "retention_job_runs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="running"),
        sa.Column("dry_run", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("triggered_by", sa.String(length=32), nullable=False, server_default="scheduler"),
        sa.Column("batch_size", sa.Integer(), nullable=False, server_default="100"),
        sa.Column("scanned_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("eligible_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("deleted_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("already_processed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("retryable_failed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("missing_storage_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("invalid_timestamp_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "details_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
    )
    op.create_index("ix_retention_job_runs_started_at", "retention_job_runs", ["started_at"])


def downgrade() -> None:
    op.drop_index("ix_retention_job_runs_started_at", table_name="retention_job_runs")
    op.drop_table("retention_job_runs")

    op.drop_index("ix_documents_company_retention_scan", table_name="documents")
    op.drop_index("ix_documents_storage_deleted_at", table_name="documents")
    op.drop_index("ix_documents_storage_status", table_name="documents")
    op.drop_index("ix_documents_uploaded_at", table_name="documents")

    op.drop_column("documents", "storage_deletion_reason")
    op.drop_column("documents", "storage_deleted_at")
    op.drop_column("documents", "storage_status")
    op.drop_column("documents", "uploaded_at")

    op.drop_constraint("ck_companies_document_retention_days", "companies", type_="check")
    op.drop_column("companies", "document_retention_updated_by")
    op.drop_column("companies", "document_retention_updated_at")
    op.drop_column("companies", "document_retention_days")
