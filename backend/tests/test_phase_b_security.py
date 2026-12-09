"""
Phase B Security Remediation Test Suite.

Covers:
  1. Company logo security (SVG rejection, magic bytes + Pillow re-encoding,
     arbitrary logo_url rejection, safe legacy SVG attachment serving).
  2. Global HTTP security headers and CSP compatibility across 200, 4xx, 500,
     static SPA responses, and production HTTPS-only HSTS.
  3. Sanitized API error responses and OCR failure persistence without exposing
     raw exception details, provider responses, secrets, or filesystem paths.
"""

import io
import logging
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image
from fastapi.routing import APIRoute
from sqlalchemy.orm import Session
from starlette.testclient import TestClient

from app.ai.base import AIProviderError
from app.auth import create_access_token, get_password_hash
from app.config import settings
from app.main import app
from app.models import (
    AccountStatus,
    Branch,
    Company,
    CompanyStatus,
    Document,
    OcrStatus,
    ProcessingJob,
    User,
    UserRole,
    UserRoleAssignment,
    UserSession,
)
from app.routers.documents import run_ocr
from app.storage import get_storage_adapter
from app.worker import DocumentWorker


def _make_raster_bytes(fmt: str, size=(24, 16), color=(20, 120, 200)) -> bytes:
    buf = io.BytesIO()
    mode = "RGBA" if fmt in ("PNG", "WEBP") else "RGB"
    img = Image.new(mode, size, color)
    img.save(buf, format=fmt)
    return buf.getvalue()


@pytest.fixture
def phase_b_company_setup(db: Session):
    uid = uuid.uuid4().hex[:8]
    company = Company(
        name=f"PhaseB Corp {uid}",
        code=f"PHB_{uid}",
        status=CompanyStatus.ACTIVE,
        max_branches=3,
        max_users=5,
        storage_limit_bytes=50 * 1024 * 1024,
        monthly_ai_budget_cents=5000,
    )
    db.add(company)
    db.flush()

    branch = Branch(company_id=company.id, name="Main", code=f"MAIN_{uid}", status="active")
    db.add(branch)
    db.flush()

    admin = User(
        company_id=company.id,
        branch_id=branch.id,
        name="Phase B Admin",
        email=f"phaseb_admin_{uid}@example.com",
        password_hash=get_password_hash("TestPass@123"),
        role=UserRole.GLOBAL_ADMIN,
        status=AccountStatus.ACTIVE,
        token_version=1,
    )
    db.add(admin)
    db.flush()
    db.add(UserRoleAssignment(user_id=admin.id, role="GLOBAL_ADMIN", scope_type="company", scope_id=company.id))
    db.commit()

    token = create_access_token(
        {
            "sub": admin.email,
            "uid": admin.id,
            "user_id": admin.id,
            "company_id": company.id,
            "branch_id": branch.id,
            "role": UserRole.GLOBAL_ADMIN.value,
            "identity_type": "user",
            "token_version": admin.token_version,
        },
        audience=settings.JWT_AUDIENCE_COMPANY,
    )
    headers = {"Authorization": f"Bearer {token}"}

    yield {"company": company, "branch": branch, "admin": admin, "headers": headers}

    # Cleanup
    try:
        storage = get_storage_adapter()
        for ext in (".png", ".jpg", ".jpeg", ".webp", ".svg"):
            k = f"company_logos/{company.id}_logo{ext}"
            if storage.exists(k):
                storage.delete(k)
        db.query(ProcessingJob).filter(ProcessingJob.company_id == company.id).delete(synchronize_session=False)
        db.query(Document).filter(Document.company_id == company.id).delete(synchronize_session=False)
        db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == admin.id).delete(synchronize_session=False)
        db.query(UserSession).filter(UserSession.user_id == admin.id).delete(synchronize_session=False)
        db.query(User).filter(User.id == admin.id).delete(synchronize_session=False)
        db.query(Branch).filter(Branch.id == branch.id).delete(synchronize_session=False)
        db.query(Company).filter(Company.id == company.id).delete(synchronize_session=False)
        db.commit()
    except Exception:
        db.rollback()


# ── 1. Company Logo Upload & Retrieval Security ───────────────────────────────

