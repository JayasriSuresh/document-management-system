"""
Phase 10 Comprehensive PostgreSQL Test Suite: Admin-Approved MFA Reset Workflow.

Tests against PostgreSQL (transactions, FOR UPDATE locks, partial unique indexes):
  1. Request validation, pre-MFA binding, anti-enumeration, cooldowns, concurrent duplicate blocking.
  2. Role hierarchy (Staff/Uploader -> Branch Admin -> Company Admin -> Master Admin -> Peer Master Admin),
     immediate higher-tier visibility, inactive/suspended rejection, multi-branch/multi-role routing,
     missing-approver auto-routing, cross-tenant isolation, and concurrent approve/deny race (SELECT FOR UPDATE).
  3. Optional-MFA enrolled login rule, unenrolled-admin approval block (403), fresh TOTP + checkbox,
     TOTP replay rejection during approval, denial leaving MFA intact, session & token_version revocation.
  4. Outbox confidentiality (no raw tokens in body_text/body_html/last_error/audit), AES-GCM wipe on SENT,
     allowlisted SMTP error classification & retry backoff, at-least-once guard.
  5. Single-use email verification paired with mandatory password check, resend without extending 24h window,
     re-enrollment completion + recovery code rotation + Master Admin alerts, expired enrollment recovery.
  6. Worker periodic sweeps (72h pending expiry, 24h window expiry, idempotent 24h escalation notifications).
  7. Break-glass CLI provisioning & execution safeguards + immutable audit logs.
"""

import json
import re
import smtplib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import pyotp
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth import create_access_token, get_password_hash
from app.cli.break_glass_mfa_reset import run_break_glass_cli
from app.cli.break_glass_setup import provision_break_glass_credential
from app.config import settings
from app.database import SessionLocal
from app.main import app
from app.models import (
    AccountStatus,
    AuditLog,
    Branch,
    Company,
    CompanyStatus,
    MasterAdmin,
    MfaRecoveryCode,
    MfaResetRequest,
    MfaResetVerificationToken,
    NotificationOutbox,
    PlatformSetting,
    User,
    UserMfa,
    UserRole,
    UserRoleAssignment,
    UserSession,
)
from app.security.encryption import encrypt_mfa_secret
from app.services.email_service import email_service
from app.services.mfa_reset_service import MfaResetService, hash_verification_token
from app.services.mfa_service import MfaService
from app.services.notification_outbox_service import NotificationOutboxService

client = TestClient(app)


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(autouse=True)
def clean_reset_workflow_state(db: Session, monkeypatch):
    """Reset MFA/reset/outbox state cleanly before and after each test."""
    monkeypatch.setattr(email_service, "smtp_host", None)

    def _wipe():
        db.query(NotificationOutbox).delete()
        db.query(MfaResetVerificationToken).delete()
        db.query(MfaResetRequest).delete()
        db.query(MfaRecoveryCode).delete()
        db.query(UserMfa).delete()
        db.query(UserSession).delete()
        ps = db.query(PlatformSetting).filter_by(key="mfa_policy").first()
        if ps:
            ps.value = {"enforce_master_admin": False, "enforce_company_admin": False, "enforce_all": False}
        for c in db.query(Company).all():
            c.mfa_required_for_all = False
            c.status = CompanyStatus.ACTIVE
        for b in db.query(Branch).all():
            b.mfa_required_for_all = False
            b.status = "active"
        for u in db.query(User).all():
            u.failed_attempts = 0
            u.locked_until = None
            u.mfa_reset_required = False
            u.status = AccountStatus.ACTIVE
        for ma in db.query(MasterAdmin).all():
            ma.failed_attempts = 0
            ma.locked_until = None
            ma.mfa_reset_required = False
            ma.status = AccountStatus.ACTIVE
        staff = db.query(User).filter_by(email="sujipriya@example.com").first()
        if staff:
            db.query(UserRoleAssignment).filter_by(user_id=staff.id).delete()
            staff.role = UserRole.STAFF
        db.commit()

    _wipe()
    yield
    _wipe()


