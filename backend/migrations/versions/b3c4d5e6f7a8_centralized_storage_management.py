"""centralized_storage_management

Revision ID: b3c4d5e6f7a8
Revises: a2b3c4d5e6f7
Create Date: 2026-12-01 15:22:00.000000

Objective:
- Extend companies with storage_used_bytes, storage_reserved_bytes, storage_warning_threshold_pct.
- Extend documents with scheduled_purge_at, permanent_delete_status, permanent_delete_error, purged_at.
- Create centralized storage tables:
  * storage_objects (with tenant-isolated composite key (id, owner_key))
  * storage_object_references (composite FK ON UPDATE CASCADE ON DELETE CASCADE)
  * storage_object_replicas (canonical + legacy mirror copy tracking)
  * storage_reservations (crash-recoverable quota reservations)
  * storage_ledger (append-only idempotent audit ledger)
  * storage_reconciliation_runs & storage_reconciliation_items
- Initialize storage_architecture_mode setting and trash_retention_days default.
- Enforce two-stage downgrade protection inside downgrade().
"""
import os
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text


# revision identifiers, used by Alembic.
revision: str = "b3c4d5e6f7a8"
down_revision: Union[str, Sequence[str], None] = "a2b3c4d5e6f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()

    # 1. Extend companies table
    conn.execute(text("""
        ALTER TABLE companies
            ADD COLUMN IF NOT EXISTS storage_used_bytes BIGINT NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS storage_reserved_bytes BIGINT NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS storage_warning_threshold_pct INTEGER NOT NULL DEFAULT 90;

        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_company_storage_used_nonneg') THEN
                ALTER TABLE companies ADD CONSTRAINT chk_company_storage_used_nonneg CHECK (storage_used_bytes >= 0);
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_company_storage_reserved_nonneg') THEN
                ALTER TABLE companies ADD CONSTRAINT chk_company_storage_reserved_nonneg CHECK (storage_reserved_bytes >= 0);
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_company_storage_warning_pct') THEN
                ALTER TABLE companies ADD CONSTRAINT chk_company_storage_warning_pct CHECK (storage_warning_threshold_pct >= 1 AND storage_warning_threshold_pct <= 100);
            END IF;
        END $$;
    """))

    # 2. Extend documents table
    conn.execute(text("""
        ALTER TABLE documents
            ADD COLUMN IF NOT EXISTS scheduled_purge_at TIMESTAMP WITHOUT TIME ZONE NULL,
            ADD COLUMN IF NOT EXISTS permanent_delete_status VARCHAR(32) NULL,
            ADD COLUMN IF NOT EXISTS permanent_delete_error TEXT NULL,
            ADD COLUMN IF NOT EXISTS purged_at TIMESTAMP WITHOUT TIME ZONE NULL;

        CREATE INDEX IF NOT EXISTS ix_documents_scheduled_purge_at ON documents(scheduled_purge_at);
        CREATE INDEX IF NOT EXISTS ix_documents_permanent_delete_status ON documents(permanent_delete_status);
        CREATE INDEX IF NOT EXISTS ix_documents_purged_at ON documents(purged_at);
    """))

    # 3. Create storage_objects table
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS storage_objects (
            id BIGSERIAL PRIMARY KEY,
            ownership_scope VARCHAR(32) NOT NULL DEFAULT 'company',
            company_id INTEGER NULL REFERENCES companies(id) ON DELETE CASCADE,
            owner_key VARCHAR(64) NOT NULL,
            branch_id INTEGER NULL,
            storage_backend VARCHAR(32) NOT NULL DEFAULT 'local',
            storage_key VARCHAR(512) NOT NULL,
            canonical_path VARCHAR(1024) NULL,
            category VARCHAR(64) NOT NULL,
            counts_toward_quota BOOLEAN NOT NULL DEFAULT TRUE,
            is_retention_protected BOOLEAN NOT NULL DEFAULT FALSE,
            retention_reason VARCHAR(64) NULL,
            original_filename VARCHAR(512) NULL,
            stored_filename VARCHAR(255) NULL,
            mime_type VARCHAR(128) NULL,
            size_bytes BIGINT NOT NULL DEFAULT 0,
            expected_size_bytes BIGINT NULL,
            sha256 VARCHAR(64) NULL,
            status VARCHAR(32) NOT NULL DEFAULT 'active',
            reconciliation_epoch INTEGER NOT NULL DEFAULT 0,
            deleted_at TIMESTAMP WITHOUT TIME ZONE NULL,
            scheduled_purge_at TIMESTAMP WITHOUT TIME ZONE NULL,
            purged_at TIMESTAMP WITHOUT TIME ZONE NULL,
            delete_attempts INTEGER NOT NULL DEFAULT 0,
            last_delete_error TEXT NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_storage_objects_id_owner UNIQUE (id, owner_key),
            CONSTRAINT chk_storage_objects_owner_consistency CHECK (
                (ownership_scope = 'company' AND company_id IS NOT NULL AND owner_key = ('company:' || company_id::text))
                OR (ownership_scope IN ('onboarding', 'platform') AND company_id IS NULL)
            ),
            CONSTRAINT chk_storage_objects_size_nonneg CHECK (size_bytes >= 0),
            CONSTRAINT chk_storage_objects_status CHECK (
                status IN ('active', 'soft_deleted', 'pending_delete', 'deleting', 'delete_failed', 'purged', 'missing')
            )
        );

        CREATE UNIQUE INDEX IF NOT EXISTS uq_storage_objects_active_key
            ON storage_objects (storage_backend, storage_key) WHERE status != 'purged';
        CREATE INDEX IF NOT EXISTS ix_storage_objects_company_id ON storage_objects(company_id);
        CREATE INDEX IF NOT EXISTS ix_storage_objects_owner_key ON storage_objects(owner_key);
        CREATE INDEX IF NOT EXISTS ix_storage_objects_branch_id ON storage_objects(branch_id);
        CREATE INDEX IF NOT EXISTS ix_storage_objects_category ON storage_objects(category);
        CREATE INDEX IF NOT EXISTS ix_storage_objects_sha256 ON storage_objects(sha256);
        CREATE INDEX IF NOT EXISTS ix_storage_objects_status ON storage_objects(status);
        CREATE INDEX IF NOT EXISTS ix_storage_objects_scheduled_purge_at ON storage_objects(scheduled_purge_at);
        CREATE INDEX IF NOT EXISTS ix_storage_objects_company_sha256 ON storage_objects(company_id, sha256);
        CREATE INDEX IF NOT EXISTS ix_storage_objects_company_category ON storage_objects(company_id, category);
    """))

    # 4. Create storage_object_references table (composite tenant-safe FK)
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS storage_object_references (
            id BIGSERIAL PRIMARY KEY,
            storage_object_id BIGINT NOT NULL,
            ownership_scope VARCHAR(32) NOT NULL DEFAULT 'company',
            company_id INTEGER NULL REFERENCES companies(id) ON DELETE CASCADE,
            owner_key VARCHAR(64) NOT NULL,
            entity_type VARCHAR(64) NOT NULL,
            entity_id VARCHAR(128) NOT NULL,
            reference_role VARCHAR(32) NOT NULL DEFAULT 'primary',
            lifecycle_state VARCHAR(32) NOT NULL DEFAULT 'active',
            is_retention_protected BOOLEAN NOT NULL DEFAULT FALSE,
            deleted_at TIMESTAMP WITHOUT TIME ZONE NULL,
            scheduled_purge_at TIMESTAMP WITHOUT TIME ZONE NULL,
            purged_at TIMESTAMP WITHOUT TIME ZONE NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            CONSTRAINT fk_ref_storage_object_owner
                FOREIGN KEY (storage_object_id, owner_key)
                REFERENCES storage_objects(id, owner_key)
                ON UPDATE CASCADE ON DELETE CASCADE,
            CONSTRAINT chk_storage_ref_owner CHECK (
                (ownership_scope = 'company' AND company_id IS NOT NULL AND owner_key = ('company:' || company_id::text))
                OR (ownership_scope IN ('onboarding', 'platform') AND company_id IS NULL)
            ),
            CONSTRAINT chk_storage_ref_lifecycle CHECK (
                lifecycle_state IN ('active', 'soft_deleted', 'pending_delete', 'purged')
            )
        );

        CREATE UNIQUE INDEX IF NOT EXISTS uq_storage_ref_unique_active
            ON storage_object_references (storage_object_id, entity_type, entity_id, reference_role)
            WHERE lifecycle_state != 'purged';
        CREATE INDEX IF NOT EXISTS ix_storage_ref_object_id ON storage_object_references(storage_object_id);
        CREATE INDEX IF NOT EXISTS ix_storage_ref_company_id ON storage_object_references(company_id);
        CREATE INDEX IF NOT EXISTS ix_storage_ref_lifecycle ON storage_object_references(lifecycle_state);
        CREATE INDEX IF NOT EXISTS ix_storage_ref_entity ON storage_object_references(entity_type, entity_id);
    """))

    # 5. Create storage_object_replicas table
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS storage_object_replicas (
            id BIGSERIAL PRIMARY KEY,
            storage_object_id BIGINT NOT NULL REFERENCES storage_objects(id) ON DELETE CASCADE,
            storage_backend VARCHAR(32) NOT NULL DEFAULT 'local',
            root_path VARCHAR(512) NOT NULL,
            storage_key VARCHAR(512) NOT NULL,
            canonical_path VARCHAR(1024) NOT NULL,
            is_primary BOOLEAN NOT NULL DEFAULT FALSE,
            size_bytes BIGINT NOT NULL DEFAULT 0,
            sha256 VARCHAR(64) NOT NULL,
            status VARCHAR(32) NOT NULL DEFAULT 'active',
            verified_at TIMESTAMP WITHOUT TIME ZONE NULL,
            removed_at TIMESTAMP WITHOUT TIME ZONE NULL,
            last_error TEXT NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            CONSTRAINT chk_storage_replica_status CHECK (
                status IN ('active', 'pending_cleanup', 'removed', 'missing')
            )
        );

        CREATE UNIQUE INDEX IF NOT EXISTS uq_replica_active_path
            ON storage_object_replicas (canonical_path) WHERE status != 'removed';
        CREATE INDEX IF NOT EXISTS ix_storage_replica_object_id ON storage_object_replicas(storage_object_id);
        CREATE INDEX IF NOT EXISTS ix_storage_replica_status ON storage_object_replicas(status);
    """))

    # 6. Create storage_reservations table
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS storage_reservations (
            id BIGSERIAL PRIMARY KEY,
            reservation_token VARCHAR(64) NOT NULL UNIQUE,
            company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            user_id INTEGER NULL REFERENCES users(id) ON DELETE SET NULL,
            category VARCHAR(64) NOT NULL,
            staged_storage_key VARCHAR(512) NOT NULL,
            target_storage_key VARCHAR(512) NULL,
            reserved_bytes BIGINT NOT NULL,
            actual_bytes BIGINT NULL,
            status VARCHAR(32) NOT NULL DEFAULT 'reserved',
            idempotency_key VARCHAR(128) NULL UNIQUE,
            storage_object_id BIGINT NULL REFERENCES storage_objects(id) ON DELETE SET NULL,
            expires_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
            finalized_at TIMESTAMP WITHOUT TIME ZONE NULL,
            released_at TIMESTAMP WITHOUT TIME ZONE NULL,
            error_message TEXT NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            CONSTRAINT chk_storage_res_bytes_nonneg CHECK (reserved_bytes >= 0),
            CONSTRAINT chk_storage_res_status CHECK (
                status IN ('reserved', 'finalizing', 'finalized', 'released', 'expired')
            )
        );

        CREATE INDEX IF NOT EXISTS ix_storage_res_company_id ON storage_reservations(company_id);
        CREATE INDEX IF NOT EXISTS ix_storage_res_status ON storage_reservations(status);
        CREATE INDEX IF NOT EXISTS ix_storage_res_expires_at ON storage_reservations(expires_at);
    """))

    # 7. Create storage_ledger table
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS storage_ledger (
            id BIGSERIAL PRIMARY KEY,
            company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            storage_object_id BIGINT NULL REFERENCES storage_objects(id) ON DELETE SET NULL,
            reservation_id BIGINT NULL REFERENCES storage_reservations(id) ON DELETE SET NULL,
            event_type VARCHAR(48) NOT NULL,
            delta_bytes BIGINT NOT NULL,
            balance_after_bytes BIGINT NOT NULL,
            idempotency_key VARCHAR(180) NOT NULL UNIQUE,
            actor_type VARCHAR(32) NULL,
            actor_id INTEGER NULL,
            description TEXT NULL,
            metadata_json JSONB NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS ix_storage_ledger_company_id ON storage_ledger(company_id);
        CREATE INDEX IF NOT EXISTS ix_storage_ledger_object_id ON storage_ledger(storage_object_id);
        CREATE INDEX IF NOT EXISTS ix_storage_ledger_event_type ON storage_ledger(event_type);
        CREATE INDEX IF NOT EXISTS ix_storage_ledger_created_at ON storage_ledger(created_at);
    """))

    # 8. Create storage_reconciliation_runs & storage_reconciliation_items
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS storage_reconciliation_runs (
            id BIGSERIAL PRIMARY KEY,
            trigger_type VARCHAR(32) NOT NULL DEFAULT 'manual',
            triggered_by INTEGER NULL REFERENCES master_admins(id) ON DELETE SET NULL,
            company_id INTEGER NULL REFERENCES companies(id) ON DELETE SET NULL,
            status VARCHAR(32) NOT NULL DEFAULT 'running',
            summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            started_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            completed_at TIMESTAMP WITHOUT TIME ZONE NULL
        );

        CREATE INDEX IF NOT EXISTS ix_storage_recon_runs_company ON storage_reconciliation_runs(company_id);

        CREATE TABLE IF NOT EXISTS storage_reconciliation_items (
            id BIGSERIAL PRIMARY KEY,
            run_id BIGINT NOT NULL REFERENCES storage_reconciliation_runs(id) ON DELETE CASCADE,
            company_id INTEGER NULL REFERENCES companies(id) ON DELETE SET NULL,
            storage_object_id BIGINT NULL REFERENCES storage_objects(id) ON DELETE SET NULL,
            discrepancy_type VARCHAR(64) NOT NULL,
            severity VARCHAR(16) NOT NULL DEFAULT 'medium',
            resolution_status VARCHAR(32) NOT NULL DEFAULT 'open',
            details_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            resolved_at TIMESTAMP WITHOUT TIME ZONE NULL,
            resolved_by INTEGER NULL REFERENCES master_admins(id) ON DELETE SET NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS ix_storage_recon_items_run_id ON storage_reconciliation_items(run_id);
        CREATE INDEX IF NOT EXISTS ix_storage_recon_items_company_id ON storage_reconciliation_items(company_id);
        CREATE INDEX IF NOT EXISTS ix_storage_recon_items_obj_id ON storage_reconciliation_items(storage_object_id);
        CREATE INDEX IF NOT EXISTS ix_storage_recon_items_type ON storage_reconciliation_items(discrepancy_type);
        CREATE INDEX IF NOT EXISTS ix_storage_recon_items_status ON storage_reconciliation_items(resolution_status);
    """))

    # 9. Seed storage_architecture_mode & trash_retention_days in platform_settings
    conn.execute(text("""
        INSERT INTO platform_settings (key, value, updated_at)
        VALUES ('storage_architecture_mode', '{"mode": "legacy", "activated_at": null}'::json, NOW())
        ON CONFLICT (key) DO NOTHING;

        UPDATE platform_settings
        SET value = (value::jsonb || '{"trash_retention_days": 30}'::jsonb)::json
        WHERE key = 'system_defaults' AND NOT (value::jsonb ? 'trash_retention_days');
    """))


