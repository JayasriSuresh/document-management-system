"""
Transactional Notification Outbox Service.

Guarantees:
  1. Idempotent enqueuing via unique dedupe_key.
  2. Raw verification tokens are encrypted with AES-256-GCM while pending delivery
     and NEVER persisted in plain body_text/body_html/last_error/audit columns.
  3. At-least-once delivery: attempt count and next_retry_at are committed before
     external SMTP I/O so DB locks are never held over network latency.
  4. Encrypted sensitive payload is wiped to NULL immediately upon SENT, DEAD_LETTER,
     cancellation, or request expiry/completion.
  5. Only allowlisted error codes and fixed safe diagnostic strings are persisted on failure.
"""

import json
import logging
import smtplib
import socket
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import (
    AUTH_MFA_RESET_REQUEST_EMAIL_SENT,
    ActorType,
    ObjectType,
    audit,
)
from app.config import settings
from app.models import MfaResetRequest, MfaResetVerificationToken, NotificationOutbox
from app.security.encryption import decrypt_mfa_secret, encrypt_mfa_secret
from app.services.email_service import email_service

logger = logging.getLogger("dms.outbox")

# Allowlisted failure classification — NEVER persist raw exception strings that may contain URLs or tokens
SAFE_ERROR_MESSAGES: Dict[str, str] = {
    "SMTP_AUTH_ERROR": "SMTP authentication failed.",
    "SMTP_CONNECTION_ERROR": "Unable to establish SMTP connection.",
    "SMTP_TIMEOUT": "SMTP server connection timed out.",
    "SMTP_RECIPIENT_REJECTED": "SMTP server rejected recipient address.",
    "SMTP_DELIVERY_FAILED": "SMTP delivery failed.",
    "MISSING_ENCRYPTION_CONTEXT": "Missing or invalid encrypted notification context.",
    "EMAIL_TEMPLATE_ERROR": "Notification template rendering failed.",
}


def classify_safe_delivery_error(exc: Optional[Exception] = None) -> Tuple[str, str]:
    """Map exceptions strictly to an allowlisted (error_code, fixed_safe_message) pair."""
    if exc is None:
        return "SMTP_DELIVERY_FAILED", SAFE_ERROR_MESSAGES["SMTP_DELIVERY_FAILED"]
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "SMTP_AUTH_ERROR", SAFE_ERROR_MESSAGES["SMTP_AUTH_ERROR"]
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "SMTP_RECIPIENT_REJECTED", SAFE_ERROR_MESSAGES["SMTP_RECIPIENT_REJECTED"]
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "SMTP_TIMEOUT", SAFE_ERROR_MESSAGES["SMTP_TIMEOUT"]
    if isinstance(exc, (smtplib.SMTPConnectError, ConnectionError, OSError)):
        return "SMTP_CONNECTION_ERROR", SAFE_ERROR_MESSAGES["SMTP_CONNECTION_ERROR"]
    if isinstance(exc, ValueError):
        return "EMAIL_TEMPLATE_ERROR", SAFE_ERROR_MESSAGES["EMAIL_TEMPLATE_ERROR"]
    return "SMTP_DELIVERY_FAILED", SAFE_ERROR_MESSAGES["SMTP_DELIVERY_FAILED"]


