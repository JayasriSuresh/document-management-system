"""
Phase 3 — Dynamic RBAC Management API Router.

Covers:
  - Master Admin CompanyAdminPolicy management (/api/admin/rbac/...)
  - Company Admin custom role CRUD, versioning, retirement & user assignment (/api/company/rbac/...)
  - Branch Admin direct UPLOADER assignment/revocation & role-change requests (/api/branch/rbac/...)
  - Company Admin (& Master Admin fallback) request approval/rejection
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.audit import events
from app.audit.events import ActorType, ObjectType
from app.audit.service import audit
from app.auth.authorization import can
from app.auth.dependencies import require_permission, requires
from app.auth.dynamic_rbac import COMPANY_ONLY_PERMISSIONS, PLATFORM_TENANT_PROHIBITED
from app.auth.permissions import (
    ALL_PERMISSIONS,
    PERMISSION_METADATA,
    PERMISSION_POLICY_MANAGE,
    ROLE_APPROVE_REQUEST,
    ROLE_ASSIGN,
    ROLE_CREATE,
    ROLE_REQUEST_CHANGE,
    ROLE_RETIRE,
    ROLE_REVOKE,
    ROLE_UPDATE,
    ROLE_VIEW,
    USER_VIEW,
    USER_VIEW_BRANCH,
)
from app.context import AuthContext, MasterAdminContext
from app.database import get_db
from app.models import (
    Branch,
    Company,
    CompanyAdminPolicy,
    CompanyRole,
    CompanyRoleVersion,
    RoleChangeRequest,
    User,
    UserBranchAssignment,
    UserRoleAssignment,
)
from app.services.rbac_service import RbacService

router = APIRouter(tags=["Dynamic RBAC"])


def _ensure_platform_ctx(ctx: Any) -> MasterAdminContext:
    if not isinstance(ctx, MasterAdminContext):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Platform Master Admin context is required.",
        )
    return ctx


def _ensure_company_ctx(ctx: Any) -> AuthContext:
    if not isinstance(ctx, AuthContext) or not getattr(ctx, "company_id", None):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Company authentication context is required.",
        )
    return ctx


# ── Pydantic Schemas ──────────────────────────────────────────────────────────

class PolicyEntryOut(BaseModel):
    permission_code: str
    can_exercise: bool
    can_delegate: bool
    max_delegatable_scope: str


class CompanyAdminPolicyOut(BaseModel):
    company_id: int
    admin_policy_version: int
    policies: List[PolicyEntryOut]


class PolicyUpdateItem(BaseModel):
    permission_code: str
    can_exercise: bool
    can_delegate: bool
    max_delegatable_scope: str = Field(default="branch", pattern="^(company|branch)$")


class CompanyAdminPolicyUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    reason: str = Field(..., min_length=3, max_length=500)
    updates: List[PolicyUpdateItem] = Field(..., min_length=1)


class CompanyRoleCreateRequest(BaseModel):
    code: str = Field(..., min_length=2, max_length=64)
    name: str = Field(..., min_length=2, max_length=120)
    description: Optional[str] = Field(default=None, max_length=500)
    scope_type: str = Field(..., pattern="^(company|branch)$")
    requires_single_branch: bool = False
    permissions: List[str] = Field(..., min_length=1)


class CompanyRoleUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    description: Optional[str] = Field(default=None, max_length=500)
    permissions: Optional[List[str]] = Field(default=None, min_length=1)
    reason: str = Field(..., min_length=3, max_length=500)


class CompanyRoleRetireRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    reason: str = Field(..., min_length=3, max_length=500)


class CompanyRoleOut(BaseModel):
    id: int
    company_id: int
    code: str
    name: str
    description: Optional[str]
    scope_type: str
    owner_type: str
    owner_branch_id: Optional[int]
    requires_single_branch: bool
    is_active: bool
    version: int
    assigned_user_count: int = 0
    permissions: List[str] = []


class AssignUserRoleRequest(BaseModel):
    role_id: int = Field(..., ge=1)
    branch_ids: List[int] = Field(..., min_length=1)
    primary_branch_id: int = Field(..., ge=1)
    expires_at: Optional[datetime] = None
    reason: str = Field(..., min_length=3, max_length=500)


class RevokeUserRoleRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500)


class BranchUploaderAssignRequest(BaseModel):
    branch_id: int = Field(..., ge=1)
    expires_at: Optional[datetime] = None
    reason: str = Field(..., min_length=3, max_length=500)


class BranchStandardRoleAssignRequest(BaseModel):
    branch_id: int = Field(..., ge=1)
    role: Literal["STAFF", "UPLOADER"]
    expires_at: Optional[datetime] = None
    reason: str = Field(..., min_length=3, max_length=500)


class RoleChangeRequestCreate(BaseModel):
    request_type: str = Field(..., pattern="^(create_branch_role|update_branch_role|assign_user_role|grant_global_admin)$")
    branch_id: Optional[int] = None
    target_role_id: Optional[int] = None
    target_user_id: Optional[int] = None
    expected_role_version: Optional[int] = None
    proposed_name: Optional[str] = Field(default=None, max_length=120)
    proposed_description: Optional[str] = Field(default=None, max_length=500)
    requested_permissions: Optional[List[str]] = None
    reason: str = Field(..., min_length=3, max_length=500)


class RoleRequestDecision(BaseModel):
    decision_reason: str = Field(..., min_length=3, max_length=500)
    totp_code: Optional[str] = Field(default=None, min_length=6, max_length=12)


class PlatformCreateRolePayload(BaseModel):
    code: str = Field(..., min_length=2, max_length=64, pattern=r"^[A-Za-z0-9_]+$")
    name: str = Field(..., min_length=2, max_length=128)
    description: Optional[str] = Field(default=None, max_length=500)
    scope_type: Literal["company", "branch"]
    apply_to_all_companies: bool = False
    company_id: Optional[int] = None
    branch_id: Optional[int] = None
    requires_single_branch: bool = False
    permissions: List[str] = Field(..., min_length=1)


# ── 1. Master Admin Endpoints ─────────────────────────────────────────────────

def _build_permission_catalogue_item(code: str, policy: Optional[CompanyAdminPolicy] = None) -> Dict[str, Any]:
    meta = PERMISSION_METADATA.get(code, {"category": "General", "description": code})
    is_platform = code in PLATFORM_TENANT_PROHIBITED
    is_company_only = code in COMPANY_ONLY_PERMISSIONS
    item: Dict[str, Any] = {
        "code": code,
        "category": meta["category"],
        "description": meta["description"],
        "platform_prohibited": is_platform,
        "company_only": is_company_only,
    }
    if policy is not None or policy is False:
        p = policy if isinstance(policy, CompanyAdminPolicy) else None
        can_ex = False if is_platform else (bool(p.can_exercise) if p else False)
        can_del = False if is_platform else (bool(p.can_delegate) if p else False)
        max_scope = "none" if (is_platform or not can_del or not p) else p.max_delegatable_scope
        item.update({
            "can_exercise": can_ex,
            "can_delegate": can_del,
            "max_delegatable_scope": max_scope,
            "available_for_company_role": can_del and max_scope == "company",
            "available_for_branch_role": can_del and not is_company_only,
        })
    return item


@router.get("/api/admin/rbac/permissions")
@requires(PERMISSION_POLICY_MANAGE)
def list_code_owned_permissions(
    admin_ctx: MasterAdminContext = Depends(require_permission(PERMISSION_POLICY_MANAGE)),
):
    _ensure_platform_ctx(admin_ctx)
    codes = sorted(ALL_PERMISSIONS)
    return {
        "total": len(codes),
        "permissions": codes,
        "items": [_build_permission_catalogue_item(c) for c in codes],
    }


@router.get("/api/admin/rbac/companies/{company_id}/roles")
@requires(PERMISSION_POLICY_MANAGE)
def list_company_roles_for_platform(
    company_id: int,
    admin_ctx: MasterAdminContext = Depends(require_permission(PERMISSION_POLICY_MANAGE)),
    db: Session = Depends(get_db),
):
    """Master Admin: inspect a company's roles and active branches for role creation."""
    _ensure_platform_ctx(admin_ctx)
    from app.models import Branch, Company, CompanyRole, CompanyRoleVersion

    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")

    RbacService.ensure_company_system_roles(db, company_id)
    db.flush()

    roles = (
        db.query(CompanyRole)
        .filter(CompanyRole.company_id == company_id)
        .order_by(CompanyRole.owner_type.asc(), CompanyRole.name.asc())
        .all()
    )
    versions = {
        (v.role_id, v.version): v.permissions_json
        for v in db.query(CompanyRoleVersion)
        .filter(CompanyRoleVersion.company_id == company_id)
        .all()
    }
    branches = (
        db.query(Branch)
        .filter(Branch.company_id == company_id)
        .order_by(Branch.name.asc())
        .all()
    )
    branch_map = {b.id: b for b in branches}

    return {
        "company_id": company.id,
        "company_name": company.name,
        "branches": [
            {"id": b.id, "name": b.name, "code": b.code, "status": b.status}
            for b in branches
        ],
        "roles": [
            {
                "id": r.id,
                "code": r.code,
                "name": r.name,
                "description": r.description,
                "scope_type": r.scope_type,
                "owner_type": r.owner_type,
                "owner_branch_id": r.owner_branch_id,
                "owner_branch_name": branch_map[r.owner_branch_id].name if r.owner_branch_id in branch_map else None,
                "requires_single_branch": r.requires_single_branch,
                "is_active": r.is_active,
                "version": r.version,
                "permissions": versions.get((r.id, r.version), []),
            }
            for r in roles
        ],
    }


