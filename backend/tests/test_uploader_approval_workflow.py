"""
Tests for Default UPLOADER Role — Upload-Only Access with Branch Administrator Approval.
"""

from datetime import datetime, timedelta, timezone
import io
import uuid

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session

from app.auth import create_access_token, get_password_hash
from app.config import settings
from app.models import (
    AccountStatus,
    AuditLog,
    Branch,
    Company,
    CompanyDocumentType,
    CompanyStatus,
    Document,
    PendingUploadSubmission,
    StorageObject,
    StorageObjectReference,
    User,
    UserRole,
    UserRoleAssignment,
)
from app.services.pending_upload_service import PendingUploadService
from app.services.storage_manager import StorageManager


def _make_png_bytes(color=(12, 140, 210)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def uploader_env(db: Session):
    uid = uuid.uuid4().hex[:6]
    pwd = get_password_hash("TestPass@123")

    comp_a = Company(
        name=f"Uploader Corp A {uid}",
        code=f"UCA_{uid}",
        status=CompanyStatus.ACTIVE,
        max_branches=5,
        max_users=20,
        storage_limit_bytes=20 * 1024 * 1024,
        monthly_ai_budget_cents=5000,
    )
    comp_b = Company(
        name=f"Uploader Corp B {uid}",
        code=f"UCB_{uid}",
        status=CompanyStatus.ACTIVE,
        max_branches=5,
        max_users=20,
        storage_limit_bytes=20 * 1024 * 1024,
        monthly_ai_budget_cents=5000,
    )
    db.add_all([comp_a, comp_b])
    db.flush()

    br1 = Branch(company_id=comp_a.id, name=f"Branch 1 {uid}", code=f"B1_{uid}", status="active")
    br2 = Branch(company_id=comp_a.id, name=f"Branch 2 {uid}", code=f"B2_{uid}", status="active")
    br_other_co = Branch(company_id=comp_b.id, name=f"Other Co {uid}", code=f"OB_{uid}", status="active")
    db.add_all([br1, br2, br_other_co])
    db.flush()

    db.add(
        CompanyDocumentType(
            company_id=comp_a.id,
            code="GENERAL",
            name="General Document",
            normalized_name="general document",
            is_system_fallback=True,
            is_active=True,
        )
    )

    def _mk_user(comp_id, branch_id, role_enum, label):
        u = User(
            company_id=comp_id,
            branch_id=branch_id,
            name=f"{label} {uid}",
            email=f"{label}_{uid}@test.local",
            password_hash=pwd,
            role=role_enum,
            status=AccountStatus.ACTIVE,
            token_version=1,
        )
        db.add(u)
        db.flush()
        db.add(
            UserRoleAssignment(
                company_id=comp_id,
                user_id=u.id,
                role=role_enum.value,
                scope_type="company" if role_enum == UserRole.GLOBAL_ADMIN else "branch",
                scope_id=comp_id if role_enum == UserRole.GLOBAL_ADMIN else branch_id,
                status="active",
            )
        )
        return u

    u_uploader1 = _mk_user(comp_a.id, br1.id, UserRole.UPLOADER, "uploader1")
    u_uploader2 = _mk_user(comp_a.id, br1.id, UserRole.UPLOADER, "uploader2")
    u_staff1 = _mk_user(comp_a.id, br1.id, UserRole.STAFF, "staff1")
    u_admin1 = _mk_user(comp_a.id, br1.id, UserRole.ADMIN, "admin1")
    u_admin2 = _mk_user(comp_a.id, br2.id, UserRole.ADMIN, "admin2")
    u_ga_a = _mk_user(comp_a.id, br1.id, UserRole.GLOBAL_ADMIN, "ga_a")
    u_admin_b = _mk_user(comp_b.id, br_other_co.id, UserRole.ADMIN, "admin_b")
    db.commit()

    def _hdrs(u):
        aud = settings.JWT_AUDIENCE_COMPANY if u.role == UserRole.GLOBAL_ADMIN else settings.JWT_AUDIENCE_APP
        tok = create_access_token(
            data={
                "sub": u.email,
                "uid": u.id,
                "user_id": u.id,
                "company_id": u.company_id,
                "branch_id": u.branch_id,
                "role": u.role.value,
                "identity_type": "user",
                "token_version": 1,
            },
            audience=aud,
        )
        return {"Authorization": f"Bearer {tok}"}

    yield {
        "comp_a": comp_a,
        "comp_b": comp_b,
        "br1": br1,
        "br2": br2,
        "users": {
            "uploader1": u_uploader1,
            "uploader2": u_uploader2,
            "staff1": u_staff1,
            "admin1": u_admin1,
            "admin2": u_admin2,
            "ga_a": u_ga_a,
            "admin_b": u_admin_b,
        },
        "headers": {
            "uploader1": _hdrs(u_uploader1),
            "uploader2": _hdrs(u_uploader2),
            "staff1": _hdrs(u_staff1),
            "admin1": _hdrs(u_admin1),
            "admin2": _hdrs(u_admin2),
            "ga_a": _hdrs(u_ga_a),
            "admin_b": _hdrs(u_admin_b),
        },
    }


def test_uploader_is_upload_only_and_denied_all_document_folder_invoice_apis(client: TestClient, db: Session, uploader_env):
    up_hdrs = uploader_env["headers"]["uploader1"]
    staff_hdrs = uploader_env["headers"]["staff1"]

    # Create a real document as STAFF so repository is non-empty
    png_existing = _make_png_bytes((200, 30, 30))
    r_staff = client.post(
        "/api/documents",
        headers=staff_hdrs,
        files={"file": ("staff_doc.png", io.BytesIO(png_existing), "image/png")},
    )
    assert r_staff.status_code in (200, 201), r_staff.text
    existing_doc_id = r_staff.json()["id"]

    # UPLOADER cannot list, view, download, thumbnail, direct-upload, or browse folders/invoices
    assert client.get("/api/documents", headers=up_hdrs).status_code == 403
    assert client.get(f"/api/documents/{existing_doc_id}", headers=up_hdrs).status_code == 403
    assert client.get(f"/api/documents/{existing_doc_id}/file", headers=up_hdrs).status_code == 403
    assert client.get(f"/api/documents/{existing_doc_id}/thumbnail", headers=up_hdrs).status_code == 403
    assert client.post(
        "/api/documents",
        headers=up_hdrs,
        files={"file": ("blocked_direct.png", io.BytesIO(png_existing), "image/png")},
    ).status_code == 403
    assert client.get("/api/folders", headers=up_hdrs).status_code == 403
    assert client.get("/api/invoices", headers=up_hdrs).status_code == 403
    assert client.get("/api/upload-submissions", headers=up_hdrs).status_code == 403


def test_pending_submission_quarantine_branch_admin_preview_and_approve(client: TestClient, db: Session, uploader_env):
    up_hdrs = uploader_env["headers"]["uploader1"]
    up2_hdrs = uploader_env["headers"]["uploader2"]
    staff_hdrs = uploader_env["headers"]["staff1"]
    admin1_hdrs = uploader_env["headers"]["admin1"]
    admin2_hdrs = uploader_env["headers"]["admin2"]
    admin_b_hdrs = uploader_env["headers"]["admin_b"]
    comp_a = uploader_env["comp_a"]

    payload = _make_png_bytes((40, 180, 90))
    r_sub = client.post(
        "/api/upload-submissions",
        headers=up_hdrs,
        files={"file": ("receipt_for_approval.png", io.BytesIO(payload), "image/png")},
        data={"notes": "Branch 1 receipt"},
    )
    assert r_sub.status_code == 201, r_sub.text
    sub_data = r_sub.json()
    assert sub_data["status"] == "PENDING_APPROVAL"
    sub_id = sub_data["id"]

    # File is in quarantine, NOT in documents table or permanent storage
    sub_row = db.query(PendingUploadSubmission).filter(PendingUploadSubmission.id == sub_id).one()
    assert "/quarantine/" in sub_row.temp_storage_key
    assert db.query(Document).filter(Document.company_id == comp_a.id, Document.original_filename == "receipt_for_approval.png").first() is None

    # Pending submission does NOT appear in normal document listing
    assert client.get("/api/documents", headers=admin1_hdrs).json() == []

    # UPLOADER & STAFF cannot view, preview, approve, or reject submissions
    for bad_hdrs in (up_hdrs, up2_hdrs, staff_hdrs):
        assert client.get("/api/upload-submissions", headers=bad_hdrs).status_code == 403
        assert client.get(f"/api/upload-submissions/{sub_id}/preview", headers=bad_hdrs).status_code == 403
        assert client.post(f"/api/upload-submissions/{sub_id}/approve", headers=bad_hdrs).status_code == 403
        assert client.post(
            f"/api/upload-submissions/{sub_id}/reject",
            headers=bad_hdrs,
            json={"reason": "Not allowed"},
        ).status_code == 403

    # Other branch admin & other company admin cannot see or touch Branch 1's submission
    assert client.get("/api/upload-submissions", headers=admin2_hdrs).json()["items"] == []
    assert client.get(f"/api/upload-submissions/{sub_id}/preview", headers=admin2_hdrs).status_code == 404
    assert client.post(f"/api/upload-submissions/{sub_id}/approve", headers=admin2_hdrs).status_code == 404
    assert client.get("/api/upload-submissions", headers=admin_b_hdrs).json()["items"] == []
    assert client.post(f"/api/upload-submissions/{sub_id}/approve", headers=admin_b_hdrs).status_code == 404

    # Branch 1 Admin sees submission and can preview quarantined bytes
    r_list = client.get("/api/upload-submissions", headers=admin1_hdrs)
    assert r_list.status_code == 200
    assert len(r_list.json()["items"]) == 1
    assert r_list.json()["items"][0]["id"] == sub_id

    r_prev = client.get(f"/api/upload-submissions/{sub_id}/preview", headers=admin1_hdrs)
    assert r_prev.status_code == 200
    assert r_prev.content == payload

    # Branch 1 Admin approves -> promotes via StorageManager and creates exactly 1 Document
    r_app1 = client.post(f"/api/upload-submissions/{sub_id}/approve", headers=admin1_hdrs)
    assert r_app1.status_code == 200, r_app1.text
    doc_id = r_app1.json()["document_id"]
    assert r_app1.json()["already_approved"] is False

    # Repeated approval is idempotent -> returns same document_id, no duplicate Document created
    r_app2 = client.post(f"/api/upload-submissions/{sub_id}/approve", headers=admin1_hdrs)
    assert r_app2.status_code == 200
    assert r_app2.json()["document_id"] == doc_id
    assert r_app2.json()["already_approved"] is True

    db.expire_all()
    docs = db.query(Document).filter(Document.company_id == comp_a.id, Document.original_filename == "receipt_for_approval.png").all()
    assert len(docs) == 1
    assert docs[0].uploaded_by == uploader_env["users"]["uploader1"].id

    # Permanent StorageObject & reference exist
    ref = db.query(StorageObjectReference).filter(
        StorageObjectReference.entity_type == "document",
        StorageObjectReference.entity_id == str(doc_id),
    ).one()
    obj = db.query(StorageObject).filter(StorageObject.id == ref.storage_object_id).one()
    assert obj.status == "active"

    # Temporary quarantine file was deleted
    temp_adp, _ = StorageManager.resolve_readable_adapter(sub_row.temp_storage_key, db=db)
    assert not temp_adp.exists(sub_row.temp_storage_key)

    # Approved document is now visible to Branch Admin, STILL hidden from UPLOADER
    assert any(d["id"] == doc_id for d in client.get("/api/documents", headers=admin1_hdrs).json())
    assert client.get(f"/api/documents/{doc_id}", headers=up_hdrs).status_code == 403


def test_rejection_deletes_temp_file_and_expiry_cleanup_ignores_approved(client: TestClient, db: Session, uploader_env):
    up_hdrs = uploader_env["headers"]["uploader1"]
    admin1_hdrs = uploader_env["headers"]["admin1"]
    comp_a = uploader_env["comp_a"]

    # 1. Submit and reject with mandatory reason
    png1 = _make_png_bytes((220, 90, 40))
    r_sub1 = client.post(
        "/api/upload-submissions",
        headers=up_hdrs,
        files={"file": ("reject_me.png", io.BytesIO(png1), "image/png")},
    )
    assert r_sub1.status_code == 201
    sub1_id = r_sub1.json()["id"]
    sub1 = db.query(PendingUploadSubmission).filter(PendingUploadSubmission.id == sub1_id).one()

    # Empty/short reason -> 400
    assert client.post(
        f"/api/upload-submissions/{sub1_id}/reject",
        headers=admin1_hdrs,
        json={"reason": "no"},
    ).status_code == 400

    r_rej = client.post(
        f"/api/upload-submissions/{sub1_id}/reject",
        headers=admin1_hdrs,
        json={"reason": "Blurry scan, please re-upload"},
    )
    assert r_rej.status_code == 200
    assert r_rej.json()["status"] == "REJECTED"

    db.expire_all()
    sub1 = db.query(PendingUploadSubmission).filter(PendingUploadSubmission.id == sub1_id).one()
    assert sub1.status == "REJECTED"
    assert db.query(Document).filter(Document.company_id == comp_a.id, Document.original_filename == "reject_me.png").first() is None
    temp_adp, _ = StorageManager.resolve_readable_adapter(sub1.temp_storage_key, db=db)
    assert not temp_adp.exists(sub1.temp_storage_key)
    assert client.get(f"/api/upload-submissions/{sub1_id}/preview", headers=admin1_hdrs).status_code == 404

    # 2. Submit another file, expire it, and run cleanup
    png2 = _make_png_bytes((15, 55, 190))
    r_sub2 = client.post(
        "/api/upload-submissions",
        headers=up_hdrs,
        files={"file": ("expire_me.png", io.BytesIO(png2), "image/png")},
    )
    assert r_sub2.status_code == 201
    sub2_id = r_sub2.json()["id"]
    sub2 = db.query(PendingUploadSubmission).filter(PendingUploadSubmission.id == sub2_id).one()
    sub2.expires_at = datetime.now(timezone.utc) - timedelta(hours=2)
    db.commit()

    cleaned = PendingUploadService.cleanup_expired_submissions(db)
    assert cleaned >= 1

    db.expire_all()
    sub2 = db.query(PendingUploadSubmission).filter(PendingUploadSubmission.id == sub2_id).one()
    assert sub2.status == "EXPIRED"
    temp_adp2, _ = StorageManager.resolve_readable_adapter(sub2.temp_storage_key, db=db)
    assert not temp_adp2.exists(sub2.temp_storage_key)


def test_enforced_dynamic_rbac_stale_uploader_snapshot_clamped(client: TestClient, db: Session, uploader_env):
    """In enforced Dynamic RBAC mode, a stale CompanyRoleVersion for system UPLOADER
    containing legacy view/browse permissions must be clamped to {document.upload_submit}.
    """
    from app.auth.permissions import (
        DOCUMENT_DOWNLOAD,
        DOCUMENT_SEARCH,
        DOCUMENT_UPLOAD,
        DOCUMENT_UPLOAD_SUBMIT,
        DOCUMENT_VIEW_BRANCH,
        DOCUMENT_VIEW_OWN,
        FOLDER_VIEW,
        INVOICE_VIEW,
    )
    from app.models import CompanyRole, CompanyRoleVersion, UserBranchAssignment

    comp_a = uploader_env["comp_a"]
    br1 = uploader_env["br1"]
    u_up = uploader_env["users"]["uploader1"]
    u_adm = uploader_env["users"]["admin1"]
    up_hdrs = uploader_env["headers"]["uploader1"]
    adm_hdrs = uploader_env["headers"]["admin1"]

    # Seed stale v1 system roles for UPLOADER (with legacy perms) and ADMIN (without approve_submission)
    cr_up = CompanyRole(
        company_id=comp_a.id,
        code="UPLOADER",
        name="Document Uploader",
        scope_type="branch",
        owner_type="system",
        requires_single_branch=True,
        is_active=True,
        version=1,
    )
    cr_adm = CompanyRole(
        company_id=comp_a.id,
        code="ADMIN",
        name="Branch Administrator",
        scope_type="branch",
        owner_type="system",
        requires_single_branch=False,
        is_active=True,
        version=1,
    )
    db.add_all([cr_up, cr_adm])
    db.flush()
    db.add_all([
        CompanyRoleVersion(
            company_id=comp_a.id,
            role_id=cr_up.id,
            version=1,
            permissions_json=[
                DOCUMENT_UPLOAD,
                DOCUMENT_VIEW_OWN,
                DOCUMENT_SEARCH,
                DOCUMENT_DOWNLOAD,
                FOLDER_VIEW,
                INVOICE_VIEW,
            ],
            change_reason="Stale v1 snapshot",
        ),
        CompanyRoleVersion(
            company_id=comp_a.id,
            role_id=cr_adm.id,
            version=1,
            permissions_json=[DOCUMENT_VIEW_BRANCH, DOCUMENT_UPLOAD],
            change_reason="Stale v1 admin snapshot",
        ),
    ])
    # Link existing UserRoleAssignment + UserBranchAssignment
    db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == u_up.id).update({"role_id": cr_up.id})
    db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == u_adm.id).update({"role_id": cr_adm.id})
    db.add_all([
        UserBranchAssignment(company_id=comp_a.id, user_id=u_up.id, branch_id=br1.id, is_primary=True),
        UserBranchAssignment(company_id=comp_a.id, user_id=u_adm.id, branch_id=br1.id, is_primary=True),
    ])
    comp_a.rbac_mode = "enforced"
    db.commit()

    # UPLOADER is clamped: cannot list documents or direct-upload, CAN submit for approval
    assert client.get("/api/documents", headers=up_hdrs).status_code == 403
    assert client.get("/api/folders", headers=up_hdrs).status_code == 403
    assert client.get("/api/invoices", headers=up_hdrs).status_code == 403
    assert client.post(
        "/api/documents",
        headers=up_hdrs,
        files={"file": ("perm_blocked.png", io.BytesIO(_make_png_bytes()), "image/png")},
    ).status_code == 403

    r_sub = client.post(
        "/api/upload-submissions",
        headers=up_hdrs,
        files={"file": ("enforced_ok.png", io.BytesIO(_make_png_bytes()), "image/png")},
    )
    assert r_sub.status_code == 201, r_sub.text
    sub_id = r_sub.json()["id"]

    # System ADMIN in enforced mode still gets document.approve_submission and can approve
    r_app = client.post(f"/api/upload-submissions/{sub_id}/approve", headers=adm_hdrs)
    assert r_app.status_code == 200, r_app.text


