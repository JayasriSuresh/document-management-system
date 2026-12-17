"""
Stage 5.2 Tests — Complete Dynamic RBAC Enforcement Integration:
  1. Mode behavior (legacy, shadow, enforced) & fail-closed enforcement (zero fallback to user.role).
  2. Portal & delegation isolation (Master Admin isolated, CompanyAdminPolicy GLOBAL_ADMIN-only,
     custom company role with MFA_MANAGE_COMPANY allowed on /api/company/security/mfa-policy).
  3. Invoice draft ownership, INVOICE_SALES_MANAGE_ALL_DRAFTS, and creator/approver SoD.
  4. Document & folder scope enforcement (DOCUMENT_VIEW_OWN, DOCUMENT_VIEW_BRANCH, DOCUMENT_VIEW_COMPANY).
  5. Users, invitations (is_target_admin, create_invitation), and Company 24/40 v3 snapshot parity + isolated rollback.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import uuid

import pytest
from fastapi import HTTPException

from app.auth import get_password_hash
from app.auth.authorization import can, scope_filter
from app.auth.document_access_policy import DocumentAccessPolicy
from app.auth.dynamic_rbac import PLATFORM_TENANT_PROHIBITED, COMPANY_ONLY_PERMISSIONS
from app.auth.permissions import (
    ALL_PERMISSIONS,
    DOCUMENT_COPY,
    DOCUMENT_DELETE,
    DOCUMENT_MOVE_FOLDER,
    DOCUMENT_UPLOAD,
    DOCUMENT_VIEW_BRANCH,
    DOCUMENT_VIEW_COMPANY,
    DOCUMENT_VIEW_OWN,
    FOLDER_MANAGE,
    FOLDER_VIEW,
    INVOICE_SALES_APPROVE,
    INVOICE_SALES_CREATE,
    INVOICE_SALES_DISCARD,
    INVOICE_SALES_EDIT,
    INVOICE_SALES_MANAGE_ALL_DRAFTS,
    INVOICE_SALES_SUBMIT,
    INVOICE_SALES_VIEW,
    MFA_MANAGE_COMPANY,
    PERMISSION_METADATA,
    USER_INVITE_BRANCH,
)
from app.auth.role_permissions import (
    ROLE_ADMIN,
    ROLE_GLOBAL_ADMIN,
    ROLE_PERMISSIONS,
    ROLE_STAFF,
    ROLE_UPLOADER,
)
from app.cli.stage_5_1_parity import (
    apply_stage_5_1_parity,
    export_stage_5_1_backup,
    rollback_stage_5_1,
)
from app.context import AuthContext
from app.models import (
    AccountStatus,
    Branch,
    Company,
    CompanyAdminPolicy,
    CompanyRole,
    CompanyRoleVersion,
    CompanyStatus,
    Customer,
    Document,
    Folder,
    GstRegistration,
    Invoice,
    OutboundSalesInvoice,
    User,
    UserBranchAssignment,
    UserRole,
    UserRoleAssignment,
)
from app.routers.branch_users import is_target_admin
from app.schemas import SalesInvoiceDraftUpdate
from app.services.folder_service import FolderService
from app.services.invitation_service import InvitationService
from app.services.invoice_issuance import (
    approve_and_issue_sales_invoice as approve_sales_invoice,
    discard_sales_invoice_draft as discard_sales_invoice,
    submit_sales_invoice_for_approval,
    update_sales_invoice_draft as update_sales_invoice,
)
from tests.test_rbac_phase2_evaluator import _login


def _seed_enforced_fixture(db, suffix: str, *, rbac_mode: str = "enforced"):
    pwd = "Stage52@123"
    pwd_hash = get_password_hash(pwd)
    c = Company(
        name=f"S52 Corp {suffix}",
        code=f"S52_{suffix}".upper(),
        status=CompanyStatus.ACTIVE,
        rbac_mode=rbac_mode,
        max_users=50,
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
            is_active=True,
            version=1,
        )
        db.add(cr)
        db.flush()
        perms = sorted(
            ROLE_PERMISSIONS[code]
            - PLATFORM_TENANT_PROHIBITED
            - (COMPANY_ONLY_PERMISSIONS if scope == "branch" else set())
        )
        db.add(CompanyRoleVersion(company_id=c.id, role_id=cr.id, version=1, permissions_json=perms))
        roles[code] = cr

    for p in ALL_PERMISSIONS:
        is_prohibited = p in PLATFORM_TENANT_PROHIBITED
        db.add(
            CompanyAdminPolicy(
                company_id=c.id,
                permission_code=p,
                can_exercise=not is_prohibited,
                can_delegate=not is_prohibited,
                max_delegatable_scope="branch" if p in COMPANY_ONLY_PERMISSIONS else "company",
            )
        )
    db.flush()

    def _mk_user(email_prefix: str, legacy_role: UserRole, role_obj: CompanyRole, branches):
        u = User(
            company_id=c.id,
            branch_id=branches[0].id,
            name=email_prefix,
            email=f"{email_prefix}_{suffix}@test.local",
            password_hash=pwd_hash,
            role=legacy_role,
            status=AccountStatus.ACTIVE,
        )
        db.add(u)
        db.flush()
        for idx, br in enumerate(branches):
            db.add(UserBranchAssignment(company_id=c.id, user_id=u.id, branch_id=br.id, is_primary=(idx == 0)))
        db.add(
            UserRoleAssignment(
                company_id=c.id,
                user_id=u.id,
                role_id=role_obj.id,
                role=role_obj.code,
                scope_type=role_obj.scope_type,
                scope_id=c.id if role_obj.scope_type == "company" else branches[0].id,
                status="active",
            )
        )
        db.flush()
        return u

    u_ga = _mk_user("ga", UserRole.GLOBAL_ADMIN, roles["GLOBAL_ADMIN"], [b1])
    u_admin = _mk_user("adm", UserRole.ADMIN, roles["ADMIN"], [b1])
    u_staff1 = _mk_user("st1", UserRole.STAFF, roles["STAFF"], [b1])
    u_staff2 = _mk_user("st2", UserRole.STAFF, roles["STAFF"], [b1])
    u_b2_staff = _mk_user("b2st", UserRole.STAFF, roles["STAFF"], [b2])
    db.commit()

    return {
        "c": c,
        "b1": b1,
        "b2": b2,
        "roles": roles,
        "u_ga": u_ga,
        "u_admin": u_admin,
        "u_staff1": u_staff1,
        "u_staff2": u_staff2,
        "u_b2_staff": u_b2_staff,
        "pwd": pwd,
    }


def _create_custom_role_user(
    db,
    company: Company,
    branch: Branch,
    suffix: str,
    *,
    code: str,
    scope_type: str,
    perms: list[str],
    legacy_role: UserRole = UserRole.STAFF,
    extra_branches: list[Branch] | None = None,
):
    pwd = "Stage52@123"
    cr = CompanyRole(
        company_id=company.id,
        code=code,
        name=code,
        scope_type=scope_type,
        owner_type="company",
        requires_single_branch=False,
        is_active=True,
        version=1,
    )
    db.add(cr)
    db.flush()
    db.add(CompanyRoleVersion(company_id=company.id, role_id=cr.id, version=1, permissions_json=sorted(perms)))

    branches = [branch] + (extra_branches or [])
    u = User(
        company_id=company.id,
        branch_id=branch.id,
        name=code.lower(),
        email=f"{code.lower()}_{suffix}@test.local",
        password_hash=get_password_hash(pwd),
        role=legacy_role,
        status=AccountStatus.ACTIVE,
    )
    db.add(u)
    db.flush()
    for idx, br in enumerate(branches):
        db.add(UserBranchAssignment(company_id=company.id, user_id=u.id, branch_id=br.id, is_primary=(idx == 0)))
    db.add(
        UserRoleAssignment(
            company_id=company.id,
            user_id=u.id,
            role_id=cr.id,
            role=code,
            scope_type=scope_type,
            scope_id=company.id if scope_type == "company" else branch.id,
            status="active",
        )
    )
    db.commit()
    return u, cr, pwd


def test_enforced_mode_zero_legacy_fallback_and_fail_closed(client, db):
    suffix = uuid.uuid4().hex[:6]
    s = _seed_enforced_fixture(db, suffix, rbac_mode="enforced")

    # 1. Stale users.role = GLOBAL_ADMIN with restricted custom role CANNOT access company/folder endpoints
    u_restricted, _, pwd = _create_custom_role_user(
        db,
        s["c"],
        s["b1"],
        suffix,
        code="RESTRICTED_CUSTOM",
        scope_type="branch",
        perms=[DOCUMENT_UPLOAD],
        legacy_role=UserRole.GLOBAL_ADMIN,
    )
    resp_co_login = client.post(
        "/api/auth/login",
        json={"email": u_restricted.email, "password": pwd, "portal": "company"},
    )
    assert resp_co_login.status_code == 403
    hdr_restricted = _login(client, u_restricted.email, pwd, portal="app")
    resp = client.get("/api/folders", headers=hdr_restricted)
    assert resp.status_code == 403, f"Expected 403 without folder.view, got {resp.status_code}: {resp.text}"

    # 2. Stale users.role = UPLOADER with custom role granting folder.view + folder.manage SUCCEEDS
    u_elevated, _, pwd2 = _create_custom_role_user(
        db,
        s["c"],
        s["b1"],
        suffix,
        code="ELEVATED_FOLDER",
        scope_type="branch",
        perms=[FOLDER_VIEW, FOLDER_MANAGE, DOCUMENT_VIEW_BRANCH],
        legacy_role=UserRole.UPLOADER,
    )
    hdr_elevated = _login(client, u_elevated.email, pwd2, portal="app")
    resp_ok = client.get("/api/folders", headers=hdr_elevated)
    assert resp_ok.status_code == 200, resp_ok.text

    # 3. Fail-closed on expired assignment in enforced mode
    ura = (
        db.query(UserRoleAssignment)
        .filter(UserRoleAssignment.user_id == u_elevated.id, UserRoleAssignment.status == "active")
        .first()
    )
    ura.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5)
    db.commit()
    resp_expired = client.get("/api/folders", headers=hdr_elevated)
    assert resp_expired.status_code == 403

    # 4. Legacy mode continues honoring legacy ROLE_PERMISSIONS even if role snapshot v2 is empty
    s_leg = _seed_enforced_fixture(db, uuid.uuid4().hex[:6], rbac_mode="legacy")
    staff_role = s_leg["roles"]["STAFF"]
    db.add(CompanyRoleVersion(company_id=s_leg["c"].id, role_id=staff_role.id, version=2, permissions_json=[]))
    staff_role.version = 2
    db.commit()
    hdr_leg = _login(client, s_leg["u_staff1"].email, s_leg["pwd"], portal="app")
    assert client.get("/api/folders", headers=hdr_leg).status_code == 200


def test_company_mfa_delegation_and_rbac_policy_isolation(client, db):
    suffix = uuid.uuid4().hex[:6]
    s = _seed_enforced_fixture(db, suffix, rbac_mode="enforced")

    # Custom company-scoped role with MFA_MANAGE_COMPANY can access /api/company/security/mfa-policy
    u_sec, _, pwd = _create_custom_role_user(
        db,
        s["c"],
        s["b1"],
        suffix,
        code="SEC_OFFICER",
        scope_type="company",
        perms=[MFA_MANAGE_COMPANY, DOCUMENT_VIEW_COMPANY],
        legacy_role=UserRole.STAFF,
    )
    hdr_sec = _login(client, u_sec.email, pwd, portal="company")
    resp_mfa = client.get("/api/company/security/mfa-policy", headers=hdr_sec)
    assert resp_mfa.status_code == 200, resp_mfa.text

    # Same custom company role CANNOT inspect CompanyAdminPolicy (GLOBAL_ADMIN only)
    resp_pol = client.get(
        "/api/company/rbac/permissions",
        headers=hdr_sec,
    )
    assert resp_pol.status_code == 403


def test_invoice_manage_all_drafts_and_sod(db):
    assert INVOICE_SALES_MANAGE_ALL_DRAFTS in ALL_PERMISSIONS
    assert INVOICE_SALES_MANAGE_ALL_DRAFTS in PERMISSION_METADATA
    assert INVOICE_SALES_MANAGE_ALL_DRAFTS in ROLE_PERMISSIONS[ROLE_GLOBAL_ADMIN]
    assert INVOICE_SALES_MANAGE_ALL_DRAFTS in ROLE_PERMISSIONS[ROLE_ADMIN]
    assert INVOICE_SALES_MANAGE_ALL_DRAFTS not in ROLE_PERMISSIONS[ROLE_STAFF]
    assert INVOICE_SALES_MANAGE_ALL_DRAFTS not in ROLE_PERMISSIONS[ROLE_UPLOADER]

    suffix = uuid.uuid4().hex[:6]
    s = _seed_enforced_fixture(db, suffix, rbac_mode="enforced")

    cust = Customer(
        company_id=s["c"].id,
        legal_name="Cust",
        gstin="29ABCDE1234F1Z5",
    )
    gst = GstRegistration(
        company_id=s["c"].id,
        gstin="29ABCDE1234F1Z6",
        legal_name="Legal",
        registered_address="Addr",
        state_code="29",
        state_name="Karnataka",
        is_default=True,
    )
    db.add_all([cust, gst])
    db.flush()

    def _mk_draft(creator: User, branch: Branch) -> Invoice:
        inv = Invoice(
            company_id=s["c"].id,
            branch_id=branch.id,
            kind="generated",
            invoice_number=None,
            status="draft",
            invoice_date=datetime.now(timezone.utc).date(),
            taxable_amount=Decimal("100.00"),
            grand_total=Decimal("100.00"),
            gst_registration_id=gst.id,
            created_by=creator.id,
            uploaded_by=creator.id,
        )
        db.add(inv)
        db.flush()
        db.add(
            OutboundSalesInvoice(
                company_id=s["c"].id,
                invoice_id=inv.id,
                customer_id=cust.id,
                gst_registration_id=gst.id,
                financial_year="2026-27",
                place_of_supply_state_code="29",
                place_of_supply_state_name="Karnataka",
            )
        )
        db.flush()
        return inv

    draft_st1 = _mk_draft(s["u_staff1"], s["b1"])
    draft_b2 = _mk_draft(s["u_b2_staff"], s["b2"])
    db.commit()

    def _ctx_for(user: User, perms: set[str], branch_ids: tuple[int, ...], role_code: str = "CUSTOM"):
        return AuthContext(
            user_id=user.id,
            user_email=user.email,
            user_name=user.name,
            role=user.role,
            company_id=s["c"].id,
            company_name=s["c"].name,
            company_code=s["c"].code,
            company_status=CompanyStatus.ACTIVE,
            branch_id=user.branch_id,
            branch_name="B1",
            branch_code="B1",
            permissions=perms,
            rbac_mode="enforced",
            dynamic_role_code=role_code,
            dynamic_branch_ids=branch_ids,
        )

    # 1. Approver WITHOUT INVOICE_SALES_MANAGE_ALL_DRAFTS cannot edit/discard another user's draft
    ctx_approver = _ctx_for(
        s["u_staff2"],
        {INVOICE_SALES_EDIT, INVOICE_SALES_DISCARD, INVOICE_SALES_APPROVE, INVOICE_SALES_VIEW, DOCUMENT_VIEW_BRANCH},
        (s["b1"].id,),
    )
    with pytest.raises(HTTPException) as exc1:
        update_sales_invoice(db, ctx_approver, draft_st1.id, SalesInvoiceDraftUpdate(notes="hack"))
    assert exc1.value.status_code == 403

    with pytest.raises(HTTPException) as exc2:
        discard_sales_invoice(db, ctx_approver, draft_st1.id)
    assert exc2.value.status_code == 403

    # 2. Manager WITH INVOICE_SALES_MANAGE_ALL_DRAFTS can edit st1's draft in b1, but NOT b2's draft
    ctx_mgr = _ctx_for(
        s["u_staff2"],
        {INVOICE_SALES_EDIT, INVOICE_SALES_DISCARD, INVOICE_SALES_MANAGE_ALL_DRAFTS, DOCUMENT_VIEW_BRANCH},
        (s["b1"].id,),
    )
    updated = update_sales_invoice(db, ctx_mgr, draft_st1.id, SalesInvoiceDraftUpdate(notes="reviewed"))
    assert updated.notes == "reviewed"

    with pytest.raises(HTTPException) as exc3:
        update_sales_invoice(db, ctx_mgr, draft_b2.id, SalesInvoiceDraftUpdate(notes="cross-branch"))
    assert exc3.value.status_code == 404

    # 3. Creator SoD: st1 cannot approve their own submitted invoice even if granted INVOICE_SALES_APPROVE
    ctx_st1 = _ctx_for(
        s["u_staff1"],
        {INVOICE_SALES_CREATE, INVOICE_SALES_EDIT, INVOICE_SALES_SUBMIT, INVOICE_SALES_APPROVE, DOCUMENT_VIEW_OWN},
        (s["b1"].id,),
        role_code="STAFF",
    )
    draft_st1.status = "pending_approval"
    db.commit()
    with pytest.raises(HTTPException) as exc4:
        approve_sales_invoice(db, ctx_st1, draft_st1.id)
    assert exc4.value.status_code == 403


def test_document_folder_scope_and_user_admin_enforced(db):
    suffix = uuid.uuid4().hex[:6]
    s = _seed_enforced_fixture(db, suffix, rbac_mode="enforced")

    # Old doc (>30d) and recent doc in b1; recent doc in b2
    old_doc = Document(
        company_id=s["c"].id,
        branch_id=s["b1"].id,
        uploaded_by=s["u_staff1"].id,
        original_filename="old.pdf",
        file_size=10,
        mime_type="application/pdf",
        storage_key=f"p/{suffix}/old.pdf",
        created_at=datetime.now(timezone.utc) - timedelta(days=45),
    )
    new_doc_b1 = Document(
        company_id=s["c"].id,
        branch_id=s["b1"].id,
        uploaded_by=s["u_staff1"].id,
        original_filename="new.pdf",
        file_size=10,
        mime_type="application/pdf",
        storage_key=f"p/{suffix}/new.pdf",
        created_at=datetime.now(timezone.utc),
    )
    new_doc_b2 = Document(
        company_id=s["c"].id,
        branch_id=s["b2"].id,
        uploaded_by=s["u_b2_staff"].id,
        original_filename="b2.pdf",
        file_size=10,
        mime_type="application/pdf",
        storage_key=f"p/{suffix}/b2.pdf",
        created_at=datetime.now(timezone.utc),
    )
    co_folder = Folder(company_id=s["c"].id, branch_id=None, name=f"CoFld_{suffix}", normalized_name=f"cofld_{suffix}", depth=1)
    b1_folder = Folder(company_id=s["c"].id, branch_id=s["b1"].id, name=f"B1Fld_{suffix}", normalized_name=f"b1fld_{suffix}", depth=1)
    db.add_all([old_doc, new_doc_b1, new_doc_b2, co_folder, b1_folder])
    db.commit()

    # Own-scope user (even with stale user.role=GLOBAL_ADMIN) cannot see >30d or other user's doc
    ctx_own = AuthContext(
        user_id=s["u_staff1"].id,
        user_email=s["u_staff1"].email,
        user_name=s["u_staff1"].name,
        role=UserRole.GLOBAL_ADMIN,
        company_id=s["c"].id,
        company_name=s["c"].name,
        company_code=s["c"].code,
        company_status=CompanyStatus.ACTIVE,
        branch_id=s["b1"].id,
        branch_name="B1",
        branch_code="B1",
        permissions={DOCUMENT_VIEW_OWN, FOLDER_VIEW},
        rbac_mode="enforced",
        dynamic_role_code="STAFF",
        dynamic_branch_ids=(s["b1"].id,),
    )
    assert can(ctx_own, DOCUMENT_VIEW_OWN, new_doc_b1) is True
    assert can(ctx_own, DOCUMENT_VIEW_OWN, old_doc) is False
    assert can(ctx_own, DOCUMENT_VIEW_OWN, new_doc_b2) is False
    scoped_ids = {d.id for d in scope_filter(ctx_own, db.query(Document), Document).all()}
    assert new_doc_b1.id in scoped_ids
    assert old_doc.id not in scoped_ids
    assert new_doc_b2.id not in scoped_ids

    # Branch-scoped user cannot write company-wide folder
    ctx_br = AuthContext(
        user_id=s["u_admin"].id,
        user_email=s["u_admin"].email,
        user_name=s["u_admin"].name,
        role=UserRole.STAFF,
        company_id=s["c"].id,
        company_name=s["c"].name,
        company_code=s["c"].code,
        company_status=CompanyStatus.ACTIVE,
        branch_id=s["b1"].id,
        branch_name="B1",
        branch_code="B1",
        permissions={DOCUMENT_VIEW_BRANCH, FOLDER_VIEW, FOLDER_MANAGE},
        rbac_mode="enforced",
        dynamic_role_code="ADMIN",
        dynamic_branch_ids=(s["b1"].id,),
    )
    FolderService._assert_writable(ctx_br, b1_folder)
    with pytest.raises(HTTPException) as exc_co:
        FolderService._assert_writable(ctx_br, co_folder)
    assert exc_co.value.status_code == 403

    # is_target_admin detects Dynamic RBAC company-wide role even when user.role == STAFF
    u_co_custom, _, _ = _create_custom_role_user(
        db, s["c"], s["b1"], suffix, code="CO_CUSTOM", scope_type="company", perms=[DOCUMENT_VIEW_COMPANY], legacy_role=UserRole.STAFF
    )
    assert is_target_admin(u_co_custom, db) is True
    assert is_target_admin(s["u_staff1"], db) is False

    # InvitationService respects USER_INVITE_BRANCH in enforced mode without role escalation
    ctx_inv = AuthContext(
        user_id=s["u_admin"].id,
        user_email=s["u_admin"].email,
        user_name=s["u_admin"].name,
        role=UserRole.STAFF,
        company_id=s["c"].id,
        company_name=s["c"].name,
        company_code=s["c"].code,
        company_status=CompanyStatus.ACTIVE,
        branch_id=s["b1"].id,
        branch_name="B1",
        branch_code="B1",
        permissions={USER_INVITE_BRANCH},
        rbac_mode="enforced",
        dynamic_role_code="CUSTOM_INV",
        dynamic_branch_ids=(s["b1"].id,),
    )
    with pytest.raises(HTTPException) as exc_esc:
        InvitationService.create_invitation(db, ctx_inv, f"adm_{suffix}@test.local", s["b1"].id, UserRole.ADMIN)
    assert exc_esc.value.status_code == 403
    with pytest.raises(HTTPException) as exc_br:
        InvitationService.create_invitation(db, ctx_inv, f"b2_{suffix}@test.local", s["b2"].id, UserRole.STAFF)
    assert exc_br.value.status_code == 403


def test_company_24_40_v3_parity_and_isolated_rollback(db, tmp_path: Path):
    # Verify Company 24 & 40 are not enforced (24 may be legacy or shadow during pilot) and have v3 with INVOICE_SALES_MANAGE_ALL_DRAFTS
    for cid, role_ids in [(24, (51, 52)), (40, (55, 56))]:
        comp = db.query(Company).filter(Company.id == cid).first()
        if not comp:
            continue
        assert comp.rbac_mode in ("legacy", "shadow")
        pol = (
            db.query(CompanyAdminPolicy)
            .filter(
                CompanyAdminPolicy.company_id == cid,
                CompanyAdminPolicy.permission_code == INVOICE_SALES_MANAGE_ALL_DRAFTS,
            )
            .first()
        )
        assert pol is not None and pol.can_exercise is True and pol.can_delegate is True
        for rid in role_ids:
            cr = db.query(CompanyRole).filter(CompanyRole.id == rid, CompanyRole.company_id == cid).first()
            assert cr is not None and cr.version >= 3
            crv = (
                db.query(CompanyRoleVersion)
                .filter(CompanyRoleVersion.role_id == rid, CompanyRoleVersion.version == cr.version)
                .first()
            )
            assert crv is not None and INVOICE_SALES_MANAGE_ALL_DRAFTS in (crv.permissions_json or [])

    # Isolated synthetic parity -> v2 -> rollback -> v1 preserved alongside immutable v2
    suffix = uuid.uuid4().hex[:6]
    c_iso = Company(name=f"Iso52 {suffix}", code=f"ISO52_{suffix}".upper(), status=CompanyStatus.ACTIVE)
    db.add(c_iso)
    db.flush()
    ga = CompanyRole(company_id=c_iso.id, code="GLOBAL_ADMIN", name="CA", scope_type="company", owner_type="system", version=1)
    ad = CompanyRole(company_id=c_iso.id, code="ADMIN", name="BA", scope_type="branch", owner_type="system", version=1)
    db.add_all([ga, ad])
    db.flush()
    db.add_all([
        CompanyRoleVersion(company_id=c_iso.id, role_id=ga.id, version=1, permissions_json=["document.upload"]),
        CompanyRoleVersion(company_id=c_iso.id, role_id=ad.id, version=1, permissions_json=["document.upload"]),
    ])
    db.commit()

    bpath = tmp_path / "iso_52_backup.json"
    export_stage_5_1_backup(db, bpath, company_ids=(c_iso.id,), test_user_ids=())
    apply_stage_5_1_parity(db, company_ids=(c_iso.id,), test_user_ids=())
    db.commit()
    db.refresh(ga)
    assert ga.version == 2

    rollback_stage_5_1(db, bpath)
    db.commit()
    db.refresh(ga)
    assert ga.version == 1
    assert db.query(CompanyRoleVersion).filter(CompanyRoleVersion.role_id == ga.id, CompanyRoleVersion.version == 2).first() is not None


def test_critical_contracts_shadow_mode_mfa_and_master_admin_isolation(client, db):
    from app.routers.mfa import _resolve_user_effective_roles

    # 1. Shadow mode remains legacy-authoritative even if CompanyRoleVersion is empty
    s_sh = _seed_enforced_fixture(db, uuid.uuid4().hex[:6], rbac_mode="shadow")
    staff_role = s_sh["roles"]["STAFF"]
    db.add(CompanyRoleVersion(company_id=s_sh["c"].id, role_id=staff_role.id, version=2, permissions_json=[]))
    staff_role.version = 2
    db.commit()
    hdr_sh = _login(client, s_sh["u_staff1"].email, s_sh["pwd"], portal="app")
    assert client.get("/api/folders", headers=hdr_sh).status_code == 200

    # 2. Master Admin isolation: tenant GLOBAL_ADMIN cannot access /api/admin/rbac/permissions
    hdr_ga = _login(client, s_sh["u_ga"].email, s_sh["pwd"], portal="company")
    assert client.get("/api/admin/rbac/permissions", headers=hdr_ga).status_code in (401, 403)

    # 3. mfa._resolve_user_effective_roles in enforced mode ignores stale user.role
    s_enf = _seed_enforced_fixture(db, uuid.uuid4().hex[:6], rbac_mode="enforced")
    u_custom, _, _ = _create_custom_role_user(
        db,
        s_enf["c"],
        s_enf["b1"],
        uuid.uuid4().hex[:6],
        code="CUSTOM_MFA_USER",
        scope_type="branch",
        perms=[DOCUMENT_UPLOAD],
        legacy_role=UserRole.GLOBAL_ADMIN,
    )
    eff_roles = _resolve_user_effective_roles(u_custom, db)
    assert "CUSTOM_MFA_USER" in eff_roles
    assert "GLOBAL_ADMIN" not in eff_roles

    # 4. Empty branch assignments + cross-company deny in enforced mode
    doc_b1 = Document(
        company_id=s_enf["c"].id,
        branch_id=s_enf["b1"].id,
        uploaded_by=s_enf["u_staff1"].id,
        original_filename="d.pdf",
        file_size=10,
        mime_type="application/pdf",
        storage_key=f"p/{uuid.uuid4().hex[:6]}/d.pdf",
    )
    db.add(doc_b1)
    db.commit()

    ctx_empty_branches = AuthContext(
        user_id=s_enf["u_admin"].id,
        user_email=s_enf["u_admin"].email,
        user_name="adm",
        role=UserRole.ADMIN,
        company_id=s_enf["c"].id,
        company_name=s_enf["c"].name,
        company_code=s_enf["c"].code,
        company_status=CompanyStatus.ACTIVE,
        branch_id=s_enf["b1"].id,
        branch_name="B1",
        branch_code="B1",
        permissions={DOCUMENT_VIEW_BRANCH},
        rbac_mode="enforced",
        dynamic_role_code="ADMIN",
        dynamic_branch_ids=(),
    )
    assert can(ctx_empty_branches, DOCUMENT_VIEW_BRANCH, doc_b1) is False
    assert scope_filter(ctx_empty_branches, db.query(Document), Document).count() == 0

    ctx_other_co = AuthContext(
        user_id=s_sh["u_ga"].id,
        user_email=s_sh["u_ga"].email,
        user_name="ga",
        role=UserRole.GLOBAL_ADMIN,
        company_id=s_sh["c"].id,
        company_name=s_sh["c"].name,
        company_code=s_sh["c"].code,
        company_status=CompanyStatus.ACTIVE,
        branch_id=s_sh["b1"].id,
        branch_name="B1",
        branch_code="B1",
        permissions={DOCUMENT_VIEW_COMPANY},
        rbac_mode="enforced",
        dynamic_role_code="GLOBAL_ADMIN",
        dynamic_branch_ids=(),
    )
    assert can(ctx_other_co, DOCUMENT_VIEW_COMPANY, doc_b1) is False


def test_critical_contracts_invoice_own_draft_immutability_and_user_role_invariants(db):
    from sqlalchemy.exc import IntegrityError

    suffix = uuid.uuid4().hex[:6]
    s = _seed_enforced_fixture(db, suffix, rbac_mode="enforced")

    gstin_digits = f"{int(suffix, 16) % 9000 + 1000:04d}"
    cust = Customer(company_id=s["c"].id, legal_name="Cust2", gstin=f"29ABCDE{gstin_digits}F1Z5")
    gst = GstRegistration(
        company_id=s["c"].id,
        gstin=f"29ABCDE{gstin_digits}F1Z6",
        legal_name="Legal2",
        registered_address="Addr",
        state_code="29",
        state_name="Karnataka",
        is_default=True,
    )
    db.add_all([cust, gst])
    db.flush()

    def _mk_inv(creator: User, status_val: str = "draft") -> Invoice:
        inv = Invoice(
            company_id=s["c"].id,
            branch_id=s["b1"].id,
            kind="generated",
            invoice_number=f"INV-{uuid.uuid4().hex[:6]}" if status_val == "approved" else None,
            status=status_val,
            invoice_date=datetime.now(timezone.utc).date(),
            taxable_amount=Decimal("100.00"),
            grand_total=Decimal("100.00"),
            gst_registration_id=gst.id,
            created_by=creator.id,
            uploaded_by=creator.id,
        )
        db.add(inv)
        db.flush()
        db.add(
            OutboundSalesInvoice(
                company_id=s["c"].id,
                invoice_id=inv.id,
                customer_id=cust.id,
                gst_registration_id=gst.id,
                financial_year="2026-27",
                place_of_supply_state_code="29",
                place_of_supply_state_name="Karnataka",
            )
        )
        db.flush()
        return inv

    own_draft = _mk_inv(s["u_staff1"], "draft")
    approved_inv = _mk_inv(s["u_staff1"], "approved")
    db.commit()

    # 1. STAFF can edit and discard own draft without INVOICE_SALES_MANAGE_ALL_DRAFTS
    ctx_staff = AuthContext(
        user_id=s["u_staff1"].id,
        user_email=s["u_staff1"].email,
        user_name="st1",
        role=UserRole.STAFF,
        company_id=s["c"].id,
        company_name=s["c"].name,
        company_code=s["c"].code,
        company_status=CompanyStatus.ACTIVE,
        branch_id=s["b1"].id,
        branch_name="B1",
        branch_code="B1",
        permissions={INVOICE_SALES_EDIT, INVOICE_SALES_DISCARD, DOCUMENT_VIEW_OWN},
        rbac_mode="enforced",
        dynamic_role_code="STAFF",
        dynamic_branch_ids=(s["b1"].id,),
    )
    edited = update_sales_invoice(db, ctx_staff, own_draft.id, SalesInvoiceDraftUpdate(notes="own-edit"))
    assert edited.notes == "own-edit"
    discard_sales_invoice(db, ctx_staff, own_draft.id)

    # 2. ADMIN with INVOICE_SALES_MANAGE_ALL_DRAFTS but WITHOUT INVOICE_SALES_EDIT cannot edit
    other_draft = _mk_inv(s["u_staff1"], "draft")
    db.commit()
    ctx_no_edit = AuthContext(
        user_id=s["u_admin"].id,
        user_email=s["u_admin"].email,
        user_name="adm",
        role=UserRole.ADMIN,
        company_id=s["c"].id,
        company_name=s["c"].name,
        company_code=s["c"].code,
        company_status=CompanyStatus.ACTIVE,
        branch_id=s["b1"].id,
        branch_name="B1",
        branch_code="B1",
        permissions={INVOICE_SALES_MANAGE_ALL_DRAFTS, DOCUMENT_VIEW_BRANCH},
        rbac_mode="enforced",
        dynamic_role_code="ADMIN",
        dynamic_branch_ids=(s["b1"].id,),
    )
    with pytest.raises(HTTPException) as exc_no_edit:
        update_sales_invoice(db, ctx_no_edit, other_draft.id, SalesInvoiceDraftUpdate(notes="no-edit-perm"))
    assert exc_no_edit.value.status_code == 403

    # 3. Issued/approved invoice immutability remains enforced
    ctx_ga = AuthContext(
        user_id=s["u_ga"].id,
        user_email=s["u_ga"].email,
        user_name="ga",
        role=UserRole.GLOBAL_ADMIN,
        company_id=s["c"].id,
        company_name=s["c"].name,
        company_code=s["c"].code,
        company_status=CompanyStatus.ACTIVE,
        branch_id=s["b1"].id,
        branch_name="B1",
        branch_code="B1",
        permissions={INVOICE_SALES_EDIT, INVOICE_SALES_DISCARD, INVOICE_SALES_MANAGE_ALL_DRAFTS, DOCUMENT_VIEW_COMPANY},
        rbac_mode="enforced",
        dynamic_role_code="GLOBAL_ADMIN",
        dynamic_branch_ids=(),
    )
    with pytest.raises(HTTPException) as exc_imm1:
        update_sales_invoice(db, ctx_ga, approved_inv.id, SalesInvoiceDraftUpdate(notes="mutate-approved"))
    assert exc_imm1.value.status_code == 400
    with pytest.raises(HTTPException) as exc_imm2:
        discard_sales_invoice(db, ctx_ga, approved_inv.id)
    assert exc_imm2.value.status_code == 400

    # 4. DB enforces at most one active UserRoleAssignment per user
    db.add(
        UserRoleAssignment(
            company_id=s["c"].id,
            user_id=s["u_staff1"].id,
            role_id=s["roles"]["ADMIN"].id,
            role="ADMIN",
            scope_type="branch",
            scope_id=s["b1"].id,
            status="active",
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    # 5. Invitation acceptance creates single active UserRoleAssignment with non-null role_id
    ctx_ga_inv = AuthContext(
        user_id=s["u_ga"].id,
        user_email=s["u_ga"].email,
        user_name="ga",
        role=UserRole.GLOBAL_ADMIN,
        company_id=s["c"].id,
        company_name=s["c"].name,
        company_code=s["c"].code,
        company_status=CompanyStatus.ACTIVE,
        branch_id=s["b1"].id,
        branch_name="B1",
        branch_code="B1",
        permissions={"user.invite"},
        rbac_mode="enforced",
        dynamic_role_code="GLOBAL_ADMIN",
        dynamic_branch_ids=(),
    )
    _, raw_tok = InvitationService.create_invitation(
        db, ctx_ga_inv, f"accepted_{suffix}@test.local", s["b1"].id, UserRole.STAFF
    )
    accepted_user = InvitationService.accept_invitation(db, raw_tok, "Accepted User", "StrongPass@123")
    active_uras = (
        db.query(UserRoleAssignment)
        .filter(UserRoleAssignment.user_id == accepted_user.id, UserRoleAssignment.status == "active")
        .all()
    )
    assert len(active_uras) == 1
    assert active_uras[0].role_id is not None