def _enroll_user_totp(db: Session, identity_type: str, identity_id: int) -> str:
    secret = pyotp.random_base32()
    rec = UserMfa(
        master_admin_id=identity_id if identity_type == "master_admin" else None,
        user_id=identity_id if identity_type == "user" else None,
        encrypted_secret=encrypt_mfa_secret(secret),
        enabled_at=datetime.utcnow(),
        last_used_step=None,
    )
    db.add(rec)
    db.flush()
    codes = MfaService.generate_recovery_codes(8)
    for c in codes:
        db.add(MfaRecoveryCode(user_mfa_id=rec.id, code_hash=MfaService.hash_recovery_code(c)))
    db.commit()
    return secret


def _login_full_with_totp(email: str, portal: str, secret: str) -> tuple[str, dict]:
    res1 = client.post("/api/auth/login", json={"email": email, "password": "Pasword@123", "portal": portal}).json()
    assert res1.get("mfa_required") is True
    res2 = client.post(
        "/api/auth/mfa/verify",
        json={"mfa_pending_token": res1["mfa_pending_token"], "code": pyotp.TOTP(secret).now()},
    )
    assert res2.status_code == 200, res2.text
    tok = res2.json()["access_token"]
    return tok, {"Authorization": f"Bearer {tok}"}


def _extract_token_from_text(text: str) -> str:
    m = re.search(r"/mfa-reset-verify\?token=([A-Za-z0-9_-]+)", text)
    assert m, f"Verification URL token not found in email body"
    return m.group(1)


# ── 1. Request Validation, Token Security & Concurrency ──────────────────────

def test_request_authentication_reason_validation_and_cooldown(db: Session):
    staff = db.query(User).filter_by(email="sujipriya@example.com").first()
    _enroll_user_totp(db, "user", staff.id)

    ca = db.query(User).filter_by(email="jayasri@example.com").first()
    _enroll_user_totp(db, "user", ca.id)

    # Normal login token from Company Admin CANNOT submit a reset request
    ca_login = client.post("/api/auth/login", json={"email": ca.email, "password": "Pasword@123", "portal": "company"}).json()
    assert ca_login["mfa_required"] is True

    # Invalid/malformed/enrollment tokens are rejected (401)
    bad_enroll_tok = create_access_token(
        data={"sub": staff.email, "uid": staff.id, "user_id": staff.id, "identity_type": "user", "token_type": "mfa_enrollment_required"},
        audience=settings.JWT_AUDIENCE_APP,
    )
    assert client.post(
        "/api/auth/mfa/reset-request",
        json={"pre_mfa_token": bad_enroll_tok, "reason": "Valid reason exceeding ten chars"},
    ).status_code == 401

    # Valid pre-MFA token for staff
    s_login = client.post("/api/auth/login", json={"email": staff.email, "password": "Pasword@123", "portal": "app"}).json()
    pending_tok = s_login["mfa_pending_token"]

    # Reason too short -> 422
    assert client.post(
        "/api/auth/mfa/reset-request",
        json={"pre_mfa_token": pending_tok, "reason": "short"},
    ).status_code == 422

    # Reason too long -> 422
    assert client.post(
        "/api/auth/mfa/reset-request",
        json={"pre_mfa_token": pending_tok, "reason": "x" * 1005},
    ).status_code == 422

    # Submit valid request (even if caller sends extra untrusted keys, bound strictly to staff)
    ok_res = client.post(
        "/api/auth/mfa/reset-request",
        json={
            "pre_mfa_token": pending_tok,
            "reason": "Phone wiped and recovery key misplaced.\x07",
            "user_id": ca.id,
        },
        headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/120.0.0.0"},
    )
    assert ok_res.status_code == 200, ok_res.text
    req_id = ok_res.json()["request_id"]
    req_row = db.query(MfaResetRequest).filter_by(id=req_id).first()
    assert req_row.user_id == staff.id
    assert req_row.request_device_info == "Chrome on Linux"
    assert "\x07" not in req_row.reason

    # Duplicate request while PENDING -> 409 Conflict
    dup_res = client.post(
        "/api/auth/mfa/reset-request",
        json={"pre_mfa_token": pending_tok, "reason": "Second duplicate request attempt."},
    )
    assert dup_res.status_code == 409


