"""admin_approved_mfa_reset_workflow

Revision ID: c4d5e6f7a8b9
Revises: b3c4d5e6f7a8
Create Date: 2026-12-02 15:50:00.000000

Objective:
- Add mfa_reset_required flag on users and master_admins.
- Create mfa_reset_requests with strict identity, non-self-decision, and
  PostgreSQL partial unique constraints ensuring at most one active reset
  workflow ('PENDING', 'APPROVED', 'EMAIL_VERIFIED') per user or Master Admin.
- Create mfa_reset_verification_tokens for hashed, single-use email tokens.
- Create notification_outbox for transactional, idempotent email delivery with
  encrypted transient sensitive payload and allowlisted error tracking.
"""
import os
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text


# revision identifiers, used by Alembic.
revision: str = "c4d5e6f7a8b9"
down_revision: Union[str, Sequence[str], None] = "b3c4d5e6f7a8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()

    conn.execute(text("""
        ALTER TABLE users
            ADD COLUMN IF NOT EXISTS mfa_reset_required BOOLEAN NOT NULL DEFAULT FALSE;

        ALTER TABLE master_admins
            ADD COLUMN IF NOT EXISTS mfa_reset_required BOOLEAN NOT NULL DEFAULT FALSE;
    """))

    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS mfa_reset_requests (
            id SERIAL PRIMARY KEY,
            identity_type VARCHAR(32) NOT NULL,
            user_id INTEGER NULL REFERENCES users(id) ON DELETE CASCADE,
            master_admin_id INTEGER NULL REFERENCES master_admins(id) ON DELETE CASCADE,
            company_id INTEGER NULL REFERENCES companies(id) ON DELETE CASCADE,
            branch_id INTEGER NULL REFERENCES branches(id) ON DELETE SET NULL,
            requester_role VARCHAR(64) NOT NULL,
            requester_highest_tier VARCHAR(32) NOT NULL,
            source VARCHAR(32) NOT NULL DEFAULT 'user_request',
            reason TEXT NOT NULL,
            status VARCHAR(32) NOT NULL DEFAULT 'PENDING',
            request_ip VARCHAR(64) NULL,
            request_user_agent VARCHAR(512) NULL,
            request_device_info VARCHAR(255) NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            expires_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
            initial_approver_tier VARCHAR(32) NOT NULL,
            current_escalation_tier VARCHAR(32) NOT NULL,
            escalated_at TIMESTAMP WITHOUT TIME ZONE NULL,
            escalation_level_count INTEGER NOT NULL DEFAULT 0,
            decided_by_type VARCHAR(32) NULL,
            decided_by_user_id INTEGER NULL REFERENCES users(id) ON DELETE SET NULL,
            decided_by_master_admin_id INTEGER NULL REFERENCES master_admins(id) ON DELETE SET NULL,
            decided_by_role VARCHAR(64) NULL,
            decided_by_scope VARCHAR(255) NULL,
            decided_at TIMESTAMP WITHOUT TIME ZONE NULL,
            decision_ip VARCHAR(64) NULL,
            decision_user_agent VARCHAR(512) NULL,
            decision_note TEXT NULL,
            identity_verified_confirmed BOOLEAN NOT NULL DEFAULT FALSE,
            admin_mfa_verified_at TIMESTAMP WITHOUT TIME ZONE NULL,
            cooldown_until TIMESTAMP WITHOUT TIME ZONE NULL,
            enrollment_window_expires_at TIMESTAMP WITHOUT TIME ZONE NULL,
            resend_count INTEGER NOT NULL DEFAULT 0,
            last_resend_at TIMESTAMP WITHOUT TIME ZONE NULL,
            email_verified_at TIMESTAMP WITHOUT TIME ZONE NULL,
            completed_at TIMESTAMP WITHOUT TIME ZONE NULL,
            completed_ip VARCHAR(64) NULL,
            failure_code VARCHAR(64) NULL,
            CONSTRAINT chk_mfa_reset_req_exclusive_identity CHECK (
                (identity_type = 'user' AND user_id IS NOT NULL AND master_admin_id IS NULL) OR
                (identity_type = 'master_admin' AND master_admin_id IS NOT NULL AND user_id IS NULL)
            ),
            CONSTRAINT chk_mfa_reset_req_no_self_decision CHECK (
                (decided_by_user_id IS NULL OR user_id IS NULL OR decided_by_user_id <> user_id) AND
                (decided_by_master_admin_id IS NULL OR master_admin_id IS NULL OR decided_by_master_admin_id <> master_admin_id)
            ),
            CONSTRAINT chk_mfa_reset_req_status CHECK (
                status IN ('PENDING', 'APPROVED', 'DENIED', 'EXPIRED', 'EMAIL_VERIFIED', 'RESET_COMPLETED', 'RESET_FAILED')
            )
        );

        CREATE INDEX IF NOT EXISTS ix_mfa_reset_requests_user_id ON mfa_reset_requests (user_id);
        CREATE INDEX IF NOT EXISTS ix_mfa_reset_requests_master_admin_id ON mfa_reset_requests (master_admin_id);
        CREATE INDEX IF NOT EXISTS ix_mfa_reset_requests_company_id ON mfa_reset_requests (company_id);
        CREATE INDEX IF NOT EXISTS ix_mfa_reset_requests_branch_id ON mfa_reset_requests (branch_id);
        CREATE INDEX IF NOT EXISTS ix_mfa_reset_requests_status ON mfa_reset_requests (status);
        CREATE INDEX IF NOT EXISTS ix_mfa_reset_requests_created_at ON mfa_reset_requests (created_at);
        CREATE INDEX IF NOT EXISTS ix_mfa_reset_requests_expires_at ON mfa_reset_requests (expires_at);
        CREATE INDEX IF NOT EXISTS ix_mfa_reset_requests_escalation_tier ON mfa_reset_requests (current_escalation_tier);
        CREATE INDEX IF NOT EXISTS ix_mfa_reset_requests_cooldown_until ON mfa_reset_requests (cooldown_until);
        CREATE INDEX IF NOT EXISTS ix_mfa_reset_requests_enroll_exp ON mfa_reset_requests (enrollment_window_expires_at);

        CREATE UNIQUE INDEX IF NOT EXISTS uq_mfa_reset_active_user
            ON mfa_reset_requests (user_id)
            WHERE status IN ('PENDING', 'APPROVED', 'EMAIL_VERIFIED') AND user_id IS NOT NULL;

        CREATE UNIQUE INDEX IF NOT EXISTS uq_mfa_reset_active_master_admin
            ON mfa_reset_requests (master_admin_id)
            WHERE status IN ('PENDING', 'APPROVED', 'EMAIL_VERIFIED') AND master_admin_id IS NOT NULL;
    """))

    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS mfa_reset_verification_tokens (
            id SERIAL PRIMARY KEY,
            reset_request_id INTEGER NOT NULL REFERENCES mfa_reset_requests(id) ON DELETE CASCADE,
            token_hash VARCHAR(128) NOT NULL UNIQUE,
            expires_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
            used_at TIMESTAMP WITHOUT TIME ZONE NULL,
            revoked_at TIMESTAMP WITHOUT TIME ZONE NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            request_ip VARCHAR(64) NULL
        );

        CREATE INDEX IF NOT EXISTS ix_mfa_reset_vtok_req_id ON mfa_reset_verification_tokens (reset_request_id);
        CREATE INDEX IF NOT EXISTS ix_mfa_reset_vtok_expires_at ON mfa_reset_verification_tokens (expires_at);
    """))

    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS notification_outbox (
            id SERIAL PRIMARY KEY,
            dedupe_key VARCHAR(255) NOT NULL UNIQUE,
            event_type VARCHAR(100) NOT NULL,
            channel VARCHAR(32) NOT NULL DEFAULT 'email',
            recipient_email VARCHAR(255) NOT NULL,
            template_key VARCHAR(100) NOT NULL,
            template_vars JSONB NOT NULL DEFAULT '{}'::jsonb,
            encrypted_sensitive_payload TEXT NULL,
            status VARCHAR(32) NOT NULL DEFAULT 'PENDING',
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 5,
            next_retry_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            last_error_code VARCHAR(64) NULL,
            last_error VARCHAR(255) NULL,
            related_object_type VARCHAR(64) NULL,
            related_object_id VARCHAR(64) NULL,
            sent_at TIMESTAMP WITHOUT TIME ZONE NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
            CONSTRAINT chk_notification_outbox_status CHECK (
                status IN ('PENDING', 'SENT', 'FAILED', 'DEAD_LETTER', 'CANCELLED')
            )
        );

        CREATE INDEX IF NOT EXISTS ix_notification_outbox_event_type ON notification_outbox (event_type);
        CREATE INDEX IF NOT EXISTS ix_notification_outbox_recipient ON notification_outbox (recipient_email);
        CREATE INDEX IF NOT EXISTS ix_notification_outbox_status ON notification_outbox (status);
        CREATE INDEX IF NOT EXISTS ix_notification_outbox_due ON notification_outbox (status, next_retry_at);
        CREATE INDEX IF NOT EXISTS ix_notification_outbox_rel_obj ON notification_outbox (related_object_type, related_object_id);
    """))


def downgrade() -> None:
    conn = op.get_bind()
    active_count = conn.execute(text(
        "SELECT COUNT(*) FROM mfa_reset_requests WHERE status IN ('PENDING', 'APPROVED', 'EMAIL_VERIFIED')"
    )).scalar() or 0
    if active_count > 0 and os.environ.get("FORCE_DROP_MFA_DATA") != "true":
        raise RuntimeError(
            f"ABORTING DOWNGRADE: {active_count} active MFA reset requests exist. Set FORCE_DROP_MFA_DATA=true to override."
        )

    conn.execute(text("""
        DROP TABLE IF EXISTS notification_outbox CASCADE;
        DROP TABLE IF EXISTS mfa_reset_verification_tokens CASCADE;
        DROP TABLE IF EXISTS mfa_reset_requests CASCADE;
        ALTER TABLE master_admins DROP COLUMN IF EXISTS mfa_reset_required;
        ALTER TABLE users DROP COLUMN IF EXISTS mfa_reset_required;
    """))
