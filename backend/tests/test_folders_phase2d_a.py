"""
Track 2 Phase 2D-A Automated Tests: Authorization & API Correctness.

Covers PostgreSQL-backed reproduction and regression protection for:
- Item A: Single-branch ADMIN CSV export without explicit branch_id (Set subscripting TypeError fix)
- Item B1: Failed-jobs CSV strict status == 'failed' filtering & tenant/branch isolation
- Item B2: AI-usage CSV explicit rejection (HTTP 400) of unsupported folder_id / unfiled_only filters
- Item C: update_company_user UserRoleAssignment sync on branch_id / primary_branch_id changes,
          session revocation on primary_branch_id change, non-revocation on profile-only updates,
          and transactional atomicity on failed updates
- Item D: Deactivated-branch enforcement using resource's actual branch_id (not actor's branch_id)
          across delete_document, reprocess_document, delete_folder, update_folder,
          restore_document, and copy_document (preserving Company-Wide folders)
"""

import io
import uuid
from datetime import datetime
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import text

from app.auth import create_access_token, get_password_hash
from app.database import SessionLocal
from app.main import app
from app.models import (
    AccountStatus,
    AIProcessingLog,
    AIUsageLedger,
    Branch,
    Company,
    CompanyDocumentType,
    Document,
    DocumentExtraction,
    ExtractionEdit,
    Folder,
    GstRegistration,
    Invoice,
    MasterAdmin,
    OcrStatus,
    ProcessingJob,
    StorageObject,
    StorageObjectReference,
    SupplierInvoiceCopy,
    User,
    UserRole,
    UserRoleAssignment,
    UserSession,
)
from app.services.document_type_service import DocumentTypeService
from app.storage import get_storage_adapter


def _make_jpeg_bytes(w: int = 40, h: int = 40, color: tuple = (25, 80, 140)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color=color).save(buf, format="JPEG")
    return buf.getvalue()


