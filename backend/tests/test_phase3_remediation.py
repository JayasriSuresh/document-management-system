"""
Phase 3 Remediation Tests (F-14, F-17 through F-29).
"""

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
import pytest
from fastapi import HTTPException

from app.main import app
from app.auth import create_access_token
from app.auth import dependencies as auth_deps
from app.auth.permissions import EXTRACTION_EDIT, INVOICE_VIEW, MFA_MANAGE_COMPANY, USER_INVITE
from app.ai.base import AIProviderError, ExtractionResult
from app.ai.resolver import ResolvedAIConfig, ResolvedProviderDetails, resolve_credential, validate_model_availability
from app.ai.service import AIExecutionService
from app.context import AuthContext, MasterAdminContext
from app.database import get_db
from app.models import (
    AIModelCatalogue,
    AIProcessingLog,
    AIUsageLedger,
    AccountStatus,
    Branch,
    Company,
    CompanyStatus,
    PlatformAIProvider,
    PlatformSetting,
    User,
    UserRole,
)
from app.repositories.invoices import InvoiceRepository
from app.routers import company as company_router
from app.routers import mfa as mfa_router
from app.services.mfa_service import DEFAULT_PLATFORM_MFA_POLICY, MfaService
from app.services.storage_manager import StorageManager


class _QueryStub:
    def __init__(self, first_obj=None, all_objs=None, count_val=0):
        self._first = first_obj
        self._all = list(all_objs) if all_objs is not None else ([] if first_obj is None else [first_obj])
        self._count = count_val

    def filter(self, *args, **kwargs):
        return self

    def filter_by(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def with_for_update(self, *args, **kwargs):
        return self

    def first(self):
        return self._first

    def all(self):
        return list(self._all)

    def count(self):
        return self._count

    def scalar(self):
        return self._count

    def delete(self, *args, **kwargs):
        return 0

    def update(self, *args, **kwargs):
        return 0


def _user_ctx(*, user_id=10, company_id=100, branch_id=1, role=UserRole.GLOBAL_ADMIN, permissions=None) -> AuthContext:
    return AuthContext(
        user_id=user_id,
        user_email=f"user{user_id}@example.com",
        user_name=f"User {user_id}",
        role=role,
        company_id=company_id,
        company_name="Test Corp",
        company_code="TEST",
        company_status=CompanyStatus.ACTIVE,
        branch_id=branch_id,
        branch_name=f"Branch {branch_id}",
        branch_code=f"BR{branch_id}",
        permissions=set(permissions or set()),
        rbac_mode="enforced",
        dynamic_role_code=role.value,
        dynamic_branch_ids=(branch_id,),
    )


def _user_headers(user_id=10):
    token = create_access_token({"sub": str(user_id), "token_version": 1, "identity_type": "user"})
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# F-14 & F-26: AI retries, timeouts, fallback, no duplicate billing, AIUsageLedger
# ---------------------------------------------------------------------------

def test_ai_retries_timeout_fallback_and_usage_ledger(monkeypatch):
    monkeypatch.setattr("app.ai.service.get_usd_to_inr_rate", lambda db: 85.0)
    monkeypatch.setattr("app.ai.service.calculate_cost_cents", lambda *a, **kw: 10)

    def _make_cfg(max_retries=2, timeout_seconds=12, with_fallback=False):
        fb = (
            ResolvedProviderDetails(
                provider_key="openai",
                model="gpt-4o-mini",
                api_key="sk-fb",
                credential_source="platform",
                max_retries=0,
                timeout_seconds=timeout_seconds,
            )
            if with_fallback
            else None
        )
        return ResolvedAIConfig(
            company_id=100,
            branch_id=1,
            operation="extraction",
            primary=ResolvedProviderDetails(
                provider_key="gemini",
                model="gemini-2.5-flash",
                api_key="sk-prim",
                credential_source="platform",
                max_retries=max_retries,
                timeout_seconds=timeout_seconds,
            ),
            fallback=fb,
        )

    def _make_db():
        company = SimpleNamespace(id=100, monthly_ai_budget_cents=1000, ai_budget_spent_cents=0, ai_budget_spent_inr=0.0)
        added = []
        db = MagicMock()
        db.query.return_value = _QueryStub(first_obj=company)
        db.add.side_effect = lambda obj: added.append(obj)
        return db, company, added

    # 1. Transient failure (timeout) followed by success on retry; timeout_seconds propagated; 1x billing
    calls = []
    class _TransientAdapter:
        def extract(self, **kwargs):
            calls.append(kwargs["config"])
            if len(calls) == 1:
                raise TimeoutError("timed out")
            return ExtractionResult(
                structured_data={"ok": True},
                raw_text='{"ok": true}',
                provider="gemini",
                model="gemini-2.5-flash",
                tokens_in=100,
                tokens_out=50,
                latency_ms=120,
            )

    monkeypatch.setattr("app.ai.service.resolve_ai_config", lambda *a, **kw: _make_cfg(max_retries=2, timeout_seconds=17))
    monkeypatch.setattr(AIExecutionService, "get_provider_adapter", staticmethod(lambda **kw: _TransientAdapter()))
    db1, comp1, added1 = _make_db()
    res1 = AIExecutionService.extract_document(db1, 100, 1, [b"img"])
    assert res1.is_success is True
    assert len(calls) == 2
    assert calls[0]["timeout_seconds"] == 17
    assert comp1.ai_budget_spent_cents == 10  # billed once, not twice
    ledgers1 = [x for x in added1 if isinstance(x, AIUsageLedger)]
    assert [l.status for l in ledgers1] == ["timeout", "success"]
    assert ledgers1[0].cost_cents == 0

    # 2. Permanent failure does NOT retry, falls back to secondary provider
    calls.clear()
    class _PermPrimaryAdapter:
        def extract(self, **kwargs):
            calls.append("primary")
            raise AIProviderError("AI_INVALID_CREDENTIALS", "bad key", is_retryable=False)

    class _SuccessFallbackAdapter:
        def extract(self, **kwargs):
            calls.append("fallback")
            return ExtractionResult(
                structured_data={"ok": True},
                raw_text='{"ok": true}',
                provider="openai",
                model="gpt-4o-mini",
                tokens_in=50,
                tokens_out=25,
                latency_ms=80,
            )

    monkeypatch.setattr("app.ai.service.resolve_ai_config", lambda *a, **kw: _make_cfg(max_retries=3, with_fallback=True))
    monkeypatch.setattr(
        AIExecutionService,
        "get_provider_adapter",
        staticmethod(lambda **kw: _PermPrimaryAdapter() if kw["provider_key"] == "gemini" else _SuccessFallbackAdapter()),
    )
    db2, comp2, added2 = _make_db()
    res2 = AIExecutionService.extract_document(db2, 100, 1, [b"img"])
    assert res2.provider == "openai"
    assert calls == ["primary", "fallback"]  # primary did NOT retry 4 times
    ledgers2 = [x for x in added2 if isinstance(x, AIUsageLedger)]
    assert [l.status for l in ledgers2] == ["failed", "success"]


# ---------------------------------------------------------------------------
# F-17 & F-18: MFA Policy Contract & Consistent Defaults
# ---------------------------------------------------------------------------

def test_mfa_policy_contract_and_default_consistency(client, monkeypatch):
    ctx = _user_ctx(permissions={MFA_MANAGE_COMPANY})
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda *args, **kwargs: ctx)
    monkeypatch.setattr("app.context._build_auth_context", lambda *args, **kwargs: ctx)

    company = SimpleNamespace(id=100, mfa_required_for_all=False, allow_branch_mfa_control=True)
    plat_state = {"setting": None}

    def _override_db():
        db = MagicMock()
        def _query(model):
            name = getattr(model, "__name__", "")
            if name == "Company":
                return _QueryStub(first_obj=company)
            if name == "PlatformSetting":
                return _QueryStub(first_obj=plat_state["setting"])
            return _QueryStub(first_obj=None)
        db.query.side_effect = _query
        return db

    app.dependency_overrides[get_db] = _override_db
    try:
        # Unset platform policy -> uses DEFAULT_PLATFORM_MFA_POLICY (enforce_all=False)
        r_unset = client.get("/api/company/security/mfa-policy", headers=_user_headers())
        assert r_unset.status_code == 200
        assert r_unset.json()["platform_mfa_enforced"] is False
        assert r_unset.json()["effective_mfa_required"] is False

        # Explicitly enabled platform enforce_all -> platform_mfa_enforced=True & effective_mfa_required=True
        plat_state["setting"] = SimpleNamespace(value={"enforce_all": True})
        r_on = client.get("/api/company/security/mfa-policy", headers=_user_headers())
        assert r_on.status_code == 200
        assert r_on.json()["platform_mfa_enforced"] is True
        assert r_on.json()["effective_mfa_required"] is True
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert DEFAULT_PLATFORM_MFA_POLICY == {
        "enforce_master_admin": False,
        "enforce_company_admin": False,
        "enforce_all": False,
    }


