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
from typing import Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple

from sqlalchemy.orm import Session, joinedload

from app.auth.permissions import (
    AI_SETTINGS_MANAGE,
    AUDIT_VIEW_COMPANY,
    AUDIT_VIEW_PLATFORM,
    BRANCH_CREATE,
    BRANCH_EDIT,
    COMPANY_MANAGE,
    COMPANY_VIEW,
    DOCUMENT_APPROVE_SUBMISSION,
    DOCUMENT_TYPE_MANAGE,
    DOCUMENT_UPLOAD_SUBMIT,
    DOCUMENT_VIEW_BRANCH,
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

    # Hardening: System UPLOADER is strictly upload-submission-only regardless of stale v1 snapshots;
    # System ADMIN / GLOBAL_ADMIN retain submission-approval capability when they hold branch/company view.
    if getattr(role, "owner_type", None) == "system":
        if role.code == "UPLOADER":
            validated_perms = {DOCUMENT_UPLOAD_SUBMIT}
        elif role.code in ("ADMIN", "GLOBAL_ADMIN") and (
            DOCUMENT_VIEW_BRANCH in validated_perms or DOCUMENT_VIEW_COMPANY in validated_perms
        ):
            validated_perms.add(DOCUMENT_APPROVE_SUBMISSION)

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


_REASON_TO_CATEGORY: Dict[str, str] = {
    "no_active_assignment": "missing_active_role_assignment",
    "multiple_active_assignments": "multiple_active_role_assignments",
    "expired": "invalid_or_expired_role_assignment",
    "null_role_id": "invalid_or_expired_role_assignment",
    "invalid_assignment": "invalid_or_expired_role_assignment",
    "inactive_user": "invalid_or_expired_role_assignment",
    "inactive_role": "retired_or_inactive_company_role",
    "missing_role": "retired_or_inactive_company_role",
    "missing_role_version": "missing_or_invalid_role_version",
    "missing_permission": "missing_code_owned_permission",
    "unknown_permission": "missing_code_owned_permission",
    "platform_prohibited": "missing_code_owned_permission",
    "policy_restricted": "company_admin_policy_restriction",
    "company_admin_policy_denied": "company_admin_policy_restriction",
    "no_active_branch": "branch_assignment_mismatch",
    "branch_scope_denied": "branch_assignment_mismatch",
    "inactive_branch": "branch_lifecycle_mismatch",
    "company_only_permission_on_branch_role": "company_scope_mismatch",
    "cross_company_assignment": "company_scope_mismatch",
    "suspended_company": "company_scope_mismatch",
    "resource_scope_mismatch": "resource_scope_mismatch",
    "evaluator_error": "dynamic_evaluator_error",
}


def classify_shadow_mismatch(
    legacy_allowed: bool,
    eval_result: DynamicEvaluationResult,
    *,
    resource_scope_mismatch: bool = False,
) -> Optional[Dict[str, str]]:
    """
    Classify a shadow comparison mismatch into structured direction + category.
    Returns None when legacy and Dynamic RBAC decisions and resource scope match.
    """
    if legacy_allowed == eval_result.allowed and not resource_scope_mismatch:
        return None
    if resource_scope_mismatch and legacy_allowed == eval_result.allowed:
        return {
            "direction": "scope_divergence",
            "category": "resource_scope_mismatch",
            "reason": eval_result.reason or "resource_scope_mismatch",
        }
    direction = (
        "legacy_allow_dynamic_deny"
        if (legacy_allowed and not eval_result.allowed)
        else "legacy_deny_dynamic_allow"
    )
    reason = eval_result.reason or "unknown"
    category = _REASON_TO_CATEGORY.get(
        reason,
        "company_scope_mismatch" if direction == "legacy_deny_dynamic_allow" else "missing_code_owned_permission",
    )
    return {
        "direction": direction,
        "category": category,
        "reason": reason,
    }


class _ShadowStatsCollector:
    """Thread-safe in-process aggregator for shadow comparison events (no PII/secrets)."""

    def __init__(self) -> None:
        import threading
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._events: List[Dict[str, object]] = []

    def record(self, event: Dict[str, object]) -> None:
        with self._lock:
            self._events.append(dict(event))
            if len(self._events) > 10000:
                self._events = self._events[-5000:]

    def snapshot(self, *, company_id: Optional[int] = None) -> Dict[str, object]:
        with self._lock:
            events = [
                e for e in self._events
                if company_id is None or e.get("company_id") == company_id
            ]
        return aggregate_shadow_events(events)


shadow_stats = _ShadowStatsCollector()


def aggregate_shadow_events(events: Sequence[Dict[str, object]]) -> Dict[str, object]:
    """Aggregate shadow comparison records into operational summary metrics."""
    total = len(events)
    mismatches = 0
    errors = 0
    by_category: Dict[str, int] = {}
    by_company: Dict[int, Dict[str, object]] = {}
    by_permission: Dict[str, Dict[str, object]] = {}
    by_layer: Dict[str, Dict[str, int]] = {}
    by_resource_type: Dict[str, Dict[str, int]] = {}

    for ev in events:
        cid = int(ev.get("company_id") or 0)
        perm = str(ev.get("permission_code") or "")
        layer = str(ev.get("authz_layer") or "permission_gate")
        res_type = ev.get("resource_type")
        cat = ev.get("mismatch_category")
        is_err = bool(ev.get("error_class")) or cat == "dynamic_evaluator_error"

        l_bucket = by_layer.setdefault(layer, {"total": 0, "mismatches": 0, "errors": 0})
        l_bucket["total"] += 1

        if res_type:
            rt_str = str(res_type)
            rt_bucket = by_resource_type.setdefault(rt_str, {"total": 0, "mismatches": 0, "errors": 0})
            rt_bucket["total"] += 1
        else:
            rt_bucket = None

        c_bucket = by_company.setdefault(cid, {"total": 0, "mismatches": 0, "errors": 0, "categories": {}})
        c_bucket["total"] = int(c_bucket["total"]) + 1

        p_bucket = by_permission.setdefault(perm, {"total": 0, "mismatches": 0, "errors": 0, "categories": {}})
        p_bucket["total"] = int(p_bucket["total"]) + 1

        if is_err:
            errors += 1
            l_bucket["errors"] += 1
            if rt_bucket is not None:
                rt_bucket["errors"] += 1
            c_bucket["errors"] = int(c_bucket["errors"]) + 1
            p_bucket["errors"] = int(p_bucket["errors"]) + 1

        if cat:
            cat_str = str(cat)
            mismatches += 1
            l_bucket["mismatches"] += 1
            if rt_bucket is not None:
                rt_bucket["mismatches"] += 1
            by_category[cat_str] = by_category.get(cat_str, 0) + 1
            c_bucket["mismatches"] = int(c_bucket["mismatches"]) + 1
            c_cats = c_bucket["categories"]
            c_cats[cat_str] = c_cats.get(cat_str, 0) + 1
            p_bucket["mismatches"] = int(p_bucket["mismatches"]) + 1
            p_cats = p_bucket["categories"]
            p_cats[cat_str] = p_cats.get(cat_str, 0) + 1

    mismatch_rate = round((mismatches / total), 6) if total > 0 else 0.0
    invalid_assignment_count = (
        by_category.get("missing_active_role_assignment", 0)
        + by_category.get("multiple_active_role_assignments", 0)
        + by_category.get("invalid_or_expired_role_assignment", 0)
    )
    missing_or_retired_role_count = (
        by_category.get("retired_or_inactive_company_role", 0)
        + by_category.get("missing_or_invalid_role_version", 0)
    )
    branch_scope_mismatch_count = (
        by_category.get("branch_assignment_mismatch", 0)
        + by_category.get("branch_lifecycle_mismatch", 0)
    )
    return {
        "total_comparisons": total,
        "total_mismatches": mismatches,
        "mismatch_rate": mismatch_rate,
        "mismatch_categories": by_category,
        "by_company": by_company,
        "by_permission": by_permission,
        "by_layer": by_layer,
        "by_resource_type": by_resource_type,
        "dynamic_evaluation_errors": errors,
        "invalid_assignment_counts": invalid_assignment_count,
        "missing_or_retired_role_counts": missing_or_retired_role_count,
        "branch_scope_mismatch_counts": branch_scope_mismatch_count,
    }


def run_shadow_comparison(
    db: Session,
    *,
    company_id: int,
    user_id: int,
    permission_code: str,
    legacy_allowed: bool,
    requested_branch_id: Optional[int] = None,
    resource_scope_mismatch: bool = False,
    request_id: Optional[str] = None,
    memo: Optional[Dict[Tuple[int, int, int], DynamicEvaluationResult]] = None,
) -> Optional[Dict[str, object]]:
    """
    Execute shadow Dynamic RBAC evaluation for companies with `rbac_mode == 'shadow'`.
    Never alters the authoritative legacy decision or raises into the request path.
    Never logs secrets, tokens, passwords, MFA data, or document/invoice contents.
    """
    import json
    from app.middleware import get_request_id

    corr_id = request_id or get_request_id() or "-"
    ts = datetime.now(timezone.utc).isoformat()
    try:
        company = db.query(Company).filter(Company.id == company_id).first()
        if not company or getattr(company, "rbac_mode", "legacy") != "shadow":
            return None
        user = db.query(User).filter(User.id == user_id, User.company_id == company_id).first()
        if not user:
            return None

        res = evaluate_permission(
            db,
            user,
            company,
            permission_code,
            requested_branch_id=requested_branch_id,
            memo=memo,
        )
        mismatch = classify_shadow_mismatch(
            legacy_allowed,
            res,
            resource_scope_mismatch=resource_scope_mismatch,
        )
        record: Dict[str, object] = {
            "authz_layer": "permission_gate",
            "resource_type": None,
            "company_id": company_id,
            "user_id": user_id,
            "permission_code": permission_code,
            "legacy_allowed": bool(legacy_allowed),
            "dynamic_allowed": bool(res.allowed),
            "reason": res.reason,
            "mismatch_category": mismatch["category"] if mismatch else None,
            "mismatch_direction": mismatch["direction"] if mismatch else None,
            "mismatch_type": f"{mismatch['direction']}:{mismatch['reason']}" if mismatch else None,
            "role_id": res.role_id,
            "role_code": res.role_code,
            "role_version": res.role_version,
            "branch_id": requested_branch_id,
            "authz_version": res.authz_version,
            "admin_policy_version": res.admin_policy_version,
            "request_id": corr_id,
            "timestamp": ts,
            "error_class": None,
        }
        shadow_stats.record(record)
        if mismatch:
            shadow_logger.warning("RBAC_SHADOW_MISMATCH %s", json.dumps(record, sort_keys=True))
        else:
            shadow_logger.info("RBAC_SHADOW_MATCH %s", json.dumps(record, sort_keys=True))
        return record
    except Exception as exc:
        err_record: Dict[str, object] = {
            "authz_layer": "permission_gate",
            "resource_type": None,
            "company_id": company_id,
            "user_id": user_id,
            "permission_code": permission_code,
            "legacy_allowed": bool(legacy_allowed),
            "dynamic_allowed": False,
            "reason": "evaluator_error",
            "mismatch_category": "dynamic_evaluator_error",
            "mismatch_direction": "evaluator_error",
            "mismatch_type": "evaluator_error:dynamic_evaluator_error",
            "role_id": None,
            "role_code": None,
            "role_version": None,
            "branch_id": requested_branch_id,
            "authz_version": None,
            "admin_policy_version": None,
            "request_id": corr_id,
            "timestamp": ts,
            "error_class": type(exc).__name__,
        }
        shadow_stats.record(err_record)
        try:
            shadow_logger.error("RBAC_SHADOW_ERROR %s", json.dumps(err_record, sort_keys=True))
        except Exception:
            pass
        return err_record


def build_shadow_enforced_context(db: Session, ctx: object) -> Tuple[Optional[object], Optional[DynamicEvaluationResult]]:
    """
    Build an in-memory enforced AuthContext from Dynamic RBAC state for a shadow-mode
    tenant user without mutating the caller's authoritative AuthContext.
    """
    from app.context import AuthContext

    if not isinstance(ctx, AuthContext):
        return None, None

    company = db.query(Company).filter(Company.id == ctx.company_id).first()
    if not company or (getattr(company, "rbac_mode", "legacy") or "legacy").strip().lower() != "shadow":
        return None, None
    user = db.query(User).filter(User.id == ctx.user_id, User.company_id == ctx.company_id).first()
    if not user:
        return None, None

    dyn_res = resolve_dynamic_authz(db, user, company)
    if not dyn_res.allowed:
        return None, dyn_res

    shadow_ctx = AuthContext(
        user_id=ctx.user_id,
        user_email=ctx.user_email,
        user_name=ctx.user_name,
        role=ctx.role,
        company_id=ctx.company_id,
        company_name=ctx.company_name,
        company_code=ctx.company_code,
        company_status=ctx.company_status,
        branch_id=ctx.branch_id,
        branch_name=ctx.branch_name,
        branch_code=ctx.branch_code,
        company_display_name=ctx.company_display_name,
        company_logo_url=ctx.company_logo_url,
        user_avatar_url=ctx.user_avatar_url,
        status=ctx.status,
        token_version=ctx.token_version,
        permissions=set(dyn_res.effective_permissions),
        assignments=ctx.assignments,
        rbac_mode="enforced",
        dynamic_role_code=dyn_res.role_code,
        dynamic_branch_ids=tuple(sorted(dyn_res.assigned_branch_ids)),
    )
    return shadow_ctx, dyn_res


def run_resource_shadow_comparison(
    ctx: object,
    *,
    resource_type: str,
    permission_code: str,
    legacy_allowed: bool,
    dynamic_check: Callable[[object], bool],
    target_branch_id: Optional[int] = None,
    db: Optional[Session] = None,
    request_id: Optional[str] = None,
) -> Optional[Dict[str, object]]:
    """
    Execute observational resource-level Dynamic RBAC shadow comparison for companies
    with `rbac_mode == 'shadow'`. Never alters the authoritative legacy decision,
    never writes business records, and never raises into the request path.
    """
    import json
    from fastapi import HTTPException
    from app.context import AuthContext
    from app.database import SessionLocal
    from app.middleware import get_request_id

    if not isinstance(ctx, AuthContext):
        return None
    if (getattr(ctx, "rbac_mode", "legacy") or "legacy").strip().lower() != "shadow":
        return None

    corr_id = request_id or get_request_id() or "-"
    ts = datetime.now(timezone.utc).isoformat()
    own_db = db is None
    session = db
    try:
        if own_db:
            session = SessionLocal()
        shadow_ctx, dyn_res = build_shadow_enforced_context(session, ctx)
        if dyn_res is None:
            return None

        if not dyn_res.allowed or shadow_ctx is None:
            dyn_allowed = False
            eval_res = dyn_res
            mismatch = classify_shadow_mismatch(legacy_allowed, eval_res)
        else:
            try:
                dyn_allowed = bool(dynamic_check(shadow_ctx))
                reason = "allowed" if dyn_allowed else "resource_scope_mismatch"
            except HTTPException:
                dyn_allowed = False
                reason = "resource_scope_mismatch"

            eval_res = DynamicEvaluationResult(
                allowed=dyn_allowed,
                reason=reason,
                company_id=dyn_res.company_id,
                user_id=dyn_res.user_id,
                role_id=dyn_res.role_id,
                role_code=dyn_res.role_code,
                role_version=dyn_res.role_version,
                authz_version=dyn_res.authz_version,
                admin_policy_version=dyn_res.admin_policy_version,
                effective_permissions=dyn_res.effective_permissions,
                delegatable_permissions=dyn_res.delegatable_permissions,
                assigned_branch_ids=dyn_res.assigned_branch_ids,
            )
            mismatch = classify_shadow_mismatch(legacy_allowed, eval_res)

        record: Dict[str, object] = {
            "authz_layer": "resource",
            "resource_type": resource_type,
            "company_id": ctx.company_id,
            "user_id": ctx.user_id,
            "permission_code": permission_code,
            "legacy_allowed": bool(legacy_allowed),
            "dynamic_allowed": bool(dyn_allowed),
            "reason": eval_res.reason,
            "mismatch_category": mismatch["category"] if mismatch else None,
            "mismatch_direction": mismatch["direction"] if mismatch else None,
            "mismatch_type": f"{mismatch['direction']}:{mismatch['reason']}" if mismatch else None,
            "role_id": eval_res.role_id,
            "role_code": eval_res.role_code,
            "role_version": eval_res.role_version,
            "branch_id": target_branch_id,
            "authz_version": eval_res.authz_version,
            "admin_policy_version": eval_res.admin_policy_version,
            "request_id": corr_id,
            "timestamp": ts,
            "error_class": None,
        }
        shadow_stats.record(record)
        if mismatch:
            shadow_logger.warning("RBAC_SHADOW_MISMATCH %s", json.dumps(record, sort_keys=True))
        else:
            shadow_logger.info("RBAC_SHADOW_MATCH %s", json.dumps(record, sort_keys=True))
        return record
    except Exception as exc:
        err_record: Dict[str, object] = {
            "authz_layer": "resource",
            "resource_type": resource_type,
            "company_id": ctx.company_id,
            "user_id": ctx.user_id,
            "permission_code": permission_code,
            "legacy_allowed": bool(legacy_allowed),
            "dynamic_allowed": False,
            "reason": "evaluator_error",
            "mismatch_category": "dynamic_evaluator_error",
            "mismatch_direction": "evaluator_error",
            "mismatch_type": "evaluator_error:dynamic_evaluator_error",
            "role_id": None,
            "role_code": None,
            "role_version": None,
            "branch_id": target_branch_id,
            "authz_version": None,
            "admin_policy_version": None,
            "request_id": corr_id,
            "timestamp": ts,
            "error_class": type(exc).__name__,
        }
        shadow_stats.record(err_record)
        try:
            shadow_logger.error("RBAC_SHADOW_ERROR %s", json.dumps(err_record, sort_keys=True))
        except Exception:
            pass
        return err_record
    finally:
        if own_db and session is not None:
            try:
                session.close()
            except Exception:
                pass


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