def _cleanup_company(db, company_id: int):
    db.rollback()
    db.execute(text("SET session_replication_role = 'replica';"))
    try:
        doc_ids = [r[0] for r in db.query(Document.id).filter(Document.company_id == company_id).all()]
        if doc_ids:
            ext_ids = [r[0] for r in db.query(DocumentExtraction.id).filter(DocumentExtraction.document_id.in_(doc_ids)).all()]
            if ext_ids:
                db.query(ExtractionEdit).filter(ExtractionEdit.document_extraction_id.in_(ext_ids)).delete(synchronize_session=False)
            db.query(DocumentExtraction).filter(DocumentExtraction.document_id.in_(doc_ids)).delete(synchronize_session=False)
            db.query(ProcessingJob).filter(ProcessingJob.document_id.in_(doc_ids)).delete(synchronize_session=False)
        db.query(AIProcessingLog).filter(AIProcessingLog.company_id == company_id).delete(synchronize_session=False)
        db.query(AIUsageLedger).filter(AIUsageLedger.company_id == company_id).delete(synchronize_session=False)
        db.query(SupplierInvoiceCopy).filter(SupplierInvoiceCopy.company_id == company_id).delete(synchronize_session=False)
        db.query(Invoice).filter(Invoice.company_id == company_id).delete(synchronize_session=False)
        db.query(GstRegistration).filter(GstRegistration.company_id == company_id).delete(synchronize_session=False)
        db.query(Document).filter(Document.company_id == company_id).delete(synchronize_session=False)
        db.query(StorageObjectReference).filter(StorageObjectReference.company_id == company_id).delete(synchronize_session=False)
        db.query(StorageObject).filter(StorageObject.company_id == company_id).delete(synchronize_session=False)
        db.query(Folder).filter(Folder.company_id == company_id).delete(synchronize_session=False)
        db.query(CompanyDocumentType).filter(CompanyDocumentType.company_id == company_id).delete(synchronize_session=False)
        user_ids = [r[0] for r in db.query(User.id).filter(User.company_id == company_id).all()]
        if user_ids:
            db.query(UserSession).filter(UserSession.user_id.in_(user_ids)).delete(synchronize_session=False)
            db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id.in_(user_ids)).delete(synchronize_session=False)
        db.query(User).filter(User.company_id == company_id).delete(synchronize_session=False)
        db.query(Branch).filter(Branch.company_id == company_id).delete(synchronize_session=False)
        db.query(Company).filter(Company.id == company_id).delete(synchronize_session=False)
    finally:
        db.execute(text("SET session_replication_role = 'origin';"))
    db.commit()


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def phase2da_env(db):
    tag = uuid.uuid4().hex[:8]
    pwd = get_password_hash("Password@123")

    ma = MasterAdmin(
        name=f"Master P2DA {tag}",
        email=f"ma_2da_{tag}@example.com",
        password_hash=pwd,
        status=AccountStatus.ACTIVE,
    )
    db.add(ma)

    co_a = Company(name=f"Alpha 2DA {tag}", code=f"A2DA_{tag}", gstin="33AABCA1234F1Z5")
    co_b = Company(name=f"Beta 2DA {tag}", code=f"B2DA_{tag}", gstin="29AABCB1234F1Z5")
    db.add_all([co_a, co_b])
    db.flush()

    br_a1 = Branch(company_id=co_a.id, name="Alpha Branch 1", code=f"2DA1_{tag}", status="active")
    br_a2 = Branch(company_id=co_a.id, name="Alpha Branch 2", code=f"2DA2_{tag}", status="active")
    br_a3 = Branch(company_id=co_a.id, name="Alpha Branch 3", code=f"2DA3_{tag}", status="active")
    br_inactive = Branch(company_id=co_a.id, name="Alpha Deactivated", code=f"2DAI_{tag}", status="inactive")
    br_b1 = Branch(company_id=co_b.id, name="Beta Branch 1", code=f"2DB1_{tag}", status="active")
    db.add_all([br_a1, br_a2, br_a3, br_inactive, br_b1])
    db.flush()

    DocumentTypeService.provision_company_defaults(db, co_a.id)
    DocumentTypeService.provision_company_defaults(db, co_b.id)

    ga_a = User(
        company_id=co_a.id, branch_id=br_a1.id, name="Alpha GA",
        email=f"ga_2da_{tag}@example.com", password_hash=pwd,
        role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE,
    )
    ba_single = User(
        company_id=co_a.id, branch_id=br_a1.id, name="Alpha BA Single",
        email=f"ba1_2da_{tag}@example.com", password_hash=pwd,
        role=UserRole.ADMIN, status=AccountStatus.ACTIVE,
    )
    ba_multi = User(
        company_id=co_a.id, branch_id=br_a1.id, name="Alpha BA Multi",
        email=f"bam_2da_{tag}@example.com", password_hash=pwd,
        role=UserRole.ADMIN, status=AccountStatus.ACTIVE,
    )
    staff_a1 = User(
        company_id=co_a.id, branch_id=br_a1.id, name="Alpha Staff",
        email=f"st_2da_{tag}@example.com", password_hash=pwd,
        role=UserRole.STAFF, status=AccountStatus.ACTIVE,
    )
    uploader_a1 = User(
        company_id=co_a.id, branch_id=br_a1.id, name="Alpha Uploader",
        email=f"up_2da_{tag}@example.com", password_hash=pwd,
        role=UserRole.UPLOADER, status=AccountStatus.ACTIVE,
    )
    ga_b = User(
        company_id=co_b.id, branch_id=br_b1.id, name="Beta GA",
        email=f"gb_2da_{tag}@example.com", password_hash=pwd,
        role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE,
    )
    db.add_all([ga_a, ba_single, ba_multi, staff_a1, uploader_a1, ga_b])
    db.flush()

    db.add_all([
        UserRoleAssignment(user_id=ga_a.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=co_a.id),
        UserRoleAssignment(user_id=ba_single.id, role="ADMIN", scope_type="branch", scope_id=br_a1.id),
        UserRoleAssignment(user_id=ba_multi.id, role="ADMIN", scope_type="branch", scope_id=br_a1.id),
        UserRoleAssignment(user_id=ba_multi.id, role="ADMIN", scope_type="branch", scope_id=br_a2.id),
        UserRoleAssignment(user_id=staff_a1.id, role="STAFF", scope_type="branch", scope_id=br_a1.id),
        UserRoleAssignment(user_id=uploader_a1.id, role="UPLOADER", scope_type="branch", scope_id=br_a1.id),
        UserRoleAssignment(user_id=ga_b.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=co_b.id),
    ])
    db.commit()

    def tok(u, portal="company"):
        return create_access_token({
            "sub": u.email, "user_id": u.id, "company_id": u.company_id,
            "branch_id": u.branch_id, "role": u.role.value,
            "portal": portal, "token_version": u.token_version,
        }, audience=portal)

    ma_tok = create_access_token({
        "sub": ma.email, "master_admin_id": ma.id, "identity_type": "master_admin",
        "role": "MASTER_ADMIN", "portal": "platform", "token_version": ma.token_version,
    }, audience="platform")

    co_a_id = co_a.id
    co_b_id = co_b.id
    ma_id = ma.id

    client = TestClient(app)
    yield {
        "client": client,
        "tok": tok,
        "ma_headers": {"Authorization": f"Bearer {ma_tok}"},
        "co_a": co_a,
        "co_b": co_b,
        "br_a1": br_a1,
        "br_a2": br_a2,
        "br_a3": br_a3,
        "br_inactive": br_inactive,
        "br_b1": br_b1,
        "ga_a": ga_a,
        "ba_single": ba_single,
        "ba_multi": ba_multi,
        "staff_a1": staff_a1,
        "uploader_a1": uploader_a1,
        "ga_b": ga_b,
        "ga_headers": {"Authorization": f"Bearer {tok(ga_a)}"},
        "ba_single_headers": {"Authorization": f"Bearer {tok(ba_single, 'app')}"},
        "ba_multi_headers": {"Authorization": f"Bearer {tok(ba_multi, 'app')}"},
        "staff_headers": {"Authorization": f"Bearer {tok(staff_a1, 'app')}"},
        "uploader_headers": {"Authorization": f"Bearer {tok(uploader_a1, 'app')}"},
        "gb_headers": {"Authorization": f"Bearer {tok(ga_b)}"},
    }

    _cleanup_company(db, co_a_id)
    _cleanup_company(db, co_b_id)
    db.query(MasterAdmin).filter(MasterAdmin.id == ma_id).delete(synchronize_session=False)
    db.commit()


