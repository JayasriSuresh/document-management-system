"""company_document_types

Revision ID: d5e6f7a8b9c0
Revises: c4d5e6f7a8b9
Create Date: 2026-12-04 15:40:00.000000

Track 1 Stage 1 (Expand — Non-Blocking Schema & Catalog Seed):
- Create global_document_type_templates (Master Admin default catalog)
- Create company_document_types (Company-scoped editable business document types)
- Add nullable documents.document_type_id and drop server-side DEFAULT 'Tax Invoice'
  on documents.invoice_type (existing rows preserved verbatim; invoices.invoice_type untouched)
- Add fk_documents_company_document_type as NOT VALID (skips full-table validation lock)
- Seed baseline global templates & existing company defaults idempotently

Note: Full-table backfill and concurrent index builds/FK validation live in subsequent
staged revisions (`e6f7a8b9c0d1` and `f7a8b9c0d1e2`) to keep deployments safe at scale.
"""
import os
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text


revision: str = "d5e6f7a8b9c0"
down_revision: Union[str, Sequence[str], None] = "c4d5e6f7a8b9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()

    # Bound metadata lock wait so busy production queries do not pile up indefinitely.
    conn.execute(text("SET LOCAL lock_timeout = '5s';"))

    # 1. Create global_document_type_templates
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS global_document_type_templates (
            id SERIAL PRIMARY KEY,
            code VARCHAR(64) NOT NULL UNIQUE,
            name VARCHAR(100) NOT NULL,
            normalized_name VARCHAR(100) NOT NULL UNIQUE,
            description TEXT NULL,
            supports_invoice_subtype BOOLEAN NOT NULL DEFAULT FALSE,
            extraction_template_type VARCHAR(64) NULL,
            is_default_for_new_companies BOOLEAN NOT NULL DEFAULT TRUE,
            is_upload_selectable BOOLEAN NOT NULL DEFAULT TRUE,
            is_system_fallback BOOLEAN NOT NULL DEFAULT FALSE,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            sort_order INTEGER NOT NULL DEFAULT 100,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS ix_global_doc_type_templates_code
            ON global_document_type_templates (code);
    """))

    # 2. Create company_document_types
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS company_document_types (
            id SERIAL PRIMARY KEY,
            company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            global_template_id INTEGER NULL REFERENCES global_document_type_templates(id) ON DELETE SET NULL,
            code VARCHAR(64) NOT NULL,
            name VARCHAR(100) NOT NULL,
            normalized_name VARCHAR(100) NOT NULL,
            description TEXT NULL,
            supports_invoice_subtype BOOLEAN NOT NULL DEFAULT FALSE,
            extraction_template_type VARCHAR(64) NULL,
            is_upload_selectable BOOLEAN NOT NULL DEFAULT TRUE,
            is_system_fallback BOOLEAN NOT NULL DEFAULT FALSE,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            sort_order INTEGER NOT NULL DEFAULT 100,
            created_by INTEGER NULL REFERENCES users(id) ON DELETE SET NULL,
            updated_by INTEGER NULL REFERENCES users(id) ON DELETE SET NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_company_doc_types_company_id UNIQUE (company_id, id),
            CONSTRAINT uq_company_doc_types_company_code UNIQUE (company_id, code),
            CONSTRAINT uq_company_doc_types_company_norm_name UNIQUE (company_id, normalized_name)
        );

        CREATE INDEX IF NOT EXISTS ix_company_doc_types_company_id
            ON company_document_types (company_id);
        CREATE INDEX IF NOT EXISTS ix_company_doc_types_global_tpl_id
            ON company_document_types (global_template_id);
        CREATE INDEX IF NOT EXISTS ix_company_doc_types_lookup
            ON company_document_types (company_id, is_active, is_upload_selectable, sort_order);
    """))

    # 3. Extend documents with nullable document_type_id, drop Tax Invoice default, add NOT VALID FK
    #    Indexes on documents are created CONCURRENTLY after batched backfill (stage 3).
    conn.execute(text("""
        ALTER TABLE documents
            ADD COLUMN IF NOT EXISTS document_type_id INTEGER NULL;

        ALTER TABLE documents
            ALTER COLUMN invoice_type DROP DEFAULT;

        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM pg_constraint
                WHERE conname = 'fk_documents_company_document_type'
            ) THEN
                ALTER TABLE documents
                    ADD CONSTRAINT fk_documents_company_document_type
                    FOREIGN KEY (company_id, document_type_id)
                    REFERENCES company_document_types (company_id, id)
                    ON DELETE RESTRICT
                    NOT VALID;
            END IF;
        END $$;
    """))

    # 4. Seed baseline global document type templates (idempotent)
    conn.execute(text("""
        ALTER TABLE global_document_type_templates
            ALTER COLUMN created_at SET DEFAULT NOW(),
            ALTER COLUMN updated_at SET DEFAULT NOW();
        ALTER TABLE company_document_types
            ALTER COLUMN created_at SET DEFAULT NOW(),
            ALTER COLUMN updated_at SET DEFAULT NOW();

        INSERT INTO global_document_type_templates (
            code, name, normalized_name, description,
            supports_invoice_subtype, extraction_template_type,
            is_default_for_new_companies, is_upload_selectable,
            is_system_fallback, is_active, sort_order,
            created_at, updated_at
        ) VALUES
            (
                'purchase_invoice',
                'Purchase Invoice',
                'purchase invoice',
                'Vendor and supplier invoices received for purchases and procurement.',
                TRUE,
                'gst_invoice',
                TRUE, TRUE, FALSE, TRUE, 10,
                NOW(), NOW()
            ),
            (
                'sales_invoice',
                'Sales Invoice',
                'sales invoice',
                'Uploaded copies of customer billing and outbound sales invoices.',
                TRUE,
                'gst_invoice',
                TRUE, TRUE, FALSE, TRUE, 20,
                NOW(), NOW()
            ),
            (
                'expenses',
                'Expenses',
                'expenses',
                'Reimbursements, travel bills, utility receipts, and operational expense records.',
                FALSE,
                NULL,
                TRUE, TRUE, FALSE, TRUE, 30,
                NOW(), NOW()
            ),
            (
                'leave_letter',
                'Leave Letter',
                'leave letter',
                'Employee leave requests and HR correspondence.',
                FALSE,
                NULL,
                TRUE, TRUE, FALSE, TRUE, 40,
                NOW(), NOW()
            ),
            (
                'quotation',
                'Quotation',
                'quotation',
                'Vendor or customer price quotes and commercial proposals.',
                FALSE,
                NULL,
                TRUE, TRUE, FALSE, TRUE, 50,
                NOW(), NOW()
            ),
            (
                'release_order',
                'Release Order',
                'release order',
                'Authorized release orders and dispatch instructions.',
                FALSE,
                NULL,
                TRUE, TRUE, FALSE, TRUE, 60,
                NOW(), NOW()
            ),
            (
                'general_invoice_legacy',
                'General Invoice (Legacy)',
                'general invoice (legacy)',
                'System compatibility classification for historical documents and legacy API uploads without an explicit document type.',
                TRUE,
                NULL,
                TRUE, FALSE, TRUE, TRUE, 999,
                NOW(), NOW()
            )
        ON CONFLICT (code) DO NOTHING;
    """))

    # 5. Idempotently seed active default types (including general_invoice_legacy) for all existing companies
    conn.execute(text("""
        INSERT INTO company_document_types (
            company_id, global_template_id, code, name, normalized_name, description,
            supports_invoice_subtype, extraction_template_type,
            is_upload_selectable, is_system_fallback, is_active, sort_order,
            created_at, updated_at
        )
        SELECT
            c.id,
            g.id,
            g.code,
            g.name,
            g.normalized_name,
            g.description,
            g.supports_invoice_subtype,
            g.extraction_template_type,
            g.is_upload_selectable,
            g.is_system_fallback,
            g.is_active,
            g.sort_order,
            NOW(),
            NOW()
        FROM companies c
        CROSS JOIN global_document_type_templates g
        WHERE g.is_default_for_new_companies = TRUE
          AND g.is_active = TRUE
        ON CONFLICT (company_id, code) DO NOTHING;
    """))