def test_logo_rejects_svg_and_spoofed_svg(client: TestClient, phase_b_company_setup):
    headers = phase_b_company_setup["headers"]
    svg_payload = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'

    r1 = client.post(
        "/api/company/logo",
        files={"file": ("logo.svg", io.BytesIO(svg_payload), "image/svg+xml")},
        headers=headers,
    )
    assert r1.status_code == 400
    assert "SVG" in r1.json()["detail"]

    # Disguised as image/png Content-Type and .png filename
    r2 = client.post(
        "/api/company/logo",
        files={"file": ("logo.png", io.BytesIO(svg_payload), "image/png")},
        headers=headers,
    )
    assert r2.status_code == 400


def test_logo_rejects_invalid_and_polyglot_payloads(client: TestClient, phase_b_company_setup):
    headers = phase_b_company_setup["headers"]

    # Non-image payload claiming image/png
    r1 = client.post(
        "/api/company/logo",
        files={"file": ("fake.png", io.BytesIO(b"<html><script>alert(1)</script></html>"), "image/png")},
        headers=headers,
    )
    assert r1.status_code == 400

    # PNG magic header followed by corrupted body / embedded script
    polyglot = b"\x89PNG\r\n\x1a\n<script>alert(document.cookie)</script>"
    r2 = client.post(
        "/api/company/logo",
        files={"file": ("poly.png", io.BytesIO(polyglot), "image/png")},
        headers=headers,
    )
    assert r2.status_code == 400


