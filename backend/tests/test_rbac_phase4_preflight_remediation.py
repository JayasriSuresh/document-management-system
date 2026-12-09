"""
Phase 4 Preflight Remediation Tests:
  1. Legacy role fallback removal in activate_branch_user (no stale users.role inference).
  2. Enriched code-owned permission metadata on GET /api/admin/rbac/permissions.
  3. Company-scoped permission catalogue & delegation policy on GET /api/company/rbac/permissions.
  4. Company & Branch Dynamic RBAC user listings with strict isolation and explicit missing state.
"""

from datetime import datetime
import uuid

from app.auth import get_password_hash
from app.auth.dynamic_rbac import PLATFORM_TENANT_PROHIBITED
from app.auth.permissions import ALL_PERMISSIONS, PERMISSION_METADATA
from app.models import (
    AccountStatus,
    Branch,
    Company,
    CompanyAdminPolicy,
    CompanyStatus,
    MasterAdmin,
    User,
    UserBranchAssignment,
    UserMfa,
    UserRole,
    UserRoleAssignment,
)
from app.services.mfa_service import encrypt_mfa_secret
from app.services.rbac_service import RbacService
from tests.test_rbac_phase3_apis import _login


def _seed_p4_preflight(db, suffix: str):
    pwd = "Phase4@123"
    pwd_hash = get_password_hash(pwd)
    c1 = Company(name=f"P4 C1 {suffix}", code=f"P41_{suffix}".upper(), status=CompanyStatus.ACTIVE, max_users=20)
    c2 = Company(name=f"P4 C2 {suffix}", code=f"P42_{suffix}".upper(), status=CompanyStatus.ACTIVE, max_users=20)
    db.add_all([c1, c2])
    db.flush()

    b1 = Branch(company_id=c1.id, name="B1", code=f"P4B1_{suffix}", status="active")
    b2 = Branch(company_id=c1.id, name="B2", code=f"P4B2_{suffix}", status="active")
    c2_b1 = Branch(company_id=c2.id, name="C2B1", code=f"P4C2B1_{suffix}", status="active")
    db.add_all([b1, b2, c2_b1])
    db.flush()

    r1 = RbacService.ensure_company_system_roles(db, c1.id)
    r2 = RbacService.ensure_company_system_roles(db, c2.id)

    u_ga = User(company_id=c1.id, branch_id=b1.id, name="GA", email=f"p4_ga_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE)
    u_ad1 = User(company_id=c1.id, branch_id=b1.id, name="AD1", email=f"p4_ad1_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.ADMIN, status=AccountStatus.ACTIVE)
    u_st1 = User(company_id=c1.id, branch_id=b1.id, name="ST1", email=f"p4_st1_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.STAFF, status=AccountStatus.ACTIVE)
    u_multi = User(company_id=c1.id, branch_id=b1.id, name="MULTI", email=f"p4_multi_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.ADMIN, status=AccountStatus.ACTIVE)
    u_b2 = User(company_id=c1.id, branch_id=b2.id, name="B2USER", email=f"p4_b2_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.STAFF, status=AccountStatus.ACTIVE)
    u_c2 = User(company_id=c2.id, branch_id=c2_b1.id, name="C2USER", email=f"p4_c2_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.STAFF, status=AccountStatus.ACTIVE)
    ma = MasterAdmin(name="P4 MA", email=f"p4_ma_{suffix}@t.local", password_hash=pwd_hash, status=AccountStatus.ACTIVE)
    db.add_all([u_ga, u_ad1, u_st1, u_multi, u_b2, u_c2, ma])
    db.flush()

    db.add_all([
        UserBranchAssignment(company_id=c1.id, user_id=u_ga.id, branch_id=b1.id, is_primary=True),
        UserBranchAssignment(company_id=c1.id, user_id=u_ad1.id, branch_id=b1.id, is_primary=True),
        UserBranchAssignment(company_id=c1.id, user_id=u_st1.id, branch_id=b1.id, is_primary=True),
        UserBranchAssignment(company_id=c1.id, user_id=u_multi.id, branch_id=b1.id, is_primary=True),
        UserBranchAssignment(company_id=c1.id, user_id=u_multi.id, branch_id=b2.id, is_primary=False),
        UserBranchAssignment(company_id=c1.id, user_id=u_b2.id, branch_id=b2.id, is_primary=True),
        UserBranchAssignment(company_id=c2.id, user_id=u_c2.id, branch_id=c2_b1.id, is_primary=True),
        UserRoleAssignment(company_id=c1.id, user_id=u_ga.id, role_id=r1["GLOBAL_ADMIN"].id, role="GLOBAL_ADMIN", scope_type="company", scope_id=c1.id, status="active"),
        UserRoleAssignment(company_id=c1.id, user_id=u_ad1.id, role_id=r1["ADMIN"].id, role="ADMIN", scope_type="branch", scope_id=b1.id, status="active"),
        UserRoleAssignment(company_id=c1.id, user_id=u_st1.id, role_id=r1["STAFF"].id, role="STAFF", scope_type="branch", scope_id=b1.id, status="active"),
        UserRoleAssignment(company_id=c1.id, user_id=u_multi.id, role_id=r1["ADMIN"].id, role="ADMIN", scope_type="branch", scope_id=b1.id, status="active"),
        UserRoleAssignment(company_id=c1.id, user_id=u_b2.id, role_id=r1["STAFF"].id, role="STAFF", scope_type="branch", scope_id=b2.id, status="active"),
        UserRoleAssignment(company_id=c2.id, user_id=u_c2.id, role_id=r2["STAFF"].id, role="STAFF", scope_type="branch", scope_id=c2_b1.id, status="active"),
    ])

    ma_secret = "JBSWY3DPEHPK3PXP"
    ga_secret = "JBSWY3DPEHPK3PXQ"
    db.add_all([
        UserMfa(master_admin_id=ma.id, encrypted_secret=encrypt_mfa_secret(ma_secret), enabled_at=datetime.utcnow()),
        UserMfa(user_id=u_ga.id, encrypted_secret=encrypt_mfa_secret(ga_secret), enabled_at=datetime.utcnow()),
    ])
    db.commit()
    return {
        "pwd": pwd, "c1": c1, "c2": c2, "b1": b1, "b2": b2, "r1": r1, "r2": r2,
        "ma": ma, "ma_secret": ma_secret, "u_ga": u_ga, "ga_secret": ga_secret,
        "u_ad1": u_ad1, "u_st1": u_st1, "u_multi": u_multi, "u_b2": u_b2, "u_c2": u_c2,
    }


def test_branch_activation_rejects_stale_users_role_fallback_and_validates_explicit_role(client, db):
    s = _seed_p4_preflight(db, uuid.uuid4().hex[:6])
    ad1_h = _login(client, s["u_ad1"].email, s["pwd"], portal="app")

    # 1. Stale users.role = STAFF with NO Dynamic RBAC assignment -> must fail 400
    u_stale_staff = User(
        company_id=s["c1"].id, branch_id=s["b1"].id, name="StaleStaff",
        email=f"stale_st_{uuid.uuid4().hex[:6]}@t.local",
        password_hash=get_password_hash(s["pwd"]),
        role=UserRole.STAFF, status=AccountStatus.INACTIVE,
    )
    # 2. Stale users.role = UPLOADER with only legacy role_id=NULL row -> must fail 400
    u_stale_up = User(
        company_id=s["c1"].id, branch_id=s["b1"].id, name="StaleUp",
        email=f"stale_up_{uuid.uuid4().hex[:6]}@t.local",
        password_hash=get_password_hash(s["pwd"]),
        role=UserRole.UPLOADER, status=AccountStatus.INACTIVE,
    )
    db.add_all([u_stale_staff, u_stale_up])
    db.flush()
    db.add_all([
        UserBranchAssignment(company_id=s["c1"].id, user_id=u_stale_staff.id, branch_id=s["b1"].id, is_primary=True),
        UserBranchAssignment(company_id=s["c1"].id, user_id=u_stale_up.id, branch_id=s["b1"].id, is_primary=True),
        UserRoleAssignment(company_id=s["c1"].id, user_id=u_stale_up.id, role_id=None, role="UPLOADER", scope_type="branch", scope_id=s["b1"].id, status="revoked"),
    ])
    db.commit()

    r_st = client.post(f"/api/branch/users/{u_stale_staff.id}/activate", headers=ad1_h)
    assert r_st.status_code == 400
    db.refresh(u_stale_staff)
    assert u_stale_staff.status == AccountStatus.INACTIVE

    r_up = client.post(f"/api/branch/users/{u_stale_up.id}/activate", headers=ad1_h)
    assert r_up.status_code == 400
    db.refresh(u_stale_up)
    assert u_stale_up.status == AccountStatus.INACTIVE

    # 3. Branch Admin passing explicit ADMIN or GLOBAL_ADMIN role_id -> 403
    r_esc_admin = client.post(
        f"/api/branch/users/{u_stale_staff.id}/activate?role_id={s['r1']['ADMIN'].id}",
        headers=ad1_h,
    )
    assert r_esc_admin.status_code == 403
    r_esc_ga = client.post(
        f"/api/branch/users/{u_stale_staff.id}/activate?role_id={s['r1']['GLOBAL_ADMIN'].id}",
        headers=ad1_h,
    )
    assert r_esc_ga.status_code == 403

    # 4. Branch Admin passing explicit UPLOADER role_id -> 200 & single active assignment
    r_ok_up = client.post(
        f"/api/branch/users/{u_stale_up.id}/activate?role_id={s['r1']['UPLOADER'].id}",
        headers=ad1_h,
    )
    assert r_ok_up.status_code == 200, r_ok_up.text
    active_uras = (
        db.query(UserRoleAssignment)
        .filter_by(user_id=u_stale_up.id, status="active")
        .all()
    )
    assert len(active_uras) == 1
    assert active_uras[0].role_id == s["r1"]["UPLOADER"].id
    assert active_uras[0].role == "UPLOADER"

    # 5. Valid existing STAFF assignment can be deactivated and reactivated cleanly without role_id
    r_deact = client.post(f"/api/branch/users/{s['u_st1'].id}/deactivate", headers=ad1_h)
    assert r_deact.status_code == 200
    r_react = client.post(f"/api/branch/users/{s['u_st1'].id}/activate", headers=ad1_h)
    assert r_react.status_code == 200, r_react.text
    st_active = db.query(UserRoleAssignment).filter_by(user_id=s["u_st1"].id, status="active").all()
    assert len(st_active) == 1
    assert st_active[0].role_id == s["r1"]["STAFF"].id


def test_admin_and_company_permission_catalogue_and_policy_ceilings(client, db):
    assert set(PERMISSION_METADATA.keys()) == ALL_PERMISSIONS
    s = _seed_p4_preflight(db, uuid.uuid4().hex[:6])
    ma_h = _login(client, s["ma"].email, s["pwd"], portal="platform", totp_secret=s["ma_secret"])
    ga_h = _login(client, s["u_ga"].email, s["pwd"], portal="company", totp_secret=s["ga_secret"])
    ad1_h = _login(client, s["u_ad1"].email, s["pwd"], portal="app")
    st1_h = _login(client, s["u_st1"].email, s["pwd"], portal="app")

    # Master Admin enriched catalogue
    r_ma = client.get("/api/admin/rbac/permissions", headers=ma_h)
    assert r_ma.status_code == 200
    body_ma = r_ma.json()
    assert body_ma["total"] == len(ALL_PERMISSIONS)
    assert len(body_ma["items"]) == len(ALL_PERMISSIONS)
    by_code_ma = {i["code"]: i for i in body_ma["items"]}
    assert by_code_ma["permission_policy.manage"]["platform_prohibited"] is True
    assert by_code_ma["document.view_company"]["company_only"] is True
    assert all({"code", "category", "description", "platform_prohibited", "company_only"}.issubset(i.keys()) for i in body_ma["items"])

    # Non-Master-Admin denied on /api/admin/rbac/permissions
    assert client.get("/api/admin/rbac/permissions", headers=ga_h).status_code in (401, 403)
    assert client.get("/api/admin/rbac/permissions", headers=ad1_h).status_code in (401, 403)

    # Company Admin reads its own permissions + policy ceiling
    db.query(CompanyAdminPolicy).filter_by(
        company_id=s["c1"].id, permission_code="document.upload"
    ).update({"can_exercise": True, "can_delegate": False, "max_delegatable_scope": "branch"})
    db.query(CompanyAdminPolicy).filter_by(
        company_id=s["c1"].id, permission_code="document.search"
    ).update({"can_exercise": False, "can_delegate": True, "max_delegatable_scope": "branch"})
    db.query(CompanyAdminPolicy).filter_by(
        company_id=s["c1"].id, permission_code="document.view_company"
    ).update({"can_exercise": True, "can_delegate": True, "max_delegatable_scope": "company"})
    db.commit()

    r_ga = client.get("/api/company/rbac/permissions", headers=ga_h)
    assert r_ga.status_code == 200, r_ga.text
    body_ga = r_ga.json()
    assert body_ga["company_id"] == s["c1"].id
    by_code_ga = {i["code"]: i for i in body_ga["items"]}
    for plat_perm in PLATFORM_TENANT_PROHIBITED:
        assert by_code_ga[plat_perm]["platform_prohibited"] is True
        assert by_code_ga[plat_perm]["can_exercise"] is False
        assert by_code_ga[plat_perm]["can_delegate"] is False
        assert by_code_ga[plat_perm]["available_for_company_role"] is False
        assert by_code_ga[plat_perm]["available_for_branch_role"] is False
    assert by_code_ga["document.upload"]["can_exercise"] is True
    assert by_code_ga["document.upload"]["can_delegate"] is False
    assert by_code_ga["document.upload"]["available_for_company_role"] is False
    assert by_code_ga["document.upload"]["available_for_branch_role"] is False
    # Branch-capped delegation: delegatable for branch roles, NOT for company-wide roles
    assert by_code_ga["document.search"]["can_delegate"] is True
    assert by_code_ga["document.search"]["max_delegatable_scope"] == "branch"
    assert by_code_ga["document.search"]["available_for_branch_role"] is True
    assert by_code_ga["document.search"]["available_for_company_role"] is False
    # Company-only permission with company delegation ceiling: only available for company roles
    assert by_code_ga["document.view_company"]["available_for_company_role"] is True
    assert by_code_ga["document.view_company"]["available_for_branch_role"] is False

    # Branch Admin and Staff denied on /api/company/rbac/permissions
    assert client.get("/api/company/rbac/permissions", headers=ad1_h).status_code == 403
    assert client.get("/api/company/rbac/permissions", headers=st1_h).status_code == 403


def test_company_and_branch_rbac_user_listings_isolation_and_missing_state(client, db):
    s = _seed_p4_preflight(db, uuid.uuid4().hex[:6])
    ga_h = _login(client, s["u_ga"].email, s["pwd"], portal="company", totp_secret=s["ga_secret"])
    ad1_h = _login(client, s["u_ad1"].email, s["pwd"], portal="app")
    st1_h = _login(client, s["u_st1"].email, s["pwd"], portal="app")

    # Create a b1 user with stale users.role=STAFF but NO Dynamic RBAC assignment
    u_missing = User(
        company_id=s["c1"].id, branch_id=s["b1"].id, name="MissingRole",
        email=f"missing_{uuid.uuid4().hex[:6]}@t.local",
        password_hash=get_password_hash(s["pwd"]),
        role=UserRole.STAFF, status=AccountStatus.ACTIVE,
    )
    db.add(u_missing)
    db.flush()
    db.add(UserBranchAssignment(company_id=s["c1"].id, user_id=u_missing.id, branch_id=s["b1"].id, is_primary=True))
    db.commit()

    # Branch Admin cannot call /api/company/rbac/users (lacks USER_VIEW)
    assert client.get("/api/company/rbac/users", headers=ad1_h).status_code == 403
    assert client.get("/api/company/rbac/users", headers=st1_h).status_code == 403

    # Company Admin /api/company/rbac/users: tenant isolated + explicit missing assignment
    r_cu = client.get("/api/company/rbac/users?page=1&page_size=50", headers=ga_h)
    assert r_cu.status_code == 200, r_cu.text
    cu_items = {i["user_id"]: i for i in r_cu.json()["items"]}
    assert s["u_c2"].id not in cu_items
    assert cu_items[u_missing.id]["assignment_status"] == "missing"
    assert cu_items[u_missing.id]["role_id"] is None
    assert cu_items[u_missing.id]["role_code"] is None
    assert cu_items[s["u_st1"].id]["assignment_status"] == "active"
    assert cu_items[s["u_st1"].id]["role_code"] == "STAFF"
    assert sorted(cu_items[s["u_multi"].id]["branch_ids"]) == sorted([s["b1"].id, s["b2"].id])

    # missing_assignment_only filter
    r_miss = client.get("/api/company/rbac/users?missing_assignment_only=true", headers=ga_h)
    assert r_miss.status_code == 200
    assert [i["user_id"] for i in r_miss.json()["items"]] == [u_missing.id]

    # Staff denied on /api/branch/rbac/users
    assert client.get("/api/branch/rbac/users", headers=st1_h).status_code == 403

    # Branch Admin cannot filter by unauthorized branch
    assert client.get(f"/api/branch/rbac/users?branch_id={s['b2'].id}", headers=ad1_h).status_code == 403

    # Branch Admin sees only b1 users, never b2-only or c2, and never other branch IDs on multi-branch user
    r_bu = client.get("/api/branch/rbac/users?page=1&page_size=50", headers=ad1_h)
    assert r_bu.status_code == 200, r_bu.text
    bu_items = {i["user_id"]: i for i in r_bu.json()["items"]}
    assert s["u_b2"].id not in bu_items
    assert s["u_c2"].id not in bu_items
    assert bu_items[u_missing.id]["assignment_status"] == "missing"
    assert bu_items[u_missing.id]["role_code"] is None
    assert bu_items[s["u_st1"].id]["uploader_eligible"] is True
    assert bu_items[s["u_ad1"].id]["uploader_eligible"] is False
    assert bu_items[s["u_multi"].id]["branch_ids"] == [s["b1"].id]
    assert bu_items[s["u_multi"].id]["has_other_branch_memberships"] is True
    assert bu_items[s["u_multi"].id]["uploader_eligible"] is False
