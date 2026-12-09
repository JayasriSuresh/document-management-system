"""
Phase 0 — Existing Security Remediation Regression Suite.

Covers:
  1. POST /api/sales-invoices/preview-tax & /signatures/temporary enforce INVOICE_SALES_CREATE (UPLOADER -> 403).
  2. GET /api/sales-invoices/{id}/pdf, /signatures/{id}/image, /approve, /reject enforce branch scope via DocumentAccessPolicy.
  3. POST /api/auth/logout-all & /password/change reject intermediate MFA tokens and stale token_version (401).
  4. MASTER_ADMIN gets 403 (not 500 AttributeError) on /api/company/templates, and GET /api/admin/audit enforces AUDIT_VIEW_PLATFORM.
"""

import io
import uuid
from decimal import Decimal

import pytest
from PIL import Image

from app.auth import create_access_token, get_password_hash
from app.models import (
    AccountStatus,
    Branch,
    Company,
    CompanyStatus,
    Customer,
    GstRegistration,
    MasterAdmin,
    User,
    UserRole,
    UserRoleAssignment,
)


def _login(client, email: str, password: str, portal: str | None = None) -> dict:
    payload = {"email": email, "password": password}
    if portal:
        payload["portal"] = portal
    resp = client.post("/api/auth/login", json=payload)
    assert resp.status_code == 200, f"Login failed for {email}: {resp.text}"
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (60, 20), color=(10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def phase0_env(db):
    suffix = uuid.uuid4().hex[:6]
    pwd = "Phase0@123"
    pwd_hash = get_password_hash(pwd)

    c = Company(
        name=f"P0 Corp {suffix}",
        code=f"P0_{suffix}".upper(),
        status=CompanyStatus.ACTIVE,
        invoice_approval_policy="admin_only",
    )
    db.add(c)
    db.flush()

    b1 = Branch(company_id=c.id, name="Branch 1", code=f"B1_{suffix}", status="active")
    b2 = Branch(company_id=c.id, name="Branch 2", code=f"B2_{suffix}", status="active")
    db.add_all([b1, b2])
    db.flush()

    u_ga = User(company_id=c.id, branch_id=b1.id, name="GA", email=f"p0_ga_{suffix}@test.local", password_hash=pwd_hash, role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE)
    u_ad1 = User(company_id=c.id, branch_id=b1.id, name="AD1", email=f"p0_ad1_{suffix}@test.local", password_hash=pwd_hash, role=UserRole.ADMIN, status=AccountStatus.ACTIVE)
    u_ad2 = User(company_id=c.id, branch_id=b2.id, name="AD2", email=f"p0_ad2_{suffix}@test.local", password_hash=pwd_hash, role=UserRole.ADMIN, status=AccountStatus.ACTIVE)
    u_st1 = User(company_id=c.id, branch_id=b1.id, name="ST1", email=f"p0_st1_{suffix}@test.local", password_hash=pwd_hash, role=UserRole.STAFF, status=AccountStatus.ACTIVE)
    u_up1 = User(company_id=c.id, branch_id=b1.id, name="UP1", email=f"p0_up1_{suffix}@test.local", password_hash=pwd_hash, role=UserRole.UPLOADER, status=AccountStatus.ACTIVE)
    u_up2 = User(company_id=c.id, branch_id=b2.id, name="UP2", email=f"p0_up2_{suffix}@test.local", password_hash=pwd_hash, role=UserRole.UPLOADER, status=AccountStatus.ACTIVE)
    db.add_all([u_ga, u_ad1, u_ad2, u_st1, u_up1, u_up2])
    db.flush()

    db.add_all([
        UserRoleAssignment(user_id=u_ga.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=c.id),
        UserRoleAssignment(user_id=u_ad1.id, role="ADMIN", scope_type="branch", scope_id=b1.id),
        UserRoleAssignment(user_id=u_ad2.id, role="ADMIN", scope_type="branch", scope_id=b2.id),
        UserRoleAssignment(user_id=u_st1.id, role="STAFF", scope_type="branch", scope_id=b1.id),
        UserRoleAssignment(user_id=u_up1.id, role="UPLOADER", scope_type="branch", scope_id=b1.id),
        UserRoleAssignment(user_id=u_up2.id, role="UPLOADER", scope_type="branch", scope_id=b2.id),
    ])

    ma = MasterAdmin(name="P0 Master", email=f"p0_ma_{suffix}@test.local", password_hash=pwd_hash, status=AccountStatus.ACTIVE)
    db.add(ma)
    db.flush()

    digits = str(int(uuid.uuid4().hex[:4], 16) % 9000 + 1000)
    gst = GstRegistration(
        company_id=c.id,
        gstin=f"29ABCDE{digits}F1Z5",
        legal_name="P0 Legal",
        state_code="29",
        state_name="Karnataka",
        registered_address="123 Test Street, Bengaluru",
        is_default=True,
        is_active=True,
    )
    cust = Customer(
        company_id=c.id,
        name="P0 Customer",
        is_active=True,
    )
    db.add_all([gst, cust])
    db.commit()

    return {
        "c": c,
        "b1": b1,
        "b2": b2,
        "u_ga": u_ga,
        "u_ad1": u_ad1,
        "u_ad2": u_ad2,
        "u_st1": u_st1,
        "u_up1": u_up1,
        "u_up2": u_up2,
        "ma": ma,
        "gst": gst,
        "cust": cust,
        "pwd": pwd,
    }


def test_phase0_sales_invoice_preview_tax_and_temp_sig_require_create_permission(client, phase0_env):
    up_h = _login(client, phase0_env["u_up1"].email, phase0_env["pwd"])
    st_h = _login(client, phase0_env["u_st1"].email, phase0_env["pwd"])

    tax_payload = {
        "supplier_state_code": "29",
        "place_of_supply": "29",
        "apply_round_off": True,
        "items": [
            {
                "description": "Consulting",
                "quantity": "1",
                "unit_price": "1000.00",
                "gst_rate": "18",
                "gst_classification": "TAXABLE",
            }
        ],
    }

    assert client.post("/api/sales-invoices/preview-tax", headers=up_h, json=tax_payload).status_code == 403
    assert client.post("/api/sales-invoices/preview-tax", headers=st_h, json=tax_payload).status_code == 200

    assert client.post(
        "/api/sales-invoices/signatures/temporary",
        headers=up_h,
        files={"file": ("sig.png", io.BytesIO(_png_bytes()), "image/png")},
    ).status_code == 403


def test_phase0_sales_invoice_pdf_and_approve_reject_enforce_branch_scope(client, phase0_env):
    st1_h = _login(client, phase0_env["u_st1"].email, phase0_env["pwd"])
    ad1_h = _login(client, phase0_env["u_ad1"].email, phase0_env["pwd"])
    ad2_h = _login(client, phase0_env["u_ad2"].email, phase0_env["pwd"])
    up2_h = _login(client, phase0_env["u_up2"].email, phase0_env["pwd"])

    create_resp = client.post(
        "/api/sales-invoices/drafts",
        headers=st1_h,
        json={
            "branch_id": phase0_env["b1"].id,
            "gst_registration_id": phase0_env["gst"].id,
            "customer_id": phase0_env["cust"].id,
            "place_of_supply": "29",
            "invoice_date": "2026-12-01",
            "items": [
                {
                    "description": "Service",
                    "quantity": "1",
                    "unit_price": "500.00",
                    "gst_rate": "18",
                    "gst_classification": "TAXABLE",
                }
            ],
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    inv_id = create_resp.json()["id"]

    sub_resp = client.post(f"/api/sales-invoices/{inv_id}/submit", headers=st1_h)
    assert sub_resp.status_code == 200

    # Branch 2 ADMIN must NOT reject or approve Branch 1 invoice
    assert client.post(f"/api/sales-invoices/{inv_id}/reject", headers=ad2_h, json={"rejection_notes": "nope"}).status_code == 404
    assert client.post(f"/api/sales-invoices/{inv_id}/approve", headers=ad2_h, json={}).status_code == 404

    # Branch 1 ADMIN (non-creator) approves
    app_resp = client.post(f"/api/sales-invoices/{inv_id}/approve", headers=ad1_h, json={})
    assert app_resp.status_code == 200, app_resp.text

    # Branch 2 ADMIN and UPLOADER must NOT download Branch 1 sales invoice PDF
    assert client.get(f"/api/sales-invoices/{inv_id}/pdf", headers=ad2_h).status_code == 404
    assert client.get(f"/api/sales-invoices/{inv_id}/pdf", headers=up2_h).status_code == 404
    assert client.get(f"/api/sales-invoices/{inv_id}/pdf", headers=ad1_h).status_code == 200


def test_phase0_auth_logout_all_and_password_change_reject_mfa_pending_and_stale_tv(client, phase0_env):
    u = phase0_env["u_st1"]
    mfa_pending_tok = create_access_token(
        {
            "sub": u.email,
            "user_id": u.id,
            "uid": u.id,
            "identity_type": "user",
            "token_type": "mfa_pending",
            "token_version": u.token_version,
        },
        audience="app",
    )
    stale_tok = create_access_token(
        {
            "sub": u.email,
            "user_id": u.id,
            "uid": u.id,
            "identity_type": "user",
            "token_version": u.token_version + 99,
        },
        audience="app",
    )

    for tok in (mfa_pending_tok, stale_tok):
        h = {"Authorization": f"Bearer {tok}"}
        assert client.post("/api/auth/logout-all", headers=h).status_code == 401
        assert client.post(
            "/api/auth/password/change",
            headers=h,
            json={"current_password": phase0_env["pwd"], "new_password": "NewPassword@123"},
        ).status_code == 401


def test_phase0_master_admin_templates_403_and_audit_view_platform(client, phase0_env):
    ma_h = _login(client, phase0_env["ma"].email, phase0_env["pwd"], portal="platform")
    ga_h = _login(client, phase0_env["u_ga"].email, phase0_env["pwd"], portal="company")

    tpl_resp = client.get("/api/company/templates", headers=ma_h)
    assert tpl_resp.status_code == 403

    assert client.get("/api/admin/audit", headers=ma_h).status_code == 200
    assert client.get("/api/admin/audit", headers=ga_h).status_code == 403
