"""
Comprehensive test suite for Centralized Storage Management & Upload Quota Redesign.

Covers:
  1. Canonical storage root resolution & single-root writes
  2. Strict cross-company tenant isolation (DB composite FK & application guard)
  3. Crash-recoverable reservation -> staging -> promotion & expiry safety
  4. Soft-delete preserves quota + Over-quota restrictions & allowed operations
  5. Intra-company shared physical references (`allow_duplicate=True`)
  6. `DOCUMENT_PERMANENT_DELETE` RBAC matrix + recoverable FS failure retry
  7. Approved/cancelled sales invoice PDF & signature retention protection
  8. Missing-file detection & epoch-based hash-verified reverse recovery
  9. Legacy multi-root mirror deduplication & verified copy-before-cleanup
 10. Automatic 30-day Trash purge & two-stage Alembic downgrade protection
"""

import importlib
import io
import os
import secrets
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from PIL import Image
from sqlalchemy.exc import IntegrityError

from app.auth import get_password_hash
from app.config import BACKEND_DIR, settings
from app.models import (
    AccountStatus,
    Branch,
    Company,
    CompanyStatus,
    Document,
    GstRegistration,
    Invoice,
    OcrStatus,
    PlatformSetting,
    SalesInvoiceSignature,
    StorageLedger,
    StorageObject,
    StorageObjectReference,
    StorageObjectReplica,
    StorageReconciliationItem,
    StorageReconciliationRun,
    StorageReservation,
    User,
    UserRole,
    UserRoleAssignment,
)
from app.services.storage_manager import (
    ImmutableRetentionProtectedError,
    StorageIntegrityError,
    StorageManager,
    StorageTenantIsolationError,
    build_owner_key,
)
from app.storage import get_storage_adapter