@router.post("/api/admin/rbac/roles", status_code=status.HTTP_201_CREATED)
@requires(PERMISSION_POLICY_MANAGE)
def create_platform_managed_role(
    payload: PlatformCreateRolePayload,
    request: Request,
    admin_ctx: MasterAdminContext = Depends(require_permission(PERMISSION_POLICY_MANAGE)),
    db: Session = Depends(get_db),
):
    """
    Master Admin: create custom roles for:
      - All active companies (apply_to_all_companies=True, scope_type='company' or 'branch')
      - A specific company (apply_to_all_companies=False, company_id=X, scope_type='company' or 'branch')
      - A specific branch (apply_to_all_companies=False, company_id=X, branch_id=Y, scope_type='branch')
    """
    _ensure_platform_ctx(admin_ctx)
    from app.audit import audit, events
    from app.audit.events import ObjectType
    from app.models import Branch, Company, CompanyRole, CompanyRoleVersion, CompanyStatus

    norm_code = payload.code.strip().upper()
    if norm_code in ("GLOBAL_ADMIN", "ADMIN", "STAFF", "UPLOADER", "MASTER_ADMIN"):
        raise HTTPException(status_code=400, detail=f"Role code '{norm_code}' is reserved.")
    if payload.scope_type == "company" and payload.requires_single_branch:
        raise HTTPException(status_code=400, detail="Company-scoped roles cannot require a single branch.")
    if payload.branch_id is not None and (payload.apply_to_all_companies or payload.scope_type != "branch"):
        raise HTTPException(status_code=400, detail="A specific branch can only be targeted for a single company with branch scope.")

    valid_perms = RbacService._validate_permissions_against_catalogue(
        payload.permissions,
        scope_type=payload.scope_type,
    )

    if payload.apply_to_all_companies:
        companies = (
            db.query(Company)
            .filter(Company.status == CompanyStatus.ACTIVE)
            .order_by(Company.id.asc())
            .all()
        )
        if not companies:
            raise HTTPException(status_code=400, detail="No active companies found.")
    else:
        if not payload.company_id:
            raise HTTPException(status_code=400, detail="company_id is required unless applying to all companies.")
        comp = db.query(Company).filter(Company.id == payload.company_id).first()
        if not comp:
            raise HTTPException(status_code=404, detail="Company not found.")
        companies = [comp]

    owner_type = "company"
    owner_branch_id: Optional[int] = None
    if payload.branch_id is not None:
        br = (
            db.query(Branch)
            .filter(Branch.id == payload.branch_id, Branch.company_id == companies[0].id)
            .first()
        )
        if not br:
            raise HTTPException(status_code=404, detail="Branch not found in the selected company.")
        owner_type = "branch"
        owner_branch_id = br.id

    created_companies: List[int] = []
    skipped_companies: List[int] = []
    created_role_ids: List[int] = []

    for comp in companies:
        RbacService.ensure_company_system_roles(db, comp.id)
        dup = (
            db.query(CompanyRole.id)
            .filter(CompanyRole.company_id == comp.id, CompanyRole.code == norm_code)
            .first()
        )
        if dup:
            if not payload.apply_to_all_companies:
                raise HTTPException(
                    status_code=409,
                    detail=f"Role code '{norm_code}' already exists in {comp.name}.",
                )
            skipped_companies.append(comp.id)
            continue

        cr = CompanyRole(
            company_id=comp.id,
            code=norm_code,
            name=payload.name.strip(),
            description=(payload.description or "").strip() or None,
            scope_type=payload.scope_type,
            owner_type=owner_type,
            owner_branch_id=owner_branch_id,
            requires_single_branch=bool(payload.requires_single_branch) if payload.scope_type == "branch" else False,
            is_active=True,
            version=1,
            created_by=None,
        )
        db.add(cr)
        db.flush()
        db.add(
            CompanyRoleVersion(
                company_id=comp.id,
                role_id=cr.id,
                version=1,
                permissions_json=sorted(valid_perms),
                change_reason="Created by Master Admin",
            )
        )
        audit.record_event(
            db=db,
            action=events.ROLE_CREATE,
            request=request,
            auth_context=admin_ctx,
            object_type=ObjectType.ROLE,
            object_id=cr.id,
            metadata={
                "company_id": comp.id,
                "role_code": cr.code,
                "scope_type": cr.scope_type,
                "owner_type": cr.owner_type,
                "owner_branch_id": cr.owner_branch_id,
                "permissions_count": len(valid_perms),
            },
        )
        created_companies.append(comp.id)
        created_role_ids.append(cr.id)

    db.commit()
    return {
        "code": norm_code,
        "name": payload.name.strip(),
        "scope_type": payload.scope_type,
        "apply_to_all_companies": payload.apply_to_all_companies,
        "created_companies": created_companies,
        "skipped_companies": skipped_companies,
        "created_role_ids": created_role_ids,
        "permissions": sorted(valid_perms),
    }


