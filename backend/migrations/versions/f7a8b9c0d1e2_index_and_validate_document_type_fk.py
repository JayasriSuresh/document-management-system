"""index_and_validate_document_type_fk

Revision ID: f7a8b9c0d1e2
Revises: e6f7a8b9c0d1
Create Date: 2026-12-04 17:21:00.000000

Track 1 Stage 3 (Non-Blocking Concurrent Indexes & FK Validation):
- Creates ix_documents_document_type_id and ix_documents_company_doc_type
  using `CREATE INDEX CONCURRENTLY` inside an autocommit block so reads and
  writes on `documents` are never blocked during index builds.
- Validates `fk_documents_company_document_type` (created as `NOT VALID` in Stage 1),
  which acquires only `SHARE UPDATE EXCLUSIVE` rather than `SHARE ROW EXCLUSIVE`.
"""
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text


revision: str = "f7a8b9c0d1e2"
down_revision: Union[str, Sequence[str], None] = "e6f7a8b9c0d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()

    with op.get_context().autocommit_block():
        conn.execute(text("""
            CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_documents_document_type_id
                ON documents (document_type_id);
        """))
        conn.execute(text("""
            CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_documents_company_doc_type
                ON documents (company_id, document_type_id);
        """))
        conn.execute(text("""
            ALTER TABLE documents
                VALIDATE CONSTRAINT fk_documents_company_document_type;
        """))


def downgrade() -> None:
    conn = op.get_bind()

    with op.get_context().autocommit_block():
        conn.execute(text("""
            DROP INDEX CONCURRENTLY IF EXISTS ix_documents_company_doc_type;
        """))
        conn.execute(text("""
            DROP INDEX CONCURRENTLY IF EXISTS ix_documents_document_type_id;
        """))