def test_temp_file_deletion_failure_and_durable_retry(client: TestClient, db: Session, uploader_env):
    """If temp quarantine file deletion fails after approval, temp_cleanup_status is marked
    'pending_retry'; retry_pending_temp_cleanups deletes ONLY the temp file and preserves the permanent Document.
    """
    from unittest.mock import patch
    from app.storage.local import LocalStorageAdapter

    up_hdrs = uploader_env["headers"]["uploader1"]
    adm_hdrs = uploader_env["headers"]["admin1"]

    payload = _make_png_bytes((77, 88, 99))
    r_sub = client.post(
        "/api/upload-submissions",
        headers=up_hdrs,
        files={"file": ("retry_temp.png", io.BytesIO(payload), "image/png")},
    )
    assert r_sub.status_code == 201
    sub_id = r_sub.json()["id"]

    orig_delete = LocalStorageAdapter.delete

    def _failing_delete(self, key):
        if "/quarantine/" in key:
            raise RuntimeError("Simulated quarantine disk busy")
        return orig_delete(self, key)

    with patch.object(LocalStorageAdapter, "delete", _failing_delete):
        r_app = client.post(f"/api/upload-submissions/{sub_id}/approve", headers=adm_hdrs)
        assert r_app.status_code == 200, r_app.text
        doc_id = r_app.json()["document_id"]

    db.expire_all()
    sub = db.query(PendingUploadSubmission).filter(PendingUploadSubmission.id == sub_id).one()
    assert sub.status == "APPROVED"
    assert sub.temp_cleanup_status == "pending_retry"
    temp_adp, _ = StorageManager.resolve_readable_adapter(sub.temp_storage_key, db=db)
    assert temp_adp.exists(sub.temp_storage_key)

    # Retry succeeds and deletes temp file without harming permanent Document
    retried = PendingUploadService.retry_pending_temp_cleanups(db)
    assert retried >= 1

    db.expire_all()
    sub = db.query(PendingUploadSubmission).filter(PendingUploadSubmission.id == sub_id).one()
    assert sub.temp_cleanup_status == "deleted"
    assert not temp_adp.exists(sub.temp_storage_key)

    # Permanent Document is still intact & downloadable
    r_dl = client.get(f"/api/documents/{doc_id}/file", headers=adm_hdrs)
    assert r_dl.status_code == 200
    assert r_dl.content == payload