@router.get("/api/admin/rbac/shadow-summary")
@requires(PERMISSION_POLICY_MANAGE)
def get_shadow_monitoring_summary(
    company_id: Optional[int] = Query(default=None),
    admin_ctx: MasterAdminContext = Depends(require_permission(PERMISSION_POLICY_MANAGE)),
):
    """Master Admin read-only summary of in-process Dynamic RBAC shadow comparisons."""
    _ensure_platform_ctx(admin_ctx)
    from app.auth.dynamic_rbac import shadow_stats
    return shadow_stats.snapshot(company_id=company_id)


@router.get("/api/admin/rbac/companies/{company_id}/readiness")
@requires(PERMISSION_POLICY_MANAGE)
def get_company_pilot_readiness(
    company_id: int,
    admin_ctx: MasterAdminContext = Depends(require_permission(PERMISSION_POLICY_MANAGE)),
    db: Session = Depends(get_db),
):
    """Master Admin read-only Dynamic RBAC pilot readiness assessment for a company."""
    _ensure_platform_ctx(admin_ctx)
    from app.cli.rbac_shadow_report import assess_company_readiness
    return assess_company_readiness(db, company_id)


@router.get("/api/admin/rbac/companies/{company_id}/admin-policy", response_model=CompanyAdminPolicyOut)
@requires(PERMISSION_POLICY_MANAGE)
def get_company_admin_policy(
    company_id: int,
    db: Session = Depends(get_db),
    admin_ctx: MasterAdminContext = Depends(require_permission(PERMISSION_POLICY_MANAGE)),
):
    _ensure_platform_ctx(admin_ctx)
    company, policies = RbacService.get_company_admin_policy(db, company_id)
    return CompanyAdminPolicyOut(
        company_id=company.id,
        admin_policy_version=company.admin_policy_version,
        policies=[
            PolicyEntryOut(
                permission_code=p.permission_code,
                can_exercise=p.can_exercise,
                can_delegate=p.can_delegate,
                max_delegatable_scope=p.max_delegatable_scope,
            )
            for p in policies
        ],
    )


@router.put("/api/admin/rbac/companies/{company_id}/admin-policy", response_model=CompanyAdminPolicyOut)
@requires(PERMISSION_POLICY_MANAGE)
def update_company_admin_policy(
    company_id: int,
    payload: CompanyAdminPolicyUpdateRequest,
    db: Session = Depends(get_db),
    admin_ctx: MasterAdminContext = Depends(require_permission(PERMISSION_POLICY_MANAGE)),
):
    _ensure_platform_ctx(admin_ctx)
    company, policies = RbacService.update_company_admin_policy(
        db,
        admin_ctx,
        company_id,
        expected_version=payload.expected_version,
        updates=[u.model_dump() for u in payload.updates],
        reason=payload.reason,
    )
    return CompanyAdminPolicyOut(
        company_id=company.id,
        admin_policy_version=company.admin_policy_version,
        policies=[
            PolicyEntryOut(
                permission_code=p.permission_code,
                can_exercise=p.can_exercise,
                can_delegate=p.can_delegate,
                max_delegatable_scope=p.max_delegatable_scope,
            )
            for p in policies
        ],
    )


