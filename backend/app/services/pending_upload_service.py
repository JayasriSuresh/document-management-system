"""
Pending Upload Submission Service (UPLOADER -> Branch Administrator Approval).

Stores UPLOADER submissions in a dedicated quarantine/temporary key prefix inside
the configured storage backend without creating a permanent Document or StorageObject
until a Branch Administrator explicitly approves the submission.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, BinaryIO, Dict, List, Optional, Tuple

from fastapi import HTTPException, Request, status
from sqlalchemy.orm import Session

from app.audit import audit, events
from app.audit.events import ObjectType
from app.auth.permissions import DOCUMENT_APPROVE_SUBMISSION, DOCUMENT_VIEW_COMPANY
from app.config import settings
from app.context import AuthContext
from app.models import (
    Branch,
    CompanyDocumentType,
    Document,
    OcrStatus,
    PendingUploadSubmission,
    ProcessingJob,
    User,
    UserRole,
)
from app.services.platform_storage_service import PlatformStorageService
from app.services.storage_manager import StorageManager, build_owner_key
from app.storage.local import LocalStorageAdapter, StorageNotFoundError

logger = logging.getLogger("dms.pending_uploads")

ALLOWED_UPLOAD_MIMES = {"application/pdf", "image/jpeg", "image/png"}
_EXT_BY_MIME = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
}


def _safe_ext(filename: str, mime_type: str) -> str:
    ext = os.path.splitext((filename or "").strip())[1].lower()
    if ext in (".pdf", ".jpg", ".jpeg", ".png"):
        return ext
    return _EXT_BY_MIME.get(mime_type, ".bin")


def _validate_file_payload(filename: str, mime_type: str, raw_bytes: bytes) -> str:
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(raw_bytes) > settings.MAX_UPLOAD_FILE_SIZE_BYTES:
        max_mb = settings.MAX_UPLOAD_FILE_SIZE_BYTES // (1024 * 1024)
        raise HTTPException(status_code=413, detail=f"File exceeds maximum allowed size of {max_mb} MB.")

    clean_mime = (mime_type or "").split(";")[0].strip().lower()
    if clean_mime == "image/jpg":
        clean_mime = "image/jpeg"
    if clean_mime not in ALLOWED_UPLOAD_MIMES:
        raise HTTPException(
            status_code=400,
            detail="Unsupported file type. Allowed formats: PDF, JPEG, PNG.",
        )

    # Magic-byte sanity checks
    if clean_mime == "application/pdf":
        if not raw_bytes.lstrip().startswith(b"%PDF-"):
            raise HTTPException(status_code=400, detail="Invalid PDF file header.")
    elif clean_mime == "image/png":
        if not raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            raise HTTPException(status_code=400, detail="Invalid PNG file header.")
    elif clean_mime == "image/jpeg":
        if not raw_bytes.startswith(b"\xff\xd8\xff"):
            raise HTTPException(status_code=400, detail="Invalid JPEG file header.")

    return clean_mime


def _resolve_temp_adapter(db: Session, backend_name: str, temp_key: str):
    if backend_name == "s3":
        adp = PlatformStorageService.get_s3_adapter_if_configured(db)
        if adp is None:
            raise HTTPException(
                status_code=503,
                detail="Cloud storage (S3) is required to access this temporary submission, but S3 is not configured.",
            )
        return adp
    adp, _ = StorageManager.resolve_readable_adapter(temp_key, db=db)
    return adp


def _safe_delete_temp_file(db: Session, backend_name: str, temp_key: str) -> bool:
    """
    Safely delete a temporary quarantine file.
    Returns True if deleted or already absent; False if deletion failed (for durable retry).
    """
    try:
        adp = _resolve_temp_adapter(db, backend_name, temp_key)
        if not adp.exists(temp_key):
            return True
        adp.delete(temp_key)
        return not adp.exists(temp_key)
    except Exception as exc:
        logger.warning("Failed to delete temp quarantine file %s (%s): %s", temp_key, backend_name, exc)
        return False


class PendingUploadService:
    """Manages quarantine upload submissions and Branch Administrator approval."""

    @classmethod
    def list_uploadable_document_types(cls, db: Session, *, ctx: AuthContext) -> List[Dict[str, Any]]:
        rows = (
            db.query(CompanyDocumentType)
            .filter(
                CompanyDocumentType.company_id == ctx.company_id,
                CompanyDocumentType.is_active.is_(True),
                CompanyDocumentType.is_upload_selectable.is_(True),
            )
            .order_by(CompanyDocumentType.sort_order.asc(), CompanyDocumentType.name.asc())
            .all()
        )
        return [
            {
                "id": r.id,
                "code": r.code,
                "name": r.name,
                "supports_invoice_subtype": bool(r.supports_invoice_subtype),
                "extraction_template_type": r.extraction_template_type,
            }
            for r in rows
        ]

    @classmethod
    def submit_upload(
        cls,
        db: Session,
        *,
        ctx: AuthContext,
        filename: str,
        mime_type: str,
        raw_bytes: bytes,
        notes: Optional[str] = None,
        document_type_id: Optional[int] = None,
        invoice_type: Optional[str] = None,
        request: Optional[Request] = None,
    ) -> PendingUploadSubmission:
        if not ctx.branch_id:
            raise HTTPException(status_code=400, detail="User must be assigned to a branch to submit uploads.")

        branch = (
            db.query(Branch)
            .filter(
                Branch.id == ctx.branch_id,
                Branch.company_id == ctx.company_id,
            )
            .first()
        )
        if not branch or (getattr(branch, "status", "active") or "").lower() != "active":
            raise HTTPException(status_code=403, detail="Assigned branch is inactive or not found.")

        clean_mime = _validate_file_payload(filename, mime_type, raw_bytes)
        clean_doc_type_id: Optional[int] = None
        clean_inv_type: Optional[str] = None
        if document_type_id is not None:
            cdt = (
                db.query(CompanyDocumentType)
                .filter(
                    CompanyDocumentType.id == document_type_id,
                    CompanyDocumentType.company_id == ctx.company_id,
                    CompanyDocumentType.is_active.is_(True),
                    CompanyDocumentType.is_upload_selectable.is_(True),
                )
                .first()
            )
            if not cdt:
                raise HTTPException(status_code=400, detail="Invalid or inactive document type selected.")
            clean_doc_type_id = cdt.id
            if cdt.supports_invoice_subtype and invoice_type and invoice_type.strip():
                clean_inv_type = invoice_type.strip()[:64]
        safe_name = os.path.basename((filename or "upload").strip()) or "upload"
        safe_name = re.sub(r"[\x00-\x1f/\\]", "_", safe_name)[:255]
        ext = _safe_ext(safe_name, clean_mime)
        file_hash = hashlib.sha256(raw_bytes).hexdigest()

        write_adp = StorageManager.get_active_write_adapter(db)
        backend_name = StorageManager._adapter_backend_name(write_adp)
        temp_key = f"{ctx.company_id}/{ctx.branch_id}/quarantine/{uuid.uuid4().hex}{ext}"

        try:
            write_adp.save(temp_key, raw_bytes)
        except Exception as exc:
            audit.record_event(
                db=db,
                action=events.UPLOAD_SUBMISSION_FAILED,
                request=request,
                auth_context=ctx,
                object_type=ObjectType.UPLOAD_SUBMISSION,
                object_id="failed",
                metadata={
                    "company_id": ctx.company_id,
                    "branch_id": ctx.branch_id,
                    "uploader_id": ctx.user_id,
                    "filename": safe_name,
                    "error_class": type(exc).__name__,
                },
            )
            db.commit()
            raise HTTPException(status_code=503, detail="Failed to store upload in temporary quarantine.") from exc

        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(hours=max(1, int(settings.TEMP_UPLOAD_EXPIRY_HOURS or 168)))
        clean_notes = (notes or "").strip()[:1000] or None

        sub = PendingUploadSubmission(
            company_id=ctx.company_id,
            branch_id=ctx.branch_id,
            uploaded_by=ctx.user_id,
            original_filename=safe_name,
            mime_type=clean_mime,
            file_size=len(raw_bytes),
            file_hash=file_hash,
            temp_storage_backend=backend_name,
            temp_storage_key=temp_key,
            status="PENDING_APPROVAL",
            notes=clean_notes,
            document_type_id=clean_doc_type_id,
            invoice_type=clean_inv_type,
            expires_at=expires_at,
            created_at=now,
            updated_at=now,
        )
        try:
            db.add(sub)
            db.flush()
            audit.record_event(
                db=db,
                action=events.UPLOAD_SUBMISSION_CREATED,
                request=request,
                auth_context=ctx,
                object_type=ObjectType.UPLOAD_SUBMISSION,
                object_id=sub.id,
                metadata={
                    "submission_id": sub.id,
                    "company_id": sub.company_id,
                    "branch_id": sub.branch_id,
                    "uploader_id": sub.uploaded_by,
                    "filename": sub.original_filename,
                    "file_size": sub.file_size,
                    "temp_backend": sub.temp_storage_backend,
                    "expires_at": sub.expires_at.isoformat(),
                },
            )
            db.commit()
            db.refresh(sub)
            return sub
        except Exception:
            db.rollback()
            _safe_delete_temp_file(db, backend_name, temp_key)
            raise

    @classmethod
    def _assert_reviewer_scope(cls, ctx: AuthContext, sub: PendingUploadSubmission) -> None:
        if sub.company_id != ctx.company_id:
            raise HTTPException(status_code=404, detail="Pending upload submission not found.")
        is_enforced = getattr(ctx, "rbac_mode", "legacy") == "enforced"
        is_company_scope = DOCUMENT_VIEW_COMPANY in ctx.permissions or (not is_enforced and ctx.is_global_admin)
        if is_company_scope:
            return
        has_perm = DOCUMENT_APPROVE_SUBMISSION in ctx.permissions or (
            not is_enforced and ctx.role == UserRole.ADMIN
        )
        if not has_perm:
            raise HTTPException(status_code=403, detail="Not authorized to review upload submissions.")
        if sub.branch_id not in ctx.assigned_branch_ids:
            raise HTTPException(status_code=404, detail="Pending upload submission not found.")

    @classmethod
    def list_submissions_for_reviewer(
        cls,
        db: Session,
        *,
        ctx: AuthContext,
        status_filter: Optional[str] = "PENDING_APPROVAL",
    ) -> List[Dict[str, Any]]:
        is_enforced = getattr(ctx, "rbac_mode", "legacy") == "enforced"
        is_company_scope = DOCUMENT_VIEW_COMPANY in ctx.permissions or (not is_enforced and ctx.is_global_admin)
        has_perm = is_company_scope or DOCUMENT_APPROVE_SUBMISSION in ctx.permissions or (
            not is_enforced and ctx.role == UserRole.ADMIN
        )
        if not has_perm:
            raise HTTPException(status_code=403, detail="Not authorized to view pending upload submissions.")

        q = (
            db.query(PendingUploadSubmission, User, Branch, CompanyDocumentType)
            .join(User, User.id == PendingUploadSubmission.uploaded_by)
            .join(Branch, Branch.id == PendingUploadSubmission.branch_id)
            .outerjoin(CompanyDocumentType, CompanyDocumentType.id == PendingUploadSubmission.document_type_id)
            .filter(PendingUploadSubmission.company_id == ctx.company_id)
        )
        if not is_company_scope:
            q = q.filter(PendingUploadSubmission.branch_id.in_(ctx.assigned_branch_ids))

        if status_filter and status_filter.upper() != "ALL":
            q = q.filter(PendingUploadSubmission.status == status_filter.upper())

        rows = q.order_by(PendingUploadSubmission.created_at.desc(), PendingUploadSubmission.id.desc()).limit(200).all()
        results: List[Dict[str, Any]] = []
        for sub, uploader, branch, doc_type in rows:
            results.append({
                "id": sub.id,
                "company_id": sub.company_id,
                "branch_id": sub.branch_id,
                "branch_name": branch.name,
                "branch_code": branch.code,
                "uploaded_by": sub.uploaded_by,
                "uploader_name": uploader.name,
                "uploader_email": uploader.email,
                "original_filename": sub.original_filename,
                "mime_type": sub.mime_type,
                "file_size": sub.file_size,
                "status": sub.status,
                "notes": sub.notes,
                "document_type_id": sub.document_type_id,
                "document_type_name": doc_type.name if doc_type else None,
                "invoice_type": sub.invoice_type,
                "rejection_reason": sub.rejection_reason,
                "approved_document_id": sub.approved_document_id,
                "reviewed_by": sub.reviewed_by,
                "reviewed_at": sub.reviewed_at.isoformat() if sub.reviewed_at else None,
                "expires_at": sub.expires_at.isoformat() if sub.expires_at else None,
                "created_at": sub.created_at.isoformat() if sub.created_at else None,
            })
        return results

    @classmethod
    def open_submission_preview_stream(
        cls,
        db: Session,
        *,
        ctx: AuthContext,
        submission_id: int,
    ) -> Tuple[BinaryIO, str, str]:
        sub = db.query(PendingUploadSubmission).filter(PendingUploadSubmission.id == submission_id).first()
        if not sub:
            raise HTTPException(status_code=404, detail="Pending upload submission not found.")
        cls._assert_reviewer_scope(ctx, sub)

        if sub.status in ("REJECTED", "EXPIRED"):
            raise HTTPException(status_code=404, detail="Temporary submission file is no longer available.")

        adp = _resolve_temp_adapter(db, sub.temp_storage_backend, sub.temp_storage_key)
        try:
            stream = adp.open_stream(sub.temp_storage_key)
        except StorageNotFoundError:
            raise HTTPException(status_code=404, detail="Temporary submission file not found in storage.")
        return stream, sub.mime_type, sub.original_filename

    @classmethod
    def approve_submission(
        cls,
        db: Session,
        *,
        ctx: AuthContext,
        submission_id: int,
        request: Optional[Request] = None,
    ) -> Dict[str, Any]:
        sub = (
            db.query(PendingUploadSubmission)
            .filter(PendingUploadSubmission.id == submission_id)
            .with_for_update()
            .first()
        )
        if not sub:
            raise HTTPException(status_code=404, detail="Pending upload submission not found.")
        cls._assert_reviewer_scope(ctx, sub)

        # Idempotent return if already approved
        if sub.status == "APPROVED" and sub.approved_document_id is not None:
            return {
                "id": sub.id,
                "status": "APPROVED",
                "document_id": sub.approved_document_id,
                "already_approved": True,
            }
        if sub.status != "PENDING_APPROVAL":
            raise HTTPException(status_code=409, detail=f"Cannot approve submission in status '{sub.status}'.")

        temp_adp = _resolve_temp_adapter(db, sub.temp_storage_backend, sub.temp_storage_key)
        try:
            raw_bytes = temp_adp.read(sub.temp_storage_key)
        except StorageNotFoundError:
            sub.status = "FAILED"
            sub.error_message = "Temporary upload file is missing from quarantine storage."
            sub.updated_at = datetime.now(timezone.utc)
            db.commit()
            raise HTTPException(status_code=404, detail="Temporary upload file is missing and cannot be approved.")

        write_adp = StorageManager.get_active_write_adapter(db)
        owner_key = build_owner_key("company", sub.company_id)
        perm_key = LocalStorageAdapter.build_original_key(
            sub.company_id,
            sub.branch_id,
            uuid.uuid4().hex,
        )

        # Resolve submission's Document Type (or company fallback) and active TemplateVersion
        selected_cdt = None
        if sub.document_type_id:
            selected_cdt = (
                db.query(CompanyDocumentType)
                .filter(
                    CompanyDocumentType.id == sub.document_type_id,
                    CompanyDocumentType.company_id == sub.company_id,
                )
                .first()
            )
        if not selected_cdt:
            selected_cdt = (
                db.query(CompanyDocumentType)
                .filter(
                    CompanyDocumentType.company_id == sub.company_id,
                    CompanyDocumentType.is_system_fallback.is_(True),
                )
                .first()
            )
        doc_type_id = selected_cdt.id if selected_cdt else None
        resolved_tpl_version_id: Optional[int] = None
        if selected_cdt and selected_cdt.extraction_template_type:
            from app.services.template_service import TemplateResolver
            try:
                resolved_v = TemplateResolver.resolve_template(
                    db,
                    company_id=sub.company_id,
                    branch_id=sub.branch_id,
                    document_type=selected_cdt.extraction_template_type,
                )
                resolved_tpl_version_id = resolved_v.id
            except HTTPException:
                raise
            except Exception as te:
                logger.error(
                    "Required template resolution failed on pending upload approval sub_id=%s template_type=%s: %s",
                    sub.id, selected_cdt.extraction_template_type, type(te).__name__,
                )
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Required extraction template '{selected_cdt.extraction_template_type}' could not be resolved.",
                )

        try:
            doc = Document(
                company_id=sub.company_id,
                branch_id=sub.branch_id,
                uploaded_by=sub.uploaded_by,
                original_filename=sub.original_filename,
                storage_key=perm_key,
                mime_type=sub.mime_type,
                file_size=len(raw_bytes),
                sha256=sub.file_hash,
                ocr_status=OcrStatus.UPLOADED,
                document_type_id=doc_type_id,
                invoice_type=sub.invoice_type,
                template_version_id=resolved_tpl_version_id,
                uploaded_at=datetime.now(timezone.utc),
            )
            db.add(doc)
            db.flush()

            obj, _ref = StorageManager.store_and_register_object(
                db,
                data=raw_bytes,
                storage_key=perm_key,
                category="uploaded_document",
                ownership_scope="company",
                company_id=sub.company_id,
                branch_id=sub.branch_id,
                entity_type="document",
                entity_id=str(doc.id),
                original_filename=sub.original_filename,
                mime_type=sub.mime_type,
                counts_toward_quota=True,
                actor_type="user",
                actor_id=ctx.user_id,
                adapter=write_adp,
            )
            doc.storage_key = obj.storage_key

            job = ProcessingJob(
                company_id=sub.company_id,
                branch_id=sub.branch_id,
                document_id=doc.id,
                status="pending",
            )
            db.add(job)
            db.flush()

            now = datetime.now(timezone.utc)
            sub.status = "APPROVED"
            sub.approved_document_id = doc.id
            sub.reviewed_by = ctx.user_id
            sub.reviewed_at = now
            sub.updated_at = now

            audit.record_event(
                db=db,
                action=events.UPLOAD_SUBMISSION_APPROVED,
                request=request,
                auth_context=ctx,
                object_type=ObjectType.UPLOAD_SUBMISSION,
                object_id=sub.id,
                metadata={
                    "submission_id": sub.id,
                    "company_id": sub.company_id,
                    "branch_id": sub.branch_id,
                    "uploader_id": sub.uploaded_by,
                    "approver_id": ctx.user_id,
                    "document_id": doc.id,
                },
            )
            audit.record_event(
                db=db,
                action=events.DOCUMENT_CREATED_FROM_SUBMISSION,
                request=request,
                auth_context=ctx,
                object_type=ObjectType.DOCUMENT,
                object_id=doc.id,
                metadata={
                    "document_id": doc.id,
                    "submission_id": sub.id,
                    "company_id": doc.company_id,
                    "branch_id": doc.branch_id,
                    "uploader_id": doc.uploaded_by,
                    "approver_id": ctx.user_id,
                },
            )
            db.commit()
        except Exception:
            db.rollback()
            raise

        # Delete temporary quarantine file after permanent commit (mark pending_retry on failure)
        deleted_temp = _safe_delete_temp_file(db, sub.temp_storage_backend, sub.temp_storage_key)
        try:
            sub.temp_cleanup_status = "deleted" if deleted_temp else "pending_retry"
            if not deleted_temp:
                sub.error_message = "Temporary quarantine file deletion failed; scheduled for retry."
            else:
                sub.error_message = None
                audit.record_event(
                    db=db,
                    action=events.UPLOAD_TEMP_FILE_DELETED,
                    request=request,
                    auth_context=ctx,
                    object_type=ObjectType.UPLOAD_SUBMISSION,
                    object_id=sub.id,
                    metadata={
                        "submission_id": sub.id,
                        "company_id": sub.company_id,
                        "branch_id": sub.branch_id,
                        "reason": "promoted_on_approval",
                    },
                )
            db.commit()
        except Exception:
            db.rollback()

        return {
            "id": sub.id,
            "status": "APPROVED",
            "document_id": doc.id,
            "job_id": job.id,
            "already_approved": False,
        }

    @classmethod
    def reject_submission(
        cls,
        db: Session,
        *,
        ctx: AuthContext,
        submission_id: int,
        reason: str,
        request: Optional[Request] = None,
    ) -> Dict[str, Any]:
        clean_reason = (reason or "").strip()
        if len(clean_reason) < 3:
            raise HTTPException(status_code=400, detail="A rejection reason (at least 3 characters) is required.")

        sub = (
            db.query(PendingUploadSubmission)
            .filter(PendingUploadSubmission.id == submission_id)
            .with_for_update()
            .first()
        )
        if not sub:
            raise HTTPException(status_code=404, detail="Pending upload submission not found.")
        cls._assert_reviewer_scope(ctx, sub)

        if sub.status != "PENDING_APPROVAL":
            raise HTTPException(status_code=409, detail=f"Cannot reject submission in status '{sub.status}'.")

        now = datetime.now(timezone.utc)
        sub.status = "REJECTED"
        sub.rejection_reason = clean_reason[:1000]
        sub.reviewed_by = ctx.user_id
        sub.reviewed_at = now
        sub.updated_at = now

        deleted_temp = _safe_delete_temp_file(db, sub.temp_storage_backend, sub.temp_storage_key)
        sub.temp_cleanup_status = "deleted" if deleted_temp else "pending_retry"
        if not deleted_temp:
            sub.error_message = "Temporary quarantine file deletion failed; scheduled for retry."

        audit.record_event(
            db=db,
            action=events.UPLOAD_SUBMISSION_REJECTED,
            request=request,
            auth_context=ctx,
            object_type=ObjectType.UPLOAD_SUBMISSION,
            object_id=sub.id,
            metadata={
                "submission_id": sub.id,
                "company_id": sub.company_id,
                "branch_id": sub.branch_id,
                "uploader_id": sub.uploaded_by,
                "approver_id": ctx.user_id,
                "reason": sub.rejection_reason,
            },
        )
        if deleted_temp:
            audit.record_event(
                db=db,
                action=events.UPLOAD_TEMP_FILE_DELETED,
                request=request,
                auth_context=ctx,
                object_type=ObjectType.UPLOAD_SUBMISSION,
                object_id=sub.id,
                metadata={
                    "submission_id": sub.id,
                    "company_id": sub.company_id,
                    "branch_id": sub.branch_id,
                    "reason": "rejected",
                },
            )
        db.commit()
        return {
            "id": sub.id,
            "status": "REJECTED",
            "rejection_reason": sub.rejection_reason,
        }

    @classmethod
    def cleanup_expired_submissions(cls, db: Session, *, limit: int = 100) -> int:
        """
        Delete temporary files and mark expired pending submissions without touching approved docs.
        Uses FOR UPDATE SKIP LOCKED so concurrent approve/reject operations are never raced.
        """
        now = datetime.now(timezone.utc)
        expired_rows = (
            db.query(PendingUploadSubmission)
            .filter(
                PendingUploadSubmission.status == "PENDING_APPROVAL",
                PendingUploadSubmission.expires_at <= now,
            )
            .order_by(PendingUploadSubmission.expires_at.asc())
            .with_for_update(skip_locked=True)
            .limit(limit)
            .all()
        )
        cleaned = 0
        for sub in expired_rows:
            if sub.status != "PENDING_APPROVAL" or sub.expires_at > now:
                continue
            deleted_temp = _safe_delete_temp_file(db, sub.temp_storage_backend, sub.temp_storage_key)
            sub.status = "EXPIRED"
            sub.temp_cleanup_status = "deleted" if deleted_temp else "pending_retry"
            if not deleted_temp:
                sub.error_message = "Temporary quarantine file deletion failed; scheduled for retry."
            sub.updated_at = now
            if deleted_temp:
                audit.record_event(
                    db=db,
                    action=events.UPLOAD_TEMP_FILE_DELETED,
                    request=None,
                    company_id=sub.company_id,
                    object_type=ObjectType.UPLOAD_SUBMISSION,
                    object_id=sub.id,
                    metadata={
                        "submission_id": sub.id,
                        "company_id": sub.company_id,
                        "branch_id": sub.branch_id,
                        "reason": "expired",
                    },
                )
            cleaned += 1
        if cleaned:
            db.commit()
        return cleaned

    @classmethod
    def retry_pending_temp_cleanups(cls, db: Session, *, limit: int = 100) -> int:
        """
        Retry deleting temporary quarantine files whose prior cleanup failed.
        Only deletes `temp_storage_key` on terminal submissions (`APPROVED`, `REJECTED`, `EXPIRED`);
        never touches permanent promoted documents or StorageObjects.
        """
        rows = (
            db.query(PendingUploadSubmission)
            .filter(
                PendingUploadSubmission.status.in_(("APPROVED", "REJECTED", "EXPIRED")),
                PendingUploadSubmission.temp_cleanup_status == "pending_retry",
            )
            .order_by(PendingUploadSubmission.updated_at.asc())
            .with_for_update(skip_locked=True)
            .limit(limit)
            .all()
        )
        retried = 0
        now = datetime.now(timezone.utc)
        for sub in rows:
            if _safe_delete_temp_file(db, sub.temp_storage_backend, sub.temp_storage_key):
                sub.temp_cleanup_status = "deleted"
                sub.error_message = None
                sub.updated_at = now
                audit.record_event(
                    db=db,
                    action=events.UPLOAD_TEMP_FILE_DELETED,
                    request=None,
                    company_id=sub.company_id,
                    object_type=ObjectType.UPLOAD_SUBMISSION,
                    object_id=sub.id,
                    metadata={
                        "submission_id": sub.id,
                        "company_id": sub.company_id,
                        "branch_id": sub.branch_id,
                        "reason": "retry_cleanup",
                    },
                )
                retried += 1
        if retried:
            db.commit()
        return retried
