"""backfill_document_types_batched

Revision ID: e6f7a8b9c0d1
Revises: d5e6f7a8b9c0
Create Date: 2026-12-04 17:20:00.000000

Track 1 Stage 2 (Batched Idempotent Backfill):
- Maps existing untyped `documents` rows (where `document_type_id IS NULL`) to each
  company's `general_invoice_legacy` record using keyset-paginated small batches
  inside an autocommit block so every batch commits independently without long-lived
  table locks, giant WAL spikes, or index write amplification (since document_type_id
  indexes are deferred until Stage 3).
- Preserves existing `documents.invoice_type` and `documents.template_version_id` verbatim.
"""
import os
import time
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text


revision: str = "e6f7a8b9c0d1"
down_revision: Union[str, Sequence[str], None] = "d5e6f7a8b9c0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEFAULT_BATCH_SIZE = 5000


def upgrade() -> None:
    conn = op.get_bind()
    batch_size = max(100, int(os.environ.get("DOCTYPE_BACKFILL_BATCH_SIZE", str(DEFAULT_BATCH_SIZE))))

    # Ensure every company with untyped documents has a general_invoice_legacy row first.
    conn.execute(text("""
        INSERT INTO company_document_types (
            company_id, global_template_id, code, name, normalized_name, description,
            supports_invoice_subtype, extraction_template_type,
            is_upload_selectable, is_system_fallback, is_active, sort_order,
            created_at, updated_at
        )
        SELECT DISTINCT
            d.company_id,
            g.id,
            g.code,
            g.name,
            g.normalized_name,
            g.description,
            g.supports_invoice_subtype,
            g.extraction_template_type,
            g.is_upload_selectable,
            g.is_system_fallback,
            TRUE,
            g.sort_order,
            NOW(),
            NOW()
        FROM documents d
        CROSS JOIN global_document_type_templates g
        WHERE d.document_type_id IS NULL
          AND g.code = 'general_invoice_legacy'
        ON CONFLICT (company_id, code) DO NOTHING;
    """))

    # Keyset-batched backfill in autocommit mode so each batch commits independently.
    with op.get_context().autocommit_block():
        last_id = 0
        while True:
            rows = conn.execute(
                text("""
                    WITH next_batch AS (
                        SELECT id
                        FROM documents
                        WHERE id > :last_id
                          AND document_type_id IS NULL
                        ORDER BY id ASC
                        LIMIT :batch_size
                    )
                    UPDATE documents d
                    SET document_type_id = cdt.id
                    FROM next_batch b, company_document_types cdt
                    WHERE d.id = b.id
                      AND d.company_id = cdt.company_id
                      AND cdt.code = 'general_invoice_legacy'
                      AND d.document_type_id IS NULL
                    RETURNING d.id
                """),
                {"last_id": last_id, "batch_size": batch_size},
            ).fetchall()

            if not rows:
                # Advance past already-typed rows if sparse gaps remain, stopping once none exist
                next_unmapped = conn.execute(
                    text("SELECT id FROM documents WHERE id > :last_id AND document_type_id IS NULL ORDER BY id ASC LIMIT 1"),
                    {"last_id": last_id},
                ).scalar()
                if next_unmapped is None:
                    break
                last_id = int(next_unmapped) - 1
                continue

            last_id = max(int(r[0]) for r in rows)
            if len(rows) < batch_size:
                # Check if any unmapped rows remain after sparse batches
                remaining = conn.execute(
                    text("SELECT 1 FROM documents WHERE id > :last_id AND document_type_id IS NULL LIMIT 1"),
                    {"last_id": last_id},
                ).scalar()
                if remaining is None:
                    break
            time.sleep(0.01)

    # Lightweight existence-based integrity verification (avoids multiple full-table COUNT(*) scans)
    has_unmapped = conn.execute(
        text("SELECT EXISTS (SELECT 1 FROM documents WHERE document_type_id IS NULL)")
    ).scalar()
    if has_unmapped:
        raise RuntimeError("Batched backfill verification failed: some documents still have NULL document_type_id.")

    has_cross_tenant = conn.execute(
        text("""
            SELECT EXISTS (
                SELECT 1
                FROM documents d
                JOIN company_document_types cdt ON cdt.id = d.document_type_id
                WHERE d.company_id <> cdt.company_id
            )
        """)
    ).scalar()
    if has_cross_tenant:
        raise RuntimeError("Batched backfill verification failed: cross-tenant document_type_id mismatch detected.")


def downgrade() -> None:
    conn = op.get_bind()
    non_legacy_docs = conn.execute(text("""
        SELECT COUNT(*)
        FROM documents d
        JOIN company_document_types cdt ON cdt.id = d.document_type_id
        WHERE cdt.code <> 'general_invoice_legacy'
    """)).scalar() or 0
    if non_legacy_docs > 0 and os.environ.get("ALLOW_DESTRUCTIVE_DOCTYPE_DOWNGRADE") != "1":
        raise RuntimeError(
            f"ABORTING DOWNGRADE: {non_legacy_docs} documents use non-legacy document types."
        )

    # Reset legacy-backfilled pointers in batches so Stage 1 stays clean
    with op.get_context().autocommit_block():
        last_id = 0
        while True:
            rows = conn.execute(
                text("""
                    WITH next_batch AS (
                        SELECT d.id
                        FROM documents d
                        JOIN company_document_types cdt ON cdt.id = d.document_type_id
                        WHERE d.id > :last_id
                          AND cdt.code = 'general_invoice_legacy'
                        ORDER BY d.id ASC
                        LIMIT :batch_size
                    )
                    UPDATE documents d
                    SET document_type_id = NULL
                    FROM next_batch b
                    WHERE d.id = b.id
                    RETURNING d.id
                """),
                {"last_id": last_id, "batch_size": DEFAULT_BATCH_SIZE},
            ).fetchall()
            if not rows:
                break
            last_id = max(int(r[0]) for r in rows)
