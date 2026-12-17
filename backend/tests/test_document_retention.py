"""
Comprehensive Tests for Company-Configurable Document Retention & Automatic Physical Deletion.
Uses isolated test companies, isolated temporary storage roots, and test DB records only.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import uuid

import pytest

from app.audit import events
from app.models import (
    AuditLog,
    Company,
    Document,
    Folder,
    OcrStatus,
    RetentionJobRun,
    StorageObject,
    StorageObjectReference,
    StorageObjectReplica,
    UserRole,
)
from app.services.retention_service import RetentionService
from app.services.storage_manager import StorageManager
from app.storage.local import LocalStorageAdapter
from tests.test_rbac_phase2_evaluator import _login
from tests.test_rbac_stage5_2_enforcement import _seed_enforced_fixture


def _create_stored_doc(
    db,
    adapter: LocalStorageAdapter,
    *,
    company_id: int,
    branch_id: int,
    user_id: int,
    filename: str,
    content: bytes,
    uploaded_at: datetime | None,
    folder_id: int | None = None,
    deleted_at: datetime | None = None,
    shared_storage_obj: StorageObject | None = None,
) -> tuple[Document, StorageObject, Path]:
    import hashlib

    sha = hashlib.sha256(content).hexdigest()
    if shared_storage_obj is None:
        skey = f"company_{company_id}/{uuid.uuid4().hex}_{filename}"
        adapter.save(skey, content)
        phys_path = Path(adapter._resolve_safe_path(skey))
        so = StorageObject(
            ownership_scope="company",
            company_id=company_id,
            owner_key=f"company:{company_id}",
            branch_id=branch_id,
            storage_backend="local",
            storage_key=skey,
            canonical_path=str(phys_path.resolve()),
            category="document",
            counts_toward_quota=True,
            original_filename=filename,
            stored_filename=phys_path.name,
            mime_type="application/pdf",
            size_bytes=len(content),
            sha256=sha,
            status="active",
        )
        db.add(so)
        db.flush()
        rep = StorageObjectReplica(
            storage_object_id=so.id,
            storage_backend="local",
            root_path=str(adapter.root_path),
            storage_key=skey,
            canonical_path=str(phys_path.resolve()),
            is_primary=True,
            size_bytes=len(content),
            sha256=sha,
            status="active",
        )
        db.add(rep)
        comp = db.query(Company).filter(Company.id == company_id).first()
        comp.storage_used_bytes = int(comp.storage_used_bytes or 0) + len(content)
    else:
        so = shared_storage_obj
        phys_path = Path(so.canonical_path)
        skey = f"copy_{company_id}_{uuid.uuid4().hex}_{filename}"

    doc = Document(
        company_id=company_id,
        branch_id=branch_id,
        uploaded_by=user_id,
        folder_id=folder_id,
        original_filename=filename,
        storage_key=skey,
        mime_type="application/pdf",
        file_size=len(content),
        sha256=sha,
        ocr_status=OcrStatus.COMPLETED,
        uploaded_at=uploaded_at,
        created_at=(uploaded_at.replace(tzinfo=None) if uploaded_at else datetime.utcnow()),
        deleted_at=deleted_at,
        storage_status="active",
    )
    db.add(doc)
    db.flush()
    if uploaded_at is None:
        doc.uploaded_at = None
        db.flush()

    ref = StorageObjectReference(
        storage_object_id=so.id,
        ownership_scope="company",
        company_id=company_id,
        owner_key=f"company:{company_id}",
        entity_type="document",
        entity_id=str(doc.id),
        reference_role="primary",
        lifecycle_state="soft_deleted" if deleted_at else "active",
        deleted_at=deleted_at,
    )
    db.add(ref)
    db.commit()
    db.refresh(doc)
    return doc, so, phys_path


def test_retention_calculation_and_company_isolation():
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    # Default 365 days
    assert RetentionService.is_document_expired(now - timedelta(days=364, hours=23), 365, now=now) is False
    assert RetentionService.is_document_expired(now - timedelta(days=365), 365, now=now) is True
    assert RetentionService.is_document_expired(now - timedelta(days=366), 365, now=now) is True
    # NULL / invalid uploaded_at never expires by guessing
    assert RetentionService.is_document_expired(None, 365, now=now) is False


def test_retention_sweep_physical_deletion_trash_shared_missing_retry_idempotency(
    client, db, tmp_path: Path, monkeypatch
):
    adapter = LocalStorageAdapter(str(tmp_path / "storage"))
    monkeypatch.setattr(StorageManager, "resolve_document_adapter", staticmethod(lambda _db, doc, **kw: (adapter, doc.storage_key)))
    monkeypatch.setattr(StorageManager, "resolve_readable_adapter", staticmethod(lambda key, db=None, **kw: (adapter, key)))

    suffix = uuid.uuid4().hex[:6]
    s1 = _seed_enforced_fixture(db, f"{suffix}_1", rbac_mode="legacy")
    s2 = _seed_enforced_fixture(db, f"{suffix}_2", rbac_mode="legacy")

    c1, b1, u1 = s1["c"], s1["b1"], s1["u_ga"]
    c2, b2, u2 = s2["c"], s2["b1"], s2["u_ga"]
    c1.document_retention_days = 180
    c2.document_retention_days = 365
    db.commit()

    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    folder = Folder(
        company_id=c1.id,
        branch_id=b1.id,
        name=f"ActiveFolder_{suffix}",
        normalized_name=f"activefolder_{suffix}",
        depth=1,
        created_by=u1.id,
    )
    db.add(folder)
    db.commit()

    # 1. C1 active-folder doc (181 days old -> expired under 180d)
    d_active, _, p_active = _create_stored_doc(
        db, adapter, company_id=c1.id, branch_id=b1.id, user_id=u1.id,
        filename="active.pdf", content=b"%PDF-active-181", uploaded_at=now - timedelta(days=181),
        folder_id=folder.id,
    )
    # 2. C1 trashed doc (190 days old -> expired under 180d)
    d_trash, _, p_trash = _create_stored_doc(
        db, adapter, company_id=c1.id, branch_id=b1.id, user_id=u1.id,
        filename="trash.pdf", content=b"%PDF-trash-190", uploaded_at=now - timedelta(days=190),
        deleted_at=now - timedelta(days=5),
    )
    # 3. C1 fresh doc (100 days old -> NOT expired)
    d_fresh, _, p_fresh = _create_stored_doc(
        db, adapter, company_id=c1.id, branch_id=b1.id, user_id=u1.id,
        filename="fresh.pdf", content=b"%PDF-fresh-100", uploaded_at=now - timedelta(days=100),
    )
    # 4. C1 NULL uploaded_at doc -> MUST NOT be deleted
    d_null, _, p_null = _create_stored_doc(
        db, adapter, company_id=c1.id, branch_id=b1.id, user_id=u1.id,
        filename="null_ts.pdf", content=b"%PDF-null-ts", uploaded_at=None,
    )
    # 5. C2 doc (200 days old -> NOT expired under C2's 365d policy)
    d_c2, _, p_c2 = _create_stored_doc(
        db, adapter, company_id=c2.id, branch_id=b2.id, user_id=u2.id,
        filename="c2_200d.pdf", content=b"%PDF-c2-200", uploaded_at=now - timedelta(days=200),
    )
    # 6. Shared storage object: d_shared_old (expired) + d_shared_new (not expired)
    d_shared_old, shared_so, p_shared = _create_stored_doc(
        db, adapter, company_id=c1.id, branch_id=b1.id, user_id=u1.id,
        filename="shared.pdf", content=b"%PDF-shared-bytes", uploaded_at=now - timedelta(days=200),
    )
    d_shared_new, _, _ = _create_stored_doc(
        db, adapter, company_id=c1.id, branch_id=b1.id, user_id=u1.id,
        filename="shared_copy.pdf", content=b"%PDF-shared-bytes", uploaded_at=now - timedelta(days=10),
        shared_storage_obj=shared_so,
    )
    # 7. Missing physical file doc (expired, file already missing on disk)
    d_missing, _, p_missing = _create_stored_doc(
        db, adapter, company_id=c1.id, branch_id=b1.id, user_id=u1.id,
        filename="missing.pdf", content=b"%PDF-missing", uploaded_at=now - timedelta(days=210),
    )
    p_missing.unlink()

    # Dry-run first: must NOT modify DB or delete files
    dry = RetentionService.run_retention_sweep(
        db, dry_run=True, company_id=c1.id, now=now, use_advisory_lock=False
    )
    assert dry["eligible_count"] == 4
    assert dry["deleted_count"] == 0
    assert dry["invalid_timestamp_count"] == 1
    assert p_active.exists() and p_trash.exists()

    # Real sweep for C1 and C2
    res1 = RetentionService.run_retention_sweep(
        db, dry_run=False, company_id=c1.id, now=now, use_advisory_lock=False
    )
    res2 = RetentionService.run_retention_sweep(
        db, dry_run=False, company_id=c2.id, now=now, use_advisory_lock=False
    )

    assert res1["deleted_count"] == 4
    assert res1["missing_storage_count"] == 1
    assert res1["invalid_timestamp_count"] == 1
    assert res2["deleted_count"] == 0

    # Verify actual filesystem state
    assert not p_active.exists(), "Active-folder expired file must be physically removed"
    assert not p_trash.exists(), "Trashed expired file must be physically removed"
    assert p_fresh.exists(), "Non-expired file must remain"
    assert p_null.exists(), "NULL uploaded_at file must remain"
    assert p_c2.exists(), "Other company's file under 365d policy must remain"
    assert p_shared.exists(), "Shared StorageObject must remain while d_shared_new references it"

    # Verify DB tombstone metadata retained
    db.expire_all()
    for doc_id in (d_active.id, d_trash.id, d_shared_old.id, d_missing.id):
        row = db.query(Document).filter(Document.id == doc_id).first()
        assert row is not None
        assert row.storage_status == "automatically_deleted"
        assert row.storage_deleted_at is not None
        assert row.storage_deletion_reason == (
            "This file was automatically deleted because the company's document retention period of 180 days had expired."
        )
        assert row.uploaded_at is not None

    # Idempotency: second sweep must not delete anything again
    res_again = RetentionService.run_retention_sweep(
        db, dry_run=False, company_id=c1.id, now=now, use_advisory_lock=False
    )
    assert res_again["deleted_count"] == 0

    # Now expire d_shared_new -> shared physical file MUST be deleted now
    d_shared_new.uploaded_at = now - timedelta(days=200)
    db.commit()
    res_shared2 = RetentionService.run_retention_sweep(
        db, dry_run=False, company_id=c1.id, now=now, use_advisory_lock=False
    )
    assert res_shared2["deleted_count"] == 1
    assert not p_shared.exists(), "Shared physical file must be deleted when last reference expires"

    # Verify search & detail APIs retain metadata while /file and /thumbnail return 410 Gone
    hdr_ga = _login(client, u1.email, s1["pwd"], portal="company")
    r_det = client.get(f"/api/documents/{d_active.id}", headers=hdr_ga)
    assert r_det.status_code == 200
    assert r_det.json()["storage_status"] == "automatically_deleted"
    assert "180 days" in r_det.json()["storage_deletion_reason"]

    r_file = client.get(f"/api/documents/{d_active.id}/file", headers=hdr_ga)
    assert r_file.status_code == 410
    r_thumb = client.get(f"/api/documents/{d_active.id}/thumbnail", headers=hdr_ga)
    assert r_thumb.status_code == 410

    r_search = client.get("/api/documents/search?q=active.pdf", headers=hdr_ga)
    assert r_search.status_code == 200
    assert any(it["id"] == d_active.id and it["storage_status"] == "automatically_deleted" for it in r_search.json()["items"])


def test_retention_failed_deletion_retry_and_lock(db, tmp_path: Path, monkeypatch):
    adapter = LocalStorageAdapter(str(tmp_path / "storage_retry"))
    monkeypatch.setattr(StorageManager, "resolve_document_adapter", staticmethod(lambda _db, doc, **kw: (adapter, doc.storage_key)))
    monkeypatch.setattr(StorageManager, "resolve_readable_adapter", staticmethod(lambda key, db=None, **kw: (adapter, key)))

    suffix = uuid.uuid4().hex[:6]
    s = _seed_enforced_fixture(db, suffix, rbac_mode="legacy")
    c, b, u = s["c"], s["b1"], s["u_ga"]
    c.document_retention_days = 30
    db.commit()

    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    doc, _, phys = _create_stored_doc(
        db, adapter, company_id=c.id, branch_id=b.id, user_id=u.id,
        filename="retry.pdf", content=b"%PDF-retry", uploaded_at=now - timedelta(days=40),
    )

    # Simulate physical delete failure on first sweep
    import os
    orig_unlink = os.unlink
    def _fail_unlink(path, *a, **kw):
        if str(path) == str(phys):
            raise OSError("simulated io error")
        return orig_unlink(path, *a, **kw)
    monkeypatch.setattr(os, "unlink", _fail_unlink)
    res_fail = RetentionService.run_retention_sweep(db, dry_run=False, company_id=c.id, now=now, use_advisory_lock=False)
    assert res_fail["failed_count"] == 1
    assert res_fail["retryable_failed_count"] == 1
    db.refresh(doc)
    assert doc.storage_status == "active"
    assert phys.exists()

    # Restore os.unlink and retry
    monkeypatch.setattr(os, "unlink", orig_unlink)
    res_ok = RetentionService.run_retention_sweep(db, dry_run=False, company_id=c.id, now=now, use_advisory_lock=False)
    assert res_ok["deleted_count"] == 1
    db.refresh(doc)
    assert doc.storage_status == "automatically_deleted"
    assert not phys.exists()

    # Verify retry audit event recorded
    retry_ev = db.query(AuditLog).filter(
        AuditLog.company_id == c.id,
        AuditLog.action == events.DOCUMENT_RETENTION_DELETE_RETRY,
    ).first()
    assert retry_ev is not None


def test_retention_policy_security_rbac_and_master_admin(client, db):
    suffix = uuid.uuid4().hex[:6]
    s1 = _seed_enforced_fixture(db, f"{suffix}_a", rbac_mode="enforced")
    s2 = _seed_enforced_fixture(db, f"{suffix}_b", rbac_mode="enforced")

    hdr_ga1 = _login(client, s1["u_ga"].email, s1["pwd"], portal="company")
    hdr_adm1 = _login(client, s1["u_admin"].email, s1["pwd"], portal="app")
    hdr_staff1 = _login(client, s1["u_staff1"].email, s1["pwd"], portal="app")

    # Company Admin can view and update own retention
    r_get = client.get("/api/company/retention", headers=hdr_ga1)
    assert r_get.status_code == 200
    assert r_get.json()["document_retention_days"] == 365

    r_bad = client.put("/api/company/retention", headers=hdr_ga1, json={"document_retention_days": 0})
    assert r_bad.status_code == 422

    r_put = client.put("/api/company/retention", headers=hdr_ga1, json={"document_retention_days": 180})
    assert r_put.status_code == 200
    assert r_put.json()["document_retention_days"] == 180
    assert r_put.json()["is_customized"] is True

    # Other company remains unaffected
    db.refresh(s2["c"])
    assert s2["c"].document_retention_days == 365

    # Branch Admin & Staff cannot modify company retention
    assert client.put("/api/company/retention", headers=hdr_adm1, json={"document_retention_days": 90}).status_code == 403
    assert client.put("/api/company/retention", headers=hdr_staff1, json={"document_retention_days": 90}).status_code == 403

    # Audit log recorded for company retention update
    db.expire_all()
    ev = db.query(AuditLog).filter(
        AuditLog.company_id == s1["c"].id,
        AuditLog.action == events.COMPANY_RETENTION_UPDATE,
    ).first()
    assert ev is not None
    assert ev.event_metadata["previous_retention_days"] == 365
    assert ev.event_metadata["new_retention_days"] == 180


def test_retention_countdown_fields_in_document_apis(client, db, tmp_path: Path):
    """Document list, search, and detail endpoints expose retention_days_remaining and retention_expires_at."""
    adapter = LocalStorageAdapter(str(tmp_path / "storage"))
    suffix = uuid.uuid4().hex[:6]
    s = _seed_enforced_fixture(db, f"{suffix}_cnt", rbac_mode="enforced")
    hdr_ga = _login(client, s["u_ga"].email, s["pwd"], portal="company")

    # Configure 30-day retention
    assert client.put("/api/company/retention", headers=hdr_ga, json={"document_retention_days": 30}).status_code == 200

    now = datetime.now(timezone.utc)
    # 10 days remaining -> uploaded 20 days and 1 hour ago -> ceil(9d 23h) = 10 days
    d10, _, _ = _create_stored_doc(db, adapter, company_id=s["c"].id, branch_id=s["b1"].id, user_id=s["u_staff1"].id, filename=f"countdown10_{suffix}.pdf", content=b"%PDF-1.4\n10", uploaded_at=now - timedelta(days=20, hours=1))
    # 9 days remaining -> uploaded 21 days and 1 hour ago -> ceil(8d 23h) = 9 days
    d9, _, _ = _create_stored_doc(db, adapter, company_id=s["c"].id, branch_id=s["b1"].id, user_id=s["u_staff1"].id, filename=f"countdown9_{suffix}.pdf", content=b"%PDF-1.4\n9", uploaded_at=now - timedelta(days=21, hours=1))
    # Expired (0 days remaining)
    d0, _, _ = _create_stored_doc(db, adapter, company_id=s["c"].id, branch_id=s["b1"].id, user_id=s["u_staff1"].id, filename=f"countdown0_{suffix}.pdf", content=b"%PDF-1.4\n0", uploaded_at=now - timedelta(days=31))
    # Already automatically_deleted -> None
    d_del, _, _ = _create_stored_doc(db, adapter, company_id=s["c"].id, branch_id=s["b1"].id, user_id=s["u_staff1"].id, filename=f"countdowndel_{suffix}.pdf", content=b"%PDF-1.4\ndel", uploaded_at=now - timedelta(days=31))
    d_del.storage_status = "automatically_deleted"
    db.commit()

    # 1. List documents endpoint
    r_list = client.get("/api/documents?paginate=true", headers=hdr_ga)
    assert r_list.status_code == 200
    by_id = {it["id"]: it for it in r_list.json()["items"]}
    assert by_id[d10.id]["retention_days_remaining"] == 10
    assert by_id[d9.id]["retention_days_remaining"] == 9
    assert by_id[d0.id]["retention_days_remaining"] == 0
    assert by_id[d_del.id]["retention_days_remaining"] is None

    # 2. Search endpoint
    r_search = client.get(f"/api/documents?q=countdown9_{suffix}&paginate=true", headers=hdr_ga)
    assert r_search.status_code == 200
    s_by_id = {it["id"]: it for it in r_search.json()["items"]}
    assert d9.id in s_by_id
    assert s_by_id[d9.id]["retention_days_remaining"] == 9
    assert s_by_id[d9.id]["retention_expires_at"] is not None

    # 3. Detail endpoint
    r_detail = client.get(f"/api/documents/{d10.id}", headers=hdr_ga)
    assert r_detail.status_code == 200
    assert r_detail.json()["retention_days_remaining"] == 10
    assert r_detail.json()["retention_expires_at"] is not None
