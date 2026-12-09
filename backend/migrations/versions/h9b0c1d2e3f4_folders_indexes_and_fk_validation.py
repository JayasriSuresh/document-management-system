"""folders_indexes_and_fk_validation

Revision ID: h9b0c1d2e3f4
Revises: g8a9b0c1d2e3
Create Date: 2026-12-04 18:01:00.000000

Track 2 Phase 2A Stage 2 (Non-Blocking Concurrent Document Indexes & FK Validation):
- Creates partial indexes on `documents` for folder browsing & per-branch folder scoping
  using `CREATE INDEX CONCURRENTLY` inside an autocommit block (zero DML blocking).
- Validates `fk_documents_company_folder` (created as `NOT VALID` in Stage 1), taking only
  `SHARE UPDATE EXCLUSIVE`.
"""
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text


revision: str = "h9b0c1d2e3f4"
down_revision: Union[str, Sequence[str], None] = "g8a9b0c1d2e3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()

    with op.get_context().autocommit_block():
        conn.execute(text("""
            CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_documents_company_folder_created
                ON documents (company_id, folder_id, created_at DESC, id DESC)
                WHERE deleted_at IS NULL AND purged_at IS NULL;
        """))
        conn.execute(text("""
            CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_documents_folder_branch
                ON documents (company_id, branch_id, folder_id)
                WHERE deleted_at IS NULL AND purged_at IS NULL;
        """))
        conn.execute(text("""
            ALTER TABLE documents
                VALIDATE CONSTRAINT fk_documents_company_folder;
        """))


def downgrade() -> None:
    conn = op.get_bind()

    with op.get_context().autocommit_block():
        conn.execute(text("""
            DROP INDEX CONCURRENTLY IF EXISTS ix_documents_folder_branch;
        """))
        conn.execute(text("""
            DROP INDEX CONCURRENTLY IF EXISTS ix_documents_company_folder_created;
        """))