def downgrade() -> None:
    conn = op.get_bind()
    allow_destructive = os.getenv("ALLOW_DESTRUCTIVE_STORAGE_DOWNGRADE", "") == "1"

    if not allow_destructive:
        mode_row = conn.execute(
            text("SELECT value->>'mode' FROM platform_settings WHERE key = 'storage_architecture_mode'")
        ).scalar()
        live_ledger_count = conn.execute(
            text("SELECT COUNT(*) FROM storage_ledger WHERE event_type != 'backfill'")
        ).scalar() or 0
        delete_state_count = conn.execute(
            text("SELECT COUNT(*) FROM storage_objects WHERE status IN ('pending_delete', 'deleting', 'purged')")
        ).scalar() or 0

        if mode_row == "active" or live_ledger_count > 0 or delete_state_count > 0:
            raise RuntimeError(
                "Refusing destructive storage schema downgrade: centralized storage architecture is active "
                f"(mode={mode_row!r}, live_ledger={live_ledger_count}, deletions={delete_state_count}). "
                "Follow two-stage rollback: roll back application code while keeping tables, or set "
                "ALLOW_DESTRUCTIVE_STORAGE_DOWNGRADE=1 after verified backups."
            )

    conn.execute(text("DELETE FROM platform_settings WHERE key = 'storage_architecture_mode';"))
    conn.execute(text("DROP TABLE IF EXISTS storage_reconciliation_items;"))
    conn.execute(text("DROP TABLE IF EXISTS storage_reconciliation_runs;"))
    conn.execute(text("DROP TABLE IF EXISTS storage_ledger;"))
    conn.execute(text("DROP TABLE IF EXISTS storage_reservations;"))
    conn.execute(text("DROP TABLE IF EXISTS storage_object_replicas;"))
    conn.execute(text("DROP TABLE IF EXISTS storage_object_references;"))
    conn.execute(text("DROP TABLE IF EXISTS storage_objects;"))

    conn.execute(text("""
        ALTER TABLE documents
            DROP COLUMN IF EXISTS purged_at,
            DROP COLUMN IF EXISTS permanent_delete_error,
            DROP COLUMN IF EXISTS permanent_delete_status,
            DROP COLUMN IF EXISTS scheduled_purge_at;
    """))

    conn.execute(text("""
        ALTER TABLE companies
            DROP CONSTRAINT IF EXISTS chk_company_storage_warning_pct,
            DROP CONSTRAINT IF EXISTS chk_company_storage_reserved_nonneg,
            DROP CONSTRAINT IF EXISTS chk_company_storage_used_nonneg,
            DROP COLUMN IF EXISTS storage_warning_threshold_pct,
            DROP COLUMN IF EXISTS storage_reserved_bytes,
            DROP COLUMN IF EXISTS storage_used_bytes;
    """))
