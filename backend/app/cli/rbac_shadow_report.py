"""
Stage 5.3 — Dynamic RBAC Shadow Monitoring & Pilot Readiness Assessment (Read-Only).

Capabilities:
  1. Parse structured RBAC_SHADOW_* JSON log events and summarize mismatch rates/categories.
  2. Read-only pilot readiness assessment for any company (e.g., Company 24, Company 40):
     - Role & assignment integrity (single active role, non-null role_id, active role, expiry, cross-company, branch membership)
     - Permission & CompanyAdminPolicy parity (built-in snapshots vs code-owned catalogue, platform-prohibited checks)
     - Live Dynamic RBAC evaluator verification across all active users
     - Verdict: READY | READY WITH CONDITIONS | NOT READY
  3. Never modifies company rbac_mode, snapshots, policies, or user assignments.
"""

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth.dynamic_rbac import (
    COMPANY_ONLY_PERMISSIONS,
    PLATFORM_TENANT_PROHIBITED,
    aggregate_shadow_events,
    resolve_dynamic_authz,
    shadow_stats,
)
from app.auth.permissions import ALL_PERMISSIONS
from app.auth.role_permissions import get_permissions_for_role
from app.database import SessionLocal
from app.models import (
    AccountStatus,
    Branch,
    Company,
    CompanyAdminPolicy,
    CompanyRole,
    CompanyRoleVersion,
    User,
    UserBranchAssignment,
    UserRoleAssignment,
)


def discover_shadow_log_files(log_path: Path) -> List[Path]:
    """
    Discover rotated shadow log files (`<name>.<N>`) and the active file in
    chronological order (oldest `.N` -> `.1` -> active `log_path`).
    """
    rotated: List[tuple[int, Path]] = []
    if log_path.parent.exists():
        prefix = f"{log_path.name}."
        for entry in log_path.parent.iterdir():
            if entry.name.startswith(prefix):
                suffix = entry.name[len(prefix):]
                if suffix.isdigit():
                    rotated.append((int(suffix), entry))
    rotated.sort(key=lambda item: item[0], reverse=True)
    ordered = [p for _, p in rotated]
    if log_path.exists():
        ordered.append(log_path)
    return ordered


def parse_shadow_log_file(log_path: Path, *, company_id: Optional[int] = None) -> Dict[str, Any]:
    """
    Parse structured RBAC_SHADOW_MATCH/MISMATCH/ERROR JSON lines across the active
    log file and all retained rotated backups (`.N .. .1`) in chronological order.
    """
    files = discover_shadow_log_files(log_path)
    if not files:
        summary = aggregate_shadow_events([])
        summary["monitoring_status"] = "log_file_missing"
        summary["log_path"] = str(log_path)
        summary["files_inspected"] = []
        summary["unreadable_files"] = []
        summary["malformed_line_count"] = 0
        summary["role_coverage"] = []
        return summary

    events: List[Dict[str, Any]] = []
    seen_keys = set()
    files_inspected: List[str] = []
    unreadable_files: List[Dict[str, str]] = []
    malformed_line_count = 0
    markers = ("RBAC_SHADOW_MISMATCH ", "RBAC_SHADOW_MATCH ", "RBAC_SHADOW_ERROR ")

    for fpath in files:
        files_inspected.append(str(fpath))
        try:
            with fpath.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    for marker in markers:
                        idx = line.find(marker)
                        if idx != -1:
                            raw_json = line[idx + len(marker):].strip()
                            try:
                                obj = json.loads(raw_json)
                                if isinstance(obj, dict):
                                    if company_id is None or obj.get("company_id") == company_id:
                                        dedup_key = (
                                            obj.get("timestamp"),
                                            obj.get("request_id"),
                                            obj.get("company_id"),
                                            obj.get("user_id"),
                                            obj.get("permission_code"),
                                            obj.get("mismatch_type"),
                                        )
                                        if dedup_key not in seen_keys:
                                            seen_keys.add(dedup_key)
                                            events.append(obj)
                                else:
                                    malformed_line_count += 1
                            except json.JSONDecodeError:
                                malformed_line_count += 1
                            break
        except OSError as exc:
            unreadable_files.append({"path": str(fpath), "error": type(exc).__name__})

    summary = aggregate_shadow_events(events)
    if unreadable_files:
        summary["monitoring_status"] = f"log_unreadable:{unreadable_files[0]['error']}"
    elif malformed_line_count > 0:
        summary["monitoring_status"] = "degraded_malformed_lines"
    elif events:
        summary["monitoring_status"] = "ok"
    else:
        summary["monitoring_status"] = "zero_events_recorded"

    summary["log_path"] = str(log_path)
    summary["files_inspected"] = files_inspected
    summary["unreadable_files"] = unreadable_files
    summary["malformed_line_count"] = malformed_line_count
    summary["role_coverage"] = sorted({str(e.get("role_code")) for e in events if e.get("role_code")})
    return summary


