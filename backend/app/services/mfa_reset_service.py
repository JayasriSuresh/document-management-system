"""
Admin-Approved MFA Reset Request, Escalation, Email-Verification, and Recovery Service.

Reuses existing Auth, MFA, Session, Rate-Limit, Audit, and Transactional Outbox services.
Enforces:
  - One active reset workflow ('PENDING', 'APPROVED', 'EMAIL_VERIFIED') per user or Master Admin.
  - Strict organizational hierarchy, active role/branch scope, and non-self-decision guards.
  - Visibility-based escalation (higher tiers see immediately; notifications escalate after 24h).
  - Approver enrolled-MFA prerequisite + fresh TOTP verification + identity verification confirmation.
  - Registered-email one-time verification + password authentication before enrollment is permitted.
  - Append-only sanitized audit logging across all lifecycle transitions.
"""

import hashlib
import logging
import re
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from fastapi import HTTPException, status
from sqlalchemy import and_, desc, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import (
    AUTH_LOGIN_SUCCESS,
    AUTH_MFA_BREAK_GLASS_RESET,
    AUTH_MFA_RESET_BY_ADMIN,
    AUTH_MFA_RESET_REQUEST_APPROVED,
    AUTH_MFA_RESET_REQUEST_COMPLETED,
    AUTH_MFA_RESET_REQUEST_CREATED,
    AUTH_MFA_RESET_REQUEST_DENIED,
    AUTH_MFA_RESET_REQUEST_EMAIL_RESEND,
    AUTH_MFA_RESET_REQUEST_EMAIL_VERIFIED,
    AUTH_MFA_RESET_REQUEST_ESCALATED,
    AUTH_MFA_RESET_REQUEST_EXPIRED,
    AUTH_MFA_RESET_REQUEST_WINDOW_EXPIRED,
    ActorType,
    ObjectType,
    audit,
)
from app.auth import create_access_token, verify_password
from app.config import settings
from app.models import (
    AccountStatus,
    AuditLog,
    Branch,
    Company,
    CompanyStatus,
    MasterAdmin,
    MfaResetRequest,
    MfaResetVerificationToken,
    User,
    UserRole,
    UserRoleAssignment,
    UserSession,
)
from app.services.mfa_service import MfaService
from app.services.notification_outbox_service import NotificationOutboxService
from app.services.rate_limit_service import rate_limit_service

logger = logging.getLogger("dms.mfa_reset")

ACTIVE_RESET_STATUSES = ("PENDING", "APPROVED", "EMAIL_VERIFIED")
TIER_ORDER = {"STAFF": 1, "UPLOADER": 1, "ADMIN": 2, "GLOBAL_ADMIN": 3, "MASTER_ADMIN": 4}
APPROVER_TIER_NEXT = {
    "BRANCH_ADMIN": "COMPANY_ADMIN",
    "COMPANY_ADMIN": "MASTER_ADMIN",
}
APPROX_LOCATION_UNAVAILABLE = "Unavailable (no IP geolocation service configured)"

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def hash_verification_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def sanitize_reason_text(raw_reason: str) -> str:
    if raw_reason is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A reason is required to request an MFA reset.",
        )
    cleaned = _CONTROL_CHARS_RE.sub("", raw_reason).strip()
    if len(cleaned) < settings.MFA_RESET_REASON_MIN_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Reason must be at least {settings.MFA_RESET_REASON_MIN_LENGTH} characters long.",
        )
    if len(cleaned) > settings.MFA_RESET_REASON_MAX_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Reason cannot exceed {settings.MFA_RESET_REASON_MAX_LENGTH} characters.",
        )
    return cleaned


def sanitize_optional_note(raw_note: Optional[str], max_length: int = 1000) -> Optional[str]:
    if raw_note is None:
        return None
    cleaned = _CONTROL_CHARS_RE.sub("", raw_note).strip()
    if not cleaned:
        return None
    if len(cleaned) > max_length:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Note cannot exceed {max_length} characters.",
        )
    return cleaned


def parse_device_info(user_agent: Optional[str]) -> str:
    """Conservatively summarize Browser + OS from User-Agent without inventing details."""
    if not user_agent or not user_agent.strip():
        return "Unknown"
    ua = user_agent.strip()
    ua_l = ua.lower()

    browser = None
    if "edg/" in ua_l or "edge/" in ua_l:
        browser = "Microsoft Edge"
    elif "opr/" in ua_l or "opera" in ua_l:
        browser = "Opera"
    elif "chrome/" in ua_l and "chromium" not in ua_l:
        browser = "Chrome"
    elif "firefox/" in ua_l:
        browser = "Firefox"
    elif "safari/" in ua_l and "chrome/" not in ua_l:
        browser = "Safari"
    elif "curl/" in ua_l:
        browser = "curl"
    elif "python-httpx" in ua_l or "python-requests" in ua_l:
        browser = "Python HTTP Client"

    os_name = None
    if "windows nt" in ua_l:
        os_name = "Windows"
    elif "android" in ua_l:
        os_name = "Android"
    elif "iphone" in ua_l or "ipad" in ua_l:
        os_name = "iOS"
    elif "mac os x" in ua_l or "macintosh" in ua_l:
        os_name = "macOS"
    elif "linux" in ua_l:
        os_name = "Linux"

    if browser and os_name:
        return f"{browser} on {os_name}"
    if browser:
        return browser
    if os_name:
        return f"Browser on {os_name}"
    return "Unknown"


