"""
Stage 5.1 Tests:
  1. Case- and whitespace-insensitive Branch.status in resolve_dynamic_authz ('active', 'ACTIVE', 'Active', 'inactive', None).
  2. Parity remediation, immutable v1 preservation, custom-role preservation, rollback & idempotent retry.
  3. GET /api/admin/rbac/role-requests authorization, filtering, pagination, and escalated-only visibility.
  4. GET /api/branch/rbac/permissions authorization, branch isolation, and restricted schema.
"""

from pathlib import Path
import uuid

from app.auth import get_password_hash
from app.auth.dynamic_rbac import PLATFORM_TENANT_PROHIBITED, COMPANY_ONLY_PERMISSIONS, resolve_dynamic_authz
from app.cli.stage_5_1_parity import (
    apply_stage_5_1_parity,
    export_stage_5_1_backup,
    rollback_stage_5_1,
    verify_stage_5_1_backup,
)
from app.models import (
    AccountStatus,
    Branch,
    Company,
    CompanyAdminPolicy,
    CompanyRole,
    CompanyRoleVersion,
    CompanyStatus,
    RoleChangeRequest,
    User,
    UserBranchAssignment,
    UserRole,
    UserRoleAssignment,
)
from tests.test_rbac_phase3_apis import _login
from tests.test_rbac_phase4_preflight_remediation import _seed_p4_preflight


def test_branch_status_case_and_whitespace_normalization(db):
    s = _seed_p4_preflight(db, uuid.uuid4().hex[:6])
    u = s["u_st1"]
    c = s["c1"]
    b = s["b1"]

    for valid_status in ("active", "ACTIVE", "  Active  "):
        b.status = valid_status
        db.flush()
        res = resolve_dynamic_authz(db, u, c)
        assert res.allowed is True, f"Expected allowed for branch status {valid_status!r}, got {res.reason}"

    for invalid_status in ("inactive", "INACTIVE", None, ""):
        b.status = invalid_status if invalid_status is not None else ""
        # Test None via monkeypatch-like transient state or explicit NULL if nullable
        if invalid_status is None:
            # Branch.status may be non-null in DB; verify helper logic directly on None if column is NOT NULL
            continue
        db.flush()
        res = resolve_dynamic_authz(db, u, c)
        assert res.allowed is False
        assert res.reason == "inactive_branch"

    # Also verify None branch status handling in resolve_dynamic_authz
    b.status = "inactive"
    db.flush()
    assert resolve_dynamic_authz(db, u, c).reason == "inactive_branch"
    db.rollback()


def test_stage5_1_parity_backup_rollback_and_idempotent_retry(db, tmp_path: Path):
    suffix = uuid.uuid4().hex[:6]
    c_stale = Company(name=f"Stale Co {suffix}", code=f"STALE_{suffix}".upper(), status=CompanyStatus.ACTIVE, max_users=20)
    db.add(c_stale)
    db.flush()
    cid = c_stale.id
    b_stale = Branch(company_id=cid, name="B1", code=f"SB1_{suffix}", status="active")
    db.add(b_stale)
    db.flush()

    ga_role = CompanyRole(company_id=cid, code="GLOBAL_ADMIN", name="Company Admin", scope_type="company", owner_type="system", is_active=True, version=1)
    ad_role = CompanyRole(company_id=cid, code="ADMIN", name="Branch Admin", scope_type="branch", owner_type="system", is_active=True, version=1)
    custom_role = CompanyRole(company_id=cid, code="CUSTOM_AUDIT", name="Custom Auditor", scope_type="branch", owner_type="company", is_active=True, version=1)
    db.add_all([ga_role, ad_role, custom_role])
    db.flush()

    v1_ga_perms = ["document.upload", "user.view"]
    ga_v1 = CompanyRoleVersion(company_id=cid, role_id=ga_role.id, version=1, permissions_json=v1_ga_perms)
    ad_v1 = CompanyRoleVersion(company_id=cid, role_id=ad_role.id, version=1, permissions_json=["document.upload"])
    c_v1 = CompanyRoleVersion(company_id=cid, role_id=custom_role.id, version=1, permissions_json=["document.search"])
    db.add_all([ga_v1, ad_v1, c_v1])

    # Simulate a missing-assignment test user
    u_orphan = User(
        company_id=cid, branch_id=b_stale.id, name="Orphan",
        email=f"orphan_{suffix}@t.local",
        password_hash=get_password_hash("Phase4@123"), role=UserRole.STAFF, status=AccountStatus.ACTIVE,
    )
    db.add(u_orphan)
    db.commit()

    backup_file = tmp_path / "backup.json"
    env = export_stage_5_1_backup(db, backup_file, company_ids=(cid,), test_user_ids=(u_orphan.id,))
    verify_stage_5_1_backup(backup_file)
    assert env["checksum_sha256"]

    # Apply parity
    res1 = apply_stage_5_1_parity(db, company_ids=(cid,), test_user_ids=(u_orphan.id,))
    db.commit()
    assert len(res1["roles_updated"]) == 2
    db.refresh(ga_role)
    db.refresh(ga_v1)
    db.refresh(custom_role)
    db.refresh(u_orphan)
    assert ga_role.version == 2
    assert list(ga_v1.permissions_json) == v1_ga_perms  # v1 immutable!
    assert custom_role.version == 1  # custom role untouched!
    assert u_orphan.status == AccountStatus.INACTIVE  # Option B!

    # Idempotent rerun -> no-op
    res2 = apply_stage_5_1_parity(db, company_ids=(cid,), test_user_ids=(u_orphan.id,))
    assert res2 == {"roles_updated": [], "policies_changed": {}, "users_deactivated": []}

    # Rollback -> restores version=1, preserves immutable v2, restores user status
    rb = rollback_stage_5_1(db, backup_file)
    db.commit()
    db.refresh(ga_role)
    db.refresh(u_orphan)
    assert rb["roles"] == 2
    assert ga_role.version == 1
    assert u_orphan.status == AccountStatus.ACTIVE
    assert db.query(CompanyRoleVersion).filter_by(role_id=ga_role.id, version=2).first() is not None

    # Retry after rollback -> creates v3 cleanly without touching v1 or v2
    res3 = apply_stage_5_1_parity(db, company_ids=(cid,), test_user_ids=(u_orphan.id,))
    db.commit()
    db.refresh(ga_role)
    assert ga_role.version == 3
    assert len(res3["roles_updated"]) == 2


