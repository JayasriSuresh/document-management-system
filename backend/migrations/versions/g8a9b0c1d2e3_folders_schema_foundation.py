"""folders_schema_foundation

Revision ID: g8a9b0c1d2e3
Revises: f7a8b9c0d1e2
Create Date: 2026-12-04 18:00:00.000000

Track 2 Phase 2A Stage 1 (Expand — Folders Schema, Constraints, Triggers & Nullable documents.folder_id):
- Create `folders` table supporting company-wide (`branch_id IS NULL`) and branch-specific
  (`branch_id IS NOT NULL`) scope-homogeneous hierarchies up to depth 10.
- Enforce unique active folder names via PostgreSQL 15+/17 `NULLS NOT DISTINCT WHERE deleted_at IS NULL`
  (zero sentinel ID assumptions).
- Install PostgreSQL triggers enforcing tenant/branch homogeneity, cycle detection, depth limits,
  descendant depth propagation on subtree move, and empty-folder-only deletion (including Trash docs).
- Add nullable `documents.folder_id` (existing documents remain Unfiled = NULL) with PostgreSQL 17
  column-targeted `ON DELETE SET NULL (folder_id) NOT VALID` (never nulling `company_id`).
- Concurrent `documents` indexes and `VALIDATE CONSTRAINT` live in Stage 2 (`h9b0c1d2e3f4`).
"""
import os
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text