def _make_jpeg_bytes(w=40, h=40, color=(15, 90, 200)) -> bytes:
    img = Image.new("RGB", (w, h), color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture
def storage_tenants(db):
    """Create two isolated synthetic companies with Global Admin, Branch Admin, and Staff."""
    suffix = uuid.uuid4().hex[:6]
    pwd = "Storage@123"
    pwd_hash = get_password_hash(pwd)

    c1 = Company(
        name=f"StorCo One {suffix}",
        code=f"STOR1_{suffix}".upper(),
        status=CompanyStatus.ACTIVE,
        storage_limit_bytes=1024 * 1024,  # 1 MB
        storage_used_bytes=0,
        storage_reserved_bytes=0,
    )
    c2 = Company(
        name=f"StorCo Two {suffix}",
        code=f"STOR2_{suffix}".upper(),
        status=CompanyStatus.ACTIVE,
        storage_limit_bytes=1024 * 1024,
        storage_used_bytes=0,
        storage_reserved_bytes=0,
    )
    db.add_all([c1, c2])
    db.flush()

    b1_a = Branch(company_id=c1.id, name="HQ", code="HQ", status="active")
    b1_b = Branch(company_id=c1.id, name="Branch B", code="BRB", status="active")
    b2_a = Branch(company_id=c2.id, name="HQ2", code="HQ2", status="active")
    db.add_all([b1_a, b1_b, b2_a])
    db.flush()

    u_ga = User(
        company_id=c1.id,
        branch_id=b1_a.id,
        name="C1 Global",
        email=f"c1_ga_{suffix}@test.local",
        password_hash=pwd_hash,
        role=UserRole.GLOBAL_ADMIN,
        status=AccountStatus.ACTIVE,
    )
    u_ba = User(
        company_id=c1.id,
        branch_id=b1_a.id,
        name="C1 BranchA Admin",
        email=f"c1_ba_{suffix}@test.local",
        password_hash=pwd_hash,
        role=UserRole.ADMIN,
        status=AccountStatus.ACTIVE,
    )
    u_staff = User(
        company_id=c1.id,
        branch_id=b1_a.id,
        name="C1 Staff",
        email=f"c1_staff_{suffix}@test.local",
        password_hash=pwd_hash,
        role=UserRole.STAFF,
        status=AccountStatus.ACTIVE,
    )
    u_c2_ga = User(
        company_id=c2.id,
        branch_id=b2_a.id,
        name="C2 Global",
        email=f"c2_ga_{suffix}@test.local",
        password_hash=pwd_hash,
        role=UserRole.GLOBAL_ADMIN,
        status=AccountStatus.ACTIVE,
    )
    db.add_all([u_ga, u_ba, u_staff, u_c2_ga])
    db.flush()

    db.add_all([
        UserRoleAssignment(user_id=u_ga.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=c1.id),
        UserRoleAssignment(user_id=u_ba.id, role="ADMIN", scope_type="branch", scope_id=b1_a.id),
        UserRoleAssignment(user_id=u_staff.id, role="STAFF", scope_type="branch", scope_id=b1_a.id),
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
        "u_ba": u_ba,
        "u_staff": u_staff,
        "u_c2_ga": u_c2_ga,
        "password": pwd,
    }


def _login(client, email: str, pwd: str) -> dict:
    r = client.post("/api/auth/login", json={"email": email, "password": pwd})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_canonical_storage_path_anchored_deterministically():
    assert os.path.isabs(settings.STORAGE_PATH)
    assert os.path.isabs(settings.ONBOARDING_STORAGE_PATH)
    assert Path(settings.STORAGE_PATH).resolve() == (BACKEND_DIR / "storage" / "documents").resolve()
    assert Path(settings.ONBOARDING_STORAGE_PATH).resolve() == (BACKEND_DIR / "storage" / "onboarding").resolve()


def test_cross_company_isolation_db_fk_and_dedup(client, db, storage_tenants):
    c1, c2 = storage_tenants["c1"], storage_tenants["c2"]
    pwd = storage_tenants["password"]
    h1 = _login(client, storage_tenants["u_ga"].email, pwd)
    h2 = _login(client, storage_tenants["u_c2_ga"].email, pwd)

    # Identical bytes uploaded by two companies -> NEVER deduplicate across tenants
    payload = _make_jpeg_bytes(48, 48, color=(11, 22, 33))
    r1 = client.post("/api/documents", headers=h1, files={"file": ("shared_sample.jpg", io.BytesIO(payload), "image/jpeg")})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/documents", headers=h2, files={"file": ("shared_sample.jpg", io.BytesIO(payload), "image/jpeg")})
    assert r2.status_code == 200, r2.text

    db.expire_all()
    c1_refreshed = db.query(Company).filter(Company.id == c1.id).first()
    c2_refreshed = db.query(Company).filter(Company.id == c2.id).first()
    assert c1_refreshed.storage_used_bytes == len(payload)
    assert c2_refreshed.storage_used_bytes == len(payload)

    obj1 = db.query(StorageObject).filter(StorageObject.company_id == c1.id).first()
    assert obj1 is not None

    # App-level tenant isolation guard
    with pytest.raises(StorageTenantIsolationError):
        StorageManager.attach_reference(
            db,
            storage_object_id=obj1.id,
            ownership_scope="company",
            company_id=c2.id,
            owner_key=build_owner_key("company", c2.id),
            entity_type="document",
            entity_id="999999",
        )
    db.rollback()

    # PostgreSQL DB-level composite FK (storage_object_id, owner_key) must block cross-tenant inserts
    bad_ref = StorageObjectReference(
        storage_object_id=obj1.id,
        ownership_scope="company",
        company_id=c2.id,
        owner_key=build_owner_key("company", c2.id),
        entity_type="document",
        entity_id="888888",
        lifecycle_state="active",
    )
    db.add(bad_ref)
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_reservation_crash_recovery_and_expiry_safety(db, storage_tenants):
    c1 = storage_tenants["c1"]
    payload = _make_jpeg_bytes(32, 32, color=(55, 66, 77))
    adp = get_storage_adapter()

    # 1. Crash before finalization -> reservation expires, staged file deleted, reserved bytes released
    res = StorageManager.reserve_bytes(
        db,
        company_id=c1.id,
        user_id=storage_tenants["u_ga"].id,
        category="uploaded_document",
        estimated_bytes=len(payload),
        filename="crash_test.jpg",
    )
    res.expires_at = datetime.utcnow() - timedelta(seconds=10)
    db.commit()

    StorageManager.write_staged_bytes(res, payload, adapter=adp)
    assert adp.exists(res.staged_storage_key)

    db.expire_all()
    assert db.query(Company).filter(Company.id == c1.id).first().storage_reserved_bytes == len(payload)

    cleaned = StorageManager.expire_stale_reservations(db, adapter=adp)
    assert cleaned >= 1
    assert not adp.exists(res.staged_storage_key)

    db.expire_all()
    res_after = db.query(StorageReservation).filter(StorageReservation.id == res.id).first()
    assert res_after.status == "expired"
    assert db.query(Company).filter(Company.id == c1.id).first().storage_reserved_bytes == 0

    # 2. Committed StorageObject with same target key MUST NEVER be deleted if cleanup encounters expired res
    target_key = f"{c1.id}/{storage_tenants['b1_a'].id}/documents/{uuid.uuid4().hex}/original"
    res2 = StorageManager.reserve_bytes(
        db,
        company_id=c1.id,
        user_id=storage_tenants["u_ga"].id,
        category="uploaded_document",
        estimated_bytes=len(payload),
        filename="safe_committed.jpg",
        target_storage_key=target_key,
    )
    StorageManager.write_staged_bytes(res2, payload, adapter=adp)
    obj, _ = StorageManager.finalize_reservation_and_promote(
        db,
        reservation_id=res2.id,
        target_storage_key=target_key,
        category="uploaded_document",
        ownership_scope="company",
        company_id=c1.id,
        branch_id=storage_tenants["b1_a"].id,
        entity_type="document",
        entity_id="910001",
    )
    # Simulate an abnormal expired timestamp even though StorageObject committed
    res2.status = "reserved"
    res2.expires_at = datetime.utcnow() - timedelta(seconds=5)
    c1_row = db.query(Company).filter(Company.id == c1.id).first()
    c1_row.storage_reserved_bytes += len(payload)
    db.commit()

    StorageManager.expire_stale_reservations(db, adapter=adp)
    assert adp.exists(target_key)  # File MUST STILL EXIST!
    db.expire_all()
    assert db.query(StorageReservation).filter(StorageReservation.id == res2.id).first().status == "finalized"
    assert db.query(Company).filter(Company.id == c1.id).first().storage_reserved_bytes == 0


def test_soft_delete_keeps_quota_and_over_quota_behaviour(client, db, storage_tenants):
    c1 = storage_tenants["c1"]
    h_ga = _login(client, storage_tenants["u_ga"].email, storage_tenants["password"])

    payload = _make_jpeg_bytes(64, 64, color=(99, 10, 40))
    r_up = client.post("/api/documents", headers=h_ga, files={"file": ("doc1.jpg", io.BytesIO(payload), "image/jpeg")})
    assert r_up.status_code == 200
    doc_id = r_up.json()["id"]

    db.expire_all()
    assert db.query(Company).filter(Company.id == c1.id).first().storage_used_bytes == len(payload)

    # Soft delete -> quota MUST NOT decrease! scheduled_purge_at must be populated!
    r_del = client.delete(f"/api/documents/{doc_id}", headers=h_ga)
    assert r_del.status_code == 200
    db.expire_all()
    assert db.query(Company).filter(Company.id == c1.id).first().storage_used_bytes == len(payload)
    doc_row = db.query(Document).filter(Document.id == doc_id).first()
    assert doc_row.deleted_at is not None
    assert doc_row.scheduled_purge_at is not None

    # Reduce limit below current usage -> company is now OVER QUOTA
    db.query(Company).filter(Company.id == c1.id).update({"storage_limit_bytes": max(1, len(payload) // 2)})
    db.commit()

    # Over quota MUST block new upload (413)
    payload2 = _make_jpeg_bytes(40, 40, color=(12, 34, 99))
    r_up2 = client.post("/api/documents", headers=h_ga, files={"file": ("blocked.jpg", io.BytesIO(payload2), "image/jpeg")})
    assert r_up2.status_code == 413

    # Over quota MUST STILL allow restoring the already-accounted-for Trash document!
    r_res = client.post(f"/api/documents/{doc_id}/restore", headers=h_ga)
    assert r_res.status_code == 200, r_res.text

    # Over quota MUST STILL allow permanent delete and releasing quota
    r_perm = client.delete(f"/api/documents/{doc_id}/permanent", headers=h_ga)
    assert r_perm.status_code == 200, r_perm.text
    db.expire_all()
    assert db.query(Company).filter(Company.id == c1.id).first().storage_used_bytes == 0


def test_shared_reference_duplicate_upload_quota_counted_once(client, db, storage_tenants):
    c1 = storage_tenants["c1"]
    h_ga = _login(client, storage_tenants["u_ga"].email, storage_tenants["password"])

    payload = _make_jpeg_bytes(50, 50, color=(44, 55, 66))
    r1 = client.post("/api/documents", headers=h_ga, files={"file": ("dup_a.jpg", io.BytesIO(payload), "image/jpeg")})
    assert r1.status_code == 200
    d1_id = r1.json()["id"]

    r2 = client.post("/api/documents?allow_duplicate=true", headers=h_ga, files={"file": ("dup_b.jpg", io.BytesIO(payload), "image/jpeg")})
    assert r2.status_code == 200
    d2_id = r2.json()["id"]

    # Quota must be counted ONCE
    db.expire_all()
    c1_row = db.query(Company).filter(Company.id == c1.id).first()
    assert c1_row.storage_used_bytes == len(payload)

    refs = db.query(StorageObjectReference).filter(StorageObjectReference.company_id == c1.id, StorageObjectReference.entity_type == "document").all()
    assert len(refs) == 2
    assert refs[0].storage_object_id == refs[1].storage_object_id
    obj = db.query(StorageObject).filter(StorageObject.id == refs[0].storage_object_id).first()

    # Permanently deleting d1 must NOT unlink physical file or release quota!
    assert client.delete(f"/api/documents/{d1_id}/permanent", headers=h_ga).status_code == 200
    db.expire_all()
    assert get_storage_adapter().exists(obj.storage_key)
    assert db.query(Company).filter(Company.id == c1.id).first().storage_used_bytes == len(payload)
    # Download d2 still works seamlessly!
    assert client.get(f"/api/documents/{d2_id}/file", headers=h_ga).status_code == 200

    # Permanently deleting d2 (last ref) MUST unlink physical file and release quota!
    assert client.delete(f"/api/documents/{d2_id}/permanent", headers=h_ga).status_code == 200
    db.expire_all()
    assert not get_storage_adapter().exists(obj.storage_key)
    assert db.query(Company).filter(Company.id == c1.id).first().storage_used_bytes == 0


def test_permanent_delete_rbac_and_fs_failure_recovery(client, db, storage_tenants, monkeypatch):
    c1, b1_a, b1_b = storage_tenants["c1"], storage_tenants["b1_a"], storage_tenants["b1_b"]
    pwd = storage_tenants["password"]
    h_ga = _login(client, storage_tenants["u_ga"].email, pwd)
    h_ba = _login(client, storage_tenants["u_ba"].email, pwd)
    h_staff = _login(client, storage_tenants["u_staff"].email, pwd)
    h_c2_ga = _login(client, storage_tenants["u_c2_ga"].email, pwd)

    # Create doc in Branch A (by staff) and doc in Branch B (by creating direct Doc + StorageObject)
    p1 = _make_jpeg_bytes(42, 42, color=(1, 2, 3))
    r1 = client.post("/api/documents", headers=h_staff, files={"file": ("branch_a.jpg", io.BytesIO(p1), "image/jpeg")})
    assert r1.status_code == 200
    doc_a_id = r1.json()["id"]

    p2 = _make_jpeg_bytes(43, 43, color=(4, 5, 6))
    doc_b = Document(
        company_id=c1.id,
        branch_id=b1_b.id,
        uploaded_by=storage_tenants["u_ga"].id,
        original_filename="branch_b.jpg",
        storage_key=f"{c1.id}/{b1_b.id}/documents/{uuid.uuid4().hex}/original",
        mime_type="image/jpeg",
        file_size=len(p2),
        ocr_status=OcrStatus.UPLOADED,
    )
    db.add(doc_b)
    db.flush()
    StorageManager.store_and_register_object(
        db,
        data=p2,
        storage_key=doc_b.storage_key,
        category="uploaded_document",
        ownership_scope="company",
        company_id=c1.id,
        branch_id=b1_b.id,
        entity_type="document",
        entity_id=str(doc_b.id),
    )
    db.commit()

    # Staff denied 403
    assert client.delete(f"/api/documents/{doc_a_id}/permanent", headers=h_staff).status_code == 403
    # Cross-company Global Admin receives 404 anti-enumeration
    assert client.delete(f"/api/documents/{doc_a_id}/permanent", headers=h_c2_ga).status_code == 404
    # Branch Admin of Branch A blocked 404 on Branch B doc
    assert client.delete(f"/api/documents/{doc_b.id}/permanent", headers=h_ba).status_code == 404

    # Simulate physical unlink failure on doc_a
    def fail_unlink(_path):
        raise OSError("Simulated I/O permission denied")

    monkeypatch.setattr(os, "unlink", fail_unlink)
    res_fail = client.delete(f"/api/documents/{doc_a_id}/permanent", headers=h_ba)
    assert res_fail.status_code == 200
    assert res_fail.json()["status"] == "delete_failed"
    monkeypatch.undo()

    # Quota MUST NOT have been released while file still on disk
    db.expire_all()
    assert db.query(Company).filter(Company.id == c1.id).first().storage_used_bytes == (len(p1) + len(p2))

    # Retry worker heals & completes purge, releasing quota idempotently once
    StorageManager.retry_failed_deletions(db)
    db.expire_all()
    assert db.query(Company).filter(Company.id == c1.id).first().storage_used_bytes == len(p2)
    assert db.query(Document).filter(Document.id == doc_a_id).first().permanent_delete_status == "purged"

    # Company Admin deletes Branch B doc cleanly
    assert client.delete(f"/api/documents/{doc_b.id}/permanent", headers=h_ga).status_code == 200
    db.expire_all()
    assert db.query(Company).filter(Company.id == c1.id).first().storage_used_bytes == 0


def test_retention_protection_and_missing_file_recovery(db, storage_tenants):
    c1 = storage_tenants["c1"]
    b1_a = storage_tenants["b1_a"]
    adp = get_storage_adapter()

    # 1. Retention-protected invoice PDF blocks permanent delete
    pdf_bytes = b"%PDF-1.4\n%RetentionTest\n%%EOF"
    rand_digits = f"{secrets.randbelow(9000) + 1000}"
    gst_reg = GstRegistration(
        company_id=c1.id,
        gstin=f"33AABCS{rand_digits}D1Z5",
        legal_name="StorCo Legal",
        state_code="33",
        state_name="Tamil Nadu",
        registered_address="Chennai",
    )
    db.add(gst_reg)
    db.flush()

    inv = Invoice(
        company_id=c1.id,
        branch_id=b1_a.id,
        gst_registration_id=gst_reg.id,
        kind="generated",
        status="approved",
        invoice_number="INV-TEST-001",
        invoice_date=date.today(),
        seller_name="StorCo Legal",
        buyer_name="Test Customer",
        taxable_amount=Decimal("100.00"),
        grand_total=Decimal("100.00"),
        pdf_filename=f"sales_invoice_test_{uuid.uuid4().hex[:8]}.pdf",
        file_size=len(pdf_bytes),
    )
    db.add(inv)
    db.flush()
    obj_pdf, _ = StorageManager.store_and_register_object(
        db,
        data=pdf_bytes,
        storage_key=inv.pdf_filename,
        category="sales_invoice_pdf",
        ownership_scope="company",
        company_id=c1.id,
        branch_id=b1_a.id,
        entity_type="invoice",
        entity_id=str(inv.id),
        is_retention_protected=True,
        retention_reason="approved_sales_invoice",
    )
    db.commit()

    with pytest.raises(ImmutableRetentionProtectedError):
        StorageManager.detach_and_mark_entity_for_purge(
            db, ownership_scope="company", company_id=c1.id, entity_type="invoice", entity_id=str(inv.id)
        )
    with pytest.raises(ImmutableRetentionProtectedError):
        StorageManager.execute_storage_object_purge(db, obj_pdf.id)
    assert adp.exists(inv.pdf_filename)

    # 2. Missing-file detection & epoch-based reverse restoration
    doc_bytes = _make_jpeg_bytes(30, 30, color=(200, 10, 10))
    doc_key = f"{c1.id}/{b1_a.id}/documents/{uuid.uuid4().hex}/original"
    doc = Document(
        company_id=c1.id,
        branch_id=b1_a.id,
        uploaded_by=storage_tenants["u_ga"].id,
        original_filename="vanishing.jpg",
        storage_key=doc_key,
        mime_type="image/jpeg",
        file_size=len(doc_bytes),
        ocr_status=OcrStatus.UPLOADED,
    )
    db.add(doc)
    db.flush()
    obj_doc, _ = StorageManager.store_and_register_object(
        db,
        data=doc_bytes,
        storage_key=doc_key,
        category="uploaded_document",
        ownership_scope="company",
        company_id=c1.id,
        branch_id=b1_a.id,
        entity_type="document",
        entity_id=str(doc.id),
    )
    db.commit()

    # Delete physical file externally (outside StorageManager)
    adp.delete(doc_key)
    StorageManager.reconcile_storage(db, company_id=c1.id)
    db.expire_all()

    obj_doc = db.query(StorageObject).filter(StorageObject.id == obj_doc.id).first()
    assert obj_doc.status == "missing"
    assert obj_doc.size_bytes == 0
    assert obj_doc.expected_size_bytes == len(doc_bytes)
    assert obj_doc.reconciliation_epoch == 1
    assert db.query(Company).filter(Company.id == c1.id).first().storage_used_bytes == len(pdf_bytes)
    # Business row stays preserved
    assert db.query(Document).filter(Document.id == doc.id).first() is not None

    # Put corrupt/mismatched file back -> restore must abort with StorageIntegrityError
    adp.save(doc_key, b"corrupt-bytes")
    with pytest.raises(StorageIntegrityError):
        StorageManager.restore_missing_object(db, storage_object_id=obj_doc.id)

    # Restore exact authentic bytes -> epoch increments & quota reinstated cleanly once
    adp.save(doc_key, doc_bytes)
    restored = StorageManager.restore_missing_object(db, storage_object_id=obj_doc.id)
    assert restored["status"] == "active"
    assert restored["reconciliation_epoch"] == 2
    db.expire_all()
    assert db.query(Company).filter(Company.id == c1.id).first().storage_used_bytes == (len(pdf_bytes) + len(doc_bytes))


def test_legacy_replica_cleanup_and_two_stage_alembic_guard(db, storage_tenants):
    c1 = storage_tenants["c1"]
    b1_a = storage_tenants["b1_a"]
    legacy_dirs = settings.legacy_storage_paths_list
    if not legacy_dirs:
        pytest.skip("No distinct legacy storage path configured")

    leg_root = legacy_dirs[0]
    leg_root.mkdir(parents=True, exist_ok=True)
    payload = _make_jpeg_bytes(28, 28, color=(80, 90, 100))
    leg_key = f"{c1.id}/{b1_a.id}/documents/{uuid.uuid4().hex}_legacy.jpg"
    leg_file = leg_root / leg_key
    leg_file.parent.mkdir(parents=True, exist_ok=True)
    leg_file.write_bytes(payload)

    doc = Document(
        company_id=c1.id,
        branch_id=b1_a.id,
        uploaded_by=storage_tenants["u_ga"].id,
        original_filename="legacy_only.jpg",
        storage_key=leg_key,
        mime_type="image/jpeg",
        file_size=len(payload),
        ocr_status=OcrStatus.UPLOADED,
    )
    db.add(doc)
    db.commit()

    bf = StorageManager.run_backfill(db, company_id=c1.id, activate=True)
    assert bf["architecture_mode"] == "active"
    assert get_storage_adapter().exists(leg_key) is False  # Currently only in legacy root

    # Copy-before-cleanup promotes verified copy to canonical root and removes legacy file
    cleanup_res = StorageManager.cleanup_verified_legacy_replicas(db, company_id=c1.id)
    assert cleanup_res["promoted_to_canonical"] >= 1
    assert cleanup_res["removed_legacy_replicas"] >= 1
    assert get_storage_adapter().exists(leg_key)
    assert not leg_file.exists()

    # Two-stage Alembic downgrade safeguard refuses destructive drop when active
    # Invoke storage migration b3c4d5e6f7a8 downgrade directly so newer head migrations remain intact
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    cfg = AlembicConfig(str(BACKEND_DIR / "alembic.ini"))
    storage_rev = ScriptDirectory.from_config(cfg).get_revision("b3c4d5e6f7a8")
    mc = MigrationContext.configure(db.connection())
    with Operations.context(mc):
        with pytest.raises(RuntimeError, match="Refusing destructive storage schema downgrade"):
            storage_rev.module.downgrade()


def test_auto_trash_purge_and_over_quota_logo_block(client, db, storage_tenants):
    c1 = storage_tenants["c1"]
    b1_a = storage_tenants["b1_a"]
    h_ga = _login(client, storage_tenants["u_ga"].email, storage_tenants["password"])

    payload = _make_jpeg_bytes(40, 40, color=(77, 88, 99))
    r_up = client.post("/api/documents", headers=h_ga, files={"file": ("auto_purge.jpg", io.BytesIO(payload), "image/jpeg")})
    assert r_up.status_code == 200
    doc_id = r_up.json()["id"]

    # Force over quota BEFORE soft-delete/auto-purge to verify auto-purge works even when over quota
    assert client.delete(f"/api/documents/{doc_id}", headers=h_ga).status_code == 200
    db.query(Company).filter(Company.id == c1.id).update({"storage_limit_bytes": 10})
    db.query(Document).filter(Document.id == doc_id).update(
        {"scheduled_purge_at": datetime.utcnow() - timedelta(minutes=5)}
    )
    db.commit()

    # Uploading a company logo when over quota must be blocked (413)
    logo_bytes = _make_jpeg_bytes(20, 20, color=(1, 200, 1))
    r_logo = client.post(
        "/api/company/logo",
        headers=h_ga,
        files={"file": ("logo.jpg", io.BytesIO(logo_bytes), "image/jpeg")},
    )
    assert r_logo.status_code == 413

    # Automatic Trash purge succeeds even when company is over quota and releases bytes
    purged_count = StorageManager.purge_expired_trash(db)
    assert purged_count >= 1
    db.expire_all()
    assert db.query(Document).filter(Document.id == doc_id).first().permanent_delete_status == "purged"
    assert db.query(Company).filter(Company.id == c1.id).first().storage_used_bytes == 0
