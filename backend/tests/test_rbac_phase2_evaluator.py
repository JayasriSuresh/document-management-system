"""
Phase 2 — Dynamic RBAC Evaluator, Shadow Mode, Expiry & Version Invalidation Tests.
"""

from datetime import datetime, timedelta, timezone
import logging
import uuid

import pytest
from sqlalchemy import text

from app.auth import get_password_hash
from app.auth.dynamic_rbac import (
    bump_company_policy_version,
    bump_role_version_and_holders,
    bump_user_authz_version,
    evaluate_permission,
    resolve_dynamic_authz,
    run_shadow_comparison,
)
from app.auth.permissions import (
    ALL_PERMISSIONS,
    COMPANY_VIEW,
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
    Branch,
    Company,
    CompanyAdminPolicy,
    CompanyRole,
    CompanyRoleVersion,
    CompanyStatus,
    User,
    UserBranchAssignment,
    UserRole,
    UserRoleAssignment,
)


def _login(client, email: str, password: str, portal: str | None = None) -> dict:
    payload = {"email": email, "password": password}
    if portal:
        payload["portal"] = portal
    resp = client.post("/api/auth/login", json=payload)
    assert resp.status_code == 200, f"Login failed for {email}: {resp.text}"
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _seed_p2(db, suffix: str, *, rbac_mode: str = "legacy"):
    pwd = "Phase2@123"
    pwd_hash = get_password_hash(pwd)
    c = Company(
        name=f"P2 Corp {suffix}",
        code=f"P2_{suffix}".upper(),
        status=CompanyStatus.ACTIVE,
        rbac_mode=rbac_mode,
    )
    db.add(c)
    db.flush()

    b1 = Branch(company_id=c.id, name="B1", code=f"B1_{suffix}", status="active")
    b2 = Branch(company_id=c.id, name="B2", code=f"B2_{suffix}", status="active")
    db.add_all([b1, b2])
    db.flush()

    roles = {}
    for code, name, scope, req_single in [
        ("GLOBAL_ADMIN", "Company Admin", "company", False),
        ("ADMIN", "Branch Admin", "branch", False),
        ("STAFF", "Staff", "branch", True),
        ("UPLOADER", "Uploader", "branch", True),
    ]:
        cr = CompanyRole(
            company_id=c.id,
            code=code,
            name=name,
            scope_type=scope,
            owner_type="system",
            requires_single_branch=req_single,
        )
        db.add(cr)
        db.flush()
        db.add(
            CompanyRoleVersion(
                company_id=c.id,
                role_id=cr.id,
                version=1,
                permissions_json=sorted(ROLE_PERMISSIONS[code]),
                change_reason="seed",
            )
        )
        roles[code] = cr

    for perm in sorted(ALL_PERMISSIONS):
        in_ga = perm in ROLE_PERMISSIONS["GLOBAL_ADMIN"]
        db.add(
            CompanyAdminPolicy(
                company_id=c.id,
                permission_code=perm,
                can_exercise=in_ga,
                can_delegate=in_ga,
                max_delegatable_scope="company" if in_ga else "branch",
            )
        )

    u_ga = User(company_id=c.id, branch_id=b1.id, name="GA", email=f"p2_ga_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE)
    u_ad = User(company_id=c.id, branch_id=b1.id, name="AD", email=f"p2_ad_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.ADMIN, status=AccountStatus.ACTIVE)
    u_up = User(company_id=c.id, branch_id=b1.id, name="UP", email=f"p2_up_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.UPLOADER, status=AccountStatus.ACTIVE)
    db.add_all([u_ga, u_ad, u_up])
    db.flush()

    db.add_all([
        UserBranchAssignment(company_id=c.id, user_id=u_ga.id, branch_id=b1.id, is_primary=True),
        UserBranchAssignment(company_id=c.id, user_id=u_ad.id, branch_id=b1.id, is_primary=True),
        UserBranchAssignment(company_id=c.id, user_id=u_up.id, branch_id=b1.id, is_primary=True),
        UserRoleAssignment(company_id=c.id, user_id=u_ga.id, role_id=roles["GLOBAL_ADMIN"].id, role="GLOBAL_ADMIN", scope_type="company", scope_id=c.id, status="active"),
        UserRoleAssignment(company_id=c.id, user_id=u_ad.id, role_id=roles["ADMIN"].id, role="ADMIN", scope_type="branch", scope_id=b1.id, status="active"),
        UserRoleAssignment(company_id=c.id, user_id=u_up.id, role_id=roles["UPLOADER"].id, role="UPLOADER", scope_type="branch", scope_id=b1.id, status="active"),
    ])
    db.commit()
    return c, b1, b2, roles, u_ga, u_ad, u_up, pwd


def test_phase2_evaluator_roles_scopes_policies_and_catalogue_validation(db):
    s = uuid.uuid4().hex[:6]
    c, b1, b2, roles, u_ga, u_ad, u_up, _ = _seed_p2(db, s)

    # 1. Valid GA & branch-owned role
    ga_res = evaluate_permission(db, u_ga, c, COMPANY_VIEW)
    assert ga_res.allowed is True
    assert ga_res.role_code == "GLOBAL_ADMIN"

    b1_custom = CompanyRole(
        company_id=c.id,
        code=f"B1_SPEC_{s}",
        name="B1 Specialist",
        scope_type="branch",
        owner_type="branch",
        owner_branch_id=b1.id,
        requires_single_branch=False,
    )
    db.add(b1_custom)
    db.flush()
    # Include an unknown code, a platform code, and a company-only code -> all must be stripped!
    db.add(
        CompanyRoleVersion(
            company_id=c.id,
            role_id=b1_custom.id,
            version=1,
            permissions_json=[DOCUMENT_VIEW_BRANCH, DOCUMENT_VIEW_OWN, "fake.perm", PLATFORM_MANAGE, DOCUMENT_VIEW_COMPANY],
            change_reason="test",
        )
    )
    db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == u_ad.id, UserRoleAssignment.status == "active").update({"status": "revoked"})
    db.add(UserRoleAssignment(company_id=c.id, user_id=u_ad.id, role_id=b1_custom.id, role=b1_custom.code, scope_type="branch", scope_id=b1.id, status="active"))
    db.commit()

    assert evaluate_permission(db, u_ad, c, DOCUMENT_VIEW_BRANCH, requested_branch_id=b1.id).allowed is True
    assert evaluate_permission(db, u_ad, c, DOCUMENT_VIEW_BRANCH, requested_branch_id=b2.id).reason == "branch_scope_denied"
    assert evaluate_permission(db, u_ad, c, "fake.perm").reason == "unknown_permission"
    assert evaluate_permission(db, u_ad, c, PLATFORM_MANAGE).allowed is False
    assert evaluate_permission(db, u_ad, c, DOCUMENT_VIEW_COMPANY).allowed is False

    # 2. CompanyAdminPolicy: can_exercise=False blocks GA exercise, keeps can_delegate, does NOT strip custom role!
    pol = db.query(CompanyAdminPolicy).filter(CompanyAdminPolicy.company_id == c.id, CompanyAdminPolicy.permission_code == DOCUMENT_UPLOAD).one()
    pol.can_exercise = False
    pol.can_delegate = True
    bump_company_policy_version(db, c.id)
    db.commit()

    ga_upload = evaluate_permission(db, u_ga, c, DOCUMENT_UPLOAD)
    assert ga_upload.allowed is False
    assert ga_upload.reason == "missing_permission"
    assert DOCUMENT_UPLOAD in ga_upload.delegatable_permissions

    # Custom/UPLOADER role is unaffected by GA's can_exercise=False
    assert evaluate_permission(db, u_up, c, DOCUMENT_UPLOAD).allowed is True


def test_phase2_evaluator_lifecycle_expiry_revocation_null_role_and_versioning(db):
    s = uuid.uuid4().hex[:6]
    c, b1, b2, roles, u_ga, u_ad, u_up, _ = _seed_p2(db, s)

    # 1. Request-time expiry without background worker
    ura = db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == u_up.id, UserRoleAssignment.status == "active").one()
    ura.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=5)
    db.commit()
    exp_res = evaluate_permission(db, u_up, c, DOCUMENT_UPLOAD)
    assert exp_res.allowed is False
    assert exp_res.reason == "expired"

    # Restore non-expired
    ura.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)
    db.commit()
    assert evaluate_permission(db, u_up, c, DOCUMENT_UPLOAD).allowed is True

    # 2. Role version change updates authz_version & picks up new snapshot
    memo = {}
    assert evaluate_permission(db, u_up, c, INVOICE_SALES_CREATE, memo=memo).allowed is False
    db.add(
        CompanyRoleVersion(
            company_id=c.id,
            role_id=roles["UPLOADER"].id,
            version=2,
            permissions_json=sorted(list(ROLE_PERMISSIONS["UPLOADER"]) + [INVOICE_SALES_CREATE]),
            change_reason="v2",
        )
    )
    bump_role_version_and_holders(db, c.id, roles["UPLOADER"].id)
    db.commit()
    db.refresh(u_up)
    # Memo key uses new authz_version -> immediately sees v2 permission!
    assert evaluate_permission(db, u_up, c, INVOICE_SALES_CREATE, memo=memo).allowed is True

    # 3. Revocation + reactivated user without active role -> denied
    ura.status = "revoked"
    ura.revoked_at = datetime.now(timezone.utc).replace(tzinfo=None)
    ura.revoke_reason = "test_revoke"
    bump_user_authz_version(db, u_up.id, revoke_sessions=True, reason="test_revoke")
    db.commit()
    rev_res = evaluate_permission(db, u_up, c, DOCUMENT_UPLOAD, memo=memo)
    assert rev_res.allowed is False
    assert rev_res.reason == "no_active_role"

    # 4. NULL role_id transitional row is never granted dynamic access
    db.add(UserRoleAssignment(company_id=c.id, user_id=u_up.id, role_id=None, role="UPLOADER", scope_type="branch", scope_id=b1.id, status="active"))
    db.commit()
    null_res = evaluate_permission(db, u_up, c, DOCUMENT_UPLOAD)
    assert null_res.allowed is False
    assert null_res.reason == "null_role_id"

    # 5. Inactive branch & inactive user
    db.query(Branch).filter(Branch.id == b1.id).update({"status": "inactive"})
    db.commit()
    assert evaluate_permission(db, u_ad, c, DOCUMENT_VIEW_BRANCH).reason == "inactive_branch"

    db.query(Branch).filter(Branch.id == b1.id).update({"status": "active"})
    u_ad.status = AccountStatus.INACTIVE
    db.commit()
    assert evaluate_permission(db, u_ad, c, DOCUMENT_VIEW_BRANCH).reason == "user_inactive"


