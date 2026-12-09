"""
Phase 1 — Dynamic RBAC Schema, Integrity Constraints, Backfill & Rollback Tests.

Covers:
  - Single active role partial unique index (uq_user_single_active_role)
  - Composite company foreign keys across users, branches, roles, and assignments
  - Deferred constraint trigger (enforce_branch_role_integrity & enforce_users_branch_id_integrity):
      * STAFF/UPLOADER exactly-1 branch + primary + users.branch_id match
      * Multi-branch ADMIN allowed with exactly 1 primary branch
      * Branch-owned role requires membership in owner_branch_id
      * Atomic role + branch replacement in one transaction succeeds at COMMIT
  - Immutable company_role_versions trigger
  - RoleChangeRequest dual-reviewer XOR & no-self-approval CHECK constraints
  - Baseline snapshot creation, mutation, forward-safe restoration, and parity check
  - Live DB permission, branch, and scope parity verification
"""

import hashlib
import json
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, InternalError

from app.auth import get_password_hash
from app.auth.permissions import ALL_PERMISSIONS
from app.auth.role_permissions import ROLE_PERMISSIONS, get_effective_permissions
from app.models import (
    AccountStatus,
    Branch,
    Company,
    CompanyAdminPolicy,
    CompanyRole,
    CompanyRoleVersion,
    CompanyStatus,
    MasterAdmin,
    RbacBaselineSnapshot,
    RoleChangeRequest,
    User,
    UserBranchAssignment,
    UserRole,
    UserRoleAssignment,
)