def downgrade() -> None:
    conn = op.get_bind()
    non_legacy_docs = conn.execute(text("""
        SELECT COUNT(*)
        FROM documents d
        JOIN company_document_types cdt ON cdt.id = d.document_type_id
        WHERE cdt.code <> 'general_invoice_legacy'
    """)).scalar() or 0
    custom_types = conn.execute(text("""
        SELECT COUNT(*)
        FROM company_document_types
        WHERE global_template_id IS NULL
    """)).scalar() or 0

    if (non_legacy_docs > 0 or custom_types > 0) and os.environ.get("ALLOW_DESTRUCTIVE_DOCTYPE_DOWNGRADE") != "1":
        raise RuntimeError(
            f"ABORTING DOWNGRADE: {non_legacy_docs} documents use non-legacy types and {custom_types} custom types exist. "
            "Set ALLOW_DESTRUCTIVE_DOCTYPE_DOWNGRADE=1 to override."
        )

    conn.execute(text("""
        ALTER TABLE documents
            DROP CONSTRAINT IF EXISTS fk_documents_company_document_type;
        DROP INDEX IF EXISTS ix_documents_company_doc_type;
        DROP INDEX IF EXISTS ix_documents_document_type_id;
        ALTER TABLE documents
            DROP COLUMN IF EXISTS document_type_id;
        ALTER TABLE documents
            ALTER COLUMN invoice_type SET DEFAULT 'Tax Invoice';

        DROP TABLE IF EXISTS company_document_types CASCADE;
        DROP TABLE IF EXISTS global_document_type_templates CASCADE;
    """))
