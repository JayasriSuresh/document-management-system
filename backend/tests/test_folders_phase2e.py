"""
Phase 2E — Final Hardening Verification Suite.

Covers:
  - 2E-1: Folder -> Document canonical lock order in FolderService.copy_document
          (concurrent copy_document + move_documents with zero deadlocks,
           anti-enumeration before target lock, and under-lock revalidation).
  - 2E-2: Inactive-branch enforcement on user-initiated permanent delete and
          classification update, while automated StorageManager.purge_expired_trash
          continues to work on inactive branches.
"""

import hashlib
import io
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from PIL import Image

from app.auth import get_password_hash
from app.auth.role_permissions import ROLE_GLOBAL_ADMIN, ROLE_PERMISSIONS
from app.context import AuthContext
from app.database import SessionLocal
from app.models import (
    AccountStatus,
    Branch,
    Company,
    CompanyStatus,
    Document,
    Folder,
    OcrStatus,
    User,
    UserRole,
    UserRoleAssignment,
)
from app.services.folder_service import FolderService
from app.services.storage_manager import StorageManager
from app.storage import get_storage_adapter
from app.storage.local import LocalStorageAdapter


def _make_jpeg_bytes(w=40, h=40, color=(20, 100, 180)) -> bytes:
    img = Image.new("RGB", (w, h), color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _login(client, email: str, password: str) -> dict:
    resp = client.post("/api/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, f"Login failed for {email}: {resp.text}"
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _make_ga_ctx(company: Company, branch: Branch, user: User) -> AuthContext:
    return AuthContext(
        user_id=user.id,
        user_email=user.email,
        user_name=user.name,
        role=UserRole.GLOBAL_ADMIN,
        company_id=company.id,
        company_name=company.name,
        company_code=company.code,
        company_status=company.status,
        branch_id=branch.id,
        branch_name=branch.name,
        branch_code=branch.code,
        permissions=set(ROLE_PERMISSIONS[ROLE_GLOBAL_ADMIN]),
        assignments=(),
    )


def _create_doc(db, *, company: Company, branch: Branch, user: User, filename: str, folder_id: int | None = None) -> Document:
    raw = _make_jpeg_bytes()
    adp = get_storage_adapter()
    key = LocalStorageAdapter.build_original_key(company.id, branch.id, uuid.uuid4().hex)

    resv = StorageManager.reserve_bytes(
        db,
        company_id=company.id,
        user_id=user.id,
        category="uploaded_document",
        estimated_bytes=len(raw),
        filename=filename,
        target_storage_key=key,
    )
    adp.save(resv.staged_storage_key, raw)

    doc = Document(
        company_id=company.id,
        branch_id=branch.id,
        folder_id=folder_id,
        uploaded_by=user.id,
        original_filename=filename,
        storage_key=key,
        mime_type="image/jpeg",
        file_size=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
        ocr_status=OcrStatus.COMPLETED,
        ocr_text="Completed OCR",
        structured_data='{"invoice":{"number":"INV-2E"}}',
    )
    db.add(doc)
    db.flush()

    StorageManager.finalize_reservation_and_promote(
        db,
        reservation_id=resv.id,
        target_storage_key=key,
        category="uploaded_document",
        ownership_scope="company",
        company_id=company.id,
        branch_id=branch.id,
        entity_type="document",
        entity_id=str(doc.id),
        original_filename=filename,
        mime_type="image/jpeg",
        actor_id=user.id,
        adapter=adp,
    )
    db.commit()
    db.refresh(doc)
    return doc


@pytest.fixture
def phase2e_tenants(db):
    suffix = uuid.uuid4().hex[:6]
    pwd = "Phase2E@123"
    pwd_hash = get_password_hash(pwd)

    c1 = Company(
        name=f"P2E Corp One {suffix}",
        code=f"P2E1_{suffix}".upper(),
        status=CompanyStatus.ACTIVE,
        storage_limit_bytes=50 * 1024 * 1024,
        storage_used_bytes=0,
        storage_reserved_bytes=0,
    )
    c2 = Company(
        name=f"P2E Corp Two {suffix}",
        code=f"P2E2_{suffix}".upper(),
        status=CompanyStatus.ACTIVE,
        storage_limit_bytes=50 * 1024 * 1024,
        storage_used_bytes=0,
        storage_reserved_bytes=0,
    )
    db.add_all([c1, c2])
    db.flush()

    b1 = Branch(company_id=c1.id, name="P2E Branch A", code=f"B1_{suffix}", status="active")
    b1_other = Branch(company_id=c1.id, name="P2E Branch B", code=f"B2_{suffix}", status="active")
    b2 = Branch(company_id=c2.id, name="P2E C2 Branch", code=f"B3_{suffix}", status="active")
    db.add_all([b1, b1_other, b2])
    db.flush()

    u_ga = User(
        company_id=c1.id,
        branch_id=b1.id,
        name="C1 GA",
        email=f"p2e_ga_{suffix}@test.local",
        password_hash=pwd_hash,
        role=UserRole.GLOBAL_ADMIN,
        status=AccountStatus.ACTIVE,
    )
    u_admin_b2 = User(
        company_id=c1.id,
        branch_id=b1_other.id,
        name="C1 Admin B2",
        email=f"p2e_admin_b2_{suffix}@test.local",
        password_hash=pwd_hash,
        role=UserRole.ADMIN,
        status=AccountStatus.ACTIVE,
    )
    u_c2_ga = User(
        company_id=c2.id,
        branch_id=b2.id,
        name="C2 GA",
        email=f"p2e_c2ga_{suffix}@test.local",
        password_hash=pwd_hash,
        role=UserRole.GLOBAL_ADMIN,
        status=AccountStatus.ACTIVE,
    )
    db.add_all([u_ga, u_admin_b2, u_c2_ga])
    db.flush()

    db.add_all([
        UserRoleAssignment(user_id=u_ga.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=c1.id),
        UserRoleAssignment(user_id=u_admin_b2.id, role="ADMIN", scope_type="branch", scope_id=b1_other.id),
        UserRoleAssignment(user_id=u_c2_ga.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=c2.id),
    ])
    db.commit()

    return {
        "c1": c1,
        "c2": c2,
        "b1": b1,
        "b1_other": b1_other,
        "b2": b2,
        "u_ga": u_ga,
        "u_admin_b2": u_admin_b2,
        "u_c2_ga": u_c2_ga,
        "pwd": pwd,
        "suffix": suffix,
    }


def test_2e1_copy_document_and_move_documents_concurrent_no_deadlock(db, phase2e_tenants):
    c1 = phase2e_tenants["c1"]
    b1 = phase2e_tenants["b1"]
    u_ga = phase2e_tenants["u_ga"]
    ctx = _make_ga_ctx(c1, b1, u_ga)

    f_src = FolderService.create_folder(db, ctx, name=f"Src-{phase2e_tenants['suffix']}", description=None, parent_folder_id=None, branch_id=b1.id, branch_id_provided=True)
    f_dst = FolderService.create_folder(db, ctx, name=f"Dst-{phase2e_tenants['suffix']}", description=None, parent_folder_id=None, branch_id=b1.id, branch_id_provided=True)
    doc = _create_doc(db, company=c1, branch=b1, user=u_ga, filename="concurrent.jpg", folder_id=f_src.id)

    for i in range(6):
        target_for_move = f_dst.id if i % 2 == 0 else f_src.id
        barrier = threading.Barrier(2)

        def run_copy():
            s = SessionLocal()
            try:
                barrier.wait(timeout=5)
                copied, _ = FolderService.copy_document(s, ctx, doc_id=doc.id, target_folder_id=f_dst.id)
                s.commit()
                return copied.id
            finally:
                s.close()

        def run_move():
            s = SessionLocal()
            try:
                barrier.wait(timeout=5)
                FolderService.move_documents(s, ctx, document_ids=[doc.id], target_folder_id=target_for_move)
                s.commit()
                return True
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_copy = pool.submit(run_copy)
            fut_move = pool.submit(run_move)
            copied_id = fut_copy.result(timeout=15)
            moved_ok = fut_move.result(timeout=15)
            assert copied_id > 0
            assert moved_ok is True


def test_2e1_copy_document_anti_enumeration_before_target_lock(client, db, phase2e_tenants):
    c1 = phase2e_tenants["c1"]
    c2 = phase2e_tenants["c2"]
    b1 = phase2e_tenants["b1"]
    b2 = phase2e_tenants["b2"]
    u_ga = phase2e_tenants["u_ga"]
    u_c2_ga = phase2e_tenants["u_c2_ga"]
    pwd = phase2e_tenants["pwd"]

    ctx_c1 = _make_ga_ctx(c1, b1, u_ga)
    ctx_c2 = _make_ga_ctx(c2, b2, u_c2_ga)

    f_c1 = FolderService.create_folder(db, ctx_c1, name=f"C1F-{phase2e_tenants['suffix']}", description=None, parent_folder_id=None, branch_id=b1.id, branch_id_provided=True)
    f_c2 = FolderService.create_folder(db, ctx_c2, name=f"C2F-{phase2e_tenants['suffix']}", description=None, parent_folder_id=None, branch_id=b2.id, branch_id_provided=True)
    doc_c1 = _create_doc(db, company=c1, branch=b1, user=u_ga, filename="secret.jpg", folder_id=f_c1.id)

    c2_headers = _login(client, u_c2_ga.email, pwd)
    # Cross-company actor passing its own valid folder or invalid folder must get 404 for doc_c1, not 403/target leak
    resp_cross = client.post(
        f"/api/documents/{doc_c1.id}/copy",
        headers=c2_headers,
        json={"target_folder_id": f_c2.id},
    )
    assert resp_cross.status_code == 404

    # Same-company ADMIN from b1_other must be denied (404 anti-enumeration) on source doc
    # before ever touching target_folder_id=99999999
    b2_admin_headers = _login(client, phase2e_tenants["u_admin_b2"].email, pwd)
    resp_branch = client.post(
        f"/api/documents/{doc_c1.id}/copy",
        headers=b2_admin_headers,
        json={"target_folder_id": 99999999},
    )
    assert resp_branch.status_code == 404


def test_2e1_copy_document_revalidates_after_acquiring_locks(db, phase2e_tenants):
    c1 = phase2e_tenants["c1"]
    b1 = phase2e_tenants["b1"]
    u_ga = phase2e_tenants["u_ga"]
    ctx = _make_ga_ctx(c1, b1, u_ga)

    f_dst = FolderService.create_folder(db, ctx, name=f"LockDst-{phase2e_tenants['suffix']}", description=None, parent_folder_id=None, branch_id=b1.id, branch_id_provided=True)
    doc = _create_doc(db, company=c1, branch=b1, user=u_ga, filename="lock_reval.jpg", folder_id=None)

    lock_acquired = threading.Event()
    copy_result = {}

    def locker_and_deleter():
        s1 = SessionLocal()
        try:
            # Lock destination folder first so copy_document blocks on Folder lock
            locked_folder = s1.query(Folder).filter(Folder.id == f_dst.id).with_for_update().one()
            assert locked_folder.id == f_dst.id
            lock_acquired.set()
            # Give copy_document a brief moment to reach the Folder lock, then trash the doc
            threading.Event().wait(0.15)
            d = s1.query(Document).filter(Document.id == doc.id).with_for_update().one()
            d.deleted_at = datetime.utcnow()
            s1.commit()
        finally:
            s1.close()

    def copy_worker():
        s2 = SessionLocal()
        try:
            assert lock_acquired.wait(timeout=5)
            FolderService.copy_document(s2, ctx, doc_id=doc.id, target_folder_id=f_dst.id)
            s2.commit()
            copy_result["ok"] = True
        except HTTPException as exc:
            s2.rollback()
            copy_result["status_code"] = exc.status_code
        finally:
            s2.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(locker_and_deleter)
        f2 = pool.submit(copy_worker)
        f1.result(timeout=10)
        f2.result(timeout=10)

    assert copy_result.get("status_code") == 409


def test_2e2_inactive_branch_blocks_user_ops_but_allows_retention_worker(client, db, phase2e_tenants):
    c1 = phase2e_tenants["c1"]
    b1 = phase2e_tenants["b1"]
    u_ga = phase2e_tenants["u_ga"]
    pwd = phase2e_tenants["pwd"]

    ga_headers = _login(client, u_ga.email, pwd)
    doc = _create_doc(db, company=c1, branch=b1, user=u_ga, filename="inactive_branch.jpg", folder_id=None)
    doc_active = _create_doc(db, company=c1, branch=b1, user=u_ga, filename="inactive_branch_cls.jpg", folder_id=None)

    # Soft-delete `doc` and mark expired while branch is active
    del_resp = client.delete(f"/api/documents/{doc.id}", headers=ga_headers)
    assert del_resp.status_code == 200

    # Mark branch inactive
    db.query(Branch).filter(Branch.id == b1.id).update({"status": "inactive"}, synchronize_session=False)
    db.query(Document).filter(Document.id == doc.id).update(
        {"scheduled_purge_at": datetime.utcnow() - timedelta(days=1)},
        synchronize_session=False,
    )
    db.commit()

    # User-initiated permanent delete must be blocked with 400
    perm_resp = client.delete(f"/api/documents/{doc.id}/permanent", headers=ga_headers)
    assert perm_resp.status_code == 400
    assert "deactivated branch" in perm_resp.json()["detail"].lower()

    # User-initiated classification update on active doc in inactive branch must also be blocked with 400
    cls_resp = client.patch(
        f"/api/documents/{doc_active.id}/classification",
        headers=ga_headers,
        json={"document_type_id": 1},
    )
    assert cls_resp.status_code == 400
    assert "deactivated branch" in cls_resp.json()["detail"].lower()

    # Automated retention worker must STILL purge the expired document in the inactive branch
    purged_count = StorageManager.purge_expired_trash(db, limit=100)
    db.commit()
    assert purged_count >= 1
    db.expire_all()
    refreshed = db.query(Document).filter(Document.id == doc.id).first()
    assert refreshed.permanent_delete_status == "purged"