# ---------------------------------------------------------------------------
# F-19: Logo & Avatar Endpoints Require Auth & Tenant Isolation
# ---------------------------------------------------------------------------

def test_logo_and_avatar_require_auth_and_prevent_enumeration(client, monkeypatch):
    # Unauthenticated requests rejected (401)
    assert client.get("/api/company/1/logo").status_code == 401
    assert client.get("/api/auth/avatar/user/1").status_code == 401

    # Query-string bearer tokens MUST be rejected (no ?token= exposure)
    raw_token = create_access_token({"sub": "10", "token_version": 1, "identity_type": "user"})
    assert client.get(f"/api/company/100/logo?token={raw_token}").status_code == 401
    assert client.get(f"/api/auth/avatar/user/10?token={raw_token}").status_code == 401

    ctx = _user_ctx(user_id=10, company_id=100, branch_id=1)
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda *args, **kwargs: ctx)
    monkeypatch.setattr("app.context._build_auth_context", lambda *args, **kwargs: ctx)

    db = MagicMock()
    db.query.return_value = _QueryStub(first_obj=SimpleNamespace(id=999, company_id=200, branch_id=5, avatar_url="/x.png"))
    app.dependency_overrides[get_db] = lambda: db
    try:
        # Cross-company logo & cross-company avatar with Authorization header return 404 (no enumeration)
        r_logo = client.get("/api/company/200/logo", headers=_user_headers())
        assert r_logo.status_code == 404

        r_avatar = client.get("/api/auth/avatar/user/999", headers=_user_headers())
        assert r_avatar.status_code == 404
    finally:
        app.dependency_overrides.pop(get_db, None)

    api_js = (Path(__file__).resolve().parents[2] / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
    assert "getAuthenticatedAssetUrl" not in api_js


# ---------------------------------------------------------------------------
# F-20: PDF Regeneration Failures Not Swallowed
# ---------------------------------------------------------------------------

def test_review_pdf_regeneration_failure_surfaces_error(client, monkeypatch):
    ctx = _user_ctx(permissions={EXTRACTION_EDIT, "document.view_branch"})
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda db, payload: ctx)

    doc = SimpleNamespace(
        id=55, company_id=100, branch_id=1, deleted_at=None, structured_data="{}",
        invoice_number=None, invoice_date=None, seller_name=None, seller_gstin=None,
        buyer_name=None, buyer_gstin=None, grand_total=None,
    )
    tmpl_v = SimpleNamespace(id=7, version_number=1, schema_json={"fields": []}, validation_rules=[], template=SimpleNamespace(name="T", document_type="gst_invoice"))
    extraction = SimpleNamespace(
        id=8, document_id=55, template_version_id=7, template_version=tmpl_v, data={"a": "1"}, status="needs_review",
        version=1, validation_flags=[], reviewed_by=None, reviewed_at=None,
    )

    def _override_db():
        db = MagicMock()
        def _query(model):
            name = getattr(model, "__name__", "")
            if name == "Document":
                return _QueryStub(first_obj=doc)
            if name == "DocumentExtraction":
                return _QueryStub(first_obj=extraction)
            if name == "TemplateVersion":
                return _QueryStub(first_obj=tmpl_v)
            return _QueryStub(first_obj=None)
        db.query.side_effect = _query
        return db

    monkeypatch.setattr("app.auth.document_access_policy.DocumentAccessPolicy.verify_document_access", lambda *a, **kw: doc)
    monkeypatch.setattr("app.services.search_service.sync_document_search_metadata", lambda *a, **kw: None)
    monkeypatch.setattr("app.services.supplier_copy_service.get_current_supplier_copy", lambda *a, **kw: SimpleNamespace(id=1))
    monkeypatch.setattr("app.services.supplier_copy_service.regenerate_supplier_copy", lambda **kw: (_ for _ in ()).throw(RuntimeError("disk full")))

    app.dependency_overrides[get_db] = _override_db
    try:
        r = client.post(
            "/api/documents/55/review/save",
            json={"version": 1, "data": {"a": "2"}},
            headers=_user_headers(),
        )
        assert r.status_code == 500
        assert "Extraction changes were saved (version 2)" in r.json()["detail"]
        assert "PDF regeneration failed" in r.json()["detail"]
        assert "disk full" not in r.json()["detail"]  # internal details not leaked
        assert extraction.version == 2
        assert extraction.data == {"a": "2"}
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# F-21: SMTP Failure Does Not Return HTTP 200
# ---------------------------------------------------------------------------