@router.get("/api/admin/rbac/role-requests")
@requires(ROLE_APPROVE_REQUEST)
def list_platform_role_requests(
    company_id: Optional[int] = Query(None, ge=1),
    status_filter: Optional[str] = Query("pending_review", alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    db: Session = Depends(get_db),
    admin_ctx: MasterAdminContext = Depends(require_permission(ROLE_APPROVE_REQUEST)),
):
    _ensure_platform_ctx(admin_ctx)
    q = db.query(RoleChangeRequest).filter(RoleChangeRequest.request_type == "grant_global_admin")
    if company_id is not None:
        q = q.filter(RoleChangeRequest.company_id == company_id)
    if status_filter:
        q = q.filter(RoleChangeRequest.status == status_filter)

    total = q.count()
    items = (
        q.order_by(RoleChangeRequest.created_at.desc(), RoleChangeRequest.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    comp_ids = {r.company_id for r in items}
    comp_map = (
        {c.id: c for c in db.query(Company).filter(Company.id.in_(comp_ids)).all()}
        if comp_ids
        else {}
    )
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [
            {
                "id": r.id,
                "company_id": r.company_id,
                "company_name": comp_map[r.company_id].name if r.company_id in comp_map else None,
                "company_code": comp_map[r.company_id].code if r.company_id in comp_map else None,
                "request_type": r.request_type,
                "target_user_id": r.target_user_id,
                "status": r.status,
                "reason": r.reason,
                "decision_reason": r.decision_reason,
                "created_at": r.created_at,
                "reviewed_at": r.reviewed_at,
            }
            for r in items
        ],
    }


@router.post("/api/admin/rbac/companies/{company_id}/role-requests/{request_id}/approve")
@requires(ROLE_APPROVE_REQUEST)
def master_admin_approve_role_request(
    company_id: int,
    request_id: int,
    payload: RoleRequestDecision,
    db: Session = Depends(get_db),
    admin_ctx: MasterAdminContext = Depends(require_permission(ROLE_APPROVE_REQUEST)),
):
    _ensure_platform_ctx(admin_ctx)
    req = RbacService.approve_role_change_request(
        db,
        admin_ctx,
        request_id,
        company_id=company_id,
        decision_reason=payload.decision_reason,
    )
    return {"id": req.id, "status": req.status, "company_id": req.company_id}


# ── 2. Company Admin Role Management Endpoints ────────────────────────────────

@router.get("/api/company/rbac/permissions")
@requires(ROLE_VIEW)
def get_company_rbac_permissions_and_policy(
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_VIEW)),
):
    _ensure_company_ctx(ctx)
    if not ctx.is_global_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Company Administrators can inspect Company Admin delegation policy.",
        )
    company = db.query(Company).filter(Company.id == ctx.company_id).first()
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
    policy_rows = (
        db.query(CompanyAdminPolicy)
        .filter(CompanyAdminPolicy.company_id == ctx.company_id)
        .all()
    )
    policy_map = {p.permission_code: p for p in policy_rows}
    codes = sorted(ALL_PERMISSIONS)
    return {
        "company_id": company.id,
        "admin_policy_version": int(company.admin_policy_version or 1),
        "total": len(codes),
        "items": [_build_permission_catalogue_item(c, policy_map.get(c, False)) for c in codes],
    }


@router.get("/api/company/rbac/users")
@requires(ROLE_VIEW)
def list_company_rbac_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    search: Optional[str] = Query(None),
    user_status: Optional[str] = Query(None, alias="status"),
    branch_id: Optional[int] = Query(None),
    role_id: Optional[int] = Query(None),
    missing_assignment_only: bool = Query(False),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_VIEW)),
):
    _ensure_company_ctx(ctx)
    if not ctx.is_global_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Company Administrators can list company-wide RBAC users.",
        )
    if not can(ctx, USER_VIEW):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: Missing required permission 'user.view'",
        )

    q = db.query(User).filter(User.company_id == ctx.company_id)
    if user_status:
        q = q.filter(User.status == user_status.lower())
    if search:
        s = f"%{search.strip()}%"
        q = q.filter(or_(User.name.ilike(s), User.email.ilike(s)))
    if branch_id is not None:
        branch_user_ids = (
            db.query(UserBranchAssignment.user_id)
            .filter(UserBranchAssignment.company_id == ctx.company_id, UserBranchAssignment.branch_id == branch_id)
            .subquery()
        )
        q = q.filter(or_(User.branch_id == branch_id, User.id.in_(branch_user_ids)))
    if role_id is not None:
        role_user_ids = (
            db.query(UserRoleAssignment.user_id)
            .filter(
                UserRoleAssignment.company_id == ctx.company_id,
                UserRoleAssignment.status == "active",
                UserRoleAssignment.role_id == role_id,
            )
            .subquery()
        )
        q = q.filter(User.id.in_(role_user_ids))
    if missing_assignment_only:
        active_assigned_ids = (
            db.query(UserRoleAssignment.user_id)
            .filter(
                UserRoleAssignment.company_id == ctx.company_id,
                UserRoleAssignment.status == "active",
                UserRoleAssignment.role_id.isnot(None),
            )
            .subquery()
        )
        q = q.filter(~User.id.in_(active_assigned_ids))

    total = q.count()
    users = q.order_by(User.id.asc()).offset((page - 1) * page_size).limit(page_size).all()
    user_ids = [u.id for u in users]

    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    ura_by_user: Dict[int, tuple] = {}
    uba_by_user: Dict[int, List[UserBranchAssignment]] = {}
    if user_ids:
        ura_rows = (
            db.query(UserRoleAssignment, CompanyRole)
            .outerjoin(CompanyRole, CompanyRole.id == UserRoleAssignment.role_id)
            .filter(UserRoleAssignment.company_id == ctx.company_id, UserRoleAssignment.user_id.in_(user_ids))
            .order_by(UserRoleAssignment.id.desc())
            .all()
        )
        for ura, cr in ura_rows:
            if ura.user_id not in ura_by_user or ura.status == "active":
                if ura.user_id in ura_by_user and ura_by_user[ura.user_id][0].status == "active":
                    continue
                ura_by_user[ura.user_id] = (ura, cr)

        uba_rows = (
            db.query(UserBranchAssignment)
            .filter(UserBranchAssignment.company_id == ctx.company_id, UserBranchAssignment.user_id.in_(user_ids))
            .order_by(UserBranchAssignment.branch_id.asc())
            .all()
        )
        for uba in uba_rows:
            uba_by_user.setdefault(uba.user_id, []).append(uba)

    items = []
    for u in users:
        pair = ura_by_user.get(u.id)
        ura, cr = pair if pair else (None, None)
        if ura is None or ura.role_id is None or cr is None:
            assignment_status = "missing"
            eff_role_id = None
            eff_role_code = None
            eff_role_name = None
            expires_at = None
        else:
            exp = ura.expires_at.replace(tzinfo=None) if (ura.expires_at and ura.expires_at.tzinfo) else ura.expires_at
            is_expired = ura.status == "expired" or (ura.status == "active" and exp is not None and exp <= now_naive)
            assignment_status = "expired" if is_expired else ura.status
            eff_role_id = cr.id
            eff_role_code = cr.code
            eff_role_name = cr.name
            expires_at = ura.expires_at

        ubas = uba_by_user.get(u.id, [])
        branch_ids = [b.branch_id for b in ubas] if ubas else ([u.branch_id] if u.branch_id else [])
        primary_branch_id = next((b.branch_id for b in ubas if b.is_primary), u.branch_id)
        items.append({
            "user_id": u.id,
            "name": u.name,
            "email": u.email,
            "mobile": u.mobile,
            "status": u.status.value if hasattr(u.status, "value") else str(u.status),
            "primary_branch_id": primary_branch_id,
            "branch_ids": branch_ids,
            "role_id": eff_role_id,
            "role_code": eff_role_code,
            "role_name": eff_role_name,
            "assignment_status": assignment_status,
            "expires_at": expires_at,
        })

    return {"total": total, "page": page, "page_size": page_size, "items": items}


