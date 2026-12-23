"""
Invoice repository enforcing company and branch tenant scoping.
"""

import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import Session
from fastapi import HTTPException, status

from app.config import settings
from app.context import AuthContext
from app.models import Document, Folder, Invoice, UserRole
from app.repositories.base import BaseTenantRepository


class InvoiceRepository(BaseTenantRepository[Invoice]):
    def __init__(self, db: Session, auth_context: AuthContext):
        super().__init__(Invoice, db, auth_context)

    @staticmethod
    def _effective_folder_col():
        """Standardised copies inherit their source document's folder; generated invoices use Invoice.folder_id."""
        return case(
            (and_(Invoice.kind == "copy", Invoice.document_id.isnot(None)), Document.folder_id),
            else_=Invoice.folder_id,
        )

    @staticmethod
    def resolve_effective_folder(inv: Invoice) -> Tuple[Optional[int], Optional[str]]:
        if inv.kind == "copy" and inv.document is not None:
            fid = inv.document.folder_id
            fname = inv.document.folder.name if (inv.document.folder and inv.document.folder.deleted_at is None) else None
            return fid, fname
        fid = inv.folder_id
        fname = inv.folder.name if (inv.folder and inv.folder.deleted_at is None) else None
        return fid, fname

    def _base_filtered_query(
        self,
        search: str = "",
        kind: str = "all",
        status_val: str = "all",
        invoice_type: str = "all",
    ):
        from datetime import datetime, timedelta, timezone

        query = self.scoped_query().outerjoin(Document, Invoice.document_id == Document.id)

        # 1. Kind Filtering
        if kind == "copy":
            query = query.filter(Invoice.kind == "copy")
            query = query.filter(or_(Invoice.document_id.is_(None), Document.deleted_at.is_(None)))
        elif kind == "generated":
            query = query.filter(Invoice.kind == "generated")
        else:
            query = query.filter(
                or_(
                    Invoice.kind == "generated",
                    and_(
                        Invoice.kind == "copy",
                        or_(Invoice.document_id.is_(None), Document.deleted_at.is_(None)),
                    ),
                )
            )

        # 2. Status Filtering
        if status_val and status_val != "all":
            query = query.filter(Invoice.status == status_val)

        # 2b. Invoice Type Filtering
        if invoice_type and invoice_type != "all":
            query = query.filter(Invoice.invoice_type == invoice_type)

        # 3. Staff / Uploader / Own-Scope Access Rules
        is_enforced = getattr(self.auth_context, "rbac_mode", "legacy") == "enforced"
        has_company_or_branch_scope = (
            "document.view_company" in self.auth_context.permissions
            or "document.view_branch" in self.auth_context.permissions
            or (not is_enforced and (self.auth_context.is_global_admin or self.auth_context.role == UserRole.ADMIN))
        )
        if not has_company_or_branch_scope:
            cutoff = datetime.now(timezone.utc) - timedelta(days=30)
            allowed_branches = self.auth_context.assigned_branch_ids if is_enforced else {self.auth_context.branch_id}
            copy_cond = and_(
                Invoice.kind == "copy",
                Invoice.created_at >= cutoff,
                or_(Invoice.uploaded_by == self.auth_context.user_id, Invoice.created_by == self.auth_context.user_id),
            )
            gen_cond = and_(
                Invoice.kind == "generated",
                Invoice.branch_id.in_(allowed_branches) if is_enforced else Invoice.branch_id == self.auth_context.branch_id,
                or_(Invoice.status != "draft", Invoice.created_by == self.auth_context.user_id),
            )
            query = query.filter(or_(copy_cond, gen_cond))

        # 4. Search Filter
        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.filter(
                (Invoice.invoice_number.ilike(term))
                | (Invoice.seller_name.ilike(term))
                | (Invoice.buyer_name.ilike(term))
                | (Document.original_filename.ilike(term))
            )

        return query

    def list_invoices(
        self,
        search: str = "",
        kind: str = "all",
        status: str = "all",
        invoice_type: str = "all",
        folder_id: Optional[int] = None,
        unfiled: bool = False,
    ) -> List[Invoice]:
        """
        List invoices scoped to the current user's company and branch,
        optionally filtered by folder_id or unfiled state.
        """
        query = self._base_filtered_query(
            search=search,
            kind=kind,
            status_val=status,
            invoice_type=invoice_type,
        )
        eff_folder = self._effective_folder_col()

        if unfiled:
            query = query.filter(eff_folder.is_(None))
        elif folder_id is not None:
            from app.services.folder_service import FolderService
            FolderService.assert_folder_filter_readable(self.db, self.auth_context, folder_id)
            query = query.filter(eff_folder == folder_id)

        return query.order_by(Invoice.created_at.desc()).all()

    def get_folder_summary(
        self,
        search: str = "",
        kind: str = "all",
        status_val: str = "all",
        invoice_type: str = "all",
    ) -> Dict[str, object]:
        """Return visible invoice counts keyed by effective folder_id plus unfiled_count."""
        eff_folder = self._effective_folder_col().label("eff_folder_id")
        base_q = self._base_filtered_query(
            search=search,
            kind=kind,
            status_val=status_val,
            invoice_type=invoice_type,
        )
        rows = (
            base_q.with_entities(eff_folder, func.count(Invoice.id))
            .group_by(eff_folder)
            .all()
        )
        counts_by_folder: Dict[int, int] = {}
        unfiled_count = 0
        for fid, cnt in rows:
            if fid is None:
                unfiled_count += int(cnt)
            else:
                counts_by_folder[int(fid)] = int(cnt)
        return {
            "counts_by_folder": counts_by_folder,
            "unfiled_count": unfiled_count,
        }

    def move_invoices(
        self,
        invoice_ids: List[int],
        target_folder_id: Optional[int],
    ) -> List[Invoice]:
        """Move invoices into target_folder_id (or None for Unfiled)."""
        from app.auth.permissions import DOCUMENT_MOVE_FOLDER
        from app.services.folder_service import FolderService

        is_enforced = getattr(self.auth_context, "rbac_mode", "legacy") == "enforced"
        if not (
            DOCUMENT_MOVE_FOLDER in self.auth_context.permissions
            or (not is_enforced and (self.auth_context.is_global_admin or self.auth_context.role == UserRole.ADMIN))
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Permission denied: You do not have permission to move invoices.",
            )

        unique_ids: List[int] = []
        seen = set()
        for iid in invoice_ids:
            if iid not in seen:
                seen.add(iid)
                unique_ids.append(iid)
        if not unique_ids:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="At least one invoice ID is required.")

        target_folder: Optional[Folder] = None
        if target_folder_id is not None:
            raw_target = (
                self.db.query(Folder)
                .filter(
                    Folder.id == target_folder_id,
                    Folder.company_id == self.auth_context.company_id,
                    Folder.deleted_at.is_(None),
                )
                .with_for_update()
                .first()
            )
            target_folder = FolderService._assert_writable(self.auth_context, raw_target)
            if target_folder.branch_id is not None:
                FolderService._assert_branch_active(
                    self.db, self.auth_context.company_id, target_folder.branch_id, "move invoices"
                )

        invoices = [self.get_invoice(iid) for iid in unique_ids]
        copy_doc_ids: List[int] = []

        for inv in invoices:
            if inv.kind == "copy" and inv.document_id is not None:
                copy_doc_ids.append(inv.document_id)
                continue

            FolderService._assert_branch_active(
                self.db, self.auth_context.company_id, inv.branch_id, "move invoices"
            )
            has_company_scope = (
                "document.view_company" in self.auth_context.permissions
                or (not is_enforced and self.auth_context.is_global_admin)
            )
            if not has_company_scope:
                if inv.branch_id not in self.auth_context.assigned_branch_ids and inv.branch_id != self.auth_context.branch_id:
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied to invoice branch.")
                if inv.folder_id is not None:
                    src_fld = self.db.query(Folder).filter(
                        Folder.id == inv.folder_id,
                        Folder.company_id == self.auth_context.company_id,
                        Folder.deleted_at.is_(None),
                    ).first()
                    if src_fld is not None:
                        FolderService._assert_writable(self.auth_context, src_fld)

            if target_folder is not None and target_folder.branch_id is not None and target_folder.branch_id != inv.branch_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invoice belongs to a different branch than the destination folder.",
                )
            inv.folder_id = target_folder_id

        if copy_doc_ids:
            FolderService.move_documents(
                self.db,
                self.auth_context,
                document_ids=copy_doc_ids,
                target_folder_id=target_folder_id,
            )

        self.db.commit()
        for inv in invoices:
            self.db.refresh(inv)
        return invoices

    def get_invoice(self, invoice_id: int) -> Invoice:
        """Fetch an invoice enforcing company and branch scoping and derived source doc inheritance."""
        from app.auth.document_access_policy import DocumentAccessPolicy
        from app.auth.permissions import INVOICE_VIEW

        inv = self.get_by_id_or_404(invoice_id)
        return DocumentAccessPolicy.verify_invoice_access(self.auth_context, INVOICE_VIEW, inv)

    def sync_stored_invoices(self) -> None:
        """
        Scans storage for any generated_invoice_<doc_id>.pdf files
        and registers them with the correct company_id and branch_id
        matching the parent document.
        """
        storage_dir = Path(settings.STORAGE_PATH)
        if not storage_dir.exists():
            return

        for pdf_file in storage_dir.glob("generated_invoice_*.pdf"):
            try:
                stem = pdf_file.stem
                parts = stem.split("_")
                if len(parts) >= 3 and parts[-1].isdigit():
                    doc_id = int(parts[-1])
                else:
                    continue

                existing = self.db.query(Invoice).filter(Invoice.document_id == doc_id).first()
                if existing:
                    continue

                doc = self.db.query(Document).filter(Document.id == doc_id).first()
                if not doc:
                    continue

                inv_data = {}
                if doc.structured_data:
                    try:
                        inv_data = json.loads(doc.structured_data)
                    except Exception:
                        pass

                seller = inv_data.get("seller") or {}
                buyer = inv_data.get("buyer") or {}
                inv = inv_data.get("invoice") or {}
                tots = inv_data.get("totals") or {}

                inv_no = inv.get("number") or inv_data.get("bill_no") or f"INV-{doc.id:04d}"
                inv_date = inv.get("date") or inv_data.get("date") or doc.created_at.strftime("%d-%b-%Y")
                seller_name = seller.get("name") or inv_data.get("branch") or "Seller"
                seller_gst = seller.get("gstin") or inv_data.get("gst_reg_no") or ""
                buyer_name = buyer.get("name") or inv_data.get("customer_name") or "Buyer"
                buyer_gst = buyer.get("gstin") or ""

                grand_total = tots.get("grand_total")
                if grand_total is None:
                    grand_total = inv_data.get("total_amount")
                grand_total_str = str(grand_total) if grand_total is not None else ""

                file_size = pdf_file.stat().st_size if pdf_file.exists() else 0

                new_invoice = Invoice(
                    document_id=doc.id,
                    company_id=doc.company_id,
                    branch_id=doc.branch_id,
                    uploaded_by=doc.uploaded_by,
                    invoice_number=inv_no,
                    invoice_date=inv_date,
                    seller_name=seller_name,
                    seller_gstin=seller_gst,
                    buyer_name=buyer_name,
                    buyer_gstin=buyer_gst,
                    grand_total=grand_total_str,
                    currency="INR",
                    pdf_filename=pdf_file.name,
                    file_size=file_size,
                    created_at=doc.created_at,
                    invoice_type=getattr(doc, "invoice_type", "Tax Invoice") or "Tax Invoice",
                )
                self.db.add(new_invoice)
                self.db.commit()
            except Exception as exc:
                self.db.rollback()
                import logging
                logging.getLogger("dms.repositories.invoices").error(
                    "Failed to backfill invoice for document_id=%s company_id=%s: %s",
                    doc_id, self.company_id, type(exc).__name__,
                )
                raise