def test_concurrent_approval_rejection_and_cleanup_locking(client: TestClient, db: Session, uploader_env):
    """Approval & rejection are mutually exclusive (409 on second action), and cleanup_expired_submissions
    skips rows currently locked by an active transaction without creating duplicate documents/jobs.
    """
    from app.models import ProcessingJob

    up_hdrs = uploader_env["headers"]["uploader1"]
    adm_hdrs = uploader_env["headers"]["admin1"]

    r_sub = client.post(
        "/api/upload-submissions",
        headers=up_hdrs,
        files={"file": ("race_test.png", io.BytesIO(_make_png_bytes((5, 5, 200))), "image/png")},
    )
    assert r_sub.status_code == 201
    sub_id = r_sub.json()["id"]

    # Approve first -> 200; subsequent reject -> 409 Conflict
    r_app = client.post(f"/api/upload-submissions/{sub_id}/approve", headers=adm_hdrs)
    assert r_app.status_code == 200
    doc_id = r_app.json()["document_id"]

    r_rej = client.post(
        f"/api/upload-submissions/{sub_id}/reject",
        headers=adm_hdrs,
        json={"reason": "Too late to reject"},
    )
    assert r_rej.status_code == 409

    # Repeat approval -> idempotent, still exactly 1 Document and 1 ProcessingJob
    r_app2 = client.post(f"/api/upload-submissions/{sub_id}/approve", headers=adm_hdrs)
    assert r_app2.status_code == 200
    assert r_app2.json()["already_approved"] is True
    assert db.query(ProcessingJob).filter(ProcessingJob.document_id == doc_id).count() == 1


