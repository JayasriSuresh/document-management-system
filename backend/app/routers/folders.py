"""
API Router for Track 2 Phase 2A: Hierarchical Folder Foundation.

Implements ONLY folder browsing, breadcrumbs, permission-scoped counts,
Unfiled summary, folder CRUD, hierarchy moves, and empty-folder soft deletion.
Document move/copy/upload integration belongs to Phase 2B.
"""

from typing import List, Optional, Union

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.orm import Session

from app.audit import (
    FOLDER_COPY,
    FOLDER_CREATE,
    FOLDER_DELETE,
    FOLDER_MOVE,
    FOLDER_UPDATE,
    ObjectType,
    audit,
)
from app.auth.dependencies import require_permission, requires
from app.auth.permissions import FOLDER_MANAGE, FOLDER_VIEW
from app.context import AuthContext, MasterAdminContext
from app.database import get_db
from app.schemas import (
    FolderCopyRequest,
    FolderCopyResponse,
    FolderCreate,
    FolderDetailOut,
    FolderMoveRequest,
    FolderOut,
    FolderUpdate,
    UnfiledSummaryOut,
)
from app.services.folder_service import FolderService

router = APIRouter(prefix="/api/folders", tags=["Folders"])


@router.get("", response_model=List[FolderOut])
@requires(FOLDER_VIEW)
def list_folders(
    parent_folder_id: Optional[int] = Query(default=None),
    root_only: bool = Query(default=False),
    branch_id: Optional[int] = Query(default=None),
    scope: str = Query(default="all", description="all | company | branch"),
    include_counts: bool = Query(default=True),
    db: Session = Depends(get_db),
    ctx: Union[AuthContext, MasterAdminContext] = Depends(require_permission(FOLDER_VIEW)),
):
    """List permitted folders with DocumentAccessPolicy-filtered document counts."""
    auth_ctx = FolderService.require_tenant_ctx(ctx)
    return FolderService.list_folders(
        db,
        auth_ctx,
        parent_folder_id=parent_folder_id,
        root_only=root_only,
        branch_id=branch_id,
        scope=scope,
        include_counts=include_counts,
    )


@router.get("/unfiled-summary", response_model=UnfiledSummaryOut)
@requires(FOLDER_VIEW)
def get_unfiled_documents_summary(
    branch_id: Optional[int] = Query(default=None),
    db: Session = Depends(get_db),
    ctx: Union[AuthContext, MasterAdminContext] = Depends(require_permission(FOLDER_VIEW)),
):
    """Count visible Unfiled documents (`folder_id IS NULL`) using DocumentAccessPolicy."""
    auth_ctx = FolderService.require_tenant_ctx(ctx)
    return FolderService.get_unfiled_summary(db, auth_ctx, branch_id=branch_id)


@router.get("/{folder_id}", response_model=FolderDetailOut)
@requires(FOLDER_VIEW)
def get_folder_detail(
    folder_id: int,
    db: Session = Depends(get_db),
    ctx: Union[AuthContext, MasterAdminContext] = Depends(require_permission(FOLDER_VIEW)),
):
    """Get folder metadata, ordered breadcrumbs, immediate children, and policy-filtered count."""
    auth_ctx = FolderService.require_tenant_ctx(ctx)
    return FolderService.get_folder_detail(db, auth_ctx, folder_id)


@router.post("", response_model=FolderOut, status_code=status.HTTP_201_CREATED)
@requires(FOLDER_MANAGE)
def create_folder(
    request: Request,
    payload: FolderCreate,
    db: Session = Depends(get_db),
    ctx: Union[AuthContext, MasterAdminContext] = Depends(require_permission(FOLDER_MANAGE)),
):
    """Create a company-wide or branch-specific folder within writable scope."""
    auth_ctx = FolderService.require_tenant_ctx(ctx)
    folder = FolderService.create_folder(
        db,
        auth_ctx,
        name=payload.name,
        description=payload.description,
        parent_folder_id=payload.parent_folder_id,
        branch_id=payload.branch_id,
        branch_id_provided=("branch_id" in payload.model_fields_set),
    )
    audit.record_event(
        db=db,
        action=FOLDER_CREATE,
        request=request,
        auth_context=auth_ctx,
        object_type=ObjectType.FOLDER,
        object_id=folder.id,
        metadata={
            "folder_id": folder.id,
            "folder_name": folder.name,
            "parent_folder_id": folder.parent_folder_id,
            "branch_id": folder.branch_id,
            "folder_scope": "company_wide" if folder.branch_id is None else "branch",
            "folder_depth": folder.depth,
        },
    )
    db.commit()
    return FolderService._serialize_folders(db, auth_ctx, [folder], include_counts=True)[0]


