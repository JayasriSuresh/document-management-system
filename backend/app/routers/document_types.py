"""
API Router for Track 1: Company-Specific Document Types & Master Admin Global Templates.
"""

from typing import List, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import ActorType, ObjectType, audit
from app.audit.events import (
    DOCUMENT_TYPE_CREATE,
    DOCUMENT_TYPE_TOGGLE,
    DOCUMENT_TYPE_UPDATE,
    GLOBAL_DOCUMENT_TYPE_CREATE,
    GLOBAL_DOCUMENT_TYPE_TOGGLE,
    GLOBAL_DOCUMENT_TYPE_UPDATE,
)
from app.auth.dependencies import require_permission, requires
from app.auth.permissions import (
    DOCUMENT_TYPE_MANAGE,
    DOCUMENT_TYPE_VIEW,
    PLATFORM_MANAGE,
)
from app.context import AuthContext, MasterAdminContext
from app.database import get_db
from app.models import Company, CompanyDocumentType, Document, GlobalDocumentTypeTemplate
from app.schemas import (
    CompanyDocumentTypeCreate,
    CompanyDocumentTypeOut,
    CompanyDocumentTypeUpdate,
    DocumentTypeToggleRequest,
    GlobalDocumentTypeCreate,
    GlobalDocumentTypeOut,
    GlobalDocumentTypeUpdate,
)
from app.services.document_type_service import (
    DocumentTypeService,
    clean_doc_type_name,
    normalize_code,
    normalize_doc_type_name,
)

router = APIRouter(tags=["Document Types"])


def _require_tenant_ctx(ctx: Union[AuthContext, MasterAdminContext]) -> AuthContext:
    if isinstance(ctx, MasterAdminContext) or not isinstance(ctx, AuthContext):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Company portal session required.",
        )
    ctx.assert_active_company()
    return ctx


# ── Company-Specific Document Type Endpoints ──────────────────────────────────

@router.get("/api/company/document-types", response_model=List[CompanyDocumentTypeOut])
@requires(DOCUMENT_TYPE_VIEW)
def list_company_document_types(
    purpose: str = Query("all", description="all | filter | active | upload"),
    db: Session = Depends(get_db),
    ctx: Union[AuthContext, MasterAdminContext] = Depends(require_permission(DOCUMENT_TYPE_VIEW)),
):
    """
    List company-specific document types.
    - `purpose=upload`: returns active, upload-selectable business types only (excludes General Invoice (Legacy)).
    - `purpose=all` / `filter`: returns all configured types (including inactive & legacy fallback) for search filters and management.
    """
    auth_ctx = _require_tenant_ctx(ctx)
    normalized_purpose = (purpose or "all").strip().lower()
    if normalized_purpose not in ("all", "filter", "active", "upload"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid purpose parameter. Use 'all', 'filter', 'active', or 'upload'.",
        )
    return DocumentTypeService.list_company_types(
        db,
        auth_ctx.company_id,
        purpose=normalized_purpose,
    )


@router.post(
    "/api/company/document-types",
    response_model=CompanyDocumentTypeOut,
    status_code=status.HTTP_201_CREATED,
)
@requires(DOCUMENT_TYPE_MANAGE)
def create_company_document_type(
    request: Request,
    payload: CompanyDocumentTypeCreate,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(DOCUMENT_TYPE_MANAGE)),
):
    auth_ctx = _require_tenant_ctx(ctx)
    cdt = DocumentTypeService.create_company_type(
        db,
        company_id=auth_ctx.company_id,
        user_id=auth_ctx.user_id,
        name=payload.name,
        description=payload.description,
        supports_invoice_subtype=payload.supports_invoice_subtype,
        extraction_template_type=payload.extraction_template_type,
        sort_order=payload.sort_order,
        global_template_id=payload.global_template_id,
    )
    audit.record_event(
        db=db,
        action=DOCUMENT_TYPE_CREATE,
        request=request,
        auth_context=auth_ctx,
        object_type=ObjectType.DOCUMENT_TYPE,
        object_id=cdt.id,
        metadata={
            "document_type_id": cdt.id,
            "document_type_code": cdt.code,
            "document_type_name": cdt.name,
            "supports_invoice_subtype": cdt.supports_invoice_subtype,
            "extraction_template_type": cdt.extraction_template_type,
            "global_template_id": cdt.global_template_id,
        },
    )
    db.commit()
    db.refresh(cdt)
    out = CompanyDocumentTypeOut.model_validate(cdt)
    out.document_count = 0
    return out


