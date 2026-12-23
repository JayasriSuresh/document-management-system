"""
Phase 1 Security, Tenant Isolation, and Test Database Safety Tests.

Tests run against FastAPI TestClient with dependency overrides and isolated
in-memory stubs—never connecting to or mutating the configured dev database.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock
import pytest
from fastapi import HTTPException

from app.main import app
from app.auth import create_access_token
from app.auth import dependencies as auth_deps
from app.context import AuthContext
from app.database import get_db
from app.auth.permissions import (
    AI_SETTINGS_MANAGE,
    AI_SETTINGS_VIEW,
    CUSTOMER_MANAGE,
    CUSTOMER_VIEW,
    DOCUMENT_MOVE_FOLDER,
    DOCUMENT_VIEW_BRANCH,
    GST_REGISTRATION_VIEW,
    INVOICE_SALES_APPROVE,
    INVOICE_SALES_CANCEL,
    INVOICE_SALES_CREATE,
    INVOICE_SALES_SUBMIT,
    INVOICE_SALES_VIEW,
    ROLE_ASSIGN,
    ROLE_REVOKE,
    ROLE_VIEW,
    TEMPLATE_DELETE,
    TEMPLATE_PUBLISH,
    TEMPLATE_UPDATE,
    TEMPLATE_VIEW,
)
from app.models import CompanyStatus, UserRole
from app.services import rbac_service, invoice_issuance
from app.services.rbac_service import RbacService
from tests.db_safety import validate_test_database_url


def _bearer_headers(user_id: int = 10) -> dict[str, str]:
    token = create_access_token({"sub": str(user_id), "token_version": 1, "identity_type": "user"})
    return {"Authorization": f"Bearer {token}"}


def _make_ctx(
    *,
    user_id: int = 10,
    company_id: int = 100,
    branch_id: int | None = 1,
    assigned_branch_ids: set[int] | None = None,
    role: UserRole = UserRole.ADMIN,
    permissions: set[str] | None = None,
    is_global_admin: bool = False,
    rbac_mode: str = "enforced",
) -> AuthContext:
    branches = tuple(sorted(assigned_branch_ids)) if assigned_branch_ids is not None else ((branch_id,) if branch_id else ())
    dynamic_code = "GLOBAL_ADMIN" if is_global_admin else role.value
    return AuthContext(
        user_id=user_id,
        user_email=f"user{user_id}@example.com",
        user_name=f"User {user_id}",
        role=role,
        company_id=company_id,
        company_name="Test Corp",
        company_code="TEST",
        company_status=CompanyStatus.ACTIVE,
        branch_id=branch_id or 0,
        branch_name=f"Branch {branch_id or 0}",
        branch_code=f"BR{branch_id or 0}",
        permissions=set(permissions or set()),
        rbac_mode=rbac_mode,
        dynamic_role_code=dynamic_code,
        dynamic_branch_ids=branches,
    )


class _QueryStub:
    def __init__(self, first_obj=None, all_objs=None, count_val=0):
        self._first = first_obj
        self._all = list(all_objs) if all_objs is not None else ([] if first_obj is None else [first_obj])
        self._count = count_val

    def filter(self, *args, **kwargs):
        return self

    def join(self, *args, **kwargs):
        return self

    def outerjoin(self, *args, **kwargs):
        return self

    def options(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def with_for_update(self, *args, **kwargs):
        return self

    def offset(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def first(self):
        return self._first

    def one(self):
        return self._first

    def all(self):
        return list(self._all)

    def count(self):
        return self._count

    def scalar(self):
        return self._count

    def update(self, *args, **kwargs):
        return 0

    def delete(self, *args, **kwargs):
        return 0


# ---------------------------------------------------------------------------
# F-02: Fail-closed test database safety guard
# ---------------------------------------------------------------------------

def test_db_safety_rejects_missing_or_app_database_url():
    app_url = "postgresql+psycopg2://postgres:secret@localhost:5432/dms_dev"

    with pytest.raises(RuntimeError, match="TEST_DATABASE_URL must be explicitly set"):
        validate_test_database_url(None, app_url)

    with pytest.raises(RuntimeError, match="TEST_DATABASE_URL must be explicitly set"):
        validate_test_database_url("   ", app_url)

    with pytest.raises(RuntimeError, match="same database as settings.DATABASE_URL"):
        validate_test_database_url(app_url, app_url)

    with pytest.raises(RuntimeError, match="non-test database"):
        validate_test_database_url("postgresql+psycopg2://postgres:secret@localhost:5432/dms_prod", app_url)

    assert validate_test_database_url(
        "postgresql+psycopg2://postgres:secret@localhost:5432/dms_test",
        app_url,
    ).endswith("/dms_test")
    assert validate_test_database_url("sqlite:///:memory:", app_url) == "sqlite:///:memory:"


# ---------------------------------------------------------------------------
# F-01: Branch Admin cross-branch role assignment & revocation
# ---------------------------------------------------------------------------

def test_branch_admin_cannot_assign_or_revoke_outside_branch_or_escalate(monkeypatch):
    monkeypatch.setattr(rbac_service.audit, "record_event", lambda *args, **kwargs: None)
    company_obj = SimpleNamespace(id=100, rbac_mode="enforced", status="active")
    target_user = SimpleNamespace(id=22, company_id=100, branch_id=2, role=UserRole.STAFF, is_global_admin=False, status="active")
    branch_obj_1 = SimpleNamespace(id=1, company_id=100, name="Branch 1", status="active")
    branch_obj_2 = SimpleNamespace(id=2, company_id=100, name="Branch 2", status="active")
    branch_role = SimpleNamespace(
        id=5,
        company_id=100,
        branch_id=2,
        owner_branch_id=2,
        scope_type="branch",
        requires_single_branch=False,
        version=1,
        code="BRANCH_REVIEWER",
        name="Branch Reviewer",
        owner_type="branch",
        status="active",
        is_system_role=False,
        is_active=True,
    )
    company_role = SimpleNamespace(
        id=6,
        company_id=100,
        branch_id=None,
        owner_branch_id=None,
        scope_type="company",
        requires_single_branch=False,
        version=1,
        code="COMPANY_AUDITOR",
        name="Company Auditor",
        owner_type="company",
        status="active",
        is_system_role=False,
        is_active=True,
    )
    assignment = SimpleNamespace(
        id=99,
        user_id=22,
        company_id=100,
        role="STAFF",
        role_id=5,
        company_role_id=5,
        branch_id=2,
        scope_type="branch",
        scope_id=2,
        status="active",
        is_active=True,
        is_primary=True,
    )

    def _make_db(role_obj, user_obj=target_user, branch_obj=branch_obj_2, role_perm="document.view_branch", assign_obj=assignment):
        db = MagicMock()
        def _query(model):
            name = getattr(model, "__name__", "")
            if name == "Company":
                return _QueryStub(first_obj=company_obj)
            if name == "User":
                return _QueryStub(first_obj=user_obj)
            if name == "Branch":
                return _QueryStub(first_obj=branch_obj, all_objs=[branch_obj])
            if name == "CompanyRole":
                return _QueryStub(first_obj=role_obj)
            if name == "CompanyRoleVersion":
                return _QueryStub(first_obj=SimpleNamespace(version=1, permissions_json=[role_perm]))
            if name == "CompanyAdminPolicy":
                return _QueryStub(all_objs=[SimpleNamespace(permission_code=role_perm, can_delegate=True, max_delegatable_scope="company")])
            if name == "UserRoleAssignment":
                return _QueryStub(first_obj=assign_obj, all_objs=[assign_obj])
            if name == "CompanyRolePermission":
                return _QueryStub(all_objs=[SimpleNamespace(permission_key=role_perm, allowed=True)])
            return _QueryStub()
        db.query.side_effect = _query
        return db

    # 1. Cross-branch assignment rejected
    with pytest.raises(HTTPException) as exc:
        RbacService.assign_or_replace_user_role(
            _make_db(branch_role),
            company_id=100,
            actor_user_id=10,
            target_user_id=22,
            role_id=5,
            branch_ids=[2],
            primary_branch_id=2,
            reason="cross-branch test",
            actor_is_global_admin=False,
            actor_branch_ids={1},
            actor_permissions={"document.view_branch", ROLE_ASSIGN},
            auto_commit=False,
        )
    assert exc.value.status_code == 403

    # 2. Company-wide role assignment by Branch Admin rejected
    with pytest.raises(HTTPException) as exc_comp:
        RbacService.assign_or_replace_user_role(
            _make_db(company_role),
            company_id=100,
            actor_user_id=10,
            target_user_id=22,
            role_id=6,
            branch_ids=[1],
            primary_branch_id=1,
            reason="company role test",
            actor_is_global_admin=False,
            actor_branch_ids={1},
            actor_permissions={"document.view_branch", ROLE_ASSIGN},
            auto_commit=False,
        )
    assert exc_comp.value.status_code == 403

    # 3. Privilege escalation (role has permission actor lacks) rejected even in own branch
    same_branch_user = SimpleNamespace(id=21, company_id=100, branch_id=1, role=UserRole.STAFF, is_global_admin=False, status="active", token_version=1)
    same_branch_role = SimpleNamespace(
        id=7,
        company_id=100,
        branch_id=1,
        owner_branch_id=1,
        scope_type="branch",
        requires_single_branch=False,
        version=1,
        code="SUPER_ROLE",
        name="Super Role",
        owner_type="branch",
        status="active",
        is_system_role=False,
        is_active=True,
    )

    with pytest.raises(HTTPException) as exc_esc:
        RbacService.assign_or_replace_user_role(
            _make_db(same_branch_role, user_obj=same_branch_user, branch_obj=branch_obj_1, role_perm="company.manage"),
            company_id=100,
            actor_user_id=10,
            target_user_id=21,
            role_id=7,
            branch_ids=[1],
            primary_branch_id=1,
            reason="escalation test",
            actor_is_global_admin=False,
            actor_branch_ids={1},
            actor_permissions={"document.view_branch", ROLE_ASSIGN},
            auto_commit=False,
        )
    assert exc_esc.value.status_code == 403

    # 4. Cross-branch revocation rejected
    with pytest.raises(HTTPException) as exc_rev:
        RbacService.revoke_user_role(
            _make_db(branch_role),
            company_id=100,
            actor_user_id=10,
            target_user_id=22,
            reason="cross-branch revoke",
            actor_is_global_admin=False,
            actor_branch_ids={1},
            auto_commit=False,
        )
    assert exc_rev.value.status_code == 403

    # 5. Same-branch UPLOADER assignment & revocation succeeds for Branch Admin
    uploader_role = SimpleNamespace(
        id=8,
        company_id=100,
        branch_id=None,
        owner_branch_id=None,
        scope_type="branch",
        requires_single_branch=True,
        version=1,
        code="UPLOADER",
        name="Document Uploader",
        owner_type="system",
        status="active",
        is_system_role=True,
        is_active=True,
    )
    same_branch_assignment = SimpleNamespace(
        id=100, user_id=21, company_id=100, role="UPLOADER", role_id=8, company_role_id=8, branch_id=1, scope_type="branch", scope_id=1, status="active", is_active=True, is_primary=True
    )
    valid_db = _make_db(uploader_role, user_obj=same_branch_user, branch_obj=branch_obj_1, role_perm="document.upload_submit", assign_obj=same_branch_assignment)

    assigned = RbacService.assign_or_replace_user_role(
        valid_db,
        company_id=100,
        actor_user_id=10,
        target_user_id=21,
        role_id=8,
        branch_ids=[1],
        primary_branch_id=1,
        reason="valid assign",
        actor_is_global_admin=False,
        actor_branch_ids={1},
        actor_permissions={"document.view_branch", ROLE_ASSIGN},
        auto_commit=False,
    )
    assert assigned.user_id == 21
    RbacService.revoke_user_role(
        valid_db,
        company_id=100,
        actor_user_id=10,
        target_user_id=21,
        reason="valid revoke",
        actor_is_global_admin=False,
        actor_branch_ids={1},
        auto_commit=False,
    )


def test_role_list_and_company_admin_scope(monkeypatch):
    monkeypatch.setattr(RbacService, "ensure_company_system_roles", lambda *args, **kwargs: {})
    recorded_filters = []

    class _CapturingQuery(_QueryStub):
        def filter(self, *args, **kwargs):
            recorded_filters.extend(str(a) for a in args)
            return self

    db = MagicMock()
    db.query.side_effect = lambda m: _CapturingQuery(all_objs=[]) if getattr(m, "__name__", "") == "CompanyRole" else _QueryStub(count_val=0)

    RbacService.list_company_roles(
        db,
        100,
        actor_is_global_admin=False,
        actor_branch_ids={1},
    )
    assert any("branch_id" in f for f in recorded_filters)

    recorded_filters.clear()
    RbacService.list_company_roles(
        db,
        100,
        actor_is_global_admin=True,
        actor_branch_ids=set(),
    )
    assert not any("branch_id IN" in f for f in recorded_filters)


# ---------------------------------------------------------------------------
# F-03: Sales invoice submission & cancellation branch/ownership auth
# ---------------------------------------------------------------------------

def test_sales_invoice_submit_and_cancel_branch_and_ownership(monkeypatch):
    monkeypatch.setattr(invoice_issuance.audit, "record_event", lambda **kwargs: None)

    other_branch_invoice = SimpleNamespace(
        id=501,
        company_id=100,
        branch_id=2,
        kind="generated",
        status="draft",
        created_by=10,
        invoice_number="DRAFT-501",
        deleted_at=None,
    )
    same_branch_other_owner_draft = SimpleNamespace(
        id=502,
        company_id=100,
        branch_id=1,
        kind="generated",
        status="draft",
        created_by=99,
        invoice_number="DRAFT-502",
        deleted_at=None,
    )
    same_branch_approved = SimpleNamespace(
        id=503,
        company_id=100,
        branch_id=1,
        kind="generated",
        status="approved",
        created_by=10,
        invoice_number="INV-0503",
        deleted_at=None,
        cancelled_at=None,
        cancelled_by=None,
        cancellation_reason=None,
        audit_note=None,
        notes=None,
        sales_detail=None,
    )

    def _db_for(inv):
        db = MagicMock()
        db.query.return_value = _QueryStub(first_obj=inv)
        return db

    branch1_staff = _make_ctx(
        user_id=10,
        branch_id=1,
        role=UserRole.STAFF,
        permissions={INVOICE_SALES_VIEW, INVOICE_SALES_SUBMIT, INVOICE_SALES_CANCEL},
    )

    # Cross-branch submit -> 403/404 (DocumentAccessPolicy hides cross-branch existence with 404)
    with pytest.raises(HTTPException) as exc_sub:
        invoice_issuance.submit_sales_invoice_for_approval(_db_for(other_branch_invoice), branch1_staff, 501)
    assert exc_sub.value.status_code in (403, 404)

    # Non-owner draft submit without INVOICE_SALES_MANAGE_ALL_DRAFTS -> 403/404
    with pytest.raises(HTTPException) as exc_own:
        invoice_issuance.submit_sales_invoice_for_approval(_db_for(same_branch_other_owner_draft), branch1_staff, 502)
    assert exc_own.value.status_code in (403, 404)

    # Cross-branch cancel -> 403/404
    other_branch_approved = SimpleNamespace(**{**same_branch_approved.__dict__, "branch_id": 2})
    with pytest.raises(HTTPException) as exc_can:
        invoice_issuance.cancel_sales_invoice(_db_for(other_branch_approved), branch1_staff, 503, reason="test")
    assert exc_can.value.status_code in (403, 404)

    # Same-branch cancel with branch-scoped permission -> succeeds
    branch1_admin = _make_ctx(
        user_id=10,
        branch_id=1,
        role=UserRole.ADMIN,
        permissions={DOCUMENT_VIEW_BRANCH, INVOICE_SALES_VIEW, INVOICE_SALES_CANCEL},
    )
    res = invoice_issuance.cancel_sales_invoice(_db_for(same_branch_approved), branch1_admin, 503, reason="Duplicate")
    assert res.status == "cancelled"


# ---------------------------------------------------------------------------
# F-04: Extraction template cross-branch & company-wide mutation auth
# ---------------------------------------------------------------------------

def test_template_mutation_enforces_branch_and_company_admin_scope(client, monkeypatch):
    company_wide_tpl = SimpleNamespace(
        id=701,
        company_id=100,
        branch_id=None,
        name="Company GST",
        kind="company_custom",
        description="",
        document_type="tax_invoice",
        status="active",
        scope="company",
        owner_type="company",
        current_version=1,
        is_active=True,
        is_system=False,
        created_by=1,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    branch2_tpl = SimpleNamespace(
        id=702,
        company_id=100,
        branch_id=2,
        name="Branch 2 GST",
        document_type="tax_invoice",
        is_active=True,
    )

    def _override_db_for(tpl):
        db = MagicMock()
        def _query(model):
            if getattr(model, "__name__", "") == "TemplateVersion":
                return _QueryStub(first_obj=None, count_val=1)
            return _QueryStub(first_obj=tpl)
        db.query.side_effect = _query
        return db

    branch1_admin = _make_ctx(
        user_id=10,
        branch_id=1,
        role=UserRole.ADMIN,
        permissions={TEMPLATE_VIEW, TEMPLATE_UPDATE, TEMPLATE_DELETE, TEMPLATE_PUBLISH},
        is_global_admin=False,
    )
    global_admin = _make_ctx(
        user_id=1,
        branch_id=None,
        role=UserRole.GLOBAL_ADMIN,
        permissions={TEMPLATE_VIEW, TEMPLATE_UPDATE, TEMPLATE_DELETE, TEMPLATE_PUBLISH},
        is_global_admin=True,
    )

    active_ctx = {"ctx": branch1_admin}
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda db, payload: active_ctx["ctx"])
    headers = _bearer_headers(10)

    try:
        app.dependency_overrides[get_db] = lambda: _override_db_for(company_wide_tpl)
        r1 = client.put("/api/company/templates/701", json={"name": "Hijacked"}, headers=headers)
        assert r1.status_code == 403

        r2 = client.delete("/api/company/templates/701", headers=headers)
        assert r2.status_code == 403

        app.dependency_overrides[get_db] = lambda: _override_db_for(branch2_tpl)
        r3 = client.post("/api/company/templates/702/versions", json={"schema_json": {}, "validation_rules": []}, headers=headers)
        assert r3.status_code == 403

        r4 = client.post("/api/company/templates/702/versions/1/publish", headers=headers)
        assert r4.status_code == 403

        # Global admin can mutate company-wide template
        active_ctx["ctx"] = global_admin
        app.dependency_overrides[get_db] = lambda: _override_db_for(company_wide_tpl)
        r5 = client.put("/api/company/templates/701", json={"name": "Updated Company GST"}, headers=_bearer_headers(1))
        assert r5.status_code == 200
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# F-05: Branch AI config & company AI request authorization
# ---------------------------------------------------------------------------

def test_ai_branch_config_and_company_request_authorization(client, monkeypatch):
    branch1_admin = _make_ctx(
        user_id=10,
        branch_id=1,
        role=UserRole.ADMIN,
        permissions={AI_SETTINGS_VIEW},
        is_global_admin=False,
    )
    branch2 = SimpleNamespace(id=2, company_id=100, name="Branch 2")

    def _override_db():
        db = MagicMock()
        db.query.return_value = _QueryStub(first_obj=branch2)
        return db

    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda db, payload: branch1_admin)
    headers = _bearer_headers(10)

    try:
        app.dependency_overrides[get_db] = _override_db

        # Cross-branch AI config read/write/test -> 403
        assert client.get("/api/company/branches/2/ai/config", headers=headers).status_code == 403
        assert client.put(
            "/api/company/branches/2/ai/config",
            json={"operation_type": "ocr", "model_id": 1},
            headers=headers,
        ).status_code == 403
        assert client.post(
            "/api/company/branches/2/ai/test-connection",
            json={"provider_key": "gemini", "model": "gemini-2.5-flash"},
            headers=headers,
        ).status_code == 403

        # Company AI model request & cancel without AI_SETTINGS_MANAGE -> 403
        assert client.post(
            "/api/company/ai/requests",
            json={"requested_model_id": 1, "reason": "need model"},
            headers=headers,
        ).status_code == 403
        assert client.post("/api/company/ai/requests/1/cancel", headers=headers).status_code == 403
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# F-15: Permission enforcement in customers, gst_registrations, invoices, sales_invoices
# ---------------------------------------------------------------------------

def test_permission_enforcement_across_previously_bypassed_routes(client, monkeypatch):
    no_perm_staff = _make_ctx(
        user_id=30,
        branch_id=1,
        role=UserRole.STAFF,
        permissions=set(),
        rbac_mode="enforced",
    )
    implied_customer_manager = _make_ctx(
        user_id=31,
        branch_id=1,
        role=UserRole.STAFF,
        permissions={CUSTOMER_MANAGE},  # implies CUSTOMER_VIEW
        rbac_mode="enforced",
    )

    def _empty_db():
        db = MagicMock()
        db.query.return_value = _QueryStub(first_obj=None, all_objs=[])
        return db

    active_ctx = {"ctx": no_perm_staff}
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda db, payload: active_ctx["ctx"])

    try:
        app.dependency_overrides[get_db] = _empty_db
        headers = _bearer_headers(30)

        assert client.get("/api/customers", headers=headers).status_code == 403
        assert client.get("/api/gst-registrations", headers=headers).status_code == 403
        assert client.post("/api/invoices/move", json={"invoice_ids": [1], "folder_id": 2}, headers=headers).status_code == 403
        assert client.post("/api/sales-invoices/1/submit", headers=headers).status_code == 403

        # Implied permission check: CUSTOMER_MANAGE implies CUSTOMER_VIEW
        active_ctx["ctx"] = implied_customer_manager
        assert client.get("/api/customers", headers=_bearer_headers(31)).status_code == 200
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# Phase 1 Follow-up: Branch Admin RBAC privilege escalation & dedicated workflows
# ---------------------------------------------------------------------------

def test_branch_admin_blocked_from_company_rbac_escalation_and_non_uploader_revoke(client, monkeypatch):
    monkeypatch.setattr(rbac_service.audit, "record", lambda *args, **kwargs: None)
    monkeypatch.setattr(rbac_service, "bump_user_authz_version", lambda *args, **kwargs: None)

    company_obj = SimpleNamespace(id=100, rbac_mode="enforced", status="active", rbac_writes_frozen=False)
    branch1 = SimpleNamespace(id=1, company_id=100, name="Branch 1", status="active")
    target_user = SimpleNamespace(
        id=21, company_id=100, branch_id=1, role=UserRole.STAFF, is_global_admin=False, status="active", token_version=1
    )
    admin_role = SimpleNamespace(
        id=2, company_id=100, branch_id=None, owner_branch_id=None, scope_type="branch",
        requires_single_branch=False, version=1, code="ADMIN", name="Branch Admin",
        owner_type="system", status="active", is_system_role=True, is_active=True,
    )
    custom_role = SimpleNamespace(
        id=9, company_id=100, branch_id=1, owner_branch_id=1, scope_type="branch",
        requires_single_branch=False, version=1, code="CUSTOM_BRANCH_REVIEWER", name="Custom Reviewer",
        owner_type="branch", status="active", is_system_role=False, is_active=True,
    )
    staff_assignment = SimpleNamespace(
        id=201, user_id=21, company_id=100, role="STAFF", role_id=3, company_role_id=3,
        branch_id=1, scope_type="branch", scope_id=1, status="active", is_active=True, is_primary=True,
    )
    custom_assignment = SimpleNamespace(
        id=202, user_id=21, company_id=100, role="CUSTOM_BRANCH_REVIEWER", role_id=9, company_role_id=9,
        branch_id=1, scope_type="branch", scope_id=1, status="active", is_active=True, is_primary=True,
    )

    state = {"role": admin_role, "assignment": staff_assignment}

    def _override_db():
        db = MagicMock()
        def _query(model):
            name = getattr(model, "__name__", "")
            if name == "Company":
                return _QueryStub(first_obj=company_obj)
            if name == "User":
                return _QueryStub(first_obj=target_user)
            if name == "Branch":
                return _QueryStub(first_obj=branch1, all_objs=[branch1])
            if name == "UserBranchAssignment":
                return _QueryStub(all_objs=[(1,)])
            if name == "CompanyRole":
                return _QueryStub(first_obj=state["role"])
            if name == "CompanyRoleVersion":
                return _QueryStub(first_obj=SimpleNamespace(version=1, permissions_json=["document.view_branch"]))
            if name == "CompanyAdminPolicy":
                return _QueryStub(all_objs=[SimpleNamespace(permission_code="document.view_branch", can_delegate=True, max_delegatable_scope="company")])
            if name == "UserRoleAssignment":
                return _QueryStub(first_obj=state["assignment"], all_objs=[state["assignment"]])
            return _QueryStub()
        db.query.side_effect = _query
        return db

    branch1_admin = _make_ctx(
        user_id=10,
        branch_id=1,
        role=UserRole.ADMIN,
        permissions={ROLE_VIEW, ROLE_ASSIGN, ROLE_REVOKE, "document.view_branch"},
        is_global_admin=False,
    )
    global_admin = _make_ctx(
        user_id=1,
        branch_id=None,
        role=UserRole.GLOBAL_ADMIN,
        permissions={ROLE_VIEW, ROLE_ASSIGN, ROLE_REVOKE, "document.view_company"},
        is_global_admin=True,
    )

    active_ctx = {"ctx": branch1_admin}
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda db, payload: active_ctx["ctx"])

    db_inst = _override_db()
    try:
        app.dependency_overrides[get_db] = lambda: db_inst

        # 1. Branch Admin cannot assign system ADMIN via company role endpoint
        state["role"] = admin_role
        r_admin = client.put(
            "/api/company/rbac/users/21/role",
            json={"role_id": 2, "branch_ids": [1], "primary_branch_id": 1, "reason": "promote"},
            headers=_bearer_headers(10),
        )
        assert r_admin.status_code == 403
        assert db_inst.add.call_count == 0

        # 2. Branch Admin cannot assign custom role via company role endpoint
        state["role"] = custom_role
        r_custom = client.put(
            "/api/company/rbac/users/21/role",
            json={"role_id": 9, "branch_ids": [1], "primary_branch_id": 1, "reason": "custom"},
            headers=_bearer_headers(10),
        )
        assert r_custom.status_code == 403
        assert db_inst.add.call_count == 0

        # 3. Branch Admin cannot revoke STAFF via company revoke endpoint
        state["assignment"] = staff_assignment
        r_rev_staff = client.post(
            "/api/company/rbac/users/21/revoke",
            json={"reason": "revoke staff"},
            headers=_bearer_headers(10),
        )
        assert r_rev_staff.status_code == 403
        assert staff_assignment.status == "active"

        # 4. Branch Admin cannot revoke custom role via company revoke endpoint
        state["assignment"] = custom_assignment
        r_rev_custom = client.post(
            "/api/company/rbac/users/21/revoke",
            json={"reason": "revoke custom"},
            headers=_bearer_headers(10),
        )
        assert r_rev_custom.status_code == 403
        assert custom_assignment.status == "active"

        # 5. Company Admin (GLOBAL_ADMIN) retains legitimate company role assignment & revocation
        active_ctx["ctx"] = global_admin
        state["role"] = custom_role
        state["assignment"] = staff_assignment
        r_ga_assign = client.put(
            "/api/company/rbac/users/21/role",
            json={"role_id": 9, "branch_ids": [1], "primary_branch_id": 1, "reason": "ga assign"},
            headers=_bearer_headers(1),
        )
        assert r_ga_assign.status_code == 200

        state["assignment"] = custom_assignment
        r_ga_revoke = client.post(
            "/api/company/rbac/users/21/revoke",
            json={"reason": "ga revoke"},
            headers=_bearer_headers(1),
        )
        assert r_ga_revoke.status_code == 200
        assert custom_assignment.status == "revoked"
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_branch_admin_dedicated_uploader_and_staff_workflows(client, monkeypatch):
    monkeypatch.setattr(RbacService, "ensure_company_system_roles", lambda *args, **kwargs: {})
    monkeypatch.setattr(rbac_service.audit, "record", lambda *args, **kwargs: None)
    monkeypatch.setattr(rbac_service, "bump_user_authz_version", lambda *args, **kwargs: None)

    company_obj = SimpleNamespace(id=100, rbac_mode="enforced", status="active", rbac_writes_frozen=False)
    branch1 = SimpleNamespace(id=1, company_id=100, name="Branch 1", status="active")
    user_br1 = SimpleNamespace(
        id=21, company_id=100, branch_id=1, role=UserRole.UPLOADER, is_global_admin=False, status="active", token_version=1
    )
    user_br2 = SimpleNamespace(
        id=22, company_id=100, branch_id=2, role=UserRole.UPLOADER, is_global_admin=False, status="active", token_version=1
    )
    uploader_role = SimpleNamespace(
        id=8, company_id=100, branch_id=None, owner_branch_id=None, scope_type="branch",
        requires_single_branch=True, version=1, code="UPLOADER", name="Document Uploader",
        owner_type="system", status="active", is_system_role=True, is_active=True,
    )
    staff_role = SimpleNamespace(
        id=3, company_id=100, branch_id=None, owner_branch_id=None, scope_type="branch",
        requires_single_branch=True, version=1, code="STAFF", name="Branch Staff",
        owner_type="system", status="active", is_system_role=True, is_active=True,
    )
    uploader_ura = SimpleNamespace(
        id=301, user_id=21, company_id=100, role="UPLOADER", role_id=8, company_role_id=8,
        branch_id=1, scope_type="branch", scope_id=1, status="active", is_active=True, is_primary=True,
    )

    state = {"user": user_br1, "user_branch": 1, "role": uploader_role, "ura": uploader_ura}

    def _override_db():
        db = MagicMock()
        def _query(model):
            name = getattr(model, "__name__", "")
            if name == "Company":
                return _QueryStub(first_obj=company_obj)
            if name == "User":
                return _QueryStub(first_obj=state["user"])
            if name == "Branch":
                return _QueryStub(first_obj=branch1, all_objs=[branch1])
            if name == "UserBranchAssignment":
                return _QueryStub(all_objs=[(state["user_branch"],)])
            if name == "CompanyRole":
                return _QueryStub(first_obj=state["role"])
            if name == "CompanyRoleVersion":
                return _QueryStub(first_obj=SimpleNamespace(version=1, permissions_json=["document.upload_submit"]))
            if name == "UserRoleAssignment":
                return _QueryStub(first_obj=state["ura"], all_objs=[state["ura"]])
            return _QueryStub()
        db.query.side_effect = _query
        return db

    branch1_admin = _make_ctx(
        user_id=10,
        branch_id=1,
        role=UserRole.ADMIN,
        permissions={ROLE_ASSIGN, ROLE_REVOKE, "document.view_branch"},
        is_global_admin=False,
    )
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda db, payload: branch1_admin)
    headers = _bearer_headers(10)
    db_inst = _override_db()

    try:
        app.dependency_overrides[get_db] = lambda: db_inst

        # 1. Assign UPLOADER via dedicated branch endpoint -> 200
        state["role"] = uploader_role
        r_up = client.put(
            "/api/branch/rbac/users/21/uploader",
            json={"branch_id": 1, "reason": "assign uploader"},
            headers=headers,
        )
        assert r_up.status_code == 200

        # 2. Assign STAFF via dedicated branch standard-role endpoint -> 200
        state["role"] = staff_role
        r_st = client.put(
            "/api/branch/rbac/users/21/standard-role",
            json={"branch_id": 1, "role": "STAFF", "reason": "assign staff"},
            headers=headers,
        )
        assert r_st.status_code == 200

        # 3. Revoke UPLOADER via dedicated branch uploader/revoke endpoint -> 200
        uploader_ura.status = "active"
        r_rev = client.post(
            "/api/branch/rbac/users/21/uploader/revoke",
            json={"reason": "revoke uploader"},
            headers=headers,
        )
        assert r_rev.status_code == 200
        assert uploader_ura.status == "revoked"

        # 4. Cross-branch user modification via dedicated branch endpoint -> 403
        state["user"] = user_br2
        state["user_branch"] = 2
        adds_before = db_inst.add.call_count
        r_cross = client.put(
            "/api/branch/rbac/users/22/uploader",
            json={"branch_id": 2, "reason": "cross branch"},
            headers=headers,
        )
        assert r_cross.status_code == 403
        assert db_inst.add.call_count == adds_before
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_rbac_modes_enforced_shadow_legacy(client, monkeypatch):
    def _empty_db():
        db = MagicMock()
        db.query.return_value = _QueryStub(first_obj=None, all_objs=[])
        return db

    active_ctx = {"ctx": None}
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda db, payload: active_ctx["ctx"])

    try:
        app.dependency_overrides[get_db] = _empty_db

        # Enforced: missing permission denied even for ADMIN
        active_ctx["ctx"] = _make_ctx(
            user_id=10, branch_id=1, role=UserRole.ADMIN, permissions=set(), rbac_mode="enforced"
        )
        assert client.get("/api/customers", headers=_bearer_headers(10)).status_code == 403

        # Legacy: ADMIN holds CUSTOMER_VIEW via ROLE_ADMIN
        active_ctx["ctx"] = _make_ctx(
            user_id=10, branch_id=1, role=UserRole.ADMIN, permissions={CUSTOMER_VIEW}, rbac_mode="legacy"
        )
        assert client.get("/api/customers", headers=_bearer_headers(10)).status_code == 200

        # Shadow: ADMIN with legacy permission allowed, UPLOADER without permission denied
        active_ctx["ctx"] = _make_ctx(
            user_id=10, branch_id=1, role=UserRole.ADMIN, permissions={CUSTOMER_VIEW}, rbac_mode="shadow"
        )
        assert client.get("/api/customers", headers=_bearer_headers(10)).status_code == 200

        active_ctx["ctx"] = _make_ctx(
            user_id=11, branch_id=1, role=UserRole.UPLOADER, permissions=set(), rbac_mode="shadow"
        )
        assert client.get("/api/customers", headers=_bearer_headers(11)).status_code == 403
    finally:
        app.dependency_overrides.pop(get_db, None)