@router.patch("/{folder_id}", response_model=FolderOut)
@requires(FOLDER_MANAGE)
def update_folder(
    request: Request,
    folder_id: int,
    payload: FolderUpdate,
    db: Session = Depends(get_db),
    ctx: Union[AuthContext, MasterAdminContext] = Depends(require_permission(FOLDER_MANAGE)),
):
    """Rename or update description on a permitted folder."""
    auth_ctx = FolderService.require_tenant_ctx(ctx)
    fields_set = payload.model_fields_set
    folder, changes = FolderService.update_folder(
        db,
        auth_ctx,
        folder_id=folder_id,
        name=payload.name if "name" in fields_set else None,
        name_provided=("name" in fields_set),
        description=payload.description if "description" in fields_set else None,
        description_provided=("description" in fields_set),
    )
    audit.record_event(
        db=db,
        action=FOLDER_UPDATE,
        request=request,
        auth_context=auth_ctx,
        object_type=ObjectType.FOLDER,
        object_id=folder.id,
        metadata={
            "folder_id": folder.id,
            "folder_name": folder.name,
            "branch_id": folder.branch_id,
            "folder_scope": "company_wide" if folder.branch_id is None else "branch",
            **changes,
        },
    )
    db.commit()
    return FolderService._serialize_folders(db, auth_ctx, [folder], include_counts=True)[0]


@router.post("/{folder_id}/move", response_model=FolderOut)
@requires(FOLDER_MANAGE)
def move_folder(
    request: Request,
    folder_id: int,
    payload: FolderMoveRequest,
    db: Session = Depends(get_db),
    ctx: Union[AuthContext, MasterAdminContext] = Depends(require_permission(FOLDER_MANAGE)),
):
    """Reparent a folder within the same company and compatible scope, updating descendant depths."""
    auth_ctx = FolderService.require_tenant_ctx(ctx)
    folder, prev_parent_id = FolderService.move_folder(
        db,
        auth_ctx,
        folder_id=folder_id,
        target_parent_folder_id=payload.target_parent_folder_id,
    )
    audit.record_event(
        db=db,
        action=FOLDER_MOVE,
        request=request,
        auth_context=auth_ctx,
        object_type=ObjectType.FOLDER,
        object_id=folder.id,
        metadata={
            "folder_id": folder.id,
            "folder_name": folder.name,
            "branch_id": folder.branch_id,
            "previous_parent_folder_id": prev_parent_id,
            "new_parent_folder_id": folder.parent_folder_id,
            "folder_scope": "company_wide" if folder.branch_id is None else "branch",
            "folder_depth": folder.depth,
        },
    )
    db.commit()
    return FolderService._serialize_folders(db, auth_ctx, [folder], include_counts=True)[0]


@router.post("/{folder_id}/copy", response_model=FolderCopyResponse, status_code=status.HTTP_201_CREATED)
@requires(FOLDER_MANAGE)
def copy_folder(
    request: Request,
    folder_id: int,
    payload: FolderCopyRequest,
    db: Session = Depends(get_db),
    ctx: Union[AuthContext, MasterAdminContext] = Depends(require_permission(FOLDER_MANAGE)),
):
    """Logically copy a folder subtree (and optionally active visible documents via shared storage references)."""
    auth_ctx = FolderService.require_tenant_ctx(ctx)
    result = FolderService.copy_folder(
        db,
        auth_ctx,
        folder_id=folder_id,
        target_parent_folder_id=payload.target_parent_folder_id,
        new_name=payload.new_name,
        include_documents=payload.include_documents,
        confirm_cross_branch=payload.confirm_cross_branch,
    )
    audit.record_event(
        db=db,
        action=FOLDER_COPY,
        request=request,
        auth_context=auth_ctx,
        object_type=ObjectType.FOLDER,
        object_id=result["root_folder"]["id"],
        metadata={
            "folder_id": result["root_folder"]["id"],
            "folder_name": result["root_folder"]["name"],
            "copied_from_folder_id": folder_id,
            "target_parent_folder_id": payload.target_parent_folder_id,
            "target_branch_id": result["root_folder"]["branch_id"],
            "include_documents": payload.include_documents,
            "folders_copied": result["folders_copied"],
            "documents_copied": result["documents_copied"],
            "skipped_trashed_count": result["skipped_trashed_count"],
            "cross_branch_confirmed": result["cross_branch_reassigned"],
        },
    )
    db.commit()
    return result


@router.delete("/{folder_id}")
@requires(FOLDER_MANAGE)
def delete_folder(
    request: Request,
    folder_id: int,
    db: Session = Depends(get_db),
    ctx: Union[AuthContext, MasterAdminContext] = Depends(require_permission(FOLDER_MANAGE)),
):
    """Soft-delete an empty folder (blocked if any non-purged document or active subfolder exists)."""
    auth_ctx = FolderService.require_tenant_ctx(ctx)
    folder = FolderService.delete_folder(db, auth_ctx, folder_id=folder_id)
    audit.record_event(
        db=db,
        action=FOLDER_DELETE,
        request=request,
        auth_context=auth_ctx,
        object_type=ObjectType.FOLDER,
        object_id=folder.id,
        metadata={
            "folder_id": folder.id,
            "folder_name": folder.name,
            "parent_folder_id": folder.parent_folder_id,
            "branch_id": folder.branch_id,
            "folder_scope": "company_wide" if folder.branch_id is None else "branch",
        },
    )
    db.commit()
    return {"status": "ok", "folder_id": folder.id}
