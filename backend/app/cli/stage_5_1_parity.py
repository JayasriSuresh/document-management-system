"""
Stage 5.1 — Idempotent Administrator Snapshot & CompanyAdminPolicy Parity Remediation.

Capabilities:
  - Export pre-change backup with SHA-256 checksum verification
  - Sync system role snapshots (GLOBAL_ADMIN, ADMIN, STAFF, UPLOADER) via new immutable CompanyRoleVersion rows
  - Sync CompanyAdminPolicy rows for Phase 3 permissions respecting PLATFORM_TENANT_PROHIBITED and delegation rules
  - Mark the 10 identified test-artifact users INACTIVE (Option B; zero deletions, zero artificial STAFF assignments)
  - Support safe rollback preserving immutable v2+ CompanyRoleVersion snapshots
"""

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import func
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
from app.auth.permissions import (
    ALL_PERMISSIONS,
    INVOICE_SALES_MANAGE_ALL_DRAFTS,
    PERMISSION_POLICY_MANAGE,
    ROLE_APPROVE_REQUEST,
    ROLE_ASSIGN,
    ROLE_CREATE,
    ROLE_REQUEST_CHANGE,
    ROLE_RETIRE,
    ROLE_REVOKE,
    ROLE_UPDATE,
    ROLE_VIEW,
)
from app.auth.role_permissions import get_permissions_for_role
from app.database import SessionLocal
from app.models import (
    AccountStatus,
    Company,
    CompanyAdminPolicy,
    CompanyRole,
    CompanyRoleVersion,
    User,
    UserRoleAssignment,
)

TEST_ARTIFACT_USER_IDS = (14443, 14585, 14766, 15048, 15204, 15244, 15250, 15451, 15666, 15840)

PHASE3_POLICY_SPEC: Dict[str, Dict[str, Any]] = {
    PERMISSION_POLICY_MANAGE: {"can_exercise": False, "can_delegate": False, "max_delegatable_scope": "branch"},
    ROLE_REQUEST_CHANGE: {"can_exercise": False, "can_delegate": True, "max_delegatable_scope": "branch"},
    ROLE_VIEW: {"can_exercise": True, "can_delegate": True, "max_delegatable_scope": "branch"},
    ROLE_ASSIGN: {"can_exercise": True, "can_delegate": True, "max_delegatable_scope": "branch"},
    ROLE_REVOKE: {"can_exercise": True, "can_delegate": True, "max_delegatable_scope": "branch"},
    ROLE_CREATE: {"can_exercise": True, "can_delegate": False, "max_delegatable_scope": "company"},
    ROLE_UPDATE: {"can_exercise": True, "can_delegate": False, "max_delegatable_scope": "company"},
    ROLE_RETIRE: {"can_exercise": True, "can_delegate": False, "max_delegatable_scope": "company"},
    ROLE_APPROVE_REQUEST: {"can_exercise": True, "can_delegate": False, "max_delegatable_scope": "company"},
    INVOICE_SALES_MANAGE_ALL_DRAFTS: {"can_exercise": True, "can_delegate": True, "max_delegatable_scope": "branch"},
}


