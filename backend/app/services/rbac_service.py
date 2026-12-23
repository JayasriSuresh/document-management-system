"""
Phase 3 — Dynamic RBAC Service Layer.

Implements:
  - Master Admin CompanyAdminPolicy management
  - Company Admin custom role lifecycle & immutable versioning
  - User role assignment, atomic replacement & revocation (one-active-role invariant)
  - Branch Admin direct UPLOADER assignment/revocation & branch-owned role requests
  - Company Admin (& Master Admin fallback) request approval/rejection workflows

Canonical Lock Order (deadlock prevention):
  1. Company (FOR UPDATE)
  2. Branch (ORDER BY id ASC FOR UPDATE)
  3. CompanyRole (ORDER BY id ASC FOR UPDATE)
  4. RoleChangeRequest (FOR UPDATE)
  5. User (ORDER BY id ASC FOR UPDATE)
"""

from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from fastapi import HTTPException, status
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.audit import events
from app.audit.events import ActorType, ObjectType
from app.audit.service import audit
from app.auth.dynamic_rbac import (
    COMPANY_ONLY_PERMISSIONS,
    PLATFORM_TENANT_PROHIBITED,
    bump_company_policy_version,
    bump_role_version_and_holders,
    bump_user_authz_version,
)
from app.auth.permissions import ALL_PERMISSIONS, is_valid_permission
from app.auth.role_permissions import ROLE_PERMISSIONS
from app.context import AuthContext, MasterAdminContext
from app.models import (
    AccountStatus,
    Branch,
    Company,
    CompanyAdminPolicy,
    CompanyRole,
    CompanyRoleVersion,
    RoleChangeRequest,
    User,
    UserBranchAssignment,
    UserRole,
    UserRoleAssignment,
)
from app.services.mfa_service import MfaService


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _to_naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _canonical_payload_sha256(payload: Dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class RbacService:
    """Centralized transactional service for Dynamic RBAC management."""

    SYSTEM_ROLE_SPECS = (
        ("GLOBAL_ADMIN", "Company Administrator", "company", False),
        ("ADMIN", "Branch Administrator", "branch", False),
        ("STAFF", "Branch Staff", "branch", True),
        ("UPLOADER", "Document Uploader", "branch", True),
    )

    @classmethod
    def ensure_company_system_roles(cls, db: Session, company_id: int) -> Dict[str, CompanyRole]:
        """
        Ensure system CompanyRole rows, v1 snapshots, and CompanyAdminPolicy rows
        exist for `company_id` (used for newly onboarded/created companies).
        Newly introduced permissions beyond legacy ROLE_GLOBAL_ADMIN default to disabled.
        """
        existing = {
            r.code: r
            for r in db.query(CompanyRole)
            .filter(CompanyRole.company_id == company_id, CompanyRole.owner_type == "system")
            .all()
        }
        for code, name, scope_type, req_single in cls.SYSTEM_ROLE_SPECS:
            if code not in existing:
                cr = CompanyRole(
                    company_id=company_id,
                    code=code,
                    name=name,
                    description=f"System {name} role",
                    scope_type=scope_type,
                    owner_type="system",
                    owner_branch_id=None,
                    requires_single_branch=req_single,
                    is_active=True,
                    version=1,
                )
                db.add(cr)
                db.flush()
                db.add(
                    CompanyRoleVersion(
                        company_id=company_id,
                        role_id=cr.id,
                        version=1,
                        permissions_json=sorted(ROLE_PERMISSIONS[code]),
                        change_reason="System role seed",
                    )
                )
                existing[code] = cr

        existing_policies = {
            p.permission_code
            for p in db.query(CompanyAdminPolicy)
            .filter(CompanyAdminPolicy.company_id == company_id)
            .all()
        }
        ga_perms = ROLE_PERMISSIONS["GLOBAL_ADMIN"]
        for perm in sorted(ALL_PERMISSIONS):
            if perm not in existing_policies:
                # Newly added RBAC permissions default to unavailable until Master Admin enables them,
                # except existing baseline GLOBAL_ADMIN permissions.
                is_legacy_ga = perm in ga_perms and perm not in (
                    "role.view",
                    "role.create",
                    "role.update",
                    "role.retire",
                    "role.assign",
                    "role.revoke",
                    "role.approve_request",
                )
                db.add(
                    CompanyAdminPolicy(
                        company_id=company_id,
                        permission_code=perm,
                        can_exercise=is_legacy_ga,
                        can_delegate=is_legacy_ga,
                        max_delegatable_scope="company" if is_legacy_ga else "branch",
                    )
                )
        db.flush()
        return existing

    @classmethod
    def _assert_writes_unfrozen(cls, company: Company) -> None:
        if getattr(company, "rbac_writes_frozen", False):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="RBAC writes are temporarily frozen during rollback/maintenance.",
            )

    @classmethod
    def _validate_permissions_against_catalogue(
        cls,
        permissions: Sequence[str],
        *,
        scope_type: str,
    ) -> List[str]:
        cleaned: List[str] = []
        seen: Set[str] = set()
        for p in permissions:
            if not isinstance(p, str) or not is_valid_permission(p):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid or unknown permission code: '{p}'.",
                )
            if p in PLATFORM_TENANT_PROHIBITED:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Platform permission '{p}' cannot be granted to tenant roles.",
                )
            if scope_type == "branch" and p in COMPANY_ONLY_PERMISSIONS:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Company-wide permission '{p}' cannot be assigned to a branch-scoped role.",
                )
            if p not in seen:
                seen.add(p)
                cleaned.append(p)
        return sorted(cleaned)

    @classmethod
    def _assert_delegation_ceiling(
        cls,
        db: Session,
        company_id: int,
        permissions: Sequence[str],
        *,
        scope_type: str,
        actor_permissions: Optional[Set[str]] = None,
    ) -> None:
        policies = {
            p.permission_code: p
            for p in db.query(CompanyAdminPolicy)
            .filter(CompanyAdminPolicy.company_id == company_id)
            .all()
        }
        for perm in permissions:
            pol = policies.get(perm)
            if not pol or not pol.can_delegate:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Delegation ceiling denied: permission '{perm}' is not delegatable for this company.",
                )
            if scope_type == "company" and pol.max_delegatable_scope != "company":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Delegation scope denied: permission '{perm}' is restricted to branch scope.",
                )
            if actor_permissions is not None and perm not in actor_permissions and not pol.can_delegate:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Actor lacks authority to delegate '{perm}'.",
                )

    @classmethod
    def _validate_last_admin_protections(
        cls,
        db: Session,
        company_id: int,
        target_user: User,
        old_role: Optional[CompanyRole],
        new_role: Optional[CompanyRole],
        new_branch_ids: Sequence[int],
    ) -> None:
        """
        Enforce Last-Company-Admin and Last-Branch-Admin protections under Company/Branch locks.
        """
        # 1. Last active GLOBAL_ADMIN protection
        if old_role and old_role.code == "GLOBAL_ADMIN" and (not new_role or new_role.code != "GLOBAL_ADMIN"):
            other_ga = (
                db.query(UserRoleAssignment.id)
                .join(User, User.id == UserRoleAssignment.user_id)
                .join(CompanyRole, CompanyRole.id == UserRoleAssignment.role_id)
                .filter(
                    UserRoleAssignment.company_id == company_id,
                    UserRoleAssignment.status == "active",
                    UserRoleAssignment.user_id != target_user.id,
                    User.status == AccountStatus.ACTIVE,
                    CompanyRole.code == "GLOBAL_ADMIN",
                )
                .first()
            )
            if not other_ga:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Cannot remove or demote the last active Company Administrator.",
                )

        # 2. Last active Branch ADMIN protection for every active branch the user is leaving as ADMIN
        if old_role and old_role.code == "ADMIN":
            old_branch_ids = [
                bid for (bid,) in db.query(UserBranchAssignment.branch_id)
                .filter(UserBranchAssignment.user_id == target_user.id)
                .all()
            ]
            kept_as_admin = set(new_branch_ids) if (new_role and new_role.code == "ADMIN") else set()
            leaving_branches = [bid for bid in old_branch_ids if bid not in kept_as_admin]
            for bid in sorted(set(leaving_branches)):
                br = (
                    db.query(Branch)
                    .filter(Branch.company_id == company_id, Branch.id == bid)
                    .with_for_update()
                    .first()
                )
                if not br or br.status != "active":
                    continue
                other_branch_admin = (
                    db.query(UserRoleAssignment.id)
                    .join(User, User.id == UserRoleAssignment.user_id)
                    .join(CompanyRole, CompanyRole.id == UserRoleAssignment.role_id)
                    .join(UserBranchAssignment, UserBranchAssignment.user_id == User.id)
                    .filter(
                        UserRoleAssignment.company_id == company_id,
                        UserRoleAssignment.status == "active",
                        UserRoleAssignment.user_id != target_user.id,
                        User.status == AccountStatus.ACTIVE,
                        CompanyRole.code == "ADMIN",
                        UserBranchAssignment.branch_id == bid,
                    )
                    .first()
                )
                if not other_branch_admin:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Cannot remove the last active Branch Administrator for branch '{br.name}'.",
                    )

    # ── 1. Master Admin: CompanyAdminPolicy ───────────────────────────────────

    @classmethod
    def get_company_admin_policy(cls, db: Session, company_id: int) -> Tuple[Company, List[CompanyAdminPolicy]]:
        company = db.query(Company).filter(Company.id == company_id).first()
        if not company:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
        cls.ensure_company_system_roles(db, company_id)
        policies = (
            db.query(CompanyAdminPolicy)
            .filter(CompanyAdminPolicy.company_id == company_id)
            .order_by(CompanyAdminPolicy.permission_code.asc())
            .all()
        )
        return company, policies

    @classmethod
    def update_company_admin_policy(
        cls,
        db: Session,
        admin_ctx: MasterAdminContext,
        company_id: int,
        *,
        expected_version: int,
        updates: Sequence[Dict[str, Any]],
        reason: str,
    ) -> Tuple[Company, List[CompanyAdminPolicy]]:
        company = db.query(Company).filter(Company.id == company_id).with_for_update().first()
        if not company:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
        cls._assert_writes_unfrozen(company)
        cls.ensure_company_system_roles(db, company_id)

        if int(company.admin_policy_version or 1) != expected_version:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Policy version conflict: expected {expected_version}, current {company.admin_policy_version}.",
            )

        policies_by_code = {
            p.permission_code: p
            for p in db.query(CompanyAdminPolicy)
            .filter(CompanyAdminPolicy.company_id == company_id)
            .with_for_update()
            .all()
        }

        changed_records = []
        for item in updates:
            code = item["permission_code"]
            if not is_valid_permission(code):
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unknown permission code: '{code}'.")
            if code in PLATFORM_TENANT_PROHIBITED:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Platform permission '{code}' cannot be enabled for tenant Company Admin.")
            max_scope = item.get("max_delegatable_scope", "branch")
            if max_scope not in ("company", "branch"):
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid max_delegatable_scope '{max_scope}'.")

            pol = policies_by_code.get(code)
            if not pol:
                pol = CompanyAdminPolicy(company_id=company_id, permission_code=code)
                db.add(pol)
                policies_by_code[code] = pol

            before = {
                "can_exercise": bool(pol.can_exercise),
                "can_delegate": bool(pol.can_delegate),
                "max_delegatable_scope": pol.max_delegatable_scope,
            }
            pol.can_exercise = bool(item["can_exercise"])
            pol.can_delegate = bool(item["can_delegate"])
            pol.max_delegatable_scope = max_scope
            pol.updated_by_master_admin_id = admin_ctx.admin_id
            pol.updated_at = _utc_now()
            changed_records.append({
                "permission_code": code,
                "before": before,
                "after": {
                    "can_exercise": pol.can_exercise,
                    "can_delegate": pol.can_delegate,
                    "max_delegatable_scope": pol.max_delegatable_scope,
                },
            })

        new_ver = bump_company_policy_version(db, company_id)

        # Bump authz_version for active GLOBAL_ADMIN holders in this company
        ga_user_ids = [
            uid for (uid,) in db.query(UserRoleAssignment.user_id)
            .join(CompanyRole, CompanyRole.id == UserRoleAssignment.role_id)
            .filter(
                UserRoleAssignment.company_id == company_id,
                UserRoleAssignment.status == "active",
                CompanyRole.code == "GLOBAL_ADMIN",
            )
            .all()
        ]
        if ga_user_ids:
            db.query(User).filter(User.id.in_(ga_user_ids)).update(
                {User.authz_version: User.authz_version + 1},
                synchronize_session=False,
            )

        audit.record(
            db=db,
            action=events.PERMISSION_POLICY_UPDATE,
            actor_type=ActorType.MASTER_ADMIN,
            actor_id=admin_ctx.admin_id,
            company_id=company_id,
            object_type=ObjectType.PERMISSION_POLICY,
            object_id=company_id,
            metadata={
                "admin_policy_version": new_ver,
                "reason": reason,
                "after_state": {"changes_count": len(changed_records)},
            },
        )
        db.commit()
        db.refresh(company)
        return company, sorted(policies_by_code.values(), key=lambda p: p.permission_code)

    # ── 2. Company Admin: Company Role Management ─────────────────────────────

    @classmethod
    def list_company_roles(
        cls,
        db: Session,
        company_id: int,
        *,
        include_retired: bool = False,
        page: int = 1,
        page_size: int = 50,
        actor_is_global_admin: bool = True,
        actor_branch_ids: Optional[Set[int]] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        cls.ensure_company_system_roles(db, company_id)
        q = db.query(CompanyRole).filter(CompanyRole.company_id == company_id)
        if not include_retired:
            q = q.filter(CompanyRole.is_active.is_(True))
        if not actor_is_global_admin:
            allowed_branches = set(actor_branch_ids or set())
            q = q.filter(CompanyRole.scope_type == "branch")
            if allowed_branches:
                q = q.filter(
                    or_(
                        CompanyRole.owner_branch_id.is_(None),
                        CompanyRole.owner_branch_id.in_(allowed_branches),
                    )
                )
            else:
                q = q.filter(CompanyRole.owner_branch_id.is_(None))
        total = q.count()
        roles = q.order_by(CompanyRole.owner_type.asc(), CompanyRole.id.asc()).offset((page - 1) * page_size).limit(page_size).all()
        role_ids = [r.id for r in roles]

        counts_map: Dict[int, int] = {}
        versions_map: Dict[int, List[str]] = {}
        if role_ids:
            for rid, cnt in (
                db.query(UserRoleAssignment.role_id, func.count(UserRoleAssignment.id))
                .filter(
                    UserRoleAssignment.company_id == company_id,
                    UserRoleAssignment.role_id.in_(role_ids),
                    UserRoleAssignment.status == "active",
                )
                .group_by(UserRoleAssignment.role_id)
                .all()
            ):
                counts_map[rid] = cnt
            for crv in db.query(CompanyRoleVersion).filter(CompanyRoleVersion.role_id.in_(role_ids)).all():
                versions_map[(crv.role_id, crv.version)] = crv.permissions_json

        out = []
        for r in roles:
            out.append({
                "role": r,
                "assigned_user_count": counts_map.get(r.id, 0),
                "permissions": versions_map.get((r.id, r.version), []),
            })
        return out, total

    @classmethod
    def create_company_role(
        cls,
        db: Session,
        ctx: AuthContext,
        *,
        code: str,
        name: str,
        description: Optional[str],
        scope_type: str,
        permissions: Sequence[str],
        requires_single_branch: bool = False,
    ) -> Tuple[CompanyRole, CompanyRoleVersion]:
        company = db.query(Company).filter(Company.id == ctx.company_id).with_for_update().first()
        if not company:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
        cls._assert_writes_unfrozen(company)
        cls.ensure_company_system_roles(db, ctx.company_id)

        norm_code = code.strip().upper()
        if norm_code in ("GLOBAL_ADMIN", "ADMIN", "STAFF", "UPLOADER", "MASTER_ADMIN"):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Role code '{norm_code}' is reserved.")
        if scope_type not in ("company", "branch"):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="scope_type must be 'company' or 'branch'.")
        if scope_type == "company" and requires_single_branch:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Company-scoped roles cannot require a single branch.")

        dup = db.query(CompanyRole.id).filter(CompanyRole.company_id == ctx.company_id, CompanyRole.code == norm_code).first()
        if dup:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Role code '{norm_code}' already exists in this company.")

        valid_perms = cls._validate_permissions_against_catalogue(permissions, scope_type=scope_type)
        cls._assert_delegation_ceiling(db, ctx.company_id, valid_perms, scope_type=scope_type, actor_permissions=ctx.permissions)

        cr = CompanyRole(
            company_id=ctx.company_id,
            code=norm_code,
            name=name.strip(),
            description=description,
            scope_type=scope_type,
            owner_type="company",
            owner_branch_id=None,
            requires_single_branch=requires_single_branch,
            is_active=True,
            version=1,
            created_by=ctx.user_id,
            updated_by=ctx.user_id,
        )
        db.add(cr)
        db.flush()
        crv = CompanyRoleVersion(
            company_id=ctx.company_id,
            role_id=cr.id,
            version=1,
            permissions_json=valid_perms,
            changed_by_user_id=ctx.user_id,
            change_reason="Initial custom role creation",
        )
        db.add(crv)
        audit.record_event(
            db=db,
            action=events.ROLE_CREATE,
            auth_context=ctx,
            object_type=ObjectType.ROLE,
            object_id=cr.id,
            metadata={
                "role_id": cr.id,
                "role_code": cr.code,
                "role_name": cr.name,
                "role_version": 1,
                "scope_type": cr.scope_type,
                "owner_type": cr.owner_type,
                "added_permissions": valid_perms,
            },
        )
        db.commit()
        db.refresh(cr)
        db.refresh(crv)
        return cr, crv

    @classmethod
    def update_company_role(
        cls,
        db: Session,
        ctx: AuthContext,
        role_id: int,
        *,
        expected_version: int,
        name: Optional[str],
        description: Optional[str],
        permissions: Optional[Sequence[str]],
        reason: str,
    ) -> Tuple[CompanyRole, CompanyRoleVersion]:
        company = db.query(Company).filter(Company.id == ctx.company_id).with_for_update().first()
        if not company:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
        cls._assert_writes_unfrozen(company)

        cr = (
            db.query(CompanyRole)
            .filter(CompanyRole.company_id == ctx.company_id, CompanyRole.id == role_id)
            .with_for_update()
            .first()
        )
        if not cr:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Role not found.")
        if cr.owner_type == "system":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="System roles cannot be modified.")
        if not cr.is_active:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Retired roles cannot be modified.")
        if int(cr.version) != expected_version:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Version conflict: expected {expected_version}, current {cr.version}.",
            )

        current_crv = (
            db.query(CompanyRoleVersion)
            .filter(CompanyRoleVersion.role_id == cr.id, CompanyRoleVersion.version == cr.version)
            .one()
        )
        old_perms = set(current_crv.permissions_json)

        if name is not None:
            cr.name = name.strip()
        if description is not None:
            cr.description = description
        cr.updated_by = ctx.user_id
        cr.updated_at = _utc_now()

        if permissions is not None:
            new_perms = cls._validate_permissions_against_catalogue(permissions, scope_type=cr.scope_type)
            cls._assert_delegation_ceiling(db, ctx.company_id, new_perms, scope_type=cr.scope_type, actor_permissions=ctx.permissions)
        else:
            new_perms = list(current_crv.permissions_json)

        new_ver = bump_role_version_and_holders(db, ctx.company_id, cr.id)
        new_crv = CompanyRoleVersion(
            company_id=ctx.company_id,
            role_id=cr.id,
            version=new_ver,
            permissions_json=new_perms,
            changed_by_user_id=ctx.user_id,
            change_reason=reason,
        )
        db.add(new_crv)
        audit.record_event(
            db=db,
            action=events.ROLE_UPDATE,
            auth_context=ctx,
            object_type=ObjectType.ROLE,
            object_id=cr.id,
            metadata={
                "role_id": cr.id,
                "role_code": cr.code,
                "previous_role_version": expected_version,
                "new_role_version": new_ver,
                "added_permissions": sorted(set(new_perms) - old_perms),
                "removed_permissions": sorted(old_perms - set(new_perms)),
                "reason": reason,
            },
        )
        db.commit()
        db.refresh(cr)
        db.refresh(new_crv)
        return cr, new_crv

    @classmethod
    def retire_company_role(
        cls,
        db: Session,
        ctx: AuthContext,
        role_id: int,
        *,
        expected_version: int,
        reason: str,
    ) -> CompanyRole:
        company = db.query(Company).filter(Company.id == ctx.company_id).with_for_update().first()
        if not company:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
        cls._assert_writes_unfrozen(company)

        cr = (
            db.query(CompanyRole)
            .filter(CompanyRole.company_id == ctx.company_id, CompanyRole.id == role_id)
            .with_for_update()
            .first()
        )
        if not cr:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Role not found.")
        if cr.owner_type == "system":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="System roles cannot be retired.")
        if not cr.is_active:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Role is already retired.")
        if int(cr.version) != expected_version:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Version conflict: expected {expected_version}, current {cr.version}.")

        active_holders = (
            db.query(func.count(UserRoleAssignment.id))
            .filter(
                UserRoleAssignment.company_id == ctx.company_id,
                UserRoleAssignment.role_id == cr.id,
                UserRoleAssignment.status == "active",
            )
            .scalar()
            or 0
        )
        if active_holders > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot retire role '{cr.code}' while {active_holders} active user(s) are assigned to it. Reassign users first.",
            )

        cr.is_active = False
        cr.retired_at = _utc_now()
        cr.updated_by = ctx.user_id
        cr.version = int(cr.version) + 1
        audit.record_event(
            db=db,
            action=events.ROLE_RETIRE,
            auth_context=ctx,
            object_type=ObjectType.ROLE,
            object_id=cr.id,
            metadata={"role_id": cr.id, "role_code": cr.code, "role_version": cr.version, "reason": reason},
        )
        db.commit()
        db.refresh(cr)
        return cr

    # ── 3. Atomic Role Assignment, Replacement & Revocation ───────────────────

    @classmethod
    def _assert_actor_branch_rbac_scope(
        cls,
        db: Session,
        *,
        company_id: int,
        actor_is_global_admin: bool,
        actor_branch_ids: Optional[Set[int]],
        target_user: User,
        role: Optional[CompanyRole] = None,
        role_permissions: Optional[Sequence[str]] = None,
        actor_permissions: Optional[Set[str]] = None,
        target_branch_ids: Optional[Sequence[int]] = None,
        is_revoke: bool = False,
    ) -> None:
        """Enforce branch-scoped authorization when a non-GLOBAL_ADMIN manages roles."""
        if actor_is_global_admin:
            return
        allowed_branches = {int(b) for b in (actor_branch_ids or set())}
        if not allowed_branches:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: No authorized branches for role management.",
            )

        if target_user.role in (UserRole.GLOBAL_ADMIN, UserRole.ADMIN):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: Branch Administrators cannot modify administrator accounts.",
            )

        existing_uras = (
            db.query(UserRoleAssignment)
            .filter(UserRoleAssignment.user_id == target_user.id, UserRoleAssignment.status == "active")
            .all()
        )
        if any(a.scope_type == "company" or (a.role or "").upper() in ("GLOBAL_ADMIN", "ADMIN") for a in existing_uras):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: Branch Administrators cannot modify administrator or company-scoped users.",
            )

        if is_revoke and any((a.role or "").upper() != "UPLOADER" for a in existing_uras):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: Branch Administrators may only revoke UPLOADER role assignments.",
            )

        user_branch_rows = (
            db.query(UserBranchAssignment.branch_id)
            .filter(UserBranchAssignment.user_id == target_user.id)
            .all()
        )
        user_branches = {int(r[0]) for r in user_branch_rows}
        if target_user.branch_id is not None:
            user_branches.add(int(target_user.branch_id))
        if not user_branches or not user_branches.issubset(allowed_branches):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: Target user belongs to branches outside your authorized scope.",
            )

        if target_branch_ids is not None:
            req_branches = {int(b) for b in target_branch_ids}
            if not req_branches.issubset(allowed_branches):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Access denied: Cannot assign branches outside your authorized scope.",
                )

        if role is not None:
            if role.scope_type != "branch" or role.code not in ("STAFF", "UPLOADER"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Access denied: Branch Administrators can only assign STAFF or UPLOADER roles.",
                )
            if role.owner_branch_id is not None and int(role.owner_branch_id) not in allowed_branches:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Access denied: Role belongs to another branch.",
                )

    @classmethod
    def assign_or_replace_user_role(
        cls,
        db: Session,
        *,
        company_id: int,
        actor_user_id: Optional[int],
        target_user_id: int,
        role_id: int,
        branch_ids: Sequence[int],
        primary_branch_id: int,
        reason: str,
        expires_at: Optional[datetime] = None,
        allow_inactive_user: bool = False,
        allow_global_admin_grant: bool = False,
        revoke_sessions: bool = True,
        actor_permissions: Optional[Set[str]] = None,
        actor_is_global_admin: bool = True,
        actor_branch_ids: Optional[Set[int]] = None,
        auto_commit: bool = True,
    ) -> UserRoleAssignment:
        """
        Atomically assign or replace a user's single active role and branch memberships.
        Enforces canonical lock order: Company -> Branches -> CompanyRole -> User.
        """
        company = db.query(Company).filter(Company.id == company_id).with_for_update().first()
        if not company:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
        cls._assert_writes_unfrozen(company)

        unique_branches = sorted({int(b) for b in branch_ids})
        if not unique_branches or int(primary_branch_id) not in unique_branches:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="primary_branch_id must be included in branch_ids.")

        locked_branches = (
            db.query(Branch)
            .filter(Branch.company_id == company_id, Branch.id.in_(unique_branches))
            .order_by(Branch.id.asc())
            .with_for_update()
            .all()
        )
        if len(locked_branches) != len(unique_branches):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="One or more branches not found in this company.")
        for br in locked_branches:
            if (br.status or "").strip().lower() != "active":
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Branch '{br.name}' is inactive.")

        role = (
            db.query(CompanyRole)
            .filter(CompanyRole.company_id == company_id, CompanyRole.id == role_id)
            .with_for_update()
            .first()
        )
        if not role:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Role not found in this company.")
        if not role.is_active:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Role '{role.code}' is retired and cannot be assigned.")

        crv = (
            db.query(CompanyRoleVersion)
            .filter(CompanyRoleVersion.role_id == role.id, CompanyRoleVersion.version == role.version)
            .first()
        )
        if not crv:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Role version snapshot missing.")

        if role.owner_type != "system":
            cls._assert_delegation_ceiling(db, company_id, crv.permissions_json, scope_type=role.scope_type, actor_permissions=actor_permissions)

        if role.requires_single_branch and len(unique_branches) != 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Role '{role.code}' requires exactly one branch membership.",
            )
        if role.owner_type == "branch" and role.owner_branch_id not in unique_branches:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Target user must belong to the role's owning branch.",
            )

        target_user = (
            db.query(User)
            .filter(User.company_id == company_id, User.id == target_user_id)
            .with_for_update()
            .first()
        )
        if not target_user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found in this company.")

        cls._assert_actor_branch_rbac_scope(
            db,
            company_id=company_id,
            actor_is_global_admin=actor_is_global_admin,
            actor_branch_ids=actor_branch_ids,
            target_user=target_user,
            role=role,
            role_permissions=crv.permissions_json or [],
            actor_permissions=actor_permissions,
            target_branch_ids=unique_branches,
        )
        if not allow_inactive_user and target_user.status != AccountStatus.ACTIVE:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot assign active role to an inactive user.")

        exp_naive = _to_naive_utc(expires_at)
        if exp_naive is not None and exp_naive <= _utc_now():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="expires_at must be in the future.")

        active_uras = (
            db.query(UserRoleAssignment)
            .filter(UserRoleAssignment.user_id == target_user.id, UserRoleAssignment.status == "active")
            .with_for_update()
            .all()
        )
        old_role: Optional[CompanyRole] = None
        if active_uras and active_uras[0].role_id:
            old_role = db.query(CompanyRole).filter(CompanyRole.id == active_uras[0].role_id).first()

        # GLOBAL_ADMIN grant/transfer guard: requires approved request (allow_global_admin_grant=True)
        # if another active GLOBAL_ADMIN already exists in the company.
        if role.code == "GLOBAL_ADMIN" and (not old_role or old_role.code != "GLOBAL_ADMIN") and not allow_global_admin_grant:
            existing_ga = (
                db.query(UserRoleAssignment.id)
                .join(CompanyRole, CompanyRole.id == UserRoleAssignment.role_id)
                .filter(
                    UserRoleAssignment.company_id == company_id,
                    UserRoleAssignment.status == "active",
                    CompanyRole.code == "GLOBAL_ADMIN",
                )
                .first()
            )
            if existing_ga:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Granting GLOBAL_ADMIN requires four-eyes approval via role_change_requests.",
                )

        cls._validate_last_admin_protections(db, company_id, target_user, old_role, role, unique_branches)

        now = _utc_now()
        for prev in active_uras:
            prev.status = "revoked"
            prev.revoked_at = now
            prev.revoked_by = actor_user_id
            prev.revoke_reason = reason

        # Sync user_branch_assignments & users.branch_id
        db.query(UserBranchAssignment).filter(UserBranchAssignment.user_id == target_user.id).delete(synchronize_session=False)
        for bid in unique_branches:
            db.add(
                UserBranchAssignment(
                    company_id=company_id,
                    user_id=target_user.id,
                    branch_id=bid,
                    is_primary=(bid == int(primary_branch_id)),
                    created_by=actor_user_id,
                )
            )
        target_user.branch_id = int(primary_branch_id)
        if role.code in ("GLOBAL_ADMIN", "ADMIN", "STAFF", "UPLOADER"):
            target_user.role = UserRole(role.code)
        else:
            target_user.role = UserRole.ADMIN if role.scope_type == "branch" else UserRole.GLOBAL_ADMIN

        scope_type = role.scope_type
        scope_id = company_id if scope_type == "company" else int(primary_branch_id)
        new_ura = UserRoleAssignment(
            company_id=company_id,
            user_id=target_user.id,
            role_id=role.id,
            role=role.code,
            scope_type=scope_type,
            scope_id=scope_id,
            status="active",
            expires_at=exp_naive,
            created_by=actor_user_id,
        )
        db.add(new_ura)
        db.flush()

        bump_user_authz_version(db, target_user.id, revoke_sessions=revoke_sessions, reason="role_assigned_or_replaced")

        if actor_user_id is not None:
            audit.record(
                db=db,
                action=events.ROLE_ASSIGN,
                actor_type=ActorType.COMPANY_USER,
                actor_id=actor_user_id,
                company_id=company_id,
                branch_id=int(primary_branch_id),
                object_type=ObjectType.USER,
                object_id=target_user.id,
                metadata={
                    "previous_role_id": old_role.id if old_role else None,
                    "new_role_id": role.id,
                    "role_code": role.code,
                    "role_version": role.version,
                    "scope_type": scope_type,
                    "expires_at": exp_naive.isoformat() if exp_naive else None,
                    "reason": reason,
                },
            )

        if auto_commit:
            db.commit()
            db.refresh(new_ura)
        return new_ura

    @classmethod
    def revoke_user_role(
        cls,
        db: Session,
        *,
        company_id: int,
        actor_user_id: int,
        target_user_id: int,
        reason: str,
        actor_is_global_admin: bool = True,
        actor_branch_ids: Optional[Set[int]] = None,
        auto_commit: bool = True,
    ) -> None:
        company = db.query(Company).filter(Company.id == company_id).with_for_update().first()
        if not company:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
        cls._assert_writes_unfrozen(company)

        target_user = (
            db.query(User)
            .filter(User.company_id == company_id, User.id == target_user_id)
            .with_for_update()
            .first()
        )
        if not target_user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found in this company.")

        cls._assert_actor_branch_rbac_scope(
            db,
            company_id=company_id,
            actor_is_global_admin=actor_is_global_admin,
            actor_branch_ids=actor_branch_ids,
            target_user=target_user,
            is_revoke=True,
        )

        active_uras = (
            db.query(UserRoleAssignment)
            .filter(UserRoleAssignment.user_id == target_user.id, UserRoleAssignment.status == "active")
            .with_for_update()
            .all()
        )
        if not active_uras:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User has no active role assignment.")

        old_role = db.query(CompanyRole).filter(CompanyRole.id == active_uras[0].role_id).first() if active_uras[0].role_id else None
        cls._validate_last_admin_protections(db, company_id, target_user, old_role, None, [])

        now = _utc_now()
        for prev in active_uras:
            prev.status = "revoked"
            prev.revoked_at = now
            prev.revoked_by = actor_user_id
            prev.revoke_reason = reason

        bump_user_authz_version(db, target_user.id, revoke_sessions=True, reason="role_revoked")
        audit.record(
            db=db,
            action=events.ROLE_REMOVE,
            actor_type=ActorType.COMPANY_USER,
            actor_id=actor_user_id,
            company_id=company_id,
            branch_id=target_user.branch_id,
            object_type=ObjectType.USER,
            object_id=target_user.id,
            metadata={
                "previous_role_id": old_role.id if old_role else None,
                "role_code": old_role.code if old_role else active_uras[0].role,
                "revoke_reason": reason,
            },
        )
        if auto_commit:
            db.commit()

    # ── 4. Branch Admin: Direct UPLOADER & Role Requests ──────────────────────

    @classmethod
    def branch_assign_standard_role(
        cls,
        db: Session,
        ctx: AuthContext,
        *,
        target_user_id: int,
        branch_id: int,
        role_code: str,
        reason: str,
        expires_at: Optional[datetime] = None,
    ) -> UserRoleAssignment:
        """Allow Branch Admin to assign STAFF or UPLOADER to a single-branch non-admin user."""
        normalized_role = (role_code or "").strip().upper()
        if normalized_role not in ("STAFF", "UPLOADER"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Branch Admin may only directly assign STAFF or UPLOADER.",
            )

        authorized_branches = ctx.assigned_branch_ids
        if branch_id not in authorized_branches:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Branch is outside your authorized scope.")

        cls.ensure_company_system_roles(db, ctx.company_id)
        target_user = db.query(User).filter(User.company_id == ctx.company_id, User.id == target_user_id).first()
        if not target_user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

        # Target user must belong to EXACTLY ONE branch and that branch must be `branch_id`
        memberships = [
            bid for (bid,) in db.query(UserBranchAssignment.branch_id)
            .filter(UserBranchAssignment.user_id == target_user.id)
            .all()
        ]
        if not memberships:
            memberships = [target_user.branch_id]
        if len(memberships) != 1 or memberships[0] != branch_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Branch Admin can assign {normalized_role} only to users with a single branch membership in the authorized branch.",
            )

        # Block Branch Admin from reassigning ADMIN / GLOBAL_ADMIN
        active_ura = (
            db.query(UserRoleAssignment)
            .filter(UserRoleAssignment.user_id == target_user.id, UserRoleAssignment.status == "active")
            .first()
        )
        if active_ura and active_ura.role in ("GLOBAL_ADMIN", "ADMIN"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Branch Admin cannot alter administrator role assignments.")

        target_role = (
            db.query(CompanyRole)
            .filter(CompanyRole.company_id == ctx.company_id, CompanyRole.code == normalized_role)
            .one()
        )
        return cls.assign_or_replace_user_role(
            db,
            company_id=ctx.company_id,
            actor_user_id=ctx.user_id,
            target_user_id=target_user_id,
            role_id=target_role.id,
            branch_ids=[branch_id],
            primary_branch_id=branch_id,
            expires_at=expires_at,
            reason=reason,
            actor_permissions=ctx.permissions,
            actor_is_global_admin=ctx.is_global_admin,
            actor_branch_ids=set(ctx.assigned_branch_ids),
        )

    @classmethod
    def branch_assign_uploader(
        cls,
        db: Session,
        ctx: AuthContext,
        *,
        target_user_id: int,
        branch_id: int,
        reason: str,
        expires_at: Optional[datetime] = None,
    ) -> UserRoleAssignment:
        return cls.branch_assign_standard_role(
            db,
            ctx,
            target_user_id=target_user_id,
            branch_id=branch_id,
            role_code="UPLOADER",
            reason=reason,
            expires_at=expires_at,
        )

    @classmethod
    def branch_revoke_uploader(
        cls,
        db: Session,
        ctx: AuthContext,
        *,
        target_user_id: int,
        reason: str,
    ) -> None:
        authorized_branches = ctx.assigned_branch_ids
        target_user = db.query(User).filter(User.company_id == ctx.company_id, User.id == target_user_id).first()
        if not target_user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
        memberships = {
            bid for (bid,) in db.query(UserBranchAssignment.branch_id)
            .filter(UserBranchAssignment.user_id == target_user.id)
            .all()
        } or {target_user.branch_id}
        if not memberships.issubset(authorized_branches):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Target user belongs to branches outside your scope.")

        active_ura = (
            db.query(UserRoleAssignment)
            .filter(UserRoleAssignment.user_id == target_user.id, UserRoleAssignment.status == "active")
            .first()
        )
        if not active_ura or active_ura.role != "UPLOADER":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Branch Admin may directly revoke UPLOADER role only.")

        cls.revoke_user_role(
            db,
            company_id=ctx.company_id,
            actor_user_id=ctx.user_id,
            target_user_id=target_user_id,
            reason=reason,
            actor_is_global_admin=ctx.is_global_admin,
            actor_branch_ids=set(ctx.assigned_branch_ids),
        )

    # ── 5. Role Change Request & Approval Workflow ────────────────────────────

    @classmethod
    def submit_role_change_request(
        cls,
        db: Session,
        ctx: AuthContext,
        *,
        request_type: str,
        branch_id: Optional[int],
        target_role_id: Optional[int],
        target_user_id: Optional[int],
        expected_role_version: Optional[int],
        proposed_name: Optional[str],
        proposed_description: Optional[str],
        requested_permissions: Optional[Sequence[str]],
        reason: str,
    ) -> RoleChangeRequest:
        company = db.query(Company).filter(Company.id == ctx.company_id).first()
        if not company:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
        cls._assert_writes_unfrozen(company)

        if request_type in ("create_branch_role", "update_branch_role"):
            if branch_id is None or (not ctx.is_global_admin and branch_id not in ctx.assigned_branch_ids):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Branch is outside your authorized scope.")
            br = db.query(Branch).filter(Branch.company_id == ctx.company_id, Branch.id == branch_id, Branch.status == "active").first()
            if not br:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Active branch not found.")
            if not requested_permissions:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="requested_permissions cannot be empty.")
            validated_perms = cls._validate_permissions_against_catalogue(requested_permissions, scope_type="branch")
            if request_type == "update_branch_role":
                cr = db.query(CompanyRole).filter(CompanyRole.company_id == ctx.company_id, CompanyRole.id == target_role_id).first()
                if not cr or cr.owner_type != "branch" or cr.owner_branch_id != branch_id:
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Can only request updates to a branch-owned role of this branch.")
                if expected_role_version is None or int(cr.version) != expected_role_version:
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Stale expected_role_version.")
        elif request_type in ("assign_user_role", "grant_global_admin"):
            validated_perms = None
            if target_user_id is None or target_role_id is None:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="target_user_id and target_role_id are required.")
        else:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported request_type.")

        digest = _canonical_payload_sha256({
            "request_type": request_type,
            "branch_id": branch_id,
            "target_role_id": target_role_id,
            "target_user_id": target_user_id,
            "expected_role_version": expected_role_version,
            "proposed_name": proposed_name,
            "requested_permissions": validated_perms,
        })

        req = RoleChangeRequest(
            company_id=ctx.company_id,
            branch_id=branch_id,
            requester_id=ctx.user_id,
            target_user_id=target_user_id,
            target_role_id=target_role_id,
            request_type=request_type,
            expected_role_version=expected_role_version,
            proposed_name=proposed_name,
            proposed_description=proposed_description,
            requested_permissions_json=validated_perms,
            payload_sha256=digest,
            status="pending_review",
            reason=reason,
        )
        db.add(req)
        db.flush()
        audit.record_event(
            db=db,
            action=events.ROLE_REQUEST_SUBMIT,
            auth_context=ctx,
            object_type=ObjectType.ROLE_REQUEST,
            object_id=req.id,
            metadata={"request_type": request_type, "branch_id": branch_id, "reason": reason},
        )
        db.commit()
        db.refresh(req)
        return req

    @classmethod
    def approve_role_change_request(
        cls,
        db: Session,
        reviewer_ctx: Union[AuthContext, MasterAdminContext],
        request_id: int,
        *,
        company_id: Optional[int] = None,
        decision_reason: str = "Approved",
        totp_code: Optional[str] = None,
    ) -> RoleChangeRequest:
        is_ma = isinstance(reviewer_ctx, MasterAdminContext)
        target_co_id = company_id if is_ma else reviewer_ctx.company_id
        if target_co_id is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="company_id is required.")

        company = db.query(Company).filter(Company.id == target_co_id).with_for_update().first()
        if not company:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
        cls._assert_writes_unfrozen(company)

        req = (
            db.query(RoleChangeRequest)
            .filter(RoleChangeRequest.company_id == target_co_id, RoleChangeRequest.id == request_id)
            .with_for_update()
            .first()
        )
        if not req:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Role change request not found.")
        if req.status != "pending_review":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Request is in status '{req.status}', expected 'pending_review'.")
        if not is_ma and req.requester_id == reviewer_ctx.user_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Self-approval is strictly prohibited.")

        # Verify requester still exists & active
        requester = db.query(User).filter(User.company_id == target_co_id, User.id == req.requester_id).first()
        if not requester or requester.status != AccountStatus.ACTIVE:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Requester is no longer active.")

        # Enforce MFA verification when reviewer has MFA enabled (or for GLOBAL_ADMIN grants)
        if not is_ma and MfaService.is_mfa_enabled(db, "user", reviewer_ctx.user_id):
            if not totp_code:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="MFA TOTP verification code is required to approve this request.")
            MfaService.verify_totp_code(db, "user", reviewer_ctx.user_id, totp_code)

        if req.request_type == "create_branch_role":
            if is_ma:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Master Admin cannot approve ordinary branch custom roles.")
            perms = cls._validate_permissions_against_catalogue(req.requested_permissions_json or [], scope_type="branch")
            cls._assert_delegation_ceiling(db, target_co_id, perms, scope_type="branch", actor_permissions=reviewer_ctx.permissions)
            code = f"BR{req.branch_id}_{req.id}_{req.proposed_name[:16].upper().replace(' ', '_')}"
            cr = CompanyRole(
                company_id=target_co_id,
                code=code,
                name=req.proposed_name or f"Branch {req.branch_id} Role #{req.id}",
                description=req.proposed_description,
                scope_type="branch",
                owner_type="branch",
                owner_branch_id=req.branch_id,
                requires_single_branch=False,
                is_active=True,
                version=1,
                created_by=reviewer_ctx.user_id,
                updated_by=reviewer_ctx.user_id,
            )
            db.add(cr)
            db.flush()
            db.add(
                CompanyRoleVersion(
                    company_id=target_co_id,
                    role_id=cr.id,
                    version=1,
                    permissions_json=perms,
                    changed_by_user_id=reviewer_ctx.user_id,
                    change_reason=f"Approved request #{req.id}: {decision_reason}",
                )
            )
            req.target_role_id = cr.id
        elif req.request_type == "update_branch_role":
            if is_ma:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Master Admin cannot approve ordinary branch custom roles.")
            cr = (
                db.query(CompanyRole)
                .filter(CompanyRole.company_id == target_co_id, CompanyRole.id == req.target_role_id)
                .with_for_update()
                .first()
            )
            if not cr or not cr.is_active or cr.owner_type != "branch" or cr.owner_branch_id != req.branch_id:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Target branch-owned role is no longer eligible.")
            if int(cr.version) != req.expected_role_version:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Role version changed concurrently; stale request cannot be applied.")
            perms = cls._validate_permissions_against_catalogue(req.requested_permissions_json or [], scope_type="branch")
            cls._assert_delegation_ceiling(db, target_co_id, perms, scope_type="branch", actor_permissions=reviewer_ctx.permissions)
            new_ver = bump_role_version_and_holders(db, target_co_id, cr.id)
            db.add(
                CompanyRoleVersion(
                    company_id=target_co_id,
                    role_id=cr.id,
                    version=new_ver,
                    permissions_json=perms,
                    changed_by_user_id=reviewer_ctx.user_id,
                    change_reason=f"Approved request #{req.id}: {decision_reason}",
                )
            )
        elif req.request_type == "grant_global_admin":
            ga_role = db.query(CompanyRole).filter(CompanyRole.company_id == target_co_id, CompanyRole.id == req.target_role_id, CompanyRole.code == "GLOBAL_ADMIN").first()
            if not ga_role:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="GLOBAL_ADMIN role not found.")
            target_u = db.query(User).filter(User.company_id == target_co_id, User.id == req.target_user_id).first()
            if not target_u:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Target user not found.")
            cls.assign_or_replace_user_role(
                db,
                company_id=target_co_id,
                actor_user_id=None if is_ma else reviewer_ctx.user_id,
                target_user_id=req.target_user_id,
                role_id=ga_role.id,
                branch_ids=[target_u.branch_id],
                primary_branch_id=target_u.branch_id,
                reason=f"Approved GLOBAL_ADMIN grant request #{req.id}: {decision_reason}",
                allow_global_admin_grant=True,
                auto_commit=False,
            )

        now = _utc_now()
        req.status = "applied"
        req.decision_reason = decision_reason
        req.reviewed_at = now
        req.applied_at = now
        if is_ma:
            req.reviewer_master_admin_id = reviewer_ctx.admin_id
        else:
            req.reviewer_user_id = reviewer_ctx.user_id

        audit.record(
            db=db,
            action=events.ROLE_REQUEST_APPROVE,
            actor_type=ActorType.MASTER_ADMIN if is_ma else ActorType.COMPANY_USER,
            actor_id=reviewer_ctx.admin_id if is_ma else reviewer_ctx.user_id,
            company_id=target_co_id,
            branch_id=req.branch_id,
            object_type=ObjectType.ROLE_REQUEST,
            object_id=req.id,
            metadata={
                "request_type": req.request_type,
                "role_id": req.target_role_id,
                "decision_reason": decision_reason,
                "reviewer_type": "master_admin" if is_ma else "company_user",
            },
        )
        db.commit()
        db.refresh(req)
        return req

    @classmethod
    def reject_role_change_request(
        cls,
        db: Session,
        reviewer_ctx: Union[AuthContext, MasterAdminContext],
        request_id: int,
        *,
        company_id: Optional[int] = None,
        decision_reason: str,
    ) -> RoleChangeRequest:
        is_ma = isinstance(reviewer_ctx, MasterAdminContext)
        target_co_id = company_id if is_ma else reviewer_ctx.company_id
        req = (
            db.query(RoleChangeRequest)
            .filter(RoleChangeRequest.company_id == target_co_id, RoleChangeRequest.id == request_id)
            .with_for_update()
            .first()
        )
        if not req:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Role change request not found.")
        if req.status != "pending_review":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Request is '{req.status}', cannot reject.")
        if not is_ma and req.requester_id == reviewer_ctx.user_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot review your own request.")

        req.status = "rejected"
        req.decision_reason = decision_reason
        req.reviewed_at = _utc_now()
        if is_ma:
            req.reviewer_master_admin_id = reviewer_ctx.admin_id
        else:
            req.reviewer_user_id = reviewer_ctx.user_id

        audit.record(
            db=db,
            action=events.ROLE_REQUEST_REJECT,
            actor_type=ActorType.MASTER_ADMIN if is_ma else ActorType.COMPANY_USER,
            actor_id=reviewer_ctx.admin_id if is_ma else reviewer_ctx.user_id,
            company_id=target_co_id,
            branch_id=req.branch_id,
            object_type=ObjectType.ROLE_REQUEST,
            object_id=req.id,
            metadata={"request_type": req.request_type, "decision_reason": decision_reason},
        )
        db.commit()
        db.refresh(req)
        return req
