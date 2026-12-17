"""
Upload Submissions Router (UPLOADER -> Branch Administrator Approval Workflow).

Provides:
  - POST /api/upload-submissions               (UPLOADER / upload submitter)
  - GET  /api/upload-submissions               (Branch Admin / Company Admin)
  - GET  /api/upload-submissions/{id}/preview  (Branch Admin / Company Admin)
  - POST /api/upload-submissions/{id}/approve  (Branch Admin / Company Admin)
  - POST /api/upload-submissions/{id}/reject   (Branch Admin / Company Admin)
"""

from __future__ import annotations

from typing import Optional

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth.permissions import (
    DOCUMENT_UPLOAD,
    DOCUMENT_UPLOAD_SUBMIT,
)
from app.context import AuthContext, get_auth_context
from app.database import get_db
from app.services.pending_upload_service import PendingUploadService

router = APIRouter(prefix="/api/upload-submissions", tags=["Upload Submissions"])


class RejectSubmissionPayload(BaseModel):
    reason: str


@router.get("/document-types")
def list_submission_document_types(
    auth_context: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db),
):
    """Return active, upload-selectable document types for the submitter's company."""
    if (
        DOCUMENT_UPLOAD_SUBMIT not in auth_context.permissions
        and DOCUMENT_UPLOAD not in auth_context.permissions
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Missing required permission to view upload document types.",
        )
    return PendingUploadService.list_uploadable_document_types(db, ctx=auth_context)


@router.post("", status_code=status.HTTP_201_CREATED)
def create_upload_submission(
    request: Request,
    file: UploadFile = File(...),
    notes: Optional[str] = Form(default=None),
    document_type_id: Optional[int] = Form(default=None),
    invoice_type: Optional[str] = Form(default=None),
    auth_context: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db),
):
    """Submit a document into temporary quarantine pending Branch Administrator approval."""
    if DOCUMENT_UPLOAD_SUBMIT not in auth_context.permissions:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Missing required permission 'document.upload_submit' to submit document uploads.",
        )
    raw_bytes = file.file.read()
    sub = PendingUploadService.submit_upload(
        db,
        ctx=auth_context,
        filename=file.filename or "upload",
        mime_type=file.content_type or "",
        raw_bytes=raw_bytes,
        notes=notes,
        document_type_id=document_type_id,
        invoice_type=invoice_type,
        request=request,
    )
    return {
        "id": sub.id,
        "status": sub.status,
        "original_filename": sub.original_filename,
        "file_size": sub.file_size,
        "submitted_at": sub.created_at.isoformat() if sub.created_at else None,
        "message": "Document submitted for Branch Administrator approval.",
    }


@router.get("")
def list_upload_submissions(
    status_filter: Optional[str] = Query(default="PENDING_APPROVAL", alias="status"),
    auth_context: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db),
):
    """List pending upload submissions strictly within the Branch Administrator's authorized branch(es)."""
    items = PendingUploadService.list_submissions_for_reviewer(
        db,
        ctx=auth_context,
        status_filter=status_filter,
    )
    return {"items": items, "total": len(items)}


@router.get("/{submission_id}/preview")
def preview_upload_submission(
    submission_id: int,
    auth_context: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db),
):
    """Stream the temporarily quarantined submission file for Branch Administrator review."""
    stream, mime_type, filename = PendingUploadService.open_submission_preview_stream(
        db,
        ctx=auth_context,
        submission_id=submission_id,
    )
    safe_name = filename.replace('"', "").replace("\r", "").replace("\n", "")
    return StreamingResponse(
        stream,
        media_type=mime_type or "application/octet-stream",
        headers={
            "Content-Disposition": f'inline; filename="{safe_name}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/{submission_id}/approve")
def approve_upload_submission(
    submission_id: int,
    request: Request,
    background_tasks: BackgroundTasks,
    auth_context: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db),
):
    """Approve a pending submission, promote it to permanent storage, and create the DMS Document."""
    res = PendingUploadService.approve_submission(
        db,
        ctx=auth_context,
        submission_id=submission_id,
        request=request,
    )
    if res.get("job_id") and not res.get("already_approved"):
        from app.routers.documents import run_worker_job

        background_tasks.add_task(run_worker_job, res["job_id"])
    return res


@router.post("/{submission_id}/reject")
def reject_upload_submission(
    submission_id: int,
    payload: RejectSubmissionPayload,
    request: Request,
    auth_context: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db),
):
    """Reject a pending submission with a mandatory reason and permanently delete its temporary file."""
    return PendingUploadService.reject_submission(
        db,
        ctx=auth_context,
        submission_id=submission_id,
        reason=payload.reason,
        request=request,
    )