revision: str = "g8a9b0c1d2e3"
down_revision: Union[str, Sequence[str], None] = "f7a8b9c0d1e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("SET LOCAL lock_timeout = '5s';"))

    # 1. Create `folders` table
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS folders (
            id SERIAL PRIMARY KEY,
            company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            branch_id INTEGER NULL,
            parent_folder_id INTEGER NULL,
            name VARCHAR(120) NOT NULL,
            normalized_name VARCHAR(120) NOT NULL,
            description TEXT NULL,
            depth SMALLINT NOT NULL DEFAULT 1,
            created_by INTEGER NULL REFERENCES users(id) ON DELETE SET NULL,
            updated_by INTEGER NULL REFERENCES users(id) ON DELETE SET NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            deleted_at TIMESTAMP WITHOUT TIME ZONE NULL,
            deleted_by INTEGER NULL REFERENCES users(id) ON DELETE SET NULL,
            CONSTRAINT uq_folders_company_id UNIQUE (company_id, id),
            CONSTRAINT chk_folders_no_self_parent CHECK (parent_folder_id IS NULL OR parent_folder_id <> id),
            CONSTRAINT chk_folders_depth_bounds CHECK (depth >= 1 AND depth <= 10),
            CONSTRAINT fk_folders_company_branch
                FOREIGN KEY (company_id, branch_id)
                REFERENCES branches (company_id, id)
                ON DELETE CASCADE,
            CONSTRAINT fk_folders_company_parent
                FOREIGN KEY (company_id, parent_folder_id)
                REFERENCES folders (company_id, id)
                ON DELETE RESTRICT
        );

        CREATE INDEX IF NOT EXISTS ix_folders_company_id
            ON folders (company_id);
        CREATE INDEX IF NOT EXISTS ix_folders_branch_id
            ON folders (branch_id);
        CREATE INDEX IF NOT EXISTS ix_folders_parent_folder_id
            ON folders (parent_folder_id);
        CREATE INDEX IF NOT EXISTS ix_folders_deleted_at
            ON folders (deleted_at);
        CREATE INDEX IF NOT EXISTS ix_folders_company_branch_parent
            ON folders (company_id, branch_id, parent_folder_id)
            WHERE deleted_at IS NULL;
        CREATE INDEX IF NOT EXISTS ix_folders_company_parent
            ON folders (company_id, parent_folder_id)
            WHERE deleted_at IS NULL;

        -- PG 15+/17 NULLS NOT DISTINCT guarantees uniqueness across NULL branch_id / parent_folder_id without sentinels.
        CREATE UNIQUE INDEX IF NOT EXISTS uq_folders_active_name
            ON folders (company_id, branch_id, parent_folder_id, normalized_name)
            NULLS NOT DISTINCT
            WHERE deleted_at IS NULL;
    """))

    # 2. Extend `documents` with nullable `folder_id` + PG17 column-targeted composite FK (NOT VALID)
    conn.execute(text("""
        ALTER TABLE documents
            ADD COLUMN IF NOT EXISTS folder_id INTEGER NULL;

        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM pg_constraint
                WHERE conname = 'fk_documents_company_folder'
            ) THEN
                ALTER TABLE documents
                    ADD CONSTRAINT fk_documents_company_folder
                    FOREIGN KEY (company_id, folder_id)
                    REFERENCES folders (company_id, id)
                    ON DELETE SET NULL (folder_id)
                    NOT VALID;
            END IF;
        END $$;
    """))

    # 3. Database triggers enforcing hierarchy integrity, depth propagation, empty delete, and doc scope
    conn.execute(text("""
        CREATE OR REPLACE FUNCTION folders_enforce_hierarchy_before()
        RETURNS TRIGGER AS $$
        DECLARE
            parent_row RECORD;
            computed_depth SMALLINT;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF NEW.company_id <> OLD.company_id THEN
                    RAISE EXCEPTION 'Folder company_id is immutable';
                END IF;
                IF NEW.branch_id IS DISTINCT FROM OLD.branch_id THEN
                    RAISE EXCEPTION 'Folder branch scope cannot be changed';
                END IF;
            END IF;

            IF NEW.parent_folder_id IS NULL THEN
                computed_depth := 1;
            ELSE
                IF TG_OP = 'UPDATE' AND NEW.parent_folder_id = NEW.id THEN
                    RAISE EXCEPTION 'Folder cannot be its own parent';
                END IF;

                SELECT id, company_id, branch_id, depth, deleted_at
                INTO parent_row
                FROM folders
                WHERE id = NEW.parent_folder_id
                FOR SHARE;

                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Parent folder % does not exist', NEW.parent_folder_id;
                END IF;
                IF parent_row.company_id <> NEW.company_id THEN
                    RAISE EXCEPTION 'Parent folder must belong to the same company';
                END IF;
                IF parent_row.deleted_at IS NOT NULL AND NEW.deleted_at IS NULL THEN
                    RAISE EXCEPTION 'Cannot place an active folder inside a deleted parent folder';
                END IF;
                IF NEW.branch_id IS DISTINCT FROM parent_row.branch_id THEN
                    RAISE EXCEPTION 'Folder branch scope must match parent folder branch scope';
                END IF;

                IF TG_OP = 'UPDATE' AND NEW.parent_folder_id IS DISTINCT FROM OLD.parent_folder_id THEN
                    IF EXISTS (
                        WITH RECURSIVE ancestors AS (
                            SELECT id, parent_folder_id, 1 AS hop
                            FROM folders
                            WHERE id = NEW.parent_folder_id AND company_id = NEW.company_id
                            UNION ALL
                            SELECT f.id, f.parent_folder_id, a.hop + 1
                            FROM folders f
                            JOIN ancestors a ON f.id = a.parent_folder_id AND f.company_id = NEW.company_id
                            WHERE a.hop < 15
                        )
                        SELECT 1 FROM ancestors WHERE id = NEW.id
                    ) THEN
                        RAISE EXCEPTION 'Folder hierarchy cycle detected';
                    END IF;
                END IF;

                computed_depth := parent_row.depth + 1;
            END IF;

            IF computed_depth < 1 OR computed_depth > 10 THEN
                RAISE EXCEPTION 'Maximum folder hierarchy depth (10) exceeded (computed depth: %)', computed_depth;
            END IF;

            NEW.depth := computed_depth;

            -- Enforce safe empty-folder soft deletion at DB layer too
            IF TG_OP = 'UPDATE' AND OLD.deleted_at IS NULL AND NEW.deleted_at IS NOT NULL THEN
                IF EXISTS (
                    SELECT 1 FROM folders
                    WHERE company_id = NEW.company_id
                      AND parent_folder_id = NEW.id
                      AND deleted_at IS NULL
                      AND id <> NEW.id
                ) THEN
                    RAISE EXCEPTION 'Cannot delete folder containing active child folders';
                END IF;

                IF EXISTS (
                    SELECT 1 FROM documents
                    WHERE company_id = NEW.company_id
                      AND folder_id = NEW.id
                      AND purged_at IS NULL
                ) THEN
                    RAISE EXCEPTION 'Cannot delete non-empty folder containing non-purged documents';
                END IF;
            END IF;

            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;

        CREATE OR REPLACE FUNCTION folders_propagate_depth_after()
        RETURNS TRIGGER AS $$
        BEGIN
            IF NEW.deleted_at IS NULL AND NEW.depth <> OLD.depth THEN
                UPDATE folders
                SET depth = NEW.depth + 1
                WHERE company_id = NEW.company_id
                  AND parent_folder_id = NEW.id
                  AND deleted_at IS NULL
                  AND depth <> NEW.depth + 1;
            END IF;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;

        DROP TRIGGER IF EXISTS trg_folders_enforce_hierarchy_before ON folders;
        CREATE TRIGGER trg_folders_enforce_hierarchy_before
            BEFORE INSERT OR UPDATE ON folders
            FOR EACH ROW
            EXECUTE FUNCTION folders_enforce_hierarchy_before();

        DROP TRIGGER IF EXISTS trg_folders_propagate_depth_after ON folders;
        CREATE TRIGGER trg_folders_propagate_depth_after
            AFTER UPDATE OF depth, parent_folder_id ON folders
            FOR EACH ROW
            EXECUTE FUNCTION folders_propagate_depth_after();

        CREATE OR REPLACE FUNCTION documents_enforce_folder_scope_before()
        RETURNS TRIGGER AS $$
        DECLARE
            folder_row RECORD;
        BEGIN
            IF NEW.folder_id IS NOT NULL AND NEW.purged_at IS NULL THEN
                SELECT id, company_id, branch_id, deleted_at
                INTO folder_row
                FROM folders
                WHERE id = NEW.folder_id
                FOR SHARE;

                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Target folder % does not exist', NEW.folder_id;
                END IF;
                IF folder_row.company_id <> NEW.company_id THEN
                    RAISE EXCEPTION 'Document and folder must belong to the same company';
                END IF;
                IF folder_row.deleted_at IS NOT NULL THEN
                    RAISE EXCEPTION 'Cannot assign document to a deleted folder';
                END IF;
                IF folder_row.branch_id IS NOT NULL AND folder_row.branch_id <> NEW.branch_id THEN
                    RAISE EXCEPTION 'Document branch (%) does not match target branch folder (%)', NEW.branch_id, folder_row.branch_id;
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;

        DROP TRIGGER IF EXISTS trg_documents_enforce_folder_scope ON documents;
        CREATE TRIGGER trg_documents_enforce_folder_scope
            BEFORE INSERT OR UPDATE OF folder_id, branch_id ON documents
            FOR EACH ROW
            EXECUTE FUNCTION documents_enforce_folder_scope_before();
    """))


def downgrade() -> None:
    conn = op.get_bind()
    docs_in_folders = conn.execute(
        text("SELECT COUNT(*) FROM documents WHERE folder_id IS NOT NULL")
    ).scalar() or 0
    folder_rows = conn.execute(
        text("SELECT COUNT(*) FROM folders")
    ).scalar() or 0

    if (docs_in_folders > 0 or folder_rows > 0) and os.environ.get("ALLOW_DESTRUCTIVE_FOLDER_DOWNGRADE") != "1":
        raise RuntimeError(
            f"ABORTING DOWNGRADE: {folder_rows} folders and {docs_in_folders} folder-assigned documents exist. "
            "Set ALLOW_DESTRUCTIVE_FOLDER_DOWNGRADE=1 to override."
        )

    conn.execute(text("""
        DROP TRIGGER IF EXISTS trg_documents_enforce_folder_scope ON documents;
        DROP FUNCTION IF EXISTS documents_enforce_folder_scope_before();

        DROP TRIGGER IF EXISTS trg_folders_propagate_depth_after ON folders;
        DROP FUNCTION IF EXISTS folders_propagate_depth_after();

        DROP TRIGGER IF EXISTS trg_folders_enforce_hierarchy_before ON folders;
        DROP FUNCTION IF EXISTS folders_enforce_hierarchy_before();

        ALTER TABLE documents
            DROP CONSTRAINT IF EXISTS fk_documents_company_folder;
        ALTER TABLE documents
            DROP COLUMN IF EXISTS folder_id;

        DROP TABLE IF EXISTS folders CASCADE;
    """))
