"""validate_document_copy_provenance

Revision ID: j1d2e3f4a5b6
Revises: i0c1d2e3f4a5
Create Date: 2026-12-04 19:01:00.000000

Track 2 Phase 2B Stage 2 (Non-Blocking Concurrent Index & Provenance Constraint Validation):
- Creates partial index `ix_documents_company_copied_from` via `CREATE INDEX CONCURRENTLY`
  inside an autocommit block (zero DML blocking).
- Validates `chk_documents_no_self_copy` and `fk_documents_company_copied_from`
  (`SHARE UPDATE EXCLUSIVE` only).
"""
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text


revision: str = "j1d2e3f4a5b6"
down_revision: Union[str, Sequence[str], None] = "i0c1d2e3f4a5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()

    with op.get_context().autocommit_block():
        conn.execute(text("""
            CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_documents_company_copied_from
                ON documents (company_id, copied_from_document_id)
                WHERE copied_from_document_id IS NOT NULL;
        """))
        conn.execute(text("""
            ALTER TABLE documents
                VALIDATE CONSTRAINT chk_documents_no_self_copy;
        """))
        conn.execute(text("""
            ALTER TABLE documents
                VALIDATE CONSTRAINT fk_documents_company_copied_from;
        """))


def downgrade() -> None:
    conn = op.get_bind()

    with op.get_context().autocommit_block():
        conn.execute(text("""
            DROP INDEX CONCURRENTLY IF EXISTS ix_documents_company_copied_from;
        """))