@router.get("/api/company/rbac/roles")
@requires(ROLE_VIEW)
def list_company_roles(
    include_retired: bool = Query(False),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_VIEW)),
):
    _ensure_company_ctx(ctx)
    rows, total = RbacService.list_company_roles(
        db,
        ctx.company_id,
        include_retired=include_retired,
        page=page,
        page_size=page_size,
        actor_is_global_admin=ctx.is_global_admin,
        actor_branch_ids=set(ctx.assigned_branch_ids),
    )
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [
            CompanyRoleOut(
                id=item["role"].id,
                company_id=item["role"].company_id,
                code=item["role"].code,
                name=item["role"].name,
                description=item["role"].description,
                scope_type=item["role"].scope_type,
                owner_type=item["role"].owner_type,
                owner_branch_id=item["role"].owner_branch_id,
                requires_single_branch=item["role"].requires_single_branch,
                is_active=item["role"].is_active,
                version=item["role"].version,
                assigned_user_count=item["assigned_user_count"],
                permissions=item["permissions"],
            )
            for item in rows
        ],
    }


@router.get("/api/company/rbac/roles/{role_id}")
@requires(ROLE_VIEW)
def get_company_role_detail(
    role_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_VIEW)),
):
    _ensure_company_ctx(ctx)
    cr = db.query(CompanyRole).filter(CompanyRole.company_id == ctx.company_id, CompanyRole.id == role_id).first()
    if not cr:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Role not found.")
    if not ctx.is_global_admin:
        allowed_branches = set(ctx.assigned_branch_ids)
        if cr.scope_type != "branch" or (cr.owner_branch_id is not None and cr.owner_branch_id not in allowed_branches):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied: Role is outside your branch scope.")
    versions = (
        db.query(CompanyRoleVersion)
        .filter(CompanyRoleVersion.role_id == cr.id)
        .order_by(CompanyRoleVersion.version.desc())
        .all()
    )
    assigned_q = (
        db.query(User.id, User.email, User.name, UserRoleAssignment.expires_at)
        .join(UserRoleAssignment, UserRoleAssignment.user_id == User.id)
        .filter(UserRoleAssignment.role_id == cr.id, UserRoleAssignment.status == "active")
    )
    if not ctx.is_global_admin:
        allowed_branches = set(ctx.assigned_branch_ids)
        assigned_q = assigned_q.filter(User.branch_id.in_(allowed_branches)) if allowed_branches else assigned_q.filter(False)
    total_users = assigned_q.count()
    users_page = assigned_q.order_by(User.id.asc()).offset((page - 1) * page_size).limit(page_size).all()
    return {
        "role": CompanyRoleOut(
            id=cr.id,
            company_id=cr.company_id,
            code=cr.code,
            name=cr.name,
            description=cr.description,
            scope_type=cr.scope_type,
            owner_type=cr.owner_type,
            owner_branch_id=cr.owner_branch_id,
            requires_single_branch=cr.requires_single_branch,
            is_active=cr.is_active,
            version=cr.version,
            assigned_user_count=total_users,
            permissions=versions[0].permissions_json if versions else [],
        ),
        "versions": [
            {
                "version": v.version,
                "permissions": v.permissions_json,
                "changed_by_user_id": v.changed_by_user_id,
                "change_reason": v.change_reason,
                "created_at": v.created_at,
            }
            for v in versions
        ],
        "assigned_users": {
            "total": total_users,
            "page": page,
            "page_size": page_size,
            "items": [{"user_id": r.id, "email": r.email, "name": r.name, "expires_at": r.expires_at} for r in users_page],
        },
    }


@router.post("/api/company/rbac/roles", status_code=status.HTTP_201_CREATED, response_model=CompanyRoleOut)
@requires(ROLE_CREATE)
def create_company_role(
    payload: CompanyRoleCreateRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_CREATE)),
):
    _ensure_company_ctx(ctx)
    cr, crv = RbacService.create_company_role(
        db,
        ctx,
        code=payload.code,
        name=payload.name,
        description=payload.description,
        scope_type=payload.scope_type,
        permissions=payload.permissions,
        requires_single_branch=payload.requires_single_branch,
    )
    return CompanyRoleOut(
        id=cr.id,
        company_id=cr.company_id,
        code=cr.code,
        name=cr.name,
        description=cr.description,
        scope_type=cr.scope_type,
        owner_type=cr.owner_type,
        owner_branch_id=cr.owner_branch_id,
        requires_single_branch=cr.requires_single_branch,
        is_active=cr.is_active,
        version=cr.version,
        assigned_user_count=0,
        permissions=crv.permissions_json,
    )