@pytest.mark.parametrize(
    "pil_fmt,expected_mime",
    [
        ("PNG", "image/png"),
        ("JPEG", "image/jpeg"),
        ("WEBP", "image/webp"),
    ],
)
def test_logo_valid_raster_formats_ignore_spoofed_headers_and_reencode(
    client: TestClient, phase_b_company_setup, pil_fmt, expected_mime
):
    headers = phase_b_company_setup["headers"]
    company_id = phase_b_company_setup["company"].id

    raw_bytes = _make_raster_bytes(pil_fmt, size=(20, 14))
    # Append harmless trailing bytes after image EOF (polyglot/metadata stripping check for JPEG/PNG)
    stuffed_bytes = raw_bytes + b"<!-- trailing-marker-should-be-stripped -->"

    resp = client.post(
        "/api/company/logo",
        files={"file": ("evil_name.html", io.BytesIO(stuffed_bytes), "application/octet-stream")},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert f"/api/company/{company_id}/logo" in resp.json()["logo_url"]

    dl = client.get(f"/api/company/{company_id}/logo")
    assert dl.status_code == 200
    assert dl.headers["content-type"] == expected_mime
    assert dl.headers.get("x-content-type-options") == "nosniff"
    assert "default-src 'none'" in dl.headers.get("content-security-policy", "")
    assert b"trailing-marker-should-be-stripped" not in dl.content

    decoded = Image.open(io.BytesIO(dl.content))
    assert decoded.format == pil_fmt
    assert decoded.size == (20, 14)


def test_profile_logo_url_validation_blocks_unsafe_urls(client: TestClient, phase_b_company_setup):
    headers = phase_b_company_setup["headers"]
    company_id = phase_b_company_setup["company"].id

    for bad_url in [
        "https://attacker.example/evil.svg",
        "http://evil.com/logo.png",
        "//evil.com/logo.png",
        "javascript:alert(1)",
        "data:image/svg+xml,<svg onload=alert(1)>",
        f"/api/company/{company_id + 999}/logo",
        "/api/company/1/logo?v=1&extra=javascript:alert(1)",
    ]:
        r = client.put("/api/company/profile", json={"logo_url": bad_url}, headers=headers)
        assert r.status_code == 400, f"Expected 400 for unsafe logo_url={bad_url}, got {r.status_code}"

    # Valid managed URL and empty clear must still succeed
    r_ok = client.put(
        "/api/company/profile",
        json={"logo_url": f"/api/company/{company_id}/logo?v=12345"},
        headers=headers,
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["logo_url"] == f"/api/company/{company_id}/logo?v=12345"

    r_clear = client.put("/api/company/profile", json={"logo_url": ""}, headers=headers)
    assert r_clear.status_code == 200
    assert r_clear.json()["logo_url"] is None


def test_legacy_svg_logo_served_non_executable_attachment_without_deleting(
    client: TestClient, phase_b_company_setup
):
    company_id = phase_b_company_setup["company"].id
    storage = get_storage_adapter()
    svg_key = f"company_logos/{company_id}_logo.svg"
    legacy_svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    storage.save(svg_key, legacy_svg)

    res = client.get(f"/api/company/{company_id}/logo")
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/octet-stream"
    assert "attachment" in res.headers.get("content-disposition", "").lower()
    assert res.headers.get("x-content-type-options") == "nosniff"
    csp = res.headers.get("content-security-policy", "")
    assert "default-src 'none'" in csp and "sandbox" in csp
    # File must NOT have been deleted automatically
    assert storage.exists(svg_key)


# ── 2. Global Security Headers & CSP Compatibility ───────────────────────────

def _assert_baseline_security_headers(headers_map):
    assert headers_map.get("x-content-type-options") == "nosniff"
    assert headers_map.get("x-frame-options") == "SAMEORIGIN"
    assert headers_map.get("referrer-policy") == "strict-origin-when-cross-origin"
    assert headers_map.get("permissions-policy") == "camera=(), microphone=(), geolocation=()"
    csp = headers_map.get("content-security-policy", "")
    assert "default-src 'self'" in csp
    assert "script-src 'self'" in csp
    assert "'unsafe-eval'" not in csp
    assert "style-src 'self' 'unsafe-inline'" in csp
    assert "img-src 'self' data: blob:" in csp
    assert "frame-src 'self' blob:" in csp
    assert "object-src 'none'" in csp
    assert "frame-ancestors 'self'" in csp


def test_security_headers_on_200_4xx_500_and_static(client: TestClient):
    # 200 OK API
    r200 = client.get("/health")
    assert r200.status_code == 200
    _assert_baseline_security_headers(r200.headers)
    assert "strict-transport-security" not in r200.headers

    # 401 Unauthorized
    r401 = client.get("/api/metrics")
    assert r401.status_code == 401
    _assert_baseline_security_headers(r401.headers)

    # 404 Not Found
    r404 = client.get("/api/nonexistent-phase-b-route")
    assert r404.status_code == 404
    _assert_baseline_security_headers(r404.headers)
    assert r404.json()["error"]["request_id"] != "-"

    # 405 Method Not Allowed
    r405 = client.post("/health")
    assert r405.status_code == 405
    _assert_baseline_security_headers(r405.headers)

    # Unhandled 500 Internal Server Error
    route_path = f"/api/_test_boom_{uuid.uuid4().hex[:6]}"

    def _boom():
        raise RuntimeError("secret-db-password=/var/lib/secret")

    boom_route = APIRoute(route_path, endpoint=_boom, methods=["GET"], include_in_schema=False)
    app.router.routes.insert(0, boom_route)

    try:
        boom_client = TestClient(app, raise_server_exceptions=False)
        r500 = boom_client.get(route_path)
        assert r500.status_code == 500
        _assert_baseline_security_headers(r500.headers)
        assert r500.headers.get("x-request-id")
        body = r500.json()
        assert body["error"]["detail"] == "Internal server error"
        assert "secret-db-password" not in r500.text
    finally:
        app.router.routes = [r for r in app.router.routes if getattr(r, "path", None) != route_path]

    # Static SPA response (if built frontend/dist exists)
    dist_index = Path(__file__).resolve().parents[2] / "frontend" / "dist" / "index.html"
    if dist_index.exists():
        r_spa = client.get("/")
        assert r_spa.status_code == 200
        _assert_baseline_security_headers(r_spa.headers)


def test_hsts_only_in_production_https(client: TestClient, monkeypatch):
    # Non-production must never emit HSTS even over HTTPS
    https_client = TestClient(app, base_url="https://testserver")
    r_dev_https = https_client.get("/health")
    assert r_dev_https.status_code == 200
    assert "strict-transport-security" not in r_dev_https.headers

    monkeypatch.setattr(settings, "APP_ENV", "production")

    # Plain HTTP in production must NOT receive HSTS
    r_http = client.get("/health")
    assert r_http.status_code == 200
    assert "strict-transport-security" not in r_http.headers

    # Spoofed X-Forwarded-Proto from untrusted client over plain HTTP must NOT emit HSTS
    untrusted_client = TestClient(app, client=("198.51.100.10", 12345))
    r_spoof = untrusted_client.get("/health", headers={"X-Forwarded-Proto": "https"})
    assert r_spoof.status_code == 200
    assert "strict-transport-security" not in r_spoof.headers

    # Trusted reverse proxy X-Forwarded-Proto: https in production emits strict HSTS without includeSubDomains/preload
    proxy_client = TestClient(app, client=("127.0.0.1", 12345))
    r_proxy_https = proxy_client.get("/health", headers={"X-Forwarded-Proto": "https"})
    assert r_proxy_https.status_code == 200
    hsts_proxy = r_proxy_https.headers.get("strict-transport-security")
    assert hsts_proxy == "max-age=31536000"
    assert "includeSubDomains" not in hsts_proxy
    assert "preload" not in hsts_proxy

    # Direct HTTPS scheme in production emits HSTS without includeSubDomains/preload
    r_prod_https = https_client.get("/health")
    assert r_prod_https.status_code == 200
    assert r_prod_https.headers.get("strict-transport-security") == "max-age=31536000"


# ── 3. Error Sanitization & Safe OCR Failure Persistence ──────────────────────

def test_ocr_failure_does_not_persist_internal_exception_in_ocr_text(
    db: Session, phase_b_company_setup, caplog
):
    company = phase_b_company_setup["company"]
    branch = phase_b_company_setup["branch"]
    admin = phase_b_company_setup["admin"]
    storage = get_storage_adapter()

    key = f"phaseb_test_{uuid.uuid4().hex[:8]}.png"
    storage.save(key, _make_raster_bytes("PNG"))
    doc = Document(
        company_id=company.id,
        branch_id=branch.id,
        uploaded_by=admin.id,
        original_filename="ocr_fail.png",
        storage_key=key,
        mime_type="image/png",
        file_size=128,
        ocr_status=OcrStatus.PROCESSING,
    )
    db.add(doc)
    db.commit()

    leaked_secret = "AIzaSyFakeProviderKey99999_INTERNAL_PATH_/home/ubuntu/secret.json"
    file_path = storage.resolve_canonical_path(key)

    try:
        with caplog.at_level(logging.ERROR):
            with patch(
                "app.ai.service.AIExecutionService.extract_document",
                side_effect=RuntimeError(f"SDK crash at {leaked_secret}"),
            ):
                run_ocr(doc.id, str(file_path), "image/png")

        db.expire_all()
        reloaded = db.query(Document).filter(Document.id == doc.id).first()
        assert reloaded.ocr_status == OcrStatus.FAILED
        assert reloaded.ocr_text is not None
        assert leaked_secret not in reloaded.ocr_text
        assert "/home/ubuntu" not in reloaded.ocr_text
        assert "SDK crash" not in reloaded.ocr_text

        # Worker AIProviderError path must also never persist provider SDK response body in doc.ocr_text
        job = ProcessingJob(
            document_id=doc.id,
            company_id=company.id,
            branch_id=branch.id,
            job_type="ocr_extraction",
            status="running",
            attempts=3,
            max_attempts=3,
        )
        db.add(job)
        db.commit()

        worker = DocumentWorker(worker_id="test-phaseb-worker")
        provider_err = AIProviderError(
            "AI_PROVIDER_UNAVAILABLE",
            f"OpenAI API error (500): internal-gateway-url=https://10.0.0.5/v1 secret={leaked_secret}",
            is_retryable=False,
        )
        with patch("app.ai.service.AIExecutionService.extract_document", side_effect=provider_err):
            ok = worker.process_one_job(db, job)
        assert ok is False

        db.expire_all()
        reloaded2 = db.query(Document).filter(Document.id == doc.id).first()
        assert leaked_secret not in (reloaded2.ocr_text or "")
        assert "10.0.0.5" not in (reloaded2.ocr_text or "")
    finally:
        if storage.exists(key):
            storage.delete(key)


def test_api_error_responses_mask_internal_exceptions(
    client: TestClient, db: Session, phase_b_company_setup, caplog
):
    company = phase_b_company_setup["company"]
    branch = phase_b_company_setup["branch"]
    admin = phase_b_company_setup["admin"]
    headers = phase_b_company_setup["headers"]

    doc = Document(
        company_id=company.id,
        branch_id=branch.id,
        uploaded_by=admin.id,
        original_filename="inv_test.png",
        storage_key=f"missing_{uuid.uuid4().hex[:6]}.png",
        mime_type="image/png",
        file_size=128,
        ocr_status=OcrStatus.COMPLETED,
        ocr_text="Tax Invoice Sample",
        structured_data=None,
    )
    db.add(doc)
    db.commit()

    internal_detail = "psql://secret:pass@db.internal/prod /etc/shadow traceback_marker"
    rid = f"phaseb-rid-{uuid.uuid4().hex[:6]}"

    with caplog.at_level(logging.ERROR):
        with patch(
            "app.ai.service.AIExecutionService.generate_document",
            side_effect=RuntimeError(internal_detail),
        ):
            r_ai = client.get(f"/api/documents/{doc.id}/invoice.pdf", headers={**headers, "X-Request-ID": rid})
    assert r_ai.status_code == 502
    assert internal_detail not in r_ai.text
    assert rid in r_ai.json()["detail"]

    doc.structured_data = '{"totals": {}, "items": []}'
    db.commit()

    with caplog.at_level(logging.ERROR):
        with patch(
            "app.services.supplier_copy_service.regenerate_supplier_copy",
            side_effect=RuntimeError(internal_detail),
        ):
            r_pdf = client.get(f"/api/documents/{doc.id}/invoice.pdf", headers={**headers, "X-Request-ID": rid})
    assert r_pdf.status_code == 500
    assert internal_detail not in r_pdf.text
    assert rid in r_pdf.json()["detail"]
    assert any(rid in rec.getMessage() for rec in caplog.records)

    # MFA invalid token endpoints must not leak PyJWT or unexpected exception strings
    r_mfa1 = client.post("/api/auth/mfa/enroll/start", headers={"Authorization": "Bearer not-a-jwt"})
    assert r_mfa1.status_code == 401
    assert "not enough segments" not in r_mfa1.text.lower()

    with patch("app.routers.mfa.decode_token", side_effect=RuntimeError("jwt-secret-leak")):
        r_mfa_err = client.post("/api/auth/mfa/enroll/start", headers={"Authorization": "Bearer abc.def.ghi"})
        assert r_mfa_err.status_code == 401
        assert r_mfa_err.json()["detail"] == "Invalid or expired token."

        r_mfa2 = client.post("/api/auth/mfa/verify", json={"mfa_pending_token": "abc.def.ghi", "code": "123456"})
        assert r_mfa2.status_code == 401
        assert r_mfa2.json()["detail"] == "Invalid or expired MFA token."


def test_issuance_error_details_sanitized_and_request_id_logged(
    client: TestClient, db: Session, phase_b_company_setup, caplog
):
    import random
    import string
    from app.models import Customer, CustomerAddress, GstRegistration, Invoice, InvoiceItem, OutboundSalesInvoice
    from app.services.gstin_validator import compute_gstin_checksum

    company = phase_b_company_setup["company"]
    branch = phase_b_company_setup["branch"]
    creator_headers = phase_b_company_setup["headers"]

    approver = User(
        company_id=company.id,
        branch_id=branch.id,
        name="Phase B Approver",
        email=f"phaseb_approver_{uuid.uuid4().hex[:6]}@example.com",
        password_hash=get_password_hash("TestPass@123"),
        role=UserRole.ADMIN,
        status=AccountStatus.ACTIVE,
        token_version=1,
    )
    db.add(approver)
    db.flush()
    db.add(UserRoleAssignment(user_id=approver.id, role="ADMIN", scope_type="branch", scope_id=branch.id))

    rand_letters = "".join(random.choices(string.ascii_uppercase, k=5))
    rand_digits = "".join(random.choices(string.digits, k=4))
    pan_seller = f"{rand_letters}{rand_digits}A"
    base_gstin = f"33{pan_seller}1Z"
    unique_gstin = base_gstin + compute_gstin_checksum(base_gstin)

    gst = GstRegistration(
        company_id=company.id,
        gstin=unique_gstin,
        legal_name="Phase B Legal Pvt Ltd",
        state_code="33",
        state_name="Tamil Nadu",
        registered_address="100 Tech Park, Chennai",
        is_default=True,
        is_active=True,
    )
    db.add(gst)
    db.flush()

    rand_letters_b = "".join(random.choices(string.ascii_uppercase, k=5))
    rand_digits_b = "".join(random.choices(string.digits, k=4))
    base_buyer_gstin = f"33{rand_letters_b}{rand_digits_b}B1Z"
    unique_buyer_gstin = base_buyer_gstin + compute_gstin_checksum(base_buyer_gstin)

    customer = Customer(
        company_id=company.id,
        name="Phase B Customer",
        gstin=unique_buyer_gstin,
        pan=f"{rand_letters_b}{rand_digits_b}B",
        is_b2c=False,
        is_active=True,
    )
    db.add(customer)
    db.flush()

    billing_addr = CustomerAddress(
        customer_id=customer.id,
        address_type="billing",
        address_line1="15th Main Road",
        city="Chennai",
        state_code="33",
        state_name="Tamil Nadu",
        pincode="600040",
        is_default=True,
    )
    db.add(billing_addr)
    db.commit()

    draft_resp = client.post(
        "/api/sales-invoices/drafts",
        headers=creator_headers,
        json={
            "branch_id": branch.id,
            "gst_registration_id": gst.id,
            "customer_id": customer.id,
            "place_of_supply": "33",
            "invoice_date": "2026-06-15",
            "items": [
                {
                    "description": "Verification Hardware",
                    "hsn_sac_code": "8471",
                    "item_type": "goods",
                    "quantity": 1,
                    "unit": "nos",
                    "unit_price": 1000.00,
                    "gst_rate": 18.0,
                    "gst_classification": "TAXABLE",
                }
            ],
        },
    )
    assert draft_resp.status_code == 201, draft_resp.text
    inv_id = draft_resp.json()["id"]

    sub_resp = client.post(f"/api/sales-invoices/{inv_id}/submit", headers=creator_headers)
    assert sub_resp.status_code == 200, sub_resp.text

    approver_tok = create_access_token(
        {
            "sub": approver.email,
            "uid": approver.id,
            "user_id": approver.id,
            "company_id": company.id,
            "branch_id": branch.id,
            "role": UserRole.ADMIN.value,
            "identity_type": "user",
            "token_version": approver.token_version,
        },
        audience=settings.JWT_AUDIENCE_APP,
    )
    approver_headers = {"Authorization": f"Bearer {approver_tok}"}
    rid = f"phaseb-iss-{uuid.uuid4().hex[:6]}"
    secret_infra_err = "https://internal-pdf.corp:8443/render /etc/ssl/private.key token=secret123"

    try:
        with caplog.at_level(logging.ERROR):
            with patch(
                "app.services.invoice_issuance._render_and_save_sales_invoice_pdf",
                side_effect=RuntimeError(secret_infra_err),
            ):
                res = client.post(
                    f"/api/sales-invoices/{inv_id}/approve",
                    headers={**approver_headers, "X-Request-ID": rid},
                )
        assert res.status_code == 500
        assert res.headers.get("x-request-id") == rid
        assert "PDF generation failed during issuance" in res.json()["detail"]
        assert rid in res.json()["detail"]
        assert secret_infra_err not in res.text
        assert "internal-pdf.corp" not in res.text

        db.expire_all()
        reloaded_det = db.query(OutboundSalesInvoice).filter(OutboundSalesInvoice.invoice_id == inv_id).first()
        err_col = reloaded_det.issuance_error_details or ""
        assert "PDF generation failed during issuance" in err_col
        assert rid in err_col
        assert "internal-pdf.corp" not in err_col
        assert "/etc/ssl" not in err_col
        assert any(rid in rec.getMessage() and "PDF generation failed during issuance" in rec.getMessage() for rec in caplog.records)
    finally:
        from sqlalchemy import text as sql_text
        db.execute(sql_text("SET session_replication_role = 'replica';"))
        db.query(OutboundSalesInvoice).filter(OutboundSalesInvoice.invoice_id == inv_id).delete(synchronize_session=False)
        db.query(InvoiceItem).filter(InvoiceItem.invoice_id == inv_id).delete(synchronize_session=False)
        db.query(Invoice).filter(Invoice.id == inv_id).delete(synchronize_session=False)
        db.query(CustomerAddress).filter(CustomerAddress.customer_id == customer.id).delete(synchronize_session=False)
        db.query(Customer).filter(Customer.id == customer.id).delete(synchronize_session=False)
        db.query(GstRegistration).filter(GstRegistration.id == gst.id).delete(synchronize_session=False)
        db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == approver.id).delete(synchronize_session=False)
        db.query(UserSession).filter(UserSession.user_id == approver.id).delete(synchronize_session=False)
        db.query(User).filter(User.id == approver.id).delete(synchronize_session=False)
        db.execute(sql_text("SET session_replication_role = 'origin';"))
        db.commit()