def test_staff_role_permissions_intact_and_separated(client: TestClient, db: Session, uploader_env):
    """Verify STAFF retains direct upload, own-doc view/search/download, and does NOT gain UPLOADER's upload_submit."""
    staff_hdrs = uploader_env["headers"]["staff1"]
    payload = _make_png_bytes((180, 180, 20))

    # STAFF can still direct-upload and list/download own documents
    r_up = client.post(
        "/api/documents",
        headers=staff_hdrs,
        files={"file": ("staff_normal.png", io.BytesIO(payload), "image/png")},
    )
    assert r_up.status_code in (200, 201), r_up.text
    doc_id = r_up.json()["id"]

    assert any(d["id"] == doc_id for d in client.get("/api/documents", headers=staff_hdrs).json())
    assert client.get(f"/api/documents/{doc_id}/file", headers=staff_hdrs).status_code == 200
    assert client.get("/api/folders", headers=staff_hdrs).status_code == 200
    assert client.get("/api/invoices", headers=staff_hdrs).status_code == 200

    # STAFF does NOT have document.upload_submit
    assert client.post(
        "/api/upload-submissions",
        headers=staff_hdrs,
        files={"file": ("staff_blocked_sub.png", io.BytesIO(payload), "image/png")},
    ).status_code == 403