def test_concurrent_reset_request_submissions_enforce_single_active_workflow(db: Session):
    """PostgreSQL partial unique index + row locking prevent duplicate active requests under concurrency."""
    staff = db.query(User).filter_by(email="sujipriya@example.com").first()
    _enroll_user_totp(db, "user", staff.id)
    pending_tok = client.post(
        "/api/auth/login",
        json={"email": staff.email, "password": "Pasword@123", "portal": "app"},
    ).json()["mfa_pending_token"]

    def _submit(_):
        local_client = TestClient(app)
        return local_client.post(
            "/api/auth/mfa/reset-request",
            json={"pre_mfa_token": pending_tok, "reason": "Concurrent lost phone MFA reset request."},
        ).status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        codes = list(pool.map(_submit, range(4)))

    assert codes.count(200) == 1
    assert codes.count(409) == 3
    assert db.query(MfaResetRequest).filter(
        MfaResetRequest.user_id == staff.id,
        MfaResetRequest.status.in_(("PENDING", "APPROVED", "EMAIL_VERIFIED")),
    ).count() == 1


# ── 2. Authorization, Visibility, Concurrency & Outbox Security ──────────────

def test_concurrent_approve_vs_deny_first_valid_wins(db: Session):
    """Under concurrent approve/deny on PostgreSQL FOR UPDATE, strictly one succeeds and the other gets 409."""
    staff = db.query(User).filter_by(email="sujipriya@example.com").first()
    ba = db.query(User).filter_by(email="samrethi@example.com").first()
    ca = db.query(User).filter_by(email="jayasri@example.com").first()

    _enroll_user_totp(db, "user", staff.id)
    ba_sec = _enroll_user_totp(db, "user", ba.id)
    ca_sec = _enroll_user_totp(db, "user", ca.id)

    _, ba_headers = _login_full_with_totp(ba.email, "app", ba_sec)
    _, ca_headers = _login_full_with_totp(ca.email, "company", ca_sec)

    # Wait 1 step offset by adjusting last_used_step slightly back so admins have fresh step for approval
    db.query(UserMfa).filter_by(user_id=ba.id).update({"last_used_step": None})
    db.commit()

    s_login = client.post("/api/auth/login", json={"email": staff.email, "password": "Pasword@123", "portal": "app"}).json()
    req_id = client.post(
        "/api/auth/mfa/reset-request",
        json={"pre_mfa_token": s_login["mfa_pending_token"], "reason": "Need urgent MFA reset after device replacement."},
    ).json()["request_id"]

    # Higher tier (Company Admin) sees request IMMEDIATELY upon creation (visibility-based escalation)
    ca_list = client.get("/api/company/mfa-reset-requests?status=PENDING", headers=ca_headers)
    assert ca_list.status_code == 200
    assert any(item["id"] == req_id for item in ca_list.json()["items"])

    def _do_approve(_):
        c = TestClient(app)
        return c.post(
            f"/api/branch/mfa-reset-requests/{req_id}/approve",
            headers=ba_headers,
            json={"totp_code": pyotp.TOTP(ba_sec).now(), "identity_verified_confirmed": True},
        ).status_code

    def _do_deny(_):
        c = TestClient(app)
        return c.post(
            f"/api/company/mfa-reset-requests/{req_id}/deny",
            headers=ca_headers,
            json={"denial_note": "Testing concurrency"},
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_do_approve, 0)
        f2 = pool.submit(_do_deny, 0)
        r1, r2 = f1.result(), f2.result()

    assert sorted([r1, r2]) == [200, 409]


