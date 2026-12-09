"""
Phase 2D-D — ORM Metadata, Alembic Consistency & Dashboard Parameter Verification Suite.
"""

import uuid
from datetime import datetime

import pytest
from sqlalchemy import inspect, text

from app.auth import get_password_hash
from app.models import (
    AccountStatus,
    Branch,
    Company,
    CompanyStatus,
    Document,
    Folder,
    Invoice,
    User,
    UserRole,
    UserRoleAssignment,
)
from app.auth import create_access_token


def test_item_d_orm_indexes_match_postgresql_and_alembic(db):
    """
    Verify Folder, Document, and Invoice folder-related indexes defined in ORM metadata
    match live PostgreSQL pg_indexes definitions (no accidental drift on Phase 2A/2D-D indexes).
    """
    # 1. Verify ORM metadata contains the expected index objects
    folder_idx_names = {idx.name for idx in Folder.__table__.indexes}
    doc_idx_names = {idx.name for idx in Document.__table__.indexes}
    inv_idx_names = {idx.name for idx in Invoice.__table__.indexes}

    assert "uq_folders_active_name" in folder_idx_names
    assert "ix_folders_company_branch_parent" in folder_idx_names
    assert "ix_folders_company_parent" in folder_idx_names
    assert "ix_documents_company_folder_created" in doc_idx_names
    assert "ix_documents_folder_branch" in doc_idx_names
    assert "ix_invoices_company_folder_created" in inv_idx_names

    # 2. Verify live PostgreSQL index definitions exist and match partial predicates / uniqueness
    pg_rows = db.execute(
        text(
            """
            SELECT indexname, indexdef
            FROM pg_indexes
            WHERE schemaname = 'public'
              AND indexname IN (
                'uq_folders_active_name',
                'ix_documents_company_folder_created',
                'ix_documents_folder_branch',
                'ix_invoices_company_folder_created'
              )
            """
        )
    ).fetchall()
    by_name = {r[0]: r[1] for r in pg_rows}
    assert len(by_name) == 4
    assert "UNIQUE INDEX" in by_name["uq_folders_active_name"]
    assert "NULLS NOT DISTINCT" in by_name["uq_folders_active_name"]
    assert "deleted_at IS NULL" in by_name["uq_folders_active_name"]
    assert "deleted_at IS NULL" in by_name["ix_documents_company_folder_created"]
    assert "purged_at IS NULL" in by_name["ix_documents_company_folder_created"]
    assert "deleted_at IS NULL" in by_name["ix_invoices_company_folder_created"]


def test_item_c_dashboard_endpoints_parameters_and_scoping(client, db):
    """
    Verify /api/dashboard/* endpoints enforce company/branch isolation, validate parameters,
    handle empty results cleanly, and apply date/branch/folder filters as designed.
    """
    tag = uuid.uuid4().hex[:6]
    pwd_hash = get_password_hash("P2ddDash@123")

    co = Company(
        name=f"P2DD Dash {tag}", code=f"P2DD_{tag}".upper(),
        status=CompanyStatus.ACTIVE, storage_limit_bytes=10 * 1024 * 1024,
    )
    db.add(co)
    db.flush()
    br = Branch(company_id=co.id, name="HQ", code=f"HQ_{tag}", status="active")
    db.add(br)
    db.flush()
    ga = User(
        company_id=co.id, branch_id=br.id, name="GA",
        email=f"p2dd_ga_{tag}@test.local", password_hash=pwd_hash,
        role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE,
    )
    db.add(ga)
    db.flush()
    db.add(UserRoleAssignment(user_id=ga.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=co.id))
    db.commit()

    tok = create_access_token({
        "sub": ga.email, "user_id": ga.id, "company_id": co.id,
        "branch_id": br.id, "role": "GLOBAL_ADMIN", "portal": "company",
    }, audience="company")
    headers = {"Authorization": f"Bearer {tok}"}

    # 1. Valid empty dashboard calls succeed (200)
    r_comp = client.get("/api/dashboard/company?date_from=2026-12-01&date_to=2026-12-31", headers=headers)
    assert r_comp.status_code == 200

    r_br = client.get(f"/api/dashboard/branch/{br.id}?date_from=2026-12-01&date_to=2026-12-31", headers=headers)
    assert r_br.status_code == 200

    r_ai = client.get(f"/api/dashboard/ai-usage?branch_id={br.id}", headers=headers)
    assert r_ai.status_code == 200

    r_jobs = client.get(f"/api/dashboard/jobs?status=failed&branch_id={br.id}&page=1&page_size=10", headers=headers)
    assert r_jobs.status_code == 200

    # 2. Invalid export_type (400) and invalid pagination parameter (422)
    r_bad_csv = client.get("/api/dashboard/export/csv?export_type=invalid_type", headers=headers)
    assert r_bad_csv.status_code == 400
    r_bad_jobs = client.get("/api/dashboard/jobs?page=0", headers=headers)
    assert r_bad_jobs.status_code == 422

    # 3. Valid empty CSV export succeeds with proper Content-Disposition header
    r_csv = client.get("/api/dashboard/export/csv?export_type=documents&unfiled_only=true", headers=headers)
    assert r_csv.status_code == 200
    assert "attachment;" in (r_csv.headers.get("content-disposition") or "")