def test_invitation_smtp_failure_returns_502_and_preserves_invitation(client, monkeypatch):
    ctx = _user_ctx(permissions={USER_INVITE})
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda db, payload: ctx)

    company = SimpleNamespace(id=100, name="Test Corp", max_users=50)
    branch = SimpleNamespace(id=1, company_id=100, name="Branch 1", status="active")
    added = []

    def _override_db():
        db = MagicMock()
        def _query(model):
            name = getattr(model, "__name__", "")
            if name == "Company":
                return _QueryStub(first_obj=company)
            if name == "Branch":
                return _QueryStub(first_obj=branch, all_objs=[branch])
            if name == "CompanyRole":
                return _QueryStub(first_obj=SimpleNamespace(id=3, code="STAFF", is_active=True, owner_type="system"))
            if name == "User":
                return _QueryStub(first_obj=None, count_val=1)
            if name == "Invitation":
                return _QueryStub(first_obj=None, count_val=0)
            return _QueryStub(first_obj=None)
        db.query.side_effect = _query
        db.add.side_effect = lambda obj: added.append(obj)
        return db

    monkeypatch.setattr("app.services.rbac_service.RbacService.ensure_company_system_roles", lambda *a, **kw: {"STAFF": SimpleNamespace(id=3, code="STAFF", owner_type="system", owner_branch_id=None, scope_type="branch", requires_single_branch=False)})
    monkeypatch.setattr("app.routers.company.audit.record_event", lambda *a, **kw: None)
    monkeypatch.setattr("app.routers.company.email_service.send_invitation_email", lambda **kw: False)

    app.dependency_overrides[get_db] = _override_db
    try:
        r_fail = client.post(
            "/api/company/users/invite",
            json={"name": "Invitee", "email": "invitee@example.com", "role": "STAFF", "branch_id": 1},
            headers=_user_headers(),
        )
        assert r_fail.status_code == 502
        assert len(added) >= 1  # Invitation record preserved for retry
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# F-23: Invoice Repository Rollback Logs & Propagates
# ---------------------------------------------------------------------------

