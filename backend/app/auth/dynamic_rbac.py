"""
Dynamic RBAC Evaluator, Shadow-Mode Comparison, and Version Invalidation (Phase 2).

Critical Rollout Rule:
  - Legacy authorization (`can()` + `AuthContext`) remains 100% authoritative.
  - This module operates in SHADOW MODE ONLY when `company.rbac_mode == 'shadow'`.
  - No company is switched to 'enforced' in Phase 2.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Dict, FrozenSet, Optional, Tuple

from sqlalchemy.orm import Session, joinedload

from app.auth.permissions import (
    AI_SETTINGS_MANAGE,
    AUDIT_VIEW_COMPANY,
    AUDIT_VIEW_PLATFORM,
    BRANCH_CREATE,
    BRANCH_EDIT,
    COMPANY_MANAGE,
    COMPANY_VIEW,
    DOCUMENT_TYPE_MANAGE,
    DOCUMENT_VIEW_COMPANY,
    MFA_MANAGE_COMPANY,
    MFA_MANAGE_PLATFORM,
    PERMISSION_POLICY_MANAGE,
    PLATFORM_MANAGE,
    USER_ASSIGN_ROLE,
    USER_DEACTIVATE,
    is_valid_permission,
)
from app.models import (
    AccountStatus,
    Branch,
    Company,
    CompanyAdminPolicy,
    CompanyRole,
    CompanyRoleVersion,
    CompanyStatus,
    User,
    UserBranchAssignment,
    UserRoleAssignment,
)
from app.services.session_service import SessionService

shadow_logger = logging.getLogger("dms.rbac.shadow")

# Platform-only permissions that may NEVER be granted to any tenant role.
PLATFORM_TENANT_PROHIBITED: FrozenSet[str] = frozenset({
    PLATFORM_MANAGE,
    AUDIT_VIEW_PLATFORM,
    MFA_MANAGE_PLATFORM,
    PERMISSION_POLICY_MANAGE,
})

# Company-wide permissions that may NEVER be exercised through a branch-scoped role.
COMPANY_ONLY_PERMISSIONS: FrozenSet[str] = frozenset({
    DOCUMENT_VIEW_COMPANY,
    USER_ASSIGN_ROLE,
    USER_DEACTIVATE,
    BRANCH_CREATE,
    BRANCH_EDIT,
    COMPANY_VIEW,
    COMPANY_MANAGE,
    AUDIT_VIEW_COMPANY,
    MFA_MANAGE_COMPANY,
    AI_SETTINGS_MANAGE,
    DOCUMENT_TYPE_MANAGE,
})


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _to_naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


@dataclass(frozen=True)
class DynamicEvaluationResult:
    allowed: bool
    reason: str
    company_id: int
    user_id: int
    role_id: Optional[int] = None
    role_code: Optional[str] = None
    role_version: Optional[int] = None
    authz_version: int = 1
    admin_policy_version: int = 1
    effective_permissions: FrozenSet[str] = frozenset()
    delegatable_permissions: FrozenSet[str] = frozenset()
    assigned_branch_ids: FrozenSet[int] = frozenset()


def resolve_dynamic_authz(
    db: Session,
    user: User,
    company: Company,
    *,
    now_utc: Optional[datetime] = None,
) -> DynamicEvaluationResult:
    """
    Resolve effective Dynamic RBAC state for a user from Phase 1 tables.

    Uses bounded queries (max 2-3 queries) and enforces:
      - Active user & active company
      - Exactly 1 active assignment with non-null role_id
      - Request-time expiry (expires_at > now_utc) and revocation state
      - Code-owned permission catalogue validation
      - Company Admin exercise vs delegation separation via company_admin_policies
      - Single-branch & branch-owned role invariants
    """
    now = _to_naive_utc(now_utc) if now_utc else _utc_now_naive()
    authz_ver = int(getattr(user, "authz_version", 1) or 1)
    policy_ver = int(getattr(company, "admin_policy_version", 1) or 1)

    user_status = user.status.value if hasattr(user.status, "value") else str(user.status)
    if user_status != AccountStatus.ACTIVE.value:
        return DynamicEvaluationResult(
            allowed=False,
            reason="user_inactive",
            company_id=company.id,
            user_id=user.id,
            authz_version=authz_ver,
            admin_policy_version=policy_ver,
        )

    co_status = company.status.value if hasattr(company.status, "value") else str(company.status)
    if co_status == CompanyStatus.SUSPENDED.value:
        return DynamicEvaluationResult(
            allowed=False,
            reason="company_suspended",
            company_id=company.id,
            user_id=user.id,
            authz_version=authz_ver,
            admin_policy_version=policy_ver,
        )

    # Query 1: Active role assignments + joined CompanyRole
    active_uras = (
        db.query(UserRoleAssignment)
        .options(joinedload(UserRoleAssignment.company_role))
        .filter(
            UserRoleAssignment.user_id == user.id,
            UserRoleAssignment.status == "active",
        )
        .all()
    )

    if not active_uras:
        return DynamicEvaluationResult(
            allowed=False,
            reason="no_active_role",
            company_id=company.id,
            user_id=user.id,
            authz_version=authz_ver,
            admin_policy_version=policy_ver,
        )

    if len(active_uras) > 1:
        return DynamicEvaluationResult(
            allowed=False,
            reason="multiple_active_roles",
            company_id=company.id,
            user_id=user.id,
            authz_version=authz_ver,
            admin_policy_version=policy_ver,
        )

    ura = active_uras[0]
    if ura.role_id is None:
        return DynamicEvaluationResult(
            allowed=False,
            reason="null_role_id",
            company_id=company.id,
            user_id=user.id,
            authz_version=authz_ver,
            admin_policy_version=policy_ver,
        )

    if ura.company_id != company.id:
        return DynamicEvaluationResult(
            allowed=False,
            reason="cross_company_assignment",
            company_id=company.id,
            user_id=user.id,
            role_id=ura.role_id,
            authz_version=authz_ver,
            admin_policy_version=policy_ver,
        )

    # Request-time expiry enforcement (never rely on background worker)
    if ura.expires_at is not None and _to_naive_utc(ura.expires_at) <= now:
        return DynamicEvaluationResult(
            allowed=False,
            reason="expired",
            company_id=company.id,
            user_id=user.id,
            role_id=ura.role_id,
            authz_version=authz_ver,
            admin_policy_version=policy_ver,
        )

    role: Optional[CompanyRole] = ura.company_role
    if role is None or role.company_id != company.id:
        return DynamicEvaluationResult(
            allowed=False,
            reason="missing_role",
            company_id=company.id,
            user_id=user.id,
            role_id=ura.role_id,
            authz_version=authz_ver,
            admin_policy_version=policy_ver,
        )

    if not role.is_active:
        return DynamicEvaluationResult(
            allowed=False,
            reason="role_retired",
            company_id=company.id,
            user_id=user.id,
            role_id=role.id,
            role_code=role.code,
            role_version=role.version,
            authz_version=authz_ver,
            admin_policy_version=policy_ver,
        )

    # Query 2: Role version snapshot
    crv = (
        db.query(CompanyRoleVersion)
        .filter(
            CompanyRoleVersion.company_id == company.id,
            CompanyRoleVersion.role_id == role.id,
            CompanyRoleVersion.version == role.version,
        )
        .first()
    )
    if crv is None or not isinstance(crv.permissions_json, list):
        return DynamicEvaluationResult(
            allowed=False,
            reason="missing_snapshot",
            company_id=company.id,
            user_id=user.id,
            role_id=role.id,
            role_code=role.code,
            role_version=role.version,
            authz_version=authz_ver,
            admin_policy_version=policy_ver,
        )

    # Validate every permission against the code-owned catalogue
    validated_perms = {
        p for p in crv.permissions_json
        if isinstance(p, str) and is_valid_permission(p)
    } - PLATFORM_TENANT_PROHIBITED

    if role.scope_type == "branch":
        validated_perms -= COMPANY_ONLY_PERMISSIONS

    # Query 3: Branch memberships with branch active status
    branch_rows = (
        db.query(UserBranchAssignment.branch_id, UserBranchAssignment.is_primary, Branch.status)
        .join(Branch, (Branch.id == UserBranchAssignment.branch_id) & (Branch.company_id == UserBranchAssignment.company_id))
        .filter(
            UserBranchAssignment.company_id == company.id,
            UserBranchAssignment.user_id == user.id,
        )
        .all()
    )

    all_member_branch_ids = {r.branch_id for r in branch_rows}
    active_branch_ids = {r.branch_id for r in branch_rows if (r.status or "").strip().lower() == "active"}

    if role.requires_single_branch:
        if len(branch_rows) != 1 or branch_rows[0].branch_id != user.branch_id or not branch_rows[0].is_primary:
            return DynamicEvaluationResult(
                allowed=False,
                reason="single_branch_violation",
                company_id=company.id,
                user_id=user.id,
                role_id=role.id,
                role_code=role.code,
                role_version=role.version,
                authz_version=authz_ver,
                admin_policy_version=policy_ver,
            )
        if user.branch_id not in active_branch_ids:
            return DynamicEvaluationResult(
                allowed=False,
                reason="inactive_branch",
                company_id=company.id,
                user_id=user.id,
                role_id=role.id,
                role_code=role.code,
                role_version=role.version,
                authz_version=authz_ver,
                admin_policy_version=policy_ver,
            )

    if role.owner_type == "branch":
        if role.owner_branch_id is None or role.owner_branch_id not in all_member_branch_ids:
            return DynamicEvaluationResult(
                allowed=False,
                reason="branch_owned_mismatch",
                company_id=company.id,
                user_id=user.id,
                role_id=role.id,
                role_code=role.code,
                role_version=role.version,
                authz_version=authz_ver,
                admin_policy_version=policy_ver,
            )
        if role.owner_branch_id not in active_branch_ids:
            return DynamicEvaluationResult(
                allowed=False,
                reason="inactive_branch",
                company_id=company.id,
                user_id=user.id,
                role_id=role.id,
                role_code=role.code,
                role_version=role.version,
                authz_version=authz_ver,
                admin_policy_version=policy_ver,
            )
        effective_branches: FrozenSet[int] = frozenset({role.owner_branch_id})
    elif role.scope_type == "branch":
        if not active_branch_ids:
            return DynamicEvaluationResult(
                allowed=False,
                reason="inactive_branch",
                company_id=company.id,
                user_id=user.id,
                role_id=role.id,
                role_code=role.code,
                role_version=role.version,
                authz_version=authz_ver,
                admin_policy_version=policy_ver,
            )
        effective_branches = frozenset(active_branch_ids)
    else:
        effective_branches = frozenset()

    # Company Admin (GLOBAL_ADMIN) authority vs delegation separation
    delegatable: FrozenSet[str] = frozenset()
    if role.code == "GLOBAL_ADMIN":
        policy_rows = (
            db.query(CompanyAdminPolicy)
            .filter(CompanyAdminPolicy.company_id == company.id)
            .all()
        )
        exercisable_set = {
            p.permission_code for p in policy_rows
            if p.can_exercise and is_valid_permission(p.permission_code)
        }
        delegatable = frozenset(
            p.permission_code for p in policy_rows
            if p.can_delegate and is_valid_permission(p.permission_code)
        ) - PLATFORM_TENANT_PROHIBITED
        effective_perms = frozenset(validated_perms & exercisable_set)
    else:
        effective_perms = frozenset(validated_perms)

    return DynamicEvaluationResult(
        allowed=True,
        reason="ok",
        company_id=company.id,
        user_id=user.id,
        role_id=role.id,
        role_code=role.code,
        role_version=role.version,
        authz_version=authz_ver,
        admin_policy_version=policy_ver,
        effective_permissions=effective_perms,
        delegatable_permissions=delegatable,
        assigned_branch_ids=effective_branches,
    )


def evaluate_permission(
    db: Session,
    user: User,
    company: Company,
    permission_code: str,
    *,
    requested_branch_id: Optional[int] = None,
    memo: Optional[Dict[Tuple[int, int, int], DynamicEvaluationResult]] = None,
    now_utc: Optional[datetime] = None,
) -> DynamicEvaluationResult:
    """Evaluate a specific permission code for a user using request-local memoization if provided."""
    if not is_valid_permission(permission_code):
        return DynamicEvaluationResult(
            allowed=False,
            reason="unknown_permission",
            company_id=company.id,
            user_id=user.id,
            authz_version=int(getattr(user, "authz_version", 1) or 1),
            admin_policy_version=int(getattr(company, "admin_policy_version", 1) or 1),
        )

    cache_key = (
        user.id,
        int(getattr(user, "authz_version", 1) or 1),
        int(getattr(company, "admin_policy_version", 1) or 1),
    )
    resolved = memo.get(cache_key) if (memo is not None and now_utc is None) else None
    if resolved is None:
        resolved = resolve_dynamic_authz(db, user, company, now_utc=now_utc)
        if memo is not None and now_utc is None:
            memo[cache_key] = resolved

    if not resolved.allowed:
        return resolved

    if permission_code not in resolved.effective_permissions:
        return DynamicEvaluationResult(
            allowed=False,
            reason="missing_permission",
            company_id=resolved.company_id,
            user_id=resolved.user_id,
            role_id=resolved.role_id,
            role_code=resolved.role_code,
            role_version=resolved.role_version,
            authz_version=resolved.authz_version,
            admin_policy_version=resolved.admin_policy_version,
            effective_permissions=resolved.effective_permissions,
            delegatable_permissions=resolved.delegatable_permissions,
            assigned_branch_ids=resolved.assigned_branch_ids,
        )

    if requested_branch_id is not None and resolved.assigned_branch_ids:
        if requested_branch_id not in resolved.assigned_branch_ids:
            return DynamicEvaluationResult(
                allowed=False,
                reason="branch_scope_denied",
                company_id=resolved.company_id,
                user_id=resolved.user_id,
                role_id=resolved.role_id,
                role_code=resolved.role_code,
                role_version=resolved.role_version,
                authz_version=resolved.authz_version,
                admin_policy_version=resolved.admin_policy_version,
                effective_permissions=resolved.effective_permissions,
                delegatable_permissions=resolved.delegatable_permissions,
                assigned_branch_ids=resolved.assigned_branch_ids,
            )

    return resolved


def classify_shadow_mismatch(
    legacy_allowed: bool,
    eval_result: DynamicEvaluationResult,
) -> Optional[str]:
    if legacy_allowed == eval_result.allowed:
        return None
    if legacy_allowed and not eval_result.allowed:
        return f"legacy_allow_dynamic_deny:{eval_result.reason}"
    return f"legacy_deny_dynamic_allow:{eval_result.reason}"


def run_shadow_comparison(
    db: Session,
    *,
    company_id: int,
    user_id: int,
    permission_code: str,
    legacy_allowed: bool,
    memo: Optional[Dict[Tuple[int, int, int], DynamicEvaluationResult]] = None,
) -> Optional[Dict[str, object]]:
    """
    Execute shadow Dynamic RBAC evaluation for companies with `rbac_mode == 'shadow'`.
    Never alters the authoritative legacy decision or raises into the request path.
    """
    try:
        company = db.query(Company).filter(Company.id == company_id).first()
        if not company or getattr(company, "rbac_mode", "legacy") != "shadow":
            return None
        user = db.query(User).filter(User.id == user_id, User.company_id == company_id).first()
        if not user:
            return None

        res = evaluate_permission(db, user, company, permission_code, memo=memo)
        mismatch = classify_shadow_mismatch(legacy_allowed, res)
        record = {
            "company_id": company_id,
            "user_id": user_id,
            "permission_code": permission_code,
            "legacy_allowed": bool(legacy_allowed),
            "dynamic_allowed": bool(res.allowed),
            "reason": res.reason,
            "mismatch_type": mismatch,
            "role_id": res.role_id,
            "role_code": res.role_code,
            "role_version": res.role_version,
            "authz_version": res.authz_version,
            "admin_policy_version": res.admin_policy_version,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if mismatch:
            shadow_logger.warning("RBAC_SHADOW_MISMATCH %s", record)
        else:
            shadow_logger.debug("RBAC_SHADOW_MATCH %s", record)
        return record
    except Exception as exc:
        shadow_logger.error(
            "RBAC_SHADOW_ERROR company_id=%s user_id=%s permission=%s err=%s",
            company_id,
            user_id,
            permission_code,
            type(exc).__name__,
        )
        return None


# ── Transactional Version & Session Invalidation Helpers ──────────────────────

def bump_user_authz_version(
    db: Session,
    user_id: int,
    *,
    revoke_sessions: bool = False,
    reason: str = "authz_changed",
) -> int:
    """Increment users.authz_version inside the caller's transaction and optionally revoke all sessions."""
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if not user:
        return 0
    user.authz_version = int(getattr(user, "authz_version", 1) or 1) + 1
    if revoke_sessions:
        SessionService.revoke_all_sessions(db, "user", user.id, reason=reason)
    db.flush()
    return user.authz_version