def assess_company_readiness(db: Session, company_id: int) -> Dict[str, Any]:
    """
    Strictly read-only readiness assessment for a company's Dynamic RBAC pilot.
    Returns verdict: READY | READY WITH CONDITIONS | NOT READY.
    """
    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        return {
            "company_id": company_id,
            "verdict": "NOT READY",
            "blockers": [{"code": "company_not_found", "detail": f"Company {company_id} not found"}],
            "conditions": [],
            "metrics": {},
        }

    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    blockers: List[Dict[str, Any]] = []
    conditions: List[Dict[str, Any]] = []

    active_users = (
        db.query(User)
        .filter(User.company_id == company_id, User.status == AccountStatus.ACTIVE)
        .order_by(User.id.asc())
        .all()
    )
    inactive_null_role_count = (
        db.query(UserRoleAssignment.id)
        .join(User, User.id == UserRoleAssignment.user_id)
        .filter(
            UserRoleAssignment.company_id == company_id,
            User.status == AccountStatus.INACTIVE,
            UserRoleAssignment.role_id.is_(None),
        )
        .count()
    )

    roles_by_id = {
        r.id: r
        for r in db.query(CompanyRole).filter(CompanyRole.company_id == company_id).all()
    }
    branches_by_id = {
        b.id: b
        for b in db.query(Branch).filter(Branch.company_id == company_id).all()
    }

    # 1. Role & assignment integrity for active users
    evaluator_ok = 0
    evaluator_failures = 0
    for u in active_users:
        active_uras = (
            db.query(UserRoleAssignment)
            .filter(UserRoleAssignment.user_id == u.id, UserRoleAssignment.status == "active")
            .all()
        )
        if len(active_uras) == 0:
            blockers.append({"code": "missing_active_assignment", "user_id": u.id})
            continue
        if len(active_uras) > 1:
            blockers.append({"code": "multiple_active_assignments", "user_id": u.id, "count": len(active_uras)})
            continue

        ura = active_uras[0]
        if ura.role_id is None:
            blockers.append({"code": "null_role_id", "user_id": u.id, "assignment_id": ura.id})
            continue
        if ura.company_id != company_id:
            blockers.append({"code": "cross_company_assignment", "user_id": u.id, "assignment_company_id": ura.company_id})
            continue
        if ura.expires_at is not None:
            exp = ura.expires_at.astimezone(timezone.utc).replace(tzinfo=None) if ura.expires_at.tzinfo else ura.expires_at
            if exp <= now_naive:
                blockers.append({"code": "expired_active_assignment", "user_id": u.id, "assignment_id": ura.id})
                continue

        role = roles_by_id.get(ura.role_id)
        if not role or not role.is_active:
            blockers.append({"code": "retired_or_inactive_role", "user_id": u.id, "role_id": ura.role_id})
            continue

        # Branch membership checks
        ubas = db.query(UserBranchAssignment).filter(UserBranchAssignment.user_id == u.id).all()
        prim = [m for m in ubas if m.is_primary]
        if len(prim) != 1 or prim[0].branch_id != u.branch_id:
            blockers.append({"code": "branch_membership_mismatch", "user_id": u.id})

        for m in ubas:
            br = branches_by_id.get(m.branch_id)
            if not br or (br.status or "").strip().lower() != "active":
                blockers.append({"code": "inactive_or_missing_branch", "user_id": u.id, "branch_id": m.branch_id})

        # Evaluator check
        try:
            ev = resolve_dynamic_authz(db, u, company)
            if ev.allowed:
                evaluator_ok += 1
            else:
                evaluator_failures += 1
                blockers.append({"code": "evaluator_denial", "user_id": u.id, "reason": ev.reason})
        except Exception as exc:
            evaluator_failures += 1
            blockers.append({"code": "evaluator_error", "user_id": u.id, "error_class": type(exc).__name__})

    # 2. Built-in role snapshot parity & prohibited permission check
    builtin_versions: Dict[str, int] = {}
    for code in ("GLOBAL_ADMIN", "ADMIN", "STAFF", "UPLOADER"):
        role = next((r for r in roles_by_id.values() if r.code == code), None)
        if not role:
            blockers.append({"code": "missing_builtin_role", "role_code": code})
            continue
        builtin_versions[code] = int(role.version or 1)
        crv = (
            db.query(CompanyRoleVersion)
            .filter(
                CompanyRoleVersion.company_id == company_id,
                CompanyRoleVersion.role_id == role.id,
                CompanyRoleVersion.version == role.version,
            )
            .first()
        )
        if not crv:
            blockers.append({"code": "missing_role_version", "role_id": role.id, "version": role.version})
            continue
        actual_perms = set(crv.permissions_json or [])
        leaked_prohibited = sorted(actual_perms & PLATFORM_TENANT_PROHIBITED)
        if leaked_prohibited:
            blockers.append({"code": "platform_prohibited_in_snapshot", "role_id": role.id, "permissions": leaked_prohibited})
        expected_perms = get_permissions_for_role(code) - PLATFORM_TENANT_PROHIBITED
        if role.scope_type == "branch":
            expected_perms -= COMPANY_ONLY_PERMISSIONS
        if actual_perms != expected_perms:
            blockers.append({
                "code": "snapshot_permission_drift",
                "role_code": code,
                "missing": sorted(expected_perms - actual_perms),
                "extra": sorted(actual_perms - expected_perms),
            })

    # Check all custom roles for valid version + no platform-prohibited permissions
    for role in roles_by_id.values():
        if role.code in ("GLOBAL_ADMIN", "ADMIN", "STAFF", "UPLOADER"):
            continue
        crv = (
            db.query(CompanyRoleVersion)
            .filter(
                CompanyRoleVersion.company_id == company_id,
                CompanyRoleVersion.role_id == role.id,
                CompanyRoleVersion.version == role.version,
            )
            .first()
        )
        if not crv:
            blockers.append({"code": "missing_role_version", "role_id": role.id, "version": role.version})
        elif set(crv.permissions_json or []) & PLATFORM_TENANT_PROHIBITED:
            blockers.append({"code": "platform_prohibited_in_snapshot", "role_id": role.id})

    # 3. CompanyAdminPolicy completeness & prohibited check
    pols = {
        p.permission_code: p
        for p in db.query(CompanyAdminPolicy).filter(CompanyAdminPolicy.company_id == company_id).all()
    }
    missing_pols = sorted(set(ALL_PERMISSIONS) - set(pols.keys()))
    if missing_pols:
        blockers.append({"code": "missing_admin_policies", "permissions": missing_pols})
    for p_code in PLATFORM_TENANT_PROHIBITED:
        row = pols.get(p_code)
        if row and (row.can_exercise or row.can_delegate):
            blockers.append({"code": "platform_prohibited_policy_enabled", "permission": p_code})

    # 4. Rollout conditions (non-blocking)
    rbac_mode = (getattr(company, "rbac_mode", "legacy") or "legacy").strip().lower()
    shadow_snap = shadow_stats.snapshot(company_id=company_id)
    if rbac_mode == "legacy":
        conditions.append({
            "code": "shadow_observation_pending",
            "detail": "Company is currently in 'legacy' mode; complete shadow-mode observation before considering 'enforced'.",
        })
    if inactive_null_role_count > 0:
        conditions.append({
            "code": "historical_inactive_null_role_records",
            "count": inactive_null_role_count,
            "detail": "Historical NULL-role assignments belong exclusively to INACTIVE users.",
        })

    if blockers:
        verdict = "NOT READY"
    elif conditions:
        verdict = "READY WITH CONDITIONS"
    else:
        verdict = "READY"

    return {
        "company_id": company_id,
        "company_name": company.name,
        "rbac_mode": rbac_mode,
        "admin_policy_version": int(getattr(company, "admin_policy_version", 1) or 1),
        "builtin_role_versions": builtin_versions,
        "verdict": verdict,
        "blockers": blockers,
        "conditions": conditions,
        "metrics": {
            "active_users": len(active_users),
            "evaluator_allowed": evaluator_ok,
            "evaluator_failures": evaluator_failures,
            "inactive_historical_null_role_assignments": inactive_null_role_count,
            "total_roles": len(roles_by_id),
            "total_policies": len(pols),
            "in_process_shadow_comparisons": shadow_snap["total_comparisons"],
            "in_process_shadow_mismatches": shadow_snap["total_mismatches"],
        },
        "assessed_at": datetime.now(timezone.utc).isoformat(),
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Stage 5.3 Dynamic RBAC Shadow Monitoring & Readiness Assessment")
    parser.add_argument("--assess-company", type=int, nargs="+", default=[], help="Company IDs to assess (read-only)")
    parser.add_argument("--shadow-log", type=str, default=None, help="Optional log file path (defaults to backend/logs/rbac_shadow.log if present)")
    parser.add_argument("--company-id", type=int, default=None, help="Filter shadow log summary to one company_id")
    args = parser.parse_args()

    out: Dict[str, Any] = {}
    if args.shadow_log:
        out["shadow_log_summary"] = parse_shadow_log_file(Path(args.shadow_log), company_id=args.company_id)
    elif not args.assess_company:
        default_log = Path(__file__).resolve().parent.parent.parent / "logs" / "rbac_shadow.log"
        out["shadow_log_summary"] = parse_shadow_log_file(default_log, company_id=args.company_id)
    if args.assess_company:
        session = SessionLocal()
        try:
            out["readiness"] = [assess_company_readiness(session, cid) for cid in args.assess_company]
        finally:
            session.close()
    print(json.dumps(out, indent=2, sort_keys=True))