def test_invoice_list_permission_and_sync_error_propagation(client, monkeypatch, caplog):
    no_perm = _user_ctx(permissions=set())
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda db, payload: no_perm)
    app.dependency_overrides[get_db] = lambda: MagicMock()
    try:
        assert client.get("/api/invoices", headers=_user_headers()).status_code == 403
    finally:
        app.dependency_overrides.pop(get_db, None)

    db = MagicMock()
    db.query.side_effect = RuntimeError("db down")
    repo = InvoiceRepository(db, _user_ctx(permissions={INVOICE_VIEW}))
    with caplog.at_level(logging.ERROR):
        with pytest.raises(RuntimeError):
            repo.list_invoices()


# ---------------------------------------------------------------------------
# F-25: StorageManager.write_staged_bytes Adapter Resolution
# ---------------------------------------------------------------------------

def test_storage_manager_write_staged_bytes_adapter_resolution(monkeypatch):
    res = SimpleNamespace(staged_storage_key="staging/test.bin")
    explicit_adapter = MagicMock()
    out = StorageManager.write_staged_bytes(res, b"hello", adapter=explicit_adapter)
    explicit_adapter.save.assert_called_once_with("staging/test.bin", b"hello")
    assert out["actual_bytes"] == 5

    default_adapter = MagicMock()
    monkeypatch.setattr(StorageManager, "get_active_write_adapter", staticmethod(lambda db: default_adapter))
    StorageManager.write_staged_bytes(res, b"world", db=MagicMock())
    default_adapter.save.assert_called_once_with("staging/test.bin", b"world")

    monkeypatch.setattr(StorageManager, "get_active_write_adapter", staticmethod(lambda db: None))
    with pytest.raises(RuntimeError, match="No active storage adapter"):
        StorageManager.write_staged_bytes(res, b"fail", db=MagicMock())


# ---------------------------------------------------------------------------
# F-27 & F-28: Model Availability Validation & Credential Decryption Logging
# ---------------------------------------------------------------------------

def test_model_availability_blocks_inactive_and_unlisted():
    plat_prov = SimpleNamespace(provider_key="gemini", model_allow_list=["gemini-2.5-flash"])

    # Active catalogue + allow-listed -> allowed
    db_active = MagicMock()
    db_active.query.return_value = _QueryStub(first_obj=SimpleNamespace(is_active=True))
    validate_model_availability(db_active, "gemini", "gemini-2.5-flash", plat_provider=plat_prov)

    # Inactive catalogue -> AI_MODEL_DISABLED
    db_inactive = MagicMock()
    db_inactive.query.return_value = _QueryStub(first_obj=SimpleNamespace(is_active=False))
    with pytest.raises(AIProviderError) as exc_dis:
        validate_model_availability(db_inactive, "gemini", "gemini-2.5-flash", plat_provider=plat_prov)
    assert exc_dis.value.error_code == "AI_MODEL_DISABLED"

    # Unlisted model with empty allow-list -> AI_MODEL_UNREGISTERED
    db_unlisted = MagicMock()
    db_unlisted.query.return_value = _QueryStub(first_obj=None)
    with pytest.raises(AIProviderError) as exc_unreg:
        validate_model_availability(db_unlisted, "gemini", "arbitrary-model", plat_provider=SimpleNamespace(model_allow_list=[]))
    assert exc_unreg.value.error_code == "AI_MODEL_UNREGISTERED"


