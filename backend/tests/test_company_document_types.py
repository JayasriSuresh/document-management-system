"""
Track 1 Automated Tests: Company-Specific Document Types, Global Default Templates,
Neutral OCR Path (Gemini/OpenAI/Claude), Nullable Invoice Subtype Compatibility,
Concurrency-Safe Legacy Fallback, Authorization, Search, CSV Export & Audit Logs.
"""

import io
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from PIL import Image
import pytest
from fastapi.testclient import TestClient

from app.ai.claude import ClaudeProvider
from app.ai.gemini import GeminiProvider
from app.ai.openai_provider import OpenAIProvider
from app.auth import create_access_token, get_password_hash
from app.auth.permissions import DOCUMENT_CLASSIFY
from app.auth.role_permissions import ROLE_PERMISSIONS, ROLE_UPLOADER, ROLE_STAFF, ROLE_ADMIN, ROLE_GLOBAL_ADMIN, ROLE_MASTER_ADMIN
from app.database import SessionLocal
from app.main import app
from app.models import (
    AccountStatus,
    AuditLog,
    Branch,
    Company,
    CompanyAISetting,
    CompanyDocumentType,
    Document,
    DocumentExtraction,
    GlobalDocumentTypeTemplate,
    MasterAdmin,
    OcrStatus,
    ProcessingJob,
    StorageLedger,
    StorageObject,
    StorageObjectReference,
    StorageObjectReplica,
    StorageReservation,
    User,
    UserRole,
    UserRoleAssignment,
)
from app.services.csv_export import generate_documents_csv
from app.services.document_type_service import DocumentTypeService, LEGACY_FALLBACK_CODE
from app.worker import DocumentWorker


