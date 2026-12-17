"""
Platform Master Admin Router for Company Onboarding & Tenant Management.

Endpoints (require_platform):
  - POST /api/admin/onboarding/initiate         (Send onboarding form link to prospective company)
  - GET  /api/admin/onboarding                  (List all onboarding applications with filters)
  - GET  /api/admin/onboarding/{id}             (Get full application details & Section A-G data)
  - GET  /api/admin/onboarding/{id}/documents/{doc_type} (Inspect uploaded verification document)
  - POST /api/admin/onboarding/{id}/approve     (Approve application: provisions Company, Branch, & Global Admin)
  - POST /api/admin/onboarding/{id}/request-changes (Request changes: updates status, logs comments, emails applicant)
  - POST /api/admin/onboarding/{id}/reject      (Reject application with reason)
  - GET  /api/admin/companies                   (List all live companies with stats)
  - POST /api/admin/companies/{id}/toggle-status (Suspend or reactivate company)
"""

import hashlib
import logging
import os
import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional, Dict, Any

logger = logging.getLogger(__name__)

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from sqlalchemy import func
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.audit import audit
from app.audit.events import (
    COMPANY_CREATE as AUDIT_COMPANY_CREATE,
    MASTER_ADMIN_COMPANY_SUSPEND,
    MASTER_ADMIN_COMPANY_ACTIVATE,
    MASTER_ADMIN_COMPANY_UPDATE,
    MASTER_ADMIN_COMPANY_QUOTA_UPDATE,
    MASTER_ADMIN_SETTINGS_UPDATE,
    MASTER_ADMIN_ONBOARDING_REVIEW,
    PLATFORM_RETENTION_DEFAULT_UPDATE,
    STORAGE_BACKFILL,
    STORAGE_BACKEND_SWITCH,
    STORAGE_CONFIG_REMOVE,
    STORAGE_CONFIG_UPDATE,
    STORAGE_CONNECTION_TEST,
    STORAGE_LEGACY_CLEANUP,
    STORAGE_MISSING_RESTORE,
    STORAGE_QUOTA_UPDATE,
    STORAGE_RECONCILE,
    STORAGE_TRASH_PURGE,
    ObjectType,
)
from pydantic import BaseModel
from app.services.platform_storage_service import PlatformStorageService
from app.services.storage_manager import StorageManager
from app.auth import get_password_hash
from app.auth.dependencies import require_permission, requires
from app.auth.permissions import PLATFORM_MANAGE
from app.config import settings
from app.context import MasterAdminContext, require_platform
from app.database import get_db
from app.services.currency_service import get_usd_to_inr_rate
from app.models import (
    AccountStatus,
    AIUsageLedger,
    AuditLog,
    Branch,
    Company,
    CompanyOnboarding,
    CompanyStatus,
    Document,
    Invitation,
    OnboardingStatus,
    PlatformSetting,
    User,
    UserRole,
    UserRoleAssignment,
)
from app.routers.onboarding import ONBOARDING_STORAGE_DIR, _to_onboarding_out
from app.schemas import (
    CompanyDetailOut,
    CompanyOnboardingInitiate,
    CompanyOnboardingListItem,
    CompanyOnboardingOut,
    CompanyOut,
    CompanyUpdatePayload,
    DashboardStatsOut,
    GenericMessageResponse,
    RejectPayload,
    RequestChangesPayload,
    SystemSettingsOut,
    SystemSettingsUpdatePayload,
)
from app.services.email_service import email_service

router = APIRouter(prefix="/api/admin", tags=["admin"])


def _generate_company_code(company_name: str, db: Session) -> str:
    """Generate a clean, unique alphanumeric code for a company."""
    base_code = re.sub(r"[^A-Za-z0-9]+", "_", company_name.strip()).upper().strip("_")
    if not base_code:
        base_code = "COMP"
    base_code = base_code[:30]

    code = base_code
    counter = 1
    while db.query(Company).filter(Company.code == code).first():
        suffix = secrets.token_hex(2).upper()
        code = f"{base_code[:25]}_{suffix}"
        counter += 1
        if counter > 20:
            code = f"COMP_{secrets.token_hex(4).upper()}"
            break
    return code


# ── 1. INITIATE ONBOARDING ───────────────────────────────────────────────────

@router.post("/onboarding/initiate", response_model=CompanyOnboardingOut)
@requires(PLATFORM_MANAGE)
def initiate_company_onboarding(
    payload: CompanyOnboardingInitiate,
    request: Request,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """
    Master Admin adds a new company to onboard.
    Creates an onboarding request and dispatches an invitation email with the onboarding form link.
    """
    company_name = payload.company_name.strip()
    contact_name = payload.contact_name.strip()
    contact_email = payload.contact_email.strip().lower()

    if not company_name or not contact_name or not contact_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Company Name, Contact Person Name, and Contact Person Email are all required.",
        )

    # Generate secure unique token
    token = secrets.token_urlsafe(32)

    onboarding = CompanyOnboarding(
        token=token,
        status=OnboardingStatus.PENDING_SUBMISSION,
        initial_company_name=company_name,
        legal_company_name=company_name,
        contact_name=contact_name,
        contact_email=contact_email,
        auth_contact_name=contact_name,
        auth_contact_email=contact_email,
        admin_name=contact_name,
        admin_email=contact_email,
        created_by_admin_id=admin_ctx.admin_id,
        uploaded_documents={},
        review_history=[
            {
                "action": "initiated",
                "admin_name": admin_ctx.admin_name,
                "timestamp": datetime.utcnow().isoformat(),
                "note": f"Onboarding link generated and dispatched to {contact_email}",
            }
        ],
    )

    db.add(onboarding)
    db.flush()

    audit.record_event(
        db=db,
        action="onboarding.initiate",
        request=request,
        auth_context=admin_ctx,
        object_type="onboarding",
        object_id=onboarding.id,
        metadata={
            "company_name": company_name,
            "contact_email": contact_email,
        },
    )
    db.commit()
    db.refresh(onboarding)

    # Dispatch email
    email_service.send_onboarding_invitation_email(
        to_email=contact_email,
        contact_name=contact_name,
        company_name=company_name,
        raw_token=token,
    )

    return _to_onboarding_out(onboarding)


# ── 2. LIST ONBOARDINGS ──────────────────────────────────────────────────────