def test_credential_decryption_failure_logged_and_distinguished(monkeypatch, caplog):
    bad_cred = SimpleNamespace(id=7, provider_key="gemini", encrypted_key="bad-ciphertext-secret")
    db = MagicMock()
    db.query.return_value = _QueryStub(first_obj=bad_cred)
    monkeypatch.setattr("app.ai.resolver.decrypt_api_key", lambda k: (_ for _ in ()).throw(ValueError("bad tag")))

    with caplog.at_level(logging.ERROR):
        with pytest.raises(AIProviderError) as exc:
            resolve_credential(db, "gemini", company_id=100, branch_id=1)
        assert exc.value.error_code == "AI_CREDENTIAL_DECRYPTION_FAILED"
        assert "bad-ciphertext-secret" not in caplog.text


# ---------------------------------------------------------------------------
# F-29: Frontend Catch Fallbacks Removed
# ---------------------------------------------------------------------------

def test_frontend_primary_loaders_do_not_swallow_errors():
    root = Path(__file__).resolve().parents[2] / "frontend" / "src"
    master_ai = (root / "components" / "MasterAdminAIManagementView.jsx").read_text(encoding="utf-8")
    comp_ai = (root / "components" / "CompanyAIProvidersView.jsx").read_text(encoding="utf-8")
    assert "api.getPlatformAIProviders().catch" not in master_ai
    assert "api.getCompanyAIInfo().catch" not in comp_ai


# ---------------------------------------------------------------------------
# Phase 3 Targeted Follow-Up Tests
# ---------------------------------------------------------------------------

def test_template_resolver_required_vs_optional_pending_approval(monkeypatch):
    from app.services.pending_upload_service import PendingUploadService
    from app.services.template_service import TemplateResolver

    sub = SimpleNamespace(
        id=91, company_id=100, branch_id=1, uploaded_by=12, status="PENDING_APPROVAL",
        original_filename="bill.jpg", mime_type="image/jpeg", file_size=100,
        file_hash="abc", temp_storage_key="temp/bill.jpg", temp_storage_backend="local",
        document_type_id=5, invoice_type="Tax Invoice",
    )
    cdt_required = SimpleNamespace(id=5, company_id=100, is_active=True, extraction_template_type="gst_invoice")
    cdt_optional = SimpleNamespace(id=6, company_id=100, is_active=True, extraction_template_type=None)
    ctx = _user_ctx(user_id=10, company_id=100, branch_id=1, permissions={"document.approve_submission"})

    def _make_db(cdt):
        db = MagicMock()
        def _query(model):
            name = getattr(model, "__name__", "")
            if name == "PendingUploadSubmission":
                return _QueryStub(first_obj=sub)
            if name == "CompanyDocumentType":
                return _QueryStub(first_obj=cdt)
            return _QueryStub(first_obj=None)
        db.query.side_effect = _query
        return db

    fake_adp = MagicMock()
    fake_adp.read.return_value = b"img"
    monkeypatch.setattr("app.services.pending_upload_service._resolve_temp_adapter", lambda *a, **kw: fake_adp)
    monkeypatch.setattr("app.services.pending_upload_service.StorageManager.get_active_write_adapter", staticmethod(lambda db: fake_adp))
    monkeypatch.setattr("app.services.pending_upload_service.StorageManager.store_and_register_object", staticmethod(lambda *a, **kw: (SimpleNamespace(storage_key="perm/bill.jpg"), None)))
    monkeypatch.setattr("app.services.job_queue.JobQueueService.enqueue_job", lambda *a, **kw: SimpleNamespace(id=1))
    monkeypatch.setattr("app.services.pending_upload_service.audit.record_event", lambda *a, **kw: None)

    # 1. Required template missing/raises -> 422, does NOT proceed
    monkeypatch.setattr(TemplateResolver, "resolve_template", staticmethod(lambda *a, **kw: (_ for _ in ()).throw(ValueError("not found"))))
    with pytest.raises(HTTPException) as exc:
        PendingUploadService.approve_submission(_make_db(cdt_required), ctx=ctx, submission_id=91)
    assert exc.value.status_code == 422

    # 2. Required template resolves -> template_version_id pinned
    sub.status = "PENDING_APPROVAL"
    monkeypatch.setattr(TemplateResolver, "resolve_template", staticmethod(lambda *a, **kw: SimpleNamespace(id=77)))
    res_req = PendingUploadService.approve_submission(_make_db(cdt_required), ctx=ctx, submission_id=91)
    assert res_req["status"] == "APPROVED"

    # 3. Optional template (extraction_template_type=None) -> succeeds with template_version_id=None
    sub.status = "PENDING_APPROVAL"
    res_opt = PendingUploadService.approve_submission(_make_db(cdt_optional), ctx=ctx, submission_id=91)
    assert res_opt["status"] == "APPROVED"