def export_stage_5_1_backup(
    db: Session,
    backup_path: Path,
    *,
    company_ids: Sequence[int] = (24, 40),
    test_user_ids: Sequence[int] = TEST_ARTIFACT_USER_IDS,
) -> Dict[str, Any]:
    """Export affected Company, CompanyRole, CompanyAdminPolicy, and User records with SHA-256 checksum."""
    payload: Dict[str, Any] = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "companies": [],
        "roles": [],
        "policies": [],
        "users": [],
    }
    for cid in company_ids:
        comp = db.query(Company).filter(Company.id == cid).first()
        if not comp:
            continue
        payload["companies"].append({
            "id": comp.id,
            "rbac_mode": comp.rbac_mode,
            "admin_policy_version": int(comp.admin_policy_version or 1),
        })
        for r in db.query(CompanyRole).filter(CompanyRole.company_id == cid).order_by(CompanyRole.id.asc()).all():
            payload["roles"].append({
                "id": r.id,
                "company_id": r.company_id,
                "code": r.code,
                "version": int(r.version or 1),
                "is_active": bool(r.is_active),
            })
        for p in db.query(CompanyAdminPolicy).filter(CompanyAdminPolicy.company_id == cid).order_by(CompanyAdminPolicy.permission_code.asc()).all():
            payload["policies"].append({
                "id": p.id,
                "company_id": p.company_id,
                "permission_code": p.permission_code,
                "can_exercise": bool(p.can_exercise),
                "can_delegate": bool(p.can_delegate),
                "max_delegatable_scope": p.max_delegatable_scope,
            })

    for uid in test_user_ids:
        u = db.query(User).filter(User.id == uid).first()
        if u:
            payload["users"].append({
                "id": u.id,
                "company_id": u.company_id,
                "email": u.email,
                "status": u.status.value if hasattr(u.status, "value") else str(u.status),
                "authz_version": int(getattr(u, "authz_version", 1) or 1),
            })

    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    checksum = hashlib.sha256(canonical).hexdigest()
    envelope = {"checksum_sha256": checksum, "data": payload}
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path.write_text(json.dumps(envelope, indent=2), encoding="utf-8")
    return envelope


def verify_stage_5_1_backup(backup_path: Path) -> Dict[str, Any]:
    envelope = json.loads(backup_path.read_text(encoding="utf-8"))
    canonical = json.dumps(envelope["data"], sort_keys=True, separators=(",", ":")).encode("utf-8")
    actual = hashlib.sha256(canonical).hexdigest()
    if actual != envelope.get("checksum_sha256"):
        raise ValueError(f"Backup checksum mismatch: expected {envelope.get('checksum_sha256')}, got {actual}")
    return envelope["data"]