@router.patch("/api/company/document-types/{type_id}", response_model=CompanyDocumentTypeOut)
@requires(DOCUMENT_TYPE_MANAGE)
def update_company_document_type(
    request: Request,
    type_id: int,
    payload: CompanyDocumentTypeUpdate,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(DOCUMENT_TYPE_MANAGE)),
):
    auth_ctx = _require_tenant_ctx(ctx)
    fields_set = payload.model_fields_set
    cdt, changes = DocumentTypeService.update_company_type(
        db,
        company_id=auth_ctx.company_id,
        type_id=type_id,
        user_id=auth_ctx.user_id,
        name=payload.name if "name" in fields_set else None,
        description=payload.description if "description" in fields_set else None,
        description_provided=("description" in fields_set),
        supports_invoice_subtype=payload.supports_invoice_subtype if "supports_invoice_subtype" in fields_set else None,
        extraction_template_type=payload.extraction_template_type if "extraction_template_type" in fields_set else None,
        extraction_template_provided=("extraction_template_type" in fields_set),
        sort_order=payload.sort_order if "sort_order" in fields_set else None,
    )
    doc_count = (
        db.query(Document.id)
        .filter(
            Document.company_id == auth_ctx.company_id,
            Document.document_type_id == cdt.id,
            Document.purged_at.is_(None),
        )
        .count()
    )
    audit.record_event(
        db=db,
        action=DOCUMENT_TYPE_UPDATE,
        request=request,
        auth_context=auth_ctx,
        object_type=ObjectType.DOCUMENT_TYPE,
        object_id=cdt.id,
        metadata={
            "document_type_id": cdt.id,
            "document_type_code": cdt.code,
            "document_type_name": cdt.name,
            **changes,
        },
    )
    db.commit()
    db.refresh(cdt)
    out = CompanyDocumentTypeOut.model_validate(cdt)
    out.document_count = doc_count
    return out


@router.post("/api/company/document-types/{type_id}/toggle", response_model=CompanyDocumentTypeOut)
@requires(DOCUMENT_TYPE_MANAGE)
def toggle_company_document_type(
    request: Request,
    type_id: int,
    payload: DocumentTypeToggleRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(DOCUMENT_TYPE_MANAGE)),
):
    auth_ctx = _require_tenant_ctx(ctx)
    cdt = DocumentTypeService.toggle_company_type(
        db,
        company_id=auth_ctx.company_id,
        type_id=type_id,
        user_id=auth_ctx.user_id,
        is_active=payload.is_active,
    )
    doc_count = (
        db.query(Document.id)
        .filter(
            Document.company_id == auth_ctx.company_id,
            Document.document_type_id == cdt.id,
            Document.purged_at.is_(None),
        )
        .count()
    )
    audit.record_event(
        db=db,
        action=DOCUMENT_TYPE_TOGGLE,
        request=request,
        auth_context=auth_ctx,
        object_type=ObjectType.DOCUMENT_TYPE,
        object_id=cdt.id,
        metadata={
            "document_type_id": cdt.id,
            "document_type_code": cdt.code,
            "document_type_name": cdt.name,
            "document_type_is_active": cdt.is_active,
        },
    )
    db.commit()
    db.refresh(cdt)
    out = CompanyDocumentTypeOut.model_validate(cdt)
    out.document_count = doc_count
    return out


@router.delete("/api/company/document-types/{type_id}")
@requires(DOCUMENT_TYPE_MANAGE)
def delete_company_document_type(
    type_id: int,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission(DOCUMENT_TYPE_MANAGE)),
):
    auth_ctx = _require_tenant_ctx(ctx)
    DocumentTypeService.delete_company_type(
        db,
        company_id=auth_ctx.company_id,
        type_id=type_id,
    )
    db.commit()
    return {"message": "Document type deleted."}


# ── Master Admin Global Document Type Template Endpoints ──────────────────────

@router.get("/api/admin/document-types/templates", response_model=List[GlobalDocumentTypeOut])
@requires(PLATFORM_MANAGE)
def list_global_document_type_templates(
    db: Session = Depends(get_db),
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
):
    DocumentTypeService.ensure_global_defaults_seeded(db)
    db.commit()
    return (
        db.query(GlobalDocumentTypeTemplate)
        .order_by(GlobalDocumentTypeTemplate.sort_order.asc(), GlobalDocumentTypeTemplate.id.asc())
        .all()
    )


@router.post(
    "/api/admin/document-types/templates",
    response_model=GlobalDocumentTypeOut,
    status_code=status.HTTP_201_CREATED,
)
@requires(PLATFORM_MANAGE)
def create_global_document_type_template(
    request: Request,
    payload: GlobalDocumentTypeCreate,
    db: Session = Depends(get_db),
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
):
    cleaned_name = clean_doc_type_name(payload.name)
    norm_name = normalize_doc_type_name(cleaned_name)
    code = normalize_code(payload.code, cleaned_name)

    dup = (
        db.query(GlobalDocumentTypeTemplate.id)
        .filter(
            (GlobalDocumentTypeTemplate.normalized_name == norm_name)
            | (GlobalDocumentTypeTemplate.code == code)
        )
        .first()
    )
    if dup:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A global document type template with this name or code already exists.",
        )

    tpl = GlobalDocumentTypeTemplate(
        code=code,
        name=cleaned_name,
        normalized_name=norm_name,
        description=(payload.description.strip() if payload.description else None),
        supports_invoice_subtype=bool(payload.supports_invoice_subtype),
        extraction_template_type=(payload.extraction_template_type.strip().lower() if payload.extraction_template_type else None),
        is_default_for_new_companies=bool(payload.is_default_for_new_companies),
        is_upload_selectable=bool(payload.is_upload_selectable),
        is_system_fallback=False,
        is_active=True,
        sort_order=payload.sort_order,
    )
    db.add(tpl)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A global document type template with this name or code already exists.",
        )

    audit.record_event(
        db=db,
        action=GLOBAL_DOCUMENT_TYPE_CREATE,
        request=request,
        ctx=admin_ctx,
        object_type=ObjectType.DOCUMENT_TYPE,
        object_id=tpl.id,
        metadata={
            "global_template_id": tpl.id,
            "document_type_code": tpl.code,
            "document_type_name": tpl.name,
            "supports_invoice_subtype": tpl.supports_invoice_subtype,
        },
    )
    db.commit()
    db.refresh(tpl)
    return tpl