@router.get("/onboarding", response_model=List[CompanyOnboardingListItem])
@requires(PLATFORM_MANAGE)
def list_onboardings(
    status_filter: Optional[str] = Query(None, alias="status"),
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """List all company onboarding records with optional status filtering."""
    query = db.query(CompanyOnboarding)

    if status_filter and status_filter.lower() != "all":
        try:
            target_status = OnboardingStatus(status_filter.lower())
            query = query.filter(CompanyOnboarding.status == target_status)
        except ValueError:
            pass

    records = query.order_by(CompanyOnboarding.created_at.desc()).all()
    return records


# ── 3. GET SINGLE ONBOARDING DETAILS ─────────────────────────────────────────

@router.get("/onboarding/{onboarding_id}", response_model=CompanyOnboardingOut)
@requires(PLATFORM_MANAGE)
def get_onboarding_details(
    onboarding_id: int,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Get full details of a specific onboarding record."""
    onboarding = db.query(CompanyOnboarding).filter(CompanyOnboarding.id == onboarding_id).first()
    if not onboarding:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Onboarding record not found.")
    return _to_onboarding_out(onboarding)


# ── 4. INSPECT UPLOADED DOCUMENT ─────────────────────────────────────────────

@router.get("/onboarding/{onboarding_id}/documents/{document_type}")
@requires(PLATFORM_MANAGE)
def inspect_uploaded_document(
    onboarding_id: int,
    document_type: str,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Download/inspect an uploaded verification document."""
    onboarding = db.query(CompanyOnboarding).filter(CompanyOnboarding.id == onboarding_id).first()
    if not onboarding:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Onboarding record not found.")

    docs = onboarding.uploaded_documents or {}
    if document_type not in docs:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Requested document not found.")

    doc_meta = docs[document_type]
    adp, resolved_k = StorageManager.resolve_readable_adapter(
        doc_meta["storage_key"], db=db, onboarding=(onboarding.company_id is None)
    )
    if not adp.exists(resolved_k) and onboarding.company_id is not None:
        from app.models import StorageObjectReference
        ref = (
            db.query(StorageObjectReference)
            .filter(
                StorageObjectReference.company_id == onboarding.company_id,
                StorageObjectReference.entity_type == "onboarding_document",
                StorageObjectReference.entity_id == f"{onboarding.id}:{document_type}",
                StorageObjectReference.lifecycle_state != "purged",
            )
            .first()
        )
        if ref and ref.storage_object:
            adp, resolved_k = StorageManager.resolve_readable_adapter(ref.storage_object.storage_key, db=db)

    if not adp.exists(resolved_k):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File is missing from disk.")
    file_path = Path(adp.resolve_canonical_path(resolved_k))

    return FileResponse(
        path=file_path,
        media_type=doc_meta.get("mime_type", "application/octet-stream"),
        filename=doc_meta.get("filename", f"{document_type}.bin"),
        content_disposition_type="attachment",
    )


# ── 5. REQUEST CHANGES ───────────────────────────────────────────────────────

@router.post("/onboarding/{onboarding_id}/request-changes", response_model=GenericMessageResponse)
@requires(PLATFORM_MANAGE)
def request_onboarding_changes(
    onboarding_id: int,
    payload: RequestChangesPayload,
    request: Request,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """
    Master Admin requests modifications from applicant.
    Moves status to CHANGES_REQUESTED, updates comments, and sends email to contact person.
    """
    onboarding = db.query(CompanyOnboarding).filter(CompanyOnboarding.id == onboarding_id).first()
    if not onboarding:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Onboarding record not found.")

    if onboarding.status == OnboardingStatus.APPROVED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot request changes for an already approved company.",
        )

    comments = payload.comments.strip()
    if not comments:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Review comments explaining requested changes are required.",
        )

    onboarding.status = OnboardingStatus.CHANGES_REQUESTED
    onboarding.review_comments = comments
    onboarding.reviewed_at = datetime.utcnow()

    history = onboarding.review_history or []
    history.append({
        "action": "changes_requested",
        "admin_name": admin_ctx.admin_name,
        "comment": comments,
        "timestamp": datetime.utcnow().isoformat(),
    })
    onboarding.review_history = history
    flag_modified(onboarding, "review_history")

    audit.record_event(
        db=db,
        action=MASTER_ADMIN_ONBOARDING_REVIEW,
        request=request,
        auth_context=admin_ctx,
        object_type="onboarding",
        object_id=onboarding.id,
        metadata={
            "review_decision": "changes_requested",
            "comments": comments,
        },
    )
    db.commit()

    # Dispatch email to contact person
    email_service.send_onboarding_changes_requested_email(
        to_email=onboarding.contact_email,
        contact_name=onboarding.contact_name,
        company_name=onboarding.legal_company_name or onboarding.initial_company_name,
        review_comment=comments,
        raw_token=onboarding.token,
    )

    return GenericMessageResponse(
        message=f"Change request successfully submitted. An email with your feedback has been sent to {onboarding.contact_email}."
    )


# ── 6. REJECT APPLICATION ────────────────────────────────────────────────────

@router.post("/onboarding/{onboarding_id}/reject", response_model=GenericMessageResponse)
@requires(PLATFORM_MANAGE)
def reject_onboarding(
    onboarding_id: int,
    payload: RejectPayload,
    request: Request,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """
    Master Admin rejects onboarding application.
    """
    onboarding = db.query(CompanyOnboarding).filter(CompanyOnboarding.id == onboarding_id).first()
    if not onboarding:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Onboarding record not found.")

    if onboarding.status == OnboardingStatus.APPROVED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot reject an already approved company.",
        )

    reason = payload.reason.strip() if payload.reason else "Application does not meet onboarding criteria."

    onboarding.status = OnboardingStatus.REJECTED
    onboarding.review_comments = reason
    onboarding.reviewed_at = datetime.utcnow()

    history = onboarding.review_history or []
    history.append({
        "action": "rejected",
        "admin_name": admin_ctx.admin_name,
        "comment": reason,
        "timestamp": datetime.utcnow().isoformat(),
    })
    onboarding.review_history = history
    flag_modified(onboarding, "review_history")

    audit.record_event(
        db=db,
        action=MASTER_ADMIN_ONBOARDING_REVIEW,
        request=request,
        auth_context=admin_ctx,
        object_type="onboarding",
        object_id=onboarding.id,
        metadata={
            "review_decision": "rejected",
            "reason": reason,
        },
    )
    db.commit()

    # Dispatch rejection email
    email_service.send_onboarding_rejected_email(
        to_email=onboarding.contact_email,
        contact_name=onboarding.contact_name,
        company_name=onboarding.legal_company_name or onboarding.initial_company_name,
        reason=reason,
    )

    return GenericMessageResponse(message="Application has been rejected.")


# ── 7. APPROVE APPLICATION ───────────────────────────────────────────────────

@router.post("/onboarding/{onboarding_id}/approve", response_model=GenericMessageResponse)
@requires(PLATFORM_MANAGE)
def approve_onboarding(
    onboarding_id: int,
    request: Request,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """
    Master Admin approves the application:
      1. Provisions Company record in database
      2. Provisions default Primary Branch ("Headquarters" / "Main Office")
      3. Provisions optional branches if indicated in Section E
      4. Provisions First Company Administrator User (GLOBAL_ADMIN)
      5. Marks Onboarding status as APPROVED
      6. Sends welcome / approval email with Company Portal login link
    """
    onboarding = db.query(CompanyOnboarding).filter(CompanyOnboarding.id == onboarding_id).first()
    if not onboarding:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Onboarding record not found.")

    if onboarding.status == OnboardingStatus.APPROVED:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Application is already approved.")

    company_name = (onboarding.legal_company_name or onboarding.initial_company_name).strip()
    company_code = _generate_company_code(company_name, db)

    address_full = f"{onboarding.address_line1 or ''}, {onboarding.city or ''}, {onboarding.state or ''} - {onboarding.pincode or ''}".strip(", -")

    # Load system defaults if configured
    s_defaults = db.query(PlatformSetting).filter(PlatformSetting.key == "system_defaults").first()
    sys_def = s_defaults.value if s_defaults and isinstance(s_defaults.value, dict) else {}
    max_branches = int(sys_def.get("default_max_branches", 5))
    max_users = int(sys_def.get("default_max_users", 20))
    storage_limit = int(sys_def.get("default_storage_limit_bytes", 5368709120))
    monthly_ai_budget = int(sys_def.get("default_monthly_ai_budget_cents", 2500))
    rate = get_usd_to_inr_rate(db)
    monthly_ai_budget_inr = round((monthly_ai_budget / 100.0) * rate, 2)

    pan_clean = (onboarding.pan_number or "").strip().upper() or None
    gstin_clean = (onboarding.gstin or "").strip().upper() or None
    trade_name_clean = (onboarding.trade_name or "").strip() or None
    website_clean = (onboarding.company_website or "").strip() or None
    contact_person_clean = (onboarding.auth_contact_name or onboarding.contact_name or "").strip() or None
    contact_email_clean = (onboarding.auth_contact_email or onboarding.contact_email or "").strip().lower() or None
    contact_phone_clean = (onboarding.auth_contact_mobile or "").strip() or None

    # 1. Create Company with typed quota limits and enforced mandatory MFA
    from app.services.retention_service import RetentionService
    default_retention_days = RetentionService.get_platform_default_retention_days(db)
    company = Company(
        name=company_name,
        code=company_code,
        status=CompanyStatus.ACTIVE,
        display_name=trade_name_clean,
        pan=pan_clean,
        gstin=gstin_clean,
        website=website_clean,
        contact_person=contact_person_clean,
        contact_email=contact_email_clean,
        contact_phone=contact_phone_clean,
        address=address_full,
        max_branches=max_branches,
        max_users=max_users,
        storage_limit_bytes=storage_limit,
        monthly_ai_budget_cents=monthly_ai_budget,
        monthly_ai_budget_inr=monthly_ai_budget_inr,
        reporting_currency="INR",
        ai_budget_spent_cents=0,
        document_retention_days=default_retention_days,
        ai_budget_spent_inr=0.0,
        mfa_required_for_all=True,
        limits={
            "expected_monthly_volume": onboarding.expected_monthly_volume,
            "business_type": onboarding.business_type,
            "pan": pan_clean,
            "cin": onboarding.cin,
            "llpin": onboarding.llpin,
            "udyam_number": onboarding.udyam_number,
            "tan": onboarding.tan,
            "year_of_establishment": onboarding.year_of_establishment,
            "business_description": onboarding.business_description,
        },
    )
    db.add(company)
    db.flush()

    # Provision company-specific default document types (Track 1)
    from app.services.document_type_service import DocumentTypeService
    DocumentTypeService.provision_company_defaults(db, company.id)

    # Create default GST Registration if valid GSTIN provided
    gst_reg_id = None
    if gstin_clean and len(gstin_clean) == 15:
        from app.models import GstRegistration
        from app.services.gstin_validator import INDIAN_GST_STATE_CODES
        state_code = gstin_clean[:2]
        state_name = INDIAN_GST_STATE_CODES.get(state_code, onboarding.state or "Unknown")
        gst_reg = GstRegistration(
            company_id=company.id,
            gstin=gstin_clean,
            legal_name=company_name,
            trade_name=trade_name_clean,
            state_code=state_code,
            state_name=state_name,
            registered_address=address_full,
            is_default=True,
            is_active=True,
        )
        db.add(gst_reg)
        db.flush()
        gst_reg_id = gst_reg.id

    # 2. Create Primary Branch
    primary_branch = Branch(
        company_id=company.id,
        name="Headquarters",
        code="HQ",
        branch_type="Head Office",
        branch_email=contact_email_clean,
        branch_contact_number=contact_phone_clean,
        address_line1=onboarding.address_line1,
        address_line2=onboarding.address_line2,
        city=onboarding.city,
        district=onboarding.district,
        state=onboarding.state,
        pincode=onboarding.pincode,
        country=onboarding.country or "India",
        gst_registered=bool(gstin_clean),
        gstin=gstin_clean,
        gst_type=onboarding.gst_type or ("Regular" if gstin_clean else None),
        gst_registration_id=gst_reg_id,
        status="active",
    )
    db.add(primary_branch)
    db.flush()

    # Create additional branches if specified in Section E
    if onboarding.has_multiple_branches and onboarding.branch_details:
        for idx, b_item in enumerate(onboarding.branch_details):
            b_name = str(b_item.get("name") if isinstance(b_item, dict) else b_item).strip()
            if b_name and b_name.lower() != "headquarters":
                b_code = re.sub(r"[^A-Za-z0-9]+", "", b_name).upper()[:10] or f"BR{idx+1}"
                # Ensure uniqueness
                existing_branch = db.query(Branch).filter(Branch.company_id == company.id, Branch.code == b_code).first()
                if not existing_branch:
                    add_branch = Branch(company_id=company.id, name=b_name, code=b_code)
                    db.add(add_branch)
        db.flush()

    # 3. Create First Company Administrator User (GLOBAL_ADMIN)
    admin_email = (onboarding.admin_email or onboarding.contact_email).strip().lower()
    existing_user = db.query(User).filter(User.email == admin_email).first()
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"A user with email '{admin_email}' already exists in the system.",
        )

    # Secure Password Lifecycle: Support pre-set password if provided, or generate random temporary hash
    must_change = False
    if onboarding.admin_password_hash:
        pwd_hash = onboarding.admin_password_hash
    else:
        pwd_hash = get_password_hash(secrets.token_urlsafe(32))
        must_change = True

    admin_user = User(
        company_id=company.id,
        branch_id=primary_branch.id,
        name=onboarding.admin_name or onboarding.contact_name,
        email=admin_email,
        password_hash=pwd_hash,
        role=UserRole.GLOBAL_ADMIN,
        status=AccountStatus.ACTIVE,
        must_change_password=must_change,
    )
    db.add(admin_user)
    db.flush()

    # Issue an Invitation Token with 72h expiry
    raw_invite_token = secrets.token_hex(32)
    invite_hash = hashlib.sha256(raw_invite_token.encode("utf-8")).hexdigest()
    invite_record = Invitation(
        email=admin_email,
        company_id=company.id,
        branch_id=primary_branch.id,
        invited_role=UserRole.GLOBAL_ADMIN,
        token_hash=invite_hash,
        invited_by=None,
        expires_at=datetime.utcnow() + timedelta(hours=72),
        accepted_at=datetime.utcnow() if admin_user.status == AccountStatus.ACTIVE and not must_change else None,
        created_at=datetime.utcnow(),
    )
    db.add(invite_record)

    # Module 4 / Dynamic RBAC: Provision company-level GLOBAL_ADMIN role assignment + branch membership
    from app.services.rbac_service import RbacService
    from app.models import UserBranchAssignment

    sys_roles = RbacService.ensure_company_system_roles(db, company.id)
    db.add(UserBranchAssignment(
        company_id=company.id,
        user_id=admin_user.id,
        branch_id=primary_branch.id,
        is_primary=True,
    ))
    db.add(UserRoleAssignment(
        company_id=company.id,
        user_id=admin_user.id,
        role_id=sys_roles["GLOBAL_ADMIN"].id,
        role="GLOBAL_ADMIN",
        scope_type="company",
        scope_id=company.id,
        status="active" if admin_user.status == AccountStatus.ACTIVE else "revoked",
        revoke_reason=None if admin_user.status == AccountStatus.ACTIVE else "pending_invitation",
    ))

    # 4. Update Onboarding Record
    onboarding.status = OnboardingStatus.APPROVED
    onboarding.company_id = company.id
    onboarding.reviewed_at = datetime.utcnow()

    # Transfer pre-approval onboarding files into newly provisioned company storage quota
    StorageManager.transfer_onboarding_to_company(
        db,
        onboarding=onboarding,
        company=company,
        actor_id=admin_ctx.admin_id,
    )

    history = onboarding.review_history or []
    history.append({
        "action": "approved",
        "admin_name": admin_ctx.admin_name,
        "company_id": company.id,
        "company_code": company_code,
        "timestamp": datetime.utcnow().isoformat(),
    })
    onboarding.review_history = history
    flag_modified(onboarding, "review_history")

    audit.record_event(
        db=db,
        action=MASTER_ADMIN_ONBOARDING_REVIEW,
        request=request,
        auth_context=admin_ctx,
        object_type="onboarding",
        object_id=onboarding.id,
        metadata={
            "review_decision": "approved",
            "company_id": company.id,
            "company_code": company_code,
        },
    )
    audit.record_event(
        db=db,
        action=AUDIT_COMPANY_CREATE,
        request=request,
        auth_context=admin_ctx,
        object_type=ObjectType.COMPANY,
        object_id=company.id,
        metadata={
            "company_name": company.name,
            "company_code": company.code,
            "admin_email": admin_user.email,
        },
    )
    db.commit()

    # 5. Dispatch Approval Email
    try:
        email_service.send_onboarding_approved_email(
            to_email=onboarding.contact_email,
            contact_name=onboarding.contact_name,
            company_name=company.name,
            admin_email=admin_user.email,
        )
    except Exception as email_err:
        logger.warning("Failed to deliver onboarding approval notification email to %s: %s", onboarding.contact_email, email_err)

    return GenericMessageResponse(
        message=f"Company '{company.name}' successfully approved and provisioned! First Administrator account created for '{admin_user.email}'."
    )


# ── 8. PLATFORM DASHBOARD AGGREGATION ─────────────────────────────────────────

@router.get("/dashboard", response_model=DashboardStatsOut)
@requires(PLATFORM_MANAGE)
def get_platform_dashboard(
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """
    Database-side aggregated metrics for the Platform Root Dashboard.
    """
    total_companies = db.query(func.count(Company.id)).scalar() or 0
    active_companies = db.query(func.count(Company.id)).filter(Company.status == CompanyStatus.ACTIVE).scalar() or 0
    suspended_companies = db.query(func.count(Company.id)).filter(Company.status == CompanyStatus.SUSPENDED).scalar() or 0
    total_branches = db.query(func.count(Branch.id)).scalar() or 0
    total_users = db.query(func.count(User.id)).filter(User.status == AccountStatus.ACTIVE).scalar() or 0
    total_documents = (
        db.query(func.count(Document.id))
        .filter(Document.deleted_at.is_(None), Document.purged_at.is_(None))
        .scalar()
        or 0
    )
    total_storage_bytes = db.query(func.coalesce(func.sum(Company.storage_used_bytes), 0)).scalar() or 0

    start_of_month = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    total_ai_spent_cents = db.query(func.coalesce(func.sum(AIUsageLedger.cost_cents), 0)).filter(
        AIUsageLedger.created_at >= start_of_month,
        AIUsageLedger.status == "success",
    ).scalar() or 0

    pending_onboardings = db.query(func.count(CompanyOnboarding.id)).filter(
        CompanyOnboarding.status.in_([
            OnboardingStatus.PENDING_SUBMISSION,
            OnboardingStatus.SUBMITTED,
            OnboardingStatus.CHANGES_REQUESTED,
        ])
    ).scalar() or 0

    # Recent 10 platform audit logs
    recent_logs = db.query(AuditLog).order_by(AuditLog.occurred_at.desc()).limit(10).all()
    recent_activity = []
    for log in recent_logs:
        recent_activity.append({
            "id": log.id,
            "occurred_at": log.occurred_at.isoformat() if log.occurred_at else None,
            "action": log.action,
            "actor_type": log.actor_type,
            "actor_id": log.actor_id,
            "object_type": log.object_type,
            "object_id": log.object_id,
            "company_id": log.company_id,
            "ip": log.ip,
        })

    rate = get_usd_to_inr_rate(db)
    total_ai_spent_inr = round((int(total_ai_spent_cents) / 100.0) * rate, 2)

    return DashboardStatsOut(
        total_companies=total_companies,
        active_companies=active_companies,
        suspended_companies=suspended_companies,
        total_branches=total_branches,
        total_users=total_users,
        total_documents=total_documents,
        total_storage_bytes=int(total_storage_bytes),
        total_ai_spent_cents=int(total_ai_spent_cents),
        total_ai_spent_inr=total_ai_spent_inr,
        exchange_rate=rate,
        pending_onboardings=pending_onboardings,
        recent_activity=recent_activity,
    )


# ── 9. LIVE COMPANIES DIRECTORY (O(1) OPTIMIZED) ─────────────────────────────

@router.get("/companies")
@requires(PLATFORM_MANAGE)
def list_companies(
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """
    List all registered companies along with quotas and usage metrics.
    Uses database-side GROUP BY aggregations to eliminate N+1 queries.
    """
    companies = db.query(Company).order_by(Company.created_at.desc()).all()
    if not companies:
        return []

    # Single aggregate query for branch counts
    branch_counts = dict(
        db.query(Branch.company_id, func.count(Branch.id))
        .group_by(Branch.company_id)
        .all()
    )

    # Single aggregate query for active users
    user_counts = dict(
        db.query(User.company_id, func.count(User.id))
        .filter(User.status == AccountStatus.ACTIVE)
        .group_by(User.company_id)
        .all()
    )

    # Single aggregate query for document count
    doc_stats_raw = (
        db.query(
            Document.company_id,
            func.count(Document.id),
        )
        .filter(Document.deleted_at.is_(None), Document.purged_at.is_(None))
        .group_by(Document.company_id)
        .all()
    )
    doc_counts = {r[0]: r[1] for r in doc_stats_raw}
    storage_used = {c.id: int(c.storage_used_bytes or 0) for c in companies}

    # Single aggregate query for current month AI spend
    start_of_month = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    ai_spend_raw = (
        db.query(AIUsageLedger.company_id, func.coalesce(func.sum(AIUsageLedger.cost_cents), 0))
        .filter(AIUsageLedger.created_at >= start_of_month, AIUsageLedger.status == "success")
        .group_by(AIUsageLedger.company_id)
        .all()
    )
    ai_spend = {r[0]: int(r[1]) for r in ai_spend_raw}

    # Map linked onboarding IDs
    onboarding_map = dict(
        db.query(CompanyOnboarding.company_id, CompanyOnboarding.id)
        .filter(CompanyOnboarding.company_id.isnot(None))
        .all()
    )

    rate = get_usd_to_inr_rate(db)
    results = []
    for c in companies:
        cents = ai_spend.get(c.id, 0)
        results.append({
            "id": c.id,
            "name": c.name,
            "code": c.code,
            "status": c.status.value,
            "gstin": c.gstin,
            "address": c.address,
            "mfa_required_for_all": c.mfa_required_for_all,
            "max_branches": c.max_branches,
            "max_users": c.max_users,
            "storage_limit_bytes": c.storage_limit_bytes,
            "storage_reserved_bytes": int(c.storage_reserved_bytes or 0),
            "is_over_quota": (int(c.storage_used_bytes or 0) + int(c.storage_reserved_bytes or 0)) > int(c.storage_limit_bytes or 0),
            "monthly_ai_budget_cents": c.monthly_ai_budget_cents,
            "monthly_ai_budget_inr": c.monthly_ai_budget_inr or round(((c.monthly_ai_budget_cents or 0) / 100.0) * rate, 2),
            "branch_count": branch_counts.get(c.id, 0),
            "user_count": user_counts.get(c.id, 0),
            "document_count": doc_counts.get(c.id, 0),
            "storage_used_bytes": storage_used.get(c.id, 0),
            "ai_spent_cents": cents,
            "ai_spent_inr": round(float(c.ai_budget_spent_inr or ((cents / 100.0) * rate)), 2),
            "reporting_currency": c.reporting_currency or "INR",
            "onboarding_id": onboarding_map.get(c.id),
            "created_at": c.created_at,
            "updated_at": c.updated_at,
        })

    return results


# ── 10. GET SINGLE COMPANY DETAILS & QUOTAS ───────────────────────────────────

@router.get("/companies/{company_id}", response_model=CompanyDetailOut)
@requires(PLATFORM_MANAGE)
def get_company_detail(
    company_id: int,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """
    Get full metadata and live resource usage for a specific company.
    """
    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")

    branch_count = db.query(func.count(Branch.id)).filter(Branch.company_id == company.id).scalar() or 0
    user_count = db.query(func.count(User.id)).filter(User.company_id == company.id, User.status == AccountStatus.ACTIVE).scalar() or 0
    doc_count = (
        db.query(func.count(Document.id))
        .filter(Document.company_id == company.id, Document.deleted_at.is_(None), Document.purged_at.is_(None))
        .scalar()
        or 0
    )
    storage_used_bytes = int(company.storage_used_bytes or 0)

    start_of_month = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    ai_spent_cents = db.query(func.coalesce(func.sum(AIUsageLedger.cost_cents), 0)).filter(
        AIUsageLedger.company_id == company.id,
        AIUsageLedger.created_at >= start_of_month,
        AIUsageLedger.status == "success",
    ).scalar() or 0

    onboarding = db.query(CompanyOnboarding).filter(CompanyOnboarding.company_id == company.id).first()
    rate = get_usd_to_inr_rate(db)

    return CompanyDetailOut(
        id=company.id,
        name=company.name,
        code=company.code,
        status=company.status.value,
        display_name=company.display_name or (onboarding.trade_name if onboarding else None),
        logo_url=company.logo_url,
        pan=company.pan or (onboarding.pan_number if onboarding else None),
        pan_number=company.pan or (onboarding.pan_number if onboarding else None),
        gstin=company.gstin or (onboarding.gstin if onboarding else None),
        website=company.website or (onboarding.company_website if onboarding else None),
        company_website=company.website or (onboarding.company_website if onboarding else None),
        contact_person=company.contact_person or (onboarding.auth_contact_name if onboarding else (onboarding.contact_name if onboarding else None)),
        contact_email=company.contact_email or (onboarding.auth_contact_email if onboarding else (onboarding.contact_email if onboarding else None)),
        contact_phone=company.contact_phone or (onboarding.auth_contact_mobile if onboarding else None),
        address=company.address,
        registered_address=company.address,
        mfa_required_for_all=company.mfa_required_for_all,
        max_branches=company.max_branches,
        max_users=company.max_users,
        storage_limit_bytes=company.storage_limit_bytes,
        monthly_ai_budget_cents=company.monthly_ai_budget_cents,
        ai_budget_spent_cents=int(ai_spent_cents),
        monthly_ai_budget_inr=company.monthly_ai_budget_inr or round(((company.monthly_ai_budget_cents or 0) / 100.0) * rate, 2),
        ai_budget_spent_inr=float(company.ai_budget_spent_inr or round((int(ai_spent_cents) / 100.0) * rate, 2)),
        reporting_currency=company.reporting_currency or "INR",
        branch_count=branch_count,
        user_count=user_count,
        document_count=doc_count,
        storage_used_bytes=int(storage_used_bytes),
        ai_spent_cents=int(ai_spent_cents),
        created_at=company.created_at,
        updated_at=company.updated_at,
        onboarding_id=onboarding.id if onboarding else None,
    )


# ── 10B. GET COMPANY ONBOARDING DOSSIER ───────────────────────────────────────

@router.get("/companies/{company_id}/onboarding", response_model=Optional[CompanyOnboardingOut])
@requires(PLATFORM_MANAGE)
def get_company_onboarding_dossier(
    company_id: int,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """
    Get the complete onboarding dossier (submitted form data, compliance identifiers,
    document metadata, and review history) for an onboarded company.
    """
    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")

    onboarding = db.query(CompanyOnboarding).filter(CompanyOnboarding.company_id == company.id).first()
    if not onboarding:
        return None
    return _to_onboarding_out(onboarding)


# ── 11. UPDATE COMPANY DETAILS & QUOTAS ───────────────────────────────────────

@router.put("/companies/{company_id}", response_model=CompanyDetailOut)
@requires(PLATFORM_MANAGE)
def update_company(
    company_id: int,
    payload: CompanyUpdatePayload,
    request: Request,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """
    Update company metadata, status, MFA policy, and resource quota limits.
    """
    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")

    old_values = {
        "name": company.name,
        "status": company.status.value,
        "gstin": company.gstin,
        "address": company.address,
        "mfa_required_for_all": company.mfa_required_for_all,
        "max_branches": company.max_branches,
        "max_users": company.max_users,
        "storage_limit_bytes": company.storage_limit_bytes,
        "monthly_ai_budget_cents": company.monthly_ai_budget_cents,
    }

    if payload.name is not None and payload.name.strip():
        company.name = payload.name.strip()
    if payload.status is not None:
        try:
            company.status = CompanyStatus(payload.status.lower())
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid company status: {payload.status}")
    if payload.gstin is not None:
        company.gstin = payload.gstin.strip().upper() or None
    if payload.address is not None:
        company.address = payload.address.strip() or None
    if payload.mfa_required_for_all is not None:
        company.mfa_required_for_all = payload.mfa_required_for_all
    if payload.max_branches is not None:
        company.max_branches = payload.max_branches
    if payload.max_users is not None:
        company.max_users = payload.max_users
    if payload.storage_limit_bytes is not None:
        company.storage_limit_bytes = payload.storage_limit_bytes
    if payload.monthly_ai_budget_cents is not None:
        company.monthly_ai_budget_cents = payload.monthly_ai_budget_cents
        rate = get_usd_to_inr_rate(db)
        company.monthly_ai_budget_inr = round((payload.monthly_ai_budget_cents / 100.0) * rate, 2)

    company.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(company)

    audit.record_event(
        db=db,
        action=MASTER_ADMIN_COMPANY_UPDATE,
        request=request,
        auth_context=admin_ctx,
        object_type=ObjectType.COMPANY,
        object_id=company.id,
        metadata={
            "company_name": company.name,
            "old_values": old_values,
            "new_values": {
                "name": company.name,
                "status": company.status.value,
                "gstin": company.gstin,
                "address": company.address,
                "mfa_required_for_all": company.mfa_required_for_all,
                "max_branches": company.max_branches,
                "max_users": company.max_users,
                "storage_limit_bytes": company.storage_limit_bytes,
                "monthly_ai_budget_cents": company.monthly_ai_budget_cents,
            },
        },
    )
    db.commit()

    return get_company_detail(company_id=company.id, admin_ctx=admin_ctx, db=db)


# ── 12. SUSPEND / REACTIVATE COMPANY ─────────────────────────────────────────

@router.post("/companies/{company_id}/toggle-status")
@requires(PLATFORM_MANAGE)
def toggle_company_status(
    company_id: int,
    request: Request,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Toggle company active / suspended status."""
    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")

    if company.status == CompanyStatus.ACTIVE:
        company.status = CompanyStatus.SUSPENDED
        msg = f"Company '{company.name}' has been suspended. Tenant users are now blocked from accessing documents."
    else:
        company.status = CompanyStatus.ACTIVE
        msg = f"Company '{company.name}' has been reactivated."

    action = MASTER_ADMIN_COMPANY_SUSPEND if company.status == CompanyStatus.SUSPENDED else MASTER_ADMIN_COMPANY_ACTIVATE
    audit.record_event(
        db=db,
        action=action,
        request=request,
        auth_context=admin_ctx,
        object_type=ObjectType.COMPANY,
        object_id=company.id,
        metadata={
            "company_name": company.name,
            "company_code": company.code,
            "status": company.status.value,
        },
    )
    db.commit()
    return {"message": msg, "status": company.status.value}


# ── 13. SYSTEM SETTINGS & PROVIDER CONTROLS ───────────────────────────────────

DEFAULT_SYSTEM_DEFAULTS = {
    "default_max_branches": 5,
    "default_max_users": 20,
    "default_storage_limit_bytes": 5368709120,  # 5 GB
    "default_monthly_ai_budget_cents": 2500,     # $25.00
    "trash_retention_days": 30,
    "document_retention_days": 365,
}

DEFAULT_AI_PROVIDERS = {
    "gemini": {
        "enabled": True,
        "display_name": "Google Gemini",
        "models": ["gemini-3.6-flash", "gemini-1.5-pro"],
        "default_model": "gemini-3.6-flash",
    },
    "gpt": {
        "enabled": False,
        "display_name": "OpenAI GPT",
        "models": ["gpt-4o", "gpt-4o-mini"],
        "default_model": "gpt-4o-mini",
    },
    "claude": {
        "enabled": False,
        "display_name": "Anthropic Claude",
        "models": ["claude-3-5-sonnet-20241022", "claude-3-5-haiku-20241022"],
        "default_model": "claude-3-5-sonnet-20241022",
    },
}


@router.get("/settings", response_model=SystemSettingsOut)
@requires(PLATFORM_MANAGE)
def get_system_settings(
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """
    Get platform-wide default quotas, AI provider availability, and MFA enforcement policies.
    Never exposes raw API keys.
    """
    s_defaults = db.query(PlatformSetting).filter(PlatformSetting.key == "system_defaults").first()
    system_defaults = {
        **DEFAULT_SYSTEM_DEFAULTS,
        **(s_defaults.value if s_defaults and isinstance(s_defaults.value, dict) else {}),
    }

    s_providers = db.query(PlatformSetting).filter(PlatformSetting.key == "ai_providers").first()
    ai_providers = s_providers.value if s_providers and isinstance(s_providers.value, dict) else DEFAULT_AI_PROVIDERS

    s_mfa = db.query(PlatformSetting).filter(PlatformSetting.key == "mfa_policy").first()
    mfa_policy = s_mfa.value if s_mfa and isinstance(s_mfa.value, dict) else {
        "enforce_master_admin": True,
        "enforce_company_admin": False,
        "enforce_all": False,
    }

    return SystemSettingsOut(
        system_defaults=system_defaults,
        ai_providers=ai_providers,
        mfa_policy=mfa_policy,
    )


@router.put("/settings", response_model=SystemSettingsOut)
@requires(PLATFORM_MANAGE)
def update_system_settings(
    payload: SystemSettingsUpdatePayload,
    request: Request,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """
    Update platform default quotas and AI provider controls while preserving existing policies.
    """
    if payload.system_defaults is not None:
        from app.services.retention_service import RetentionService

        prev_retention_default = RetentionService.get_platform_default_retention_days(db)
        new_retention_raw = payload.system_defaults.get("document_retention_days")
        if new_retention_raw is not None:
            validated_ret = RetentionService.validate_retention_days(new_retention_raw)
            payload.system_defaults["document_retention_days"] = validated_ret

        rec = db.query(PlatformSetting).filter(PlatformSetting.key == "system_defaults").first()
        if not rec:
            rec = PlatformSetting(
                key="system_defaults",
                value=payload.system_defaults,
                updated_by=admin_ctx.admin_id,
            )
            db.add(rec)
        else:
            rec.value = payload.system_defaults
            rec.updated_at = datetime.utcnow()
            rec.updated_by = admin_ctx.admin_id

        if new_retention_raw is not None and int(new_retention_raw) != prev_retention_default:
            audit.record_event(
                db=db,
                action=PLATFORM_RETENTION_DEFAULT_UPDATE,
                request=request,
                auth_context=admin_ctx,
                object_type=ObjectType.SECURITY_POLICY,
                object_id="platform_settings",
                metadata={
                    "previous_default_days": prev_retention_default,
                    "new_default_days": int(new_retention_raw),
                },
            )

        # If requested, cascade updated quotas to all existing companies
        if payload.apply_to_existing_companies:
            new_branches = payload.system_defaults.get("default_max_branches")
            new_users = payload.system_defaults.get("default_max_users")
            new_storage = payload.system_defaults.get("default_storage_limit_bytes")
            new_budget = payload.system_defaults.get("default_monthly_ai_budget_cents")
            all_comps = db.query(Company).all()
            for comp in all_comps:
                if new_branches is not None:
                    comp.max_branches = int(new_branches)
                if new_users is not None:
                    comp.max_users = int(new_users)
                if new_storage is not None:
                    comp.storage_limit_bytes = int(new_storage)
                if new_budget is not None:
                    comp.monthly_ai_budget_cents = int(new_budget)
                    rate = get_usd_to_inr_rate(db)
                    comp.monthly_ai_budget_inr = round((int(new_budget) / 100.0) * rate, 2)
                comp.updated_at = datetime.utcnow()

    if payload.ai_providers is not None:
        rec = db.query(PlatformSetting).filter(PlatformSetting.key == "ai_providers").first()
        if not rec:
            rec = PlatformSetting(
                key="ai_providers",
                value=payload.ai_providers,
                updated_by=admin_ctx.admin_id,
            )
            db.add(rec)
        else:
            rec.value = payload.ai_providers
            rec.updated_at = datetime.utcnow()
            rec.updated_by = admin_ctx.admin_id

    db.commit()

    audit.record_event(
        db=db,
        action=MASTER_ADMIN_SETTINGS_UPDATE,
        request=request,
        auth_context=admin_ctx,
        object_type=ObjectType.SECURITY_POLICY,
        object_id="platform_settings",
        metadata={
            "updated_sections": [
                k for k, v in [("system_defaults", payload.system_defaults), ("ai_providers", payload.ai_providers)] if v is not None
            ],
        },
    )

    return get_system_settings(admin_ctx=admin_ctx, db=db)


@router.post("/retention/sweep")
@requires(PLATFORM_MANAGE)
def trigger_retention_sweep(
    dry_run: bool = Query(True),
    batch_size: int = Query(100, ge=1, le=1000),
    company_id: Optional[int] = Query(None),
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Run or dry-run the document retention physical deletion sweep."""
    from app.services.retention_service import RetentionService
    return RetentionService.run_retention_sweep(
        db,
        dry_run=dry_run,
        batch_size=batch_size,
        company_id=company_id,
        triggered_by="manual",
    )


@router.get("/retention/runs")
@requires(PLATFORM_MANAGE)
def list_retention_runs(
    limit: int = Query(20, ge=1, le=100),
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """List recent document retention job executions and outcomes."""
    from app.models import RetentionJobRun
    rows = (
        db.query(RetentionJobRun)
        .order_by(RetentionJobRun.id.desc())
        .limit(limit)
        .all()
    )
    return [
        {
            "id": r.id,
            "started_at": r.started_at.isoformat() if r.started_at else None,
            "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            "status": r.status,
            "dry_run": r.dry_run,
            "triggered_by": r.triggered_by,
            "batch_size": r.batch_size,
            "scanned_count": r.scanned_count,
            "eligible_count": r.eligible_count,
            "deleted_count": r.deleted_count,
            "already_processed_count": r.already_processed_count,
            "failed_count": r.failed_count,
            "retryable_failed_count": r.retryable_failed_count,
            "missing_storage_count": r.missing_storage_count,
            "invalid_timestamp_count": r.invalid_timestamp_count,
            "details_json": r.details_json,
            "error_message": r.error_message,
        }
        for r in rows
    ]


# ── 14. CENTRALIZED STORAGE ADMINISTRATION & RECONCILIATION ───────────────────

@router.get("/storage/overview")
@requires(PLATFORM_MANAGE)
def get_admin_storage_overview(
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Platform-wide storage quota vs physical disk usage overview."""
    from app.models import StorageObject, StorageObjectReplica, StorageReconciliationItem

    companies = db.query(Company).order_by(Company.name.asc()).all()
    company_summaries = [StorageManager.get_company_storage_summary(db, c.id) for c in companies]

    total_quota_used = sum(s["used_bytes"] for s in company_summaries)
    total_quota_reserved = sum(s["reserved_bytes"] for s in company_summaries)
    total_quota_limit = sum(s["limit_bytes"] for s in company_summaries)
    total_company_physical = sum(s["physical_bytes"] for s in company_summaries)

    onboarding_bytes = int(
        db.query(func.coalesce(func.sum(StorageObjectReplica.size_bytes), 0))
        .join(StorageObject, StorageObject.id == StorageObjectReplica.storage_object_id)
        .filter(
            StorageObject.ownership_scope == "onboarding",
            StorageObjectReplica.status.in_(("active", "pending_cleanup")),
        )
        .scalar()
        or 0
    )

    open_missing = (
        db.query(func.count(StorageReconciliationItem.id))
        .filter(
            StorageReconciliationItem.discrepancy_type == "missing_physical_file",
            StorageReconciliationItem.resolution_status == "open",
        )
        .scalar()
        or 0
    )
    open_duplicates = (
        db.query(func.count(StorageReconciliationItem.id))
        .filter(
            StorageReconciliationItem.discrepancy_type == "legacy_duplicate_replica",
            StorageReconciliationItem.resolution_status == "open",
        )
        .scalar()
        or 0
    )
    failed_deletes = (
        db.query(func.count(StorageObject.id))
        .filter(StorageObject.status.in_(("pending_delete", "delete_failed")))
        .scalar()
        or 0
    )

    storage_counts = PlatformStorageService.get_storage_counts(db)
    return {
        "architecture_mode": StorageManager.get_architecture_mode(db),
        "active_backend": PlatformStorageService.get_active_backend(db),
        "local_objects_count": storage_counts["local_objects_count"],
        "s3_objects_count": storage_counts["s3_objects_count"],
        "canonical_storage_path": str(settings.canonical_storage_path),
        "canonical_onboarding_storage_path": str(settings.canonical_onboarding_storage_path),
        "legacy_storage_paths": [str(p) for p in settings.legacy_storage_paths_list],
        "trash_retention_days": StorageManager.get_trash_retention_days(db),
        "total_quota_used_bytes": total_quota_used,
        "total_quota_reserved_bytes": total_quota_reserved,
        "total_quota_limit_bytes": total_quota_limit,
        "total_company_physical_bytes": total_company_physical,
        "onboarding_physical_bytes": onboarding_bytes,
        "open_missing_files_count": int(open_missing),
        "open_legacy_duplicates_count": int(open_duplicates),
        "pending_or_failed_deletes_count": int(failed_deletes),
        "companies": company_summaries,
    }


@router.get("/companies/{company_id}/storage")
@requires(PLATFORM_MANAGE)
def get_admin_company_storage_detail(
    company_id: int,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Detailed storage summary, recent ledger, and open discrepancies for a company."""
    from app.models import StorageLedger, StorageReconciliationItem

    summary = StorageManager.get_company_storage_summary(db, company_id)
    ledger = (
        db.query(StorageLedger)
        .filter(StorageLedger.company_id == company_id)
        .order_by(StorageLedger.id.desc())
        .limit(50)
        .all()
    )
    items = (
        db.query(StorageReconciliationItem)
        .filter(StorageReconciliationItem.company_id == company_id)
        .order_by(StorageReconciliationItem.id.desc())
        .limit(100)
        .all()
    )
    return {
        "summary": summary,
        "ledger": [
            {
                "id": l.id,
                "event_type": l.event_type,
                "delta_bytes": l.delta_bytes,
                "balance_after_bytes": l.balance_after_bytes,
                "storage_object_id": l.storage_object_id,
                "description": l.description,
                "created_at": l.created_at.isoformat() if l.created_at else None,
            }
            for l in ledger
        ],
        "reconciliation_items": [
            {
                "id": it.id,
                "storage_object_id": it.storage_object_id,
                "discrepancy_type": it.discrepancy_type,
                "severity": it.severity,
                "resolution_status": it.resolution_status,
                "details_json": it.details_json,
                "created_at": it.created_at.isoformat() if it.created_at else None,
            }
            for it in items
        ],
    }


@router.post("/storage/backfill")
@requires(PLATFORM_MANAGE)
def trigger_storage_backfill(
    request: Request,
    company_id: Optional[int] = Query(default=None),
    activate: bool = Query(default=True),
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Idempotently backfill existing persistent files across canonical & legacy roots."""
    result = StorageManager.run_backfill(
        db, company_id=company_id, triggered_by=admin_ctx.admin_id, activate=activate
    )
    audit.record_event(
        db=db,
        action=STORAGE_BACKFILL,
        request=request,
        auth_context=admin_ctx,
        object_type=ObjectType.STORAGE,
        object_id=str(company_id or "all"),
        metadata=result,
    )
    db.commit()
    return result


@router.post("/storage/reconcile")
@requires(PLATFORM_MANAGE)
def trigger_storage_reconciliation(
    request: Request,
    company_id: Optional[int] = Query(default=None),
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Run storage verification, missing/restored file recovery, and counter resync."""
    result = StorageManager.reconcile_storage(
        db, company_id=company_id, triggered_by=admin_ctx.admin_id
    )
    audit.record_event(
        db=db,
        action=STORAGE_RECONCILE,
        request=request,
        auth_context=admin_ctx,
        object_type=ObjectType.STORAGE,
        object_id=str(company_id or "all"),
        metadata=result,
    )
    db.commit()
    return result


@router.post("/storage/cleanup-legacy-replicas")
@requires(PLATFORM_MANAGE)
def trigger_legacy_replica_cleanup(
    request: Request,
    company_id: Optional[int] = Query(default=None),
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Verify canonical copy + SHA-256 and safely remove redundant legacy mirror copies."""
    result = StorageManager.cleanup_verified_legacy_replicas(
        db, company_id=company_id, triggered_by=admin_ctx.admin_id
    )
    audit.record_event(
        db=db,
        action=STORAGE_LEGACY_CLEANUP,
        request=request,
        auth_context=admin_ctx,
        object_type=ObjectType.STORAGE,
        object_id=str(company_id or "all"),
        metadata=result,
    )
    db.commit()
    return result


@router.post("/storage/objects/{storage_object_id}/restore-missing")
@requires(PLATFORM_MANAGE)
def trigger_missing_object_restore(
    storage_object_id: int,
    request: Request,
    force: bool = Query(default=False),
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Verify and reinstate a previously missing storage object when restored to disk."""
    result = StorageManager.restore_missing_object(
        db, storage_object_id=storage_object_id, force=force, restored_by=admin_ctx.admin_id
    )
    audit.record_event(
        db=db,
        action=STORAGE_MISSING_RESTORE,
        request=request,
        auth_context=admin_ctx,
        object_type=ObjectType.STORAGE,
        object_id=str(storage_object_id),
        metadata=result,
    )
    db.commit()
    return result


@router.post("/storage/purge-expired-trash")
@requires(PLATFORM_MANAGE)
def trigger_expired_trash_purge(
    request: Request,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Manually execute automatic purge for documents past their Trash retention deadline."""
    purged_count = StorageManager.purge_expired_trash(db)
    audit.record_event(
        db=db,
        action=STORAGE_TRASH_PURGE,
        request=request,
        auth_context=admin_ctx,
        object_type=ObjectType.STORAGE,
        object_id="trash",
        metadata={"purged_count": purged_count},
    )
    db.commit()
    return {"purged_count": purged_count}


@router.get("/storage/reconciliation-items")
@requires(PLATFORM_MANAGE)
def list_reconciliation_items(
    status_filter: Optional[str] = Query(default="open"),
    discrepancy_type: Optional[str] = Query(default=None),
    company_id: Optional[int] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """List storage reconciliation discrepancies."""
    from app.models import StorageReconciliationItem

    q = db.query(StorageReconciliationItem)
    if status_filter and status_filter != "all":
        q = q.filter(StorageReconciliationItem.resolution_status == status_filter)
    if discrepancy_type:
        q = q.filter(StorageReconciliationItem.discrepancy_type == discrepancy_type)
    if company_id is not None:
        q = q.filter(StorageReconciliationItem.company_id == company_id)

    items = q.order_by(StorageReconciliationItem.id.desc()).limit(limit).all()
    return [
        {
            "id": it.id,
            "run_id": it.run_id,
            "company_id": it.company_id,
            "storage_object_id": it.storage_object_id,
            "discrepancy_type": it.discrepancy_type,
            "severity": it.severity,
            "resolution_status": it.resolution_status,
            "details_json": it.details_json,
            "resolved_at": it.resolved_at.isoformat() if it.resolved_at else None,
            "created_at": it.created_at.isoformat() if it.created_at else None,
        }
        for it in items
    ]


@router.post("/storage/reconciliation-items/{item_id}/ignore")
@requires(PLATFORM_MANAGE)
def ignore_reconciliation_item(
    item_id: int,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Mark an open reconciliation discrepancy as acknowledged/ignored."""
    from app.models import StorageReconciliationItem

    item = db.query(StorageReconciliationItem).filter(StorageReconciliationItem.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Reconciliation item not found")
    item.resolution_status = "ignored"
    item.resolved_at = datetime.utcnow()
    item.resolved_by = admin_ctx.admin_id
    db.commit()
    return {"status": "ignored", "id": item_id}


class S3StorageConfigPayload(BaseModel):
    bucket_name: str
    region: str = "ap-south-1"
    endpoint_url: Optional[str] = None
    key_prefix: Optional[str] = ""
    auth_method: str = "iam_role"
    access_key_id: Optional[str] = None
    secret_access_key: Optional[str] = None
    encryption_mode: str = "SSE-S3"
    kms_key_id: Optional[str] = None
    s3_enabled: Optional[bool] = None


class SwitchStorageBackendPayload(BaseModel):
    target_backend: str
    confirmed: bool = False
    reason: Optional[str] = None
    password: str = ""
    totp_code: Optional[str] = None


@router.get("/storage/config")
@requires(PLATFORM_MANAGE)
def get_platform_storage_config(
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Master Admin only: inspect platform storage backend and sanitized S3 configuration."""
    from app.services.mfa_service import MfaService

    cfg = PlatformStorageService.get_public_config(db)
    cfg["tfa_enabled"] = MfaService.is_mfa_enabled(db, "master_admin", admin_ctx.admin_id)
    return cfg


@router.put("/storage/config")
@requires(PLATFORM_MANAGE)
def update_platform_storage_config(
    payload: S3StorageConfigPayload,
    request: Request,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Master Admin only: configure S3 bucket settings and optional encrypted credentials."""
    try:
        config, creds_rotated = PlatformStorageService.update_s3_config(
            db,
            bucket_input=payload.bucket_name,
            region=payload.region,
            endpoint_url=payload.endpoint_url,
            key_prefix=payload.key_prefix,
            auth_method=payload.auth_method,
            access_key_id=payload.access_key_id,
            secret_access_key=payload.secret_access_key,
            encryption_mode=payload.encryption_mode,
            kms_key_id=payload.kms_key_id,
            s3_enabled=payload.s3_enabled,
            admin_id=admin_ctx.admin_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    audit.record_event(
        db=db,
        action=STORAGE_CONFIG_UPDATE,
        request=request,
        auth_context=admin_ctx,
        object_type=ObjectType.STORAGE,
        object_id="platform_storage",
        metadata={
            "bucket_name": config["bucket_name"],
            "region": config["region"],
            "auth_method": config["auth_method"],
            "encryption_mode": config["encryption_mode"],
            "s3_enabled": config["s3_enabled"],
            "credentials_rotated": creds_rotated,
        },
    )
    db.commit()
    return config


@router.post("/storage/test-connection")
@requires(PLATFORM_MANAGE)
def test_platform_s3_connection(
    request: Request,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Master Admin only: verify S3 bucket authentication, permissions, and encryption safely."""
    res = PlatformStorageService.test_s3_connection(db, admin_id=admin_ctx.admin_id)
    audit.record_event(
        db=db,
        action=STORAGE_CONNECTION_TEST,
        request=request,
        auth_context=admin_ctx,
        object_type=ObjectType.STORAGE,
        object_id="platform_storage",
        metadata={
            "success": bool(res.get("success")),
            "connection_status": res.get("connection_status"),
            "bucket_name": res.get("bucket_name"),
            "region": res.get("region"),
        },
    )
    db.commit()
    return res


@router.post("/storage/switch-backend")
@requires(PLATFORM_MANAGE)
def switch_platform_storage_backend(
    payload: SwitchStorageBackendPayload,
    request: Request,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Master Admin only: switch active backend between 'local' and 's3'."""
    from app.auth import verify_password
    from app.models import MasterAdmin
    from app.services.mfa_service import MfaService

    if not payload.confirmed:
        raise HTTPException(
            status_code=400,
            detail="Explicit confirmation is required to switch the active storage backend.",
        )

    admin = db.query(MasterAdmin).filter(MasterAdmin.id == admin_ctx.admin_id).first()
    if not admin:
        raise HTTPException(status_code=404, detail="Master Admin account not found.")

    if not (payload.password or "").strip():
        raise HTTPException(
            status_code=403,
            detail="Master Admin password is required to switch the active storage backend.",
        )
    if not verify_password(payload.password, admin.password_hash):
        raise HTTPException(
            status_code=403,
            detail="Invalid Master Admin password.",
        )

    tfa_enabled = MfaService.is_mfa_enabled(db, "master_admin", admin.id)
    if tfa_enabled:
        clean_totp = (payload.totp_code or "").strip()
        if not clean_totp:
            raise HTTPException(
                status_code=403,
                detail="Two-factor authentication (TFA) code is required to switch the active storage backend.",
            )
        ok, err_msg = MfaService.verify_totp_code(
            db, "master_admin", admin.id, clean_totp, auto_commit=False
        )
        if not ok:
            raise HTTPException(
                status_code=403,
                detail=err_msg or "Invalid two-factor authentication (TFA) code.",
            )

    config, prev_backend, new_backend = PlatformStorageService.switch_active_backend(
        db,
        target_backend=payload.target_backend,
        admin_id=admin_ctx.admin_id,
    )
    config["tfa_enabled"] = tfa_enabled
    audit.record_event(
        db=db,
        action=STORAGE_BACKEND_SWITCH,
        request=request,
        auth_context=admin_ctx,
        object_type=ObjectType.STORAGE,
        object_id="platform_storage",
        metadata={
            "previous_backend": prev_backend,
            "new_backend": new_backend,
            "bucket_name": config.get("bucket_name") or None,
            "reason": (payload.reason or "").strip() or None,
        },
    )
    db.commit()
    return config


@router.delete("/storage/s3-config")
@requires(PLATFORM_MANAGE)
def delete_platform_s3_config(
    request: Request,
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
    db: Session = Depends(get_db),
):
    """Master Admin only: remove S3 configuration when no S3 objects remain."""
    config = PlatformStorageService.remove_s3_config(db, admin_id=admin_ctx.admin_id)
    audit.record_event(
        db=db,
        action=STORAGE_CONFIG_REMOVE,
        request=request,
        auth_context=admin_ctx,
        object_type=ObjectType.STORAGE,
        object_id="platform_storage",
        metadata={"active_backend": config["active_backend"]},
    )
    db.commit()
    return config