def bump_company_policy_version(
    db: Session,
    company_id: int,
) -> int:
    """Increment companies.admin_policy_version inside the caller's transaction."""
    company = db.query(Company).filter(Company.id == company_id).with_for_update().first()
    if not company:
        return 0
    company.admin_policy_version = int(getattr(company, "admin_policy_version", 1) or 1) + 1
    db.flush()
    return company.admin_policy_version


def bump_role_version_and_holders(
    db: Session,
    company_id: int,
    role_id: int,
) -> int:
    """
    Increment company_roles.version and bump authz_version for active holders
    via a single set-based UPDATE (avoids N+1 per-user updates).
    """
    role = (
        db.query(CompanyRole)
        .filter(CompanyRole.company_id == company_id, CompanyRole.id == role_id)
        .with_for_update()
        .first()
    )
    if not role:
        return 0
    role.version = int(role.version or 1) + 1
    holder_ids = [
        uid for (uid,) in (
            db.query(UserRoleAssignment.user_id)
            .filter(
                UserRoleAssignment.company_id == company_id,
                UserRoleAssignment.role_id == role_id,
                UserRoleAssignment.status == "active",
            )
            .all()
        )
    ]
    if holder_ids:
        db.query(User).filter(User.id.in_(holder_ids)).update(
            {User.authz_version: User.authz_version + 1},
            synchronize_session=False,
        )
    db.flush()
    return role.version
