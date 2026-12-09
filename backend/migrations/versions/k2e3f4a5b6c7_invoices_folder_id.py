"""invoices_folder_id

Revision ID: k2e3f4a5b6c7
Revises: j1d2e3f4a5b6
Create Date: 2026-12-07 18:15:00.000000

Add nullable `invoices.folder_id` referencing `folders (company_id, id)`
with `ON DELETE SET NULL (folder_id)` and concurrent index for folder-scoped
Generated Invoices queries.
"""
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text


revision: str = "k2e3f4a5b6c7"
down_revision: Union[str, Sequence[str], None] = "j1d2e3f4a5b6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("SET LOCAL lock_timeout = '5s';"))

    conn.execute(text("""
        ALTER TABLE invoices
            ADD COLUMN IF NOT EXISTS folder_id INTEGER NULL;

        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM pg_constraint
                WHERE conname = 'fk_invoices_company_folder'
            ) THEN
                ALTER TABLE invoices
                    ADD CONSTRAINT fk_invoices_company_folder
                    FOREIGN KEY (company_id, folder_id)
                    REFERENCES folders (company_id, id)
                    ON DELETE SET NULL (folder_id)
                    NOT VALID;
            END IF;
        END $$;
    """))

    with op.get_context().autocommit_block():
        conn.execute(text("""
            CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_invoices_company_folder_created
                ON invoices (company_id, folder_id, created_at DESC)
                WHERE deleted_at IS NULL;
        """))
        conn.execute(text("""
            ALTER TABLE invoices
                VALIDATE CONSTRAINT fk_invoices_company_folder;
        """))


def downgrade() -> None:
    conn = op.get_bind()

    with op.get_context().autocommit_block():
        conn.execute(text("""
            DROP INDEX CONCURRENTLY IF EXISTS ix_invoices_company_folder_created;
        """))

    conn.execute(text("""
        ALTER TABLE invoices
            DROP CONSTRAINT IF EXISTS fk_invoices_company_folder;
        ALTER TABLE invoices
            DROP COLUMN IF EXISTS folder_id;
    """))