@router.put("/api/company/rbac/roles/{role_id}", response_model=CompanyRoleOut)
@requires(ROLE_UPDATE)
def update_company_role(
    role_id: int,
    payload: CompanyRoleUpdateRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_UPDATE)),
):
    _ensure_company_ctx(ctx)
    cr, crv = RbacService.update_company_role(
        db,
        ctx,
        role_id,
        expected_version=payload.expected_version,
        name=payload.name,
        description=payload.description,
        permissions=payload.permissions,
        reason=payload.reason,
    )
    return CompanyRoleOut(
        id=cr.id,
        company_id=cr.company_id,
        code=cr.code,
        name=cr.name,
        description=cr.description,
        scope_type=cr.scope_type,
        owner_type=cr.owner_type,
        owner_branch_id=cr.owner_branch_id,
        requires_single_branch=cr.requires_single_branch,
        is_active=cr.is_active,
        version=cr.version,
        permissions=crv.permissions_json,
    )


@router.post("/api/company/rbac/roles/{role_id}/retire")
@requires(ROLE_RETIRE)
def retire_company_role(
    role_id: int,
    payload: CompanyRoleRetireRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_RETIRE)),
):
    _ensure_company_ctx(ctx)
    cr = RbacService.retire_company_role(db, ctx, role_id, expected_version=payload.expected_version, reason=payload.reason)
    return {"id": cr.id, "code": cr.code, "is_active": cr.is_active, "version": cr.version}


# ── 3. Company Admin User Assignment & Revocation ─────────────────────────────

@router.put("/api/company/rbac/users/{user_id}/role")
@requires(ROLE_ASSIGN)
def company_assign_user_role(
    user_id: int,
    payload: AssignUserRoleRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_ASSIGN)),
):
    _ensure_company_ctx(ctx)
    ura = RbacService.assign_or_replace_user_role(
        db,
        company_id=ctx.company_id,
        actor_user_id=ctx.user_id,
        target_user_id=user_id,
        role_id=payload.role_id,
        branch_ids=payload.branch_ids,
        primary_branch_id=payload.primary_branch_id,
        expires_at=payload.expires_at,
        reason=payload.reason,
        actor_permissions=ctx.permissions,
        actor_is_global_admin=ctx.is_global_admin,
        actor_branch_ids=set(ctx.assigned_branch_ids),
    )
    return {"assignment_id": ura.id, "user_id": ura.user_id, "role_id": ura.role_id, "role": ura.role, "status": ura.status}


@router.post("/api/company/rbac/users/{user_id}/revoke")
@requires(ROLE_REVOKE)
def company_revoke_user_role(
    user_id: int,
    payload: RevokeUserRoleRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_REVOKE)),
):
    _ensure_company_ctx(ctx)
    RbacService.revoke_user_role(
        db,
        company_id=ctx.company_id,
        actor_user_id=ctx.user_id,
        target_user_id=user_id,
        reason=payload.reason,
        actor_is_global_admin=ctx.is_global_admin,
        actor_branch_ids=set(ctx.assigned_branch_ids),
    )
    return {"message": "Role assignment revoked.", "user_id": user_id}


# ── 4. Company Admin Request Review Queue ─────────────────────────────────────

@router.get("/api/company/rbac/role-requests")
@requires(ROLE_APPROVE_REQUEST)
def list_company_role_requests(
    status_filter: Optional[str] = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_APPROVE_REQUEST)),
):
    _ensure_company_ctx(ctx)
    q = db.query(RoleChangeRequest).filter(RoleChangeRequest.company_id == ctx.company_id)
    if status_filter:
        q = q.filter(RoleChangeRequest.status == status_filter)
    total = q.count()
    items = q.order_by(RoleChangeRequest.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [
            {
                "id": r.id,
                "request_type": r.request_type,
                "branch_id": r.branch_id,
                "requester_id": r.requester_id,
                "target_user_id": r.target_user_id,
                "target_role_id": r.target_role_id,
                "expected_role_version": r.expected_role_version,
                "proposed_name": r.proposed_name,
                "requested_permissions": r.requested_permissions_json,
                "status": r.status,
                "reason": r.reason,
                "decision_reason": r.decision_reason,
                "created_at": r.created_at,
            }
            for r in items
        ],
    }


@router.post("/api/company/rbac/role-requests/{request_id}/approve")
@requires(ROLE_APPROVE_REQUEST)
def approve_company_role_request(
    request_id: int,
    payload: RoleRequestDecision,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_APPROVE_REQUEST)),
):
    _ensure_company_ctx(ctx)
    req = RbacService.approve_role_change_request(
        db,
        ctx,
        request_id,
        decision_reason=payload.decision_reason,
        totp_code=payload.totp_code,
    )
    return {"id": req.id, "status": req.status, "target_role_id": req.target_role_id}


@router.post("/api/company/rbac/role-requests/{request_id}/reject")
@requires(ROLE_APPROVE_REQUEST)
def reject_company_role_request(
    request_id: int,
    payload: RoleRequestDecision,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_APPROVE_REQUEST)),
):
    _ensure_company_ctx(ctx)
    req = RbacService.reject_role_change_request(db, ctx, request_id, decision_reason=payload.decision_reason)
    return {"id": req.id, "status": req.status}


# ── 5. Branch Admin UPLOADER & Role Request Endpoints ─────────────────────────

