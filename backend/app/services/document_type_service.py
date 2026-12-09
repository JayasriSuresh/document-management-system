"""
Service layer for Track 1: Global Default Templates & Company-Specific Document Types.

Design invariants:
- Stable company document-type IDs and immutable `code` per company.
- Case/whitespace-insensitive uniqueness via `normalized_name` within each company.
- Concurrency-safe `resolve_legacy_fallback_type` using nested savepoints +
  unique-constraint recovery so losing transactions never poison the SQLAlchemy session.
- `general_invoice_legacy` (`is_system_fallback=True`, `is_upload_selectable=False`,
  `supports_invoice_subtype=True`, `extraction_template_type=None`) guarantees legacy
  API compatibility without appearing in new upload dropdowns or forcing GST templates.
- Master Admin changes to global templates NEVER overwrite existing companies' rows.
"""

import re
import uuid
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import CompanyDocumentType, Document, GlobalDocumentTypeTemplate


LEGACY_FALLBACK_CODE = "general_invoice_legacy"

CANONICAL_INVOICE_TYPES: Tuple[str, ...] = (
    "Tax Invoice",
    "Invoice",
    "Bill of Supply",
    "Cash Memo",
    "Retail Invoice",
    "Export Invoice",
    "Proforma Invoice",
    "Credit Note",
    "Debit Note",
    "Receipt Voucher",
    "Payment Voucher",
    "Refund Voucher",
    "Revised Invoice",
    "Delivery Challan",
    "Other",
)
_CANONICAL_INVOICE_TYPES_BY_LOWER: Dict[str, str] = {v.lower(): v for v in CANONICAL_INVOICE_TYPES}


def validate_canonical_invoice_type(raw_value: Optional[str]) -> Optional[str]:
    """
    Validate an invoice subtype against the canonical allowlist.
    Returns None if omitted/blank, canonical casing if valid, or raises ValueError.
    """
    if raw_value is None:
        return None
    cleaned = " ".join(raw_value.strip().split())
    if not cleaned:
        return None
    canonical = _CANONICAL_INVOICE_TYPES_BY_LOWER.get(cleaned.lower())
    if not canonical:
        allowed = ", ".join(CANONICAL_INVOICE_TYPES)
        raise ValueError(f"Unsupported invoice_type '{cleaned}'. Allowed values: {allowed}.")
    return canonical

DEFAULT_GLOBAL_TEMPLATES: Tuple[Dict[str, Any], ...] = (
    {
        "code": "purchase_invoice",
        "name": "Purchase Invoice",
        "description": "Vendor and supplier invoices received for purchases and procurement.",
        "supports_invoice_subtype": True,
        "extraction_template_type": "gst_invoice",
        "is_default_for_new_companies": True,
        "is_upload_selectable": True,
        "is_system_fallback": False,
        "sort_order": 10,
    },
    {
        "code": "sales_invoice",
        "name": "Sales Invoice",
        "description": "Uploaded copies of customer billing and outbound sales invoices.",
        "supports_invoice_subtype": True,
        "extraction_template_type": "gst_invoice",
        "is_default_for_new_companies": True,
        "is_upload_selectable": True,
        "is_system_fallback": False,
        "sort_order": 20,
    },
    {
        "code": "expenses",
        "name": "Expenses",
        "description": "Reimbursements, travel bills, utility receipts, and operational expense records.",
        "supports_invoice_subtype": False,
        "extraction_template_type": None,
        "is_default_for_new_companies": True,
        "is_upload_selectable": True,
        "is_system_fallback": False,
        "sort_order": 30,
    },
    {
        "code": "leave_letter",
        "name": "Leave Letter",
        "description": "Employee leave requests and HR correspondence.",
        "supports_invoice_subtype": False,
        "extraction_template_type": None,
        "is_default_for_new_companies": True,
        "is_upload_selectable": True,
        "is_system_fallback": False,
        "sort_order": 40,
    },
    {
        "code": "quotation",
        "name": "Quotation",
        "description": "Vendor or customer price quotes and commercial proposals.",
        "supports_invoice_subtype": False,
        "extraction_template_type": None,
        "is_default_for_new_companies": True,
        "is_upload_selectable": True,
        "is_system_fallback": False,
        "sort_order": 50,
    },
    {
        "code": "release_order",
        "name": "Release Order",
        "description": "Authorized release orders and dispatch instructions.",
        "supports_invoice_subtype": False,
        "extraction_template_type": None,
        "is_default_for_new_companies": True,
        "is_upload_selectable": True,
        "is_system_fallback": False,
        "sort_order": 60,
    },
    {
        "code": "others",
        "name": "Others",
        "description": "General documents, resumes, correspondence, and miscellaneous files.",
        "supports_invoice_subtype": False,
        "extraction_template_type": None,
        "is_default_for_new_companies": True,
        "is_upload_selectable": True,
        "is_system_fallback": False,
        "sort_order": 70,
    },
    {
        "code": LEGACY_FALLBACK_CODE,
        "name": "General Invoice (Legacy)",
        "description": "System compatibility classification for historical documents and legacy API uploads without an explicit document type.",
        "supports_invoice_subtype": True,
        "extraction_template_type": None,
        "is_default_for_new_companies": True,
        "is_upload_selectable": False,
        "is_system_fallback": True,
        "sort_order": 999,
    },
)