def test_ai_max_retries_count_and_gemini_timeout_enforcement(monkeypatch):
    import time as _time
    from app.ai.gemini import GeminiProvider

    monkeypatch.setattr("app.ai.service.get_usd_to_inr_rate", lambda db: 85.0)
    monkeypatch.setattr("app.ai.service.calculate_cost_cents", lambda *a, **kw: 10)

    cfg = ResolvedAIConfig(
        company_id=100,
        branch_id=1,
        operation="extraction",
        primary=ResolvedProviderDetails(
            provider_key="gemini", model="gemini-2.5-flash", api_key="sk-test",
            credential_source="platform", max_retries=2, timeout_seconds=10,
        ),
        fallback=None,
    )
    attempts = []
    class _AlwaysTimeoutAdapter:
        def extract(self, **kwargs):
            attempts.append(1)
            raise TimeoutError("timed out")

    added = []
    db = MagicMock()
    db.query.return_value = _QueryStub(first_obj=SimpleNamespace(id=100, monthly_ai_budget_cents=1000, ai_budget_spent_cents=0, ai_budget_spent_inr=0.0))
    db.add.side_effect = lambda o: added.append(o)

    monkeypatch.setattr("app.ai.service.resolve_ai_config", lambda *a, **kw: cfg)
    monkeypatch.setattr(AIExecutionService, "get_provider_adapter", staticmethod(lambda **kw: _AlwaysTimeoutAdapter()))

    with pytest.raises(AIProviderError) as exc:
        AIExecutionService.extract_document(db, 100, 1, [b"img"])
    assert exc.value.error_code == "AI_TIMEOUT"
    assert len(attempts) == 3  # 1 initial + 2 retries
    ledgers = [x for x in added if isinstance(x, AIUsageLedger)]
    assert len(ledgers) == 3
    assert all(l.status == "timeout" and l.cost_cents == 0 for l in ledgers)

    # Verify GeminiProvider enforces timeout_seconds
    gp = GeminiProvider(api_key="sk-test", default_model="gemini-2.5-flash")
    class _SlowModels:
        def generate_content(self, **kwargs):
            _time.sleep(0.25)
            return SimpleNamespace(text="{}")
    monkeypatch.setattr(gp, "_get_client", lambda: SimpleNamespace(models=_SlowModels()))
    with pytest.raises(AIProviderError) as g_exc:
        gp.generate(input_data={"x": 1}, config={"timeout_seconds": 0.05})
    assert g_exc.value.error_code in ("AI_PROVIDER_TIMEOUT", "AI_PROVIDER_UNAVAILABLE")