@router.get("/api/branch/rbac/users")
@requires(ROLE_VIEW)
def list_branch_rbac_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    branch_id: Optional[int] = Query(None),
    search: Optional[str] = Query(None),
    user_status: Optional[str] = Query(None, alias="status"),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_VIEW)),
):
    if isinstance(ctx, MasterAdminContext) or not getattr(ctx, "company_id", None):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not accessible to Master Admin.")
    if not can(ctx, USER_VIEW_BRANCH):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: Missing required permission 'user.view_branch'",
        )

    if ctx.is_global_admin:
        auth_branches = {
            b_id for (b_id,) in db.query(Branch.id).filter(Branch.company_id == ctx.company_id).all()
        }
    else:
        auth_branches = set(ctx.assigned_branch_ids or ())

    if not auth_branches:
        return {"total": 0, "page": page, "page_size": page_size, "items": []}

    if branch_id is not None:
        if branch_id not in auth_branches:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission denied: Branch #{branch_id} is outside your authorized branch scope.",
            )
        target_branches = {branch_id}
    else:
        target_branches = auth_branches

    member_user_ids = (
        db.query(UserBranchAssignment.user_id)
        .filter(
            UserBranchAssignment.company_id == ctx.company_id,
            UserBranchAssignment.branch_id.in_(target_branches),
        )
        .subquery()
    )
    q = db.query(User).filter(
        User.company_id == ctx.company_id,
        or_(User.branch_id.in_(target_branches), User.id.in_(member_user_ids)),
    )
    if user_status:
        q = q.filter(User.status == user_status.lower())
    if search:
        s = f"%{search.strip()}%"
        q = q.filter(or_(User.name.ilike(s), User.email.ilike(s)))

    total = q.count()
    users = q.order_by(User.id.asc()).offset((page - 1) * page_size).limit(page_size).all()
    user_ids = [u.id for u in users]

    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    ura_by_user: Dict[int, tuple] = {}
    uba_by_user: Dict[int, List[UserBranchAssignment]] = {}
    if user_ids:
        ura_rows = (
            db.query(UserRoleAssignment, CompanyRole)
            .outerjoin(CompanyRole, CompanyRole.id == UserRoleAssignment.role_id)
            .filter(UserRoleAssignment.company_id == ctx.company_id, UserRoleAssignment.user_id.in_(user_ids))
            .order_by(UserRoleAssignment.id.desc())
            .all()
        )
        for ura, cr in ura_rows:
            if ura.user_id not in ura_by_user or ura.status == "active":
                if ura.user_id in ura_by_user and ura_by_user[ura.user_id][0].status == "active":
                    continue
                ura_by_user[ura.user_id] = (ura, cr)

        uba_rows = (
            db.query(UserBranchAssignment)
            .filter(UserBranchAssignment.company_id == ctx.company_id, UserBranchAssignment.user_id.in_(user_ids))
            .order_by(UserBranchAssignment.branch_id.asc())
            .all()
        )
        for uba in uba_rows:
            uba_by_user.setdefault(uba.user_id, []).append(uba)

    items = []
    for u in users:
        pair = ura_by_user.get(u.id)
        ura, cr = pair if pair else (None, None)
        if ura is None or ura.role_id is None or cr is None:
            assignment_status = "missing"
            eff_role_id = None
            eff_role_code = None
            eff_role_name = None
            expires_at = None
        else:
            exp = ura.expires_at.replace(tzinfo=None) if (ura.expires_at and ura.expires_at.tzinfo) else ura.expires_at
            is_expired = ura.status == "expired" or (ura.status == "active" and exp is not None and exp <= now_naive)
            assignment_status = "expired" if is_expired else ura.status
            eff_role_id = cr.id
            eff_role_code = cr.code
            eff_role_name = cr.name
            expires_at = ura.expires_at

        ubas = uba_by_user.get(u.id, [])
        all_branch_ids = [b.branch_id for b in ubas] if ubas else ([u.branch_id] if u.branch_id else [])
        visible_branch_ids = [b for b in all_branch_ids if b in auth_branches]
        has_other_branch = any(b not in auth_branches for b in all_branch_ids)
        primary_visible = u.branch_id if u.branch_id in auth_branches else (visible_branch_ids[0] if visible_branch_ids else None)
        is_admin_role = assignment_status == "active" and eff_role_code in ("GLOBAL_ADMIN", "ADMIN")
        uploader_eligible = (
            len(all_branch_ids) == 1
            and not has_other_branch
            and len(visible_branch_ids) == 1
            and not is_admin_role
        )
        items.append({
            "user_id": u.id,
            "name": u.name,
            "email": u.email,
            "mobile": u.mobile,
            "status": u.status.value if hasattr(u.status, "value") else str(u.status),
            "primary_branch_id": primary_visible,
            "branch_ids": visible_branch_ids,
            "has_other_branch_memberships": has_other_branch,
            "uploader_eligible": uploader_eligible,
            "role_id": eff_role_id,
            "role_code": eff_role_code,
            "role_name": eff_role_name,
            "assignment_status": assignment_status,
            "expires_at": expires_at,
        })

    return {"total": total, "page": page, "page_size": page_size, "items": items}


@router.get("/api/branch/rbac/permissions")
@requires(ROLE_REQUEST_CHANGE)
def get_branch_rbac_permission_catalogue(
    branch_id: Optional[int] = Query(None, ge=1),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_REQUEST_CHANGE)),
):
    if isinstance(ctx, MasterAdminContext) or not getattr(ctx, "company_id", None):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not accessible to Master Admin.")
    if not ctx.is_global_admin:
        auth_branches = set(ctx.assigned_branch_ids or ())
        if not auth_branches:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No authorized branch assigned.")
        if branch_id is not None and branch_id not in auth_branches:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission denied: Branch #{branch_id} is outside your authorized branch scope.",
            )

    policy_rows = (
        db.query(CompanyAdminPolicy)
        .filter(CompanyAdminPolicy.company_id == ctx.company_id)
        .all()
    )
    policy_map = {p.permission_code: p for p in policy_rows}
    codes = sorted(ALL_PERMISSIONS)
    items = []
    for code in codes:
        meta = PERMISSION_METADATA.get(code, {"category": "General", "description": code})
        is_platform = code in PLATFORM_TENANT_PROHIBITED
        is_company_only = code in COMPANY_ONLY_PERMISSIONS
        pol = policy_map.get(code)
        delegatable_for_branch = (
            not is_platform
            and not is_company_only
            and bool(pol and pol.can_delegate)
        )
        items.append({
            "code": code,
            "category": meta["category"],
            "description": meta["description"],
            "delegatable_for_branch_role": delegatable_for_branch,
        })
    return {"total": len(items), "items": items}


