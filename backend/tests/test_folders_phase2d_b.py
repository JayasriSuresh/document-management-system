"""
Phase 2D-B — Trash, Restoration & Search Lifecycle Verification Suite.

Reproduces and verifies fixes for:
  - Item A: Trash search deleted-only semantics + lifecycle metadata serialization
            (`deleted_at`, `scheduled_purge_at`, `permanent_delete_status`) + scoping.
  - Item B: Restoring logical copies sharing StorageObject without false 409 conflict,
            preserving shared references & genuine duplicate-upload protection.
  - Item C: Partial permanent-delete ordering (secondary assets before main), main ref
            protection while retries/recovery needed, idempotent retry, restore vs purge
            gating, unreadability of unavailable/purged storage, and shared sibling safety.
"""

import io
import os
import uuid
from datetime import datetime, timedelta

import pytest
from PIL import Image

from app.auth import get_password_hash
from app.models import (
    AccountStatus,
    Branch,
    Company,
    CompanyStatus,
    Document,
    Folder,
    MasterAdmin,
    OcrStatus,
    StorageObject,
    StorageObjectReference,
    User,
    UserRole,
    UserRoleAssignment,
)
from app.services.storage_manager import StorageManager
from app.storage import get_storage_adapter


def _make_jpeg_bytes(w=48, h=48, color=(20, 100, 190)) -> bytes:
    img = Image.new("RGB", (w, h), color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _login(client, email: str, password: str) -> dict:
    resp = client.post("/api/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, f"Login failed for {email}: {resp.text}"
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.fixture
def phase2db_tenants(db):
    suffix = uuid.uuid4().hex[:6]
    pwd = "Phase2DB@123"
    pwd_hash = get_password_hash(pwd)

    c1 = Company(
        name=f"P2DB Corp One {suffix}",
        code=f"P2DB1_{suffix}".upper(),
        status=CompanyStatus.ACTIVE,
        storage_limit_bytes=20 * 1024 * 1024,
        storage_used_bytes=0,
        storage_reserved_bytes=0,
    )
    c2 = Company(
        name=f"P2DB Corp Two {suffix}",
        code=f"P2DB2_{suffix}".upper(),
        status=CompanyStatus.ACTIVE,
        storage_limit_bytes=20 * 1024 * 1024,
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
        email=f"p2db_ga_{suffix}@test.local",
        password_hash=pwd_hash,
        role=UserRole.GLOBAL_ADMIN,
        status=AccountStatus.ACTIVE,
    )
    u_ba_a = User(
        company_id=c1.id,
        branch_id=b1_a.id,
        name="C1 Alpha Admin",
        email=f"p2db_ba_a_{suffix}@test.local",
        password_hash=pwd_hash,
        role=UserRole.ADMIN,
        status=AccountStatus.ACTIVE,
    )
    u_staff_a = User(
        company_id=c1.id,
        branch_id=b1_a.id,
        name="C1 Alpha Staff",
        email=f"p2db_staff_a_{suffix}@test.local",
        password_hash=pwd_hash,
        role=UserRole.STAFF,
        status=AccountStatus.ACTIVE,
    )
    u_c2_ga = User(
        company_id=c2.id,
        branch_id=b2_a.id,
        name="C2 Global",
        email=f"p2db_c2ga_{suffix}@test.local",
        password_hash=pwd_hash,
        role=UserRole.GLOBAL_ADMIN,
        status=AccountStatus.ACTIVE,
    )
    ma = MasterAdmin(
        email=f"p2db_ma_{suffix}@test.local",
        name="Master Admin",
        password_hash=pwd_hash,
    )
    db.add_all([u_ga, u_ba_a, u_staff_a, u_c2_ga, ma])
    db.flush()

    db.add_all([
        UserRoleAssignment(user_id=u_ga.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=c1.id),
        UserRoleAssignment(user_id=u_ba_a.id, role="ADMIN", scope_type="branch", scope_id=b1_a.id),
        UserRoleAssignment(user_id=u_staff_a.id, role="STAFF", scope_type="branch", scope_id=b1_a.id),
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
        "u_ba_a": u_ba_a,
        "u_staff_a": u_staff_a,
        "u_c2_ga": u_c2_ga,
        "ma": ma,
        "password": pwd,
        "suffix": suffix,
    }


def test_item_a_trash_search_deleted_only_and_metadata_scoping(client, db, phase2db_tenants):
    t = phase2db_tenants
    pwd = t["password"]
    h_ga = _login(client, t["u_ga"].email, pwd)
    h_ba_a = _login(client, t["u_ba_a"].email, pwd)
    h_c2_ga = _login(client, t["u_c2_ga"].email, pwd)

    kw = f"P2DBSearchTok{t['suffix']}"

    # 1. Active document in Alpha branch
    active_res = client.post(
        "/api/documents",
        headers=h_ga,
        files={"file": (f"{kw}_active.jpg", io.BytesIO(_make_jpeg_bytes(40, 40, (10, 20, 30))), "image/jpeg")},
    )
    assert active_res.status_code == 200
    active_id = active_res.json()["id"]

    # 2. Soft-deleted document in Alpha branch
    trashed_res = client.post(
        "/api/documents",
        headers=h_ga,
        files={"file": (f"{kw}_trashed.jpg", io.BytesIO(_make_jpeg_bytes(41, 41, (40, 50, 60))), "image/jpeg")},
    )
    assert trashed_res.status_code == 200
    trashed_id = trashed_res.json()["id"]
    del_resp = client.delete(f"/api/documents/{trashed_id}", headers=h_ga)
    assert del_resp.status_code == 200

    # 3. Soft-deleted document in Beta branch (unauthorized for Alpha Branch Admin)
    beta_doc = Document(
        company_id=t["c1"].id,
        branch_id=t["b1_b"].id,
        uploaded_by=t["u_ga"].id,
        original_filename=f"{kw}_beta_trashed.jpg",
        storage_key=f"{t['c1'].id}/{t['b1_b'].id}/documents/{uuid.uuid4().hex}/orig",
        mime_type="image/jpeg",
        file_size=123,
        ocr_status=OcrStatus.UPLOADED,
        deleted_at=datetime.utcnow(),
        scheduled_purge_at=datetime.utcnow() + timedelta(days=30),
    )
    # 4. Permanently purged document in Alpha branch (must stay excluded from Trash search)
    purged_doc = Document(
        company_id=t["c1"].id,
        branch_id=t["b1_a"].id,
        uploaded_by=t["u_ga"].id,
        original_filename=f"{kw}_purged.jpg",
        storage_key=f"{t['c1'].id}/{t['b1_a'].id}/documents/{uuid.uuid4().hex}/orig",
        mime_type="image/jpeg",
        file_size=123,
        ocr_status=OcrStatus.UPLOADED,
        deleted_at=datetime.utcnow() - timedelta(days=31),
        purged_at=datetime.utcnow() - timedelta(hours=1),
        permanent_delete_status="purged",
    )
    db.add_all([beta_doc, purged_doc])
    db.commit()

    # Trash list search (/api/documents?include_deleted=true&search=...) MUST return ONLY deleted, non-purged docs
    r_list = client.get(f"/api/documents?include_deleted=true&search={kw}", headers=h_ga)
    assert r_list.status_code == 200
    list_items = r_list.json()
    list_ids = {item["id"] for item in list_items}
    assert active_id not in list_ids, "Active doc leaked into Trash search via /api/documents"
    assert purged_doc.id not in list_ids, "Purged doc leaked into Trash search"
    assert trashed_id in list_ids
    assert beta_doc.id in list_ids

    # Trash dedicated search endpoint (/api/documents/search?include_deleted=true&q=...)
    r_search_inc = client.get(f"/api/documents/search?include_deleted=true&q={kw}&page=1&page_size=10", headers=h_ga)
    assert r_search_inc.status_code == 200
    search_payload = r_search_inc.json()
    search_ids = {item["id"] for item in search_payload["items"]}
    assert active_id not in search_ids, "Active doc leaked into /api/documents/search?include_deleted=true"
    assert purged_doc.id not in search_ids
    assert trashed_id in search_ids
    assert beta_doc.id in search_ids

    # Lifecycle metadata presence & zero sensitive storage path exposure
    trashed_item = next(i for i in search_payload["items"] if i["id"] == trashed_id)
    assert trashed_item["deleted_at"] is not None
    assert trashed_item["scheduled_purge_at"] is not None
    assert "permanent_delete_status" in trashed_item
    assert "storage_key" not in trashed_item
    assert "canonical_path" not in trashed_item

    # Trash search via explicit deleted_only=true
    r_search_del_only = client.get(f"/api/documents/search?deleted_only=true&q={kw}", headers=h_ga)
    assert r_search_del_only.status_code == 200
    assert {i["id"] for i in r_search_del_only.json()["items"]} == {trashed_id, beta_doc.id}

    # Normal active search MUST exclude deleted & purged documents
    r_active_search = client.get(f"/api/documents/search?q={kw}", headers=h_ga)
    assert r_active_search.status_code == 200
    assert {i["id"] for i in r_active_search.json()["items"]} == {active_id}

    # Branch isolation in Trash search
    r_ba_search = client.get(f"/api/documents/search?include_deleted=true&q={kw}", headers=h_ba_a)
    assert r_ba_search.status_code == 200
    assert {i["id"] for i in r_ba_search.json()["items"]} == {trashed_id}

    # Cross-company isolation in Trash search
    r_c2_search = client.get(f"/api/documents/search?include_deleted=true&q={kw}", headers=h_c2_ga)
    assert r_c2_search.status_code == 200
    assert r_c2_search.json()["items"] == []

    # MASTER_ADMIN blocked
    ma_login = client.post("/api/master-admin/auth/login", json={"email": t["ma"].email, "password": pwd})
    if ma_login.status_code == 200:
        h_ma = {"Authorization": f"Bearer {ma_login.json()['access_token']}"}
        r_ma = client.get(f"/api/documents/search?include_deleted=true&q={kw}", headers=h_ma)
        assert r_ma.status_code in (403, 404) or r_ma.json().get("items") == []


def test_item_b_restore_logical_copy_while_sibling_active_and_dup_upload_preserved(client, db, phase2db_tenants):
    t = phase2db_tenants
    pwd = t["password"]
    h_ga = _login(client, t["u_ga"].email, pwd)
    h_c2_ga = _login(client, t["u_c2_ga"].email, pwd)

    # Create target folder & upload source document
    fld_res = client.post("/api/folders", headers=h_ga, json={"name": "Copies Folder", "branch_id": t["b1_a"].id})
    assert fld_res.status_code == 201
    folder_id = fld_res.json()["id"]

    payload = _make_jpeg_bytes(52, 52, (77, 88, 99))
    up = client.post(
        "/api/documents",
        headers=h_ga,
        data={"folder_id": str(folder_id)},
        files={"file": ("shared_orig.jpg", io.BytesIO(payload), "image/jpeg")},
    )
    assert up.status_code == 200
    orig_id = up.json()["id"]
    orig_doc = db.query(Document).filter(Document.id == orig_id).first()
    orig_doc.ocr_status = OcrStatus.COMPLETED
    db.commit()

    # Logical copy into same folder
    cp = client.post(
        f"/api/documents/{orig_id}/copy",
        headers=h_ga,
        json={"target_folder_id": folder_id, "new_filename": "shared_copy.jpg"},
    )
    assert cp.status_code == 201
    copy_id = cp.json()["id"]

    db.expire_all()
    obj_count_before = db.query(StorageObject).filter(StorageObject.company_id == t["c1"].id).count()
    quota_before = db.query(Company).filter(Company.id == t["c1"].id).first().storage_used_bytes

    # Soft-delete the logical copy while original remains active
    assert client.delete(f"/api/documents/{copy_id}", headers=h_ga).status_code == 200

    # Restore logical copy while active sibling shares the same StorageObject -> must SUCCEED (200)
    rst_copy = client.post(f"/api/documents/{copy_id}/restore", headers=h_ga)
    assert rst_copy.status_code == 200, f"Unexpected restore conflict: {rst_copy.text}"
    assert rst_copy.json()["deleted_at"] is None
    assert rst_copy.json()["folder_id"] == folder_id
    assert rst_copy.json()["copied_from_document_id"] == orig_id

    # Verify zero duplicate physical StorageObject created & quota untouched & refs active
    db.expire_all()
    assert db.query(StorageObject).filter(StorageObject.company_id == t["c1"].id).count() == obj_count_before
    assert db.query(Company).filter(Company.id == t["c1"].id).first().storage_used_bytes == quota_before
    active_refs = (
        db.query(StorageObjectReference)
        .filter(
            StorageObjectReference.company_id == t["c1"].id,
            StorageObjectReference.entity_type == "document",
            StorageObjectReference.entity_id.in_([str(orig_id), str(copy_id)]),
            StorageObjectReference.lifecycle_state == "active",
        )
        .count()
    )
    assert active_refs == 2

    # Symmetric case: delete original while copy active -> restore original cleanly
    assert client.delete(f"/api/documents/{orig_id}", headers=h_ga).status_code == 200
    rst_orig = client.post(f"/api/documents/{orig_id}/restore", headers=h_ga)
    assert rst_orig.status_code == 200

    # Genuine new duplicate upload of identical bytes STILL returns 409 Conflict
    dup_up = client.post(
        "/api/documents",
        headers=h_ga,
        files={"file": ("new_dup.jpg", io.BytesIO(payload), "image/jpeg")},
    )
    assert dup_up.status_code == 409

    # Cross-company restore denied with 404
    assert client.delete(f"/api/documents/{copy_id}", headers=h_ga).status_code == 200
    assert client.post(f"/api/documents/{copy_id}/restore", headers=h_c2_ga).status_code == 404


def test_item_c_multi_asset_partial_failure_ordering_restore_and_retry(client, db, phase2db_tenants, monkeypatch):
    t = phase2db_tenants
    pwd = t["password"]
    h_ga = _login(client, t["u_ga"].email, pwd)

    # 1. Upload document and generate cached thumbnail (creates 2 StorageObjects + 2 Refs)
    img_bytes = _make_jpeg_bytes(64, 64, (120, 30, 45))
    up = client.post(
        "/api/documents",
        headers=h_ga,
        files={"file": ("multi_asset.jpg", io.BytesIO(img_bytes), "image/jpeg")},
    )
    assert up.status_code == 200
    doc_id = up.json()["id"]

    th_resp = client.get(f"/api/documents/{doc_id}/thumbnail", headers=h_ga)
    assert th_resp.status_code == 200

    db.expire_all()
    main_ref = (
        db.query(StorageObjectReference)
        .filter(StorageObjectReference.entity_type == "document", StorageObjectReference.entity_id == str(doc_id))
        .first()
    )
    thumb_ref = (
        db.query(StorageObjectReference)
        .filter(StorageObjectReference.entity_type == "document_thumbnail", StorageObjectReference.entity_id == str(doc_id))
        .first()
    )
    assert main_ref is not None and thumb_ref is not None
    main_obj_id = main_ref.storage_object_id
    thumb_obj_id = thumb_ref.storage_object_id
    assert main_obj_id != thumb_obj_id

    # Soft delete first
    assert client.delete(f"/api/documents/{doc_id}", headers=h_ga).status_code == 200

    # 2. Simulate unlink failure ONLY on thumbnail asset
    real_unlink = os.unlink

    def fail_on_thumb(path):
        if "_thumb_200" in str(path):
            raise OSError("Simulated thumbnail unlink I/O failure")
        return real_unlink(path)

    monkeypatch.setattr(os, "unlink", fail_on_thumb)
    perm_res = client.delete(f"/api/documents/{doc_id}/permanent", headers=h_ga)
    monkeypatch.undo()

    assert perm_res.status_code == 200
    assert perm_res.json()["status"] == "delete_failed"

    db.expire_all()
    doc_row = db.query(Document).filter(Document.id == doc_id).first()
    main_ref = db.query(StorageObjectReference).filter(StorageObjectReference.id == main_ref.id).first()
    main_obj = db.query(StorageObject).filter(StorageObject.id == main_obj_id).first()
    thumb_obj = db.query(StorageObject).filter(StorageObject.id == thumb_obj_id).first()

    # Main reference & main object MUST NOT be purged while associated asset failed!
    assert doc_row.purged_at is None
    assert doc_row.permanent_delete_status == "delete_failed"
    assert doc_row.deleted_at is not None
    assert main_ref.lifecycle_state != "purged"
    assert main_obj.status != "purged"
    assert thumb_obj.status == "delete_failed"

    # Must NOT appear active or readable in GET/file while in delete_failed
    assert client.get(f"/api/documents/{doc_id}", headers=h_ga).status_code == 404
    assert client.get(f"/api/documents/{doc_id}/file", headers=h_ga).status_code == 404

    # 3. Recoverable restore while main object & disk file are still intact -> allowed!
    rst = client.post(f"/api/documents/{doc_id}/restore", headers=h_ga)
    assert rst.status_code == 200, f"Recoverable restore failed: {rst.text}"
    assert rst.json()["deleted_at"] is None
    assert client.get(f"/api/documents/{doc_id}/file", headers=h_ga).status_code == 200

    # Calling retry_failed_deletions after restore MUST NOT purge restored document
    StorageManager.retry_failed_deletions(db)
    db.expire_all()
    assert db.query(Document).filter(Document.id == doc_id).first().deleted_at is None
    assert client.get(f"/api/documents/{doc_id}/file", headers=h_ga).status_code == 200

    # 4. Now fail permanent delete on thumb again, then complete cleanly via retry worker (idempotent)
    assert client.delete(f"/api/documents/{doc_id}", headers=h_ga).status_code == 200
    monkeypatch.setattr(os, "unlink", fail_on_thumb)
    perm_res2 = client.delete(f"/api/documents/{doc_id}/permanent", headers=h_ga)
    monkeypatch.undo()
    assert perm_res2.json()["status"] == "delete_failed"

    StorageManager.retry_failed_deletions(db)
    StorageManager.retry_failed_deletions(db)  # Idempotent repeat
    db.expire_all()
    doc_final = db.query(Document).filter(Document.id == doc_id).first()
    assert doc_final.purged_at is not None
    assert doc_final.permanent_delete_status == "purged"
    assert db.query(Company).filter(Company.id == t["c1"].id).first().storage_used_bytes == 0
    assert db.query(StorageObject).filter(StorageObject.id == main_obj_id).first().status == "purged"
    assert db.query(StorageObject).filter(StorageObject.id == thumb_obj_id).first().status == "purged"


def test_item_c_restore_rejected_and_read_blocked_if_main_reference_purged(client, db, phase2db_tenants):
    t = phase2db_tenants
    pwd = t["password"]
    h_ga = _login(client, t["u_ga"].email, pwd)

    img_bytes = _make_jpeg_bytes(44, 44, (90, 90, 10))
    up = client.post(
        "/api/documents",
        headers=h_ga,
        files={"file": ("purged_main_test.jpg", io.BytesIO(img_bytes), "image/jpeg")},
    )
    assert up.status_code == 200
    doc_id = up.json()["id"]
    assert client.delete(f"/api/documents/{doc_id}", headers=h_ga).status_code == 200

    # Simulate partial state where main StorageObject & main StorageObjectReference were irreversibly purged
    # even though doc.purged_at is None (permanent_delete_status = 'delete_failed')
    obj_ids = StorageManager.detach_and_mark_entity_for_purge(
        db,
        ownership_scope="company",
        company_id=t["c1"].id,
        entity_type="document",
        entity_id=str(doc_id),
    )
    db.commit()
    for oid in obj_ids:
        assert StorageManager.execute_storage_object_purge(db, oid) is True

    doc = db.query(Document).filter(Document.id == doc_id).first()
    doc.permanent_delete_status = "delete_failed"
    doc.purged_at = None
    db.commit()

    # Restore MUST be safely rejected (cannot reactivate doc without valid main storage)
    rst = client.post(f"/api/documents/{doc_id}/restore", headers=h_ga)
    assert rst.status_code in (400, 404, 409)
    db.expire_all()
    assert db.query(Document).filter(Document.id == doc_id).first().deleted_at is not None

    # Even if deleted_at and permanent_delete_status were cleared on a purged storage ref, read & download MUST reject
    doc = db.query(Document).filter(Document.id == doc_id).first()
    doc.deleted_at = None
    doc.permanent_delete_status = None
    db.commit()
    assert client.get(f"/api/documents/{doc_id}", headers=h_ga).status_code == 404
    assert client.get(f"/api/documents/{doc_id}/file", headers=h_ga).status_code == 404


def test_item_c_shared_object_preserved_when_sibling_permanently_deleted_with_partial_failure(
    client, db, phase2db_tenants, monkeypatch
):
    t = phase2db_tenants
    pwd = t["password"]
    h_ga = _login(client, t["u_ga"].email, pwd)

    img_bytes = _make_jpeg_bytes(55, 55, (15, 200, 80))
    up_a = client.post(
        "/api/documents",
        headers=h_ga,
        files={"file": ("shared_sibling_a.jpg", io.BytesIO(img_bytes), "image/jpeg")},
    )
    assert up_a.status_code == 200
    doc_a_id = up_a.json()["id"]
    doc_a_row = db.query(Document).filter(Document.id == doc_a_id).first()
    doc_a_row.ocr_status = OcrStatus.COMPLETED
    db.commit()

    cp_b = client.post(f"/api/documents/{doc_a_id}/copy", headers=h_ga, json={"new_filename": "shared_sibling_b.jpg"})
    assert cp_b.status_code == 201
    doc_b_id = cp_b.json()["id"]

    # Generate thumbnail specifically on copy doc_b
    assert client.get(f"/api/documents/{doc_b_id}/thumbnail", headers=h_ga).status_code == 200

    # Fail thumbnail unlink on doc_b permanent delete
    real_unlink = os.unlink

    def fail_copy_thumb(path):
        if "_thumb_200" in str(path):
            raise OSError("Simulated copy thumb failure")
        return real_unlink(path)

    monkeypatch.setattr(os, "unlink", fail_copy_thumb)
    perm_b = client.delete(f"/api/documents/{doc_b_id}/permanent", headers=h_ga)
    monkeypatch.undo()
    assert perm_b.status_code == 200
    assert perm_b.json()["status"] == "delete_failed"

    # doc_b main reference must NOT be prematurely purged before secondary completes
    db.expire_all()
    b_ref = (
        db.query(StorageObjectReference)
        .filter(StorageObjectReference.entity_type == "document", StorageObjectReference.entity_id == str(doc_b_id))
        .first()
    )
    assert b_ref.lifecycle_state != "purged"

    # Sibling doc_a MUST remain 100% active & downloadable
    assert client.get(f"/api/documents/{doc_a_id}/file", headers=h_ga).status_code == 200

    # Retry completes doc_b purge, leaving doc_a untouched
    StorageManager.retry_failed_deletions(db)
    db.expire_all()
    assert db.query(Document).filter(Document.id == doc_b_id).first().purged_at is not None
    b_ref_after = db.query(StorageObjectReference).filter(StorageObjectReference.id == b_ref.id).first()
    assert b_ref_after.lifecycle_state == "purged"
    assert client.get(f"/api/documents/{doc_a_id}/file", headers=h_ga).status_code == 200


def test_item_c_failure_during_main_object_purge_single_and_multi_asset(client, db, phase2db_tenants, monkeypatch):
    t = phase2db_tenants
    pwd = t["password"]
    h_ga = _login(client, t["u_ga"].email, pwd)

    # Multi-asset doc where thumbnail succeeds, then main-object purge fails on unlink
    img_bytes = _make_jpeg_bytes(49, 49, (210, 50, 90))
    up = client.post(
        "/api/documents",
        headers=h_ga,
        files={"file": ("main_fail_test.jpg", io.BytesIO(img_bytes), "image/jpeg")},
    )
    assert up.status_code == 200
    doc_id = up.json()["id"]
    assert client.get(f"/api/documents/{doc_id}/thumbnail", headers=h_ga).status_code == 200

    real_unlink = os.unlink

    def fail_on_main_only(path):
        if "_thumb_200" not in str(path):
            raise OSError("Simulated main object unlink failure")
        return real_unlink(path)

    # Note: deleting directly without soft-delete must ALSO mark deleted_at (never active while delete_failed!)
    monkeypatch.setattr(os, "unlink", fail_on_main_only)
    res_perm = client.delete(f"/api/documents/{doc_id}/permanent", headers=h_ga)
    monkeypatch.undo()
    assert res_perm.status_code == 200
    assert res_perm.json()["status"] == "delete_failed"

    db.expire_all()
    doc = db.query(Document).filter(Document.id == doc_id).first()
    assert doc.deleted_at is not None
    assert doc.purged_at is None
    assert doc.permanent_delete_status == "delete_failed"
    assert client.get(f"/api/documents/{doc_id}", headers=h_ga).status_code == 404
    assert client.get(f"/api/documents/{doc_id}/file", headers=h_ga).status_code == 404

    # Thumbnail is already purged while main object is still on disk (delete_failed) -> restore succeeds & regenerates thumb later!
    rst = client.post(f"/api/documents/{doc_id}/restore", headers=h_ga)
    assert rst.status_code == 200
    assert client.get(f"/api/documents/{doc_id}/file", headers=h_ga).status_code == 200
    assert client.get(f"/api/documents/{doc_id}/thumbnail", headers=h_ga).status_code == 200

    # Successful permanent delete of single/multi-asset completes cleanly
    res_ok = client.delete(f"/api/documents/{doc_id}/permanent", headers=h_ga)
    assert res_ok.status_code == 200
    assert res_ok.json()["status"] == "purged"
    # Repeated call is idempotent
    res_ok2 = client.delete(f"/api/documents/{doc_id}/permanent", headers=h_ga)
    assert res_ok2.status_code == 404  # purged doc returns 404 via API anti-enumeration
    # Service-level idempotent repeat returns purged cleanly with 0 released bytes
    res_svc = StorageManager.permanently_delete_document(db, document_id=doc_id)
    assert res_svc["status"] == "purged"
    assert res_svc["released_bytes"] == 0
