"""
Track 2 Phase 2B Automated Tests: Document Integration, Moves, and Logical Copying.

Covers:
- Single and batch upload folder assignment + role/branch/company validation
- Document move & atomic bulk-move with role matrix, independent source/dest checks, and no branch reassignment
- Logical folder/document copy with shared StorageObjectReference lifecycle, 200-doc cap, and rollback guarantees
- Cross-branch copy rules & explicit confirmation; ADMIN blocked from company-wide document copies
- Review/extraction lazy-initialization independence (zero inherited approval, edits, jobs, or invoice copies)
- Retention-protected, generated-invoice, Trash, and purged-document copy safeguards
- Folder/Unfiled filtering across listing, search, company archive, and formula-safe CSV exports
- Track 1 document classification preservation through upload, move, and copy
"""

import io
import secrets
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.auth import create_access_token, get_password_hash
from sqlalchemy import text
from app.auth.permissions import DOCUMENT_COPY, DOCUMENT_MOVE_FOLDER
from app.auth.role_permissions import (
    ROLE_ADMIN,
    ROLE_GLOBAL_ADMIN,
    ROLE_MASTER_ADMIN,
    ROLE_PERMISSIONS,
    ROLE_STAFF,
    ROLE_UPLOADER,
)
from app.database import SessionLocal
from app.main import app
from app.models import (
    AccountStatus,
    AuditLog,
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
)
from app.services.document_type_service import DocumentTypeService
from app.services.storage_manager import StorageManager
from app.services.template_service import TemplateResolver
from app.storage import get_storage_adapter