def apply_stage_5_1_parity(
    db: Session,
    *,
    company_ids: Sequence[int] = (24, 40),
    test_user_ids: Sequence[int] = TEST_ARTIFACT_USER_IDS,
) -> Dict[str, Any]:
    """Idempotently bring system role snapshots and CompanyAdminPolicy rows into parity."""
    summary: Dict[str, Any] = {"roles_updated": [], "policies_changed": {}, "users_deactivated": []}

    for cid in company_ids:
        comp = db.query(Company).filter(Company.id == cid).with_for_update().first()
        if not comp:
            continue

        # 1. System role snapshot parity (never modifies existing CompanyRoleVersion rows; creates max+1)
        roles = (
            db.query(CompanyRole)
            .filter(CompanyRole.company_id == cid, CompanyRole.owner_type == "system")
            .order_by(CompanyRole.id.asc())
            .with_for_update()
            .all()
        )
        for role in roles:
            expected = get_permissions_for_role(role.code) - PLATFORM_TENANT_PROHIBITED
            if role.scope_type == "branch":
                expected -= COMPANY_ONLY_PERMISSIONS
            expected_sorted = sorted(expected)

            current_crv = (
                db.query(CompanyRoleVersion)
                .filter(
                    CompanyRoleVersion.company_id == cid,
                    CompanyRoleVersion.role_id == role.id,
                    CompanyRoleVersion.version == role.version,
                )
                .first()
            )
            current_perms = set(current_crv.permissions_json or []) if current_crv else set()
            if current_perms != set(expected_sorted):
                max_ver = (
                    db.query(func.max(CompanyRoleVersion.version))
                    .filter(CompanyRoleVersion.company_id == cid, CompanyRoleVersion.role_id == role.id)
                    .scalar()
                    or 0
                )
                next_ver = int(max_ver) + 1
                db.add(
                    CompanyRoleVersion(
                        company_id=cid,
                        role_id=role.id,
                        version=next_ver,
                        permissions_json=expected_sorted,
                        change_reason="Stage 5.1 Phase 3 permission parity backfill",
                    )
                )
                role.version = next_ver
                holder_ids = [
                    uid for (uid,) in db.query(UserRoleAssignment.user_id)
                    .filter(
                        UserRoleAssignment.company_id == cid,
                        UserRoleAssignment.role_id == role.id,
                        UserRoleAssignment.status == "active",
                    )
                    .all()
                ]
                if holder_ids:
                    db.query(User).filter(User.id.in_(holder_ids)).update(
                        {User.authz_version: User.authz_version + 1},
                        synchronize_session=False,
                    )
                audit.record(
                    db=db,
                    action=events.ROLE_UPDATE,
                    actor_type=ActorType.SYSTEM,
                    company_id=cid,
                    object_type=ObjectType.ROLE,
                    object_id=role.id,
                    metadata={"code": role.code, "new_version": next_ver, "reason": "stage_5_1_parity"},
                )
                summary["roles_updated"].append({"company_id": cid, "role_id": role.id, "code": role.code, "new_version": next_ver})

        # 2. CompanyAdminPolicy parity
        existing_pols = {
            p.permission_code: p
            for p in db.query(CompanyAdminPolicy)
            .filter(CompanyAdminPolicy.company_id == cid)
            .with_for_update()
            .all()
        }
        pol_changes = 0
        for perm in sorted(ALL_PERMISSIONS):
            if perm in PHASE3_POLICY_SPEC:
                spec = PHASE3_POLICY_SPEC[perm]
            elif perm in PLATFORM_TENANT_PROHIBITED:
                spec = {"can_exercise": False, "can_delegate": False, "max_delegatable_scope": "branch"}
            else:
                legacy_ga = get_permissions_for_role("GLOBAL_ADMIN")
                spec = {
                    "can_exercise": perm in legacy_ga,
                    "can_delegate": perm in legacy_ga,
                    "max_delegatable_scope": "company" if perm in legacy_ga else "branch",
                }

            row = existing_pols.get(perm)
            if row is None:
                db.add(
                    CompanyAdminPolicy(
                        company_id=cid,
                        permission_code=perm,
                        can_exercise=spec["can_exercise"],
                        can_delegate=spec["can_delegate"],
                        max_delegatable_scope=spec["max_delegatable_scope"],
                    )
                )
                pol_changes += 1
            elif perm in PHASE3_POLICY_SPEC:
                if (
                    bool(row.can_exercise) != bool(spec["can_exercise"])
                    or bool(row.can_delegate) != bool(spec["can_delegate"])
                    or row.max_delegatable_scope != spec["max_delegatable_scope"]
                ):
                    row.can_exercise = spec["can_exercise"]
                    row.can_delegate = spec["can_delegate"]
                    row.max_delegatable_scope = spec["max_delegatable_scope"]
                    pol_changes += 1

        if pol_changes > 0:
            new_pol_ver = bump_company_policy_version(db, cid)
            ga_role = db.query(CompanyRole).filter_by(company_id=cid, code="GLOBAL_ADMIN").first()
            if ga_role:
                ga_holders = [
                    uid for (uid,) in db.query(UserRoleAssignment.user_id)
                    .filter(
                        UserRoleAssignment.company_id == cid,
                        UserRoleAssignment.role_id == ga_role.id,
                        UserRoleAssignment.status == "active",
                    )
                    .all()
                ]
                if ga_holders:
                    db.query(User).filter(User.id.in_(ga_holders)).update(
                        {User.authz_version: User.authz_version + 1},
                        synchronize_session=False,
                    )
            audit.record(
                db=db,
                action=events.PERMISSION_POLICY_UPDATE,
                actor_type=ActorType.SYSTEM,
                company_id=cid,
                object_type=ObjectType.PERMISSION_POLICY,
                object_id=cid,
                metadata={"admin_policy_version": new_pol_ver, "changed_rows": pol_changes, "reason": "stage_5_1_parity"},
            )
            summary["policies_changed"][cid] = {"changed_rows": pol_changes, "admin_policy_version": new_pol_ver}

    # 3. Option B: Mark identified test-artifact users INACTIVE (do not delete, do not grant artificial roles)
    for uid in test_user_ids:
        u = db.query(User).filter(User.id == uid).with_for_update().first()
        if not u or u.status == AccountStatus.INACTIVE:
            continue
        active_ura_count = db.query(UserRoleAssignment).filter(
            UserRoleAssignment.user_id == u.id, UserRoleAssignment.status == "active"
        ).count()
        if active_ura_count > 0:
            continue
        u.status = AccountStatus.INACTIVE
        bump_user_authz_version(db, u.id, revoke_sessions=False, reason="stage_5_1_deactivate_test_artifact")
        audit.record(
            db=db,
            action=events.USER_DEACTIVATE,
            actor_type=ActorType.SYSTEM,
            company_id=u.company_id,
            object_type=ObjectType.USER,
            object_id=u.id,
            metadata={"reason": "stage_5_1_test_artifact_cleanup"},
        )
        summary["users_deactivated"].append(u.id)

    db.flush()
    return summary