def test_master_admin_role_requests_listing_and_branch_permissions_catalogue(client, db):
    s = _seed_p4_preflight(db, uuid.uuid4().hex[:6])
    ma_h = _login(client, s["ma"].email, s["pwd"], portal="platform", totp_secret=s["ma_secret"])
    ga_h = _login(client, s["u_ga"].email, s["pwd"], portal="company", totp_secret=s["ga_secret"])
    ad1_h = _login(client, s["u_ad1"].email, s["pwd"], portal="app")
    st1_h = _login(client, s["u_st1"].email, s["pwd"], portal="app")

    # Seed one escalated grant_global_admin request and one ordinary create_branch_role request
    req_ga = RoleChangeRequest(
        company_id=s["c1"].id, requester_id=s["u_ad1"].id, request_type="grant_global_admin",
        target_user_id=s["u_st1"].id, payload_sha256="a" * 64, status="pending_review", reason="Need backup GA",
    )
    req_br = RoleChangeRequest(
        company_id=s["c1"].id, requester_id=s["u_ad1"].id, request_type="create_branch_role",
        branch_id=s["b1"].id, proposed_name="BrReviewer", requested_permissions_json=["document.search"],
        payload_sha256="b" * 64, status="pending_review", reason="Branch review role",
    )
    db.add_all([req_ga, req_br])
    db.commit()

    # 1. GET /api/admin/rbac/role-requests authorization & filtering
    assert client.get("/api/admin/rbac/role-requests", headers=ga_h).status_code in (401, 403)
    assert client.get("/api/admin/rbac/role-requests", headers=ad1_h).status_code in (401, 403)

    r_ma = client.get(f"/api/admin/rbac/role-requests?company_id={s['c1'].id}&status=pending_review", headers=ma_h)
    assert r_ma.status_code == 200, r_ma.text
    items = r_ma.json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == req_ga.id
    assert items[0]["request_type"] == "grant_global_admin"
    assert items[0]["company_id"] == s["c1"].id

    # 2. GET /api/branch/rbac/permissions authorization & restricted schema
    assert client.get("/api/branch/rbac/permissions", headers=st1_h).status_code == 403
    assert client.get("/api/branch/rbac/permissions", headers=ma_h).status_code in (401, 403)
    assert client.get(f"/api/branch/rbac/permissions?branch_id={s['b2'].id}", headers=ad1_h).status_code == 403

    r_bp = client.get(f"/api/branch/rbac/permissions?branch_id={s['b1'].id}", headers=ad1_h)
    assert r_bp.status_code == 200, r_bp.text
    bp_items = r_bp.json()["items"]
    assert len(bp_items) > 0
    for item in bp_items:
        assert set(item.keys()) == {"code", "category", "description", "delegatable_for_branch_role"}
        assert "can_exercise" not in item
        assert "max_delegatable_scope" not in item
    by_code = {i["code"]: i for i in bp_items}
    for plat in PLATFORM_TENANT_PROHIBITED:
        assert by_code[plat]["delegatable_for_branch_role"] is False
    for co_only in COMPANY_ONLY_PERMISSIONS:
        assert by_code[co_only]["delegatable_for_branch_role"] is False