# ── ITEM A: Single-branch ADMIN CSV export ────────────────────────────────────

def test_item_a_single_branch_admin_csv_export_without_branch_param(phase2da_env, db):
    client = phase2da_env["client"]
    ga_h = phase2da_env["ga_headers"]
    ba_single_h = phase2da_env["ba_single_headers"]
    ba_multi_h = phase2da_env["ba_multi_headers"]
    st_h = phase2da_env["staff_headers"]
    up_h = phase2da_env["uploader_headers"]
    ma_h = phase2da_env["ma_headers"]
    co_a = phase2da_env["co_a"]
    br_a1 = phase2da_env["br_a1"]
    br_a2 = phase2da_env["br_a2"]

    d1 = Document(
        company_id=co_a.id, branch_id=br_a1.id, uploaded_by=phase2da_env["ba_single"].id,
        original_filename="b1_export_item.jpg", storage_key=f"s_b1_{uuid.uuid4().hex}",
        mime_type="image/jpeg", file_size=100, ocr_status=OcrStatus.COMPLETED,
    )
    d2 = Document(
        company_id=co_a.id, branch_id=br_a2.id, uploaded_by=phase2da_env["ba_multi"].id,
        original_filename="b2_hidden_item.jpg", storage_key=f"s_b2_{uuid.uuid4().hex}",
        mime_type="image/jpeg", file_size=100, ocr_status=OcrStatus.COMPLETED,
    )
    db.add_all([d1, d2])
    db.commit()

    # Single-branch ADMIN omitting branch_id previously raised TypeError ('set' object is not subscriptable)
    r_single = client.get("/api/dashboard/export/csv?export_type=documents", headers=ba_single_h)
    assert r_single.status_code == 200, r_single.text
    assert "b1_export_item.jpg" in r_single.text
    assert "b2_hidden_item.jpg" not in r_single.text

    # Multi-branch ADMIN omitting branch_id still gets explicit 403 requiring branch_id
    r_multi_no_br = client.get("/api/dashboard/export/csv?export_type=documents", headers=ba_multi_h)
    assert r_multi_no_br.status_code == 403

    # Multi-branch ADMIN specifying authorized branch succeeds
    r_multi_b2 = client.get(f"/api/dashboard/export/csv?export_type=documents&branch_id={br_a2.id}", headers=ba_multi_h)
    assert r_multi_b2.status_code == 200
    assert "b2_hidden_item.jpg" in r_multi_b2.text
    assert "b1_export_item.jpg" not in r_multi_b2.text

    # Single-branch ADMIN targeting unassigned branch gets 403
    assert client.get(f"/api/dashboard/export/csv?export_type=documents&branch_id={br_a2.id}", headers=ba_single_h).status_code == 403

    # GLOBAL_ADMIN without branch_id exports all branches in company
    r_ga = client.get("/api/dashboard/export/csv?export_type=documents", headers=ga_h)
    assert r_ga.status_code == 200
    assert "b1_export_item.jpg" in r_ga.text and "b2_hidden_item.jpg" in r_ga.text

    # Empty assigned_branch_ids is handled safely without exposing data
    from types import SimpleNamespace
    from fastapi import HTTPException
    from app.routers.dashboard import export_dashboard_csv
    empty_ctx = SimpleNamespace(
        company_id=co_a.id,
        company_code=co_a.code,
        is_global_admin=False,
        permissions=set(),
        assigned_branch_ids=set(),
        assert_active_company=lambda: None,
    )
    with pytest.raises(HTTPException) as exc_info:
        export_dashboard_csv(
            request=None, export_type="documents",
            date_from=None, date_to=None, branch_id=None, folder_id=None, unfiled_only=False,
            auth_ctx=empty_ctx, db=db,
        )
    assert exc_info.value.status_code == 403

    # STAFF, UPLOADER, MASTER_ADMIN remain denied
    assert client.get("/api/dashboard/export/csv?export_type=documents", headers=st_h).status_code == 403
    assert client.get("/api/dashboard/export/csv?export_type=documents", headers=up_h).status_code == 403
    assert client.get("/api/dashboard/export/csv?export_type=documents", headers=ma_h).status_code == 403