def _make_jpeg_bytes(w: int = 40, h: int = 40, color: tuple = (10, 20, 30)) -> bytes:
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
def phase2b_env(db):
    tag = uuid.uuid4().hex[:8]
    pwd = get_password_hash("Password@123")

    ma = MasterAdmin(
        name=f"Master P2B {tag}",
        email=f"ma_2b_{tag}@example.com",
        password_hash=pwd,
        status=AccountStatus.ACTIVE,
    )
    db.add(ma)

    co_a = Company(name=f"Alpha 2B {tag}", code=f"A2B_{tag}", gstin="33AABCA1234F1Z5")
    co_b = Company(name=f"Beta 2B {tag}", code=f"B2B_{tag}", gstin="29AABCB1234F1Z5")
    db.add_all([co_a, co_b])
    db.flush()

    br_a1 = Branch(company_id=co_a.id, name="Alpha Branch 1", code=f"A2B1_{tag}")
    br_a2 = Branch(company_id=co_a.id, name="Alpha Branch 2", code=f"A2B2_{tag}")
    br_inactive = Branch(company_id=co_a.id, name="Alpha Inactive", code=f"A2BI_{tag}", status="inactive")
    br_b1 = Branch(company_id=co_b.id, name="Beta Branch 1", code=f"B2B1_{tag}")
    db.add_all([br_a1, br_a2, br_inactive, br_b1])
    db.flush()

    DocumentTypeService.provision_company_defaults(db, co_a.id)
    DocumentTypeService.provision_company_defaults(db, co_b.id)

    ga_a = User(
        company_id=co_a.id, branch_id=br_a1.id, name="Alpha GA",
        email=f"ga_2b_{tag}@example.com", password_hash=pwd,
        role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE,
    )
    ba_a1 = User(
        company_id=co_a.id, branch_id=br_a1.id, name="Alpha BA1",
        email=f"ba1_2b_{tag}@example.com", password_hash=pwd,
        role=UserRole.ADMIN, status=AccountStatus.ACTIVE,
    )
    ba_a2 = User(
        company_id=co_a.id, branch_id=br_a2.id, name="Alpha BA2",
        email=f"ba2_2b_{tag}@example.com", password_hash=pwd,
        role=UserRole.ADMIN, status=AccountStatus.ACTIVE,
    )
    staff_a1 = User(
        company_id=co_a.id, branch_id=br_a1.id, name="Alpha Staff1",
        email=f"st1_2b_{tag}@example.com", password_hash=pwd,
        role=UserRole.STAFF, status=AccountStatus.ACTIVE,
    )
    uploader_a1 = User(
        company_id=co_a.id, branch_id=br_a1.id, name="Alpha Uploader1",
        email=f"up1_2b_{tag}@example.com", password_hash=pwd,
        role=UserRole.UPLOADER, status=AccountStatus.ACTIVE,
    )
    ga_b = User(
        company_id=co_b.id, branch_id=br_b1.id, name="Beta GA",
        email=f"gb_2b_{tag}@example.com", password_hash=pwd,
        role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE,
    )
    db.add_all([ga_a, ba_a1, ba_a2, staff_a1, uploader_a1, ga_b])
    db.flush()

    db.add_all([
        UserRoleAssignment(user_id=ga_a.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=co_a.id),
        UserRoleAssignment(user_id=ba_a1.id, role="ADMIN", scope_type="branch", scope_id=br_a1.id),
        UserRoleAssignment(user_id=ba_a2.id, role="ADMIN", scope_type="branch", scope_id=br_a2.id),
        UserRoleAssignment(user_id=staff_a1.id, role="STAFF", scope_type="branch", scope_id=br_a1.id),
        UserRoleAssignment(user_id=uploader_a1.id, role="UPLOADER", scope_type="branch", scope_id=br_a1.id),
        UserRoleAssignment(user_id=ga_b.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=co_b.id),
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
        "ma_headers": {"Authorization": f"Bearer {ma_tok}"},
        "co_a": co_a,
        "co_b": co_b,
        "br_a1": br_a1,
        "br_a2": br_a2,
        "br_inactive": br_inactive,
        "br_b1": br_b1,
        "ga_a": ga_a,
        "ba_a1": ba_a1,
        "ba_a2": ba_a2,
        "staff_a1": staff_a1,
        "uploader_a1": uploader_a1,
        "ga_b": ga_b,
        "ga_headers": {"Authorization": f"Bearer {_tok(ga_a)}"},
        "ba1_headers": {"Authorization": f"Bearer {_tok(ba_a1, 'app')}"},
        "ba2_headers": {"Authorization": f"Bearer {_tok(ba_a2, 'app')}"},
        "staff_headers": {"Authorization": f"Bearer {_tok(staff_a1, 'app')}"},
        "uploader_headers": {"Authorization": f"Bearer {_tok(uploader_a1, 'app')}"},
        "gb_headers": {"Authorization": f"Bearer {_tok(ga_b)}"},
    }

    _cleanup_company(db, co_a.id)
    _cleanup_company(db, co_b.id)
    db.query(MasterAdmin).filter(MasterAdmin.id == ma.id).delete(synchronize_session=False)
    db.commit()


def test_upload_folder_assignment_single_batch_and_validation(phase2b_env, db):
    client = phase2b_env["client"]
    ga_h = phase2b_env["ga_headers"]
    ba1_h = phase2b_env["ba1_headers"]
    st_h = phase2b_env["staff_headers"]
    up_h = phase2b_env["uploader_headers"]
    gb_h = phase2b_env["gb_headers"]
    co_a = phase2b_env["co_a"]
    br_a1 = phase2b_env["br_a1"]
    br_a2 = phase2b_env["br_a2"]
    br_inactive = phase2b_env["br_inactive"]

    f_b1 = client.post("/api/folders", headers=ga_h, json={"name": "Branch1 Uploads", "branch_id": br_a1.id}).json()
    f_b2 = client.post("/api/folders", headers=ga_h, json={"name": "Branch2 Uploads", "branch_id": br_a2.id}).json()
    f_cw = client.post("/api/folders", headers=ga_h, json={"name": "Company Shared"}).json()
    f_b_other_co = client.post("/api/folders", headers=gb_h, json={"name": "Beta Folder"}).json()
    f_del = client.post("/api/folders", headers=ga_h, json={"name": "Deleted Folder", "branch_id": br_a1.id}).json()
    assert client.delete(f"/api/folders/{f_del['id']}", headers=ga_h).status_code == 200
    f_inactive = Folder(company_id=co_a.id, branch_id=br_inactive.id, name="Inactive Folder", normalized_name="inactive folder", depth=1)
    db.add(f_inactive)
    db.commit()

    with patch("app.routers.documents.run_worker_job"):
        # 1. Omitted folder_id -> Unfiled (folder_id=None) + preserves existing upload behavior
        r_unfiled = client.post(
            "/api/documents",
            headers=up_h,
            files={"file": ("unfiled.jpg", io.BytesIO(_make_jpeg_bytes(40, 40, (1, 1, 1))), "image/jpeg")},
        )
        assert r_unfiled.status_code == 200
        assert r_unfiled.json()["folder_id"] is None

        # 2. Single upload by STAFF, UPLOADER, ADMIN into branch folder and company-wide folder
        r_st = client.post(
            "/api/documents",
            headers=st_h,
            files={"file": ("staff_b1.jpg", io.BytesIO(_make_jpeg_bytes(40, 40, (2, 2, 2))), "image/jpeg")},
            data={"folder_id": str(f_b1["id"])},
        )
        assert r_st.status_code == 200
        assert r_st.json()["folder_id"] == f_b1["id"]
        assert r_st.json()["folder_name"] == "Branch1 Uploads"

        r_up_cw = client.post(
            "/api/documents",
            headers=up_h,
            files={"file": ("uploader_cw.jpg", io.BytesIO(_make_jpeg_bytes(40, 40, (3, 3, 3))), "image/jpeg")},
            data={"folder_id": str(f_cw["id"])},
        )
        assert r_up_cw.status_code == 200
        assert r_up_cw.json()["folder_id"] == f_cw["id"]
        assert r_up_cw.json()["branch_id"] == br_a1.id

        # 3. Multi-file upload on /api/documents AND /api/documents/batch with folder_id
        r_multi = client.post(
            "/api/documents",
            headers=ba1_h,
            files=[
                ("files", ("m1.jpg", io.BytesIO(_make_jpeg_bytes(40, 40, (4, 4, 4))), "image/jpeg")),
                ("files", ("m2.jpg", io.BytesIO(_make_jpeg_bytes(40, 40, (5, 5, 5))), "image/jpeg")),
            ],
            data={"folder_id": str(f_b1["id"])},
        )
        assert r_multi.status_code == 200
        assert r_multi.json()["successful"] == 2
        assert all(item["document"]["folder_id"] == f_b1["id"] for item in r_multi.json()["results"])

        r_batch = client.post(
            "/api/documents/batch",
            headers=ga_h,
            files=[
                ("files", ("b1.jpg", io.BytesIO(_make_jpeg_bytes(40, 40, (6, 6, 6))), "image/jpeg")),
                ("files", ("b2.jpg", io.BytesIO(_make_jpeg_bytes(40, 40, (7, 7, 7))), "image/jpeg")),
            ],
            data={"folder_id": str(f_cw["id"])},
        )
        assert r_batch.status_code == 200
        assert r_batch.json()["successful"] == 2
        assert all(item["document"]["folder_id"] == f_cw["id"] for item in r_batch.json()["results"])

        pre_docs = db.query(Document).filter(Document.company_id == co_a.id).count()
        pre_objs = db.query(StorageObject).filter(StorageObject.company_id == co_a.id).count()

        # 4. Negative cases (missing, deleted, cross-company, unreadable other branch -> 404; readable wrong branch / inactive -> 400)
        bad_cases = [
            (ga_h, 99999999, 404),
            (ga_h, f_del["id"], 404),
            (ga_h, f_b_other_co["id"], 404),
            (ba1_h, f_b2["id"], 404),
            (ga_h, f_b2["id"], 400),
            (ga_h, f_inactive.id, 400),
        ]
        for hdrs, fid, expected_code in bad_cases:
            p = _make_jpeg_bytes(40, 40, (8, 8, 8))
            resp_s = client.post(
                "/api/documents",
                headers=hdrs,
                files={"file": ("bad.jpg", io.BytesIO(p), "image/jpeg")},
                data={"folder_id": str(fid)},
            )
            assert resp_s.status_code == expected_code
            resp_b = client.post(
                "/api/documents/batch",
                headers=hdrs,
                files=[("files", ("bad_b.jpg", io.BytesIO(p), "image/jpeg"))],
                data={"folder_id": str(fid)},
            )
            assert resp_b.status_code == expected_code

        db.expire_all()
        assert db.query(Document).filter(Document.company_id == co_a.id).count() == pre_docs
        assert db.query(StorageObject).filter(StorageObject.company_id == co_a.id).count() == pre_objs
        assert db.query(Folder).filter(Folder.company_id == co_a.id, Folder.name.ilike("%unfiled%")).count() == 0


def test_move_documents_and_bulk_move_authorization_branch_rules_and_atomicity(phase2b_env, db):
    assert DOCUMENT_MOVE_FOLDER in ROLE_PERMISSIONS[ROLE_GLOBAL_ADMIN]
    assert DOCUMENT_MOVE_FOLDER in ROLE_PERMISSIONS[ROLE_ADMIN]
    assert DOCUMENT_MOVE_FOLDER not in ROLE_PERMISSIONS[ROLE_STAFF]
    assert DOCUMENT_MOVE_FOLDER not in ROLE_PERMISSIONS[ROLE_UPLOADER]
    assert DOCUMENT_MOVE_FOLDER not in ROLE_PERMISSIONS[ROLE_MASTER_ADMIN]

    client = phase2b_env["client"]
    ga_h = phase2b_env["ga_headers"]
    ba1_h = phase2b_env["ba1_headers"]
    ba2_h = phase2b_env["ba2_headers"]
    st_h = phase2b_env["staff_headers"]
    up_h = phase2b_env["uploader_headers"]
    ma_h = phase2b_env["ma_headers"]
    gb_h = phase2b_env["gb_headers"]
    co_a = phase2b_env["co_a"]
    br_a1 = phase2b_env["br_a1"]
    br_a2 = phase2b_env["br_a2"]
    br_inactive = phase2b_env["br_inactive"]

    f_b1 = client.post("/api/folders", headers=ga_h, json={"name": "Br1 MoveTarget", "branch_id": br_a1.id}).json()
    f_b2 = client.post("/api/folders", headers=ga_h, json={"name": "Br2 MoveTarget", "branch_id": br_a2.id}).json()
    f_cw = client.post("/api/folders", headers=ga_h, json={"name": "CW MoveTarget"}).json()
    f_other_co = client.post("/api/folders", headers=gb_h, json={"name": "Beta Folder"}).json()

    with patch("app.routers.documents.run_worker_job"):
        d_b1_a = client.post("/api/documents?allow_duplicate=true", headers=ba1_h, files={"file": ("m_a.jpg", io.BytesIO(_make_jpeg_bytes(40, 40, (11, 1, 1))), "image/jpeg")}).json()
        d_b1_b = client.post("/api/documents?allow_duplicate=true", headers=ba1_h, files={"file": ("m_b.jpg", io.BytesIO(_make_jpeg_bytes(41, 41, (200, 10, 10))), "image/jpeg")}).json()
        d_b2 = client.post("/api/documents?allow_duplicate=true", headers=ba2_h, files={"file": ("m_b2.jpg", io.BytesIO(_make_jpeg_bytes(42, 42, (10, 200, 10))), "image/jpeg")}).json()

    # Denied roles: STAFF, UPLOADER, MASTER_ADMIN
    for denied_h in (st_h, up_h, ma_h):
        assert client.post(f"/api/documents/{d_b1_a['id']}/move", headers=denied_h, json={"target_folder_id": f_b1["id"]}).status_code == 403
        assert client.post("/api/documents/bulk-move", headers=denied_h, json={"document_ids": [d_b1_a["id"]], "target_folder_id": f_b1["id"]}).status_code == 403

    # Cross-branch move rejected even for GLOBAL_ADMIN (no silent branch reassignment!)
    assert client.post(f"/api/documents/{d_b1_a['id']}/move", headers=ga_h, json={"target_folder_id": f_b2["id"]}).status_code == 400
    assert db.query(Document).filter(Document.id == d_b1_a["id"]).first().branch_id == br_a1.id

    # Branch Admin of br_a1 cannot move doc in br_a2 (404 anti-enumeration) or move into other company folder (404)
    assert client.post(f"/api/documents/{d_b2['id']}/move", headers=ba1_h, json={"target_folder_id": f_b1["id"]}).status_code == 404
    assert client.post(f"/api/documents/{d_b1_a['id']}/move", headers=ba1_h, json={"target_folder_id": f_other_co["id"]}).status_code == 404

    # Branch Admin of br_a1 cannot move into company-wide folder (403)
    assert client.post(f"/api/documents/{d_b1_a['id']}/move", headers=ba1_h, json={"target_folder_id": f_cw["id"]}).status_code == 403

    # Branch Admin CAN move within assigned branch and back to Unfiled
    mv_in = client.post(f"/api/documents/{d_b1_a['id']}/move", headers=ba1_h, json={"target_folder_id": f_b1["id"]})
    assert mv_in.status_code == 200 and mv_in.json()["folder_id"] == f_b1["id"]

    mv_unfiled = client.post(f"/api/documents/{d_b1_a['id']}/move", headers=ba1_h, json={"target_folder_id": None})
    assert mv_unfiled.status_code == 200 and mv_unfiled.json()["folder_id"] is None

    # GLOBAL_ADMIN CAN move both br_a1 and br_a2 docs into company-wide folder preserving original branch_ids
    assert client.post(f"/api/documents/{d_b1_a['id']}/move", headers=ga_h, json={"target_folder_id": f_cw["id"]}).status_code == 200
    assert client.post(f"/api/documents/{d_b2['id']}/move", headers=ga_h, json={"target_folder_id": f_cw["id"]}).status_code == 200
    db.expire_all()
    assert db.query(Document).filter(Document.id == d_b1_a["id"]).first().branch_id == br_a1.id
    assert db.query(Document).filter(Document.id == d_b2["id"]).first().branch_id == br_a2.id

    # Folder visibility does NOT let ADMIN pull br_a1 doc out of company-wide folder (403) nor touch br_a2 doc inside f_cw (404)
    assert client.post(f"/api/documents/{d_b1_a['id']}/move", headers=ba1_h, json={"target_folder_id": f_b1["id"]}).status_code == 403
    assert client.post(f"/api/documents/{d_b2['id']}/move", headers=ba1_h, json={"target_folder_id": f_b1["id"]}).status_code == 404

    # Bulk-move atomicity: mixing valid d_b1_b and out-of-branch d_b2 fails all-or-nothing
    assert client.post(f"/api/documents/{d_b1_a['id']}/move", headers=ga_h, json={"target_folder_id": None}).status_code == 200
    bad_bulk = client.post(
        "/api/documents/bulk-move",
        headers=ga_h,
        json={"document_ids": [d_b1_a["id"], d_b2["id"]], "target_folder_id": f_b1["id"]},
    )
    assert bad_bulk.status_code == 400
    db.expire_all()
    assert db.query(Document).filter(Document.id == d_b1_a["id"]).first().folder_id is None

    # Valid bulk-move moves both docs atomically and emits sanitized audit logs
    good_bulk = client.post(
        "/api/documents/bulk-move",
        headers=ba1_h,
        json={"document_ids": [d_b1_a["id"], d_b1_b["id"]], "target_folder_id": f_b1["id"]},
    )
    assert good_bulk.status_code == 200 and good_bulk.json()["moved_count"] == 2
    audits = db.query(AuditLog).filter(AuditLog.company_id == co_a.id, AuditLog.action == "document.move").all()
    assert len(audits) >= 2
    assert all("ocr_text" not in a.event_metadata for a in audits)

    # Inactive branch document cannot be moved
    inact_doc = Document(
        company_id=co_a.id, branch_id=br_inactive.id, uploaded_by=phase2b_env["ga_a"].id,
        original_filename="inactive.jpg", storage_key=f"inact_{uuid.uuid4().hex}",
        mime_type="image/jpeg", file_size=10, ocr_status=OcrStatus.UPLOADED,
    )
    db.add(inact_doc)
    db.commit()
    mv_inact = client.post(f"/api/documents/{inact_doc.id}/move", headers=ga_h, json={"target_folder_id": f_cw["id"]})
    assert mv_inact.status_code == 400


def test_copy_folder_structure_with_docs_cross_branch_cap_and_rollback(phase2b_env, db, monkeypatch):
    assert DOCUMENT_COPY in ROLE_PERMISSIONS[ROLE_GLOBAL_ADMIN]
    assert DOCUMENT_COPY in ROLE_PERMISSIONS[ROLE_ADMIN]
    assert DOCUMENT_COPY not in ROLE_PERMISSIONS[ROLE_STAFF]
    assert DOCUMENT_COPY not in ROLE_PERMISSIONS[ROLE_UPLOADER]
    assert DOCUMENT_COPY not in ROLE_PERMISSIONS[ROLE_MASTER_ADMIN]

    client = phase2b_env["client"]
    ga_h = phase2b_env["ga_headers"]
    ba1_h = phase2b_env["ba1_headers"]
    ba2_h = phase2b_env["ba2_headers"]
    st_h = phase2b_env["staff_headers"]
    co_a = phase2b_env["co_a"]
    br_a1 = phase2b_env["br_a1"]
    br_a2 = phase2b_env["br_a2"]

    # Build CW tree: CW_Parent -> CW_Child
    cw_parent = client.post("/api/folders", headers=ga_h, json={"name": "CW Source"}).json()
    cw_child = client.post("/api/folders", headers=ga_h, json={"name": "CW Child", "parent_folder_id": cw_parent["id"]}).json()
    b2_dest = client.post("/api/folders", headers=ga_h, json={"name": "Br2 Dest", "branch_id": br_a2.id}).json()
    b1_dest = client.post("/api/folders", headers=ga_h, json={"name": "Br1 Dest", "branch_id": br_a1.id}).json()

    with patch("app.routers.documents.run_worker_job"):
        d_b1 = client.post(
            "/api/documents",
            headers=ba1_h,
            files={"file": ("cw_b1.jpg", io.BytesIO(_make_jpeg_bytes(40, 40, (21, 22, 23))), "image/jpeg")},
            data={"folder_id": str(cw_parent["id"])},
        ).json()
        d_b2 = client.post(
            "/api/documents",
            headers=ba2_h,
            files={"file": ("cw_b2.jpg", io.BytesIO(_make_jpeg_bytes(40, 40, (24, 25, 26))), "image/jpeg")},
            data={"folder_id": str(cw_child["id"])},
        ).json()
    db.query(Document).filter(Document.id.in_([d_b1["id"], d_b2["id"]])).update(
        {"ocr_status": OcrStatus.COMPLETED}, synchronize_session=False
    )
    db.commit()

    # 1. Copy structure WITHOUT documents (include_documents=False)
    struct_copy = client.post(
        f"/api/folders/{cw_parent['id']}/copy",
        headers=ga_h,
        json={"target_parent_folder_id": None, "new_name": "CW Structure Copy", "include_documents": False},
    )
    assert struct_copy.status_code == 201
    assert struct_copy.json()["folders_copied"] == 2
    assert struct_copy.json()["documents_copied"] == 0

    # 2. STAFF denied (403)
    assert client.post(f"/api/folders/{cw_parent['id']}/copy", headers=st_h, json={"include_documents": False}).status_code == 403

    # 3. ADMIN CANNOT copy company-wide folder with documents (403), nor copy single doc inside company-wide folder (403)
    assert client.post(
        f"/api/folders/{cw_parent['id']}/copy",
        headers=ba1_h,
        json={"target_parent_folder_id": b1_dest["id"], "include_documents": True},
    ).status_code == 403
    assert client.post(
        f"/api/documents/{d_b1['id']}/copy",
        headers=ba1_h,
        json={"target_folder_id": b1_dest["id"]},
    ).status_code == 403

    # 4. GLOBAL_ADMIN company-wide -> company-wide copy preserves each doc's source branch_id
    cw_to_cw = client.post(
        f"/api/folders/{cw_parent['id']}/copy",
        headers=ga_h,
        json={"target_parent_folder_id": None, "new_name": "CW Full Copy", "include_documents": True},
    )
    assert cw_to_cw.status_code == 201
    cw_data = cw_to_cw.json()
    assert cw_data["folders_copied"] == 2
    assert cw_data["documents_copied"] == 2
    assert cw_data["cross_branch_reassigned"] is False
    copied_docs = db.query(Document).filter(Document.id.in_(cw_data["copied_document_ids"])).all()
    assert sorted([(d.copied_from_document_id, d.branch_id) for d in copied_docs]) == sorted([
        (d_b1["id"], br_a1.id),
        (d_b2["id"], br_a2.id),
    ])

    # 5. GLOBAL_ADMIN company-wide -> branch-specific requires explicit confirmation; assigns destination branch to copies only
    no_confirm = client.post(
        f"/api/folders/{cw_parent['id']}/copy",
        headers=ga_h,
        json={"target_parent_folder_id": b2_dest["id"], "include_documents": True, "confirm_cross_branch": False},
    )
    assert no_confirm.status_code == 400
    assert "confirm_cross_branch" in no_confirm.json()["detail"]

    with_confirm = client.post(
        f"/api/folders/{cw_parent['id']}/copy",
        headers=ga_h,
        json={"target_parent_folder_id": b2_dest["id"], "include_documents": True, "confirm_cross_branch": True},
    )
    assert with_confirm.status_code == 201
    cb_data = with_confirm.json()
    assert cb_data["cross_branch_reassigned"] is True
    assert cb_data["documents_copied"] == 2
    cb_docs = db.query(Document).filter(Document.id.in_(cb_data["copied_document_ids"])).all()
    assert all(d.branch_id == br_a2.id for d in cb_docs)
    db.expire_all()
    # Original source docs keep original branches
    assert db.query(Document).filter(Document.id == d_b1["id"]).first().branch_id == br_a1.id
    assert db.query(Document).filter(Document.id == d_b2["id"]).first().branch_id == br_a2.id

    # 6. Transaction rollback if attach_reference fails mid-copy
    pre_folders = db.query(Folder).filter(Folder.company_id == co_a.id).count()
    pre_docs = db.query(Document).filter(Document.company_id == co_a.id).count()
    pre_refs = db.query(StorageObjectReference).filter(StorageObjectReference.company_id == co_a.id).count()

    orig_attach = StorageManager.attach_reference
    calls = {"n": 0}

    def _fail_second_attach(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("Simulated mid-copy storage failure")
        return orig_attach(*args, **kwargs)

    monkeypatch.setattr(StorageManager, "attach_reference", staticmethod(_fail_second_attach))
    with pytest.raises(RuntimeError):
        client.post(
            f"/api/folders/{cw_parent['id']}/copy",
            headers=ga_h,
            json={"target_parent_folder_id": None, "new_name": "Rollback Target", "include_documents": True},
        )
    monkeypatch.undo()
    db.expire_all()
    assert db.query(Folder).filter(Folder.company_id == co_a.id).count() == pre_folders
    assert db.query(Document).filter(Document.company_id == co_a.id).count() == pre_docs
    assert db.query(StorageObjectReference).filter(StorageObjectReference.company_id == co_a.id).count() == pre_refs

    # 7. Synchronous 200-document cap (200 passes, 201 fails clearly)
    cap_folder = client.post("/api/folders", headers=ga_h, json={"name": "Cap Source", "branch_id": br_a1.id}).json()
    payload = _make_jpeg_bytes(20, 20, (55, 66, 77))
    cap_obj, _ = StorageManager.store_and_register_object(
        db,
        data=payload,
        storage_key=f"{co_a.id}/{br_a1.id}/documents/{uuid.uuid4().hex}/cap_shared",
        category="uploaded_document",
        ownership_scope="company",
        company_id=co_a.id,
        branch_id=br_a1.id,
        entity_type="document",
        entity_id="cap_seed",
    )
    for i in range(200):
        d = Document(
            company_id=co_a.id, branch_id=br_a1.id, folder_id=cap_folder["id"],
            uploaded_by=phase2b_env["ga_a"].id, original_filename=f"cap_{i}.jpg",
            storage_key=f"{co_a.id}/{br_a1.id}/documents/{uuid.uuid4().hex}/cap_{i}",
            mime_type="image/jpeg", file_size=len(payload), ocr_status=OcrStatus.COMPLETED,
        )
        db.add(d)
        db.flush()
        StorageManager.attach_reference(
            db, storage_object_id=cap_obj.id, ownership_scope="company",
            company_id=co_a.id, owner_key=f"company:{co_a.id}",
            entity_type="document", entity_id=str(d.id), lifecycle_state="active",
        )
    db.commit()

    ok_200 = client.post(
        f"/api/folders/{cap_folder['id']}/copy",
        headers=ba1_h,
        json={"target_parent_folder_id": b1_dest["id"], "include_documents": True},
    )
    assert ok_200.status_code == 201
    assert ok_200.json()["documents_copied"] == 200

    # Add 1 more doc -> 201 active docs -> rejected with 400 and zero partial copies
    d_201 = Document(
        company_id=co_a.id, branch_id=br_a1.id, folder_id=cap_folder["id"],
        uploaded_by=phase2b_env["ga_a"].id, original_filename="cap_201.jpg",
        storage_key=f"{co_a.id}/{br_a1.id}/documents/{uuid.uuid4().hex}/cap_201",
        mime_type="image/jpeg", file_size=len(payload), ocr_status=OcrStatus.COMPLETED,
    )
    db.add(d_201)
    db.flush()
    StorageManager.attach_reference(
        db, storage_object_id=cap_obj.id, ownership_scope="company",
        company_id=co_a.id, owner_key=f"company:{co_a.id}",
        entity_type="document", entity_id=str(d_201.id), lifecycle_state="active",
    )
    db.commit()

    pre_cap_folders = db.query(Folder).filter(Folder.company_id == co_a.id).count()
    over_cap = client.post(
        f"/api/folders/{cap_folder['id']}/copy",
        headers=ba1_h,
        json={"target_parent_folder_id": None, "new_name": "Cap Overflow", "include_documents": True},
    )
    assert over_cap.status_code == 400
    assert "200" in over_cap.json()["detail"]
    db.expire_all()
    assert db.query(Folder).filter(Folder.company_id == co_a.id).count() == pre_cap_folders


def test_shared_storage_cleanup_retention_generated_invoice_and_trash_guards(phase2b_env, db):
    client = phase2b_env["client"]
    ga_h = phase2b_env["ga_headers"]
    ba1_h = phase2b_env["ba1_headers"]
    co_a = phase2b_env["co_a"]
    br_a1 = phase2b_env["br_a1"]
    adp = get_storage_adapter()

    src_folder = client.post("/api/folders", headers=ga_h, json={"name": "Guards Src", "branch_id": br_a1.id}).json()
    dst_folder = client.post("/api/folders", headers=ga_h, json={"name": "Guards Dst", "branch_id": br_a1.id}).json()

    payload = _make_jpeg_bytes(45, 45, (88, 99, 11))
    with patch("app.routers.documents.run_worker_job"):
        r_up = client.post(
            "/api/documents",
            headers=ba1_h,
            files={"file": ("shared_src.jpg", io.BytesIO(payload), "image/jpeg")},
            data={"folder_id": str(src_folder["id"])},
        )
        assert r_up.status_code == 200
        src_id = r_up.json()["id"]
    db.query(Document).filter(Document.id == src_id).update({"ocr_status": OcrStatus.COMPLETED}, synchronize_session=False)
    db.commit()

    db.expire_all()
    used_before = db.query(Company).filter(Company.id == co_a.id).first().storage_used_bytes
    objs_before = db.query(StorageObject).filter(StorageObject.company_id == co_a.id).count()

    # Copy single doc -> shared StorageObject, zero quota increase, valid download on both
    r_cp = client.post(
        f"/api/documents/{src_id}/copy",
        headers=ba1_h,
        json={"target_folder_id": dst_folder["id"]},
    )
    assert r_cp.status_code == 201
    cp_id = r_cp.json()["id"]
    assert r_cp.json()["copied_from_document_id"] == src_id

    db.expire_all()
    assert db.query(StorageObject).filter(StorageObject.company_id == co_a.id).count() == objs_before
    assert db.query(Company).filter(Company.id == co_a.id).first().storage_used_bytes == used_before

    refs = db.query(StorageObjectReference).filter(
        StorageObjectReference.company_id == co_a.id,
        StorageObjectReference.entity_type == "document",
        StorageObjectReference.entity_id.in_([str(src_id), str(cp_id)]),
        StorageObjectReference.lifecycle_state == "active",
    ).all()
    assert len(refs) == 2
    shared_obj = db.query(StorageObject).filter(StorageObject.id == refs[0].storage_object_id).first()

    # Permanently delete the copy -> physical file, source doc, and quota MUST remain intact
    assert client.delete(f"/api/documents/{cp_id}/permanent", headers=ba1_h).status_code == 200
    db.expire_all()
    assert adp.exists(shared_obj.storage_key)
    assert db.query(Company).filter(Company.id == co_a.id).first().storage_used_bytes == used_before
    assert client.get(f"/api/documents/{src_id}/file", headers=ba1_h).status_code == 200

    # Trash doc copy guard + explicit folder skipped_trashed_count
    with patch("app.routers.documents.run_worker_job"):
        r_tr = client.post(
            "/api/documents",
            headers=ba1_h,
            files={"file": ("trash_me.jpg", io.BytesIO(_make_jpeg_bytes(45, 45, (12, 13, 14))), "image/jpeg")},
            data={"folder_id": str(src_folder["id"])},
        )
        tr_id = r_tr.json()["id"]
    assert client.delete(f"/api/documents/{tr_id}", headers=ba1_h).status_code == 200
    tr_cp = client.post(f"/api/documents/{tr_id}/copy", headers=ba1_h, json={"target_folder_id": dst_folder["id"]})
    assert tr_cp.status_code == 409

    # Copying src_folder now copies active `src_id` and skips `tr_id` explicitly
    f_cp = client.post(
        f"/api/folders/{src_folder['id']}/copy",
        headers=ba1_h,
        json={"target_parent_folder_id": dst_folder["id"], "include_documents": True},
    )
    assert f_cp.status_code == 201
    assert f_cp.json()["documents_copied"] == 1
    assert f_cp.json()["skipped_trashed_count"] == 1
    second_cp_id = f_cp.json()["copied_document_ids"][0]

    # Retention-protected StorageObject blocks copy (409)
    shared_obj.is_retention_protected = True
    shared_obj.retention_reason = "approved_sales_invoice"
    db.commit()
    assert client.post(f"/api/documents/{src_id}/copy", headers=ba1_h, json={"target_folder_id": dst_folder["id"]}).status_code == 409
    shared_obj.is_retention_protected = False
    shared_obj.retention_reason = None
    db.commit()

    # Generated outbound sales invoice doc blocks copy (409)
    with patch("app.routers.documents.run_worker_job"):
        r_gen = client.post(
            "/api/documents",
            headers=ba1_h,
            files={"file": ("gen_src.jpg", io.BytesIO(_make_jpeg_bytes(46, 46, (210, 50, 50))), "image/jpeg")},
            data={"folder_id": str(src_folder["id"])},
        )
        assert r_gen.status_code == 200
        gen_doc_id = r_gen.json()["id"]

    gst_reg = GstRegistration(
        company_id=co_a.id, gstin=f"33AABCS{secrets.randbelow(9000) + 1000}D1Z5", legal_name="LegalCo",
        state_code="33", state_name="Tamil Nadu", registered_address="Chennai",
    )
    db.add(gst_reg)
    db.flush()
    gen_inv = Invoice(
        company_id=co_a.id, branch_id=br_a1.id, gst_registration_id=gst_reg.id,
        document_id=gen_doc_id, kind="generated", status="approved",
        invoice_number="SI-GUARD-1", taxable_amount=Decimal("10.00"), grand_total=Decimal("10.00"),
    )
    db.add(gen_inv)
    db.commit()
    assert client.post(f"/api/documents/{gen_doc_id}/copy", headers=ba1_h, json={"target_folder_id": dst_folder["id"]}).status_code == 409

    # Last-reference physical purge releases shared StorageObject and company quota completely
    assert client.delete(f"/api/documents/{tr_id}/permanent", headers=ba1_h).status_code == 200
    assert client.delete(f"/api/documents/{second_cp_id}/permanent", headers=ba1_h).status_code == 200
    assert adp.exists(shared_obj.storage_key)  # src_id still active!
    assert client.delete(f"/api/documents/{src_id}/permanent", headers=ba1_h).status_code == 200
    db.expire_all()
    assert not adp.exists(shared_obj.storage_key)
    assert db.query(Company).filter(Company.id == co_a.id).first().storage_used_bytes == len(_make_jpeg_bytes(46, 46, (210, 50, 50)))


def test_copy_establishes_independent_review_and_extraction_without_inheriting_approval(phase2b_env, db):
    client = phase2b_env["client"]
    ga_h = phase2b_env["ga_headers"]
    co_a = phase2b_env["co_a"]
    br_a1 = phase2b_env["br_a1"]
    ga_a = phase2b_env["ga_a"]

    f_src = client.post("/api/folders", headers=ga_h, json={"name": "Review Src", "branch_id": br_a1.id}).json()
    f_dst = client.post("/api/folders", headers=ga_h, json={"name": "Review Dst", "branch_id": br_a1.id}).json()
    tmpl_v = TemplateResolver.resolve_template(db, co_a.id, br_a1.id, "gst_invoice")

    # Upload a real file so StorageObject exists, then attach approved extraction, edits, job, and supplier copy
    payload = _make_jpeg_bytes(40, 40, (90, 80, 70))
    with patch("app.routers.documents.run_worker_job"):
        r_up = client.post(
            "/api/documents",
            headers=ga_h,
            files={"file": ("approved_src.jpg", io.BytesIO(payload), "image/jpeg")},
            data={"folder_id": str(f_src["id"]), "document_type": "gst_invoice"},
        )
        assert r_up.status_code == 200
        src_id = r_up.json()["id"]
    db.query(Document).filter(Document.id == src_id).update({"ocr_status": OcrStatus.COMPLETED}, synchronize_session=False)
    db.commit()

    src_doc = db.query(Document).filter(Document.id == src_id).first()
    valid_json = {
        "seller": {"name": "Verified Seller", "gstin": "33AABCT1332L1Z1", "state_code": "33"},
        "buyer": {"name": "Verified Buyer", "gstin": "33AABCT1332L1Z1", "state_code": "33"},
        "invoice": {"number": "INV-APPR-1", "date": "2026-11-10"},
        "items": [{"sl": 1, "description": "Service", "qty": "1", "rate": 100.0, "amount": 100.0}],
        "totals": {"taxable_value": 100.0, "cgst": 9.0, "sgst": 9.0, "grand_total": 118.0},
    }
    import json
    src_doc.ocr_status = OcrStatus.COMPLETED
    src_doc.ocr_text = "RAW OCR TEXT FROM SOURCE"
    src_doc.structured_data = json.dumps(valid_json)
    src_doc.invoice_number = "INV-APPR-1"
    src_doc.seller_name = "Verified Seller"
    src_doc.grand_total = Decimal("118.00")
    src_doc.template_version_id = tmpl_v.id
    db.flush()

    src_ext = DocumentExtraction(
        document_id=src_doc.id,
        template_version_id=tmpl_v.id,
        data=valid_json,
        raw_text="RAW OCR TEXT FROM SOURCE",
        validation_flags=[],
        status="approved",
        reviewed_by=ga_a.id,
        reviewed_at=datetime.utcnow(),
        version=3,
    )
    db.add(src_ext)
    db.flush()
    db.add(ExtractionEdit(
        document_extraction_id=src_ext.id,
        field_path="totals.grand_total",
        old_value=999.0,
        new_value=118.0,
        edited_by=ga_a.id,
    ))
    inv_copy = Invoice(
        company_id=co_a.id, branch_id=br_a1.id, document_id=src_doc.id,
        kind="copy", status="available", invoice_number="INV-APPR-1",
    )
    db.add(inv_copy)
    db.flush()
    db.add(SupplierInvoiceCopy(
        invoice_id=inv_copy.id, company_id=co_a.id, document_id=src_doc.id,
        copy_version=1, is_current=True, source_data_hash="abc",
        pdf_storage_key=f"generated_invoice_{src_doc.id}.pdf", pdf_sha256="def",
    ))
    db.commit()

    # Guard against any AI execution during copy
    with patch("app.ai.service.AIExecutionService.extract_document", side_effect=AssertionError("AI must not run on copy")):
        r_cp = client.post(
            f"/api/documents/{src_id}/copy",
            headers=ga_h,
            json={"target_folder_id": f_dst["id"]},
        )
    assert r_cp.status_code == 201
    cp_id = r_cp.json()["id"]

    db.expire_all()
    # Immediately after copy: zero Extraction, ExtractionEdit, ProcessingJob, Invoice, or SupplierInvoiceCopy for copy!
    assert db.query(DocumentExtraction).filter(DocumentExtraction.document_id == cp_id).first() is None
    assert db.query(ProcessingJob).filter(ProcessingJob.document_id == cp_id).first() is None
    assert db.query(Invoice).filter(Invoice.document_id == cp_id).first() is None
    assert db.query(SupplierInvoiceCopy).filter(SupplierInvoiceCopy.document_id == cp_id).first() is None

    # Lazy initialization via review.py creates independent unapproved state
    ext_resp = client.get(f"/api/documents/{cp_id}/extraction", headers=ga_h)
    assert ext_resp.status_code == 200
    ext_json = ext_resp.json()
    assert ext_json["status"] in ("extracted", "needs_review")
    assert ext_json["status"] != "approved"
    assert ext_json["reviewed_by"] is None
    assert ext_json["reviewed_at"] is None
    assert ext_json["version"] == 1
    assert ext_json["edits_count"] == 0

    edits_resp = client.get(f"/api/documents/{cp_id}/edits", headers=ga_h)
    assert edits_resp.status_code == 200
    assert edits_resp.json() == []

    # Mutating & approving the copy leaves source DocumentExtraction untouched
    edited_copy = dict(valid_json)
    edited_copy["invoice"] = {"number": "INV-COPY-2", "date": "2026-11-10"}
    assert client.post(
        f"/api/documents/{cp_id}/review/save",
        headers=ga_h,
        json={"version": 1, "data": edited_copy},
    ).status_code == 200
    assert client.post(
        f"/api/documents/{cp_id}/review/approve",
        headers=ga_h,
        json={"override": False},
    ).status_code == 200

    db.expire_all()
    src_ext_after = db.query(DocumentExtraction).filter(DocumentExtraction.document_id == src_id).first()
    assert src_ext_after.version == 3
    assert src_ext_after.data["invoice"]["number"] == "INV-APPR-1"

    # Copying a FAILED source doc clears failure text & sets UPLOADED
    with patch("app.routers.documents.run_worker_job"):
        r_fail_src = client.post(
            "/api/documents",
            headers=ga_h,
            files={"file": ("failed_src.jpg", io.BytesIO(_make_jpeg_bytes(40, 40, (91, 92, 93))), "image/jpeg")},
            data={"folder_id": str(f_src["id"])},
        ).json()
    fail_doc = db.query(Document).filter(Document.id == r_fail_src["id"]).first()
    fail_doc.ocr_status = OcrStatus.FAILED
    fail_doc.ocr_text = "Cloud OCR failed due to internal error"
    db.commit()

    # Phase 2D-C Item E: Copying a FAILED source doc is rejected safely (409) without stranding
    r_fail_cp = client.post(f"/api/documents/{fail_doc.id}/copy", headers=ga_h, json={"target_folder_id": f_dst["id"]})
    assert r_fail_cp.status_code == 409


def test_folder_filtering_search_csv_export_scoping_and_track1_regression(phase2b_env, db):
    client = phase2b_env["client"]
    ga_h = phase2b_env["ga_headers"]
    ba1_h = phase2b_env["ba1_headers"]
    st_h = phase2b_env["staff_headers"]
    gb_h = phase2b_env["gb_headers"]
    co_a = phase2b_env["co_a"]
    br_a1 = phase2b_env["br_a1"]
    br_a2 = phase2b_env["br_a2"]

    # Track 1 custom document type created for co_a
    cdt_resp = client.post(
        "/api/company/document-types",
        headers=ga_h,
        json={"name": "Purchase Order 2B", "description": "Custom PO", "supports_invoice_subtype": False},
    )
    assert cdt_resp.status_code == 201
    cdt_id = cdt_resp.json()["id"]

    # Formula-injection folder name test for CSV export + company-wide folder + branch2 folder
    f_formula = client.post("/api/folders", headers=ga_h, json={"name": "=CMD('calc')", "branch_id": br_a1.id}).json()
    f_cw = client.post("/api/folders", headers=ga_h, json={"name": "Shared Tax Archive"}).json()
    f_b2 = client.post("/api/folders", headers=ga_h, json={"name": "Branch2 Only", "branch_id": br_a2.id}).json()
    f_other = client.post("/api/folders", headers=gb_h, json={"name": "Other Tenant"}).json()

    with patch("app.routers.documents.run_worker_job"):
        d_st_new = client.post(
            "/api/documents?allow_duplicate=true",
            headers=st_h,
            files={"file": ("staff_cw_recent.jpg", io.BytesIO(_make_jpeg_bytes(40, 40, (101, 1, 1))), "image/jpeg")},
            data={"folder_id": str(f_cw["id"]), "document_type_id": str(cdt_id)},
        ).json()
        d_ga_cw = client.post(
            "/api/documents?allow_duplicate=true",
            headers=ga_h,
            files={"file": ("ga_cw_hidden.jpg", io.BytesIO(_make_jpeg_bytes(41, 41, (10, 200, 10))), "image/jpeg")},
            data={"folder_id": str(f_cw["id"])},
        ).json()
        d_formula = client.post(
            "/api/documents?allow_duplicate=true",
            headers=ba1_h,
            files={"file": ("formula_doc.jpg", io.BytesIO(_make_jpeg_bytes(42, 42, (10, 10, 220))), "image/jpeg")},
            data={"folder_id": str(f_formula["id"]), "document_type_id": str(cdt_id)},
        ).json()
        d_unfiled = client.post(
            "/api/documents?allow_duplicate=true",
            headers=ba1_h,
            files={"file": ("unfiled_only.jpg", io.BytesIO(_make_jpeg_bytes(43, 43, (220, 10, 10))), "image/jpeg")},
        ).json()

    # Also add an aged (>30d) staff doc in f_cw to confirm 30-day policy applies inside folder filter & search
    old_st_doc = Document(
        company_id=co_a.id, branch_id=br_a1.id, uploaded_by=phase2b_env["staff_a1"].id,
        folder_id=f_cw["id"], original_filename="staff_cw_aged.jpg",
        storage_key=f"aged_{uuid.uuid4().hex}", mime_type="image/jpeg", file_size=20,
        ocr_status=OcrStatus.COMPLETED, ocr_text="unique_aged_staff_keyword",
        created_at=datetime.utcnow() - timedelta(days=40),
    )
    db.add(old_st_doc)
    db.commit()

    # 1. Listing & Search filters respect DocumentAccessPolicy
    st_list = client.get(f"/api/documents?folder_id={f_cw['id']}", headers=st_h).json()
    assert [d["id"] for d in st_list] == [d_st_new["id"]]

    ga_list = client.get(f"/api/documents?folder_id={f_cw['id']}", headers=ga_h).json()
    assert {d["id"] for d in ga_list} == {d_st_new["id"], d_ga_cw["id"], old_st_doc.id}

    uf_list = client.get("/api/documents?unfiled_only=true", headers=ga_h).json()
    assert [d["id"] for d in uf_list] == [d_unfiled["id"]]

    # Conflicting filters & inaccessible folders
    assert client.get(f"/api/documents?folder_id={f_cw['id']}&unfiled_only=true", headers=ga_h).status_code == 400
    assert client.get(f"/api/documents?folder_id={f_other['id']}", headers=ga_h).status_code == 404
    assert client.get(f"/api/documents?folder_id={f_b2['id']}", headers=ba1_h).status_code == 404

    # Search endpoint + list search path with folder filter
    st_search = client.get(f"/api/documents/search?folder_id={f_cw['id']}&q=unique_aged_staff_keyword", headers=st_h).json()
    assert st_search["total"] == 0
    ga_search = client.get(f"/api/documents/search?folder_id={f_cw['id']}&q=unique_aged_staff_keyword", headers=ga_h).json()
    assert [item["id"] for item in ga_search["items"]] == [old_st_doc.id]

    # Company archive endpoint folder filter
    comp_arch = client.get(f"/api/company/documents?folder_id={f_formula['id']}", headers=ga_h).json()
    assert [d["id"] for d in comp_arch] == [d_formula["id"]]

    # CSV export with folder_id & OWASP formula-injection neutralization
    csv_resp = client.get(f"/api/dashboard/export/csv?export_type=documents&folder_id={f_formula['id']}", headers=ga_h)
    assert csv_resp.status_code == 200
    csv_text = csv_resp.text
    assert "Folder ID,Folder Name" in csv_text
    assert "'=CMD('calc')" in csv_text
    assert "formula_doc.jpg" in csv_text
    assert "unfiled_only.jpg" not in csv_text

    # Unfiled CSV export
    uf_csv = client.get("/api/dashboard/export/csv?export_type=documents&unfiled_only=true", headers=ga_h)
    assert uf_csv.status_code == 200
    assert "unfiled_only.jpg" in uf_csv.text
    assert "formula_doc.jpg" not in uf_csv.text

    # Track 1 classification preserved across copy
    db.query(Document).filter(Document.id == d_formula["id"]).update({"ocr_status": OcrStatus.COMPLETED}, synchronize_session=False)
    db.commit()
    cp_t1 = client.post(
        f"/api/documents/{d_formula['id']}/copy",
        headers=ba1_h,
        json={"target_folder_id": f_formula["id"]},
    )
    assert cp_t1.status_code == 201
    assert cp_t1.json()["document_type_id"] == cdt_id
    assert cp_t1.json()["invoice_type"] is None


def test_cross_branch_copy_policy_admin_vs_global_admin_and_race_and_csv_lifecycle(phase2b_env, db, monkeypatch):
    """
    Phase 2B Remediation Verification:
    1. Multi-branch ADMIN (assigned to BOTH br_a1 and br_a2) is strictly 403-denied on:
       - B1 -> B2 document copy (even with confirm_cross_branch=True)
       - B1 -> B2 folder copy (both include_documents=True and include_documents=False)
       - Company-wide -> B1 folder copy (both include_documents=True and include_documents=False)
       while same-branch B1 -> B1 copies (doc, empty structure, folder+docs) succeed.
    2. GLOBAL_ADMIN B1 -> B2 doc & folder+docs copies require confirm_cross_branch=true
       and isolate destination branch_id without mutating source branch_id.
    3. Concurrent empty-root deletion during copy_folder returns 404 (not unhandled ValueError).
    4. CSV exports for failed-jobs and invoices with folder_id/unfiled_only exclude trashed & purged docs.
    """
    from app.services.folder_service import FolderService

    client = phase2b_env["client"]
    ga_h = phase2b_env["ga_headers"]
    co_a = phase2b_env["co_a"]
    br_a1 = phase2b_env["br_a1"]
    br_a2 = phase2b_env["br_a2"]

    # Provision a multi-branch ADMIN explicitly assigned to BOTH br_a1 and br_a2
    tag = uuid.uuid4().hex[:8]
    multi_admin = User(
        company_id=co_a.id,
        branch_id=br_a1.id,
        name="Multi Branch Admin",
        email=f"mba_{tag}@example.com",
        password_hash=get_password_hash("Password@123"),
        role=UserRole.ADMIN,
        status=AccountStatus.ACTIVE,
    )
    db.add(multi_admin)
    db.flush()
    db.add_all([
        UserRoleAssignment(user_id=multi_admin.id, role="ADMIN", scope_type="branch", scope_id=br_a1.id),
        UserRoleAssignment(user_id=multi_admin.id, role="ADMIN", scope_type="branch", scope_id=br_a2.id),
    ])
    db.commit()
    mba_tok = create_access_token({
        "sub": multi_admin.email, "user_id": multi_admin.id, "company_id": co_a.id,
        "branch_id": br_a1.id, "role": UserRole.ADMIN.value,
        "portal": "app", "token_version": multi_admin.token_version,
    }, audience="app")
    mba_h = {"Authorization": f"Bearer {mba_tok}"}

    f_cw_empty = client.post("/api/folders", headers=ga_h, json={"name": f"CW Empty {tag}"}).json()
    f_b1_src = client.post("/api/folders", headers=ga_h, json={"name": f"B1 Src {tag}", "branch_id": br_a1.id}).json()
    f_b1_dst = client.post("/api/folders", headers=ga_h, json={"name": f"B1 Dst {tag}", "branch_id": br_a1.id}).json()
    f_b2_dst = client.post("/api/folders", headers=ga_h, json={"name": f"B2 Dst {tag}", "branch_id": br_a2.id}).json()

    with patch("app.routers.documents.run_worker_job"):
        d_b1 = client.post(
            "/api/documents?allow_duplicate=true",
            headers=mba_h,
            files={"file": ("b1_src_doc.jpg", io.BytesIO(_make_jpeg_bytes(40, 40, (31, 41, 51))), "image/jpeg")},
            data={"folder_id": str(f_b1_src["id"])},
        ).json()
    db.query(Document).filter(Document.id == d_b1["id"]).update({"ocr_status": OcrStatus.COMPLETED}, synchronize_session=False)
    db.commit()

    # 1. Multi-branch ADMIN strictly denied (403) across branches and from company-wide folders
    assert client.post(
        f"/api/documents/{d_b1['id']}/copy",
        headers=mba_h,
        json={"target_folder_id": f_b2_dst["id"], "confirm_cross_branch": True},
    ).status_code == 403
    assert client.post(
        f"/api/folders/{f_b1_src['id']}/copy",
        headers=mba_h,
        json={"target_parent_folder_id": f_b2_dst["id"], "include_documents": True, "confirm_cross_branch": True},
    ).status_code == 403
    assert client.post(
        f"/api/folders/{f_b1_src['id']}/copy",
        headers=mba_h,
        json={"target_parent_folder_id": f_b2_dst["id"], "include_documents": False},
    ).status_code == 403
    assert client.post(
        f"/api/folders/{f_cw_empty['id']}/copy",
        headers=mba_h,
        json={"target_parent_folder_id": f_b1_dst["id"], "include_documents": False},
    ).status_code == 403
    assert client.post(
        f"/api/documents/{d_b1['id']}/copy",
        headers=mba_h,
        json={"target_folder_id": f_cw_empty["id"], "confirm_cross_branch": True},
    ).status_code == 403
    assert client.post(
        f"/api/folders/{f_cw_empty['id']}/copy",
        headers=mba_h,
        json={"target_parent_folder_id": f_b1_dst["id"], "include_documents": True, "confirm_cross_branch": True},
    ).status_code == 403

    # Multi-branch ADMIN same-branch B1 -> B1 copies succeed (doc, structure-only, folder+docs)
    same_doc = client.post(
        f"/api/documents/{d_b1['id']}/copy",
        headers=mba_h,
        json={"target_folder_id": f_b1_dst["id"]},
    )
    assert same_doc.status_code == 201 and same_doc.json()["branch_id"] == br_a1.id
    same_struct = client.post(
        f"/api/folders/{f_b1_src['id']}/copy",
        headers=mba_h,
        json={"target_parent_folder_id": f_b1_dst["id"], "new_name": f"B1 Struct {tag}", "include_documents": False},
    )
    assert same_struct.status_code == 201 and same_struct.json()["documents_copied"] == 0
    same_full = client.post(
        f"/api/folders/{f_b1_src['id']}/copy",
        headers=mba_h,
        json={"target_parent_folder_id": f_b1_dst["id"], "new_name": f"B1 Full {tag}", "include_documents": True},
    )
    assert same_full.status_code == 201 and same_full.json()["documents_copied"] == 1

    # 2. GLOBAL_ADMIN B1 -> B2 requires confirm_cross_branch=true and assigns destination branch cleanly
    doc_no_confirm = client.post(
        f"/api/documents/{d_b1['id']}/copy",
        headers=ga_h,
        json={"target_folder_id": f_b2_dst["id"], "confirm_cross_branch": False},
    )
    assert doc_no_confirm.status_code == 400 and "confirm_cross_branch" in doc_no_confirm.json()["detail"]

    doc_with_confirm = client.post(
        f"/api/documents/{d_b1['id']}/copy",
        headers=ga_h,
        json={"target_folder_id": f_b2_dst["id"], "confirm_cross_branch": True},
    )
    assert doc_with_confirm.status_code == 201
    assert doc_with_confirm.json()["branch_id"] == br_a2.id
    assert doc_with_confirm.json()["copied_from_document_id"] == d_b1["id"]

    fld_no_confirm = client.post(
        f"/api/folders/{f_b1_src['id']}/copy",
        headers=ga_h,
        json={"target_parent_folder_id": f_b2_dst["id"], "include_documents": True, "confirm_cross_branch": False},
    )
    assert fld_no_confirm.status_code == 400 and "confirm_cross_branch" in fld_no_confirm.json()["detail"]

    fld_with_confirm = client.post(
        f"/api/folders/{f_b1_src['id']}/copy",
        headers=ga_h,
        json={"target_parent_folder_id": f_b2_dst["id"], "include_documents": True, "confirm_cross_branch": True},
    )
    assert fld_with_confirm.status_code == 201
    assert fld_with_confirm.json()["cross_branch_reassigned"] is True
    assert fld_with_confirm.json()["documents_copied"] == 1
    copied_in_b2 = db.query(Document).filter(Document.id == fld_with_confirm.json()["copied_document_ids"][0]).first()
    assert copied_in_b2.branch_id == br_a2.id
    db.expire_all()
    assert db.query(Document).filter(Document.id == d_b1["id"]).first().branch_id == br_a1.id

    # 3. Concurrent empty-root deletion between lock-id discovery and FOR UPDATE lock returns 404 (never ValueError/500)
    f_race = client.post("/api/folders", headers=ga_h, json={"name": f"Race Delete {tag}", "branch_id": br_a1.id}).json()
    orig_collect = FolderService._collect_copy_lock_ids.__func__

    def _collect_then_concurrent_delete(cls, sess, cid, root_id, target_parent_id):
        res = orig_collect(cls, sess, cid, root_id, target_parent_id)
        if root_id == f_race["id"]:
            s2 = SessionLocal()
            try:
                f_row = s2.query(Folder).filter(Folder.id == root_id).first()
                f_row.deleted_at = datetime.utcnow()
                s2.commit()
            finally:
                s2.close()
        return res

    monkeypatch.setattr(FolderService, "_collect_copy_lock_ids", classmethod(_collect_then_concurrent_delete))
    race_resp = client.post(
        f"/api/folders/{f_race['id']}/copy",
        headers=ga_h,
        json={"target_parent_folder_id": f_b1_dst["id"], "include_documents": False},
    )
    monkeypatch.undo()
    assert race_resp.status_code == 404

    # 4. CSV failed-jobs & invoices folder/unfiled exports exclude soft-deleted and purged documents
    f_csv = client.post("/api/folders", headers=ga_h, json={"name": f"CSV Lifecycle {tag}", "branch_id": br_a1.id}).json()
    now = datetime.utcnow()
    d_act_f = Document(company_id=co_a.id, branch_id=br_a1.id, uploaded_by=phase2b_env["ga_a"].id, folder_id=f_csv["id"], original_filename=f"csv_act_f_{tag}.pdf", storage_key=f"csv1_{tag}", mime_type="application/pdf", file_size=10, ocr_status=OcrStatus.FAILED)
    d_tr_f = Document(company_id=co_a.id, branch_id=br_a1.id, uploaded_by=phase2b_env["ga_a"].id, folder_id=f_csv["id"], original_filename=f"csv_trash_f_{tag}.pdf", storage_key=f"csv2_{tag}", mime_type="application/pdf", file_size=10, ocr_status=OcrStatus.FAILED, deleted_at=now)
    d_pg_f = Document(company_id=co_a.id, branch_id=br_a1.id, uploaded_by=phase2b_env["ga_a"].id, folder_id=f_csv["id"], original_filename=f"csv_purged_f_{tag}.pdf", storage_key=f"csv3_{tag}", mime_type="application/pdf", file_size=10, ocr_status=OcrStatus.FAILED, deleted_at=now, purged_at=now)
    d_act_u = Document(company_id=co_a.id, branch_id=br_a1.id, uploaded_by=phase2b_env["ga_a"].id, folder_id=None, original_filename=f"csv_act_u_{tag}.pdf", storage_key=f"csv4_{tag}", mime_type="application/pdf", file_size=10, ocr_status=OcrStatus.FAILED)
    d_tr_u = Document(company_id=co_a.id, branch_id=br_a1.id, uploaded_by=phase2b_env["ga_a"].id, folder_id=None, original_filename=f"csv_trash_u_{tag}.pdf", storage_key=f"csv5_{tag}", mime_type="application/pdf", file_size=10, ocr_status=OcrStatus.FAILED, deleted_at=now)
    db.add_all([d_act_f, d_tr_f, d_pg_f, d_act_u, d_tr_u])
    db.flush()

    for idx, doc_row in enumerate([d_act_f, d_tr_f, d_pg_f, d_act_u, d_tr_u], start=1):
        db.add(ProcessingJob(
            company_id=co_a.id, branch_id=br_a1.id, document_id=doc_row.id,
            job_type="ocr_extract", status="failed", error_code="ERR_TEST",
        ))
        db.add(Invoice(
            company_id=co_a.id, branch_id=br_a1.id, document_id=doc_row.id,
            kind="copy", status="available", invoice_number=f"INV-CSV-{idx}-{tag}",
            taxable_amount=Decimal("10.00"), grand_total=Decimal("10.00"),
        ))
    db.commit()

    fj_folder_csv = client.get(f"/api/dashboard/export/csv?export_type=failed-jobs&folder_id={f_csv['id']}", headers=ga_h)
    assert fj_folder_csv.status_code == 200
    assert f"csv_act_f_{tag}.pdf" in fj_folder_csv.text
    assert f"csv_trash_f_{tag}.pdf" not in fj_folder_csv.text
    assert f"csv_purged_f_{tag}.pdf" not in fj_folder_csv.text

    fj_unfiled_csv = client.get("/api/dashboard/export/csv?export_type=failed-jobs&unfiled_only=true", headers=ga_h)
    assert fj_unfiled_csv.status_code == 200
    assert f"csv_act_u_{tag}.pdf" in fj_unfiled_csv.text
    assert f"csv_trash_u_{tag}.pdf" not in fj_unfiled_csv.text

    inv_folder_csv = client.get(f"/api/dashboard/export/csv?export_type=invoices&folder_id={f_csv['id']}", headers=ga_h)
    assert inv_folder_csv.status_code == 200
    assert f"INV-CSV-1-{tag}" in inv_folder_csv.text
    assert f"INV-CSV-2-{tag}" not in inv_folder_csv.text
    assert f"INV-CSV-3-{tag}" not in inv_folder_csv.text

    inv_unfiled_csv = client.get("/api/dashboard/export/csv?export_type=invoices&unfiled_only=true", headers=ga_h)
    assert inv_unfiled_csv.status_code == 200
    assert f"INV-CSV-4-{tag}" in inv_unfiled_csv.text
    assert f"INV-CSV-5-{tag}" not in inv_unfiled_csv.text