class NotificationOutboxService:
    @staticmethod
    def enqueue_email(
        db: Session,
        dedupe_key: str,
        event_type: str,
        recipient_email: str,
        template_key: str,
        template_vars: Optional[Dict[str, Any]] = None,
        sensitive_payload: Optional[Dict[str, Any]] = None,
        related_object_type: Optional[str] = None,
        related_object_id: Optional[str] = None,
        max_attempts: Optional[int] = None,
    ) -> NotificationOutbox:
        """
        Enqueue an email idempotently inside the caller's DB transaction.
        Sensitive tokens (e.g. raw verification token) are stored only AES-256-GCM encrypted.
        """
        existing = db.query(NotificationOutbox).filter(NotificationOutbox.dedupe_key == dedupe_key).first()
        if existing:
            return existing

        encrypted_payload = None
        if sensitive_payload is not None:
            encrypted_payload = encrypt_mfa_secret(json.dumps(sensitive_payload))

        row = NotificationOutbox(
            dedupe_key=dedupe_key,
            event_type=event_type,
            channel="email",
            recipient_email=recipient_email,
            template_key=template_key,
            template_vars=dict(template_vars or {}),
            encrypted_sensitive_payload=encrypted_payload,
            status="PENDING",
            attempts=0,
            max_attempts=max_attempts or settings.NOTIFICATION_OUTBOX_MAX_ATTEMPTS,
            next_retry_at=datetime.utcnow(),
            related_object_type=related_object_type,
            related_object_id=str(related_object_id) if related_object_id is not None else None,
        )

        savepoint = db.begin_nested()
        try:
            db.add(row)
            db.flush()
            savepoint.commit()
            return row
        except IntegrityError:
            savepoint.rollback()
            existing = db.query(NotificationOutbox).filter(NotificationOutbox.dedupe_key == dedupe_key).first()
            if existing:
                return existing
            raise

    @staticmethod
    def wipe_sensitive_context_for_request(
        db: Session,
        reset_request_id: int,
        cancel_pending_verification_emails: bool = True,
    ) -> int:
        """
        Scrub encrypted_sensitive_payload for a given MFA reset request when tokens
        are superseded, used, expired, or completed.
        """
        rows = (
            db.query(NotificationOutbox)
            .filter(
                NotificationOutbox.related_object_type == "mfa_reset_request",
                NotificationOutbox.related_object_id == str(reset_request_id),
                NotificationOutbox.encrypted_sensitive_payload.isnot(None),
            )
            .with_for_update()
            .all()
        )
        updated = 0
        now = datetime.utcnow()
        for row in rows:
            row.encrypted_sensitive_payload = None
            row.updated_at = now
            if cancel_pending_verification_emails and row.status in ("PENDING", "FAILED"):
                row.status = "CANCELLED"
            updated += 1
        return updated

    @staticmethod
    def _validate_token_still_actionable(db: Session, row: NotificationOutbox) -> bool:
        """
        Before dispatching a tokenized verification email, ensure the bound token and
        MFA reset request are still valid and active.
        """
        if row.template_key != "mfa_reset_approved":
            return True

        token_id = (row.template_vars or {}).get("verification_token_id")
        req_id_raw = (row.template_vars or {}).get("mfa_reset_request_id") or row.related_object_id
        if not token_id or not req_id_raw:
            return False

        now = datetime.utcnow()
        req = db.query(MfaResetRequest).filter(MfaResetRequest.id == int(req_id_raw)).first()
        vtok = db.query(MfaResetVerificationToken).filter(MfaResetVerificationToken.id == int(token_id)).first()
        if not req or not vtok:
            return False
        if req.status != "APPROVED":
            return False
        if req.enrollment_window_expires_at and req.enrollment_window_expires_at <= now:
            return False
        if vtok.used_at is not None or vtok.revoked_at is not None or vtok.expires_at <= now:
            return False
        return True

    @classmethod
    def dispatch_one(cls, db: Session, outbox_id: Optional[int] = None) -> Optional[str]:
        """
        Claim and dispatch one due outbox item using two short transactions so
        SMTP I/O never holds DB row locks and at-least-once retry state is durable.
        Returns resulting status ('SENT', 'FAILED', 'DEAD_LETTER', 'CANCELLED') or None if nothing due.
        """
        now = datetime.utcnow()
        q = db.query(NotificationOutbox).filter(
            NotificationOutbox.status.in_(("PENDING", "FAILED")),
            NotificationOutbox.next_retry_at <= now,
            NotificationOutbox.attempts < NotificationOutbox.max_attempts,
        )
        if outbox_id is not None:
            q = q.filter(NotificationOutbox.id == outbox_id)
        else:
            q = q.order_by(NotificationOutbox.next_retry_at.asc(), NotificationOutbox.id.asc())

        row = q.with_for_update(skip_locked=True).first()
        if not row:
            return None

        row_id = row.id
        recipient_email = row.recipient_email
        template_key = row.template_key
        template_vars = dict(row.template_vars or {})
        related_object_type = row.related_object_type
        related_object_id = row.related_object_id

        # Check staleness for tokenized verification emails before sending
        if not cls._validate_token_still_actionable(db, row):
            row.status = "CANCELLED"
            row.encrypted_sensitive_payload = None
            row.updated_at = now
            db.commit()
            return "CANCELLED"

        # Decrypt transient token strictly in memory
        raw_token: Optional[str] = None
        if row.encrypted_sensitive_payload:
            try:
                decrypted = decrypt_mfa_secret(row.encrypted_sensitive_payload)
                raw_token = json.loads(decrypted).get("raw_token")
            except Exception as exc:
                logger.warning("Failed decrypting outbox payload for outbox_id=%s", row_id)
                err_code, err_msg = "MISSING_ENCRYPTION_CONTEXT", SAFE_ERROR_MESSAGES["MISSING_ENCRYPTION_CONTEXT"]
                row.attempts += 1
                row.last_error_code = err_code
                row.last_error = err_msg
                row.status = "DEAD_LETTER"
                row.encrypted_sensitive_payload = None
                row.updated_at = now
                db.commit()
                return "DEAD_LETTER"

        # Claim attempt & schedule backoff BEFORE network I/O (at-least-once guard)
        new_attempts = row.attempts + 1
        backoff_seconds = settings.NOTIFICATION_OUTBOX_BASE_RETRY_SECONDS * (2 ** min(new_attempts - 1, 5))
        row.attempts = new_attempts
        row.next_retry_at = now + timedelta(seconds=backoff_seconds)
        row.updated_at = now
        db.commit()

        # Perform template rendering and SMTP send OUTSIDE DB transaction locks
        send_ok = False
        err_code: Optional[str] = None
        err_msg: Optional[str] = None
        try:
            subject, html_content, text_content = email_service.build_mfa_reset_email(
                template_key=template_key,
                template_vars=template_vars,
                raw_token=raw_token,
            )
            send_ok = bool(
                email_service.send_email(
                    to_email=recipient_email,
                    subject=subject,
                    html_content=html_content,
                    text_content=text_content,
                    redact_tokens_in_logs=True,
                    raise_on_error=True,
                )
            )
            if not send_ok:
                err_code, err_msg = classify_safe_delivery_error(None)
        except Exception as exc:
            err_code, err_msg = classify_safe_delivery_error(exc)
            send_ok = False
        finally:
            raw_token = None  # Clear reference immediately

        # Transaction 2: record outcome and scrub encrypted token context on completion/dead-letter
        done_now = datetime.utcnow()
        row2 = (
            db.query(NotificationOutbox)
            .filter(NotificationOutbox.id == row_id)
            .with_for_update()
            .first()
        )
        if not row2:
            return None

        if send_ok:
            row2.status = "SENT"
            row2.sent_at = done_now
            row2.last_error_code = None
            row2.last_error = None
            row2.encrypted_sensitive_payload = None
            row2.updated_at = done_now

            if related_object_type == "mfa_reset_request" and related_object_id:
                try:
                    req_obj = db.query(MfaResetRequest).filter(MfaResetRequest.id == int(related_object_id)).first()
                    audit.record(
                        db=db,
                        action=AUTH_MFA_RESET_REQUEST_EMAIL_SENT,
                        actor_type=ActorType.SYSTEM,
                        company_id=req_obj.company_id if req_obj else None,
                        branch_id=req_obj.branch_id if req_obj else None,
                        object_type=ObjectType.MFA_RESET_REQUEST.value,
                        object_id=str(related_object_id),
                        metadata={
                            "mfa_reset_request_id": int(related_object_id),
                            "outbox_id": row_id,
                            "notification_channel": "email",
                            "delivery_status": "SENT",
                        },
                    )
                except Exception:
                    logger.warning("Failed to record delivery audit for outbox_id=%s", row_id)

            db.commit()
            return "SENT"

        # Failure handling with allowlisted error code only
        row2.last_error_code = err_code or "SMTP_DELIVERY_FAILED"
        row2.last_error = err_msg or SAFE_ERROR_MESSAGES["SMTP_DELIVERY_FAILED"]
        row2.updated_at = done_now
        if row2.attempts >= row2.max_attempts:
            row2.status = "DEAD_LETTER"
            row2.encrypted_sensitive_payload = None
        else:
            row2.status = "FAILED"

        db.commit()
        return row2.status

    @classmethod
    def dispatch_due_notifications(
        cls,
        db: Session,
        limit: int = 25,
        outbox_ids: Optional[List[int]] = None,
    ) -> Dict[str, int]:
        """Dispatch due outbox items safely (for post-commit hooks and worker sweeps)."""
        counts = {"SENT": 0, "FAILED": 0, "DEAD_LETTER": 0, "CANCELLED": 0}
        if outbox_ids:
            for oid in outbox_ids:
                res = cls.dispatch_one(db, outbox_id=oid)
                if res in counts:
                    counts[res] += 1
            return counts

        for _ in range(limit):
            res = cls.dispatch_one(db)
            if res is None:
                break
            if res in counts:
                counts[res] += 1
        return counts