# ── ITEM B1 & B2: Failed-jobs CSV filtering & AI-usage folder filter rejection ─

def test_item_b_failed_jobs_and_ai_usage_csv_consistency(phase2da_env, db):
    client = phase2da_env["client"]
    ga_h = phase2da_env["ga_headers"]
    ba_single_h = phase2da_env["ba_single_headers"]
    gb_h = phase2da_env["gb_headers"]
    st_h = phase2da_env["staff_headers"]
    co_a = phase2da_env["co_a"]
    co_b = phase2da_env["co_b"]
    br_a1 = phase2da_env["br_a1"]
    br_a2 = phase2da_env["br_a2"]
    br_b1 = phase2da_env["br_b1"]

    d_a1_fail = Document(
        company_id=co_a.id, branch_id=br_a1.id, uploaded_by=phase2da_env["ga_a"].id,
        original_filename="job_doc_b1_fail.pdf", storage_key=f"j_b1f_{uuid.uuid4().hex}",
        mime_type="application/pdf", file_size=120, ocr_status=OcrStatus.FAILED,
    )
    d_a1_pend = Document(
        company_id=co_a.id, branch_id=br_a1.id, uploaded_by=phase2da_env["ga_a"].id,
        original_filename="job_doc_b1_pend.pdf", storage_key=f"j_b1p_{uuid.uuid4().hex}",
        mime_type="application/pdf", file_size=120, ocr_status=OcrStatus.UPLOADED,
    )
    d_a1_run = Document(
        company_id=co_a.id, branch_id=br_a1.id, uploaded_by=phase2da_env["ga_a"].id,
        original_filename="job_doc_b1_run.pdf", storage_key=f"j_b1r_{uuid.uuid4().hex}",
        mime_type="application/pdf", file_size=120, ocr_status=OcrStatus.PROCESSING,
    )
    d_a1_done = Document(
        company_id=co_a.id, branch_id=br_a1.id, uploaded_by=phase2da_env["ga_a"].id,
        original_filename="job_doc_b1_done.pdf", storage_key=f"j_b1c_{uuid.uuid4().hex}",
        mime_type="application/pdf", file_size=120, ocr_status=OcrStatus.COMPLETED,
    )
    d_a2 = Document(
        company_id=co_a.id, branch_id=br_a2.id, uploaded_by=phase2da_env["ga_a"].id,
        original_filename="job_doc_b2.pdf", storage_key=f"j_b2_{uuid.uuid4().hex}",
        mime_type="application/pdf", file_size=120, ocr_status=OcrStatus.FAILED,
    )
    d_b1 = Document(
        company_id=co_b.id, branch_id=br_b1.id, uploaded_by=phase2da_env["ga_b"].id,
        original_filename="job_doc_beta.pdf", storage_key=f"j_beta_{uuid.uuid4().hex}",
        mime_type="application/pdf", file_size=120, ocr_status=OcrStatus.FAILED,
    )
    db.add_all([d_a1_fail, d_a1_pend, d_a1_run, d_a1_done, d_a2, d_b1])
    db.flush()

    f_a1 = Folder(company_id=co_a.id, branch_id=br_a1.id, name="Jobs Folder", normalized_name="jobs folder", depth=1)
    db.add(f_a1)
    db.flush()

    j_failed = ProcessingJob(
        company_id=co_a.id, branch_id=br_a1.id, document_id=d_a1_fail.id,
        job_type="ocr_extract", status="failed", last_error="ERR_FAILED_ONLY",
    )
    j_pending = ProcessingJob(
        company_id=co_a.id, branch_id=br_a1.id, document_id=d_a1_pend.id,
        job_type="ocr_extract", status="pending", last_error="ERR_PENDING_EXCLUDED",
    )
    j_running = ProcessingJob(
        company_id=co_a.id, branch_id=br_a1.id, document_id=d_a1_run.id,
        job_type="ocr_extract", status="running", last_error="ERR_RUNNING_EXCLUDED",
    )
    j_completed = ProcessingJob(
        company_id=co_a.id, branch_id=br_a1.id, document_id=d_a1_done.id,
        job_type="ocr_extract", status="completed", last_error="ERR_COMPLETED_EXCLUDED",
    )
    j_other_branch = ProcessingJob(
        company_id=co_a.id, branch_id=br_a2.id, document_id=d_a2.id,
        job_type="ocr_extract", status="failed", last_error="ERR_B2_FAILED",
    )
    j_other_company = ProcessingJob(
        company_id=co_b.id, branch_id=br_b1.id, document_id=d_b1.id,
        job_type="ocr_extract", status="failed", last_error="ERR_CO_BETA_FAILED",
    )
    db.add_all([j_failed, j_pending, j_running, j_completed, j_other_branch, j_other_company])
    db.add(AIProcessingLog(
        company_id=co_a.id, branch_id=br_a1.id, document_id=d_a1_fail.id,
        operation="read", provider="gemini", model="gemini-flash",
        tokens_in=10, tokens_out=5, cost_cents=1, latency_ms=100, success=True,
    ))
    db.commit()

    # B1: failed-jobs export must ONLY contain status == 'failed'
    r_fj_ga = client.get("/api/dashboard/export/csv?export_type=failed-jobs", headers=ga_h)
    assert r_fj_ga.status_code == 200
    assert "ERR_FAILED_ONLY" in r_fj_ga.text
    assert "ERR_B2_FAILED" in r_fj_ga.text
    assert "ERR_PENDING_EXCLUDED" not in r_fj_ga.text
    assert "ERR_RUNNING_EXCLUDED" not in r_fj_ga.text
    assert "ERR_COMPLETED_EXCLUDED" not in r_fj_ga.text
    assert "ERR_CO_BETA_FAILED" not in r_fj_ga.text

    # Single-branch ADMIN gets only assigned branch failed jobs
    r_fj_ba = client.get("/api/dashboard/export/csv?export_type=failed-jobs", headers=ba_single_h)
    assert r_fj_ba.status_code == 200
    assert "ERR_FAILED_ONLY" in r_fj_ba.text
    assert "ERR_B2_FAILED" not in r_fj_ba.text
    assert "ERR_PENDING_EXCLUDED" not in r_fj_ba.text
    assert "ERR_COMPLETED_EXCLUDED" not in r_fj_ba.text

    # Beta company never sees Alpha failed jobs
    r_fj_gb = client.get("/api/dashboard/export/csv?export_type=failed-jobs", headers=gb_h)
    assert r_fj_gb.status_code == 200
    assert "ERR_CO_BETA_FAILED" in r_fj_gb.text
    assert "ERR_FAILED_ONLY" not in r_fj_gb.text

    # B2: ai-usage without folder filters continues working
    r_ai_ok = client.get("/api/dashboard/export/csv?export_type=ai-usage", headers=ga_h)
    assert r_ai_ok.status_code == 200
    assert "gemini-flash" in r_ai_ok.text

    # B2: ai-usage explicitly rejects folder_id and unfiled_only with HTTP 400
    r_ai_fld = client.get(f"/api/dashboard/export/csv?export_type=ai-usage&folder_id={f_a1.id}", headers=ga_h)
    assert r_ai_fld.status_code == 400
    assert "gemini-flash" not in r_ai_fld.text

    r_ai_uf = client.get("/api/dashboard/export/csv?export_type=ai-usage&unfiled_only=true", headers=ga_h)
    assert r_ai_uf.status_code == 400
    assert "gemini-flash" not in r_ai_uf.text

    # Unauthorized roles still rejected
    assert client.get("/api/dashboard/export/csv?export_type=ai-usage", headers=st_h).status_code == 403
    assert client.get(f"/api/dashboard/export/csv?export_type=ai-usage&branch_id={br_a2.id}", headers=ba_single_h).status_code == 403


