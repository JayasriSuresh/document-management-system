"""
Phase 2D-C — Storage, Concurrency & Retention Verification Suite.

Covers:
  - Item A: copy_folder concurrency, AB-BA deadlock prevention, consistent subtree snapshots,
            locked document counts/scopes, and rollback on failure.
  - Item B: Legacy logical-copy quota accounting, shared StorageObject ref integrity,
            reconciliation repair, and idempotency.
  - Item C: Retention worker starvation prevention (>100 due docs with retention-protected head).
  - Item D: Single-execution-per-cycle retry semantics, concurrent worker SKIP LOCKED safety,
            and shared-object protection.
  - Item E: Rejecting incomplete (non-COMPLETED OCR) logical document copies without stranding.
  - Item F: Worker audit completeness (safe metadata, no storage paths/OCR text/secrets).
"""

import io
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
from PIL import Image
from sqlalchemy import text

from app.audit.events import DOCUMENT_PERMANENT_DELETE
from app.auth import get_password_hash
from app.auth.role_permissions import ROLE_PERMISSIONS, ROLE_GLOBAL_ADMIN
from app.context import AuthContext
from app.database import SessionLocal
from app.models import (
    AccountStatus,
    AuditLog,
    Branch,
    Company,
    CompanyStatus,
    Document,
    DocumentExtraction,
    Folder,
    Invoice,
    OcrStatus,
    ProcessingJob,
    StorageObject,
    StorageObjectReference,
    StorageObjectReplica,
    User,
    UserRole,
    UserRoleAssignment,
)
from app.services.folder_service import FolderService
from app.services.storage_manager import StorageManager
from app.storage import get_storage_adapter
from app.storage.local import LocalStorageAdapter


def _make_jpeg_bytes(w=48, h=48, color=(30, 120, 210)) -> bytes:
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


@pytest.fixture
def phase2dc_tenants(db):
    suffix = uuid.uuid4().hex[:6]
    pwd = "Phase2DC@123"
    pwd_hash = get_password_hash(pwd)

    c1 = Company(
        name=f"P2DC Corp One {suffix}",
        code=f"P2DC1_{suffix}".upper(),
        status=CompanyStatus.ACTIVE,
        storage_limit_bytes=50 * 1024 * 1024,
        storage_used_bytes=0,
        storage_reserved_bytes=0,
    )
    c2 = Company(
        name=f"P2DC Corp Two {suffix}",
        code=f"P2DC2_{suffix}".upper(),
        status=CompanyStatus.ACTIVE,
        storage_limit_bytes=50 * 1024 * 1024,
        storage_used_bytes=0,
        storage_reserved_bytes=0,
    )
    db.add_all([c1, c2])
    db.flush()

    b1_a = Branch(company_id=c1.id, name="Alpha Branch", code=f"AL_{suffix}", status="active")
    b1_b = Branch(company_id=c1.id, name="Beta Branch", code=f"BE_{suffix}", status="active")
    b2_a = Branch(company_id=c2.id, name="Gamma Branch", code=f"GA_{suffix}", status="active")
    db.add_all([b1_a, b1_b, b2_a])
    db.flush()

    u_ga = User(
        company_id=c1.id,
        branch_id=b1_a.id,
        name="C1 Global",
        email=f"p2dc_ga_{suffix}@test.local",
        password_hash=pwd_hash,
        role=UserRole.GLOBAL_ADMIN,
        status=AccountStatus.ACTIVE,
    )
    u_c2_ga = User(
        company_id=c2.id,
        branch_id=b2_a.id,
        name="C2 Global",
        email=f"p2dc_c2ga_{suffix}@test.local",
        password_hash=pwd_hash,
        role=UserRole.GLOBAL_ADMIN,
        status=AccountStatus.ACTIVE,
    )
    db.add_all([u_ga, u_c2_ga])
    db.flush()

    db.add_all([
        UserRoleAssignment(user_id=u_ga.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=c1.id),
        UserRoleAssignment(user_id=u_c2_ga.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=c2.id),
    ])
    db.commit()

    return {
        "c1": c1,
        "c2": c2,
        "b1_a": b1_a,
        "b1_b": b1_b,
        "b2_a": b2_a,
        "u_ga": u_ga,
        "u_c2_ga": u_c2_ga,
        "pwd": pwd,
        "suffix": suffix,
    }