@router.get("/api/branch/rbac/uploaders")
@requires(ROLE_VIEW)
def list_branch_uploaders(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_VIEW)),
):
    if isinstance(ctx, MasterAdminContext):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not accessible to Master Admin.")
    auth_branches = list(ctx.assigned_branch_ids) if not ctx.is_global_admin else None
    q = (
        db.query(User.id, User.email, User.name, User.branch_id, UserRoleAssignment.expires_at)
        .join(UserRoleAssignment, UserRoleAssignment.user_id == User.id)
        .filter(
            User.company_id == ctx.company_id,
            UserRoleAssignment.status == "active",
            UserRoleAssignment.role == "UPLOADER",
        )
    )
    if auth_branches is not None:
        q = q.filter(User.branch_id.in_(auth_branches))
    total = q.count()
    rows = q.order_by(User.id.asc()).offset((page - 1) * page_size).limit(page_size).all()
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [{"user_id": r.id, "email": r.email, "name": r.name, "branch_id": r.branch_id, "expires_at": r.expires_at} for r in rows],
    }


@router.put("/api/branch/rbac/users/{user_id}/uploader")
@requires(ROLE_ASSIGN)
def branch_assign_uploader(
    user_id: int,
    payload: BranchUploaderAssignRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_ASSIGN)),
):
    if isinstance(ctx, MasterAdminContext):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not accessible to Master Admin.")
    ura = RbacService.branch_assign_uploader(
        db,
        ctx,
        target_user_id=user_id,
        branch_id=payload.branch_id,
        expires_at=payload.expires_at,
        reason=payload.reason,
    )
    return {"assignment_id": ura.id, "user_id": ura.user_id, "role": ura.role, "status": ura.status}


@router.put("/api/branch/rbac/users/{user_id}/standard-role")
@requires(ROLE_ASSIGN)
def branch_assign_standard_role(
    user_id: int,
    payload: BranchStandardRoleAssignRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_ASSIGN)),
):
    if isinstance(ctx, MasterAdminContext):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not accessible to Master Admin.")
    ura = RbacService.branch_assign_standard_role(
        db,
        ctx,
        target_user_id=user_id,
        branch_id=payload.branch_id,
        role_code=payload.role,
        expires_at=payload.expires_at,
        reason=payload.reason,
    )
    return {"assignment_id": ura.id, "user_id": ura.user_id, "role": ura.role, "status": ura.status}


@router.post("/api/branch/rbac/users/{user_id}/uploader/revoke")
@requires(ROLE_REVOKE)
def branch_revoke_uploader(
    user_id: int,
    payload: RevokeUserRoleRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_REVOKE)),
):
    if isinstance(ctx, MasterAdminContext):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not accessible to Master Admin.")
    RbacService.branch_revoke_uploader(db, ctx, target_user_id=user_id, reason=payload.reason)
    return {"message": "UPLOADER assignment revoked.", "user_id": user_id}


@router.post("/api/branch/rbac/role-requests", status_code=status.HTTP_201_CREATED)
@requires(ROLE_REQUEST_CHANGE)
def submit_branch_role_request(
    payload: RoleChangeRequestCreate,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_REQUEST_CHANGE)),
):
    if isinstance(ctx, MasterAdminContext):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not accessible to Master Admin.")
    req = RbacService.submit_role_change_request(
        db,
        ctx,
        request_type=payload.request_type,
        branch_id=payload.branch_id,
        target_role_id=payload.target_role_id,
        target_user_id=payload.target_user_id,
        expected_role_version=payload.expected_role_version,
        proposed_name=payload.proposed_name,
        proposed_description=payload.proposed_description,
        requested_permissions=payload.requested_permissions,
        reason=payload.reason,
    )
    return {"id": req.id, "status": req.status, "request_type": req.request_type}


@router.get("/api/branch/rbac/role-requests")
@requires(ROLE_REQUEST_CHANGE)
def list_branch_role_requests(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_REQUEST_CHANGE)),
):
    if isinstance(ctx, MasterAdminContext):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not accessible to Master Admin.")
    q = db.query(RoleChangeRequest).filter(
        RoleChangeRequest.company_id == ctx.company_id,
        RoleChangeRequest.requester_id == ctx.user_id,
    )
    total = q.count()
    items = q.order_by(RoleChangeRequest.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [{"id": r.id, "request_type": r.request_type, "branch_id": r.branch_id, "status": r.status, "reason": r.reason, "decision_reason": r.decision_reason} for r in items],
    }


@router.post("/api/branch/rbac/role-requests/{request_id}/withdraw")
@requires(ROLE_REQUEST_CHANGE)
def withdraw_branch_role_request(
    request_id: int,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(ROLE_REQUEST_CHANGE)),
):
    if isinstance(ctx, MasterAdminContext):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not accessible to Master Admin.")
    req = (
        db.query(RoleChangeRequest)
        .filter(
            RoleChangeRequest.company_id == ctx.company_id,
            RoleChangeRequest.id == request_id,
            RoleChangeRequest.requester_id == ctx.user_id,
        )
        .with_for_update()
        .first()
    )
    if not req:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request not found.")
    if req.status != "pending_review":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Cannot withdraw request in status '{req.status}'.")
    req.status = "withdrawn"
    audit.record_event(
        db=db,
        action=events.ROLE_REQUEST_WITHDRAW,
        auth_context=ctx,
        object_type=ObjectType.ROLE_REQUEST,
        object_id=req.id,
        metadata={"request_type": req.request_type},
    )
    db.commit()
    return {"id": req.id, "status": req.status}