def normalize_doc_type_name(name: str) -> str:
    """Normalize display name for case-insensitive and whitespace-collapsed uniqueness."""
    cleaned = " ".join((name or "").strip().split())
    if not cleaned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Document type name cannot be empty.",
        )
    return cleaned.lower()


def clean_doc_type_name(name: str) -> str:
    """Collapse surrounding/internal redundant whitespace while preserving casing."""
    cleaned = " ".join((name or "").strip().split())
    if not cleaned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Document type name cannot be empty.",
        )
    return cleaned


def normalize_code(raw_code: Optional[str], fallback_name: str) -> str:
    """Generate a safe, lowercase snake_case immutable code."""
    base = (raw_code or fallback_name or "").strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "_", base).strip("_")
    if not slug:
        slug = f"doc_type_{uuid.uuid4().hex[:8]}"
    return slug[:64]


def _generate_unique_company_code(db: Session, company_id: int, base_name: str) -> str:
    """Allocate an unused immutable code inside a company."""
    base_slug = normalize_code(None, base_name)[:54]
    candidate = base_slug
    suffix = 2
    while (
        db.query(CompanyDocumentType.id)
        .filter(
            CompanyDocumentType.company_id == company_id,
            CompanyDocumentType.code == candidate,
        )
        .first()
        is not None
    ):
        candidate = f"{base_slug}_{suffix}"
        suffix += 1
    return candidate


def _clean_template_type(val: Optional[str]) -> Optional[str]:
    if val is None:
        return None
    cleaned = val.strip().lower()
    return cleaned or None