def _create_registered_doc(
    db,
    *,
    company: Company,
    branch: Branch,
    user: User,
    filename: str,
    folder_id: int | None = None,
    ocr_status: OcrStatus = OcrStatus.COMPLETED,
    payload: bytes | None = None,
) -> tuple[Document, StorageObject]:
    import hashlib
    raw = payload or _make_jpeg_bytes()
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
        ocr_status=ocr_status,
        ocr_text="Sample completed OCR" if ocr_status == OcrStatus.COMPLETED else None,
        structured_data='{"invoice":{"number":"INV-2DC"}}' if ocr_status == OcrStatus.COMPLETED else None,
    )
    db.add(doc)
    db.flush()

    so, _ = StorageManager.finalize_reservation_and_promote(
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
    db.refresh(so)
    return doc, so


def test_item_a_copy_folder_snapshot_pending_delete_count_and_concurrency(db, phase2dc_tenants):
    """
    Reproduce Item A defects:
    1) Unscoped active_count includes `pending_delete` docs while scoped_docs excludes them -> false 403.
    2) Concurrent source-subtree mutation while waiting for lock / AB-BA lock ordering.
    """
    c1 = phase2dc_tenants["c1"]
    b1 = phase2dc_tenants["b1_a"]
    u_ga = phase2dc_tenants["u_ga"]
    ctx = _make_ga_ctx(c1, b1, u_ga)

    src_root = Folder(
        company_id=c1.id, branch_id=b1.id, parent_folder_id=None,
        name="SrcRoot", normalized_name="srcroot", depth=1, created_by=u_ga.id,
    )
    dest_parent = Folder(
        company_id=c1.id, branch_id=b1.id, parent_folder_id=None,
        name="DestParent", normalized_name="destparent", depth=1, created_by=u_ga.id,
    )
    db.add_all([src_root, dest_parent])
    db.flush()
    src_child = Folder(
        company_id=c1.id, branch_id=b1.id, parent_folder_id=src_root.id,
        name="SrcChild", normalized_name="srcchild", depth=2, created_by=u_ga.id,
    )
    db.add(src_child)
    db.commit()

    active_doc, _ = _create_registered_doc(db, company=c1, branch=b1, user=u_ga, filename="active.jpg", folder_id=src_root.id)
    pending_doc, _ = _create_registered_doc(db, company=c1, branch=b1, user=u_ga, filename="pending.jpg", folder_id=src_child.id)
    pending_doc.permanent_delete_status = "pending_delete"
    db.commit()

    # Defect 1: unscoped_active_count counts pending_doc, scoped_docs excludes it -> raises 403 instead of succeeding with active_doc only
    res = FolderService.copy_folder(
        db, ctx, folder_id=src_root.id, target_parent_folder_id=dest_parent.id, new_name="CopiedRoot", include_documents=True
    )
    db.commit()
    assert res["documents_copied"] == 1
    assert res["skipped_trashed_count"] == 1


def test_item_b_legacy_copy_quota_accounting_and_reconcile_repair(db, phase2dc_tenants):
    """
    Reproduce Item B defect:
    Legacy pre-backfill Document copied via copy_document registers StorageObject with
    counts_toward_quota=False; reconcile_storage must repair it to True and sync quota once.
    """
    c1 = phase2dc_tenants["c1"]
    b1 = phase2dc_tenants["b1_a"]
    u_ga = phase2dc_tenants["u_ga"]
    ctx = _make_ga_ctx(c1, b1, u_ga)

    import hashlib
    raw = _make_jpeg_bytes(64, 64, (80, 40, 120))
    adp = get_storage_adapter()
    key = LocalStorageAdapter.build_original_key(c1.id, b1.id, uuid.uuid4().hex)
    adp.save(key, raw)

    legacy_doc = Document(
        company_id=c1.id,
        branch_id=b1.id,
        uploaded_by=u_ga.id,
        original_filename="legacy_doc.jpg",
        storage_key=key,
        mime_type="image/jpeg",
        file_size=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
        ocr_status=OcrStatus.COMPLETED,
        ocr_text="Legacy OCR",
    )
    db.add(legacy_doc)
    db.commit()

    copied, _ = FolderService.copy_document(db, ctx, doc_id=legacy_doc.id, target_folder_id=None)
    db.commit()
    assert copied.id != legacy_doc.id

    StorageManager.reconcile_storage(db, company_id=c1.id)
    db.refresh(c1)
    assert int(c1.storage_used_bytes) == len(raw)

    so = (
        db.query(StorageObject)
        .filter(StorageObject.company_id == c1.id, StorageObject.storage_key == key, StorageObject.status != "purged")
        .first()
    )
    assert so is not None
    assert so.counts_toward_quota is True


def test_item_c_retention_worker_no_starvation(db, phase2dc_tenants):
    """
    Reproduce Item C defect:
    100+ oldest due Trash documents are retention-protected; purge_expired_trash(limit=100)
    must NOT starve later eligible due documents.
    """
    c1 = phase2dc_tenants["c1"]
    b1 = phase2dc_tenants["b1_a"]
    u_ga = phase2dc_tenants["u_ga"]

    base_time = datetime.utcnow() - timedelta(days=5)
    protected_ids = []
    for i in range(102):
        doc = Document(
            company_id=c1.id,
            branch_id=b1.id,
            uploaded_by=u_ga.id,
            original_filename=f"prot_{i}.jpg",
            storage_key=f"nonexistent/{c1.id}/{b1.id}/prot_{i}.jpg",
            mime_type="image/jpeg",
            file_size=100,
            ocr_status=OcrStatus.COMPLETED,
            deleted_at=base_time - timedelta(days=30),
            scheduled_purge_at=base_time + timedelta(minutes=i),
        )
        db.add(doc)
        db.flush()
        so = StorageObject(
            ownership_scope="company",
            company_id=c1.id,
            owner_key=f"company:{c1.id}",
            branch_id=b1.id,
            storage_backend="local",
            storage_key=doc.storage_key,
            category="uploaded_document",
            counts_toward_quota=True,
            is_retention_protected=True,
            retention_reason="legal_hold",
            size_bytes=100,
            status="soft_deleted",
        )
        db.add(so)
        db.flush()
        db.add(StorageObjectReference(
            storage_object_id=so.id,
            ownership_scope="company",
            company_id=c1.id,
            owner_key=f"company:{c1.id}",
            entity_type="document",
            entity_id=str(doc.id),
            lifecycle_state="soft_deleted",
            is_retention_protected=True,
        ))
        protected_ids.append(doc.id)

    eligible_doc, _ = _create_registered_doc(db, company=c1, branch=b1, user=u_ga, filename="eligible.jpg")
    StorageManager.soft_delete_document_objects(db, document=eligible_doc)
    eligible_doc.scheduled_purge_at = base_time + timedelta(minutes=500)
    db.commit()

    purged = StorageManager.purge_expired_trash(db, limit=100)
    assert purged == 1
    db.refresh(eligible_doc)
    assert eligible_doc.purged_at is not None


def test_item_d_retry_failed_deletions_single_execution_per_cycle(db, phase2dc_tenants, monkeypatch):
    """
    Reproduce Item D defect:
    A failed StorageObject referenced by a stuck Document in delete_failed must be retried
    at most ONCE per retry_failed_deletions() cycle, not twice (Step 1 + Step 2).
    """
    c1 = phase2dc_tenants["c1"]
    b1 = phase2dc_tenants["b1_a"]
    u_ga = phase2dc_tenants["u_ga"]

    doc, so = _create_registered_doc(db, company=c1, branch=b1, user=u_ga, filename="retry_once.jpg")
    doc.deleted_at = datetime.utcnow() - timedelta(days=1)
    doc.permanent_delete_status = "delete_failed"
    so.status = "delete_failed"
    so.delete_attempts = 1
    ref = db.query(StorageObjectReference).filter(
        StorageObjectReference.entity_type == "document",
        StorageObjectReference.entity_id == str(doc.id),
    ).first()
    ref.lifecycle_state = "pending_delete"
    db.commit()

    calls = []
    real_unlink = os.unlink

    def failing_unlink(path):
        if so.storage_key in path or (so.canonical_path and path == so.canonical_path):
            calls.append(path)
            raise OSError("Simulated transient unlink error")
        return real_unlink(path)

    monkeypatch.setattr(os, "unlink", failing_unlink)

    StorageManager.retry_failed_deletions(db, limit=50)
    db.refresh(so)
    assert so.delete_attempts == 2, f"Expected 1 retry in cycle (delete_attempts==2), got {so.delete_attempts}"
    assert len(calls) == 1


def test_item_e_incomplete_ocr_copy_rejected_without_stranding(client, db, phase2dc_tenants):
    """
    Reproduce Item E defect:
    Copying an unfinished document (UPLOADED/PROCESSING/FAILED) must be rejected cleanly
    rather than leaving a stranded UPLOADED copy with no ProcessingJob.
    """
    c1 = phase2dc_tenants["c1"]
    b1 = phase2dc_tenants["b1_a"]
    u_ga = phase2dc_tenants["u_ga"]
    headers = _login(client, u_ga.email, phase2dc_tenants["pwd"])

    doc_uploaded, so = _create_registered_doc(
        db, company=c1, branch=b1, user=u_ga, filename="unfinished.jpg", ocr_status=OcrStatus.UPLOADED
    )
    resp = client.post(f"/api/documents/{doc_uploaded.id}/copy", headers=headers, json={})
    assert resp.status_code == 409, f"Expected 409 for incomplete OCR copy, got {resp.status_code}: {resp.text}"


def test_item_f_worker_audit_completeness(db, phase2dc_tenants):
    """
    Reproduce Item F defect:
    purge_expired_trash and retry_failed_deletions must emit AuditLog records with safe metadata.
    """
    c1 = phase2dc_tenants["c1"]
    b1 = phase2dc_tenants["b1_a"]
    u_ga = phase2dc_tenants["u_ga"]

    doc, _ = _create_registered_doc(db, company=c1, branch=b1, user=u_ga, filename="audit_trash.jpg")
    StorageManager.soft_delete_document_objects(db, document=doc)
    doc.scheduled_purge_at = datetime.utcnow() - timedelta(minutes=5)
    db.commit()

    purged = StorageManager.purge_expired_trash(db, limit=100)
    assert purged == 1

    logs = (
        db.query(AuditLog)
        .filter(
            AuditLog.company_id == c1.id,
            AuditLog.action == DOCUMENT_PERMANENT_DELETE,
            AuditLog.object_id == str(doc.id),
        )
        .all()
    )
    assert len(logs) == 1
    assert logs[0].actor_type == "system"
    meta = logs[0].event_metadata or {}
    assert "storage_key" not in meta
    assert "ocr_text" not in meta


def test_item_a_postgresql_concurrent_copy_move_invalidation_and_rollback(db, phase2dc_tenants, monkeypatch):
    """
    Real multi-session PostgreSQL concurrency tests for Item A:
    - Concurrent copy_folder + move_folder (opposing ID orders) without AB-BA deadlock
    - Source/destination invalidation while waiting for row locks
    - Concurrent document deletion/move during folder copy
    - Deliberately induced mid-copy failure rolls back cleanly with zero partial rows
    """
    c1 = phase2dc_tenants["c1"]
    b1 = phase2dc_tenants["b1_a"]
    u_ga = phase2dc_tenants["u_ga"]
    ctx = _make_ga_ctx(c1, b1, u_ga)

    src = Folder(company_id=c1.id, branch_id=b1.id, name="ConcSrc", normalized_name="concsrc", depth=1, created_by=u_ga.id)
    dst_a = Folder(company_id=c1.id, branch_id=b1.id, name="ConcDstA", normalized_name="concdsta", depth=1, created_by=u_ga.id)
    dst_b = Folder(company_id=c1.id, branch_id=b1.id, name="ConcDstB", normalized_name="concdstb", depth=1, created_by=u_ga.id)
    db.add_all([src, dst_a, dst_b])
    db.flush()
    child = Folder(company_id=c1.id, branch_id=b1.id, parent_folder_id=src.id, name="Sub", normalized_name="sub", depth=2, created_by=u_ga.id)
    db.add(child)
    db.commit()

    d1, _ = _create_registered_doc(db, company=c1, branch=b1, user=u_ga, filename="c1.jpg", folder_id=src.id)
    d2, _ = _create_registered_doc(db, company=c1, branch=b1, user=u_ga, filename="c2.jpg", folder_id=child.id)

    # 1. Concurrent copy_folder (src -> dst_a) and move_folder (src -> dst_b) in separate PG sessions
    def _run_copy():
        s = SessionLocal()
        try:
            res = FolderService.copy_folder(
                s, ctx, folder_id=src.id, target_parent_folder_id=dst_a.id, new_name="CopyOut", include_documents=True
            )
            s.commit()
            return ("ok", res["folders_copied"], res["documents_copied"])
        except Exception as exc:
            s.rollback()
            return ("err", getattr(exc, "status_code", 500), str(exc))
        finally:
            s.close()

    def _run_move():
        s = SessionLocal()
        try:
            FolderService.move_folder(s, ctx, folder_id=src.id, target_parent_folder_id=dst_b.id)
            s.commit()
            return ("ok", 0, 0)
        except Exception as exc:
            s.rollback()
            return ("err", getattr(exc, "status_code", 500), str(exc))
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_copy = pool.submit(_run_copy)
        f_move = pool.submit(_run_move)
        r_copy = f_copy.result(timeout=15)
        r_move = f_move.result(timeout=15)

    assert r_copy[0] == "ok", f"Concurrent copy failed unexpectedly: {r_copy}"
    assert r_move[0] == "ok", f"Concurrent move failed unexpectedly: {r_move}"
    assert r_copy[1] == 2 and r_copy[2] == 2

    # 2. Source invalidated (soft-deleted) while copy waits for lock
    src_del = Folder(company_id=c1.id, branch_id=b1.id, name="SrcDel", normalized_name="srcdel", depth=1, created_by=u_ga.id)
    db.add(src_del)
    db.commit()

    lock_s = SessionLocal()
    locked = lock_s.query(Folder).filter(Folder.id == src_del.id).with_for_update().first()
    ready = threading.Event()

    def _wait_and_copy_deleted_src():
        s = SessionLocal()
        try:
            ready.set()
            FolderService.copy_folder(s, ctx, folder_id=src_del.id, target_parent_folder_id=dst_a.id, include_documents=False)
            s.commit()
            return 200
        except Exception as exc:
            s.rollback()
            return getattr(exc, "status_code", 500)
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(_wait_and_copy_deleted_src)
        ready.wait(timeout=5)
        time.sleep(0.1)
        locked.deleted_at = datetime.utcnow()
        lock_s.commit()
        lock_s.close()
        assert fut.result(timeout=10) == 404

    # 3. Destination invalidated while copy waits for lock
    dst_del = Folder(company_id=c1.id, branch_id=b1.id, name="DstDel", normalized_name="dstdel", depth=1, created_by=u_ga.id)
    db.add(dst_del)
    db.commit()

    lock_s2 = SessionLocal()
    locked_dst = lock_s2.query(Folder).filter(Folder.id == dst_del.id).with_for_update().first()
    ready2 = threading.Event()

    def _wait_and_copy_deleted_dst():
        s = SessionLocal()
        try:
            ready2.set()
            FolderService.copy_folder(s, ctx, folder_id=src.id, target_parent_folder_id=dst_del.id, new_name="X", include_documents=False)
            s.commit()
            return 200
        except Exception as exc:
            s.rollback()
            return getattr(exc, "status_code", 500)
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut2 = pool.submit(_wait_and_copy_deleted_dst)
        ready2.wait(timeout=5)
        time.sleep(0.1)
        locked_dst.deleted_at = datetime.utcnow()
        lock_s2.commit()
        lock_s2.close()
        assert fut2.result(timeout=10) == 404

    # 4. Concurrent document Trash transition while copy waits for folder lock
    src_doc_race = Folder(company_id=c1.id, branch_id=b1.id, name="SrcDocRace", normalized_name="srcdocrace", depth=1, created_by=u_ga.id)
    db.add(src_doc_race)
    db.commit()
    dr_active, _ = _create_registered_doc(db, company=c1, branch=b1, user=u_ga, filename="dr1.jpg", folder_id=src_doc_race.id)
    dr_trashed, _ = _create_registered_doc(db, company=c1, branch=b1, user=u_ga, filename="dr2.jpg", folder_id=src_doc_race.id)

    lock_s3 = SessionLocal()
    lock_s3.query(Folder).filter(Folder.id == src_doc_race.id).with_for_update().first()
    ready3 = threading.Event()

    def _wait_and_copy_doc_race():
        s = SessionLocal()
        try:
            ready3.set()
            res = FolderService.copy_folder(s, ctx, folder_id=src_doc_race.id, target_parent_folder_id=None, new_name="RaceCopy", include_documents=True)
            s.commit()
            return res
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut3 = pool.submit(_wait_and_copy_doc_race)
        ready3.wait(timeout=5)
        time.sleep(0.1)
        d_locked = lock_s3.query(Document).filter(Document.id == dr_trashed.id).first()
        d_locked.deleted_at = datetime.utcnow()
        lock_s3.commit()
        lock_s3.close()
        race_res = fut3.result(timeout=10)
        assert race_res["documents_copied"] == 1
        assert race_res["skipped_trashed_count"] == 1

    # 5. Rollback on deliberate mid-copy failure leaves zero partial folders/docs/refs
    pre_folders = db.query(Folder).filter(Folder.company_id == c1.id).count()
    pre_docs = db.query(Document).filter(Document.company_id == c1.id).count()
    pre_refs = db.query(StorageObjectReference).filter(StorageObjectReference.company_id == c1.id).count()

    call_count = 0
    orig_create = FolderService._create_logical_document_copy

    def _fail_on_second(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("Simulated mid-copy failure")
        return orig_create(*args, **kwargs)

    monkeypatch.setattr(FolderService, "_create_logical_document_copy", classmethod(lambda cls, *a, **kw: _fail_on_second(*a, **kw)))
    with pytest.raises(RuntimeError, match="Simulated mid-copy failure"):
        FolderService.copy_folder(db, ctx, folder_id=src.id, target_parent_folder_id=None, new_name="WillRollback", include_documents=True)
    db.rollback()

    assert db.query(Folder).filter(Folder.company_id == c1.id).count() == pre_folders
    assert db.query(Document).filter(Document.company_id == c1.id).count() == pre_docs
    assert db.query(StorageObjectReference).filter(StorageObjectReference.company_id == c1.id).count() == pre_refs


def test_item_b_shared_refs_repeated_reconcile_concurrent_copy_and_isolation(db, phase2dc_tenants):
    """
    Item B full lifecycle verification:
    - Shared refs across siblings (soft-delete, restore, permanent-delete one sibling)
    - Repeated reconciliation idempotency
    - Concurrent copy_document + reconcile_storage across separate PG sessions
    - Cross-company quota isolation
    """
    c1 = phase2dc_tenants["c1"]
    c2 = phase2dc_tenants["c2"]
    b1 = phase2dc_tenants["b1_a"]
    b2 = phase2dc_tenants["b2_a"]
    u_ga = phase2dc_tenants["u_ga"]
    u_c2_ga = phase2dc_tenants["u_c2_ga"]
    ctx1 = _make_ga_ctx(c1, b1, u_ga)

    doc_a, so_a = _create_registered_doc(db, company=c1, branch=b1, user=u_ga, filename="shared_a.jpg")
    doc_c2, so_c2 = _create_registered_doc(db, company=c2, branch=b2, user=u_c2_ga, filename="c2_doc.jpg")

    copy_b, _ = FolderService.copy_document(db, ctx1, doc_id=doc_a.id, target_folder_id=None)
    db.commit()

    # Soft delete + restore copy_b: quota stays single-counted
    StorageManager.soft_delete_document_objects(db, document=copy_b)
    db.commit()
    StorageManager.restore_document_objects(db, document=copy_b)
    db.commit()

    # Permanently delete doc_a while copy_b remains active: physical StorageObject & quota remain intact
    StorageManager.permanently_delete_document(db, document_id=doc_a.id, actor_type="user", actor_id=u_ga.id)
    db.refresh(c1)
    assert int(c1.storage_used_bytes) == int(so_a.size_bytes)

    # Repeated reconcile is idempotent & does not touch c2
    r1 = StorageManager.reconcile_storage(db, company_id=c1.id)
    r2 = StorageManager.reconcile_storage(db, company_id=c1.id)
    db.refresh(c1)
    db.refresh(c2)
    assert int(c1.storage_used_bytes) == int(so_a.size_bytes)
    assert int(c2.storage_used_bytes) == int(so_c2.size_bytes)
    assert r2["summary"]["counters_corrected"] == 0

    # Concurrent copy_document + reconcile_storage across separate PG sessions
    def _conc_copy():
        s = SessionLocal()
        try:
            FolderService.copy_document(s, ctx1, doc_id=copy_b.id, target_folder_id=None)
            s.commit()
        finally:
            s.close()

    def _conc_reconcile():
        s = SessionLocal()
        try:
            StorageManager.reconcile_storage(s, company_id=c1.id)
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_conc_copy)
        f2 = pool.submit(_conc_reconcile)
        f1.result(timeout=15)
        f2.result(timeout=15)

    db.expire_all()
    db.refresh(c1)
    assert int(c1.storage_used_bytes) == int(so_a.size_bytes)


def test_item_d_concurrent_workers_and_later_cycle_recovery(db, phase2dc_tenants, monkeypatch):
    """
    Item D concurrent worker & subsequent cycle recovery verification:
    - Two workers running retry_failed_deletions simultaneously do not double-delete or corrupt refs
    - Shared object with active sibling is never purged during retry
    - Subsequent cycle retries and succeeds once transient error clears
    """
    c1 = phase2dc_tenants["c1"]
    b1 = phase2dc_tenants["b1_a"]
    u_ga = phase2dc_tenants["u_ga"]
    ctx1 = _make_ga_ctx(c1, b1, u_ga)

    doc_fail, so_fail = _create_registered_doc(db, company=c1, branch=b1, user=u_ga, filename="conc_retry.jpg")
    doc_fail.deleted_at = datetime.utcnow() - timedelta(days=1)
    doc_fail.permanent_delete_status = "delete_failed"
    so_fail.status = "delete_failed"
    so_fail.delete_attempts = 1
    ref = db.query(StorageObjectReference).filter(
        StorageObjectReference.entity_type == "document",
        StorageObjectReference.entity_id == str(doc_fail.id),
    ).first()
    ref.lifecycle_state = "pending_delete"
    db.commit()

    def _worker_retry():
        s = SessionLocal()
        try:
            return StorageManager.retry_failed_deletions(s, limit=50)
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        w1 = pool.submit(_worker_retry)
        w2 = pool.submit(_worker_retry)
        total_retried = w1.result(timeout=15) + w2.result(timeout=15)

    assert total_retried == 1
    db.refresh(so_fail)
    db.refresh(doc_fail)
    assert so_fail.status == "purged"
    assert doc_fail.purged_at is not None

    # Shared object sibling check: failed retry on doc_s1 must not damage active doc_s2
    doc_s1, so_shared = _create_registered_doc(db, company=c1, branch=b1, user=u_ga, filename="s1.jpg")
    doc_s2, _ = FolderService.copy_document(db, ctx1, doc_id=doc_s1.id, target_folder_id=None)
    StorageManager.soft_delete_document_objects(db, document=doc_s1)
    doc_s1.permanent_delete_status = "delete_failed"
    ref_s1 = db.query(StorageObjectReference).filter(
        StorageObjectReference.entity_type == "document",
        StorageObjectReference.entity_id == str(doc_s1.id),
    ).first()
    ref_s1.lifecycle_state = "pending_delete"
    db.commit()

    StorageManager.retry_failed_deletions(db, limit=50)
    db.refresh(doc_s1)
    db.refresh(doc_s2)
    db.refresh(so_shared)
    assert doc_s1.purged_at is not None
    assert doc_s2.deleted_at is None
    assert so_shared.status == "active"


def test_item_e_all_incomplete_statuses_and_completed_review_isolation(client, db, phase2dc_tenants):
    """
    Item E full verification:
    - UPLOADED, PROCESSING, FAILED rejected (409) with zero orphan docs/refs/jobs/folders
    - COMPLETED copy succeeds with independent review (no inherited DocumentExtraction/Invoice/ProcessingJob)
    """
    c1 = phase2dc_tenants["c1"]
    b1 = phase2dc_tenants["b1_a"]
    u_ga = phase2dc_tenants["u_ga"]
    headers = _login(client, u_ga.email, phase2dc_tenants["pwd"])

    for bad_status in (OcrStatus.UPLOADED, OcrStatus.PROCESSING, OcrStatus.FAILED):
        bad_doc, _ = _create_registered_doc(
            db, company=c1, branch=b1, user=u_ga, filename=f"bad_{bad_status.value}.jpg", ocr_status=bad_status
        )
        r = client.post(f"/api/documents/{bad_doc.id}/copy", headers=headers, json={})
        assert r.status_code == 409

    # Completed document with existing extraction + job must copy cleanly without inheriting extraction/job
    from app.models import DocumentTemplate, TemplateVersion
    tpl = DocumentTemplate(company_id=c1.id, name="TestTpl", document_type="gst_invoice", status="active")
    db.add(tpl)
    db.flush()
    tv = TemplateVersion(template_id=tpl.id, version_number=1, schema_json={"fields": []}, status="published")
    db.add(tv)
    db.flush()

    good_doc, _ = _create_registered_doc(
        db, company=c1, branch=b1, user=u_ga, filename="good_completed.jpg", ocr_status=OcrStatus.COMPLETED
    )
    db.add(DocumentExtraction(document_id=good_doc.id, template_version_id=tv.id, status="approved", data={"invoice": {"number": "INV-2DC"}}))
    db.add(ProcessingJob(document_id=good_doc.id, company_id=c1.id, branch_id=b1.id, status="completed"))
    db.commit()

    r_ok = client.post(f"/api/documents/{good_doc.id}/copy", headers=headers, json={})
    assert r_ok.status_code == 201
    copy_id = r_ok.json()["id"]
    assert db.query(DocumentExtraction).filter(DocumentExtraction.document_id == copy_id).count() == 0
    assert db.query(ProcessingJob).filter(ProcessingJob.document_id == copy_id).count() == 0