def test_invitation_smtp_failure_then_resend_succeeds(client, monkeypatch):
    ctx = _user_ctx(permissions={USER_INVITE})
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda *args, **kwargs: ctx)

    company = SimpleNamespace(id=100, name="Test Corp", max_users=50)
    branch = SimpleNamespace(id=1, company_id=100, name="Branch 1", status="active")
    saved_inv = SimpleNamespace(
        id=500, company_id=100, branch_id=1, email="invitee@example.com",
        invited_role=UserRole.STAFF, status="pending", expires_at=None, revoked_at=None, accepted_at=None,
    )
    invs_added = []

    def _override_db():
        db = MagicMock()
        def _query(model):
            name = getattr(model, "__name__", "")
            if name == "Company":
                return _QueryStub(first_obj=company)
            if name == "Branch":
                return _QueryStub(first_obj=branch, all_objs=[branch])
            if name == "CompanyRole":
                return _QueryStub(first_obj=SimpleNamespace(id=3, code="STAFF", is_active=True, owner_type="system"))
            if name == "User":
                return _QueryStub(first_obj=None, count_val=1)
            if name == "Invitation":
                return _QueryStub(first_obj=saved_inv if invs_added else None, count_val=len(invs_added))
            return _QueryStub(first_obj=None)
        db.query.side_effect = _query
        db.add.side_effect = lambda obj: invs_added.append(obj) if hasattr(obj, "token_hash") else None
        return db

    monkeypatch.setattr("app.services.rbac_service.RbacService.ensure_company_system_roles", lambda *a, **kw: {"STAFF": SimpleNamespace(id=3, code="STAFF", owner_type="system", owner_branch_id=None, scope_type="branch", requires_single_branch=False)})
    monkeypatch.setattr("app.routers.company.audit.record_event", lambda *a, **kw: None)

    smtp_state = {"ok": False}
    monkeypatch.setattr("app.routers.company.email_service.send_invitation_email", lambda **kw: smtp_state["ok"])

    app.dependency_overrides[get_db] = _override_db
    try:
        r_fail = client.post(
            "/api/company/users/invite",
            json={"name": "Invitee", "email": "invitee@example.com", "role": "STAFF", "branch_id": 1},
            headers=_user_headers(),
        )
        assert r_fail.status_code == 502
        assert len(invs_added) == 1

        # Resend rotates token on the existing invitation (revoking old row, issuing 1 fresh active row)
        smtp_state["ok"] = True
        r_resend = client.post("/api/company/invitations/500/resend", headers=_user_headers())
        assert r_resend.status_code == 200
        assert saved_inv.revoked_at is not None
        assert len(invs_added) == 2
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_model_governance_on_company_requests_and_branch_config(client, monkeypatch):
    ctx = _user_ctx(permissions={"ai.settings.manage", "ai.settings.view"})
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda *args, **kwargs: ctx)

    db = MagicMock()
    db.query.side_effect = lambda m: _QueryStub(first_obj=SimpleNamespace(id=1, company_id=100, name="B1")) if getattr(m, "__name__", "") == "Branch" else _QueryStub(first_obj=None)
    app.dependency_overrides[get_db] = lambda: db
    try:
        # Unregistered model rejected on company model request
        r_req = client.post(
            "/api/company/ai/requests",
            json={"provider_key": "gemini", "model_id": "rogue-model", "task_type": "ocr", "reason": "test model governance"},
            headers=_user_headers(),
        )
        assert r_req.status_code == 400

        # Unregistered model rejected on branch AI config
        r_cfg = client.put(
            "/api/company/branches/1/ai/config",
            json={"operation": "read", "primary_provider": "gemini", "primary_model": "rogue-model"},
            headers=_user_headers(),
        )
        assert r_cfg.status_code == 400
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_provider_transport_timeouts_and_fallback_after_timeout(monkeypatch):
    import time as _time
    import httpx
    from app.ai.gemini import GeminiProvider
    from app.ai.openai_provider import OpenAIProvider
    from app.ai.claude import ClaudeProvider

    # 1. Gemini: passes HttpOptions(timeout=ms) AND returns immediately without waiting for hung thread
    gp = GeminiProvider(api_key="sk-test", default_model="gemini-2.5-flash")
    captured_gemini_cfg = {}
    class _SlowGeminiModels:
        def generate_content(self, **kwargs):
            captured_gemini_cfg["config"] = kwargs.get("config")
            _time.sleep(0.6)
            return SimpleNamespace(text="{}")
    monkeypatch.setattr(gp, "_get_client", lambda: SimpleNamespace(models=_SlowGeminiModels()))

    t0 = _time.monotonic()
    with pytest.raises(AIProviderError) as g_exc:
        gp.generate(input_data={"x": 1}, config={"timeout_seconds": 0.15})
    elapsed = _time.monotonic() - t0
    assert g_exc.value.error_code == "AI_PROVIDER_TIMEOUT"
    assert g_exc.value.is_retryable is True
    assert elapsed < 0.45  # did not block waiting for 0.6s sleep in pool.shutdown(wait=True)
    assert captured_gemini_cfg["config"].http_options.timeout == 150

    # 2. OpenAI: passes timeout to httpx.Client and converts httpx.TimeoutException -> AI_PROVIDER_TIMEOUT
    captured_oai_timeouts = []
    class _TimeoutHttpxClient:
        def __init__(self, timeout=None, **kwargs):
            captured_oai_timeouts.append(timeout)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def post(self, *args, **kwargs):
            raise httpx.ReadTimeout("openai read timeout")

    monkeypatch.setattr("app.ai.openai_provider.httpx.Client", _TimeoutHttpxClient)
    op = OpenAIProvider(api_key="sk-oai", default_model="gpt-4o-mini")
    with pytest.raises(AIProviderError) as o_exc:
        op.generate(input_data={"x": 1}, config={"timeout_seconds": 12})
    assert o_exc.value.error_code == "AI_PROVIDER_TIMEOUT"
    assert o_exc.value.is_retryable is True
    assert captured_oai_timeouts == [12]

    # 3. Claude: passes timeout to httpx.Client and converts httpx.TimeoutException -> AI_PROVIDER_TIMEOUT
    captured_claude_timeouts = []
    class _TimeoutClaudeClient(_TimeoutHttpxClient):
        def __init__(self, timeout=None, **kwargs):
            captured_claude_timeouts.append(timeout)

    monkeypatch.setattr("app.ai.claude.httpx.Client", _TimeoutClaudeClient)
    cp = ClaudeProvider(api_key="sk-ant", default_model="claude-3-5-haiku-latest")
    with pytest.raises(AIProviderError) as c_exc:
        cp.generate(input_data={"x": 1}, config={"timeout_seconds": 19})
    assert c_exc.value.error_code == "AI_PROVIDER_TIMEOUT"
    assert c_exc.value.is_retryable is True
    assert captured_claude_timeouts == [19]

    # 4. Fallback provider succeeds after primary provider exhausts retries with AI_PROVIDER_TIMEOUT
    monkeypatch.setattr("app.ai.service.get_usd_to_inr_rate", lambda db: 85.0)
    monkeypatch.setattr("app.ai.service.calculate_cost_cents", lambda *a, **kw: 15)
    cfg = ResolvedAIConfig(
        company_id=100,
        branch_id=1,
        operation="extraction",
        primary=ResolvedProviderDetails(
            provider_key="gemini", model="gemini-2.5-flash", api_key="sk-p",
            credential_source="platform", max_retries=1, timeout_seconds=5,
        ),
        fallback=ResolvedProviderDetails(
            provider_key="openai", model="gpt-4o-mini", api_key="sk-f",
            credential_source="platform", max_retries=0, timeout_seconds=5,
        ),
    )
    class _TimeoutPrimary:
        def extract(self, **kwargs):
            raise AIProviderError("AI_PROVIDER_TIMEOUT", "timed out", is_retryable=True)
    class _SuccessFallback:
        def extract(self, **kwargs):
            return ExtractionResult(
                structured_data={"ok": True}, raw_text='{"ok": true}',
                provider="openai", model="gpt-4o-mini", tokens_in=40, tokens_out=20, latency_ms=50,
            )

    added = []
    comp = SimpleNamespace(id=100, monthly_ai_budget_cents=1000, ai_budget_spent_cents=0, ai_budget_spent_inr=0.0)
    db = MagicMock()
    db.query.return_value = _QueryStub(first_obj=comp)
    db.add.side_effect = lambda o: added.append(o)

    monkeypatch.setattr("app.ai.service.resolve_ai_config", lambda *a, **kw: cfg)
    monkeypatch.setattr(
        AIExecutionService,
        "get_provider_adapter",
        staticmethod(lambda **kw: _TimeoutPrimary() if kw["provider_key"] == "gemini" else _SuccessFallback()),
    )
    res = AIExecutionService.extract_document(db, 100, 1, [b"img"])
    assert res.provider == "openai"
    assert comp.ai_budget_spent_cents == 15
    ledgers = [x for x in added if isinstance(x, AIUsageLedger)]
    assert [l.status for l in ledgers] == ["timeout", "timeout", "success"]
    assert ledgers[0].cost_cents == 0 and ledgers[1].cost_cents == 0 and ledgers[2].cost_cents == 15