class DocumentTypeService:
    """Authoritative business logic for Global & Company-Specific Document Types."""

    @staticmethod
    def ensure_global_defaults_seeded(db: Session) -> None:
        """
        Concurrency-safe lazy seed of baseline GlobalDocumentTypeTemplate rows
        for fresh/test DBs where Alembic seed data was not run directly.
        """
        existing_codes = {
            row[0]
            for row in db.query(GlobalDocumentTypeTemplate.code).all()
        }
        missing = [item for item in DEFAULT_GLOBAL_TEMPLATES if item["code"] not in existing_codes]
        if not missing:
            return

        for item in missing:
            norm = item["name"].strip().lower()
            try:
                with db.begin_nested():
                    tpl = GlobalDocumentTypeTemplate(
                        code=item["code"],
                        name=item["name"],
                        normalized_name=norm,
                        description=item["description"],
                        supports_invoice_subtype=item["supports_invoice_subtype"],
                        extraction_template_type=item["extraction_template_type"],
                        is_default_for_new_companies=item["is_default_for_new_companies"],
                        is_upload_selectable=item["is_upload_selectable"],
                        is_system_fallback=item["is_system_fallback"],
                        is_active=True,
                        sort_order=item["sort_order"],
                    )
                    db.add(tpl)
                    db.flush()
            except IntegrityError:
                # Lost a concurrent seed race cleanly inside the savepoint
                pass

    @classmethod
    def provision_company_defaults(cls, db: Session, company_id: int) -> List[CompanyDocumentType]:
        """
        Clone all active `is_default_for_new_companies=True` global templates into
        `company_document_types` for a company. Concurrency-safe and idempotent.
        """
        cls.ensure_global_defaults_seeded(db)

        defaults = (
            db.query(GlobalDocumentTypeTemplate)
            .filter(
                GlobalDocumentTypeTemplate.is_default_for_new_companies.is_(True),
                GlobalDocumentTypeTemplate.is_active.is_(True),
            )
            .order_by(GlobalDocumentTypeTemplate.sort_order.asc(), GlobalDocumentTypeTemplate.id.asc())
            .all()
        )

        # Guarantee legacy fallback template is always provisioned even if deactivated globally in catalog
        has_legacy_in_defaults = any(t.code == LEGACY_FALLBACK_CODE for t in defaults)
        if not has_legacy_in_defaults:
            legacy_tpl = (
                db.query(GlobalDocumentTypeTemplate)
                .filter(GlobalDocumentTypeTemplate.code == LEGACY_FALLBACK_CODE)
                .first()
            )
            if legacy_tpl:
                defaults.append(legacy_tpl)

        created_or_existing: List[CompanyDocumentType] = []
        for tpl in defaults:
            existing = (
                db.query(CompanyDocumentType)
                .filter(
                    CompanyDocumentType.company_id == company_id,
                    CompanyDocumentType.code == tpl.code,
                )
                .first()
            )
            if existing:
                created_or_existing.append(existing)
                continue

            try:
                with db.begin_nested():
                    cdt = CompanyDocumentType(
                        company_id=company_id,
                        global_template_id=tpl.id,
                        code=tpl.code,
                        name=tpl.name,
                        normalized_name=tpl.normalized_name,
                        description=tpl.description,
                        supports_invoice_subtype=tpl.supports_invoice_subtype,
                        extraction_template_type=tpl.extraction_template_type,
                        is_upload_selectable=tpl.is_upload_selectable,
                        is_system_fallback=tpl.is_system_fallback,
                        is_active=True,
                        sort_order=tpl.sort_order,
                    )
                    db.add(cdt)
                    db.flush()
                    created_or_existing.append(cdt)
            except IntegrityError:
                # Recover cleanly if another concurrent request seeded the same company/code/name
                recovered = (
                    db.query(CompanyDocumentType)
                    .filter(
                        CompanyDocumentType.company_id == company_id,
                        CompanyDocumentType.code == tpl.code,
                    )
                    .first()
                )
                if recovered:
                    created_or_existing.append(recovered)

        return created_or_existing

    @classmethod
    def resolve_legacy_fallback_type(cls, db: Session, company_id: int) -> CompanyDocumentType:
        """
        Concurrency-safe lookup/self-heal of a company's dedicated
        `general_invoice_legacy` compatibility record.

        Ignores `is_upload_selectable` and `is_active` so old API clients omitting
        `document_type_id` keep resolving cleanly even when hidden from UI or deactivated.
        Uses nested savepoint recovery so unique-constraint races never abort the outer session.
        """
        existing = (
            db.query(CompanyDocumentType)
            .filter(
                CompanyDocumentType.company_id == company_id,
                CompanyDocumentType.code == LEGACY_FALLBACK_CODE,
            )
            .first()
        )
        if existing:
            return existing

        cls.ensure_global_defaults_seeded(db)
        global_legacy = (
            db.query(GlobalDocumentTypeTemplate)
            .filter(GlobalDocumentTypeTemplate.code == LEGACY_FALLBACK_CODE)
            .first()
        )
        legacy_def = next(item for item in DEFAULT_GLOBAL_TEMPLATES if item["code"] == LEGACY_FALLBACK_CODE)
        base_name = legacy_def["name"]
        base_norm = normalize_doc_type_name(base_name)

        # If a company already created a custom type with the exact display name "General Invoice (Legacy)",
        # keep code='general_invoice_legacy' unique by disambiguating only the fallback display label if needed.
        name_conflict = (
            db.query(CompanyDocumentType.id)
            .filter(
                CompanyDocumentType.company_id == company_id,
                CompanyDocumentType.normalized_name == base_norm,
            )
            .first()
        )
        resolved_name = f"{base_name} (System)" if name_conflict else base_name
        resolved_norm = normalize_doc_type_name(resolved_name)

        try:
            with db.begin_nested():
                fallback = CompanyDocumentType(
                    company_id=company_id,
                    global_template_id=global_legacy.id if global_legacy else None,
                    code=LEGACY_FALLBACK_CODE,
                    name=resolved_name,
                    normalized_name=resolved_norm,
                    description=legacy_def["description"],
                    supports_invoice_subtype=True,
                    extraction_template_type=None,
                    is_upload_selectable=False,
                    is_system_fallback=True,
                    is_active=True,
                    sort_order=999,
                )
                db.add(fallback)
                db.flush()
                return fallback
        except IntegrityError:
            # Another concurrent worker won the insert race inside this savepoint; re-query cleanly.
            winner = (
                db.query(CompanyDocumentType)
                .filter(
                    CompanyDocumentType.company_id == company_id,
                    CompanyDocumentType.code == LEGACY_FALLBACK_CODE,
                )
                .first()
            )
            if winner:
                return winner
            raise

    @classmethod
    def resolve_for_upload(
        cls,
        db: Session,
        company_id: int,
        document_type_id: Optional[int],
    ) -> Tuple[CompanyDocumentType, bool]:
        """
        Resolve and validate CompanyDocumentType for document upload.
        Returns (CompanyDocumentType, is_legacy_fallback).

        - If `document_type_id` is omitted (legacy API caller): returns `general_invoice_legacy`
          and marks `is_legacy_fallback = True`.
        - If `document_type_id` is provided: enforces strict tenant ownership (`404` anti-enumeration),
          plus active & `is_upload_selectable` checks (`400 Bad Request` otherwise).
        """
        if document_type_id is None:
            return cls.resolve_legacy_fallback_type(db, company_id), True

        cdt = (
            db.query(CompanyDocumentType)
            .filter(
                CompanyDocumentType.id == document_type_id,
                CompanyDocumentType.company_id == company_id,
            )
            .first()
        )
        if not cdt:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Document type not found.",
            )
        if not cdt.is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Document type '{cdt.name}' is inactive and cannot be used for new uploads.",
            )
        if not cdt.is_upload_selectable:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Document type '{cdt.name}' is a system compatibility type and cannot be selected for new uploads.",
            )
        return cdt, False

    @classmethod
    def list_company_types(
        cls,
        db: Session,
        company_id: int,
        *,
        purpose: str = "all",
    ) -> List[Dict[str, Any]]:
        """
        List company document types with non-purged document counts.
        - `purpose='upload'`: returns only `is_active == True AND is_upload_selectable == True`
          (excludes `General Invoice (Legacy)` from new upload dropdowns).
        - `purpose='all'` / `'filter'`: returns all configured types including inactive
          and legacy compatibility types for search filters, historical badges, and admin management.
        """
        existing_count = (
            db.query(CompanyDocumentType.id)
            .filter(CompanyDocumentType.company_id == company_id)
            .count()
        )
        if existing_count == 0:
            cls.provision_company_defaults(db, company_id)
            db.commit()

        query = db.query(CompanyDocumentType).filter(CompanyDocumentType.company_id == company_id)
        if purpose == "upload":
            query = query.filter(
                CompanyDocumentType.is_active.is_(True),
                CompanyDocumentType.is_upload_selectable.is_(True),
            )
        elif purpose == "active":
            query = query.filter(CompanyDocumentType.is_active.is_(True))

        types = query.order_by(CompanyDocumentType.sort_order.asc(), CompanyDocumentType.id.asc()).all()

        counts_rows = (
            db.query(Document.document_type_id, func.count(Document.id))
            .filter(
                Document.company_id == company_id,
                Document.purged_at.is_(None),
                Document.document_type_id.isnot(None),
            )
            .group_by(Document.document_type_id)
            .all()
        )
        counts_map = {doc_type_id: cnt for doc_type_id, cnt in counts_rows}

        return [
            {
                "id": t.id,
                "company_id": t.company_id,
                "global_template_id": t.global_template_id,
                "code": t.code,
                "name": t.name,
                "description": t.description,
                "supports_invoice_subtype": t.supports_invoice_subtype,
                "extraction_template_type": t.extraction_template_type,
                "is_upload_selectable": t.is_upload_selectable,
                "is_system_fallback": t.is_system_fallback,
                "is_active": t.is_active,
                "sort_order": t.sort_order,
                "document_count": counts_map.get(t.id, 0),
                "created_at": t.created_at,
                "updated_at": t.updated_at,
            }
            for t in types
        ]

    @classmethod
    def create_company_type(
        cls,
        db: Session,
        *,
        company_id: int,
        user_id: int,
        name: str,
        description: Optional[str],
        supports_invoice_subtype: bool,
        extraction_template_type: Optional[str],
        sort_order: int,
        global_template_id: Optional[int] = None,
    ) -> CompanyDocumentType:
        cleaned_name = clean_doc_type_name(name)
        norm_name = normalize_doc_type_name(cleaned_name)

        dup = (
            db.query(CompanyDocumentType.id)
            .filter(
                CompanyDocumentType.company_id == company_id,
                CompanyDocumentType.normalized_name == norm_name,
            )
            .first()
        )
        if dup:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A document type named '{cleaned_name}' already exists for this company.",
            )

        linked_tpl = None
        if global_template_id is not None:
            linked_tpl = (
                db.query(GlobalDocumentTypeTemplate)
                .filter(GlobalDocumentTypeTemplate.id == global_template_id)
                .first()
            )
            if not linked_tpl:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Global template not found.")

        code = _generate_unique_company_code(db, company_id, cleaned_name)
        if code == LEGACY_FALLBACK_CODE:
            code = _generate_unique_company_code(db, company_id, f"{cleaned_name}_custom")

        cdt = CompanyDocumentType(
            company_id=company_id,
            global_template_id=linked_tpl.id if linked_tpl else None,
            code=code,
            name=cleaned_name,
            normalized_name=norm_name,
            description=(description.strip() if description else None),
            supports_invoice_subtype=bool(supports_invoice_subtype),
            extraction_template_type=_clean_template_type(extraction_template_type),
            is_upload_selectable=True,
            is_system_fallback=False,
            is_active=True,
            sort_order=sort_order,
            created_by=user_id,
            updated_by=user_id,
        )
        db.add(cdt)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A document type named '{cleaned_name}' already exists for this company.",
            )
        return cdt

    @classmethod
    def update_company_type(
        cls,
        db: Session,
        *,
        company_id: int,
        type_id: int,
        user_id: int,
        name: Optional[str] = None,
        description: Optional[str] = None,
        description_provided: bool = False,
        supports_invoice_subtype: Optional[bool] = None,
        extraction_template_type: Optional[str] = None,
        extraction_template_provided: bool = False,
        sort_order: Optional[int] = None,
    ) -> Tuple[CompanyDocumentType, Dict[str, Any]]:
        cdt = (
            db.query(CompanyDocumentType)
            .filter(
                CompanyDocumentType.id == type_id,
                CompanyDocumentType.company_id == company_id,
            )
            .with_for_update()
            .first()
        )
        if not cdt:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document type not found.")

        changes: Dict[str, Any] = {}
        if name is not None:
            cleaned_name = clean_doc_type_name(name)
            norm_name = normalize_doc_type_name(cleaned_name)
            if norm_name != cdt.normalized_name:
                dup = (
                    db.query(CompanyDocumentType.id)
                    .filter(
                        CompanyDocumentType.company_id == company_id,
                        CompanyDocumentType.normalized_name == norm_name,
                        CompanyDocumentType.id != cdt.id,
                    )
                    .first()
                )
                if dup:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"A document type named '{cleaned_name}' already exists for this company.",
                    )
            if cleaned_name != cdt.name:
                changes["previous_name"] = cdt.name
                changes["new_name"] = cleaned_name
            cdt.name = cleaned_name
            cdt.normalized_name = norm_name

        if description_provided:
            cdt.description = description.strip() if description else None

        if supports_invoice_subtype is not None:
            if cdt.is_system_fallback and not supports_invoice_subtype:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="System compatibility fallback type must continue supporting invoice subtypes.",
                )
            cdt.supports_invoice_subtype = bool(supports_invoice_subtype)
            changes["supports_invoice_subtype"] = cdt.supports_invoice_subtype

        if extraction_template_provided:
            cdt.extraction_template_type = _clean_template_type(extraction_template_type)
            changes["extraction_template_type"] = cdt.extraction_template_type

        if sort_order is not None:
            cdt.sort_order = sort_order

        cdt.updated_by = user_id
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Document type name conflicts with an existing record.",
            )
        return cdt, changes

    @classmethod
    def toggle_company_type(
        cls,
        db: Session,
        *,
        company_id: int,
        type_id: int,
        user_id: int,
        is_active: bool,
    ) -> CompanyDocumentType:
        cdt = (
            db.query(CompanyDocumentType)
            .filter(
                CompanyDocumentType.id == type_id,
                CompanyDocumentType.company_id == company_id,
            )
            .with_for_update()
            .first()
        )
        if not cdt:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document type not found.")

        if not is_active and cdt.is_upload_selectable:
            remaining_uploadable = (
                db.query(CompanyDocumentType.id)
                .filter(
                    CompanyDocumentType.company_id == company_id,
                    CompanyDocumentType.is_active.is_(True),
                    CompanyDocumentType.is_upload_selectable.is_(True),
                    CompanyDocumentType.id != cdt.id,
                )
                .count()
            )
            if remaining_uploadable == 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="At least one active upload-selectable document type must remain enabled.",
                )

        cdt.is_active = bool(is_active)
        cdt.updated_by = user_id
        db.flush()
        return cdt

    @classmethod
    def delete_company_type(cls, db: Session, *, company_id: int, type_id: int) -> None:
        cdt = (
            db.query(CompanyDocumentType)
            .filter(
                CompanyDocumentType.id == type_id,
                CompanyDocumentType.company_id == company_id,
            )
            .with_for_update()
            .first()
        )
        if not cdt:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document type not found.")

        if cdt.is_system_fallback:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The system compatibility legacy document type cannot be deleted. You can deactivate it instead.",
            )

        ref_count = (
            db.query(Document.id)
            .filter(
                Document.company_id == company_id,
                Document.document_type_id == cdt.id,
            )
            .count()
        )
        if ref_count > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot delete '{cdt.name}': {ref_count} document(s) reference this type. Deactivate it instead.",
            )

        db.delete(cdt)
        db.flush()