def rollback_stage_5_1(db: Session, backup_path: Path) -> Dict[str, Any]:
    """Restore role versions, CompanyAdminPolicy rows, and user statuses from verified backup without deleting v2+ snapshots."""
    data = verify_stage_5_1_backup(backup_path)
    restored = {"roles": 0, "policies": 0, "users": 0}
    for r_item in data["roles"]:
        role = db.query(CompanyRole).filter_by(id=r_item["id"], company_id=r_item["company_id"]).with_for_update().first()
        if role and int(role.version or 1) != r_item["version"]:
            role.version = r_item["version"]
            restored["roles"] += 1
    by_cid_pols: Dict[int, List[Dict[str, Any]]] = {}
    for p_item in data["policies"]:
        by_cid_pols.setdefault(p_item["company_id"], []).append(p_item)
    for cid, pols in by_cid_pols.items():
        keep_codes = {p["permission_code"] for p in pols}
        db.query(CompanyAdminPolicy).filter(
            CompanyAdminPolicy.company_id == cid,
            ~CompanyAdminPolicy.permission_code.in_(keep_codes),
        ).delete(synchronize_session=False)
        for p_item in pols:
            row = db.query(CompanyAdminPolicy).filter_by(
                company_id=cid, permission_code=p_item["permission_code"]
            ).with_for_update().first()
            if row:
                row.can_exercise = p_item["can_exercise"]
                row.can_delegate = p_item["can_delegate"]
                row.max_delegatable_scope = p_item["max_delegatable_scope"]
                restored["policies"] += 1
        bump_company_policy_version(db, cid)
    for u_item in data["users"]:
        u = db.query(User).filter_by(id=u_item["id"]).with_for_update().first()
        if u:
            u.status = AccountStatus(u_item["status"])
            bump_user_authz_version(db, u.id, revoke_sessions=False, reason="stage_5_1_rollback")
            restored["users"] += 1
    db.flush()
    return restored


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Stage 5.1 RBAC Parity Remediation")
    parser.add_argument("--backup", type=str, required=True)
    parser.add_argument("--rollback", action="store_true")
    args = parser.parse_args()
    session = SessionLocal()
    try:
        bpath = Path(args.backup)
        if args.rollback:
            res = rollback_stage_5_1(session, bpath)
            session.commit()
            print("ROLLBACK_OK:", json.dumps(res))
        else:
            env = export_stage_5_1_backup(session, bpath)
            verify_stage_5_1_backup(bpath)
            res = apply_stage_5_1_parity(session)
            session.commit()
            print("BACKUP_SHA256:", env["checksum_sha256"])
            print("APPLY_OK:", json.dumps(res))
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