# ── ITEM C: UserRoleAssignment sync & session revocation on primary_branch_id ──

def test_item_c_company_user_branch_sync_and_session_revocation(phase2da_env, db):
    client = phase2da_env["client"]
    ga_h = phase2da_env["ga_headers"]
    tok = phase2da_env["tok"]
    co_a = phase2da_env["co_a"]
    br_a1 = phase2da_env["br_a1"]
    br_a2 = phase2da_env["br_a2"]
    br_a3 = phase2da_env["br_a3"]
    br_inactive = phase2da_env["br_inactive"]
    ba_single = phase2da_env["ba_single"]

    f_b1 = Folder(company_id=co_a.id, branch_id=br_a1.id, name="B1 Docs", normalized_name="b1 docs", depth=1)
    f_b2 = Folder(company_id=co_a.id, branch_id=br_a2.id, name="B2 Docs", normalized_name="b2 docs", depth=1)
    db.add_all([f_b1, f_b2])
    db.commit()

    # Initial state: ba_single has assignment only to br_a1
    old_token_headers = {"Authorization": f"Bearer {tok(ba_single, 'app')}"}
    assert client.get(f"/api/folders/{f_b1.id}", headers=old_token_headers).status_code == 200
    assert client.get(f"/api/folders/{f_b2.id}", headers=old_token_headers).status_code == 404

    # 1. Profile-only update (name/mobile) MUST NOT revoke sessions or alter assignments
    r_prof = client.put(
        f"/api/company/users/{ba_single.id}",
        headers=ga_h,
        json={"name": "Alpha BA Renamed", "mobile": "9876543210"},
    )
    assert r_prof.status_code == 200, r_prof.text
    assert client.get("/api/auth/me", headers=old_token_headers).status_code == 200
    assigns_after_prof = db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == ba_single.id).all()
    assert [a.scope_id for a in assigns_after_prof] == [br_a1.id]

    # 2. Change ONLY branch_id from br_a1 -> br_a2
    r_br = client.put(
        f"/api/company/users/{ba_single.id}",
        headers=ga_h,
        json={"branch_id": br_a2.id},
    )
    assert r_br.status_code == 200, r_br.text
    db.expire_all()
    assert db.query(User).get(ba_single.id).branch_id == br_a2.id
    assigns_b2 = db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == ba_single.id).all()
    assert [a.scope_id for a in assigns_b2] == [br_a2.id]
    # Old token revoked -> 401
    assert client.get("/api/auth/me", headers=old_token_headers).status_code == 401
    # Fresh token can read br_a2 and MUST NOT read old br_a1
    tok_b2_headers = {"Authorization": f"Bearer {tok(db.query(User).get(ba_single.id), 'app')}"}
    assert client.get(f"/api/folders/{f_b2.id}", headers=tok_b2_headers).status_code == 200
    assert client.get(f"/api/folders/{f_b1.id}", headers=tok_b2_headers).status_code == 404

    # 3. Change ONLY primary_branch_id from br_a2 -> br_a3 (must sync assignments AND revoke sessions)
    r_pbr = client.put(
        f"/api/company/users/{ba_single.id}",
        headers=ga_h,
        json={"primary_branch_id": br_a3.id},
    )
    assert r_pbr.status_code == 200, r_pbr.text
    db.expire_all()
    assert db.query(User).get(ba_single.id).branch_id == br_a3.id
    assigns_b3 = db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == ba_single.id).all()
    assert [a.scope_id for a in assigns_b3] == [br_a3.id]
    assert client.get("/api/auth/me", headers=tok_b2_headers).status_code == 401
    tok_b3_headers = {"Authorization": f"Bearer {tok(db.query(User).get(ba_single.id), 'app')}"}
    assert client.get(f"/api/folders/{f_b2.id}", headers=tok_b3_headers).status_code == 404

    # 4. Multi-branch additional_branch_ids update + deduplication
    r_multi = client.put(
        f"/api/company/users/{ba_single.id}",
        headers=ga_h,
        json={"primary_branch_id": br_a1.id, "additional_branch_ids": [br_a2.id, br_a2.id, br_a1.id]},
    )
    assert r_multi.status_code == 200, r_multi.text
    db.expire_all()
    assigns_multi = db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == ba_single.id).all()
    assert sorted(a.scope_id for a in assigns_multi) == sorted([br_a1.id, br_a2.id])
    assert len(assigns_multi) == 2

    # 5. Failed update (inactive or invalid additional branch / STAFF multi-branch) must NOT leave partial state
    r_fail_inactive = client.put(
        f"/api/company/users/{ba_single.id}",
        headers=ga_h,
        json={"primary_branch_id": br_a3.id, "additional_branch_ids": [br_inactive.id]},
    )
    assert r_fail_inactive.status_code == 400
    db.expire_all()
    assert db.query(User).get(ba_single.id).branch_id == br_a1.id
    assigns_unchanged = db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == ba_single.id).all()
    assert sorted(a.scope_id for a in assigns_unchanged) == sorted([br_a1.id, br_a2.id])

    # Changing primary_branch_id only on a multi-branch ADMIN preserves other valid additional assignments
    # while replacing the old primary branch assignment
    r_shift_primary = client.put(
        f"/api/company/users/{ba_single.id}",
        headers=ga_h,
        json={"primary_branch_id": br_a3.id},
    )
    assert r_shift_primary.status_code == 200
    db.expire_all()
    assigns_shifted = db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == ba_single.id).all()
    assert sorted(a.scope_id for a in assigns_shifted) == sorted([br_a3.id, br_a2.id])
    assert br_a1.id not in {a.scope_id for a in assigns_shifted}


