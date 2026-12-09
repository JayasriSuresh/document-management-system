"""Dynamic RBAC Phase 1 schema foundation (additive tables, columns, and NOT VALID composite FKs).

Revision ID: l3f4a5b6c7d8
Revises: k2e3f4a5b6c7
Create Date: 2026-12-09 15:05:00.000000
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "l3f4a5b6c7d8"
down_revision = "k2e3f4a5b6c7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Extend users & companies
    op.add_column("users", sa.Column("authz_version", sa.Integer(), nullable=False, server_default="1"))
    op.create_unique_constraint("uq_users_company_id_id", "users", ["company_id", "id"])

    op.add_column("companies", sa.Column("admin_policy_version", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("companies", sa.Column("rbac_mode", sa.String(length=16), nullable=False, server_default="legacy"))
    op.add_column("companies", sa.Column("rbac_writes_frozen", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    op.create_check_constraint(
        "chk_companies_rbac_mode",
        "companies",
        "rbac_mode IN ('legacy', 'shadow', 'enforced')",
    )

    # 2. company_roles
    op.create_table(
        "company_roles",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE", name="fk_company_roles_company_id"), nullable=False),
        sa.Column("code", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("scope_type", sa.String(length=16), nullable=False),
        sa.Column("owner_type", sa.String(length=16), nullable=False),
        sa.Column("owner_branch_id", sa.Integer(), nullable=True),
        sa.Column("requires_single_branch", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("updated_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("NOW()")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("NOW()")),
        sa.Column("retired_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("company_id", "id", name="uq_company_roles_company_id_id"),
        sa.UniqueConstraint("company_id", "code", name="uq_company_roles_company_code"),
        sa.CheckConstraint("scope_type IN ('company', 'branch')", name="chk_company_roles_scope_type"),
        sa.CheckConstraint("owner_type IN ('system', 'company', 'branch')", name="chk_company_roles_owner_type"),
        sa.CheckConstraint(
            "(owner_type = 'branch' AND owner_branch_id IS NOT NULL AND scope_type = 'branch') OR "
            "(owner_type <> 'branch' AND owner_branch_id IS NULL)",
            name="chk_company_roles_owner_branch_consistency",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "owner_branch_id"],
            ["branches.company_id", "branches.id"],
            name="fk_company_roles_owner_branch",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "created_by"],
            ["users.company_id", "users.id"],
            name="fk_company_roles_created_by",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "updated_by"],
            ["users.company_id", "users.id"],
            name="fk_company_roles_updated_by",
            ondelete="SET NULL",
        ),
    )
    op.create_index("ix_company_roles_company_active", "company_roles", ["company_id", "is_active"])

    # 3. company_role_versions (immutable snapshots)
    op.create_table(
        "company_role_versions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("role_id", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("permissions_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("changed_by_user_id", sa.Integer(), nullable=True),
        sa.Column("change_reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("NOW()")),
        sa.UniqueConstraint("role_id", "version", name="uq_crv_role_version"),
        sa.ForeignKeyConstraint(
            ["company_id", "role_id"],
            ["company_roles.company_id", "company_roles.id"],
            name="fk_crv_company_role",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "changed_by_user_id"],
            ["users.company_id", "users.id"],
            name="fk_crv_changed_by",
            ondelete="SET NULL",
        ),
    )
    op.create_index("ix_crv_company_role", "company_role_versions", ["company_id", "role_id"])

    op.execute("""
        CREATE OR REPLACE FUNCTION company_role_versions_prevent_mutation()
        RETURNS trigger AS $$
        BEGIN
            IF current_setting('dms.allow_rbac_snapshot_cleanup', true) = '1' THEN
                RETURN COALESCE(NEW, OLD);
            END IF;
            RAISE EXCEPTION 'company_role_versions rows are immutable';
        END;
        $$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE TRIGGER company_role_versions_immutable_trg
        BEFORE UPDATE OR DELETE ON company_role_versions
        FOR EACH ROW EXECUTE FUNCTION company_role_versions_prevent_mutation();
    """)

    # 4. company_admin_policies
    op.create_table(
        "company_admin_policies",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE", name="fk_cap_company_id"), nullable=False),
        sa.Column("permission_code", sa.String(length=100), nullable=False),
        sa.Column("can_exercise", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("can_delegate", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("max_delegatable_scope", sa.String(length=16), nullable=False, server_default="branch"),
        sa.Column("updated_by_master_admin_id", sa.Integer(), sa.ForeignKey("master_admins.id", ondelete="SET NULL", name="fk_cap_master_admin"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("NOW()")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("NOW()")),
        sa.UniqueConstraint("company_id", "permission_code", name="uq_cap_company_perm"),
        sa.CheckConstraint("max_delegatable_scope IN ('company', 'branch')", name="chk_cap_max_scope"),
    )
    op.create_index("ix_cap_company_id", "company_admin_policies", ["company_id"])

    # 5. user_branch_assignments
    op.create_table(
        "user_branch_assignments",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("branch_id", sa.Integer(), nullable=False),
        sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("NOW()")),
        sa.UniqueConstraint("user_id", "branch_id", name="uq_uba_user_branch"),
        sa.ForeignKeyConstraint(
            ["company_id", "user_id"],
            ["users.company_id", "users.id"],
            name="fk_uba_company_user",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "branch_id"],
            ["branches.company_id", "branches.id"],
            name="fk_uba_company_branch",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "created_by"],
            ["users.company_id", "users.id"],
            name="fk_uba_created_by",
            ondelete="SET NULL",
        ),
    )
    op.create_index("ix_uba_company_user", "user_branch_assignments", ["company_id", "user_id"])
    op.create_index("ix_uba_company_branch", "user_branch_assignments", ["company_id", "branch_id"])
    op.execute(
        "CREATE UNIQUE INDEX uq_user_single_primary_branch ON user_branch_assignments (user_id) WHERE is_primary = TRUE"
    )

    # 6. Extend user_role_assignments (additive, NOT VALID composite FKs first)
    op.add_column("user_role_assignments", sa.Column("company_id", sa.Integer(), nullable=True))
    op.add_column("user_role_assignments", sa.Column("role_id", sa.Integer(), nullable=True))
    op.add_column("user_role_assignments", sa.Column("status", sa.String(length=16), nullable=False, server_default="active"))
    op.add_column("user_role_assignments", sa.Column("expires_at", sa.DateTime(), nullable=True))
    op.add_column("user_role_assignments", sa.Column("revoked_at", sa.DateTime(), nullable=True))
    op.add_column("user_role_assignments", sa.Column("revoked_by", sa.Integer(), nullable=True))
    op.add_column("user_role_assignments", sa.Column("revoke_reason", sa.Text(), nullable=True))

    op.create_check_constraint(
        "chk_ura_status",
        "user_role_assignments",
        "status IN ('active', 'revoked', 'expired')",
    )
    op.create_index("ix_ura_company_status", "user_role_assignments", ["company_id", "status"])
    op.create_index("ix_ura_role_id", "user_role_assignments", ["role_id"])

    op.execute("""
        ALTER TABLE user_role_assignments
        ADD CONSTRAINT fk_ura_company_user
        FOREIGN KEY (company_id, user_id) REFERENCES users (company_id, id) ON DELETE CASCADE NOT VALID
    """)
    op.execute("""
        ALTER TABLE user_role_assignments
        ADD CONSTRAINT fk_ura_company_role
        FOREIGN KEY (company_id, role_id) REFERENCES company_roles (company_id, id) ON DELETE RESTRICT NOT VALID
    """)
    op.execute("""
        ALTER TABLE user_role_assignments
        ADD CONSTRAINT fk_ura_revoked_by
        FOREIGN KEY (revoked_by) REFERENCES users (id) ON DELETE SET NULL NOT VALID
    """)

    # 7. role_change_requests
    op.create_table(
        "role_change_requests",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE", name="fk_rcr_company_id"), nullable=False),
        sa.Column("branch_id", sa.Integer(), nullable=True),
        sa.Column("requester_id", sa.Integer(), nullable=False),
        sa.Column("target_user_id", sa.Integer(), nullable=True),
        sa.Column("target_role_id", sa.Integer(), nullable=True),
        sa.Column("request_type", sa.String(length=32), nullable=False),
        sa.Column("expected_role_version", sa.Integer(), nullable=True),
        sa.Column("proposed_name", sa.String(length=120), nullable=True),
        sa.Column("proposed_description", sa.Text(), nullable=True),
        sa.Column("requested_permissions_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="pending_review"),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.Column("reviewer_user_id", sa.Integer(), nullable=True),
        sa.Column("reviewer_master_admin_id", sa.Integer(), sa.ForeignKey("master_admins.id", ondelete="SET NULL", name="fk_rcr_reviewer_master_admin"), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("applied_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("NOW()")),
        sa.CheckConstraint(
            "request_type IN ('create_branch_role', 'update_branch_role', 'assign_user_role', 'grant_global_admin')",
            name="chk_rcr_request_type",
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'submitted', 'pending_review', 'approved', 'rejected', 'withdrawn', 'expired', 'applied', 'apply_failed')",
            name="chk_rcr_status",
        ),
        sa.CheckConstraint(
            "NOT (reviewer_user_id IS NOT NULL AND reviewer_master_admin_id IS NOT NULL)",
            name="chk_rcr_reviewer_xor",
        ),
        sa.CheckConstraint(
            "reviewer_user_id IS NULL OR reviewer_user_id <> requester_id",
            name="chk_rcr_no_self_approval",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "branch_id"],
            ["branches.company_id", "branches.id"],
            name="fk_rcr_company_branch",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "requester_id"],
            ["users.company_id", "users.id"],
            name="fk_rcr_requester",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "target_user_id"],
            ["users.company_id", "users.id"],
            name="fk_rcr_target_user",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "target_role_id"],
            ["company_roles.company_id", "company_roles.id"],
            name="fk_rcr_target_role",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "reviewer_user_id"],
            ["users.company_id", "users.id"],
            name="fk_rcr_reviewer_user",
            ondelete="SET NULL",
        ),
    )
    op.create_index("ix_rcr_company_status", "role_change_requests", ["company_id", "status"])

    # 8. rbac_baseline_snapshots (pre-cutover rollback snapshot)
    op.create_table(
        "rbac_baseline_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE", name="fk_rbs_company_id"), nullable=False),
        sa.Column("snapshot_label", sa.String(length=64), nullable=False),
        sa.Column("snapshot_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=False, server_default="phase1_backfill"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("NOW()")),
    )
    op.create_index("ix_rbs_company_label", "rbac_baseline_snapshots", ["company_id", "snapshot_label"])


def downgrade() -> None:
    op.drop_table("rbac_baseline_snapshots")
    op.drop_table("role_change_requests")

    op.execute("ALTER TABLE user_role_assignments DROP CONSTRAINT IF EXISTS fk_ura_revoked_by")
    op.execute("ALTER TABLE user_role_assignments DROP CONSTRAINT IF EXISTS fk_ura_company_role")
    op.execute("ALTER TABLE user_role_assignments DROP CONSTRAINT IF EXISTS fk_ura_company_user")
    op.drop_index("ix_ura_role_id", table_name="user_role_assignments")
    op.drop_index("ix_ura_company_status", table_name="user_role_assignments")
    op.drop_constraint("chk_ura_status", "user_role_assignments", type_="check")
    for col in ("revoke_reason", "revoked_by", "revoked_at", "expires_at", "status", "role_id", "company_id"):
        op.drop_column("user_role_assignments", col)

    op.execute("DROP INDEX IF EXISTS uq_user_single_primary_branch")
    op.drop_table("user_branch_assignments")
    op.drop_table("company_admin_policies")

    op.execute("DROP TRIGGER IF EXISTS company_role_versions_immutable_trg ON company_role_versions")
    op.execute("DROP FUNCTION IF EXISTS company_role_versions_prevent_mutation()")
    op.drop_table("company_role_versions")
    op.drop_table("company_roles")

    op.drop_constraint("chk_companies_rbac_mode", "companies", type_="check")
    op.drop_column("companies", "rbac_writes_frozen")
    op.drop_column("companies", "rbac_mode")
    op.drop_column("companies", "admin_policy_version")

    op.drop_constraint("uq_users_company_id_id", "users", type_="unique")
    op.drop_column("users", "authz_version")