class MfaResetService:
    # ── Token Builders ────────────────────────────────────────────────────────

    @staticmethod
    def _audience_for_identity(identity_type: str, user: Optional[User] = None, portal: Optional[str] = None) -> str:
        if identity_type == "master_admin":
            return settings.JWT_AUDIENCE_PLATFORM
        if portal == "company" or (user and user.role == UserRole.GLOBAL_ADMIN):
            return settings.JWT_AUDIENCE_COMPANY
        return settings.JWT_AUDIENCE_APP

    @classmethod
    def issue_reset_session_token(
        cls,
        identity_type: str,
        identity: Union[User, MasterAdmin],
        portal: Optional[str] = None,
    ) -> str:
        if identity_type == "master_admin":
            claims = {
                "sub": identity.email,
                "master_admin_id": identity.id,
                "identity_type": "master_admin",
                "role": "MASTER_ADMIN",
                "token_type": "mfa_reset_session",
                "token_version": identity.token_version,
                "jti": secrets.token_hex(16),
            }
            aud = settings.JWT_AUDIENCE_PLATFORM
        else:
            claims = {
                "sub": identity.email,
                "uid": identity.id,
                "user_id": identity.id,
                "company_id": identity.company_id,
                "branch_id": identity.branch_id,
                "tenant_id": identity.branch_id,
                "role": identity.role.value if hasattr(identity.role, "value") else str(identity.role),
                "identity_type": "user",
                "token_type": "mfa_reset_session",
                "token_version": identity.token_version,
                "jti": secrets.token_hex(16),
            }
            aud = cls._audience_for_identity("user", user=identity, portal=portal)

        return create_access_token(
            data=claims,
            expires_delta=timedelta(minutes=settings.MFA_PENDING_TOKEN_EXPIRE_MINUTES),
            audience=aud,
        )

    @classmethod
    def issue_reset_enrollment_token(
        cls,
        identity_type: str,
        identity: Union[User, MasterAdmin],
        reset_request_id: int,
        portal: Optional[str] = None,
    ) -> Tuple[str, str]:
        if identity_type == "master_admin":
            claims = {
                "sub": identity.email,
                "master_admin_id": identity.id,
                "identity_type": "master_admin",
                "role": "MASTER_ADMIN",
                "token_type": "mfa_enrollment_required",
                "reset_request_id": reset_request_id,
                "token_version": identity.token_version,
                "jti": secrets.token_hex(16),
            }
            aud = settings.JWT_AUDIENCE_PLATFORM
            resolved_portal = "platform"
        else:
            role_val = identity.role.value if hasattr(identity.role, "value") else str(identity.role)
            resolved_portal = "company" if role_val == "GLOBAL_ADMIN" else (portal or "app")
            claims = {
                "sub": identity.email,
                "uid": identity.id,
                "user_id": identity.id,
                "company_id": identity.company_id,
                "branch_id": identity.branch_id,
                "tenant_id": identity.branch_id,
                "role": role_val,
                "identity_type": "user",
                "token_type": "mfa_enrollment_required",
                "reset_request_id": reset_request_id,
                "token_version": identity.token_version,
                "jti": secrets.token_hex(16),
            }
            aud = cls._audience_for_identity("user", user=identity, portal=resolved_portal)

        tok = create_access_token(
            data=claims,
            expires_delta=timedelta(minutes=settings.MFA_PENDING_TOKEN_EXPIRE_MINUTES),
            audience=aud,
        )
        return tok, resolved_portal

    # ── Hierarchy & Active Role / Scope Resolution ────────────────────────────

    @staticmethod
    def resolve_user_active_roles_and_branches(
        db: Session,
        user: User,
    ) -> Tuple[Set[str], str, Set[int], Set[int]]:
        """
        Resolve active effective roles and branch scopes for a user.
        Ignores role assignments pointing to inactive branches or inactive/suspended users.
        Returns: (active_roles, highest_tier, all_active_branch_ids, admin_branch_ids)
        """
        if user.status != AccountStatus.ACTIVE:
            return set(), "INACTIVE", set(), set()

        company = db.query(Company).filter(Company.id == user.company_id).first()
        if not company or company.status != CompanyStatus.ACTIVE:
            return set(), "INACTIVE", set(), set()

        active_branches_map: Dict[int, Branch] = {
            b.id: b
            for b in db.query(Branch)
            .filter(Branch.company_id == user.company_id, Branch.status == "active")
            .all()
        }

        active_roles: Set[str] = set()
        all_branch_ids: Set[int] = set()
        admin_branch_ids: Set[int] = set()

        primary_role = user.role.value if hasattr(user.role, "value") else str(user.role)
        db_assignments = (
            db.query(UserRoleAssignment)
            .filter(UserRoleAssignment.user_id == user.id)
            .all()
        )

        if user.branch_id and user.branch_id in active_branches_map:
            all_branch_ids.add(user.branch_id)
            if primary_role == "ADMIN":
                admin_branch_ids.add(user.branch_id)

        if db_assignments:
            for a in db_assignments:
                if a.scope_type == "company":
                    if a.scope_id == user.company_id:
                        active_roles.add(a.role)
                elif a.scope_type == "branch":
                    if a.scope_id in active_branches_map:
                        active_roles.add(a.role)
                        all_branch_ids.add(int(a.scope_id))
                        if a.role == "ADMIN":
                            admin_branch_ids.add(int(a.scope_id))
            # Always preserve primary role if global/branch role matches active scope
            if primary_role == "GLOBAL_ADMIN":
                active_roles.add("GLOBAL_ADMIN")
            elif primary_role == "ADMIN" and user.branch_id in active_branches_map:
                active_roles.add("ADMIN")
            elif primary_role in ("STAFF", "UPLOADER") and user.branch_id in active_branches_map and not active_roles:
                active_roles.add(primary_role)
        else:
            if primary_role == "GLOBAL_ADMIN" or user.branch_id in active_branches_map:
                active_roles.add(primary_role)

        if not active_roles:
            active_roles.add(primary_role)

        highest_tier = primary_role
        best_rank = -1
        for r in active_roles:
            rank = TIER_ORDER.get(r, 0)
            if rank > best_rank:
                best_rank = rank
                highest_tier = r

        return active_roles, highest_tier, all_branch_ids, admin_branch_ids

    @classmethod
    def get_initial_approver_tier(cls, highest_tier: str) -> str:
        if highest_tier in ("STAFF", "UPLOADER"):
            return "BRANCH_ADMIN"
        if highest_tier == "ADMIN":
            return "COMPANY_ADMIN"
        return "MASTER_ADMIN"

    @classmethod
    def get_eligible_approvers_for_tier(
        cls,
        db: Session,
        tier: str,
        requester_identity_type: str,
        requester_id: int,
        company_id: Optional[int],
        requester_branch_ids: Set[int],
    ) -> List[Dict[str, Any]]:
        """
        Return list of active eligible approver recipients ({identity_type, id, email, name})
        for the given organizational tier, strictly excluding the requester.
        """
        recipients: List[Dict[str, Any]] = []

        if tier == "MASTER_ADMIN":
            q = db.query(MasterAdmin).filter(MasterAdmin.status == AccountStatus.ACTIVE)
            if requester_identity_type == "master_admin":
                q = q.filter(MasterAdmin.id != requester_id)
            for ma in q.all():
                recipients.append({
                    "identity_type": "master_admin",
                    "id": ma.id,
                    "email": ma.email,
                    "name": ma.name,
                })
            return recipients

        if not company_id:
            return []

        company = db.query(Company).filter(Company.id == company_id).first()
        if not company or company.status != CompanyStatus.ACTIVE:
            return []

        candidates = (
            db.query(User)
            .filter(User.company_id == company_id, User.status == AccountStatus.ACTIVE)
            .all()
        )

        for cand in candidates:
            if requester_identity_type == "user" and cand.id == requester_id:
                continue
            cand_roles, _, _, cand_admin_branches = cls.resolve_user_active_roles_and_branches(db, cand)
            if tier == "COMPANY_ADMIN" and "GLOBAL_ADMIN" in cand_roles:
                recipients.append({
                    "identity_type": "user",
                    "id": cand.id,
                    "email": cand.email,
                    "name": cand.name,
                })
            elif tier == "BRANCH_ADMIN" and "ADMIN" in cand_roles:
                if requester_branch_ids & cand_admin_branches:
                    recipients.append({
                        "identity_type": "user",
                        "id": cand.id,
                        "email": cand.email,
                        "name": cand.name,
                    })

        return recipients

    @classmethod
    def resolve_initial_routing(
        cls,
        db: Session,
        requester_identity_type: str,
        requester_id: int,
        highest_tier: str,
        company_id: Optional[int],
        requester_branch_ids: Set[int],
    ) -> Tuple[str, str, List[Dict[str, Any]], bool]:
        """
        Determine (initial_tier, effective_tier, recipients, auto_escalated_flag).
        If no active eligible approver exists at the immediate tier, walks up the
        hierarchy until eligible approvers are found.
        """
        initial_tier = cls.get_initial_approver_tier(highest_tier)
        check_tier = initial_tier
        auto_escalated = False

        while True:
            recipients = cls.get_eligible_approvers_for_tier(
                db=db,
                tier=check_tier,
                requester_identity_type=requester_identity_type,
                requester_id=requester_id,
                company_id=company_id,
                requester_branch_ids=requester_branch_ids,
            )
            if recipients:
                return initial_tier, check_tier, recipients, auto_escalated
            next_tier = APPROVER_TIER_NEXT.get(check_tier)
            if not next_tier:
                # Reached MASTER_ADMIN with 0 eligible peer Master Admins (sole Master Admin edge case)
                return initial_tier, check_tier, [], auto_escalated
            check_tier = next_tier
            auto_escalated = True

    @classmethod
    def can_admin_decide_request(
        cls,
        db: Session,
        actor_type: str,
        actor: Union[User, MasterAdmin],
        req: MfaResetRequest,
    ) -> Tuple[bool, str, str]:
        """
        Authoritative server-side scope and hierarchy check.
        Returns (allowed: bool, actor_role_label: str, actor_scope_label: str).
        """
        if actor.status != AccountStatus.ACTIVE:
            return False, "INACTIVE", ""

        # Strict non-self enforcement
        if actor_type == req.identity_type:
            target_id = req.master_admin_id if req.identity_type == "master_admin" else req.user_id
            if actor.id == target_id:
                return False, "SELF_DENIED", ""

        if actor_type == "master_admin":
            return True, "MASTER_ADMIN", "platform"

        # Tenant admin checks
        if req.identity_type != "user" or req.company_id != actor.company_id:
            return False, "CROSS_TENANT_DENIED", ""

        caller_roles, caller_highest, _, caller_admin_branches = cls.resolve_user_active_roles_and_branches(db, actor)
        if not caller_roles:
            return False, "INACTIVE", ""

        target_user = db.query(User).filter(User.id == req.user_id).first()
        if not target_user:
            return False, "NOT_FOUND", ""

        # Evaluate target's highest active tier dynamically (fallback to snapshot if currently deactivated/empty)
        target_roles, target_highest, target_branches, _ = cls.resolve_user_active_roles_and_branches(db, target_user)
        effective_target_tier = target_highest if target_highest != "INACTIVE" else req.requester_highest_tier
        if effective_target_tier in ("MASTER_ADMIN", "GLOBAL_ADMIN") or "GLOBAL_ADMIN" in target_roles:
            return False, caller_highest, f"company:{actor.company_id}"

        if "GLOBAL_ADMIN" in caller_roles:
            # Company Admin can decide requests for Branch Admins, Staff, and Uploaders in own company
            return True, "GLOBAL_ADMIN", f"company:{actor.company_id}"

        if "ADMIN" in caller_roles:
            # Branch Admin can ONLY decide requests for Staff / Uploaders in overlapping active branch scope
            if effective_target_tier == "ADMIN" or "ADMIN" in target_roles:
                return False, "ADMIN", ""
            eff_target_branches = target_branches or ({req.branch_id} if req.branch_id else set())
            overlap = sorted(caller_admin_branches & eff_target_branches)
            if not overlap:
                return False, "ADMIN", ""
            return True, "ADMIN", f"branches:{','.join(str(b) for b in overlap)}"

        return False, caller_highest, ""

    # ── Last Successful Login Context ─────────────────────────────────────────

    @staticmethod
    def get_last_login_context(
        db: Session,
        identity_type: str,
        identity_id: int,
    ) -> Dict[str, Any]:
        """Derive last successful login details from existing AuditLog and UserSession tables."""
        actor_type_val = ActorType.MASTER_ADMIN.value if identity_type == "master_admin" else ActorType.COMPANY_USER.value
        log_row = (
            db.query(AuditLog)
            .filter(
                AuditLog.action == AUTH_LOGIN_SUCCESS,
                AuditLog.actor_type == actor_type_val,
                AuditLog.actor_id == identity_id,
            )
            .order_by(AuditLog.occurred_at.desc(), AuditLog.id.desc())
            .first()
        )
        if log_row:
            return {
                "last_login_at": log_row.occurred_at,
                "last_login_ip": log_row.ip,
                "last_login_device": parse_device_info(log_row.user_agent),
                "last_login_user_agent": log_row.user_agent,
            }

        sess_q = db.query(UserSession).filter(UserSession.identity_type == identity_type)
        if identity_type == "master_admin":
            sess_q = sess_q.filter(UserSession.master_admin_id == identity_id)
        else:
            sess_q = sess_q.filter(UserSession.user_id == identity_id)
        sess_row = sess_q.order_by(UserSession.created_at.desc(), UserSession.id.desc()).first()
        if sess_row:
            return {
                "last_login_at": sess_row.created_at,
                "last_login_ip": sess_row.ip_address,
                "last_login_device": parse_device_info(sess_row.user_agent),
                "last_login_user_agent": sess_row.user_agent,
            }

        if identity_type == "master_admin":
            ma = db.query(MasterAdmin).filter(MasterAdmin.id == identity_id).first()
            if ma and ma.last_login_at:
                return {
                    "last_login_at": ma.last_login_at,
                    "last_login_ip": None,
                    "last_login_device": None,
                    "last_login_user_agent": None,
                }

        return {
            "last_login_at": None,
            "last_login_ip": None,
            "last_login_device": None,
            "last_login_user_agent": None,
        }

    # ── Lazy Window Expiry & Pre-MFA Login State Evaluation ───────────────────

    @staticmethod
    def _expire_request_window(db: Session, req: MfaResetRequest, now: datetime) -> None:
        """Transition an expired APPROVED or EMAIL_VERIFIED request to EXPIRED safely."""
        req.status = "EXPIRED"
        db.query(MfaResetVerificationToken).filter(
            MfaResetVerificationToken.reset_request_id == req.id,
            MfaResetVerificationToken.used_at.is_(None),
            MfaResetVerificationToken.revoked_at.is_(None),
        ).update({"revoked_at": now}, synchronize_session=False)

        NotificationOutboxService.wipe_sensitive_context_for_request(
            db, req.id, cancel_pending_verification_emails=True
        )
        audit.record(
            db=db,
            action=AUTH_MFA_RESET_REQUEST_WINDOW_EXPIRED,
            actor_type=ActorType.SYSTEM,
            company_id=req.company_id,
            branch_id=req.branch_id,
            object_type=ObjectType.MFA_RESET_REQUEST.value,
            object_id=str(req.id),
            metadata={
                "mfa_reset_request_id": req.id,
                "enrollment_window_expires_at": (
                    req.enrollment_window_expires_at.isoformat() if req.enrollment_window_expires_at else None
                ),
            },
        )

    @classmethod
    def _expire_stale_for_identity(
        cls,
        db: Session,
        identity_type: str,
        identity_id: int,
    ) -> Optional[MfaResetRequest]:
        """
        Inspect and lazily expire any stale PENDING or APPROVED/EMAIL_VERIFIED row for this identity.
        Returns the active request if one still exists, else None.
        """
        now = datetime.utcnow()
        q = db.query(MfaResetRequest).filter(
            MfaResetRequest.identity_type == identity_type,
            MfaResetRequest.status.in_(ACTIVE_RESET_STATUSES),
        )
        if identity_type == "master_admin":
            q = q.filter(MfaResetRequest.master_admin_id == identity_id)
        else:
            q = q.filter(MfaResetRequest.user_id == identity_id)

        active_req = q.with_for_update().first()
        if not active_req:
            return None

        if active_req.status == "PENDING" and active_req.expires_at <= now:
            active_req.status = "EXPIRED"
            audit.record(
                db=db,
                action=AUTH_MFA_RESET_REQUEST_EXPIRED,
                actor_type=ActorType.SYSTEM,
                company_id=active_req.company_id,
                branch_id=active_req.branch_id,
                object_type=ObjectType.MFA_RESET_REQUEST.value,
                object_id=str(active_req.id),
                metadata={
                    "mfa_reset_request_id": active_req.id,
                    "expires_at": active_req.expires_at.isoformat(),
                },
            )
            db.commit()
            return None

        if active_req.status in ("APPROVED", "EMAIL_VERIFIED") and (
            active_req.enrollment_window_expires_at is None or active_req.enrollment_window_expires_at <= now
        ):
            cls._expire_request_window(db, active_req, now)
            db.commit()
            return None

        return active_req

    @classmethod
    def get_latest_request_for_identity(
        cls,
        db: Session,
        identity_type: str,
        identity_id: int,
    ) -> Optional[MfaResetRequest]:
        q = db.query(MfaResetRequest).filter(MfaResetRequest.identity_type == identity_type)
        if identity_type == "master_admin":
            q = q.filter(MfaResetRequest.master_admin_id == identity_id)
        else:
            q = q.filter(MfaResetRequest.user_id == identity_id)
        return q.order_by(MfaResetRequest.created_at.desc(), MfaResetRequest.id.desc()).first()

    @classmethod
    def get_status_for_identity(
        cls,
        db: Session,
        identity_type: str,
        identity: Union[User, MasterAdmin],
    ) -> Dict[str, Any]:
        """Compute clean status summary for the caller's own MFA reset workflow."""
        now = datetime.utcnow()
        active_req = cls._expire_stale_for_identity(db, identity_type, identity.id)
        latest = active_req or cls.get_latest_request_for_identity(db, identity_type, identity.id)

        mfa_reset_required = bool(getattr(identity, "mfa_reset_required", False))
        sole_break_glass = False
        if identity_type == "master_admin":
            other_active = (
                db.query(MasterAdmin.id)
                .filter(MasterAdmin.status == AccountStatus.ACTIVE, MasterAdmin.id != identity.id)
                .count()
            )
            sole_break_glass = other_active == 0

        cooldown_active = False
        cooldown_until = None
        if not active_req and latest and latest.status == "DENIED" and latest.cooldown_until and latest.cooldown_until > now:
            cooldown_active = True
            cooldown_until = latest.cooldown_until

        can_submit = (active_req is None) and (not cooldown_active)

        can_resend = False
        resend_available_at = None
        if active_req and active_req.status == "APPROVED":
            under_limit = (active_req.resend_count or 0) < settings.MFA_RESET_MAX_RESENDS_PER_WINDOW
            within_window = bool(active_req.enrollment_window_expires_at and active_req.enrollment_window_expires_at > now)
            if under_limit and within_window:
                if active_req.last_resend_at:
                    next_ok = active_req.last_resend_at + timedelta(seconds=settings.MFA_RESET_RESEND_COOLDOWN_SECONDS)
                    if now >= next_ok:
                        can_resend = True
                    else:
                        resend_available_at = next_ok
                else:
                    can_resend = True

        mfa_reset_state = None
        if mfa_reset_required:
            if active_req and active_req.status == "PENDING":
                mfa_reset_state = "pending_approval"
            elif active_req and active_req.status == "APPROVED":
                mfa_reset_state = "awaiting_email_verification"
            elif active_req and active_req.status == "EMAIL_VERIFIED":
                mfa_reset_state = "ready_for_enrollment"
            elif cooldown_active:
                mfa_reset_state = "denied_cooldown"
            else:
                mfa_reset_state = "window_expired"
        elif active_req and active_req.status == "PENDING":
            mfa_reset_state = "pending_approval"

        return {
            "has_request": latest is not None,
            "request_id": latest.id if latest else None,
            "status": latest.status if latest else None,
            "mfa_reset_required": mfa_reset_required,
            "mfa_reset_state": mfa_reset_state,
            "created_at": latest.created_at if latest else None,
            "expires_at": latest.expires_at if latest else None,
            "enrollment_window_expires_at": latest.enrollment_window_expires_at if latest else None,
            "cooldown_until": cooldown_until,
            "can_submit_new_request": can_submit,
            "can_resend_email": can_resend,
            "resend_available_at": resend_available_at,
            "decision_note": latest.decision_note if (latest and latest.status == "DENIED") else None,
            "sole_master_admin_break_glass_required": sole_break_glass,
        }

    # ── Phase 2: Request Creation ─────────────────────────────────────────────

    @classmethod
    def create_request(
        cls,
        db: Session,
        identity_type: str,
        identity: Union[User, MasterAdmin],
        reason: str,
        client_ip: Optional[str],
        user_agent: Optional[str],
    ) -> Dict[str, Any]:
        """
        Submit an administrator-approved MFA reset request from a verified pre-MFA session.
        Serializes per-account concurrency with SELECT ... FOR UPDATE and partial unique indexes.
        """
        cleaned_reason = sanitize_reason_text(reason)
        now = datetime.utcnow()

        # Lock identity row to serialize concurrent submissions per user / Master Admin
        if identity_type == "master_admin":
            locked_identity = (
                db.query(MasterAdmin)
                .filter(MasterAdmin.id == identity.id)
                .with_for_update()
                .first()
            )
            if not locked_identity or locked_identity.status != AccountStatus.ACTIVE:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator account is inactive.")
            company_id = None
            branch_id = None
            requester_role = "MASTER_ADMIN"
            highest_tier = "MASTER_ADMIN"
            branch_ids: Set[int] = set()
            company_name = "Platform"
            branch_name = None
        else:
            locked_identity = (
                db.query(User)
                .filter(User.id == identity.id)
                .with_for_update()
                .first()
            )
            if not locked_identity or locked_identity.status != AccountStatus.ACTIVE:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User account is inactive.")
            company = db.query(Company).filter(Company.id == locked_identity.company_id).first()
            if not company or company.status != CompanyStatus.ACTIVE:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Company account is suspended.")
            company_id = locked_identity.company_id
            branch_id = locked_identity.branch_id
            company_name = company.name
            br = db.query(Branch).filter(Branch.id == branch_id).first() if branch_id else None
            branch_name = br.name if br else None
            active_roles, highest_tier, branch_ids, _ = cls.resolve_user_active_roles_and_branches(db, locked_identity)
            requester_role = locked_identity.role.value if hasattr(locked_identity.role, "value") else str(locked_identity.role)

        # Lazily expire stale requests first
        active_req = cls._expire_stale_for_identity(db, identity_type, locked_identity.id)
        if active_req:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An active MFA reset workflow is already in progress for your account.",
            )

        # Enforce denial cooldown
        latest_denied = (
            db.query(MfaResetRequest)
            .filter(
                MfaResetRequest.identity_type == identity_type,
                MfaResetRequest.master_admin_id == locked_identity.id
                if identity_type == "master_admin"
                else MfaResetRequest.user_id == locked_identity.id,
                MfaResetRequest.status == "DENIED",
                MfaResetRequest.cooldown_until.isnot(None),
                MfaResetRequest.cooldown_until > now,
            )
            .order_by(MfaResetRequest.decided_at.desc())
            .first()
        )
        if latest_denied:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"A previous MFA reset request was denied. "
                    f"You may submit a new request after {latest_denied.cooldown_until.strftime('%Y-%m-%d %H:%M')} UTC."
                ),
            )

        # Resolve initial approver tier & missing-approver auto-routing
        initial_tier, effective_tier, recipients, auto_escalated = cls.resolve_initial_routing(
            db=db,
            requester_identity_type=identity_type,
            requester_id=locked_identity.id,
            highest_tier=highest_tier,
            company_id=company_id,
            requester_branch_ids=branch_ids,
        )
        sole_break_glass = (identity_type == "master_admin" and not recipients)

        expires_at = now + timedelta(hours=settings.MFA_RESET_PENDING_EXPIRY_HOURS)
        device_info = parse_device_info(user_agent)

        req = MfaResetRequest(
            identity_type=identity_type,
            user_id=locked_identity.id if identity_type == "user" else None,
            master_admin_id=locked_identity.id if identity_type == "master_admin" else None,
            company_id=company_id,
            branch_id=branch_id,
            requester_role=requester_role,
            requester_highest_tier=highest_tier,
            source="user_request",
            reason=cleaned_reason,
            status="PENDING",
            request_ip=client_ip[:64] if client_ip else None,
            request_user_agent=user_agent[:512] if user_agent else None,
            request_device_info=device_info,
            created_at=now,
            expires_at=expires_at,
            initial_approver_tier=initial_tier,
            current_escalation_tier=effective_tier,
            escalated_at=now if auto_escalated else None,
            escalation_level_count=1 if auto_escalated else 0,
        )

        try:
            db.add(req)
            db.flush()
        except IntegrityError:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An active MFA reset workflow is already in progress for your account.",
            )

        portal_review_path = (
            "/admin?tab=mfa_resets"
            if effective_tier == "MASTER_ADMIN"
            else ("/company/users?tab=mfa_resets" if effective_tier == "COMPANY_ADMIN" else "/branch/users?tab=mfa_resets")
        )

        outbox_ids: List[int] = []
        for rec in recipients:
            outbox_row = NotificationOutboxService.enqueue_email(
                db=db,
                dedupe_key=f"mfa_reset:{req.id}:initial:{effective_tier}:{rec['identity_type']}:{rec['id']}",
                event_type=AUTH_MFA_RESET_REQUEST_CREATED,
                recipient_email=rec["email"],
                template_key="mfa_reset_requested",
                template_vars={
                    "mfa_reset_request_id": req.id,
                    "requester_name": locked_identity.name,
                    "requester_email": locked_identity.email,
                    "requester_role": highest_tier,
                    "company_name": company_name,
                    "branch_name": branch_name or "",
                    "portal_review_path": portal_review_path,
                },
                sensitive_payload=None,
                related_object_type="mfa_reset_request",
                related_object_id=str(req.id),
            )
            outbox_ids.append(outbox_row.id)

        audit.record(
            db=db,
            action=AUTH_MFA_RESET_REQUEST_CREATED,
            actor_type=ActorType.MASTER_ADMIN if identity_type == "master_admin" else ActorType.COMPANY_USER,
            actor_id=locked_identity.id,
            company_id=company_id,
            branch_id=branch_id,
            object_type=ObjectType.MFA_RESET_REQUEST.value,
            object_id=str(req.id),
            ip=client_ip,
            user_agent=user_agent,
            metadata={
                "mfa_reset_request_id": req.id,
                "email": locked_identity.email,
                "role": requester_role,
                "requester_highest_tier": highest_tier,
                "initial_approver_tier": initial_tier,
                "escalation_tier": effective_tier,
                "auto_escalated_no_approver": auto_escalated,
                "reason": cleaned_reason,
                "expires_at": expires_at.isoformat(),
            },
        )
        db.commit()

        # Dispatch immediate notifications outside transaction lock cleanly
        if outbox_ids:
            try:
                NotificationOutboxService.dispatch_due_notifications(db, outbox_ids=outbox_ids)
            except Exception:
                logger.warning("Post-commit notification dispatch deferred to worker for req_id=%s", req.id)

        return {
            "message": (
                "MFA reset request recorded. Because you are the only active Master Admin, "
                "use the restricted server-side break-glass CLI recovery procedure."
                if sole_break_glass
                else "Your MFA reset request has been submitted for administrator review."
            ),
            "request_id": req.id,
            "status": req.status,
            "expires_at": req.expires_at,
            "initial_approver_tier": req.initial_approver_tier,
            "current_escalation_tier": req.current_escalation_tier,
            "sole_master_admin_break_glass_required": sole_break_glass,
        }

    # ── Phase 4: Admin Listing & Details ──────────────────────────────────────

    @classmethod
    def _serialize_request_item(
        cls,
        db: Session,
        req: MfaResetRequest,
        can_decide: bool,
        include_detail: bool = False,
        caller_mfa_enrolled: bool = True,
    ) -> Dict[str, Any]:
        if req.identity_type == "master_admin":
            requester = db.query(MasterAdmin).filter(MasterAdmin.id == req.master_admin_id).first()
            company_name = "Platform"
            branch_name = None
        else:
            requester = db.query(User).filter(User.id == req.user_id).first()
            comp = db.query(Company).filter(Company.id == req.company_id).first() if req.company_id else None
            br = db.query(Branch).filter(Branch.id == req.branch_id).first() if req.branch_id else None
            company_name = comp.name if comp else None
            branch_name = br.name if br else None

        decider_name = None
        if req.decided_by_type == "system_break_glass":
            decider_name = "System Break-Glass CLI"
        elif req.decided_by_master_admin_id:
            ma = db.query(MasterAdmin).filter(MasterAdmin.id == req.decided_by_master_admin_id).first()
            decider_name = ma.name if ma else None
        elif req.decided_by_user_id:
            u = db.query(User).filter(User.id == req.decided_by_user_id).first()
            decider_name = u.name if u else None

        item = {
            "id": req.id,
            "identity_type": req.identity_type,
            "requester_name": requester.name if requester else "Unknown",
            "requester_email": requester.email if requester else "Unknown",
            "requester_role": req.requester_role,
            "requester_highest_tier": req.requester_highest_tier,
            "company_id": req.company_id,
            "company_name": company_name,
            "branch_id": req.branch_id,
            "branch_name": branch_name,
            "reason": req.reason,
            "status": req.status,
            "source": req.source,
            "created_at": req.created_at,
            "expires_at": req.expires_at,
            "initial_approver_tier": req.initial_approver_tier,
            "current_escalation_tier": req.current_escalation_tier,
            "escalation_level_count": req.escalation_level_count,
            "escalated_at": req.escalated_at,
            "request_ip": req.request_ip,
            "request_device_info": req.request_device_info or parse_device_info(req.request_user_agent),
            "approximate_location": APPROX_LOCATION_UNAVAILABLE,
            "decided_by_name": decider_name,
            "decided_by_role": req.decided_by_role,
            "decided_by_scope": req.decided_by_scope,
            "decided_at": req.decided_at,
            "decision_note": req.decision_note,
            "identity_verified_confirmed": req.identity_verified_confirmed,
            "cooldown_until": req.cooldown_until,
            "enrollment_window_expires_at": req.enrollment_window_expires_at,
            "email_verified_at": req.email_verified_at,
            "completed_at": req.completed_at,
            "can_decide": can_decide and req.status == "PENDING",
        }
        if include_detail:
            target_id = req.master_admin_id if req.identity_type == "master_admin" else req.user_id
            last_login_info = cls.get_last_login_context(db, req.identity_type, target_id) if target_id else None
            item["request_user_agent"] = req.request_user_agent
            item["decision_ip"] = req.decision_ip
            item["admin_mfa_verified_at"] = req.admin_mfa_verified_at
            item["last_login_info"] = last_login_info
            item["caller_mfa_enrolled"] = caller_mfa_enrolled
        return item

    @classmethod
    def _is_visible_to_admin(
        cls,
        db: Session,
        actor_type: str,
        actor: Union[User, MasterAdmin],
        req: MfaResetRequest,
    ) -> Tuple[bool, bool]:
        """Return (visible, can_decide)."""
        allowed, _, _ = cls.can_admin_decide_request(db, actor_type, actor, req)
        if actor_type == "master_admin":
            # Master Admin can view own request status in list only read-only or peer requests; can_decide=False on self
            if req.identity_type == "master_admin" and req.master_admin_id == actor.id:
                return True, False
            return True, allowed
        return allowed, allowed

    @classmethod
    def list_requests_for_admin(
        cls,
        db: Session,
        actor_type: str,
        actor: Union[User, MasterAdmin],
        status_filter: Optional[str] = None,
    ) -> Dict[str, Any]:
        # Expire stale pending/window items passively so UI status is always accurate
        cls.expire_stale_requests(db)

        q = db.query(MfaResetRequest)
        if actor_type == "user":
            q = q.filter(
                MfaResetRequest.identity_type == "user",
                MfaResetRequest.company_id == actor.company_id,
            )
        if status_filter and status_filter.upper() != "ALL":
            normalized = status_filter.upper()
            if normalized == "ACTIVE":
                q = q.filter(MfaResetRequest.status.in_(ACTIVE_RESET_STATUSES))
            elif normalized == "HISTORY":
                q = q.filter(MfaResetRequest.status.in_(("APPROVED", "EMAIL_VERIFIED", "DENIED", "EXPIRED", "RESET_COMPLETED", "RESET_FAILED")))
            else:
                q = q.filter(MfaResetRequest.status == normalized)

        rows = q.order_by(MfaResetRequest.created_at.desc(), MfaResetRequest.id.desc()).all()
        items = []
        for req in rows:
            visible, can_decide = cls._is_visible_to_admin(db, actor_type, actor, req)
            if visible:
                items.append(cls._serialize_request_item(db, req, can_decide=can_decide, include_detail=False))

        caller_mfa_enrolled = MfaService.is_mfa_enabled(db, actor_type, actor.id)
        return {
            "items": items,
            "caller_mfa_enrolled": caller_mfa_enrolled,
        }

    @classmethod
    def get_request_detail_for_admin(
        cls,
        db: Session,
        actor_type: str,
        actor: Union[User, MasterAdmin],
        request_id: int,
    ) -> Dict[str, Any]:
        cls.expire_stale_requests(db)
        req = db.query(MfaResetRequest).filter(MfaResetRequest.id == request_id).first()
        if not req:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MFA reset request not found.")
        visible, can_decide = cls._is_visible_to_admin(db, actor_type, actor, req)
        if not visible:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission denied for this MFA reset request.")
        caller_mfa_enrolled = MfaService.is_mfa_enabled(db, actor_type, actor.id)
        return cls._serialize_request_item(
            db, req, can_decide=can_decide, include_detail=True, caller_mfa_enrolled=caller_mfa_enrolled
        )

    # ── Phase 4 & 5: Admin Approval / Denial ──────────────────────────────────

    @classmethod
    def approve_request(
        cls,
        db: Session,
        actor_type: str,
        actor: Union[User, MasterAdmin],
        request_id: int,
        totp_code: str,
        identity_verified_confirmed: bool,
        admin_note: Optional[str],
        client_ip: Optional[str],
        user_agent: Optional[str],
    ) -> Dict[str, Any]:
        if not MfaService.is_mfa_enabled(db, actor_type, actor.id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You must enroll MFA on your own administrator account before approving MFA reset requests.",
            )

        if not identity_verified_confirmed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You must confirm independent identity verification before approving an MFA reset.",
            )

        cleaned_note = sanitize_optional_note(admin_note)
        now = datetime.utcnow()

        req = (
            db.query(MfaResetRequest)
            .filter(MfaResetRequest.id == request_id)
            .with_for_update()
            .first()
        )
        if not req:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MFA reset request not found.")

        allowed, actor_role, actor_scope = cls.can_admin_decide_request(db, actor_type, actor, req)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Permission denied: You are not authorized to approve this MFA reset request.",
            )

        if req.status != "PENDING":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot approve request: current status is '{req.status}'.",
            )

        if req.expires_at <= now:
            req.status = "EXPIRED"
            audit.record(
                db=db,
                action=AUTH_MFA_RESET_REQUEST_EXPIRED,
                actor_type=ActorType.SYSTEM,
                company_id=req.company_id,
                branch_id=req.branch_id,
                object_type=ObjectType.MFA_RESET_REQUEST.value,
                object_id=str(req.id),
                metadata={"mfa_reset_request_id": req.id, "expires_at": req.expires_at.isoformat()},
            )
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This MFA reset request has expired and can no longer be approved.",
            )

        # Verify fresh MFA from approving administrator
        rate_limit_service.check_lockout(actor)
        totp_ok, totp_err = MfaService.verify_totp_code(db, actor_type, actor.id, totp_code, auto_commit=False)
        if not totp_ok:
            db.rollback()
            rate_limit_service.record_failed_attempt(db, actor)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=totp_err or "Fresh administrator MFA verification failed.",
            )

        target_id = req.master_admin_id if req.identity_type == "master_admin" else req.user_id
        if req.identity_type == "master_admin":
            target_identity = db.query(MasterAdmin).filter(MasterAdmin.id == target_id).with_for_update().first()
        else:
            target_identity = db.query(User).filter(User.id == target_id).with_for_update().first()

        if not target_identity or target_identity.status != AccountStatus.ACTIVE:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Target account is no longer active.")

        # Invalidate old TOTP + recovery codes + active sessions + increment token_version
        MfaService.reset_mfa_by_admin(db, req.identity_type, target_id, auto_commit=False)
        target_identity.mfa_reset_required = True

        window_expires_at = now + timedelta(hours=settings.MFA_RESET_ENROLLMENT_WINDOW_HOURS)
        req.status = "APPROVED"
        req.decided_by_type = actor_type
        req.decided_by_user_id = actor.id if actor_type == "user" else None
        req.decided_by_master_admin_id = actor.id if actor_type == "master_admin" else None
        req.decided_by_role = actor_role
        req.decided_by_scope = actor_scope
        req.decided_at = now
        req.decision_ip = client_ip[:64] if client_ip else None
        req.decision_user_agent = user_agent[:512] if user_agent else None
        req.decision_note = cleaned_note
        req.identity_verified_confirmed = True
        req.admin_mfa_verified_at = now
        req.enrollment_window_expires_at = window_expires_at

        # Issue single-use email verification token bound strictly to this request & registered email
        raw_token = secrets.token_urlsafe(32)
        vtok = MfaResetVerificationToken(
            reset_request_id=req.id,
            token_hash=hash_verification_token(raw_token),
            expires_at=window_expires_at,
            request_ip=client_ip[:64] if client_ip else None,
        )
        db.add(vtok)
        db.flush()

        outbox_row = NotificationOutboxService.enqueue_email(
            db=db,
            dedupe_key=f"mfa_reset:{req.id}:approved:vtok:{vtok.id}",
            event_type=AUTH_MFA_RESET_REQUEST_APPROVED,
            recipient_email=target_identity.email,
            template_key="mfa_reset_approved",
            template_vars={
                "mfa_reset_request_id": req.id,
                "verification_token_id": vtok.id,
                "requester_name": target_identity.name,
                "enrollment_window_expires_at": window_expires_at.strftime("%Y-%m-%d %H:%M"),
            },
            sensitive_payload={"raw_token": raw_token},
            related_object_type="mfa_reset_request",
            related_object_id=str(req.id),
        )
        raw_token = ""  # Do not retain raw token longer than needed

        actor_audit_type = ActorType.MASTER_ADMIN if actor_type == "master_admin" else ActorType.COMPANY_USER
        audit.record(
            db=db,
            action=AUTH_MFA_RESET_REQUEST_APPROVED,
            actor_type=actor_audit_type,
            actor_id=actor.id,
            company_id=req.company_id,
            branch_id=req.branch_id,
            object_type=ObjectType.MFA_RESET_REQUEST.value,
            object_id=str(req.id),
            ip=client_ip,
            user_agent=user_agent,
            metadata={
                "mfa_reset_request_id": req.id,
                "target_user_id": target_id if req.identity_type == "user" else None,
                "target_admin_id": target_id if req.identity_type == "master_admin" else None,
                "email": target_identity.email,
                "approver_id": actor.id,
                "approver_type": actor_type,
                "approver_role": actor_role,
                "approver_scope": actor_scope,
                "identity_verified_confirmed": True,
                "admin_note": cleaned_note,
                "enrollment_window_expires_at": window_expires_at.isoformat(),
            },
        )
        audit.record(
            db=db,
            action=AUTH_MFA_RESET_BY_ADMIN,
            actor_type=actor_audit_type,
            actor_id=actor.id,
            company_id=req.company_id,
            branch_id=req.branch_id,
            object_type=req.identity_type,
            object_id=str(target_id),
            ip=client_ip,
            user_agent=user_agent,
            metadata={
                "mfa_reset_request_id": req.id,
                "email": target_identity.email,
                "approver_role": actor_role,
                "approver_scope": actor_scope,
                "reason": req.reason,
            },
        )
        db.commit()

        # Post-commit dispatch outside transaction locks
        try:
            NotificationOutboxService.dispatch_due_notifications(db, outbox_ids=[outbox_row.id])
        except Exception:
            logger.warning("Post-commit approval email dispatch deferred to worker for req_id=%s", req.id)

        return {
            "message": f"MFA reset approved for {target_identity.email}. A one-time verification email has been queued.",
            "request_id": req.id,
            "status": req.status,
            "enrollment_window_expires_at": req.enrollment_window_expires_at,
        }

    @classmethod
    def deny_request(
        cls,
        db: Session,
        actor_type: str,
        actor: Union[User, MasterAdmin],
        request_id: int,
        denial_note: Optional[str],
        client_ip: Optional[str],
        user_agent: Optional[str],
    ) -> Dict[str, Any]:
        cleaned_note = sanitize_optional_note(denial_note)
        now = datetime.utcnow()

        req = (
            db.query(MfaResetRequest)
            .filter(MfaResetRequest.id == request_id)
            .with_for_update()
            .first()
        )
        if not req:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MFA reset request not found.")

        allowed, actor_role, actor_scope = cls.can_admin_decide_request(db, actor_type, actor, req)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Permission denied: You are not authorized to deny this MFA reset request.",
            )

        if req.status != "PENDING":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot deny request: current status is '{req.status}'.",
            )

        if req.expires_at <= now:
            req.status = "EXPIRED"
            audit.record(
                db=db,
                action=AUTH_MFA_RESET_REQUEST_EXPIRED,
                actor_type=ActorType.SYSTEM,
                company_id=req.company_id,
                branch_id=req.branch_id,
                object_type=ObjectType.MFA_RESET_REQUEST.value,
                object_id=str(req.id),
                metadata={"mfa_reset_request_id": req.id, "expires_at": req.expires_at.isoformat()},
            )
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This MFA reset request has already expired.",
            )

        target_id = req.master_admin_id if req.identity_type == "master_admin" else req.user_id
        target_identity = (
            db.query(MasterAdmin).filter(MasterAdmin.id == target_id).first()
            if req.identity_type == "master_admin"
            else db.query(User).filter(User.id == target_id).first()
        )

        cooldown_until = now + timedelta(hours=settings.MFA_RESET_DENIAL_COOLDOWN_HOURS)
        req.status = "DENIED"
        req.decided_by_type = actor_type
        req.decided_by_user_id = actor.id if actor_type == "user" else None
        req.decided_by_master_admin_id = actor.id if actor_type == "master_admin" else None
        req.decided_by_role = actor_role
        req.decided_by_scope = actor_scope
        req.decided_at = now
        req.decision_ip = client_ip[:64] if client_ip else None
        req.decision_user_agent = user_agent[:512] if user_agent else None
        req.decision_note = cleaned_note
        req.cooldown_until = cooldown_until

        outbox_id = None
        if target_identity:
            outbox_row = NotificationOutboxService.enqueue_email(
                db=db,
                dedupe_key=f"mfa_reset:{req.id}:denied",
                event_type=AUTH_MFA_RESET_REQUEST_DENIED,
                recipient_email=target_identity.email,
                template_key="mfa_reset_denied",
                template_vars={
                    "mfa_reset_request_id": req.id,
                    "requester_name": target_identity.name,
                    "denial_note": cleaned_note or "",
                    "cooldown_until": cooldown_until.strftime("%Y-%m-%d %H:%M"),
                },
                sensitive_payload=None,
                related_object_type="mfa_reset_request",
                related_object_id=str(req.id),
            )
            outbox_id = outbox_row.id

        audit.record(
            db=db,
            action=AUTH_MFA_RESET_REQUEST_DENIED,
            actor_type=ActorType.MASTER_ADMIN if actor_type == "master_admin" else ActorType.COMPANY_USER,
            actor_id=actor.id,
            company_id=req.company_id,
            branch_id=req.branch_id,
            object_type=ObjectType.MFA_RESET_REQUEST.value,
            object_id=str(req.id),
            ip=client_ip,
            user_agent=user_agent,
            metadata={
                "mfa_reset_request_id": req.id,
                "target_user_id": target_id if req.identity_type == "user" else None,
                "target_admin_id": target_id if req.identity_type == "master_admin" else None,
                "email": target_identity.email if target_identity else None,
                "approver_id": actor.id,
                "approver_type": actor_type,
                "approver_role": actor_role,
                "approver_scope": actor_scope,
                "denial_note": cleaned_note,
                "cooldown_until": cooldown_until.isoformat(),
            },
        )
        db.commit()

        if outbox_id:
            try:
                NotificationOutboxService.dispatch_due_notifications(db, outbox_ids=[outbox_id])
            except Exception:
                logger.warning("Post-commit denial email dispatch deferred to worker for req_id=%s", req.id)

        return {
            "message": f"MFA reset request denied. Cooldown active until {cooldown_until.strftime('%Y-%m-%d %H:%M')} UTC.",
            "request_id": req.id,
            "status": req.status,
            "cooldown_until": cooldown_until,
        }

    # ── Phase 5: Email Verification, Resend & Enrollment Completion ───────────

    @classmethod
    def verify_email_and_issue_enrollment_token(
        cls,
        db: Session,
        raw_verification_token: str,
        password: Optional[str],
        pre_auth_identity: Optional[Tuple[str, Union[User, MasterAdmin]]],
        client_ip: Optional[str],
        user_agent: Optional[str],
    ) -> Dict[str, Any]:
        """
        Redeem one-time registered-email token paired with password authentication.
        Transitions APPROVED -> EMAIL_VERIFIED and returns restricted mfa_enrollment_token.
        NEVER creates a normal application session.
        """
        if not raw_verification_token or len(raw_verification_token.strip()) < 16:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid verification link.")

        now = datetime.utcnow()
        token_hash = hash_verification_token(raw_verification_token.strip())

        vtok = (
            db.query(MfaResetVerificationToken)
            .filter(MfaResetVerificationToken.token_hash == token_hash)
            .with_for_update()
            .first()
        )
        if not vtok:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid verification link.")

        req = (
            db.query(MfaResetRequest)
            .filter(MfaResetRequest.id == vtok.reset_request_id)
            .with_for_update()
            .first()
        )
        if not req:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Associated MFA reset request not found.")

        if vtok.used_at is not None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This verification link has already been used.")
        if vtok.revoked_at is not None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This verification link has been revoked.")

        # Check window expiry cleanly before consuming token
        if req.enrollment_window_expires_at is None or req.enrollment_window_expires_at <= now or vtok.expires_at <= now:
            if req.status in ("APPROVED", "EMAIL_VERIFIED"):
                cls._expire_request_window(db, req, now)
                db.commit()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Your 24-hour MFA reset enrollment window has expired. Please sign in and submit a new MFA reset request.",
            )

        if req.status != "APPROVED":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This MFA reset request is no longer awaiting email verification.",
            )

        if req.identity_type == "master_admin":
            identity = db.query(MasterAdmin).filter(MasterAdmin.id == req.master_admin_id).with_for_update().first()
            if not identity or identity.status != AccountStatus.ACTIVE:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator account is inactive.")
        else:
            identity = db.query(User).filter(User.id == req.user_id).with_for_update().first()
            if not identity or identity.status != AccountStatus.ACTIVE:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User account is inactive.")
            company = db.query(Company).filter(Company.id == identity.company_id).first()
            if not company or company.status != CompanyStatus.ACTIVE:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Company account is suspended.")

        # Require password authentication proof (either active password-verified mfa_reset_session or explicit password)
        rate_limit_service.check_lockout(identity)
        password_verified = False
        if pre_auth_identity is not None:
            p_type, p_obj = pre_auth_identity
            if p_type == req.identity_type and p_obj.id == identity.id:
                password_verified = True
            else:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Verification link does not match your authenticated account.",
                )

        if not password_verified:
            if not password:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Password verification is required along with email confirmation before enrolling MFA.",
                )
            if not verify_password(password, identity.password_hash):
                # Do NOT consume the single-use email token on typo; record failed attempt cleanly
                db.rollback()
                rate_limit_service.record_failed_attempt(db, identity)
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect account password.")

        # Consume token & transition APPROVED -> EMAIL_VERIFIED atomically
        vtok.used_at = now
        req.status = "EMAIL_VERIFIED"
        req.email_verified_at = now

        # Revoke any other unused verification tokens and wipe outbox sensitive context
        db.query(MfaResetVerificationToken).filter(
            MfaResetVerificationToken.reset_request_id == req.id,
            MfaResetVerificationToken.id != vtok.id,
            MfaResetVerificationToken.used_at.is_(None),
            MfaResetVerificationToken.revoked_at.is_(None),
        ).update({"revoked_at": now}, synchronize_session=False)
        NotificationOutboxService.wipe_sensitive_context_for_request(
            db, req.id, cancel_pending_verification_emails=True
        )

        audit.record(
            db=db,
            action=AUTH_MFA_RESET_REQUEST_EMAIL_VERIFIED,
            actor_type=ActorType.MASTER_ADMIN if req.identity_type == "master_admin" else ActorType.COMPANY_USER,
            actor_id=identity.id,
            company_id=req.company_id,
            branch_id=req.branch_id,
            object_type=ObjectType.MFA_RESET_REQUEST.value,
            object_id=str(req.id),
            ip=client_ip,
            user_agent=user_agent,
            metadata={
                "mfa_reset_request_id": req.id,
                "email": identity.email,
                "enrollment_window_expires_at": req.enrollment_window_expires_at.isoformat(),
            },
        )
        enroll_token, portal = cls.issue_reset_enrollment_token(req.identity_type, identity, req.id)
        db.commit()

        return {
            "message": "Email ownership verified. Configure your new authenticator app to complete reset.",
            "mfa_enrollment_required": True,
            "mfa_enrollment_token": enroll_token,
            "portal": portal,
            "reset_request_id": req.id,
            "enrollment_window_expires_at": req.enrollment_window_expires_at,
        }

    @classmethod
    def resend_verification_email(
        cls,
        db: Session,
        identity_type: str,
        identity: Union[User, MasterAdmin],
        client_ip: Optional[str],
        user_agent: Optional[str],
    ) -> Dict[str, Any]:
        """Resend one-time email verification link without extending the original 24h enrollment window."""
        now = datetime.utcnow()
        q = db.query(MfaResetRequest).filter(
            MfaResetRequest.identity_type == identity_type,
            MfaResetRequest.status == "APPROVED",
        )
        if identity_type == "master_admin":
            q = q.filter(MfaResetRequest.master_admin_id == identity.id)
        else:
            q = q.filter(MfaResetRequest.user_id == identity.id)

        req = q.with_for_update().first()
        if not req:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No approved MFA reset request awaiting email verification.",
            )

        if req.enrollment_window_expires_at is None or req.enrollment_window_expires_at <= now:
            cls._expire_request_window(db, req, now)
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Enrollment window has expired. Please submit a new MFA reset request.",
            )

        if (req.resend_count or 0) >= settings.MFA_RESET_MAX_RESENDS_PER_WINDOW:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Maximum verification email resend limit reached for this enrollment window.",
            )

        if req.last_resend_at:
            next_allowed = req.last_resend_at + timedelta(seconds=settings.MFA_RESET_RESEND_COOLDOWN_SECONDS)
            if now < next_allowed:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Please wait until {next_allowed.strftime('%H:%M:%S')} UTC before resending.",
                )

        # Revoke prior unused tokens & wipe old pending outbox payloads
        db.query(MfaResetVerificationToken).filter(
            MfaResetVerificationToken.reset_request_id == req.id,
            MfaResetVerificationToken.used_at.is_(None),
            MfaResetVerificationToken.revoked_at.is_(None),
        ).update({"revoked_at": now}, synchronize_session=False)
        NotificationOutboxService.wipe_sensitive_context_for_request(
            db, req.id, cancel_pending_verification_emails=True
        )

        # NEVER extend req.enrollment_window_expires_at!
        raw_token = secrets.token_urlsafe(32)
        vtok = MfaResetVerificationToken(
            reset_request_id=req.id,
            token_hash=hash_verification_token(raw_token),
            expires_at=req.enrollment_window_expires_at,
            request_ip=client_ip[:64] if client_ip else None,
        )
        db.add(vtok)
        db.flush()

        req.resend_count = (req.resend_count or 0) + 1
        req.last_resend_at = now

        outbox_row = NotificationOutboxService.enqueue_email(
            db=db,
            dedupe_key=f"mfa_reset:{req.id}:resend:{req.resend_count}:vtok:{vtok.id}",
            event_type=AUTH_MFA_RESET_REQUEST_EMAIL_RESEND,
            recipient_email=identity.email,
            template_key="mfa_reset_approved",
            template_vars={
                "mfa_reset_request_id": req.id,
                "verification_token_id": vtok.id,
                "requester_name": identity.name,
                "enrollment_window_expires_at": req.enrollment_window_expires_at.strftime("%Y-%m-%d %H:%M"),
            },
            sensitive_payload={"raw_token": raw_token},
            related_object_type="mfa_reset_request",
            related_object_id=str(req.id),
        )
        raw_token = ""

        audit.record(
            db=db,
            action=AUTH_MFA_RESET_REQUEST_EMAIL_RESEND,
            actor_type=ActorType.MASTER_ADMIN if identity_type == "master_admin" else ActorType.COMPANY_USER,
            actor_id=identity.id,
            company_id=req.company_id,
            branch_id=req.branch_id,
            object_type=ObjectType.MFA_RESET_REQUEST.value,
            object_id=str(req.id),
            ip=client_ip,
            user_agent=user_agent,
            metadata={
                "mfa_reset_request_id": req.id,
                "resend_count": req.resend_count,
                "enrollment_window_expires_at": req.enrollment_window_expires_at.isoformat(),
            },
        )
        db.commit()

        try:
            NotificationOutboxService.dispatch_due_notifications(db, outbox_ids=[outbox_row.id])
        except Exception:
            logger.warning("Post-commit resend email dispatch deferred to worker for req_id=%s", req.id)

        return {
            "message": "A new verification link has been sent to your registered email address.",
            "enrollment_window_expires_at": req.enrollment_window_expires_at,
        }

    @classmethod
    def validate_enrollment_allowed(
        cls,
        db: Session,
        identity_type: str,
        identity: Union[User, MasterAdmin],
        reset_request_id: Optional[int] = None,
    ) -> Optional[MfaResetRequest]:
        """
        Enforce that any account with mfa_reset_required=True CANNOT enroll MFA unless
        they hold an active EMAIL_VERIFIED request within its 24h window.
        """
        if not getattr(identity, "mfa_reset_required", False):
            return None

        now = datetime.utcnow()
        q = db.query(MfaResetRequest).filter(MfaResetRequest.identity_type == identity_type)
        if identity_type == "master_admin":
            q = q.filter(MfaResetRequest.master_admin_id == identity.id)
        else:
            q = q.filter(MfaResetRequest.user_id == identity.id)
        if reset_request_id is not None:
            q = q.filter(MfaResetRequest.id == reset_request_id)
        else:
            q = q.filter(MfaResetRequest.status == "EMAIL_VERIFIED")

        req = q.order_by(MfaResetRequest.id.desc()).with_for_update().first()
        if not req or req.status != "EMAIL_VERIFIED":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Registered email ownership verification is required before enrolling a new authenticator.",
            )

        if req.enrollment_window_expires_at is None or req.enrollment_window_expires_at <= now:
            cls._expire_request_window(db, req, now)
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your 24-hour MFA reset enrollment window has expired. Submit a new MFA reset request.",
            )

        return req

    @classmethod
    def complete_reset_enrollment(
        cls,
        db: Session,
        identity_type: str,
        identity: Union[User, MasterAdmin],
        req: MfaResetRequest,
        client_ip: Optional[str],
        user_agent: Optional[str],
    ) -> List[int]:
        """
        Finalize RESET_COMPLETED after TOTP enrollment succeeds, clear mfa_reset_required,
        revoke verification tokens, and alert all active Master Admins if an admin account was reset.
        Returns list of outbox IDs to dispatch post-commit.
        """
        now = datetime.utcnow()
        locked_req = (
            db.query(MfaResetRequest)
            .filter(MfaResetRequest.id == req.id)
            .with_for_update()
            .first()
        )
        if not locked_req or locked_req.status != "EMAIL_VERIFIED":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="MFA reset enrollment state is no longer valid.",
            )
        if locked_req.enrollment_window_expires_at is None or locked_req.enrollment_window_expires_at <= now:
            cls._expire_request_window(db, locked_req, now)
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your 24-hour MFA reset enrollment window has expired.",
            )

        locked_req.status = "RESET_COMPLETED"
        locked_req.completed_at = now
        locked_req.completed_ip = client_ip[:64] if client_ip else None
        identity.mfa_reset_required = False

        # Revoke any tokens and scrub outbox payloads
        db.query(MfaResetVerificationToken).filter(
            MfaResetVerificationToken.reset_request_id == locked_req.id,
            MfaResetVerificationToken.revoked_at.is_(None),
            MfaResetVerificationToken.used_at.is_(None),
        ).update({"revoked_at": now}, synchronize_session=False)
        NotificationOutboxService.wipe_sensitive_context_for_request(
            db, locked_req.id, cancel_pending_verification_emails=True
        )

        # Notify all active Master Admins when a Branch Admin, Company Admin, or Master Admin completes reset
        outbox_ids: List[int] = []
        is_admin_account = (
            identity_type == "master_admin"
            or locked_req.requester_highest_tier in ("ADMIN", "GLOBAL_ADMIN", "MASTER_ADMIN")
        )
        if is_admin_account:
            company_name = "Platform"
            if locked_req.company_id:
                comp = db.query(Company).filter(Company.id == locked_req.company_id).first()
                if comp:
                    company_name = comp.name

            master_admins = db.query(MasterAdmin).filter(MasterAdmin.status == AccountStatus.ACTIVE).all()
            for ma in master_admins:
                ob = NotificationOutboxService.enqueue_email(
                    db=db,
                    dedupe_key=f"mfa_reset:{locked_req.id}:completed_alert:{ma.id}",
                    event_type=AUTH_MFA_RESET_REQUEST_COMPLETED,
                    recipient_email=ma.email,
                    template_key="mfa_reset_completed_alert",
                    template_vars={
                        "mfa_reset_request_id": locked_req.id,
                        "requester_name": identity.name,
                        "requester_email": identity.email,
                        "requester_role": locked_req.requester_highest_tier,
                        "company_name": company_name,
                        "source": locked_req.source,
                        "completed_at": now.strftime("%Y-%m-%d %H:%M"),
                    },
                    sensitive_payload=None,
                    related_object_type="mfa_reset_request",
                    related_object_id=str(locked_req.id),
                )
                outbox_ids.append(ob.id)

        audit.record(
            db=db,
            action=AUTH_MFA_RESET_REQUEST_COMPLETED,
            actor_type=ActorType.MASTER_ADMIN if identity_type == "master_admin" else ActorType.COMPANY_USER,
            actor_id=identity.id,
            company_id=locked_req.company_id,
            branch_id=locked_req.branch_id,
            object_type=ObjectType.MFA_RESET_REQUEST.value,
            object_id=str(locked_req.id),
            ip=client_ip,
            user_agent=user_agent,
            metadata={
                "mfa_reset_request_id": locked_req.id,
                "email": identity.email,
                "source": locked_req.source,
                "requester_highest_tier": locked_req.requester_highest_tier,
            },
        )
        return outbox_ids

    # ── Phase 7: Break-Glass Recovery Service Helper ──────────────────────────

    @classmethod
    def execute_break_glass_reset(
        cls,
        db: Session,
        target_email: str,
        reason: str,
        operator_user: str,
        force_emergency: bool = False,
    ) -> Dict[str, Any]:
        """
        Restricted break-glass MFA reset for sole/unavailable Master Admin recovery.
        Must ONLY be called from the server-side break-glass CLI after credential validation.
        Never disables platform MFA policy; still enforces registered-email verification before re-enrollment.
        """
        cleaned_reason = sanitize_reason_text(reason)
        if len(cleaned_reason) < 15:
            raise ValueError("Break-glass reason must be at least 15 characters.")

        now = datetime.utcnow()
        target_admin = (
            db.query(MasterAdmin)
            .filter(MasterAdmin.email == target_email.strip().lower())
            .with_for_update()
            .first()
        )
        if not target_admin:
            raise ValueError(f"MasterAdmin '{target_email}' not found.")
        if target_admin.status != AccountStatus.ACTIVE:
            raise ValueError(f"MasterAdmin '{target_email}' is not active.")

        other_healthy_peers = (
            db.query(MasterAdmin)
            .filter(
                MasterAdmin.status == AccountStatus.ACTIVE,
                MasterAdmin.id != target_admin.id,
                or_(MasterAdmin.locked_until.is_(None), MasterAdmin.locked_until <= now),
                MasterAdmin.mfa_reset_required.is_(False),
            )
            .count()
        )
        if other_healthy_peers > 0 and not force_emergency:
            raise ValueError(
                f"{other_healthy_peers} other active Master Admin(s) are available for peer approval. "
                "Use the normal admin-approved MFA reset workflow or pass --force-emergency if all peers are unavailable."
            )

        # Supersede any prior active request row cleanly before inserting break-glass APPROVED row
        prior_active = (
            db.query(MfaResetRequest)
            .filter(
                MfaResetRequest.identity_type == "master_admin",
                MfaResetRequest.master_admin_id == target_admin.id,
                MfaResetRequest.status.in_(ACTIVE_RESET_STATUSES),
            )
            .with_for_update()
            .all()
        )
        for p in prior_active:
            p.status = "EXPIRED"
            db.query(MfaResetVerificationToken).filter(
                MfaResetVerificationToken.reset_request_id == p.id,
                MfaResetVerificationToken.used_at.is_(None),
                MfaResetVerificationToken.revoked_at.is_(None),
            ).update({"revoked_at": now}, synchronize_session=False)
            NotificationOutboxService.wipe_sensitive_context_for_request(
                db, p.id, cancel_pending_verification_emails=True
            )

        MfaService.reset_mfa_by_admin(db, "master_admin", target_admin.id, auto_commit=False)
        target_admin.mfa_reset_required = True

        window_expires_at = now + timedelta(hours=settings.MFA_RESET_ENROLLMENT_WINDOW_HOURS)
        req = MfaResetRequest(
            identity_type="master_admin",
            master_admin_id=target_admin.id,
            requester_role="MASTER_ADMIN",
            requester_highest_tier="MASTER_ADMIN",
            source="break_glass_cli",
            reason=cleaned_reason,
            status="APPROVED",
            request_ip="127.0.0.1",
            request_user_agent="break-glass-cli",
            request_device_info="Server CLI",
            created_at=now,
            expires_at=now + timedelta(hours=settings.MFA_RESET_PENDING_EXPIRY_HOURS),
            initial_approver_tier="MASTER_ADMIN",
            current_escalation_tier="MASTER_ADMIN",
            decided_by_type="system_break_glass",
            decided_by_role="SYSTEM_BREAK_GLASS",
            decided_by_scope="platform",
            decided_at=now,
            decision_ip="127.0.0.1",
            decision_user_agent="break-glass-cli",
            decision_note=f"Break-glass CLI executed by server operator '{operator_user}'",
            identity_verified_confirmed=True,
            admin_mfa_verified_at=now,
            enrollment_window_expires_at=window_expires_at,
        )
        db.add(req)
        db.flush()

        raw_token = secrets.token_urlsafe(32)
        vtok = MfaResetVerificationToken(
            reset_request_id=req.id,
            token_hash=hash_verification_token(raw_token),
            expires_at=window_expires_at,
            request_ip="127.0.0.1",
        )
        db.add(vtok)
        db.flush()

        outbox_row = NotificationOutboxService.enqueue_email(
            db=db,
            dedupe_key=f"mfa_reset:{req.id}:break_glass:vtok:{vtok.id}",
            event_type=AUTH_MFA_BREAK_GLASS_RESET,
            recipient_email=target_admin.email,
            template_key="mfa_reset_approved",
            template_vars={
                "mfa_reset_request_id": req.id,
                "verification_token_id": vtok.id,
                "requester_name": target_admin.name,
                "enrollment_window_expires_at": window_expires_at.strftime("%Y-%m-%d %H:%M"),
            },
            sensitive_payload={"raw_token": raw_token},
            related_object_type="mfa_reset_request",
            related_object_id=str(req.id),
        )
        raw_token = ""

        audit.record(
            db=db,
            action=AUTH_MFA_BREAK_GLASS_RESET,
            actor_type=ActorType.SYSTEM,
            actor_id=target_admin.id,
            object_type=ObjectType.MFA_RESET_REQUEST.value,
            object_id=str(req.id),
            metadata={
                "mfa_reset_request_id": req.id,
                "target_admin_id": target_admin.id,
                "email": target_admin.email,
                "source": "break_glass_cli",
                "operator_user": operator_user,
                "reason": cleaned_reason,
                "identity_verified_confirmed": True,
                "enrollment_window_expires_at": window_expires_at.isoformat(),
            },
        )
        db.commit()

        dispatch_status = "PENDING"
        try:
            res_map = NotificationOutboxService.dispatch_due_notifications(db, outbox_ids=[outbox_row.id])
            if res_map.get("SENT"):
                dispatch_status = "SENT"
        except Exception:
            logger.warning("Break-glass verification email dispatch deferred to worker for req_id=%s", req.id)

        return {
            "request_id": req.id,
            "target_email": target_admin.email,
            "enrollment_window_expires_at": window_expires_at,
            "email_dispatch_status": dispatch_status,
        }

    # ── Phase 9: Background Expiry & Escalation Sweeps ────────────────────────

    @classmethod
    def expire_stale_requests(cls, db: Session) -> Dict[str, int]:
        """Idempotently expire stale PENDING (72h) and APPROVED/EMAIL_VERIFIED (24h) windows."""
        now = datetime.utcnow()
        expired_pending = 0
        expired_windows = 0

        pending_rows = (
            db.query(MfaResetRequest)
            .filter(
                MfaResetRequest.status == "PENDING",
                MfaResetRequest.expires_at <= now,
            )
            .with_for_update(skip_locked=True)
            .all()
        )
        for req in pending_rows:
            req.status = "EXPIRED"
            audit.record(
                db=db,
                action=AUTH_MFA_RESET_REQUEST_EXPIRED,
                actor_type=ActorType.SYSTEM,
                company_id=req.company_id,
                branch_id=req.branch_id,
                object_type=ObjectType.MFA_RESET_REQUEST.value,
                object_id=str(req.id),
                metadata={"mfa_reset_request_id": req.id, "expires_at": req.expires_at.isoformat()},
            )
            expired_pending += 1

        window_rows = (
            db.query(MfaResetRequest)
            .filter(
                MfaResetRequest.status.in_(("APPROVED", "EMAIL_VERIFIED")),
                MfaResetRequest.enrollment_window_expires_at.isnot(None),
                MfaResetRequest.enrollment_window_expires_at <= now,
            )
            .with_for_update(skip_locked=True)
            .all()
        )
        for req in window_rows:
            cls._expire_request_window(db, req, now)
            expired_windows += 1

        if expired_pending or expired_windows:
            db.commit()

        return {"expired_pending": expired_pending, "expired_windows": expired_windows}

    @classmethod
    def escalate_overdue_pending_requests(cls, db: Session) -> Dict[str, Any]:
        """
        Idempotently escalate pending requests that have not been acted on after each 24h interval:
          - Level 0 -> 1 (+24h): BRANCH_ADMIN -> COMPANY_ADMIN (or COMPANY_ADMIN -> MASTER_ADMIN)
          - Level 1 -> 2 (+48h): COMPANY_ADMIN -> MASTER_ADMIN
        """
        now = datetime.utcnow()
        escalation_hours = settings.MFA_RESET_ESCALATION_HOURS
        due_rows = (
            db.query(MfaResetRequest)
            .filter(
                MfaResetRequest.status == "PENDING",
                MfaResetRequest.expires_at > now,
                MfaResetRequest.current_escalation_tier.in_(("BRANCH_ADMIN", "COMPANY_ADMIN")),
            )
            .with_for_update(skip_locked=True)
            .all()
        )

        escalated_count = 0
        outbox_ids: List[int] = []

        for req in due_rows:
            next_due_at = (req.escalated_at or req.created_at) + timedelta(hours=escalation_hours)
            if now < next_due_at:
                continue

            next_tier = APPROVER_TIER_NEXT.get(req.current_escalation_tier)
            if not next_tier:
                continue

            target_id = req.master_admin_id if req.identity_type == "master_admin" else req.user_id
            branch_ids: Set[int] = set()
            company_name = "Platform"
            branch_name = ""
            requester_name = "User"
            requester_email = ""

            if req.identity_type == "master_admin":
                ma = db.query(MasterAdmin).filter(MasterAdmin.id == target_id).first()
                if ma:
                    requester_name, requester_email = ma.name, ma.email
            else:
                u = db.query(User).filter(User.id == target_id).first()
                if u:
                    requester_name, requester_email = u.name, u.email
                    _, _, branch_ids, _ = cls.resolve_user_active_roles_and_branches(db, u)
                if req.company_id:
                    comp = db.query(Company).filter(Company.id == req.company_id).first()
                    company_name = comp.name if comp else company_name
                if req.branch_id:
                    br = db.query(Branch).filter(Branch.id == req.branch_id).first()
                    branch_name = br.name if br else ""

            # Walk up to next populated tier if intermediate tier has 0 active approvers
            chosen_tier = next_tier
            recipients: List[Dict[str, Any]] = []
            while chosen_tier:
                recipients = cls.get_eligible_approvers_for_tier(
                    db=db,
                    tier=chosen_tier,
                    requester_identity_type=req.identity_type,
                    requester_id=target_id,
                    company_id=req.company_id,
                    requester_branch_ids=branch_ids,
                )
                if recipients:
                    break
                chosen_tier = APPROVER_TIER_NEXT.get(chosen_tier)

            if not chosen_tier:
                chosen_tier = "MASTER_ADMIN"

            req.current_escalation_tier = chosen_tier
            req.escalated_at = now
            req.escalation_level_count = (req.escalation_level_count or 0) + 1
            escalated_count += 1

            portal_review_path = (
                "/admin?tab=mfa_resets" if chosen_tier == "MASTER_ADMIN" else "/company/users?tab=mfa_resets"
            )
            for rec in recipients:
                ob = NotificationOutboxService.enqueue_email(
                    db=db,
                    dedupe_key=f"mfa_reset:{req.id}:escalate:{chosen_tier}:{rec['identity_type']}:{rec['id']}",
                    event_type=AUTH_MFA_RESET_REQUEST_ESCALATED,
                    recipient_email=rec["email"],
                    template_key="mfa_reset_escalated",
                    template_vars={
                        "mfa_reset_request_id": req.id,
                        "requester_name": requester_name,
                        "requester_email": requester_email,
                        "requester_role": req.requester_highest_tier,
                        "company_name": company_name,
                        "branch_name": branch_name,
                        "escalation_tier": chosen_tier,
                        "portal_review_path": portal_review_path,
                    },
                    sensitive_payload=None,
                    related_object_type="mfa_reset_request",
                    related_object_id=str(req.id),
                )
                outbox_ids.append(ob.id)

            audit.record(
                db=db,
                action=AUTH_MFA_RESET_REQUEST_ESCALATED,
                actor_type=ActorType.SYSTEM,
                company_id=req.company_id,
                branch_id=req.branch_id,
                object_type=ObjectType.MFA_RESET_REQUEST.value,
                object_id=str(req.id),
                metadata={
                    "mfa_reset_request_id": req.id,
                    "escalation_tier": chosen_tier,
                },
            )

        if escalated_count:
            db.commit()
            if outbox_ids:
                try:
                    NotificationOutboxService.dispatch_due_notifications(db, outbox_ids=outbox_ids)
                except Exception:
                    logger.warning("Escalation outbox dispatch deferred to worker")

        return {"escalated": escalated_count, "outbox_enqueued": len(outbox_ids)}

    @classmethod
    def run_periodic_sweeps(cls, db: Session) -> Dict[str, Any]:
        exp_res = cls.expire_stale_requests(db)
        esc_res = cls.escalate_overdue_pending_requests(db)
        outbox_res = NotificationOutboxService.dispatch_due_notifications(db, limit=25)
        return {
            **exp_res,
            **esc_res,
            "outbox": outbox_res,
        }