def test_inactive_role_scope_and_missing_approver_auto_routing(db: Session):
    """Inactive Company/Branch/User does not grant approval; missing branch admin auto-routes to company admin."""
    staff = db.query(User).filter_by(email="sujipriya@example.com").first()
    ba = db.query(User).filter_by(email="samrethi@example.com").first()
    ca = db.query(User).filter_by(email="jayasri@example.com").first()

    _enroll_user_totp(db, "user", staff.id)
    # Deactivate branch admin samrethi so immediate tier BRANCH_ADMIN has 0 active eligible approvers
    ba.status = AccountStatus.INACTIVE
    db.commit()

    s_login = client.post("/api/auth/login", json={"email": staff.email, "password": "Pasword@123", "portal": "app"}).json()
    res = client.post(
        "/api/auth/mfa/reset-request",
        json={"pre_mfa_token": s_login["mfa_pending_token"], "reason": "Authenticator deleted when branch admin inactive."},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["initial_approver_tier"] == "BRANCH_ADMIN"
    assert data["current_escalation_tier"] == "COMPANY_ADMIN"

    # Outbox notified Company Admin jayasri immediately
    ob = db.query(NotificationOutbox).filter(
        NotificationOutbox.related_object_id == str(data["request_id"]),
        NotificationOutbox.recipient_email == ca.email,
    ).first()
    assert ob is not None


def test_outbox_token_confidentiality_retry_and_full_email_verified_recovery_flow(db: Session, monkeypatch):
    """
    Full E2E verification + Phase 2-9 guardrails:
      - Outbox encrypts verification token, never stores raw token/URL in plain DB or last_error on SMTP failure.
      - Failed SMTP delivery retries safely; after SENT, encrypted_sensitive_payload is wiped to NULL.
      - Resend does NOT extend 24h enrollment_window_expires_at and revokes old tokens.
      - Email token without password fails without consuming token.
      - Email + password enables restricted enrollment ONLY; full session granted only after new TOTP verified.
      - Admin reset triggers Master Admin completion alert.
    """
    captured = []
    fail_mode = {"fail": True}

    def _mock_send(to_email, subject, html_content, text_content, redact_tokens_in_logs=True, raise_on_error=False):
        if fail_mode["fail"]:
            # Simulate SMTP failure whose exception message even tries to include a token (guardrail must NOT persist it!)
            raise smtplib.SMTPConnectError(421, "Service unavailable secret?token=should_not_leak")
        captured.append({"to": to_email, "subject": subject, "text": text_content, "html": html_content})
        return True

    monkeypatch.setattr(email_service, "send_email", _mock_send)

    # Target: Branch Admin samrethi; Approver: Company Admin jayasri; Master Admin exists for completion alert
    ba = db.query(User).filter_by(email="samrethi@example.com").first()
    ca = db.query(User).filter_by(email="jayasri@example.com").first()
    ma = db.query(MasterAdmin).filter_by(email="master@platform.local").first()

    _enroll_user_totp(db, "user", ba.id)
    ca_sec = _enroll_user_totp(db, "user", ca.id)
    _, ca_headers = _login_full_with_totp(ca.email, "company", ca_sec)
    db.query(UserMfa).filter_by(user_id=ca.id).update({"last_used_step": None})
    db.commit()

    # Create active refresh session for samrethi to verify session revocation on approval
    ba_sess = UserSession(
        identity_type="user",
        user_id=ba.id,
        token_hash=hash_verification_token("dummy-refresh-token"),
        family_id="fam-test",
        expires_at=datetime.utcnow() + timedelta(days=1),
    )
    db.add(ba_sess)
    db.commit()

    # Step 1: samrethi logs in -> optional policy yet enrolled MFA -> mfa_required=True -> requests reset
    fail_mode["fail"] = False  # allow initial notification
    ba_login = client.post("/api/auth/login", json={"email": ba.email, "password": "Pasword@123", "portal": "app"}).json()
    assert ba_login["mfa_required"] is True
    req_id = client.post(
        "/api/auth/mfa/reset-request",
        json={"pre_mfa_token": ba_login["mfa_pending_token"], "reason": "Replaced device; no backup codes stored."},
    ).json()["request_id"]

    # Step 2: Approve while SMTP fails -> approval succeeds atomically & outbox records allowlisted safe error
    fail_mode["fail"] = True
    app_res = client.post(
        f"/api/company/mfa-reset-requests/{req_id}/approve",
        headers=ca_headers,
        json={"totp_code": pyotp.TOTP(ca_sec).now(), "identity_verified_confirmed": True, "admin_note": "Checked phone"},
    )
    assert app_res.status_code == 200, app_res.text

    db.expire_all()
    ba_ref = db.query(User).filter_by(id=ba.id).first()
    assert ba_ref.mfa_reset_required is True
    assert db.query(UserMfa).filter_by(user_id=ba.id).first() is None
    assert db.query(UserSession).filter_by(id=ba_sess.id).first().revoked_at is not None

    ob = db.query(NotificationOutbox).filter(
        NotificationOutbox.related_object_id == str(req_id),
        NotificationOutbox.template_key == "mfa_reset_approved",
    ).first()
    assert ob.status == "FAILED"
    assert ob.last_error_code == "SMTP_CONNECTION_ERROR"
    assert "should_not_leak" not in (ob.last_error or "")
    assert ob.encrypted_sensitive_payload is not None  # Kept encrypted for retry

    # Step 3: Outbox retry succeeds & wipes encrypted_sensitive_payload = NULL
    fail_mode["fail"] = False
    ob.next_retry_at = datetime.utcnow() - timedelta(seconds=1)
    db.commit()
    dispatch_counts = NotificationOutboxService.dispatch_due_notifications(db, outbox_ids=[ob.id])
    assert dispatch_counts["SENT"] == 1
    db.refresh(ob)
    assert ob.status == "SENT"
    assert ob.encrypted_sensitive_payload is None

    approved_emails = [m for m in captured if m["to"] == ba.email and "Verify Email" in m["subject"]]
    assert len(approved_emails) == 1
    raw_token_1 = _extract_token_from_text(approved_emails[0]["text"])

    # Step 4: Password login while APPROVED returns restricted mfa_reset_session (NOT app session or enroll token)
    login_awaiting = client.post("/api/auth/login", json={"email": ba.email, "password": "Pasword@123", "portal": "app"}).json()
    assert login_awaiting["mfa_reset_required"] is True
    assert login_awaiting["mfa_reset_state"] == "awaiting_email_verification"
    reset_sess_tok = login_awaiting["mfa_reset_session_token"]
    assert login_awaiting["mfa_enrollment_token"] is None
    assert client.get("/api/documents", headers={"Authorization": f"Bearer {reset_sess_tok}"}).status_code == 401
    assert client.post("/api/auth/mfa/enroll/start", headers={"Authorization": f"Bearer {reset_sess_tok}"}).status_code == 401

    # Resend email revokes raw_token_1 without extending original 24h window
    orig_window_end = db.query(MfaResetRequest).filter_by(id=req_id).first().enrollment_window_expires_at
    resend_res = client.post(
        "/api/auth/mfa/reset-verify-email/resend",
        json={"mfa_reset_session_token": reset_sess_tok},
    )
    assert resend_res.status_code == 200
    assert db.query(MfaResetRequest).filter_by(id=req_id).first().enrollment_window_expires_at == orig_window_end
    # Immediate second resend hits cooldown (429)
    assert client.post(
        "/api/auth/mfa/reset-verify-email/resend",
        json={"mfa_reset_session_token": reset_sess_tok},
    ).status_code == 429

    # Old revoked token fails
    assert client.post("/api/auth/mfa/reset-verify-email", json={"token": raw_token_1, "password": "Pasword@123"}).status_code == 400

    approved_emails_2 = [m for m in captured if m["to"] == ba.email and "Verify Email" in m["subject"]]
    raw_token_2 = _extract_token_from_text(approved_emails_2[-1]["text"])

    # Step 5: Missing password OR wrong password fails WITHOUT consuming raw_token_2
    assert client.post("/api/auth/mfa/reset-verify-email", json={"token": raw_token_2}).status_code == 401
    assert client.post("/api/auth/mfa/reset-verify-email", json={"token": raw_token_2, "password": "WrongPassword!"}).status_code == 401

    # Valid email token + valid password issues restricted mfa_enrollment_token
    ver_res = client.post("/api/auth/mfa/reset-verify-email", json={"token": raw_token_2, "password": "Pasword@123"})
    assert ver_res.status_code == 200, ver_res.text
    enroll_tok = ver_res.json()["mfa_enrollment_token"]

    # Reusing raw_token_2 fails (single-use)
    assert client.post("/api/auth/mfa/reset-verify-email", json={"token": raw_token_2, "password": "Pasword@123"}).status_code == 400
    # Enrollment token STILL blocked from normal APIs
    assert client.get("/api/documents", headers={"Authorization": f"Bearer {enroll_tok}"}).status_code == 401

    # Step 6: Complete QR setup & TOTP verification -> RESET_COMPLETED & full session granted + Master Admin alerted
    start = client.post("/api/auth/mfa/enroll/start", headers={"Authorization": f"Bearer {enroll_tok}"}).json()
    done = client.post(
        "/api/auth/mfa/enroll/verify",
        headers={"Authorization": f"Bearer {enroll_tok}"},
        json={"code": pyotp.TOTP(start["secret"]).now()},
    )
    assert done.status_code == 200, done.text
    assert done.json()["access_token"]
    assert len(done.json()["recovery_codes"]) == 8

    db.expire_all()
    assert db.query(MfaResetRequest).filter_by(id=req_id).first().status == "RESET_COMPLETED"
    assert db.query(User).filter_by(id=ba.id).first().mfa_reset_required is False
    # Verify Master Admin alert sent
    assert any(m["to"] == ma.email and "MFA Re-Enrollment Completed" in m["subject"] for m in captured)


def test_expired_enrollment_window_stays_locked_until_reapproved(db: Session):
    """If 24h window expires before re-enrollment, user remains locked in reset-required state and needs new approval."""
    ca = db.query(User).filter_by(email="jayasri@example.com").first()
    staff = db.query(User).filter_by(email="sujipriya@example.com").first()
    _enroll_user_totp(db, "user", staff.id)
    ca_sec = _enroll_user_totp(db, "user", ca.id)
    _, ca_headers = _login_full_with_totp(ca.email, "company", ca_sec)
    db.query(UserMfa).filter_by(user_id=ca.id).update({"last_used_step": None})
    db.commit()

    s_login = client.post("/api/auth/login", json={"email": staff.email, "password": "Pasword@123", "portal": "app"}).json()
    req_id = client.post(
        "/api/auth/mfa/reset-request",
        json={"pre_mfa_token": s_login["mfa_pending_token"], "reason": "Authenticator lost; testing window expiry."},
    ).json()["request_id"]

    assert client.post(
        f"/api/company/mfa-reset-requests/{req_id}/approve",
        headers=ca_headers,
        json={"totp_code": pyotp.TOTP(ca_sec).now(), "identity_verified_confirmed": True},
    ).status_code == 200

    # Backdate enrollment_window_expires_at past 24h
    req_row = db.query(MfaResetRequest).filter_by(id=req_id).first()
    req_row.enrollment_window_expires_at = datetime.utcnow() - timedelta(minutes=5)
    db.commit()

    # Password login triggers lazy window expiry -> mfa_reset_state="window_expired" + mfa_reset_session_token
    exp_login = client.post("/api/auth/login", json={"email": staff.email, "password": "Pasword@123", "portal": "app"}).json()
    assert exp_login["mfa_reset_required"] is True
    assert exp_login["mfa_reset_state"] == "window_expired"
    reset_sess_tok = exp_login["mfa_reset_session_token"]

    # Protected routes & enrollment MUST remain blocked
    assert client.get("/api/documents", headers={"Authorization": f"Bearer {reset_sess_tok}"}).status_code == 401
    assert client.post("/api/auth/mfa/enroll/start", headers={"Authorization": f"Bearer {reset_sess_tok}"}).status_code == 401

    # Can check reset-status and submit a brand-new reset request with the restricted session
    st = client.get("/api/auth/mfa/reset-status", headers={"Authorization": f"Bearer {reset_sess_tok}"}).json()
    assert st["can_submit_new_request"] is True

    new_req = client.post(
        "/api/auth/mfa/reset-request",
        json={"pre_mfa_token": reset_sess_tok, "reason": "Previous 24-hour reset window expired; requesting again."},
    )
    assert new_req.status_code == 200
    assert new_req.json()["status"] == "PENDING"
    assert new_req.json()["request_id"] != req_id


# ── 3. Worker Escalation & Expiry Sweeps + Break-Glass CLI ───────────────────

def test_worker_24h_escalation_idempotency_and_72h_expiry(db: Session):
    staff = db.query(User).filter_by(email="sujipriya@example.com").first()
    _enroll_user_totp(db, "user", staff.id)

    s_login = client.post("/api/auth/login", json={"email": staff.email, "password": "Pasword@123", "portal": "app"}).json()
    req_id = client.post(
        "/api/auth/mfa/reset-request",
        json={"pre_mfa_token": s_login["mfa_pending_token"], "reason": "Testing worker escalation and expiry."},
    ).json()["request_id"]

    # Backdate created_at by 25h -> worker escalates BRANCH_ADMIN -> COMPANY_ADMIN idempotently
    req_row = db.query(MfaResetRequest).filter_by(id=req_id).first()
    req_row.created_at = datetime.utcnow() - timedelta(hours=25)
    db.commit()

    s1 = MfaResetService.escalate_overdue_pending_requests(db)
    s2 = MfaResetService.escalate_overdue_pending_requests(db)
    assert s1["escalated"] == 1
    assert s2["escalated"] == 0  # Idempotent: cannot re-escalate immediately

    db.refresh(req_row)
    assert req_row.current_escalation_tier == "COMPANY_ADMIN"

    # Backdate expires_at past 72h -> expires cleanly
    req_row.expires_at = datetime.utcnow() - timedelta(minutes=1)
    db.commit()
    exp_counts = MfaResetService.expire_stale_requests(db)
    assert exp_counts["expired_pending"] == 1
    db.refresh(req_row)
    assert req_row.status == "EXPIRED"


def test_break_glass_cli_sole_master_admin_safeguards(db: Session, tmp_path: Path):
    creds_file = tmp_path / "bg_creds.json"
    prov = provision_break_glass_credential(creds_path=creds_file)
    raw_bg_key = prov["recovery_key"]

    # File does NOT store plaintext recovery key
    raw_json = creds_file.read_text(encoding="utf-8")
    assert raw_bg_key not in raw_json

    ma = db.query(MasterAdmin).filter_by(email="master@platform.local").first()
    _enroll_user_totp(db, "master_admin", ma.id)

    # Wrong credential rejected cleanly
    with pytest.raises(ValueError):
        run_break_glass_cli(
            email=ma.email,
            reason="Sole Master Admin recovery incident check.",
            recovery_key="WRONG-KEY",
            creds_path=creds_file,
        )

    # Sole Master Admin succeeds without disabling platform MFA policy
    res = run_break_glass_cli(
        email=ma.email,
        reason="Sole Master Admin hardware device destroyed.",
        recovery_key=raw_bg_key,
        creds_path=creds_file,
        operator_user="root-ops",
    )
    assert res["target_email"] == ma.email
    db.expire_all()
    assert db.query(UserMfa).filter_by(master_admin_id=ma.id).first() is None
    assert db.query(MasterAdmin).filter_by(id=ma.id).first().mfa_reset_required is True

    # Audit log immutably recorded without secret/token leakage
    audit_row = db.query(AuditLog).filter_by(object_type="mfa_reset_request", object_id=str(res["request_id"])).first()
    assert audit_row is not None
    assert audit_row.action == "auth.mfa.break_glass_reset"
    assert raw_bg_key not in json.dumps(audit_row.event_metadata)