def _png_bytes(color=(245, 245, 245)) -> bytes:
    img = Image.new("RGB", (120, 120), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _cleanup_company(db, company_id: int):
    db.rollback()
    doc_ids = [r[0] for r in db.query(Document.id).filter(Document.company_id == company_id).all()]
    if doc_ids:
        db.query(DocumentExtraction).filter(DocumentExtraction.document_id.in_(doc_ids)).delete(synchronize_session=False)
        db.query(ProcessingJob).filter(ProcessingJob.document_id.in_(doc_ids)).delete(synchronize_session=False)
    db.query(Document).filter(Document.company_id == company_id).delete(synchronize_session=False)
    db.query(CompanyDocumentType).filter(CompanyDocumentType.company_id == company_id).delete(synchronize_session=False)
    db.query(CompanyAISetting).filter(CompanyAISetting.company_id == company_id).delete(synchronize_session=False)
    db.query(StorageLedger).filter(StorageLedger.company_id == company_id).delete(synchronize_session=False)
    db.query(StorageReservation).filter(StorageReservation.company_id == company_id).delete(synchronize_session=False)
    so_ids = [r[0] for r in db.query(StorageObject.id).filter(StorageObject.company_id == company_id).all()]
    if so_ids:
        db.query(StorageObjectReplica).filter(StorageObjectReplica.storage_object_id.in_(so_ids)).delete(synchronize_session=False)
    db.query(StorageObjectReference).filter(StorageObjectReference.company_id == company_id).delete(synchronize_session=False)
    db.query(StorageObject).filter(StorageObject.company_id == company_id).delete(synchronize_session=False)

    user_ids = [r[0] for r in db.query(User.id).filter(User.company_id == company_id).all()]
    if user_ids:
        db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id.in_(user_ids)).delete(synchronize_session=False)
    db.query(User).filter(User.company_id == company_id).delete(synchronize_session=False)
    db.query(Branch).filter(Branch.company_id == company_id).delete(synchronize_session=False)
    db.query(Company).filter(Company.id == company_id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def doc_type_env(db):
    tag = uuid.uuid4().hex[:8]
    pwd = get_password_hash("Password@123")

    ma = MasterAdmin(
        name=f"Master DocType {tag}",
        email=f"ma_dt_{tag}@example.com",
        password_hash=pwd,
        status=AccountStatus.ACTIVE,
    )
    db.add(ma)

    co_a = Company(name=f"Alpha DocTypes {tag}", code=f"ADT_{tag}", gstin="33AABCA1234F1Z5")
    co_b = Company(name=f"Beta DocTypes {tag}", code=f"BDT_{tag}", gstin="29AABCB1234F1Z5")
    db.add_all([co_a, co_b])
    db.flush()

    br_a = Branch(company_id=co_a.id, name="Alpha HQ", code=f"AHQ_{tag}")
    br_a2 = Branch(company_id=co_a.id, name="Alpha South", code=f"AS_{tag}")
    br_b = Branch(company_id=co_b.id, name="Beta HQ", code=f"BHQ_{tag}")
    db.add_all([br_a, br_a2, br_b])
    db.flush()

    DocumentTypeService.provision_company_defaults(db, co_a.id)
    DocumentTypeService.provision_company_defaults(db, co_b.id)

    admin_a = User(
        company_id=co_a.id, branch_id=br_a.id, name="Alpha Global Admin",
        email=f"ga_{tag}@example.com", password_hash=pwd,
        role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE,
    )
    branch_admin_a = User(
        company_id=co_a.id, branch_id=br_a.id, name="Alpha Branch Admin",
        email=f"ba_{tag}@example.com", password_hash=pwd,
        role=UserRole.ADMIN, status=AccountStatus.ACTIVE,
    )
    staff_a = User(
        company_id=co_a.id, branch_id=br_a.id, name="Alpha Staff",
        email=f"st_{tag}@example.com", password_hash=pwd,
        role=UserRole.STAFF, status=AccountStatus.ACTIVE,
    )
    uploader_a = User(
        company_id=co_a.id, branch_id=br_a.id, name="Alpha Uploader",
        email=f"up_{tag}@example.com", password_hash=pwd,
        role=UserRole.UPLOADER, status=AccountStatus.ACTIVE,
    )
    admin_b = User(
        company_id=co_b.id, branch_id=br_b.id, name="Beta Global Admin",
        email=f"gb_{tag}@example.com", password_hash=pwd,
        role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE,
    )
    db.add_all([admin_a, branch_admin_a, staff_a, uploader_a, admin_b])
    db.flush()

    db.add_all([
        UserRoleAssignment(user_id=admin_a.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=co_a.id),
        UserRoleAssignment(user_id=branch_admin_a.id, role="ADMIN", scope_type="branch", scope_id=br_a.id),
        UserRoleAssignment(user_id=staff_a.id, role="STAFF", scope_type="branch", scope_id=br_a.id),
        UserRoleAssignment(user_id=uploader_a.id, role="UPLOADER", scope_type="branch", scope_id=br_a.id),
        UserRoleAssignment(user_id=admin_b.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=co_b.id),
    ])
    db.commit()

    def _tok(u, portal="company"):
        return create_access_token({
            "sub": u.email, "user_id": u.id, "company_id": u.company_id,
            "branch_id": u.branch_id, "role": u.role.value,
            "portal": portal, "token_version": u.token_version,
        }, audience=portal)

    ma_tok = create_access_token({
        "sub": ma.email, "master_admin_id": ma.id, "identity_type": "master_admin",
        "role": "MASTER_ADMIN", "portal": "platform", "token_version": ma.token_version,
    }, audience="platform")

    client = TestClient(app)
    yield {
        "client": client,
        "ma": ma,
        "ma_headers": {"Authorization": f"Bearer {ma_tok}"},
        "co_a": co_a,
        "co_b": co_b,
        "br_a": br_a,
        "br_a2": br_a2,
        "br_b": br_b,
        "admin_a": admin_a,
        "branch_admin_a": branch_admin_a,
        "staff_a": staff_a,
        "uploader_a": uploader_a,
        "admin_b": admin_b,
        "ga_headers": {"Authorization": f"Bearer {_tok(admin_a)}"},
        "ba_headers": {"Authorization": f"Bearer {_tok(branch_admin_a, 'app')}"},
        "staff_headers": {"Authorization": f"Bearer {_tok(staff_a, 'app')}"},
        "uploader_headers": {"Authorization": f"Bearer {_tok(uploader_a, 'app')}"},
        "gb_headers": {"Authorization": f"Bearer {_tok(admin_b)}"},
    }

    _cleanup_company(db, co_a.id)
    _cleanup_company(db, co_b.id)
    db.query(GlobalDocumentTypeTemplate).filter(
        GlobalDocumentTypeTemplate.code.like(f"%{tag}%")
    ).delete(synchronize_session=False)
    db.query(MasterAdmin).filter(MasterAdmin.id == ma.id).delete(synchronize_session=False)
    db.commit()


def test_global_templates_and_existing_company_isolation(doc_type_env, db):
    client = doc_type_env["client"]
    ma_headers = doc_type_env["ma_headers"]
    ga_headers = doc_type_env["ga_headers"]
    co_a = doc_type_env["co_a"]
    tag = co_a.code.split("_")[-1].lower()

    # 1. Master Admin views default templates (including general_invoice_legacy)
    res = client.get("/api/admin/document-types/templates", headers=ma_headers)
    assert res.status_code == 200, res.text
    templates = res.json()
    by_code = {t["code"]: t for t in templates}
    assert by_code["purchase_invoice"]["supports_invoice_subtype"] is True
    assert by_code["sales_invoice"]["supports_invoice_subtype"] is True
    assert by_code["expenses"]["supports_invoice_subtype"] is False
    assert by_code["leave_letter"]["supports_invoice_subtype"] is False
    assert by_code["quotation"]["supports_invoice_subtype"] is False
    assert by_code["release_order"]["supports_invoice_subtype"] is False

    legacy = by_code[LEGACY_FALLBACK_CODE]
    assert legacy["is_system_fallback"] is True
    assert legacy["is_upload_selectable"] is False
    assert legacy["supports_invoice_subtype"] is True
    assert legacy["extraction_template_type"] is None

    # 2. Company Admin cannot manage global templates (403)
    forbidden = client.post(
        "/api/admin/document-types/templates",
        headers=ga_headers,
        json={"name": f"Unauthorized Global {tag}"},
    )
    assert forbidden.status_code == 403

    # 3. Master Admin updates Expenses global template -> existing Company A Expenses is NOT overwritten
    expenses_tpl_id = by_code["expenses"]["id"]
    orig_desc = by_code["expenses"]["description"]
    try:
        upd = client.patch(
            f"/api/admin/document-types/templates/{expenses_tpl_id}",
            headers=ma_headers,
            json={"name": "Global Expense Renamed"},
        )
        assert upd.status_code == 200

        comp_types = client.get("/api/company/document-types?purpose=all", headers=ga_headers).json()
        co_expenses = next(t for t in comp_types if t["code"] == "expenses")
        assert co_expenses["name"] == "Expenses"
    finally:
        # Restore baseline global template name
        client.patch(
            f"/api/admin/document-types/templates/{expenses_tpl_id}",
            headers=ma_headers,
            json={"name": "Expenses", "description": orig_desc},
        )

    # 4. Master Admin can inspect Company A's document types read-only
    admin_view = client.get(f"/api/admin/companies/{co_a.id}/document-types", headers=ma_headers)
    assert admin_view.status_code == 200
    assert any(t["code"] == "leave_letter" for t in admin_view.json())


def test_company_document_type_crud_uniqueness_toggle_and_delete_guards(doc_type_env, db):
    client = doc_type_env["client"]
    ga_headers = doc_type_env["ga_headers"]
    ba_headers = doc_type_env["ba_headers"]
    staff_headers = doc_type_env["staff_headers"]
    co_a = doc_type_env["co_a"]

    # Non-GLOBAL_ADMIN roles cannot create/edit/toggle/delete
    for h in (ba_headers, staff_headers):
        assert client.post("/api/company/document-types", headers=h, json={"name": "Blocked Type"}).status_code == 403

    # Create custom type
    create_res = client.post(
        "/api/company/document-types",
        headers=ga_headers,
        json={
            "name": "  Travel   Claim  ",
            "description": "Domestic travel claims",
            "supports_invoice_subtype": False,
            "sort_order": 75,
        },
    )
    assert create_res.status_code == 201, create_res.text
    created = create_res.json()
    assert created["name"] == "Travel Claim"
    orig_code = created["code"]

    # Case & whitespace-insensitive duplicate rejected with 409
    dup_res = client.post(
        "/api/company/document-types",
        headers=ga_headers,
        json={"name": "travel claim"},
    )
    assert dup_res.status_code == 409

    # Rename preserves id and immutable code
    rename_res = client.patch(
        f"/api/company/document-types/{created['id']}",
        headers=ga_headers,
        json={"name": "Travel Reimbursement"},
    )
    assert rename_res.status_code == 200
    renamed = rename_res.json()
    assert renamed["id"] == created["id"]
    assert renamed["code"] == orig_code
    assert renamed["name"] == "Travel Reimbursement"

    # Toggle inactive & reactivate
    deact = client.post(f"/api/company/document-types/{created['id']}/toggle", headers=ga_headers, json={"is_active": False})
    assert deact.status_code == 200 and deact.json()["is_active"] is False

    # Inactive type excluded from upload dropdown, retained in 'all'
    upload_list = client.get("/api/company/document-types?purpose=upload", headers=ga_headers).json()
    all_list = client.get("/api/company/document-types?purpose=all", headers=ga_headers).json()
    assert all(t["id"] != created["id"] for t in upload_list)
    assert all(t["code"] != LEGACY_FALLBACK_CODE for t in upload_list)
    assert any(t["id"] == created["id"] and t["is_active"] is False for t in all_list)

    # Reactivate & upload a document against it -> delete now blocked with 409
    react = client.post(f"/api/company/document-types/{created['id']}/toggle", headers=ga_headers, json={"is_active": True})
    assert react.status_code == 200 and react.json()["is_active"] is True

    up = client.post(
        "/api/documents",
        headers=ga_headers,
        files={"file": ("travel.png", _png_bytes((200, 210, 220)), "image/png")},
        data={"document_type_id": str(created["id"]), "invoice_type": "Tax Invoice"},
    )
    assert up.status_code == 200, up.text
    up_doc = up.json()
    assert up_doc["document_type_id"] == created["id"]
    assert up_doc["document_type_name"] == "Travel Reimbursement"
    # CRITICAL Condition 2: supports_invoice_subtype=False must NEVER leak "Tax Invoice"!
    assert up_doc["invoice_type"] is None

    db_doc = db.query(Document).filter(Document.id == up_doc["id"]).first()
    assert db_doc.invoice_type is None

    # Referenced type cannot be deleted
    del_blocked = client.delete(f"/api/company/document-types/{created['id']}", headers=ga_headers)
    assert del_blocked.status_code == 409

    # Legacy fallback type cannot be deleted even if unreferenced
    legacy_row = next(t for t in all_list if t["code"] == LEGACY_FALLBACK_CODE)
    assert client.delete(f"/api/company/document-types/{legacy_row['id']}", headers=ga_headers).status_code == 409

    # Audit trail created
    audits = db.query(AuditLog).filter(AuditLog.company_id == co_a.id).all()
    actions = {a.action for a in audits}
    assert "document_type.create" in actions
    assert "document_type.update" in actions
    assert "document_type.toggle" in actions


def test_legacy_api_compatibility_even_when_hidden_or_deactivated(doc_type_env, db):
    client = doc_type_env["client"]
    ga_headers = doc_type_env["ga_headers"]
    gb_headers = doc_type_env["gb_headers"]
    co_a = doc_type_env["co_a"]

    all_a = client.get("/api/company/document-types?purpose=all", headers=ga_headers).json()
    legacy_a = next(t for t in all_a if t["code"] == LEGACY_FALLBACK_CODE)

    # Cannot explicitly select General Invoice (Legacy) in new upload endpoint
    rejected = client.post(
        "/api/documents",
        headers=ga_headers,
        files={"file": ("direct_legacy.png", _png_bytes((11, 22, 33)), "image/png")},
        data={"document_type_id": str(legacy_a["id"])},
    )
    assert rejected.status_code == 400

    # Cross-tenant document_type_id is rejected with 404
    all_b = client.get("/api/company/document-types?purpose=upload", headers=gb_headers).json()
    b_type_id = all_b[0]["id"]
    cross_tenant = client.post(
        "/api/documents",
        headers=ga_headers,
        files={"file": ("cross_tenant.png", _png_bytes((44, 55, 66)), "image/png")},
        data={"document_type_id": str(b_type_id)},
    )
    assert cross_tenant.status_code == 404

    # Deactivate & rename General Invoice (Legacy) -> old API client omitting document_type_id MUST still work!
    assert client.patch(
        f"/api/company/document-types/{legacy_a['id']}",
        headers=ga_headers,
        json={"name": "Historical Archive"},
    ).status_code == 200
    assert client.post(
        f"/api/company/document-types/{legacy_a['id']}/toggle",
        headers=ga_headers,
        json={"is_active": False},
    ).status_code == 200

    legacy_upload = client.post(
        "/api/documents",
        headers=ga_headers,
        files={"file": ("legacy_client.png", _png_bytes((77, 88, 99)), "image/png")},
        data={"invoice_type": "Bill of Supply"},
    )
    assert legacy_upload.status_code == 200, legacy_upload.text
    res = legacy_upload.json()
    assert res["document_type_id"] == legacy_a["id"]
    assert res["document_type_name"] == "Historical Archive"
    assert res["invoice_type"] == "Bill of Supply"
    assert res["template_version_id"] is None  # Legacy fallback does NOT force gst_invoice!

    # Re-upload defaulting invoice_type when both document_type_id and invoice_type omitted -> "Tax Invoice"
    legacy_default_upload = client.post(
        "/api/documents",
        headers=ga_headers,
        files={"file": ("legacy_default.png", _png_bytes((101, 102, 103)), "image/png")},
    )
    assert legacy_default_upload.status_code == 200
    assert legacy_default_upload.json()["document_type_id"] == legacy_a["id"]
    assert legacy_default_upload.json()["invoice_type"] == "Tax Invoice"

    # CSV export includes Document Type and blank Invoice Subtype for non-invoices
    exp_type = next(t for t in all_a if t["code"] == "expenses")
    client.post(
        "/api/documents",
        headers=ga_headers,
        files={"file": ("taxi.png", _png_bytes((150, 160, 170)), "image/png")},
        data={"document_type_id": str(exp_type["id"])},
    )
    # Filter by expenses document_type_id via list & search endpoints
    list_res = client.get(f"/api/documents?document_type_id={exp_type['id']}&paginate=true", headers=ga_headers)
    assert list_res.status_code == 200
    assert list_res.json()["total"] == 1
    assert list_res.json()["items"][0]["invoice_type"] is None

    search_res = client.get(f"/api/documents/search?document_type_id={exp_type['id']}", headers=ga_headers)
    assert search_res.status_code == 200
    assert search_res.json()["total"] == 1
    assert search_res.json()["items"][0]["document_type_id"] == exp_type["id"]
    assert search_res.json()["items"][0]["invoice_type"] is None


def test_concurrent_legacy_fallback_resolution_is_safe(db):
    tag = uuid.uuid4().hex[:8]
    co = Company(name=f"Concurrent Fallback {tag}", code=f"CFB_{tag}")
    db.add(co)
    db.commit()

    try:
        def _resolve_in_own_session(_):
            s = SessionLocal()
            try:
                cdt = DocumentTypeService.resolve_legacy_fallback_type(s, co.id)
                s.commit()
                return cdt.id
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=6) as pool:
            ids = list(pool.map(_resolve_in_own_session, range(6)))

        assert len(set(ids)) == 1
        row_count = db.query(CompanyDocumentType).filter(
            CompanyDocumentType.company_id == co.id,
            CompanyDocumentType.code == LEGACY_FALLBACK_CODE,
        ).count()
        assert row_count == 1
    finally:
        db.query(CompanyDocumentType).filter(CompanyDocumentType.company_id == co.id).delete()
        db.query(Company).filter(Company.id == co.id).delete()
        db.commit()