def test_phase2_shadow_mode_preserves_legacy_decisions_and_logs_safely(client, db, caplog, monkeypatch):
    s = uuid.uuid4().hex[:6]
    c, b1, b2, roles, u_ga, u_ad, u_up, pwd = _seed_p2(db, s, rbac_mode="shadow")

    # Force a mismatch: revoke u_up's dynamic role (so dynamic=DENY) while legacy users.role=UPLOADER still ALLOWS
    db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == u_up.id).update({"status": "revoked"})
    db.commit()

    up_h = _login(client, u_up.email, pwd, portal="app")
    with caplog.at_level(logging.WARNING, logger="dms.rbac.shadow"):
        # Legacy allows DOCUMENT_VIEW_OWN -> HTTP 200 even though dynamic denies!
        resp = client.get("/api/documents", headers=up_h)
        assert resp.status_code == 200
        # Legacy denies DOCUMENT_DELETE -> HTTP 403
        del_resp = client.delete("/api/documents/999999", headers=up_h)
        assert del_resp.status_code == 403

    mismatch_logs = [r.message for r in caplog.records if "RBAC_SHADOW_MISMATCH" in r.message]
    assert len(mismatch_logs) >= 1
    for msg in mismatch_logs:
        assert "Authorization" not in msg
        assert "password" not in msg.lower()
        assert "legacy_allow_dynamic_deny" in msg

    # Shadow mode exception must NEVER break the request
    def _boom(*args, **kwargs):
        raise RuntimeError("simulated shadow failure")

    monkeypatch.setattr("app.auth.dynamic_rbac.evaluate_permission", _boom)
    res_safe = client.get("/api/documents", headers=up_h)
    assert res_safe.status_code == 200

    # Legacy mode must NOT invoke shadow comparison
    c.rbac_mode = "legacy"
    db.commit()
    assert run_shadow_comparison(db, company_id=c.id, user_id=u_up.id, permission_code=DOCUMENT_VIEW_OWN, legacy_allowed=True) is None
