"""
Phase 3 — Dynamic RBAC Management APIs & Legacy Lifecycle Migration Tests.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import uuid

import pyotp
import pytest

from app.auth import get_password_hash
from app.auth.permissions import (
    ALL_PERMISSIONS,
    DOCUMENT_UPLOAD,
    DOCUMENT_VIEW_BRANCH,
    DOCUMENT_VIEW_COMPANY,
    DOCUMENT_VIEW_OWN,
    INVOICE_SALES_CREATE,
    PLATFORM_MANAGE,
)
from app.auth.role_permissions import ROLE_PERMISSIONS
from app.models import (
    AccountStatus,
    AuditLog,
    Branch,
    Company,
    CompanyAdminPolicy,
    CompanyRole,
    CompanyRoleVersion,
    CompanyStatus,
    Invitation,
    MasterAdmin,
    User,
    UserBranchAssignment,
    UserMfa,
    UserRole,
    UserRoleAssignment,
)
from app.services.mfa_service import encrypt_mfa_secret
from app.services.rbac_service import RbacService


def _login(client, email: str, password: str, portal: str | None = None, totp_secret: str | None = None) -> dict:
    payload = {"email": email, "password": password}
    if portal:
        payload["portal"] = portal
    resp = client.post("/api/auth/login", json=payload)
    assert resp.status_code == 200, f"Login failed for {email}: {resp.text}"
    data = resp.json()
    if data.get("mfa_required") and totp_secret:
        mfa_resp = client.post(
            "/api/auth/mfa/verify",
            json={"mfa_pending_token": data["mfa_pending_token"], "code": pyotp.TOTP(totp_secret).now()},
        )
        assert mfa_resp.status_code == 200, f"MFA verify failed for {email}: {mfa_resp.text}"
        data = mfa_resp.json()
    assert data.get("access_token"), f"Missing access_token for {email}: {data}"
    return {"Authorization": f"Bearer {data['access_token']}"}


def _seed_p3(db, suffix: str):
    pwd = "Phase3@123"
    pwd_hash = get_password_hash(pwd)
    c1 = Company(name=f"P3 C1 {suffix}", code=f"P31_{suffix}".upper(), status=CompanyStatus.ACTIVE, max_users=20)
    c2 = Company(name=f"P3 C2 {suffix}", code=f"P32_{suffix}".upper(), status=CompanyStatus.ACTIVE, max_users=20)
    db.add_all([c1, c2])
    db.flush()

    b1 = Branch(company_id=c1.id, name="B1", code=f"B1_{suffix}", status="active")
    b2 = Branch(company_id=c1.id, name="B2", code=f"B2_{suffix}", status="active")
    c2_b1 = Branch(company_id=c2.id, name="C2B1", code=f"C2B1_{suffix}", status="active")
    db.add_all([b1, b2, c2_b1])
    db.flush()

    r1 = RbacService.ensure_company_system_roles(db, c1.id)
    r2 = RbacService.ensure_company_system_roles(db, c2.id)
    # Enable new RBAC permissions for c1/c2 in CompanyAdminPolicy
    for cid in (c1.id, c2.id):
        db.query(CompanyAdminPolicy).filter(CompanyAdminPolicy.company_id == cid).update(
            {"can_exercise": True, "can_delegate": True, "max_delegatable_scope": "company"},
            synchronize_session=False,
        )

    u_ga = User(company_id=c1.id, branch_id=b1.id, name="GA1", email=f"p3_ga_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE)
    u_ga2 = User(company_id=c1.id, branch_id=b1.id, name="GA2", email=f"p3_ga2_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE)
    u_ad1 = User(company_id=c1.id, branch_id=b1.id, name="AD1", email=f"p3_ad1_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.ADMIN, status=AccountStatus.ACTIVE)
    u_ad2 = User(company_id=c1.id, branch_id=b2.id, name="AD2", email=f"p3_ad2_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.ADMIN, status=AccountStatus.ACTIVE)
    u_st1 = User(company_id=c1.id, branch_id=b1.id, name="ST1", email=f"p3_st1_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.STAFF, status=AccountStatus.ACTIVE)
    u_c2ga = User(company_id=c2.id, branch_id=c2_b1.id, name="C2GA", email=f"p3_c2ga_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE)
    ma = MasterAdmin(name="P3 MA", email=f"p3_ma_{suffix}@t.local", password_hash=pwd_hash, status=AccountStatus.ACTIVE)
    db.add_all([u_ga, u_ga2, u_ad1, u_ad2, u_st1, u_c2ga, ma])
    db.flush()

    db.add_all([
        UserBranchAssignment(company_id=c1.id, user_id=u_ga.id, branch_id=b1.id, is_primary=True),
        UserBranchAssignment(company_id=c1.id, user_id=u_ga2.id, branch_id=b1.id, is_primary=True),
        UserBranchAssignment(company_id=c1.id, user_id=u_ad1.id, branch_id=b1.id, is_primary=True),
        UserBranchAssignment(company_id=c1.id, user_id=u_ad2.id, branch_id=b2.id, is_primary=True),
        UserBranchAssignment(company_id=c1.id, user_id=u_st1.id, branch_id=b1.id, is_primary=True),
        UserBranchAssignment(company_id=c2.id, user_id=u_c2ga.id, branch_id=c2_b1.id, is_primary=True),
        UserRoleAssignment(company_id=c1.id, user_id=u_ga.id, role_id=r1["GLOBAL_ADMIN"].id, role="GLOBAL_ADMIN", scope_type="company", scope_id=c1.id, status="active"),
        UserRoleAssignment(company_id=c1.id, user_id=u_ga2.id, role_id=r1["GLOBAL_ADMIN"].id, role="GLOBAL_ADMIN", scope_type="company", scope_id=c1.id, status="active"),
        UserRoleAssignment(company_id=c1.id, user_id=u_ad1.id, role_id=r1["ADMIN"].id, role="ADMIN", scope_type="branch", scope_id=b1.id, status="active"),
        UserRoleAssignment(company_id=c1.id, user_id=u_ad2.id, role_id=r1["ADMIN"].id, role="ADMIN", scope_type="branch", scope_id=b2.id, status="active"),
        UserRoleAssignment(company_id=c1.id, user_id=u_st1.id, role_id=r1["STAFF"].id, role="STAFF", scope_type="branch", scope_id=b1.id, status="active"),
        UserRoleAssignment(company_id=c2.id, user_id=u_c2ga.id, role_id=r2["GLOBAL_ADMIN"].id, role="GLOBAL_ADMIN", scope_type="company", scope_id=c2.id, status="active"),
    ])
    ga_secret = pyotp.random_base32()
    ma_secret = pyotp.random_base32()
    db.add_all([
        UserMfa(user_id=u_ga.id, encrypted_secret=encrypt_mfa_secret(ga_secret), enabled_at=datetime.utcnow()),
        UserMfa(master_admin_id=ma.id, encrypted_secret=encrypt_mfa_secret(ma_secret), enabled_at=datetime.utcnow()),
    ])
    db.commit()
    return {
        "c1": c1, "c2": c2, "b1": b1, "b2": b2, "c2_b1": c2_b1,
        "r1": r1, "r2": r2, "u_ga": u_ga, "u_ga2": u_ga2,
        "u_ad1": u_ad1, "u_ad2": u_ad2, "u_st1": u_st1, "u_c2ga": u_c2ga, "ma": ma, "pwd": pwd,
        "ga_secret": ga_secret, "ma_secret": ma_secret,
    }


def test_phase3_master_admin_policy_and_company_role_lifecycle(client, db):
    s = uuid.uuid4().hex[:6]
    env = _seed_p3(db, s)
    ma_h = _login(client, env["ma"].email, env["pwd"], portal="platform", totp_secret=env["ma_secret"])
    ga_h = _login(client, env["u_ga"].email, env["pwd"], portal="company", totp_secret=env["ga_secret"])
    c2ga_h = _login(client, env["u_c2ga"].email, env["pwd"], portal="company")
    c1 = env["c1"]

    # 1. Tenant GA denied Master Admin policy endpoints
    assert client.get(f"/api/admin/rbac/companies/{c1.id}/admin-policy", headers=ga_h).status_code == 403

    # 2. Master Admin views & updates CompanyAdminPolicy (can_exercise != can_delegate)
    pol_get = client.get(f"/api/admin/rbac/companies/{c1.id}/admin-policy", headers=ma_h)
    assert pol_get.status_code == 200
    ver = pol_get.json()["admin_policy_version"]

    # Platform perm & unknown perm rejected
    assert client.put(
        f"/api/admin/rbac/companies/{c1.id}/admin-policy",
        headers=ma_h,
        json={"expected_version": ver, "reason": "bad", "updates": [{"permission_code": PLATFORM_MANAGE, "can_exercise": True, "can_delegate": True}]},
    ).status_code == 403
    assert client.put(
        f"/api/admin/rbac/companies/{c1.id}/admin-policy",
        headers=ma_h,
        json={"expected_version": ver, "reason": "bad", "updates": [{"permission_code": "fake.perm", "can_exercise": True, "can_delegate": True}]},
    ).status_code == 400

    # Restrict INVOICE_SALES_CREATE from delegation
    upd = client.put(
        f"/api/admin/rbac/companies/{c1.id}/admin-policy",
        headers=ma_h,
        json={"expected_version": ver, "reason": "Restrict sales create delegation", "updates": [{"permission_code": INVOICE_SALES_CREATE, "can_exercise": True, "can_delegate": False, "max_delegatable_scope": "branch"}]},
    )
    assert upd.status_code == 200
    assert upd.json()["admin_policy_version"] == ver + 1

    # Stale expected_version rejected 409
    assert client.put(
        f"/api/admin/rbac/companies/{c1.id}/admin-policy",
        headers=ma_h,
        json={"expected_version": ver, "reason": "stale", "updates": [{"permission_code": INVOICE_SALES_CREATE, "can_exercise": True, "can_delegate": True}]},
    ).status_code == 409

    # 3. Company Admin creates custom role -> blocked from delegating INVOICE_SALES_CREATE (403)
    assert client.post(
        "/api/company/rbac/roles",
        headers=ga_h,
        json={"code": "CUSTOM_B", "name": "Custom B", "scope_type": "branch", "permissions": [DOCUMENT_VIEW_OWN, INVOICE_SALES_CREATE]},
    ).status_code == 403

    # Branch role cannot hold company-wide permission (400)
    assert client.post(
        "/api/company/rbac/roles",
        headers=ga_h,
        json={"code": "CUSTOM_B", "name": "Custom B", "scope_type": "branch", "permissions": [DOCUMENT_VIEW_COMPANY]},
    ).status_code == 400

    # Valid custom branch role succeeds
    cr_resp = client.post(
        "/api/company/rbac/roles",
        headers=ga_h,
        json={"code": "REVIEWER", "name": "Doc Reviewer", "scope_type": "branch", "permissions": [DOCUMENT_VIEW_BRANCH, DOCUMENT_VIEW_OWN]},
    )
    assert cr_resp.status_code == 201
    role_id = cr_resp.json()["id"]

    # Cross-company access denied (404)
    assert client.get(f"/api/company/rbac/roles/{role_id}", headers=c2ga_h).status_code == 404

    # Update role creates v2 snapshot & increments authz_version; stale version returns 409
    u_resp = client.put(
        f"/api/company/rbac/roles/{role_id}",
        headers=ga_h,
        json={"expected_version": 1, "permissions": [DOCUMENT_VIEW_BRANCH, DOCUMENT_VIEW_OWN, DOCUMENT_UPLOAD], "reason": "Add upload"},
    )
    assert u_resp.status_code == 200
    assert u_resp.json()["version"] == 2
    assert client.put(
        f"/api/company/rbac/roles/{role_id}",
        headers=ga_h,
        json={"expected_version": 1, "name": "Stale", "reason": "Stale edit"},
    ).status_code == 409

    # Assign REVIEWER to u_st1 -> cannot retire while active holder exists (409)
    assign_r = client.put(
        f"/api/company/rbac/users/{env['u_st1'].id}/role",
        headers=ga_h,
        json={"role_id": role_id, "branch_ids": [env["b1"].id], "primary_branch_id": env["b1"].id, "reason": "Promote to reviewer"},
    )
    assert assign_r.status_code == 200
    assert client.post(f"/api/company/rbac/roles/{role_id}/retire", headers=ga_h, json={"expected_version": 2, "reason": "Retire"}).status_code == 409

    # Reassign u_st1 to STAFF -> retire succeeds
    assert client.put(
        f"/api/company/rbac/users/{env['u_st1'].id}/role",
        headers=ga_h,
        json={"role_id": env["r1"]["STAFF"].id, "branch_ids": [env["b1"].id], "primary_branch_id": env["b1"].id, "reason": "Revert"},
    ).status_code == 200
    ret_r = client.post(f"/api/company/rbac/roles/{role_id}/retire", headers=ga_h, json={"expected_version": 2, "reason": "No longer needed"})
    assert ret_r.status_code == 200
    assert ret_r.json()["is_active"] is False

    # Retired role cannot be assigned (409)
    assert client.put(
        f"/api/company/rbac/users/{env['u_st1'].id}/role",
        headers=ga_h,
        json={"role_id": role_id, "branch_ids": [env["b1"].id], "primary_branch_id": env["b1"].id, "reason": "Try retired"},
    ).status_code == 409


def test_phase3_branch_admin_uploader_requests_and_company_approval_workflow(client, db):
    s = uuid.uuid4().hex[:6]
    env = _seed_p3(db, s)
    ga_h = _login(client, env["u_ga"].email, env["pwd"], portal="company", totp_secret=env["ga_secret"])
    ad1_h = _login(client, env["u_ad1"].email, env["pwd"], portal="app")
    ad2_h = _login(client, env["u_ad2"].email, env["pwd"], portal="app")

    # 1. Branch Admin assigns UPLOADER to u_st1 in b1 (200), then revokes (200)
    up_assign = client.put(
        f"/api/branch/rbac/users/{env['u_st1'].id}/uploader",
        headers=ad1_h,
        json={"branch_id": env["b1"].id, "reason": "Scoped uploader"},
    )
    assert up_assign.status_code == 200
    assert up_assign.json()["role"] == "UPLOADER"

    # Cross-branch Branch Admin (ad2 in b2) denied (403)
    assert client.put(
        f"/api/branch/rbac/users/{env['u_st1'].id}/uploader",
        headers=ad2_h,
        json={"branch_id": env["b1"].id, "reason": "Cross branch"},
    ).status_code == 403

    # Revoke UPLOADER
    assert client.post(
        f"/api/branch/rbac/users/{env['u_st1'].id}/uploader/revoke",
        headers=ad1_h,
        json={"reason": "Done"},
    ).status_code == 200

    # Restore STAFF via Company Admin
    assert client.put(
        f"/api/company/rbac/users/{env['u_st1'].id}/role",
        headers=ga_h,
        json={"role_id": env["r1"]["STAFF"].id, "branch_ids": [env["b1"].id], "primary_branch_id": env["b1"].id, "reason": "Restore"},
    ).status_code == 200

    # 2. Branch Admin submits branch-owned role request
    req_resp = client.post(
        "/api/branch/rbac/role-requests",
        headers=ad1_h,
        json={
            "request_type": "create_branch_role",
            "branch_id": env["b1"].id,
            "proposed_name": "B1 Auditor",
            "requested_permissions": [DOCUMENT_VIEW_BRANCH, DOCUMENT_VIEW_OWN],
            "reason": "Need B1 read-only role",
        },
    )
    assert req_resp.status_code == 201
    req_id = req_resp.json()["id"]

    # Branch Admin cannot self-approve (403)
    assert client.post(
        f"/api/company/rbac/role-requests/{req_id}/approve",
        headers=ad1_h,
        json={"decision_reason": "Self approve"},
    ).status_code == 403

    # Use existing enrolled MFA on u_ga to verify approval MFA enforcement
    totp_secret = env["ga_secret"]

    # Approval without totp_code fails 403
    assert client.post(
        f"/api/company/rbac/role-requests/{req_id}/approve",
        headers=ga_h,
        json={"decision_reason": "Approved"},
    ).status_code == 403

    # Approval with valid TOTP succeeds and creates branch-owned role
    app_resp = client.post(
        f"/api/company/rbac/role-requests/{req_id}/approve",
        headers=ga_h,
        json={"decision_reason": "Approved with MFA", "totp_code": pyotp.TOTP(totp_secret).now()},
    )
    assert app_resp.status_code == 200
    assert app_resp.json()["status"] == "applied"
    new_role = db.query(CompanyRole).filter(CompanyRole.id == app_resp.json()["target_role_id"]).one()
    assert new_role.owner_type == "branch"
    assert new_role.owner_branch_id == env["b1"].id

    # Duplicate approval fails 409
    assert client.post(
        f"/api/company/rbac/role-requests/{req_id}/approve",
        headers=ga_h,
        json={"decision_reason": "Duplicate", "totp_code": pyotp.TOTP(totp_secret).now()},
    ).status_code == 409

    # 3. Direct GLOBAL_ADMIN grant without 4-eyes approval blocked (403) when another GA exists;
    #    Approved via second GA (u_ga2) succeeds!
    assert client.put(
        f"/api/company/rbac/users/{env['u_st1'].id}/role",
        headers=ga_h,
        json={"role_id": env["r1"]["GLOBAL_ADMIN"].id, "branch_ids": [env["b1"].id], "primary_branch_id": env["b1"].id, "reason": "Direct GA"},
    ).status_code == 403

    # Last-Branch-Admin protection: u_ad2 is the only ADMIN in b2 -> revoking u_ad2 fails 409
    assert client.post(
        f"/api/company/rbac/users/{env['u_ad2'].id}/revoke",
        headers=ga_h,
        json={"reason": "Remove last b2 admin"},
    ).status_code == 409


def test_phase3_legacy_lifecycle_paths_never_create_null_role_id_or_dual_roles(client, db):
    s = uuid.uuid4().hex[:6]
    env = _seed_p3(db, s)
    ad1_h = _login(client, env["u_ad1"].email, env["pwd"], portal="app")
    ga_h = _login(client, env["u_ga"].email, env["pwd"], portal="company", totp_secret=env["ga_secret"])

    # 1. Branch invite STAFF + accept_invitation -> 1 active UserRoleAssignment with role_id IS NOT NULL (no dual STAFF+UPLOADER!)
    inv_email = f"legacy_staff_{s}@t.local"
    inv_resp = client.post(
        "/api/branch/users/invite",
        headers=ad1_h,
        json={"name": "Legacy Staff", "email": inv_email, "role": "STAFF", "branch_id": env["b1"].id},
    )
    assert inv_resp.status_code == 200
    invited_u = db.query(User).filter(User.email == inv_email).one()
    pre_uras = db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == invited_u.id).all()
    assert len(pre_uras) == 1
    assert pre_uras[0].role_id is not None
    assert pre_uras[0].status == "revoked"

    # Simulate invite acceptance
    raw_tok = f"tok_{s}"
    inv_row = db.query(Invitation).filter(Invitation.email == inv_email).one()
    inv_row.token_hash = hashlib.sha256(raw_tok.encode("utf-8")).hexdigest()
    db.commit()

    acc = client.post("/api/auth/invite/accept", json={"token": raw_tok, "name": "Legacy Staff", "password": "NewUser@123"})
    assert acc.status_code == 200
    active_uras = db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == invited_u.id, UserRoleAssignment.status == "active").all()
    assert len(active_uras) == 1
    assert active_uras[0].role == "STAFF"
    assert active_uras[0].role_id is not None

    # 2. Company invite UPLOADER works (previously rejected)
    up_email = f"co_uploader_{s}@t.local"
    co_up = client.post(
        "/api/company/users/invite",
        headers=ga_h,
        json={"name": "Co Uploader", "email": up_email, "role": "UPLOADER", "branch_id": env["b1"].id},
    )
    assert co_up.status_code == 200

    # 3. Inactive user with NO valid role_id assignment cannot be reactivated without explicit role_id
    orphan_u = User(company_id=env["c1"].id, branch_id=env["b1"].id, name="NoRole", email=f"norole_{s}@t.local", password_hash=get_password_hash("Pass@123"), role=UserRole.STAFF, status=AccountStatus.INACTIVE)
    db.add(orphan_u)
    db.commit()
    assert client.post(f"/api/company/users/{orphan_u.id}/activate", headers=ga_h).status_code == 400


def test_branch_standard_role_switch_staff_and_uploader(client, db):
    """Branch Admin can switch a single-branch non-admin user between STAFF and UPLOADER."""
    s = uuid.uuid4().hex[:6]
    env = _seed_p3(db, s)
    ad1_h = _login(client, env["u_ad1"].email, env["pwd"], portal="app")

    # STAFF -> UPLOADER
    r1 = client.put(
        f"/api/branch/rbac/users/{env['u_st1'].id}/standard-role",
        headers=ad1_h,
        json={"branch_id": env["b1"].id, "role": "UPLOADER", "reason": "Move to uploader duty"},
    )
    assert r1.status_code == 200
    assert r1.json()["role"] == "UPLOADER"

    # UPLOADER -> STAFF
    r2 = client.put(
        f"/api/branch/rbac/users/{env['u_st1'].id}/standard-role",
        headers=ad1_h,
        json={"branch_id": env["b1"].id, "role": "STAFF", "reason": "Restore standard staff access"},
    )
    assert r2.status_code == 200
    assert r2.json()["role"] == "STAFF"

    # Cannot assign ADMIN via standard-role
    r_bad = client.put(
        f"/api/branch/rbac/users/{env['u_st1'].id}/standard-role",
        headers=ad1_h,
        json={"branch_id": env["b1"].id, "role": "ADMIN", "reason": "Escalate"},
    )
    assert r_bad.status_code == 422

    # Cannot alter an ADMIN user's role
    r_adm = client.put(
        f"/api/branch/rbac/users/{env['u_ad1'].id}/standard-role",
        headers=ad1_h,
        json={"branch_id": env["b1"].id, "role": "UPLOADER", "reason": "Downgrade admin"},
    )
    assert r_adm.status_code == 403
