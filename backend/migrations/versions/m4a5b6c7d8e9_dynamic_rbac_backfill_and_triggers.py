"""Dynamic RBAC Phase 1 backfill, constraint validation, and deferred integrity triggers.

Revision ID: m4a5b6c7d8e9
Revises: l3f4a5b6c7d8
Create Date: 2026-12-09 15:10:00.000000
"""

import json
from alembic import op
import sqlalchemy as sa
from sqlalchemy.sql import text

from app.auth.permissions import ALL_PERMISSIONS
from app.auth.role_permissions import ROLE_PERMISSIONS


revision = "m4a5b6c7d8e9"
down_revision = "l3f4a5b6c7d8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()

    # ── 1. Hard-stop pre-backfill safety checks ───────────────────────────────
    known_roles = tuple(ROLE_PERMISSIONS.keys())
    unknown_cnt = conn.execute(
        text("SELECT COUNT(*) FROM user_role_assignments WHERE role NOT IN :known"),
        {"known": known_roles},
    ).scalar()
    if unknown_cnt:
        raise RuntimeError(f"Hard stop: {unknown_cnt} unknown role code(s) in user_role_assignments.")

    unsafe_multi = conn.execute(
        text("""
            SELECT COUNT(*) FROM (
                SELECT user_id
                FROM user_role_assignments
                GROUP BY user_id
                HAVING COUNT(DISTINCT role) > 1
                   AND ARRAY_AGG(DISTINCT role ORDER BY role) <> ARRAY['STAFF', 'UPLOADER']::varchar[]
            ) t
        """)
    ).scalar()
    if unsafe_multi:
        raise RuntimeError(f"Hard stop: {unsafe_multi} user(s) have ambiguous multi-role combinations.")

    cross_co = conn.execute(
        text("""
            SELECT COUNT(*)
            FROM user_role_assignments a
            JOIN users u ON u.id = a.user_id
            LEFT JOIN branches b ON b.id = a.scope_id AND a.scope_type = 'branch'
            WHERE (a.scope_type = 'company' AND a.scope_id <> u.company_id)
               OR (a.scope_type = 'branch' AND (b.id IS NULL OR b.company_id <> u.company_id))
        """)
    ).scalar()
    if cross_co:
        raise RuntimeError(f"Hard stop: {cross_co} cross-company or orphaned assignment(s) detected.")

    # ── 2. Seed system roles, v1 snapshots, and company_admin_policies ────────
    company_rows = conn.execute(text("SELECT id FROM companies ORDER BY id")).fetchall()
    sys_specs = [
        ("GLOBAL_ADMIN", "Company Administrator", "company", "system", False),
        ("ADMIN", "Branch Administrator", "branch", "system", False),
        ("STAFF", "Branch Staff", "branch", "system", True),
        ("UPLOADER", "Document Uploader", "branch", "system", True),
    ]
    sorted_all_perms = sorted(ALL_PERMISSIONS)
    ga_perms = ROLE_PERMISSIONS["GLOBAL_ADMIN"]

    for (cid,) in company_rows:
        for code, name, scope_type, owner_type, req_single in sys_specs:
            role_id = conn.execute(
                text("""
                    INSERT INTO company_roles
                        (company_id, code, name, description, scope_type, owner_type, owner_branch_id, requires_single_branch, is_active, version)
                    VALUES
                        (:cid, :code, :name, :desc, :scope_type, :owner_type, NULL, :req_single, TRUE, 1)
                    ON CONFLICT (company_id, code) DO UPDATE SET name = EXCLUDED.name
                    RETURNING id
                """),
                {
                    "cid": cid,
                    "code": code,
                    "name": name,
                    "desc": f"System {name} role",
                    "scope_type": scope_type,
                    "owner_type": owner_type,
                    "req_single": req_single,
                },
            ).scalar()

            perms_json = json.dumps(sorted(ROLE_PERMISSIONS[code]))
            conn.execute(
                text("""
                    INSERT INTO company_role_versions
                        (company_id, role_id, version, permissions_json, change_reason)
                    VALUES
                        (:cid, :rid, 1, CAST(:perms AS jsonb), 'Phase 1 baseline seed')
                    ON CONFLICT (role_id, version) DO NOTHING
                """),
                {"cid": cid, "rid": role_id, "perms": perms_json},
            )

        for perm in sorted_all_perms:
            in_ga = perm in ga_perms
            max_scope = "company" if in_ga else "branch"
            conn.execute(
                text("""
                    INSERT INTO company_admin_policies
                        (company_id, permission_code, can_exercise, can_delegate, max_delegatable_scope)
                    VALUES
                        (:cid, :perm, :ex, :dg, :ms)
                    ON CONFLICT (company_id, permission_code) DO NOTHING
                """),
                {"cid": cid, "perm": perm, "ex": in_ga, "dg": in_ga, "ms": max_scope},
            )

    # ── 3. Backfill user_branch_assignments ───────────────────────────────────
    conn.execute(
        text("""
            INSERT INTO user_branch_assignments (company_id, user_id, branch_id, is_primary)
            SELECT company_id, id, branch_id, TRUE
            FROM users
            ON CONFLICT (user_id, branch_id) DO NOTHING
        """)
    )
    conn.execute(
        text("""
            INSERT INTO user_branch_assignments (company_id, user_id, branch_id, is_primary)
            SELECT u.company_id, a.user_id, a.scope_id, FALSE
            FROM user_role_assignments a
            JOIN users u ON u.id = a.user_id
            WHERE a.scope_type = 'branch'
            ON CONFLICT (user_id, branch_id) DO NOTHING
        """)
    )

    # ── 4. Insert missing user_role_assignments from users.role ───────────────
    conn.execute(
        text("""
            INSERT INTO user_role_assignments (user_id, role, scope_type, scope_id, status)
            SELECT
                u.id,
                u.role::text,
                CASE WHEN u.role::text = 'GLOBAL_ADMIN' THEN 'company' ELSE 'branch' END,
                CASE WHEN u.role::text = 'GLOBAL_ADMIN' THEN u.company_id ELSE u.branch_id END,
                CASE WHEN u.status::text = 'active' THEN 'active' ELSE 'revoked' END
            FROM users u
            LEFT JOIN user_role_assignments a ON a.user_id = u.id
            WHERE a.id IS NULL
        """)
    )

    # ── 5. Populate company_id & role_id and reconcile STAFF+UPLOADER & inactive
    conn.execute(
        text("""
            UPDATE user_role_assignments a
            SET company_id = u.company_id,
                role_id = cr.id
            FROM users u
            JOIN company_roles cr ON cr.company_id = u.company_id
            WHERE a.user_id = u.id
              AND cr.code = a.role
        """)
    )

    # Reconcile legacy STAFF + UPLOADER pairs: revoke redundant UPLOADER row when user.role == 'STAFF'
    conn.execute(
        text("""
            UPDATE user_role_assignments a
            SET status = 'revoked',
                revoked_at = COALESCE(a.revoked_at, NOW()),
                revoke_reason = COALESCE(a.revoke_reason, 'staff_uploader_pair_reconciled')
            FROM users u
            WHERE a.user_id = u.id
              AND u.role::text = 'STAFF'
              AND a.role = 'UPLOADER'
              AND EXISTS (
                  SELECT 1 FROM user_role_assignments a2
                  WHERE a2.user_id = a.user_id AND a2.role = 'STAFF'
              )
        """)
    )

    # Inactive users receive revoked historical assignments, never active
    conn.execute(
        text("""
            UPDATE user_role_assignments a
            SET status = 'revoked',
                revoked_at = COALESCE(a.revoked_at, NOW()),
                revoke_reason = COALESCE(a.revoke_reason, 'user_inactive_at_backfill')
            FROM users u
            WHERE a.user_id = u.id
              AND u.status::text <> 'active'
        """)
    )

    # ── 6. Capture pre-cutover baseline snapshots per company ─────────────────
    for (cid,) in company_rows:
        snapshot = {
            "company_id": cid,
            "roles": [
                dict(r._mapping)
                for r in conn.execute(
                    text("SELECT id, code, name, scope_type, owner_type, owner_branch_id, requires_single_branch, is_active, version FROM company_roles WHERE company_id = :cid ORDER BY id"),
                    {"cid": cid},
                ).fetchall()
            ],
            "policies": [
                dict(r._mapping)
                for r in conn.execute(
                    text("SELECT permission_code, can_exercise, can_delegate, max_delegatable_scope FROM company_admin_policies WHERE company_id = :cid ORDER BY permission_code"),
                    {"cid": cid},
                ).fetchall()
            ],
            "user_roles": [
                dict(r._mapping)
                for r in conn.execute(
                    text("SELECT id, user_id, role_id, role, status, expires_at::text, revoke_reason FROM user_role_assignments WHERE company_id = :cid ORDER BY id"),
                    {"cid": cid},
                ).fetchall()
            ],
            "user_branches": [
                dict(r._mapping)
                for r in conn.execute(
                    text("SELECT user_id, branch_id, is_primary FROM user_branch_assignments WHERE company_id = :cid ORDER BY user_id, branch_id"),
                    {"cid": cid},
                ).fetchall()
            ],
        }
        conn.execute(
            text("""
                INSERT INTO rbac_baseline_snapshots (company_id, snapshot_label, snapshot_json, created_by)
                VALUES (:cid, 'phase1_pre_cutover_baseline', CAST(:snap AS jsonb), 'phase1_migration')
            """),
            {"cid": cid, "snap": json.dumps(snapshot)},
        )

    # ── 7. Validate composite FKs & create partial unique index ───────────────
    op.execute("ALTER TABLE user_role_assignments VALIDATE CONSTRAINT fk_ura_company_user")
    op.execute("ALTER TABLE user_role_assignments VALIDATE CONSTRAINT fk_ura_company_role")
    op.execute("ALTER TABLE user_role_assignments VALIDATE CONSTRAINT fk_ura_revoked_by")

    op.execute(
        "CREATE UNIQUE INDEX uq_user_single_active_role ON user_role_assignments (user_id) WHERE status = 'active' AND role_id IS NOT NULL"
    )
    op.execute("ALTER TABLE user_role_assignments DROP CONSTRAINT IF EXISTS uq_user_role_scope")

    # ── 8. Deferred PostgreSQL constraint trigger for branch/role integrity ────
    op.execute("""
        CREATE OR REPLACE FUNCTION enforce_branch_role_integrity()
        RETURNS trigger AS $$
        DECLARE
            target_uid INTEGER;
            u_status TEXT;
            u_branch_id INTEGER;
            active_role_id INTEGER;
            req_single BOOLEAN;
            r_owner_type TEXT;
            r_owner_branch_id INTEGER;
            branch_cnt INTEGER;
            primary_cnt INTEGER;
            primary_bid INTEGER;
            has_owner_branch BOOLEAN;
        BEGIN
            target_uid := COALESCE(NEW.user_id, OLD.user_id);
            IF target_uid IS NULL THEN
                RETURN NULL;
            END IF;

            SELECT status::text, branch_id
            INTO u_status, u_branch_id
            FROM users
            WHERE id = target_uid;

            -- User row deleted (cascade): nothing left to validate
            IF NOT FOUND THEN
                RETURN NULL;
            END IF;

            -- Find active Phase-1 role assignment (role_id IS NOT NULL)
            SELECT ura.role_id, cr.requires_single_branch, cr.owner_type, cr.owner_branch_id
            INTO active_role_id, req_single, r_owner_type, r_owner_branch_id
            FROM user_role_assignments ura
            JOIN company_roles cr ON cr.id = ura.role_id
            WHERE ura.user_id = target_uid
              AND ura.status = 'active'
              AND ura.role_id IS NOT NULL
            LIMIT 1;

            -- If no Phase-1 active role yet (e.g. legacy pre-Phase-2 test rows or inactive user), skip
            IF active_role_id IS NULL THEN
                RETURN NULL;
            END IF;

            SELECT
                COUNT(*),
                COUNT(*) FILTER (WHERE is_primary = TRUE),
                MAX(branch_id) FILTER (WHERE is_primary = TRUE)
            INTO branch_cnt, primary_cnt, primary_bid
            FROM user_branch_assignments
            WHERE user_id = target_uid;

            IF branch_cnt > 0 THEN
                IF primary_cnt <> 1 THEN
                    RAISE EXCEPTION 'Integrity violation: user % must have exactly one primary branch membership (found %)', target_uid, primary_cnt;
                END IF;
                IF primary_bid <> u_branch_id THEN
                    RAISE EXCEPTION 'Integrity violation: primary branch (%) does not match users.branch_id (%) for user %', primary_bid, u_branch_id, target_uid;
                END IF;
            END IF;

            IF req_single THEN
                IF branch_cnt <> 1 THEN
                    RAISE EXCEPTION 'Integrity violation: single-branch role for user % requires exactly 1 branch membership (found %)', target_uid, branch_cnt;
                END IF;
                IF primary_bid <> u_branch_id THEN
                    RAISE EXCEPTION 'Integrity violation: single-branch role primary branch mismatch for user %', target_uid;
                END IF;
            END IF;

            IF r_owner_type = 'branch' AND r_owner_branch_id IS NOT NULL THEN
                SELECT EXISTS (
                    SELECT 1 FROM user_branch_assignments
                    WHERE user_id = target_uid AND branch_id = r_owner_branch_id
                ) INTO has_owner_branch;
                IF NOT has_owner_branch THEN
                    RAISE EXCEPTION 'Integrity violation: user % holds branch-owned role for branch % without membership', target_uid, r_owner_branch_id;
                END IF;
            END IF;

            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION enforce_users_branch_id_integrity()
        RETURNS trigger AS $$
        DECLARE
            active_role_id INTEGER;
            req_single BOOLEAN;
            branch_cnt INTEGER;
            primary_bid INTEGER;
        BEGIN
            IF NEW.branch_id IS NOT DISTINCT FROM OLD.branch_id THEN
                RETURN NULL;
            END IF;

            SELECT ura.role_id, cr.requires_single_branch
            INTO active_role_id, req_single
            FROM user_role_assignments ura
            JOIN company_roles cr ON cr.id = ura.role_id
            WHERE ura.user_id = NEW.id
              AND ura.status = 'active'
              AND ura.role_id IS NOT NULL
            LIMIT 1;

            IF active_role_id IS NULL THEN
                RETURN NULL;
            END IF;

            SELECT COUNT(*), MAX(branch_id) FILTER (WHERE is_primary = TRUE)
            INTO branch_cnt, primary_bid
            FROM user_branch_assignments
            WHERE user_id = NEW.id;

            IF branch_cnt > 0 AND primary_bid IS DISTINCT FROM NEW.branch_id THEN
                RAISE EXCEPTION 'Integrity violation: users.branch_id (%) must match primary branch (%) for user %', NEW.branch_id, primary_bid, NEW.id;
            END IF;
            IF req_single AND branch_cnt <> 1 THEN
                RAISE EXCEPTION 'Integrity violation: single-branch role for user % requires exactly 1 branch membership', NEW.id;
            END IF;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
    """)

    op.execute("""
        CREATE CONSTRAINT TRIGGER trg_enforce_branch_role_integrity_ura
        AFTER INSERT OR UPDATE OR DELETE ON user_role_assignments
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION enforce_branch_role_integrity();
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER trg_enforce_branch_role_integrity_uba
        AFTER INSERT OR UPDATE OR DELETE ON user_branch_assignments
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION enforce_branch_role_integrity();
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER trg_enforce_branch_role_integrity_users
        AFTER UPDATE OF branch_id ON users
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION enforce_users_branch_id_integrity();
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_enforce_branch_role_integrity_users ON users")
    op.execute("DROP TRIGGER IF EXISTS trg_enforce_branch_role_integrity_uba ON user_branch_assignments")
    op.execute("DROP TRIGGER IF EXISTS trg_enforce_branch_role_integrity_ura ON user_role_assignments")
    op.execute("DROP FUNCTION IF EXISTS enforce_users_branch_id_integrity()")
    op.execute("DROP FUNCTION IF EXISTS enforce_branch_role_integrity()")
    op.execute("DROP INDEX IF EXISTS uq_user_single_active_role")
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uq_user_role_scope') THEN
                ALTER TABLE user_role_assignments ADD CONSTRAINT uq_user_role_scope UNIQUE (user_id, role, scope_type, scope_id);
            END IF;
        END $$;
    """)

    conn = op.get_bind()
    conn.execute(text("DELETE FROM rbac_baseline_snapshots WHERE snapshot_label = 'phase1_pre_cutover_baseline'"))
    conn.execute(text("DELETE FROM user_role_assignments WHERE revoke_reason IN ('staff_uploader_pair_reconciled', 'user_inactive_at_backfill') AND created_at IS NOT NULL"))
    conn.execute(text("UPDATE user_role_assignments SET company_id = NULL, role_id = NULL, status = 'active', revoked_at = NULL, revoke_reason = NULL"))
    conn.execute(text("DELETE FROM user_branch_assignments"))
    conn.execute(text("DELETE FROM company_admin_policies"))
    conn.execute(text("SET LOCAL dms.allow_rbac_snapshot_cleanup = '1'"))
    conn.execute(text("DELETE FROM company_role_versions"))
    conn.execute(text("DELETE FROM company_roles"))