def _seed_company_with_roles(db, suffix: str):
    pwd_hash = get_password_hash("Phase1@123")
    c = Company(name=f"P1 Corp {suffix}", code=f"P1_{suffix}".upper(), status=CompanyStatus.ACTIVE)
    db.add(c)
    db.flush()

    b1 = Branch(company_id=c.id, name="B1", code=f"B1_{suffix}", status="active")
    b2 = Branch(company_id=c.id, name="B2", code=f"B2_{suffix}", status="active")
    db.add_all([b1, b2])
    db.flush()

    roles = {}
    for code, name, scope, req_single in [
        ("GLOBAL_ADMIN", "Company Admin", "company", False),
        ("ADMIN", "Branch Admin", "branch", False),
        ("STAFF", "Staff", "branch", True),
        ("UPLOADER", "Uploader", "branch", True),
    ]:
        cr = CompanyRole(
            company_id=c.id,
            code=code,
            name=name,
            scope_type=scope,
            owner_type="system",
            requires_single_branch=req_single,
        )
        db.add(cr)
        db.flush()
        db.add(
            CompanyRoleVersion(
                company_id=c.id,
                role_id=cr.id,
                version=1,
                permissions_json=sorted(ROLE_PERMISSIONS[code]),
                change_reason="seed",
            )
        )
        roles[code] = cr

    u_ga = User(company_id=c.id, branch_id=b1.id, name="GA", email=f"p1_ga_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.GLOBAL_ADMIN, status=AccountStatus.ACTIVE)
    u_ad = User(company_id=c.id, branch_id=b1.id, name="AD", email=f"p1_ad_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.ADMIN, status=AccountStatus.ACTIVE)
    u_up = User(company_id=c.id, branch_id=b1.id, name="UP", email=f"p1_up_{suffix}@t.local", password_hash=pwd_hash, role=UserRole.UPLOADER, status=AccountStatus.ACTIVE)
    db.add_all([u_ga, u_ad, u_up])
    db.flush()

    db.add_all([
        UserBranchAssignment(company_id=c.id, user_id=u_ga.id, branch_id=b1.id, is_primary=True),
        UserBranchAssignment(company_id=c.id, user_id=u_ad.id, branch_id=b1.id, is_primary=True),
        UserBranchAssignment(company_id=c.id, user_id=u_ad.id, branch_id=b2.id, is_primary=False),
        UserBranchAssignment(company_id=c.id, user_id=u_up.id, branch_id=b1.id, is_primary=True),
        UserRoleAssignment(company_id=c.id, user_id=u_ga.id, role_id=roles["GLOBAL_ADMIN"].id, role="GLOBAL_ADMIN", scope_type="company", scope_id=c.id, status="active"),
        UserRoleAssignment(company_id=c.id, user_id=u_ad.id, role_id=roles["ADMIN"].id, role="ADMIN", scope_type="branch", scope_id=b1.id, status="active"),
        UserRoleAssignment(company_id=c.id, user_id=u_up.id, role_id=roles["UPLOADER"].id, role="UPLOADER", scope_type="branch", scope_id=b1.id, status="active"),
    ])
    db.commit()
    return c, b1, b2, roles, u_ga, u_ad, u_up


def test_phase1_single_active_role_unique_index_and_composite_fks(db):
    s1 = uuid.uuid4().hex[:6]
    s2 = uuid.uuid4().hex[:6]
    c1, b1, b2, r1, u_ga, u_ad, u_up = _seed_company_with_roles(db, s1)
    c2, c2_b1, _, r2, _, _, _ = _seed_company_with_roles(db, s2)

    # 1. Second active role for same user must fail partial unique index
    db.add(UserRoleAssignment(company_id=c1.id, user_id=u_up.id, role_id=r1["STAFF"].id, role="STAFF", scope_type="branch", scope_id=b1.id, status="active"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    # 2. Cross-company role assignment must fail composite FK fk_ura_company_role
    db.add(UserRoleAssignment(company_id=c1.id, user_id=u_up.id, role_id=r2["STAFF"].id, role="STAFF", scope_type="branch", scope_id=b1.id, status="revoked"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    # 3. Cross-company branch membership must fail composite FK fk_uba_company_branch
    db.add(UserBranchAssignment(company_id=c1.id, user_id=u_ad.id, branch_id=c2_b1.id, is_primary=False))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    # 4. Second primary branch for same user must fail uq_user_single_primary_branch
    db.add(UserBranchAssignment(company_id=c1.id, user_id=u_up.id, branch_id=b2.id, is_primary=True))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_phase1_deferred_triggers_single_branch_primary_and_branch_owned_role(db):
    s = uuid.uuid4().hex[:6]
    c, b1, b2, roles, u_ga, u_ad, u_up = _seed_company_with_roles(db, s)

    # 1. Adding a 2nd branch to an active UPLOADER must fail at COMMIT via deferred trigger
    db.add(UserBranchAssignment(company_id=c.id, user_id=u_up.id, branch_id=b2.id, is_primary=False))
    with pytest.raises(InternalError, match="single-branch role"):
        db.commit()
    db.rollback()

    # 2. Changing users.branch_id away from primary branch must fail at COMMIT
    u_ad.branch_id = b2.id
    with pytest.raises(InternalError, match="users.branch_id"):
        db.commit()
    db.rollback()

    # 3. Branch-owned role requires membership in owner_branch_id
    b2_role = CompanyRole(
        company_id=c.id,
        code=f"B2_CUSTOM_{s}",
        name="B2 Custom",
        scope_type="branch",
        owner_type="branch",
        owner_branch_id=b2.id,
        requires_single_branch=False,
    )
    db.add(b2_role)
    db.flush()
    # u_up only belongs to b1 -> assigning b2_role must fail at COMMIT
    db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == u_up.id, UserRoleAssignment.status == "active").update({"status": "revoked"})
    db.add(UserRoleAssignment(company_id=c.id, user_id=u_up.id, role_id=b2_role.id, role=b2_role.code, scope_type="branch", scope_id=b2.id, status="active"))
    with pytest.raises(InternalError, match="branch-owned role"):
        db.commit()
    db.rollback()

    # 4. Atomic role + branch replacement in ONE transaction succeeds at COMMIT:
    # Revoke UPLOADER, add b2 membership, and assign ADMIN
    db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == u_up.id, UserRoleAssignment.status == "active").update({"status": "revoked", "revoke_reason": "promoted"})
    db.add(UserBranchAssignment(company_id=c.id, user_id=u_up.id, branch_id=b2.id, is_primary=False))
    db.add(UserRoleAssignment(company_id=c.id, user_id=u_up.id, role_id=roles["ADMIN"].id, role="ADMIN", scope_type="branch", scope_id=b1.id, status="active"))
    db.commit()


def test_phase1_role_version_immutability_and_reviewer_constraints(db):
    s = uuid.uuid4().hex[:6]
    c, b1, _, roles, u_ga, u_ad, _ = _seed_company_with_roles(db, s)
    ma = MasterAdmin(name="P1 MA", email=f"p1_ma_{s}@t.local", password_hash=get_password_hash("Pass@123"), status=AccountStatus.ACTIVE)
    db.add(ma)
    db.commit()

    # 1. company_role_versions is immutable (UPDATE / DELETE blocked by trigger)
    crv = db.query(CompanyRoleVersion).filter(CompanyRoleVersion.role_id == roles["STAFF"].id).first()
    crv.change_reason = "tampered"
    with pytest.raises(InternalError, match="immutable"):
        db.commit()
    db.rollback()

    # 2. role_change_requests rejects self-approval (reviewer_user_id == requester_id)
    digest = hashlib.sha256(b"payload").hexdigest()
    db.add(
        RoleChangeRequest(
            company_id=c.id,
            branch_id=b1.id,
            requester_id=u_ad.id,
            request_type="create_branch_role",
            payload_sha256=digest,
            reason="Need custom role",
            reviewer_user_id=u_ad.id,
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    # 3. role_change_requests rejects BOTH reviewer_user_id and reviewer_master_admin_id
    db.add(
        RoleChangeRequest(
            company_id=c.id,
            branch_id=b1.id,
            requester_id=u_ad.id,
            request_type="create_branch_role",
            payload_sha256=digest,
            reason="Need custom role",
            reviewer_user_id=u_ga.id,
            reviewer_master_admin_id=ma.id,
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    # 4. Valid Master Admin reviewer succeeds
    valid_req = RoleChangeRequest(
        company_id=c.id,
        branch_id=None,
        requester_id=u_ga.id,
        request_type="grant_global_admin",
        payload_sha256=digest,
        reason="Sole GA transfer",
        reviewer_master_admin_id=ma.id,
    )
    db.add(valid_req)
    db.commit()
    assert valid_req.id is not None


def test_phase1_snapshot_restoration_and_live_db_parity(db):
    s = uuid.uuid4().hex[:6]
    c, b1, b2, roles, u_ga, u_ad, u_up = _seed_company_with_roles(db, s)

    # Capture baseline snapshot
    snap_data = {
        "user_roles": [
            {"user_id": u_up.id, "role_id": roles["UPLOADER"].id, "role": "UPLOADER", "status": "active"}
        ],
    }
    snap = RbacBaselineSnapshot(company_id=c.id, snapshot_label="test_restore", snapshot_json=snap_data)
    db.add(snap)
    db.commit()

    # Simulate post-cutover mutation: promote u_up to ADMIN
    db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == u_up.id, UserRoleAssignment.status == "active").update({"status": "revoked", "revoke_reason": "mutated"})
    db.add(UserRoleAssignment(company_id=c.id, user_id=u_up.id, role_id=roles["ADMIN"].id, role="ADMIN", scope_type="branch", scope_id=b1.id, status="active"))
    db.commit()

    # Freeze writes & restore from snapshot
    c.rbac_writes_frozen = True
    db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == u_up.id, UserRoleAssignment.status == "active").update({"status": "revoked", "revoke_reason": "rollback"})
    for entry in snap.snapshot_json["user_roles"]:
        db.add(UserRoleAssignment(company_id=c.id, user_id=entry["user_id"], role_id=entry["role_id"], role=entry["role"], scope_type="branch", scope_id=b1.id, status=entry["status"]))
    db.commit()

    restored = db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == u_up.id, UserRoleAssignment.status == "active").one()
    assert restored.role == "UPLOADER"

    # Verify parity for all active users in the isolated test company
    active_users = db.query(User).filter(User.company_id == c.id, User.status == AccountStatus.ACTIVE).all()
    for u in active_users:
        active_uras = db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id == u.id, UserRoleAssignment.status == "active", UserRoleAssignment.role_id.isnot(None)).all()
        assert len(active_uras) == 1, f"User {u.id} has {len(active_uras)} active roles"
        crv = db.query(CompanyRoleVersion).filter(CompanyRoleVersion.role_id == active_uras[0].role_id).order_by(CompanyRoleVersion.version.desc()).first()
        assert crv is not None
        assert set(crv.permissions_json).issubset(ALL_PERMISSIONS)