def test_gemini_real_sdk_client_receives_http_timeout(monkeypatch):
    """Verify real google.genai.Client forwards GenerateContentConfig.http_options.timeout to httpx transport."""
    import json as _json
    import httpx
    from google import genai
    from google.genai import types as genai_types
    from app.ai.gemini import GeminiProvider

    captured_httpx_timeouts = []
    should_timeout = {"flag": False}

    def _handler(request: httpx.Request) -> httpx.Response:
        if should_timeout["flag"]:
            raise httpx.ReadTimeout("simulated socket timeout", request=request)
        body = {
            "candidates": [
                {"content": {"parts": [{"text": _json.dumps({"ok": True})}], "role": "model"}}
            ],
            "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3},
        }
        return httpx.Response(200, json=body, request=request)

    custom_httpx = httpx.Client(transport=httpx.MockTransport(_handler))
    orig_build_request = custom_httpx.build_request

    def _spy_build_request(*args, **kwargs):
        captured_httpx_timeouts.append(kwargs.get("timeout"))
        return orig_build_request(*args, **kwargs)

    custom_httpx.build_request = _spy_build_request

    real_sdk_client = genai.Client(
        api_key="sk-test",
        http_options=genai_types.HttpOptions(httpx_client=custom_httpx),
    )

    gp = GeminiProvider(api_key="sk-test", default_model="gemini-2.5-flash")
    monkeypatch.setattr(gp, "_get_client", lambda: real_sdk_client)

    res = gp.generate(input_data={"x": 1}, config={"timeout_seconds": 12.5})
    assert res.structured_data == {"ok": True}
    assert captured_httpx_timeouts == [12.5]

    should_timeout["flag"] = True
    with pytest.raises(AIProviderError) as exc_info:
        gp.generate(input_data={"x": 1}, config={"timeout_seconds": 7.25})
    assert exc_info.value.error_code == "AI_PROVIDER_TIMEOUT"
    assert exc_info.value.is_retryable is True
    assert captured_httpx_timeouts[-1] == 7.25
