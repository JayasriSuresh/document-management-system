"""
Track 2 Phase 2A Automated Tests: Hierarchical Folder Foundation.

Covers:
- Company isolation & branch isolation
- Scope-homogeneous trees (company-wide `branch_id IS NULL` vs branch-specific)
- Parent ownership validation, normalized duplicate checks (including NULL parents/branches),
  and name reuse after soft deletion
- Cycle prevention, max depth (10), subtree descendant depth maintenance, and concurrent moves
- RBAC permissions (`GLOBAL_ADMIN`, `ADMIN`, `STAFF`, `UPLOADER`, `MASTER_ADMIN`)
- `DocumentAccessPolicy`-scoped `visible_document_count` and Unfiled (`folder_id IS NULL`) summary
- Safe empty-folder soft deletion blocked by subfolders, active docs, and trashed non-purged docs
- PostgreSQL 17 column-targeted `ON DELETE SET NULL (folder_id)` preserving `documents.company_id`
  and leaving `StorageObject` / `Document` records untouched
- Append-only audit events (`folder.create`, `folder.update`, `folder.move`, `folder.delete`)
"""

import os
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from app.auth import create_access_token, get_password_hash
from app.auth.permissions import FOLDER_MANAGE, FOLDER_VIEW
from app.auth.role_permissions import (
    ROLE_ADMIN,
    ROLE_GLOBAL_ADMIN,
    ROLE_MASTER_ADMIN,
    ROLE_PERMISSIONS,
    ROLE_STAFF,
    ROLE_UPLOADER,
)
from app.config import settings
from app.database import SessionLocal, engine, engine
from app.main import app
from app.models import (
    AccountStatus,
    AuditLog,
    Branch,
    Company,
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
from app.services.document_type_service import DocumentTypeService


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _cleanup_company(db, company_id: int):
    db.rollback()
    db.query(Document).filter(Document.company_id == company_id).update(
        {Document.folder_id: None, Document.copied_from_document_id: None},
        synchronize_session=False,
    )
    db.query(Document).filter(Document.company_id == company_id).delete(synchronize_session=False)
    db.query(StorageObjectReference).filter(StorageObjectReference.company_id == company_id).delete(synchronize_session=False)
    db.query(StorageObject).filter(StorageObject.company_id == company_id).delete(synchronize_session=False)
    for d in range(10, 0, -1):
        db.query(Folder).filter(Folder.company_id == company_id, Folder.depth == d).delete(synchronize_session=False)
    db.query(Folder).filter(Folder.company_id == company_id).delete(synchronize_session=False)

    user_ids = [r[0] for r in db.query(User.id).filter(User.company_id == company_id).all()]
    if user_ids:
        db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id.in_(user_ids)).delete(synchronize_session=False)
    db.query(User).filter(User.company_id == company_id).delete(synchronize_session=False)
    db.query(Branch).filter(Branch.company_id == company_id).delete(synchronize_session=False)
    db.query(Company).filter(Company.id == company_id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def folder_env(db):
    tag = uuid.uuid4().hex[:8]
    pwd = get_password_hash("Password@123")

    ma = MasterAdmin(
        name=f"Master Folder {tag}",
        email=f"ma_fld_{tag}@example.com",
        password_hash=pwd,
        status=AccountStatus.ACTIVE,
    )
    db.add(ma)

    co_a = Company(name=f"Alpha Folders {tag}", code=f"AFLD_{tag}", gstin="33AABCA1234F1Z5")
    co_b = Company(name=f"Beta Folders {tag}", code=f"BFLD_{tag}", gstin="29AABCB1234F1Z5")
    db.add_all([co_a, co_b])
    db.flush()

    br_a1 = Branch(company_id=co_a.id, name="Alpha Branch 1", code=f"AB1_{tag}")
    br_a2 = Branch(company_id=co_a.id, name="Alpha Branch 2", code=f"AB2_{tag}")
    br_a_inactive = Branch(company_id=co_a.id, name="Alpha Inactive", code=f"ABI_{tag}", status="inactive")
    br_b1 = Branch(company_id=co_b.id, name="Beta Branch 1", code=f"BB1_{tag}")
    db.add_all([br_a1, br_a2, br_a_inactive, br_b1])
    db.flush()

    DocumentTypeService.provision_company_defaults(db, co_a.id)
    DocumentTypeService.provision_company_defaults(db, co_b.id)

    ga_a = User(
        company_id=co_a.id, branch_id=br_a1.id, name="Alpha GA",
        email=f"ga_a_{tag}@example.com", password_hash=pwd,
        role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE,
    )
    ba_a1 = User(
        company_id=co_a.id, branch_id=br_a1.id, name="Alpha BA1",
        email=f"ba_a1_{tag}@example.com", password_hash=pwd,
        role=UserRole.ADMIN, status=AccountStatus.ACTIVE,
    )
    staff_a1 = User(
        company_id=co_a.id, branch_id=br_a1.id, name="Alpha Staff1",
        email=f"st_a1_{tag}@example.com", password_hash=pwd,
        role=UserRole.STAFF, status=AccountStatus.ACTIVE,
    )
    uploader_a1 = User(
        company_id=co_a.id, branch_id=br_a1.id, name="Alpha Uploader1",
        email=f"up_a1_{tag}@example.com", password_hash=pwd,
        role=UserRole.UPLOADER, status=AccountStatus.ACTIVE,
    )
    ba_b1 = User(
        company_id=co_b.id, branch_id=br_b1.id, name="Beta GA",
        email=f"ga_b_{tag}@example.com", password_hash=pwd,
        role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE,
    )
    db.add_all([ga_a, ba_a1, staff_a1, uploader_a1, ba_b1])
    db.flush()

    db.add_all([
        UserRoleAssignment(user_id=ga_a.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=co_a.id),
        UserRoleAssignment(user_id=ba_a1.id, role="ADMIN", scope_type="branch", scope_id=br_a1.id),
        UserRoleAssignment(user_id=staff_a1.id, role="STAFF", scope_type="branch", scope_id=br_a1.id),
        UserRoleAssignment(user_id=uploader_a1.id, role="UPLOADER", scope_type="branch", scope_id=br_a1.id),
        UserRoleAssignment(user_id=ba_b1.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=co_b.id),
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
        "br_a1": br_a1,
        "br_a2": br_a2,
        "br_a_inactive": br_a_inactive,
        "br_b1": br_b1,
        "ga_a": ga_a,
        "ba_a1": ba_a1,
        "staff_a1": staff_a1,
        "uploader_a1": uploader_a1,
        "ba_b1": ba_b1,
        "ga_headers": {"Authorization": f"Bearer {_tok(ga_a)}"},
        "ba_headers": {"Authorization": f"Bearer {_tok(ba_a1, 'app')}"},
        "staff_headers": {"Authorization": f"Bearer {_tok(staff_a1, 'app')}"},
        "uploader_headers": {"Authorization": f"Bearer {_tok(uploader_a1, 'app')}"},
        "gb_headers": {"Authorization": f"Bearer {_tok(ba_b1)}"},
    }

    _cleanup_company(db, co_a.id)
    _cleanup_company(db, co_b.id)
    db.query(MasterAdmin).filter(MasterAdmin.id == ma.id).delete(synchronize_session=False)
    db.commit()


def test_folder_permissions_company_branch_isolation_and_scope_homogeneity(folder_env, db):
    assert FOLDER_VIEW in ROLE_PERMISSIONS[ROLE_GLOBAL_ADMIN]
    assert FOLDER_MANAGE in ROLE_PERMISSIONS[ROLE_GLOBAL_ADMIN]
    assert FOLDER_VIEW in ROLE_PERMISSIONS[ROLE_ADMIN]
    assert FOLDER_MANAGE in ROLE_PERMISSIONS[ROLE_ADMIN]
    assert FOLDER_VIEW in ROLE_PERMISSIONS[ROLE_STAFF]
    assert FOLDER_MANAGE not in ROLE_PERMISSIONS[ROLE_STAFF]
    assert FOLDER_VIEW in ROLE_PERMISSIONS[ROLE_UPLOADER]
    assert FOLDER_MANAGE not in ROLE_PERMISSIONS[ROLE_UPLOADER]
    assert FOLDER_VIEW not in ROLE_PERMISSIONS[ROLE_MASTER_ADMIN]
    assert FOLDER_MANAGE not in ROLE_PERMISSIONS[ROLE_MASTER_ADMIN]

    client = folder_env["client"]
    ga_h = folder_env["ga_headers"]
    ba_h = folder_env["ba_headers"]
    st_h = folder_env["staff_headers"]
    up_h = folder_env["uploader_headers"]
    ma_h = folder_env["ma_headers"]
    gb_h = folder_env["gb_headers"]
    br_a1 = folder_env["br_a1"]
    br_a2 = folder_env["br_a2"]
    br_a_inactive = folder_env["br_a_inactive"]
    br_b1 = folder_env["br_b1"]

    # Master Admin denied all tenant folder access
    assert client.get("/api/folders", headers=ma_h).status_code == 403
    assert client.post("/api/folders", headers=ma_h, json={"name": "MA Denied"}).status_code == 403

    # GLOBAL_ADMIN creates company-wide root + subfolder
    cw_root = client.post(
        "/api/folders",
        headers=ga_h,
        json={"name": "  Company   Policies  ", "description": "Org-wide docs", "branch_id": None},
    )
    assert cw_root.status_code == 201, cw_root.text
    cw_root_id = cw_root.json()["id"]
    assert cw_root.json()["name"] == "Company Policies"
    assert cw_root.json()["scope"] == "company_wide"
    assert cw_root.json()["branch_id"] is None
    assert cw_root.json()["depth"] == 1

    cw_child = client.post(
        "/api/folders",
        headers=ga_h,
        json={"name": "HR Templates", "parent_folder_id": cw_root_id},
    )
    assert cw_child.status_code == 201
    assert cw_child.json()["branch_id"] is None
    assert cw_child.json()["depth"] == 2

    # Scope homogeneity: cannot create branch-specific folder inside company-wide parent
    bad_mixed = client.post(
        "/api/folders",
        headers=ga_h,
        json={"name": "Mixed Child", "parent_folder_id": cw_root_id, "branch_id": br_a1.id},
    )
    assert bad_mixed.status_code == 400

    # Branch Admin cannot create/edit/move/delete company-wide folders (403)
    assert client.post("/api/folders", headers=ba_h, json={"name": "BA Company Wide"}).status_code == 403
    assert client.post("/api/folders", headers=ba_h, json={"name": "Sub CW", "parent_folder_id": cw_root_id}).status_code == 403
    assert client.patch(f"/api/folders/{cw_root_id}", headers=ba_h, json={"name": "Tamper"}).status_code == 403
    assert client.delete(f"/api/folders/{cw_root_id}", headers=ba_h).status_code == 403

    # Branch Admin cannot create inside unassigned or inactive branches
    assert client.post("/api/folders", headers=ba_h, json={"name": "Other Branch", "branch_id": br_a2.id}).status_code == 403
    assert client.post("/api/folders", headers=ba_h, json={"name": "Foreign Branch", "branch_id": br_b1.id}).status_code == 404
    assert client.post("/api/folders", headers=ga_h, json={"name": "Inactive Br", "branch_id": br_a_inactive.id}).status_code == 400

    # Branch Admin creates root + child inside assigned branch br_a1
    b1_root = client.post(
        "/api/folders",
        headers=ba_h,
        json={"name": "Branch 1 Tax Docs", "branch_id": br_a1.id},
    )
    assert b1_root.status_code == 201
    b1_root_id = b1_root.json()["id"]
    assert b1_root.json()["scope"] == "branch"

    # Cannot put company-wide child inside branch parent
    assert client.post(
        "/api/folders",
        headers=ga_h,
        json={"name": "Bad CW Child", "parent_folder_id": b1_root_id, "branch_id": None},
    ).status_code == 400

    # GLOBAL_ADMIN creates branch folder in br_a2
    b2_root = client.post(
        "/api/folders",
        headers=ga_h,
        json={"name": "Branch 2 Confidential", "branch_id": br_a2.id},
    )
    assert b2_root.status_code == 201
    b2_root_id = b2_root.json()["id"]

    # STAFF & UPLOADER can browse cw_root & b1_root, CANNOT see br_a2, and CANNOT create/edit/move/delete
    for readonly_h in (st_h, up_h):
        lst = client.get("/api/folders", headers=readonly_h)
        assert lst.status_code == 200
        ids = {f["id"] for f in lst.json()}
        assert cw_root_id in ids
        assert b1_root_id in ids
        assert b2_root_id not in ids

        assert client.get(f"/api/folders/{b2_root_id}", headers=readonly_h).status_code == 404
        assert client.post("/api/folders", headers=readonly_h, json={"name": "Nope", "branch_id": br_a1.id}).status_code == 403
        assert client.patch(f"/api/folders/{b1_root_id}", headers=readonly_h, json={"name": "Nope"}).status_code == 403
        assert client.post(f"/api/folders/{b1_root_id}/move", headers=readonly_h, json={"target_parent_folder_id": None}).status_code == 403
        assert client.delete(f"/api/folders/{b1_root_id}", headers=readonly_h).status_code == 403

    # Branch Admin cannot view br_a2 folder detail or list br_a2
    assert client.get(f"/api/folders/{b2_root_id}", headers=ba_h).status_code == 404
    assert client.get(f"/api/folders?branch_id={br_a2.id}", headers=ba_h).status_code == 403

    # Cross-company isolation: Company B cannot read, parent under, edit, move, or delete Company A folders
    assert client.get(f"/api/folders/{cw_root_id}", headers=gb_h).status_code == 404
    assert client.post("/api/folders", headers=gb_h, json={"name": "Cross Parent", "parent_folder_id": cw_root_id}).status_code == 404
    assert client.patch(f"/api/folders/{cw_root_id}", headers=gb_h, json={"name": "Cross Rename"}).status_code == 404
    assert client.delete(f"/api/folders/{cw_root_id}", headers=gb_h).status_code == 404

    # Breadcrumbs check
    det = client.get(f"/api/folders/{cw_child.json()['id']}", headers=ba_h)
    assert det.status_code == 200
    assert [b["id"] for b in det.json()["breadcrumbs"]] == [cw_root_id, cw_child.json()["id"]]


def test_duplicate_names_soft_delete_reuse_cycles_depth_and_db_triggers(folder_env, db):
    client = folder_env["client"]
    ga_h = folder_env["ga_headers"]
    co_a = folder_env["co_a"]
    br_a1 = folder_env["br_a1"]
    br_a2 = folder_env["br_a2"]

    # 1. Duplicate name uniqueness with NULL branch_id & NULL parent_folder_id (NULLS NOT DISTINCT)
    r1 = client.post("/api/folders", headers=ga_h, json={"name": "Invoices Root"})
    assert r1.status_code == 201
    r1_id = r1.json()["id"]

    dup_cw = client.post("/api/folders", headers=ga_h, json={"name": "  invoices   root "})
    assert dup_cw.status_code == 409

    # Same name in different branch scope IS allowed
    b1_r = client.post("/api/folders", headers=ga_h, json={"name": "Invoices Root", "branch_id": br_a1.id})
    assert b1_r.status_code == 201
    b1_dup = client.post("/api/folders", headers=ga_h, json={"name": "INVOICES ROOT", "branch_id": br_a1.id})
    assert b1_dup.status_code == 409

    # Soft delete r1 -> name reuse succeeds cleanly
    assert client.delete(f"/api/folders/{r1_id}", headers=ga_h).status_code == 200
    reused = client.post("/api/folders", headers=ga_h, json={"name": "Invoices Root"})
    assert reused.status_code == 201
    assert reused.json()["id"] != r1_id

    # 2. Maximum hierarchy depth (10 allowed, 11 rejected) & subtree move depth propagation
    chain_ids = []
    parent_id = None
    for lvl in range(1, 11):
        res = client.post("/api/folders", headers=ga_h, json={"name": f"L{lvl}", "parent_folder_id": parent_id})
        assert res.status_code == 201, res.text
        assert res.json()["depth"] == lvl
        parent_id = res.json()["id"]
        chain_ids.append(parent_id)

    # Depth 11 must fail
    too_deep = client.post("/api/folders", headers=ga_h, json={"name": "L11", "parent_folder_id": parent_id})
    assert too_deep.status_code == 400

    # Subtree move tests: build sub_root (depth 1) -> sub_child (depth 2) -> sub_grand (depth 3)
    s1 = client.post("/api/folders", headers=ga_h, json={"name": "SubRoot"}).json()
    s2 = client.post("/api/folders", headers=ga_h, json={"name": "SubChild", "parent_folder_id": s1["id"]}).json()
    s3 = client.post("/api/folders", headers=ga_h, json={"name": "SubGrand", "parent_folder_id": s2["id"]}).json()

    # Cycle prevention: s1 -> s3 and self-parent s1 -> s1 rejected
    assert client.post(f"/api/folders/{s1['id']}/move", headers=ga_h, json={"target_parent_folder_id": s1["id"]}).status_code == 400
    assert client.post(f"/api/folders/{s1['id']}/move", headers=ga_h, json={"target_parent_folder_id": s3["id"]}).status_code == 400

    # Cross-scope move rejected
    assert client.post(f"/api/folders/{s1['id']}/move", headers=ga_h, json={"target_parent_folder_id": b1_r.json()["id"]}).status_code == 400

    # Moving 3-level subtree s1..s3 under L8 (depth 8 -> would become 9,10,11) rejected!
    l8_id = chain_ids[7]
    assert client.post(f"/api/folders/{s1['id']}/move", headers=ga_h, json={"target_parent_folder_id": l8_id}).status_code == 400

    # Moving 3-level subtree s1..s3 under L7 (depth 7 -> becomes 8, 9, 10) SUCCEEDS & propagates depths!
    l7_id = chain_ids[6]
    mv_ok = client.post(f"/api/folders/{s1['id']}/move", headers=ga_h, json={"target_parent_folder_id": l7_id})
    assert mv_ok.status_code == 200, mv_ok.text
    assert mv_ok.json()["depth"] == 8

    db.expire_all()
    assert db.query(Folder).filter(Folder.id == s2["id"]).first().depth == 9
    assert db.query(Folder).filter(Folder.id == s3["id"]).first().depth == 10

    # 3. Verify PostgreSQL DB trigger directly blocks cycles/branch-mismatch bypassing API
    db.begin_nested()
    with pytest.raises(DBAPIError):
        db.execute(
            text("UPDATE folders SET parent_folder_id = :grand WHERE id = :root"),
            {"grand": s3["id"], "root": s1["id"]},
        )
    db.rollback()

    b2_r = client.post("/api/folders", headers=ga_h, json={"name": "B2 Folder", "branch_id": br_a2.id}).json()
    with pytest.raises(DBAPIError):
        db.execute(
            text("INSERT INTO folders (company_id, branch_id, parent_folder_id, name, normalized_name, depth) VALUES (:cid, :b1, :p, 'Bad', 'bad', 2)"),
            {"cid": co_a.id, "b1": br_a1.id, "p": b2_r["id"]},
        )
    db.rollback()


def test_concurrent_opposing_moves_do_not_deadlock_or_create_cycles(folder_env, db):
    """Opposing concurrent moves A -> B and B -> A serialize deterministically without creating cycles."""
    client = folder_env["client"]
    ga_a = folder_env["ga_a"]
    ga_h = folder_env["ga_headers"]

    fa = client.post("/api/folders", headers=ga_h, json={"name": "Concurrent A"}).json()["id"]
    fb = client.post("/api/folders", headers=ga_h, json={"name": "Concurrent B"}).json()["id"]

    from app.context import AuthContext
    from app.services.folder_service import FolderService

    ctx = AuthContext(
        user_id=ga_a.id,
        user_email=ga_a.email,
        user_name=ga_a.name,
        role=UserRole.GLOBAL_ADMIN,
        company_id=ga_a.company_id,
        company_name="Alpha",
        company_code="A",
        company_status=folder_env["co_a"].status,
        branch_id=ga_a.branch_id,
        branch_name="Br1",
        branch_code="B1",
        permissions=set(ROLE_PERMISSIONS[ROLE_GLOBAL_ADMIN]),
        assignments=(),
    )

    def _try_move(src_id: int, dst_id: int) -> tuple[str, int | None, str | None]:
        s = SessionLocal()
        try:
            FolderService.move_folder(s, ctx, folder_id=src_id, target_parent_folder_id=dst_id)
            s.commit()
            return ("ok", None, None)
        except HTTPException as exc:
            s.rollback()
            return ("rejected", exc.status_code, str(exc.detail))
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_try_move, fa, fb)
        f2 = pool.submit(_try_move, fb, fa)
        results = sorted([f1.result(), f2.result()], key=lambda item: item[0])

    assert [r[0] for r in results] == ["ok", "rejected"]
    assert results[1][1] == 400
    assert "descendant" in (results[1][2] or "").lower()
    db.expire_all()
    a_row = db.query(Folder).filter(Folder.id == fa).first()
    b_row = db.query(Folder).filter(Folder.id == fb).first()
    assert not (a_row.parent_folder_id == fb and b_row.parent_folder_id == fa)


def test_counts_policy_unfiled_delete_guards_pg17_fk_and_audits(folder_env, db):
    client = folder_env["client"]
    ga_h = folder_env["ga_headers"]
    ba_h = folder_env["ba_headers"]
    st_h = folder_env["staff_headers"]
    up_h = folder_env["uploader_headers"]
    co_a = folder_env["co_a"]
    br_a1 = folder_env["br_a1"]
    br_a2 = folder_env["br_a2"]
    ga_a = folder_env["ga_a"]
    staff_a1 = folder_env["staff_a1"]
    uploader_a1 = folder_env["uploader_a1"]

    # Create company-wide folder + branch folder + subfolder
    cw = client.post("/api/folders", headers=ga_h, json={"name": "Shared Hub"}).json()
    cw_child = client.post("/api/folders", headers=ga_h, json={"name": "Child Hub", "parent_folder_id": cw["id"]}).json()
    b1_f = client.post("/api/folders", headers=ga_h, json={"name": "Br1 Docs", "branch_id": br_a1.id}).json()
    empty_b1 = client.post("/api/folders", headers=ga_h, json={"name": "Empty Br1", "branch_id": br_a1.id}).json()

    # Seed StorageObject + documents in cw, b1_f, and Unfiled (folder_id=None)
    so = StorageObject(
        ownership_scope="company",
        company_id=co_a.id,
        owner_key=f"company:{co_a.id}",
        branch_id=br_a1.id,
        storage_key=f"{co_a.id}/{br_a1.id}/sample_{uuid.uuid4().hex}.png",
        category="uploaded_document",
        size_bytes=200,
        status="active",
    )
    db.add(so)
    db.flush()

    now = datetime.utcnow()
    # In cw: 1 br_a2 doc (GA only), 1 recent staff_a1 doc, 1 old (>30d) staff_a1 doc, 1 recent uploader_a1 doc
    d_cw_b2 = Document(company_id=co_a.id, branch_id=br_a2.id, uploaded_by=ga_a.id, folder_id=cw["id"], original_filename="b2.png", storage_key=f"k1_{uuid.uuid4().hex}", mime_type="image/png", file_size=10, ocr_status=OcrStatus.COMPLETED)
    d_cw_st_new = Document(company_id=co_a.id, branch_id=br_a1.id, uploaded_by=staff_a1.id, folder_id=cw["id"], original_filename="st_new.png", storage_key=f"k2_{uuid.uuid4().hex}", mime_type="image/png", file_size=10, ocr_status=OcrStatus.COMPLETED)
    d_cw_st_old = Document(company_id=co_a.id, branch_id=br_a1.id, uploaded_by=staff_a1.id, folder_id=cw["id"], original_filename="st_old.png", storage_key=f"k3_{uuid.uuid4().hex}", mime_type="image/png", file_size=10, ocr_status=OcrStatus.COMPLETED, created_at=now - timedelta(days=35))
    d_cw_up = Document(company_id=co_a.id, branch_id=br_a1.id, uploaded_by=uploader_a1.id, folder_id=cw["id"], original_filename="up.png", storage_key=f"k4_{uuid.uuid4().hex}", mime_type="image/png", file_size=10, ocr_status=OcrStatus.COMPLETED)

    # In b1_f: 1 soft-deleted (Trash) non-purged doc owned by ga_a
    d_trash = Document(company_id=co_a.id, branch_id=br_a1.id, uploaded_by=ga_a.id, folder_id=b1_f["id"], original_filename="trash.png", storage_key=f"k5_{uuid.uuid4().hex}", mime_type="image/png", file_size=10, ocr_status=OcrStatus.COMPLETED, deleted_at=now)

    # Unfiled (folder_id=None): 1 staff_a1 recent doc, 1 ga_a br_a2 doc
    d_unfiled_st = Document(company_id=co_a.id, branch_id=br_a1.id, uploaded_by=staff_a1.id, folder_id=None, original_filename="uf_st.png", storage_key=f"k6_{uuid.uuid4().hex}", mime_type="image/png", file_size=10, ocr_status=OcrStatus.COMPLETED)
    d_unfiled_b2 = Document(company_id=co_a.id, branch_id=br_a2.id, uploaded_by=ga_a.id, folder_id=None, original_filename="uf_b2.png", storage_key=f"k7_{uuid.uuid4().hex}", mime_type="image/png", file_size=10, ocr_status=OcrStatus.COMPLETED)
    db.add_all([d_cw_b2, d_cw_st_new, d_cw_st_old, d_cw_up, d_trash, d_unfiled_st, d_unfiled_b2])
    db.commit()

    # Check policy-filtered visible_document_count on Shared Hub (cw):
    # GA sees 4 (b2 + st_new + st_old + up)
    assert client.get(f"/api/folders/{cw['id']}", headers=ga_h).json()["visible_document_count"] == 4
    # Branch Admin (br_a1) sees 3 (excludes br_a2 doc!)
    assert client.get(f"/api/folders/{cw['id']}", headers=ba_h).json()["visible_document_count"] == 3
    # Staff (br_a1) sees 1 (only st_new within 30d!)
    assert client.get(f"/api/folders/{cw['id']}", headers=st_h).json()["visible_document_count"] == 1
    # Uploader (br_a1) sees 1 (only up!)
    assert client.get(f"/api/folders/{cw['id']}", headers=up_h).json()["visible_document_count"] == 1

    # Unfiled summary respects policy (and no synthetic folder row created!)
    assert client.get("/api/folders/unfiled-summary", headers=ga_h).json()["visible_document_count"] == 2
    assert client.get("/api/folders/unfiled-summary", headers=ba_h).json()["visible_document_count"] == 1
    assert client.get("/api/folders/unfiled-summary", headers=st_h).json()["visible_document_count"] == 1
    assert client.get("/api/folders/unfiled-summary", headers=up_h).json()["visible_document_count"] == 0

    # Delete guards (generic 409 without exposing hidden counts):
    # 1) Blocked by active documents
    del_active = client.delete(f"/api/folders/{cw['id']}", headers=ga_h)
    assert del_active.status_code == 409
    assert "4" not in del_active.json()["detail"]

    # 2) Blocked by trashed (non-purged) document inside folder b1_f
    assert b1_f["id"] is not None
    assert client.get(f"/api/folders/{b1_f['id']}", headers=ga_h).json()["visible_document_count"] == 0  # Trash excluded from active count
    assert client.delete(f"/api/folders/{b1_f['id']}", headers=ga_h).status_code == 409  # Trash still blocks deletion!

    # 3) Blocked by active child folder
    assert client.delete(f"/api/folders/{cw['id']}", headers=ga_h).status_code == 409
    # Delete child folder cleanly -> now cw_child is soft-deleted
    assert client.delete(f"/api/folders/{cw_child['id']}", headers=ga_h).status_code == 200
    assert client.delete(f"/api/folders/{empty_b1['id']}", headers=ba_h).status_code == 200

    # Verify physical StorageObject & Document rows remain untouched
    assert db.query(StorageObject).filter(StorageObject.id == so.id).first().status == "active"

    # Verify PostgreSQL 17 column-targeted `ON DELETE SET NULL (folder_id)` does NOT null company_id
    # Create an unguarded raw folder row, link a doc, purge/delete folder row cleanly in SQL inside savepoint test
    fk_folder = Folder(company_id=co_a.id, branch_id=br_a1.id, name="RawFK", normalized_name="rawfk", depth=1)
    db.add(fk_folder)
    db.flush()
    fk_doc = Document(company_id=co_a.id, branch_id=br_a1.id, uploaded_by=ga_a.id, folder_id=fk_folder.id, original_filename="fk.png", storage_key=f"k8_{uuid.uuid4().hex}", mime_type="image/png", file_size=10, ocr_status=OcrStatus.COMPLETED)
    db.add(fk_doc)
    db.commit()

    db.execute(text("DELETE FROM folders WHERE id = :fid"), {"fid": fk_folder.id})
    db.commit()
    db.expire_all()
    refreshed_fk_doc = db.query(Document).filter(Document.id == fk_doc.id).first()
    assert refreshed_fk_doc is not None
    assert refreshed_fk_doc.company_id == co_a.id
    assert refreshed_fk_doc.folder_id is None

    # Rename & move to generate update + move audit events and verify sanitization
    mv_res = client.post(f"/api/folders/{b1_f['id']}/move", headers=ba_h, json={"target_parent_folder_id": None})
    assert mv_res.status_code == 200
    upd_res = client.patch(f"/api/folders/{b1_f['id']}", headers=ba_h, json={"name": "Br1 Renamed", "description": "Updated"})
    assert upd_res.status_code == 200

    audits = db.query(AuditLog).filter(AuditLog.company_id == co_a.id, AuditLog.object_type == "folder").all()
    actions = {a.action for a in audits}
    assert {"folder.create", "folder.update", "folder.move", "folder.delete"}.issubset(actions)
    for a in audits:
        assert "ocr_text" not in a.event_metadata


def test_phase2a_conditions_subtree_shallow_move_conflicts_inactive_branch_and_filters(folder_env, db):
    """Covers carried-forward Phase 2A conditions #1, #2, #3, and #4."""
    client = folder_env["client"]
    ga_h = folder_env["ga_headers"]
    ba_h = folder_env["ba_headers"]
    br_a1 = folder_env["br_a1"]
    br_a2 = folder_env["br_a2"]
    br_inactive = folder_env["br_a_inactive"]

    # Condition #1: Shallower subtree move decrements descendant depths
    top = client.post("/api/folders", headers=ga_h, json={"name": "Top", "branch_id": br_a1.id}).json()
    mid = client.post("/api/folders", headers=ga_h, json={"name": "Mid", "parent_folder_id": top["id"]}).json()
    sub = client.post("/api/folders", headers=ga_h, json={"name": "Sub", "parent_folder_id": mid["id"]}).json()
    leaf = client.post("/api/folders", headers=ga_h, json={"name": "Leaf", "parent_folder_id": sub["id"]}).json()
    assert (top["depth"], mid["depth"], sub["depth"], leaf["depth"]) == (1, 2, 3, 4)

    mv_root = client.post(f"/api/folders/{sub['id']}/move", headers=ga_h, json={"target_parent_folder_id": None})
    assert mv_root.status_code == 200
    assert mv_root.json()["depth"] == 1
    assert client.get(f"/api/folders/{leaf['id']}", headers=ga_h).json()["depth"] == 2

    # Condition #2: Rename & move duplicate-name conflicts -> 409 Conflict
    existing_root = client.post("/api/folders", headers=ga_h, json={"name": "Existing Root", "branch_id": br_a1.id}).json()
    assert client.patch(f"/api/folders/{sub['id']}", headers=ga_h, json={"name": "existing root"}).status_code == 409

    dup_child = client.post("/api/folders", headers=ga_h, json={"name": "Existing Root", "parent_folder_id": top["id"]})
    assert dup_child.status_code == 201
    mv_dup = client.post(f"/api/folders/{existing_root['id']}/move", headers=ga_h, json={"target_parent_folder_id": top["id"]})
    assert mv_dup.status_code == 409

    # Condition #3: Inactive branch move/create rejection
    inactive_f1 = Folder(
        company_id=folder_env["co_a"].id, branch_id=br_inactive.id,
        name="Inactive 1", normalized_name="inactive 1", depth=1,
    )
    inactive_f2 = Folder(
        company_id=folder_env["co_a"].id, branch_id=br_inactive.id,
        name="Inactive 2", normalized_name="inactive 2", depth=1,
    )
    db.add_all([inactive_f1, inactive_f2])
    db.commit()
    mv_inactive = client.post(
        f"/api/folders/{inactive_f1.id}/move",
        headers=ga_h,
        json={"target_parent_folder_id": inactive_f2.id},
    )
    assert mv_inactive.status_code == 400
    assert "deactivated branch" in mv_inactive.json()["detail"].lower()

    # Condition #4: Folder listing filters (scope, branch_id, root_only, parent_folder_id, children)
    cw_root = client.post("/api/folders", headers=ga_h, json={"name": "CW Root"}).json()
    b2_root = client.post("/api/folders", headers=ga_h, json={"name": "B2 Root", "branch_id": br_a2.id}).json()

    only_cw = client.get("/api/folders?scope=company", headers=ga_h).json()
    assert all(f["branch_id"] is None for f in only_cw)
    assert cw_root["id"] in [f["id"] for f in only_cw]

    only_br = client.get(f"/api/folders?scope=branch&branch_id={br_a2.id}", headers=ga_h).json()
    assert [f["id"] for f in only_br] == [b2_root["id"]]

    assert client.get(f"/api/folders?branch_id={br_a2.id}", headers=ba_h).status_code == 403

    roots = client.get("/api/folders?root_only=true", headers=ga_h).json()
    root_ids = {f["id"] for f in roots}
    assert top["id"] in root_ids and leaf["id"] not in root_ids

    children = client.get(f"/api/folders?parent_folder_id={top['id']}", headers=ga_h).json()
    assert {f["id"] for f in children} == {mid["id"], dup_child.json()["id"]}


def test_phase2a_condition_5_concurrent_create_and_delete_races(folder_env, db):
    """Covers carried-forward Phase 2A condition #5: concurrent duplicate create & delete vs child-create races."""
    ga_a = folder_env["ga_a"]
    co_a = folder_env["co_a"]
    br_a1 = folder_env["br_a1"]

    from app.context import AuthContext
    from app.services.folder_service import FolderService

    ctx = AuthContext(
        user_id=ga_a.id,
        user_email=ga_a.email,
        user_name=ga_a.name,
        role=UserRole.GLOBAL_ADMIN,
        company_id=co_a.id,
        company_name=co_a.name,
        company_code=co_a.code,
        company_status=co_a.status,
        branch_id=br_a1.id,
        branch_name=br_a1.name,
        branch_code=br_a1.code,
        permissions=set(ROLE_PERMISSIONS[ROLE_GLOBAL_ADMIN]),
        assignments=(),
    )

    def _create_same_name(_idx: int) -> tuple[str, int | None]:
        s = SessionLocal()
        try:
            f = FolderService.create_folder(
                s, ctx,
                name="Race Sibling Folder",
                description=None,
                parent_folder_id=None,
                branch_id=None,
                branch_id_provided=False,
            )
            s.commit()
            return ("created", f.id)
        except HTTPException as exc:
            s.rollback()
            return ("conflict" if exc.status_code == 409 else f"err_{exc.status_code}", None)
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1 = pool.submit(_create_same_name, 1)
        r2 = pool.submit(_create_same_name, 2)
        res = [r1.result(), r2.result()]

    statuses = sorted([r[0] for r in res])
    assert statuses == ["conflict", "created"]

    parent_id = [r[1] for r in res if r[0] == "created"][0]

    def _delete_parent() -> str:
        s = SessionLocal()
        try:
            FolderService.delete_folder(s, ctx, folder_id=parent_id)
            s.commit()
            return "deleted"
        except HTTPException as exc:
            s.rollback()
            return f"del_{exc.status_code}"
        finally:
            s.close()

    def _create_child() -> str:
        s = SessionLocal()
        try:
            FolderService.create_folder(
                s, ctx,
                name="Race Child",
                description=None,
                parent_folder_id=parent_id,
                branch_id=None,
                branch_id_provided=False,
            )
            s.commit()
            return "child_created"
        except HTTPException as exc:
            s.rollback()
            return f"child_{exc.status_code}"
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fd = pool.submit(_delete_parent)
        fc = pool.submit(_create_child)
        del_out = fd.result()
        child_out = fc.result()

    db.expire_all()
    p_row = db.query(Folder).filter(Folder.id == parent_id).first()
    active_children = db.query(Folder).filter(Folder.parent_folder_id == parent_id, Folder.deleted_at.is_(None)).count()
    assert not (p_row.deleted_at is not None and active_children > 0)
    assert (del_out == "deleted" and child_out == "child_404") or (child_out == "child_created" and del_out == "del_409")


def test_phase2a_condition_8_migration_downgrade_and_destructive_guards():
    """Covers carried-forward Phase 2A condition #8 (plus Phase 2B downgrade) on an isolated scratch DB."""
    scratch_db = f"dms_mig_audit_{uuid.uuid4().hex[:10]}"
    admin_url = engine.url.set(database="postgres")
    scratch_url = engine.url.set(database=scratch_db)
    raw_scratch_db_url = settings.DATABASE_URL.replace(f"/{engine.url.database}", f"/{scratch_db}", 1)
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    alembic_py = os.path.join(backend_dir, "venv", "bin", "python")

    def _run_alembic(*args: str, extra_env: dict | None = None, expect_ok: bool = True):
        env = os.environ.copy()
        env["DATABASE_URL"] = raw_scratch_db_url
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            [alembic_py, "-m", "alembic", *args],
            cwd=backend_dir,
            env=env,
            capture_output=True,
            text=True,
        )
        if expect_ok:
            assert proc.returncode == 0, f"Alembic {args} failed:\n{proc.stdout}\n{proc.stderr}"
        return proc

    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{scratch_db}"'))

        _run_alembic("upgrade", "head")

        s_eng = create_engine(scratch_url)
        from sqlalchemy.orm import sessionmaker
        ScratchSession = sessionmaker(bind=s_eng)
        with ScratchSession() as s_db:
            co = Company(name="MigCo", code="MIGCO")
            s_db.add(co)
            s_db.flush()
            br = Branch(company_id=co.id, name="Mig Branch", code="MIGB1")
            s_db.add(br)
            s_db.flush()
            usr = User(
                company_id=co.id,
                branch_id=br.id,
                name="Mig User",
                email=f"mig_{scratch_db}@example.com",
                password_hash="hash",
                role=UserRole.GLOBAL_ADMIN,
                status=AccountStatus.ACTIVE,
            )
            s_db.add(usr)
            s_db.flush()
            fld = Folder(company_id=co.id, name="KeepFolder", normalized_name="keepfolder", depth=1)
            s_db.add(fld)
            s_db.flush()
            d_src = Document(
                company_id=co.id,
                branch_id=br.id,
                uploaded_by=usr.id,
                original_filename="mig_src.pdf",
                storage_key=f"mig_src_{scratch_db}",
                mime_type="application/pdf",
                file_size=123,
                ocr_status=OcrStatus.COMPLETED,
            )
            s_db.add(d_src)
            s_db.flush()
            d_cp = Document(
                company_id=co.id,
                branch_id=br.id,
                uploaded_by=usr.id,
                copied_from_document_id=d_src.id,
                original_filename="mig_copy.pdf",
                storage_key=f"mig_copy_{scratch_db}",
                mime_type="application/pdf",
                file_size=123,
                ocr_status=OcrStatus.COMPLETED,
            )
            s_db.add(d_cp)
            s_db.commit()
        s_eng.dispose()

        # Phase 2B Stage 2 -> Stage 1 downgrade drops concurrent index cleanly
        _run_alembic("downgrade", "i0c1d2e3f4a5")
        # Phase 2B Stage 1 -> Phase 2A Stage 2 aborts when copied_from_document_id rows exist
        blocked_copy = _run_alembic("downgrade", "h9b0c1d2e3f4", expect_ok=False)
        assert blocked_copy.returncode != 0
        assert "ABORTING DOWNGRADE" in (blocked_copy.stdout + blocked_copy.stderr)

        _run_alembic(
            "downgrade", "h9b0c1d2e3f4",
            extra_env={"ALLOW_DESTRUCTIVE_COPY_DOWNGRADE": "1"},
        )

        # Phase 2A Stage 2 -> Stage 1 downgrade + destructive folder guard
        _run_alembic("downgrade", "g8a9b0c1d2e3")
        blocked = _run_alembic("downgrade", "f7a8b9c0d1e2", expect_ok=False)
        assert blocked.returncode != 0
        assert "ABORTING DOWNGRADE" in (blocked.stdout + blocked.stderr)

        _run_alembic(
            "downgrade", "f7a8b9c0d1e2",
            extra_env={"ALLOW_DESTRUCTIVE_FOLDER_DOWNGRADE": "1"},
        )
        _run_alembic("upgrade", "head")
    finally:
        with admin_engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{scratch_db}" WITH (FORCE)'))
        admin_engine.dispose()