@router.patch("/api/admin/document-types/templates/{template_id}", response_model=GlobalDocumentTypeOut)
@requires(PLATFORM_MANAGE)
def update_global_document_type_template(
    request: Request,
    template_id: int,
    payload: GlobalDocumentTypeUpdate,
    db: Session = Depends(get_db),
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
):
    tpl = db.query(GlobalDocumentTypeTemplate).filter(GlobalDocumentTypeTemplate.id == template_id).with_for_update().first()
    if not tpl:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Global template not found.")

    fields_set = payload.model_fields_set
    changes = {}
    if "name" in fields_set and payload.name is not None:
        cleaned_name = clean_doc_type_name(payload.name)
        norm_name = normalize_doc_type_name(cleaned_name)
        if norm_name != tpl.normalized_name:
            dup = (
                db.query(GlobalDocumentTypeTemplate.id)
                .filter(
                    GlobalDocumentTypeTemplate.normalized_name == norm_name,
                    GlobalDocumentTypeTemplate.id != tpl.id,
                )
                .first()
            )
            if dup:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Template name already exists.")
        if cleaned_name != tpl.name:
            changes["previous_name"] = tpl.name
            changes["new_name"] = cleaned_name
        tpl.name = cleaned_name
        tpl.normalized_name = norm_name

    if "description" in fields_set:
        tpl.description = payload.description.strip() if payload.description else None
    if "supports_invoice_subtype" in fields_set and payload.supports_invoice_subtype is not None:
        tpl.supports_invoice_subtype = bool(payload.supports_invoice_subtype)
    if "extraction_template_type" in fields_set:
        tpl.extraction_template_type = payload.extraction_template_type.strip().lower() if payload.extraction_template_type else None
    if "is_default_for_new_companies" in fields_set and payload.is_default_for_new_companies is not None:
        tpl.is_default_for_new_companies = bool(payload.is_default_for_new_companies)
    if "is_upload_selectable" in fields_set and payload.is_upload_selectable is not None:
        tpl.is_upload_selectable = bool(payload.is_upload_selectable)
    if "sort_order" in fields_set and payload.sort_order is not None:
        tpl.sort_order = payload.sort_order

    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Template name conflict.")

    audit.record_event(
        db=db,
        action=GLOBAL_DOCUMENT_TYPE_UPDATE,
        request=request,
        ctx=admin_ctx,
        object_type=ObjectType.DOCUMENT_TYPE,
        object_id=tpl.id,
        metadata={
            "global_template_id": tpl.id,
            "document_type_code": tpl.code,
            "document_type_name": tpl.name,
            **changes,
        },
    )
    db.commit()
    db.refresh(tpl)
    return tpl


@router.post("/api/admin/document-types/templates/{template_id}/toggle", response_model=GlobalDocumentTypeOut)
@requires(PLATFORM_MANAGE)
def toggle_global_document_type_template(
    request: Request,
    template_id: int,
    payload: DocumentTypeToggleRequest,
    db: Session = Depends(get_db),
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
):
    tpl = db.query(GlobalDocumentTypeTemplate).filter(GlobalDocumentTypeTemplate.id == template_id).with_for_update().first()
    if not tpl:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Global template not found.")

    if tpl.is_system_fallback and not payload.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="System compatibility fallback template must remain active for future company provisioning.",
        )

    tpl.is_active = bool(payload.is_active)
    db.flush()

    audit.record_event(
        db=db,
        action=GLOBAL_DOCUMENT_TYPE_TOGGLE,
        request=request,
        ctx=admin_ctx,
        object_type=ObjectType.DOCUMENT_TYPE,
        object_id=tpl.id,
        metadata={
            "global_template_id": tpl.id,
            "document_type_code": tpl.code,
            "document_type_name": tpl.name,
            "document_type_is_active": tpl.is_active,
        },
    )
    db.commit()
    db.refresh(tpl)
    return tpl


@router.get("/api/admin/companies/{company_id}/document-types", response_model=List[CompanyDocumentTypeOut])
@requires(PLATFORM_MANAGE)
def admin_view_company_document_types(
    company_id: int,
    db: Session = Depends(get_db),
    admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
):
    """Read-only Master Admin view of a company's configured document types."""
    comp = db.query(Company).filter(Company.id == company_id).first()
    if not comp:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
    return DocumentTypeService.list_company_types(db, company_id, purpose="all")