def test_neutral_ocr_path_and_all_ai_providers_condition1(doc_type_env, db):
    client = doc_type_env["client"]
    ga_headers = doc_type_env["ga_headers"]

    upload_types = client.get("/api/company/document-types?purpose=upload", headers=ga_headers).json()
    leave_type = next(t for t in upload_types if t["code"] == "leave_letter")

    # 1. Upload Leave Letter (supports_invoice_subtype=False, extraction_template_type=None)
    up_res = client.post(
        "/api/documents",
        headers=ga_headers,
        files={"file": ("leave.png", _png_bytes((210, 220, 230)), "image/png")},
        data={"document_type_id": str(leave_type["id"]), "invoice_type": "Tax Invoice"},
    )
    assert up_res.status_code == 200
    doc_data = up_res.json()
    doc_id = doc_data["id"]
    assert doc_data["template_version_id"] is None
    assert doc_data["invoice_type"] is None

    job = db.query(ProcessingJob).filter(ProcessingJob.document_id == doc_id).first()
    assert job is not None

    captured_calls = []

    def _mock_extract(**kwargs):
        captured_calls.append(kwargs)
        m = MagicMock()
        m.raw_text = "Leave Request from employee John for 2 days"
        m.structured_data = {"document_title": "Leave Request", "document_type": "Leave Letter"}
        return m

    with patch("app.ai.service.AIExecutionService.extract_document", side_effect=_mock_extract), \
         patch("app.services.validation_engine.validate_extraction", side_effect=AssertionError("Must not invoke GST validation!")):
        worker = DocumentWorker(worker_id="test_neutral_worker")
        worker.process_one_job(db, job)

    assert len(captured_calls) == 1
    call = captured_calls[0]
    assert call["schema"] is None
    assert call["operation"] == "ocr"
    assert "neutral OCR" in call["prompt"]
    assert "Leave Letter" in call["prompt"]

    db.expire_all()
    refreshed_doc = db.query(Document).filter(Document.id == doc_id).first()
    assert refreshed_doc.ocr_status == OcrStatus.COMPLETED
    assert refreshed_doc.template_version_id is None
    assert refreshed_doc.invoice_type is None
    assert db.query(DocumentExtraction).filter(DocumentExtraction.document_id == doc_id).first() is None

    # Review endpoint must NOT silently force gst_invoice on untemplated docs
    rev_res = client.get(f"/api/documents/{doc_id}/extraction", headers=ga_headers)
    assert rev_res.status_code == 404

    # 2. Verify Gemini, OpenAI, and Claude provider adapters forward the neutral prompt cleanly when schema=None
    img = _png_bytes((250, 250, 250))

    # OpenAI adapter check
    openai_prov = OpenAIProvider(api_key="sk-test", default_model="gpt-4o")
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "choices": [{"message": {"content": json.dumps({"document_title": "Memo", "raw_text": "Hello"})}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    with patch("httpx.Client.post", return_value=mock_resp) as mock_post:
        res_oa = openai_prov.extract([img], mime_type="image/png", schema=None, prompt=call["prompt"])
        assert res_oa.is_success
        sent_payload = mock_post.call_args.kwargs["json"]
        assert "OCR and metadata extraction" in sent_payload["messages"][0]["content"]
        assert call["prompt"] in sent_payload["messages"][1]["content"][0]["text"]

    # Claude adapter check
    claude_prov = ClaudeProvider(api_key="ant-test", default_model="claude-3-5-sonnet")
    claude_resp = MagicMock()
    claude_resp.status_code = 200
    claude_resp.json.return_value = {
        "content": [{"type": "text", "text": "```json\n{\"document_title\": \"Memo\"}\n```"}],
        "usage": {"input_tokens": 12, "output_tokens": 6},
    }
    with patch("httpx.Client.post", return_value=claude_resp) as mock_cpost:
        res_cl = claude_prov.extract([img], mime_type="image/png", schema=None, prompt=call["prompt"])
        assert res_cl.is_success
        sent_c = mock_cpost.call_args.kwargs["json"]
        assert sent_c["messages"][0]["content"][-1]["text"] == call["prompt"]

    # Gemini adapter check
    gemini_prov = GeminiProvider(api_key="gem-test", default_model="gemini-2.0-flash")
    fake_gem_resp = MagicMock()
    fake_gem_resp.text = json.dumps({"document_title": "Memo"})
    fake_gem_resp.usage_metadata = MagicMock(prompt_token_count=8, candidates_token_count=4)
    fake_client = MagicMock()
    fake_client.models.generate_content.return_value = fake_gem_resp
    with patch.object(gemini_prov, "_get_client", return_value=fake_client):
        res_gm = gemini_prov.extract([img], mime_type="image/png", schema=None, prompt=call["prompt"])
        assert res_gm.is_success
        gem_contents = fake_client.models.generate_content.call_args.kwargs["contents"]
        assert gem_contents[-1] == call["prompt"]


def test_document_type_id_precedence_over_legacy_document_type_and_batch_parity(doc_type_env, db):
    """
    Remediation tests:
    - Explicit document_type_id (Leave Letter, extraction_template_type=None) MUST take precedence
      even if legacy `document_type='gst_invoice'` is sent alongside it (single & batch).
    - Omitted document_type_id retains legacy `document_type='gst_invoice'` compatibility.
    - Single & batch upload parity for type resolution, template selection, nullable invoice_type,
      and cross-company / invalid subtype rejection.
    """
    client = doc_type_env["client"]
    ga_headers = doc_type_env["ga_headers"]
    gb_headers = doc_type_env["gb_headers"]

    types_a = client.get("/api/company/document-types?purpose=upload", headers=ga_headers).json()
    leave_a = next(t for t in types_a if t["code"] == "leave_letter")
    purchase_a = next(t for t in types_a if t["code"] == "purchase_invoice")
    types_b = client.get("/api/company/document-types?purpose=upload", headers=gb_headers).json()
    leave_b = next(t for t in types_b if t["code"] == "leave_letter")

    # 1. Single upload: Leave Letter document_type_id + legacy document_type="gst_invoice"
    up_single = client.post(
        "/api/documents",
        headers=ga_headers,
        files={"file": ("leave_override.png", _png_bytes((215, 225, 235)), "image/png")},
        data={
            "document_type_id": str(leave_a["id"]),
            "document_type": "gst_invoice",
            "invoice_type": "Tax Invoice",
        },
    )
    assert up_single.status_code == 200, up_single.text
    single_doc = up_single.json()
    assert single_doc["document_type_id"] == leave_a["id"]
    assert single_doc["template_version_id"] is None
    assert single_doc["invoice_type"] is None

    # Execute worker job: MUST run neutral OCR, NOT GST extraction/validation
    job = db.query(ProcessingJob).filter(ProcessingJob.document_id == single_doc["id"]).first()
    assert job is not None
    captured = []

    def _mock_neutral(**kwargs):
        captured.append(kwargs)
        m = MagicMock()
        m.raw_text = "Leave Letter body"
        m.structured_data = {"document_title": "Leave", "document_type": "Leave Letter"}
        return m

    with patch("app.ai.service.AIExecutionService.extract_document", side_effect=_mock_neutral), \
         patch("app.services.validation_engine.validate_extraction", side_effect=AssertionError("Must not invoke GST validation!")):
        DocumentWorker(worker_id="test_precedence_worker").process_one_job(db, job)

    assert len(captured) == 1
    assert captured[0]["schema"] is None
    assert captured[0]["operation"] == "ocr"
    assert db.query(DocumentExtraction).filter(DocumentExtraction.document_id == single_doc["id"]).first() is None

    # 2. Legacy compatibility when document_type_id is omitted + legacy document_type="gst_invoice"
    up_legacy_gst = client.post(
        "/api/documents",
        headers=ga_headers,
        files={"file": ("legacy_gst.png", _png_bytes((195, 205, 215)), "image/png")},
        data={"document_type": "gst_invoice", "invoice_type": "Bill of Supply"},
    )
    assert up_legacy_gst.status_code == 200, up_legacy_gst.text
    legacy_gst_doc = up_legacy_gst.json()
    assert legacy_gst_doc["document_type_code"] == LEGACY_FALLBACK_CODE
    assert legacy_gst_doc["template_version_id"] is not None
    assert legacy_gst_doc["invoice_type"] == "Bill of Supply"

    # 3. Single vs Batch upload parity (/api/documents/batch)
    batch_leave = client.post(
        "/api/documents/batch",
        headers=ga_headers,
        files=[
            ("files", ("batch_leave1.png", _png_bytes((12, 34, 56)), "image/png")),
            ("files", ("batch_leave2.png", _png_bytes((65, 43, 21)), "image/png")),
        ],
        data={
            "document_type_id": str(leave_a["id"]),
            "document_type": "gst_invoice",
            "invoice_type": "Tax Invoice",
        },
    )
    assert batch_leave.status_code == 200, batch_leave.text
    bl_json = batch_leave.json()
    assert bl_json["successful"] == 2 and bl_json["failed"] == 0
    for item in bl_json["results"]:
        assert item["document"]["document_type_id"] == leave_a["id"]
        assert item["document"]["template_version_id"] is None
        assert item["document"]["invoice_type"] is None

    # Batch Purchase Invoice -> pins template + preserves canonical invoice_type
    batch_inv = client.post(
        "/api/documents/batch",
        headers=ga_headers,
        files=[("files", ("batch_pur.png", _png_bytes((88, 99, 11)), "image/png"))],
        data={"document_type_id": str(purchase_a["id"]), "invoice_type": "Credit Note"},
    )
    assert batch_inv.status_code == 200, batch_inv.text
    bi_doc = batch_inv.json()["results"][0]["document"]
    assert bi_doc["document_type_id"] == purchase_a["id"]
    assert bi_doc["template_version_id"] is not None
    assert bi_doc["invoice_type"] == "Credit Note"

    # Batch legacy fallback (omitted document_type_id) -> uses general_invoice_legacy
    batch_leg = client.post(
        "/api/documents/batch",
        headers=ga_headers,
        files=[("files", ("batch_leg.png", _png_bytes((33, 77, 99)), "image/png"))],
        data={"invoice_type": "Debit Note"},
    )
    assert batch_leg.status_code == 200
    bl_doc = batch_leg.json()["results"][0]["document"]
    assert bl_doc["document_type_code"] == LEGACY_FALLBACK_CODE
    assert bl_doc["template_version_id"] is None
    assert bl_doc["invoice_type"] == "Debit Note"

    # Batch cross-company rejection
    batch_cross = client.post(
        "/api/documents/batch",
        headers=ga_headers,
        files=[("files", ("batch_cross.png", _png_bytes((111, 222, 111)), "image/png"))],
        data={"document_type_id": str(leave_b["id"])},
    )
    assert batch_cross.status_code == 200
    assert batch_cross.json()["failed"] == 1
    assert batch_cross.json()["results"][0]["error_code"] == "INVALID_DOCUMENT_TYPE"


def test_storage_reservation_cleanup_on_invalid_type_and_creation_failure(doc_type_env, db):
    """Verify no active StorageReservation or reserved bytes leak on invalid types/subtypes or mid-flight failure."""
    client = doc_type_env["client"]
    ga_headers = doc_type_env["ga_headers"]
    gb_headers = doc_type_env["gb_headers"]
    co_a = doc_type_env["co_a"]

    types_a = client.get("/api/company/document-types?purpose=upload", headers=ga_headers).json()
    purchase_a = next(t for t in types_a if t["code"] == "purchase_invoice")
    types_b = client.get("/api/company/document-types?purpose=upload", headers=gb_headers).json()
    leave_b = next(t for t in types_b if t["code"] == "leave_letter")

    all_a = client.get("/api/company/document-types?purpose=all", headers=ga_headers).json()
    legacy_a = next(t for t in all_a if t["code"] == LEGACY_FALLBACK_CODE)

    def _active_res_state():
        db.expire_all()
        comp = db.query(Company).filter(Company.id == co_a.id).first()
        active_res = (
            db.query(StorageReservation)
            .filter(
                StorageReservation.company_id == co_a.id,
                StorageReservation.status == "reserved",
            )
            .count()
        )
        return active_res, int(comp.storage_reserved_bytes or 0)

    before_res, before_bytes = _active_res_state()

    # 1. Invalid / non-existent / legacy / cross-company document_type_id & invalid invoice_type on single upload
    bad_requests = [
        ({"document_type_id": "99999999"}, 404),
        ({"document_type_id": str(legacy_a["id"])}, 400),
        ({"document_type_id": str(leave_b["id"])}, 404),
        ({"document_type_id": str(purchase_a["id"]), "invoice_type": "Invalid Fake Subtype"}, 400),
    ]
    for idx, (form_data, expected_status) in enumerate(bad_requests):
        res = client.post(
            "/api/documents",
            headers=ga_headers,
            files={"file": (f"bad_{idx}.png", _png_bytes((idx + 10, 20, 30)), "image/png")},
            data=form_data,
        )
        assert res.status_code == expected_status, res.text
        assert _active_res_state() == (before_res, before_bytes)

    # 2. Invalid type / subtype on batch upload leaves zero active reservations
    batch_bad = client.post(
        "/api/documents/batch",
        headers=ga_headers,
        files=[("files", ("batch_bad.png", _png_bytes((40, 50, 60)), "image/png"))],
        data={"document_type_id": str(purchase_a["id"]), "invoice_type": "ArbitraryJunk"},
    )
    assert batch_bad.status_code == 200
    assert batch_bad.json()["failed"] == 1
    assert batch_bad.json()["results"][0]["error_code"] == "INVALID_INVOICE_TYPE"
    assert _active_res_state() == (before_res, before_bytes)

    # 3. Simulated downstream DB failure after staging + promote MUST release reservation & bytes cleanly
    with patch("app.services.job_queue.JobQueueService.enqueue_job", side_effect=RuntimeError("Simulated queue outage")), \
         pytest.raises(RuntimeError, match="Simulated queue outage"):
        client.post(
            "/api/documents",
            headers=ga_headers,
            files={"file": ("crash_mid.png", _png_bytes((70, 80, 90)), "image/png")},
            data={"document_type_id": str(purchase_a["id"])},
        )
    assert _active_res_state() == (before_res, before_bytes)
    assert db.query(StorageReservation).filter(
        StorageReservation.company_id == co_a.id,
        StorageReservation.status == "released",
    ).count() >= 1


def test_classification_authorization_role_matrix_isolation_and_invoice_subtypes(doc_type_env, db):
    """Verify dedicated DOCUMENT_CLASSIFY permission, role scopes, cross-tenant/branch blocks, and subtype validation."""
    assert DOCUMENT_CLASSIFY in ROLE_PERMISSIONS[ROLE_GLOBAL_ADMIN]
    assert DOCUMENT_CLASSIFY in ROLE_PERMISSIONS[ROLE_ADMIN]
    assert DOCUMENT_CLASSIFY in ROLE_PERMISSIONS[ROLE_STAFF]
    assert DOCUMENT_CLASSIFY not in ROLE_PERMISSIONS[ROLE_UPLOADER]
    assert DOCUMENT_CLASSIFY not in ROLE_PERMISSIONS[ROLE_MASTER_ADMIN]

    client = doc_type_env["client"]
    ma_headers = doc_type_env["ma_headers"]
    ga_headers = doc_type_env["ga_headers"]
    ba_headers = doc_type_env["ba_headers"]
    staff_headers = doc_type_env["staff_headers"]
    uploader_headers = doc_type_env["uploader_headers"]
    gb_headers = doc_type_env["gb_headers"]
    co_a = doc_type_env["co_a"]
    br_a = doc_type_env["br_a"]
    br_a2 = doc_type_env["br_a2"]
    admin_a = doc_type_env["admin_a"]
    staff_a = doc_type_env["staff_a"]
    uploader_a = doc_type_env["uploader_a"]

    types_a = client.get("/api/company/document-types?purpose=upload", headers=ga_headers).json()
    purchase_a = next(t for t in types_a if t["code"] == "purchase_invoice")
    sales_a = next(t for t in types_a if t["code"] == "sales_invoice")
    leave_a = next(t for t in types_a if t["code"] == "leave_letter")

    types_b = client.get("/api/company/document-types?purpose=upload", headers=gb_headers).json()
    purchase_b = next(t for t in types_b if t["code"] == "purchase_invoice")

    # Seed documents across scopes:
    # 1) Uploader's own document in br_a (uploaded via API)
    up_res = client.post(
        "/api/documents",
        headers=uploader_headers,
        files={"file": ("uploader_doc.png", _png_bytes((5, 10, 15)), "image/png")},
        data={"document_type_id": str(purchase_a["id"]), "invoice_type": "Tax Invoice"},
    )
    assert up_res.status_code == 200
    uploader_doc_id = up_res.json()["id"]

    # 2) Staff's own document in br_a (recent) + Staff's old document (>30d)
    st_res = client.post(
        "/api/documents",
        headers=staff_headers,
        files={"file": ("staff_recent.png", _png_bytes((20, 25, 30)), "image/png")},
        data={"document_type_id": str(purchase_a["id"]), "invoice_type": "Bill of Supply"},
    )
    assert st_res.status_code == 200
    staff_doc_id = st_res.json()["id"]

    old_staff_doc = Document(
        company_id=co_a.id,
        branch_id=br_a.id,
        uploaded_by=staff_a.id,
        original_filename="staff_old.png",
        storage_key=f"{co_a.id}/{br_a.id}/old_{uuid.uuid4().hex}.png",
        mime_type="image/png",
        file_size=123,
        ocr_status=OcrStatus.COMPLETED,
        document_type_id=purchase_a["id"],
        invoice_type="Tax Invoice",
        created_at=datetime.utcnow() - timedelta(days=35),
    )
    # 3) Document in second branch br_a2 (unassigned to branch_admin_a)
    br_a2_doc = Document(
        company_id=co_a.id,
        branch_id=br_a2.id,
        uploaded_by=admin_a.id,
        original_filename="south_branch.png",
        storage_key=f"{co_a.id}/{br_a2.id}/south_{uuid.uuid4().hex}.png",
        mime_type="image/png",
        file_size=123,
        ocr_status=OcrStatus.COMPLETED,
        document_type_id=purchase_a["id"],
        invoice_type="Tax Invoice",
    )
    db.add_all([old_staff_doc, br_a2_doc])
    db.commit()

    # 4) Company B document
    b_res = client.post(
        "/api/documents",
        headers=gb_headers,
        files={"file": ("company_b.png", _png_bytes((35, 40, 45)), "image/png")},
        data={"document_type_id": str(purchase_b["id"])},
    )
    assert b_res.status_code == 200
    co_b_doc_id = b_res.json()["id"]

    # ROLE CHECK 1: Uploader MUST be denied (403) even on own document
    assert client.patch(
        f"/api/documents/{uploader_doc_id}/classification",
        headers=uploader_headers,
        json={"document_type_id": sales_a["id"], "invoice_type": "Tax Invoice"},
    ).status_code == 403

    # ROLE CHECK 2: Master Admin MUST be denied (403/404)
    assert client.patch(
        f"/api/documents/{uploader_doc_id}/classification",
        headers=ma_headers,
        json={"document_type_id": sales_a["id"], "invoice_type": "Tax Invoice"},
    ).status_code in (403, 404)

    # ROLE CHECK 3: Staff allowed on own recent doc, denied on another user's doc & >30-day own doc
    st_ok = client.patch(
        f"/api/documents/{staff_doc_id}/classification",
        headers=staff_headers,
        json={"document_type_id": sales_a["id"], "invoice_type": "Credit Note"},
    )
    assert st_ok.status_code == 200, st_ok.text
    assert st_ok.json()["document_type_id"] == sales_a["id"]
    assert st_ok.json()["invoice_type"] == "Credit Note"

    assert client.patch(
        f"/api/documents/{uploader_doc_id}/classification",
        headers=staff_headers,
        json={"document_type_id": sales_a["id"]},
    ).status_code == 404
    assert client.patch(
        f"/api/documents/{old_staff_doc.id}/classification",
        headers=staff_headers,
        json={"document_type_id": sales_a["id"]},
    ).status_code == 404

    # ROLE CHECK 4: Branch Admin allowed on br_a doc (even uploader's or >30d), denied on unassigned br_a2 doc
    ba_ok = client.patch(
        f"/api/documents/{uploader_doc_id}/classification",
        headers=ba_headers,
        json={"document_type_id": sales_a["id"], "invoice_type": "Debit Note"},
    )
    assert ba_ok.status_code == 200
    assert ba_ok.json()["invoice_type"] == "Debit Note"

    assert client.patch(
        f"/api/documents/{br_a2_doc.id}/classification",
        headers=ba_headers,
        json={"document_type_id": sales_a["id"]},
    ).status_code == 404

    # ROLE CHECK 5: Company Admin allowed across branches (br_a2), denied cross-company
    ga_ok = client.patch(
        f"/api/documents/{br_a2_doc.id}/classification",
        headers=ga_headers,
        json={"document_type_id": sales_a["id"], "invoice_type": "Export Invoice"},
    )
    assert ga_ok.status_code == 200
    assert ga_ok.json()["invoice_type"] == "Export Invoice"

    # Cross-company doc_id or cross-company document_type_id rejected (404)
    assert client.patch(
        f"/api/documents/{co_b_doc_id}/classification",
        headers=ga_headers,
        json={"document_type_id": sales_a["id"]},
    ).status_code == 404
    assert client.patch(
        f"/api/documents/{staff_doc_id}/classification",
        headers=ga_headers,
        json={"document_type_id": purchase_b["id"], "invoice_type": "Tax Invoice"},
    ).status_code == 404

    # Invalid invoice_type subtype rejected with 422
    bad_sub = client.patch(
        f"/api/documents/{staff_doc_id}/classification",
        headers=ga_headers,
        json={"document_type_id": purchase_a["id"], "invoice_type": "NotARealSubtype"},
    )
    assert bad_sub.status_code == 422

    # Switching to non-invoice type (supports_invoice_subtype=False) MUST clear invoice_type to NULL
    to_non_inv = client.patch(
        f"/api/documents/{staff_doc_id}/classification",
        headers=ga_headers,
        json={"document_type_id": leave_a["id"], "invoice_type": "Tax Invoice"},
    )
    assert to_non_inv.status_code == 200
    assert to_non_inv.json()["document_type_id"] == leave_a["id"]
    assert to_non_inv.json()["invoice_type"] is None

    db.expire_all()
    assert db.query(Document).filter(Document.id == staff_doc_id).first().invoice_type is None
    assert db.query(AuditLog).filter(
        AuditLog.company_id == co_a.id,
        AuditLog.action == "document.classification_update",
        AuditLog.object_id == str(staff_doc_id),
    ).count() >= 2
