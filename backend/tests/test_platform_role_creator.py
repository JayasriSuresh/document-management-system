"""Tests for Master Admin Platform Role Creator (All Companies, Specific Company, All Branches, Specific Branch)."""

import uuid
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth import create_access_token, get_password_hash
from app.config import settings
from app.models import AccountStatus, Branch, Company, CompanyRole, CompanyStatus, MasterAdmin


def test_master_admin_role_creator_all_scopes(client: TestClient, db: Session):
    uid = uuid.uuid4().hex[:6]
    pwd = get_password_hash("TestPass@123")
    ma = MasterAdmin(
        email=f"ma_rc_{uid}@platform.test",
        password_hash=pwd,
        name="Role Creator MA",
        status=AccountStatus.ACTIVE,
        token_version=1,
    )
    c1 = Company(name=f"RC One {uid}", code=f"RC1_{uid}", status=CompanyStatus.ACTIVE)
    c2 = Company(name=f"RC Two {uid}", code=f"RC2_{uid}", status=CompanyStatus.ACTIVE)
    db.add_all([ma, c1, c2])
    db.flush()
    b1 = Branch(company_id=c1.id, name=f"B1 {uid}", code=f"B1_{uid}", status="active")
    b2 = Branch(company_id=c1.id, name=f"B2 {uid}", code=f"B2_{uid}", status="active")
    db.add_all([b1, b2])
    db.commit()

    tok = create_access_token(
        data={"sub": ma.email, "master_admin_id": ma.id, "identity_type": "master_admin", "role": "MASTER_ADMIN", "token_version": 1},
        audience=settings.JWT_AUDIENCE_PLATFORM,
    )
    hdrs = {"Authorization": f"Bearer {tok}"}

    # 1. Specific Company (company-wide)
    r1 = client.post(
        "/api/admin/rbac/roles",
        headers=hdrs,
        json={
            "code": f"CO_AUDITOR_{uid}",
            "name": "Company Auditor",
            "scope_type": "company",
            "apply_to_all_companies": False,
            "company_id": c1.id,
            "permissions": ["document.view_company", "audit.view_company"],
        },
    )
    assert r1.status_code == 201, r1.text
    assert r1.json()["created_companies"] == [c1.id]

    # 2. Specific Branch (branch-owned)
    r2 = client.post(
        "/api/admin/rbac/roles",
        headers=hdrs,
        json={
            "code": f"BR_SPEC_{uid}",
            "name": "Branch 1 Reviewer",
            "scope_type": "branch",
            "apply_to_all_companies": False,
            "company_id": c1.id,
            "branch_id": b1.id,
            "requires_single_branch": True,
            "permissions": ["document.view_branch", "document.upload"],
        },
    )
    assert r2.status_code == 201, r2.text

    # 3. All Branches across all active companies
    r3 = client.post(
        "/api/admin/rbac/roles",
        headers=hdrs,
        json={
            "code": f"ALL_BR_{uid}",
            "name": "Global Branch Viewer",
            "scope_type": "branch",
            "apply_to_all_companies": True,
            "permissions": ["document.view_branch"],
        },
    )
    assert r3.status_code == 201, r3.text
    assert c1.id in r3.json()["created_companies"]
    assert c2.id in r3.json()["created_companies"]

    # 4. Company-only permission rejected for branch role
    r_bad = client.post(
        "/api/admin/rbac/roles",
        headers=hdrs,
        json={
            "code": f"BAD_BR_{uid}",
            "name": "Bad Branch Role",
            "scope_type": "branch",
            "apply_to_all_companies": False,
            "company_id": c1.id,
            "permissions": ["document.view_company"],
        },
    )
    assert r_bad.status_code == 400

    # 5. List roles for c1 includes created roles + branches
    r_list = client.get(f"/api/admin/rbac/companies/{c1.id}/roles", headers=hdrs)
    assert r_list.status_code == 200
    role_codes = {r["code"] for r in r_list.json()["roles"]}
    assert f"CO_AUDITOR_{uid}".upper() in role_codes
    assert f"BR_SPEC_{uid}".upper() in role_codes
    assert f"ALL_BR_{uid}".upper() in role_codes