# ── ITEM D: Deactivated-branch enforcement on resource's actual branch_id ─────

def test_item_d_deactivated_branch_enforcement_across_document_and_folder_ops(phase2da_env, db):
    client = phase2da_env["client"]
    ga_h = phase2da_env["ga_headers"]
    ba_single_h = phase2da_env["ba_single_headers"]
    co_a = phase2da_env["co_a"]
    br_a1 = phase2da_env["br_a1"]
    br_inactive = phase2da_env["br_inactive"]
    ga_a = phase2da_env["ga_a"]

    # Create active branch doc + folder, CW folder, and inactive branch doc + folder
    f_active = client.post("/api/folders", headers=ga_h, json={"name": "Active F", "branch_id": br_a1.id}).json()
    f_cw = client.post("/api/folders", headers=ga_h, json={"name": "CW F"}).json()
    f_inact = Folder(
        company_id=co_a.id, branch_id=br_inactive.id, name="Inactive F", normalized_name="inactive f", depth=1,
    )
    db.add(f_inact)
    db.commit()

    adapter = get_storage_adapter()
    with patch("app.routers.documents.run_worker_job"):
        up_act = client.post(
            "/api/documents",
            headers=ga_h,
            files={"file": ("act.jpg", io.BytesIO(_make_jpeg_bytes(40, 40, (11, 22, 33))), "image/jpeg")},
            data={"folder_id": str(f_active["id"])},
        )
        assert up_act.status_code == 200
        d_act_id = up_act.json()["id"]

    # Seed document belonging to deactivated branch with valid physical storage
    inact_key = f"{co_a.id}/{br_inactive.id}/documents/{uuid.uuid4().hex}_inact.jpg"
    inact_bytes = _make_jpeg_bytes(40, 40, (99, 88, 77))
    adapter.save(inact_key, inact_bytes)
    d_inact = Document(
        company_id=co_a.id, branch_id=br_inactive.id, uploaded_by=ga_a.id,
        folder_id=f_inact.id, original_filename="inact_doc.jpg",
        storage_key=inact_key, mime_type="image/jpeg", file_size=len(inact_bytes),
        ocr_status=OcrStatus.COMPLETED,
    )
    d_inact_trashed = Document(
        company_id=co_a.id, branch_id=br_inactive.id, uploaded_by=ga_a.id,
        folder_id=None, original_filename="inact_trashed.jpg",
        storage_key=f"{co_a.id}/{br_inactive.id}/documents/{uuid.uuid4().hex}_trashed.jpg",
        mime_type="image/jpeg", file_size=len(inact_bytes),
        ocr_status=OcrStatus.COMPLETED, deleted_at=datetime.utcnow(),
    )
    adapter.save(d_inact_trashed.storage_key, _make_jpeg_bytes(40, 40, (55, 66, 77)))
    db.add_all([d_inact, d_inact_trashed])
    db.commit()

    # Actor ga_a operates from active br_a1 — must NOT bypass inactive br_inactive on any lifecycle operation
    # 1. delete_document on inactive branch doc -> 400
    r_del = client.delete(f"/api/documents/{d_inact.id}", headers=ga_h)
    assert r_del.status_code == 400
    assert "deactivated branch" in r_del.json()["detail"].lower()

    # 2. reprocess_document on inactive branch doc -> 400
    r_rep = client.post(f"/api/documents/{d_inact.id}/reprocess", headers=ga_h)
    assert r_rep.status_code == 400
    assert "deactivated branch" in r_rep.json()["detail"].lower()

    # 3. restore_document on inactive branch trashed doc -> 400
    r_res = client.post(f"/api/documents/{d_inact_trashed.id}/restore", headers=ga_h)
    assert r_res.status_code == 400
    assert "deactivated branch" in r_res.json()["detail"].lower()

    # 4. update_folder on inactive branch folder -> 400
    r_uf = client.patch(f"/api/folders/{f_inact.id}", headers=ga_h, json={"name": "Still Inactive"})
    assert r_uf.status_code == 400
    assert "deactivated branch" in r_uf.json()["detail"].lower()

    # 5. delete_folder on inactive branch folder (empty) -> 400
    f_inact_empty = Folder(
        company_id=co_a.id, branch_id=br_inactive.id, name="Empty Inactive", normalized_name="empty inactive", depth=1,
    )
    db.add(f_inact_empty)
    db.commit()
    r_df = client.delete(f"/api/folders/{f_inact_empty.id}", headers=ga_h)
    assert r_df.status_code == 400
    assert "deactivated branch" in r_df.json()["detail"].lower()

    # 6. copy_document:
    #    - inactive source branch doc -> active branch folder (even with confirm_cross_branch=True) -> 400
    d_act_row = db.query(Document).filter(Document.id == d_act_id).first()
    d_inact.ocr_status = OcrStatus.COMPLETED
    d_act_row.ocr_status = OcrStatus.COMPLETED
    db.commit()
    r_cp_src_inact = client.post(
        f"/api/documents/{d_inact.id}/copy",
        headers=ga_h,
        json={"target_folder_id": f_active["id"], "confirm_cross_branch": True},
    )
    assert r_cp_src_inact.status_code == 400
    assert "deactivated branch" in r_cp_src_inact.json()["detail"].lower()

    #    - active source branch doc -> inactive destination branch folder -> 400
    r_cp_dst_inact = client.post(
        f"/api/documents/{d_act_id}/copy",
        headers=ga_h,
        json={"target_folder_id": f_inact.id, "confirm_cross_branch": True},
    )
    assert r_cp_dst_inact.status_code == 400
    assert "deactivated branch" in r_cp_dst_inact.json()["detail"].lower()

    # 7. Company-wide folders remain allowed for GLOBAL_ADMIN and denied for ADMIN
    assert client.patch(f"/api/folders/{f_cw['id']}", headers=ga_h, json={"name": "CW Updated"}).status_code == 200
    assert client.patch(f"/api/folders/{f_cw['id']}", headers=ba_single_h, json={"name": "BA Hack"}).status_code == 403
    assert client.post(
        f"/api/documents/{d_act_id}/copy", headers=ga_h, json={"target_folder_id": f_cw["id"]},
    ).status_code == 201
    assert client.delete(f"/api/folders/{f_cw['id']}", headers=ga_h).status_code == 409  # contains active copy

    # 8. Active branch delete, restore (non-copied active doc), reprocess, folder update, and empty folder delete still succeed
    with patch("app.routers.documents.run_worker_job"):
        db.query(Document).filter(Document.id == d_act_id).update({"ocr_status": OcrStatus.COMPLETED})
        db.commit()
        assert client.post(f"/api/documents/{d_act_id}/reprocess", headers=ga_h).status_code == 200

        up_act2 = client.post(
            "/api/documents",
            headers=ga_h,
            files={"file": ("act_restore.jpg", io.BytesIO(_make_jpeg_bytes(42, 42, (120, 40, 200))), "image/jpeg")},
            data={"folder_id": str(f_active["id"])},
        )
        assert up_act2.status_code == 200
        d_act_restore_id = up_act2.json()["id"]
    assert client.delete(f"/api/documents/{d_act_restore_id}", headers=ga_h).status_code == 200
    assert client.post(f"/api/documents/{d_act_restore_id}/restore", headers=ga_h).status_code == 200

    f_act_empty = client.post("/api/folders", headers=ga_h, json={"name": "Temp Empty", "branch_id": br_a1.id}).json()
    assert client.patch(f"/api/folders/{f_act_empty['id']}", headers=ga_h, json={"name": "Temp Renamed"}).status_code == 200
    assert client.delete(f"/api/folders/{f_act_empty['id']}", headers=ga_h).status_code == 200
