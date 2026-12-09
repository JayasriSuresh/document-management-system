"""documents_copy_provenance

Revision ID: i0c1d2e3f4a5
Revises: h9b0c1d2e3f4
Create Date: 2026-12-04 19:00:00.000000

Track 2 Phase 2B Stage 1 (Expand — Document Copy Provenance):
- Add nullable `documents.copied_from_document_id` so logical document copies track
  source provenance within the same tenant (`company_id`).
- Add `chk_documents_no_self_copy` (`NOT VALID`) and PostgreSQL 17 column-targeted
  composite FK `fk_documents_company_copied_from` (`ON DELETE SET NULL (copied_from_document_id) NOT VALID`),
  ensuring `company_id` is never nulled if a source row is removed.
- Concurrent index creation and `VALIDATE CONSTRAINT` live in Stage 2 (`j1d2e3f4a5b6`).
"""
import os
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text


revision: str = "i0c1d2e3f4a5"
down_revision: Union[str, Sequence[str], None] = "h9b0c1d2e3f4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("SET LOCAL lock_timeout = '5s';"))

    conn.execute(text("""
        ALTER TABLE documents
            ADD COLUMN IF NOT EXISTS copied_from_document_id INTEGER NULL;

        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'chk_documents_no_self_copy'
            ) THEN
                ALTER TABLE documents
                    ADD CONSTRAINT chk_documents_no_self_copy
                    CHECK (copied_from_document_id IS NULL OR copied_from_document_id <> id)
                    NOT VALID;
            END IF;

            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'fk_documents_company_copied_from'
            ) THEN
                ALTER TABLE documents
                    ADD CONSTRAINT fk_documents_company_copied_from
                    FOREIGN KEY (company_id, copied_from_document_id)
                    REFERENCES documents (company_id, id)
                    ON DELETE SET NULL (copied_from_document_id)
                    NOT VALID;
            END IF;
        END $$;
    """))


def downgrade() -> None:
    conn = op.get_bind()
    copied_rows = conn.execute(
        text("SELECT COUNT(*) FROM documents WHERE copied_from_document_id IS NOT NULL")
    ).scalar() or 0

    if copied_rows > 0 and os.environ.get("ALLOW_DESTRUCTIVE_COPY_DOWNGRADE") != "1":
        raise RuntimeError(
            f"ABORTING DOWNGRADE: {copied_rows} copied documents carry copied_from_document_id provenance. "
            "Set ALLOW_DESTRUCTIVE_COPY_DOWNGRADE=1 to override."
        )

    conn.execute(text("""
        ALTER TABLE documents
            DROP CONSTRAINT IF EXISTS fk_documents_company_copied_from;
        ALTER TABLE documents
            DROP CONSTRAINT IF EXISTS chk_documents_no_self_copy;
        ALTER TABLE documents
            DROP COLUMN IF EXISTS copied_from_document_id;
    """))
