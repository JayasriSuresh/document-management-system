"""
Service layer for Track 2 Phase 2A: Hierarchical Folder Management.

Enforces:
- Strict company & branch scope homogeneity (company-wide `branch_id IS NULL` trees
  vs single-branch `branch_id IS NOT NULL` trees).
- Sorted-ID deterministic row locking (`FOR UPDATE`) to prevent cycles, race conditions,
  and depth violations concurrently alongside PostgreSQL DB triggers.
- Empty-folder soft deletion blocking any non-purged document (including Trash) or child folder.
- `DocumentAccessPolicy`-scoped visible document counts (including Unfiled `folder_id IS NULL`).
"""

from datetime import datetime
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from fastapi import HTTPException, status
from sqlalchemy import func, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.auth.document_access_policy import DocumentAccessPolicy
from app.auth.dynamic_rbac import run_resource_shadow_comparison
from app.auth.permissions import DOCUMENT_COPY, DOCUMENT_MOVE_FOLDER, FOLDER_MANAGE
from app.context import AuthContext, MasterAdminContext
from app.models import (
    Branch,
    Company,
    CompanyDocumentType,
    Document,
    Folder,
    Invoice,
    OcrStatus,
    StorageObject,
    StorageObjectReference,
    SupplierInvoiceCopy,
    TemplateVersion,
    UserRole,
)
from app.services.storage_manager import (
    DELETING_OBJECT_STATUSES,
    StorageManager,
    build_owner_key,
)


MAX_FOLDER_DEPTH = 10
MAX_SYNC_COPY_DOCUMENTS = 200


def clean_folder_name(raw_name: str) -> str:
    """Validate and normalize whitespace on a folder display name."""
    cleaned = " ".join((raw_name or "").strip().split())
    if not cleaned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Folder name cannot be empty.",
        )
    if len(cleaned) > 120:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Folder name cannot exceed 120 characters.",
        )
    if "/" in cleaned or "\\" in cleaned or "\x00" in cleaned or cleaned in (".", ".."):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Folder name contains invalid characters.",
        )
    return cleaned


def normalize_folder_name(cleaned_name: str) -> str:
    """Case-insensitive canonical form for duplicate detection."""
    return cleaned_name.lower()


def _scope_label(folder: Folder) -> str:
    return "company_wide" if folder.branch_id is None else "branch"


class FolderService:
    """Authoritative business logic for Phase 2A folder operations."""

    @staticmethod
    def require_tenant_ctx(ctx: Union[AuthContext, MasterAdminContext]) -> AuthContext:
        if isinstance(ctx, MasterAdminContext) or not isinstance(ctx, AuthContext):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Company portal session required.",
            )
        ctx.assert_active_company()
        return ctx

    @staticmethod
    def _permitted_branch_ids(ctx: AuthContext) -> Optional[Set[int]]:
        """Return None for company-wide access or explicit permitted branch IDs."""
        is_enforced = getattr(ctx, "rbac_mode", "legacy") == "enforced"
        if is_enforced:
            if "document.view_company" in ctx.permissions:
                return None
            return set(ctx.assigned_branch_ids)
        if ctx.is_global_admin:
            return None
        if ctx.role == UserRole.ADMIN:
            return set(ctx.assigned_branch_ids)
        return {ctx.branch_id}

    @classmethod
    def _eval_readable(cls, ctx: AuthContext, folder: Optional[Folder]) -> Folder:
        if not folder or folder.company_id != ctx.company_id or folder.deleted_at is not None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Folder not found.")
        permitted = cls._permitted_branch_ids(ctx)
        if folder.branch_id is not None and permitted is not None and folder.branch_id not in permitted:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Folder not found.")
        return folder

    @classmethod
    def _assert_readable(cls, ctx: AuthContext, folder: Optional[Folder]) -> Folder:
        exc: Optional[HTTPException] = None
        try:
            cls._eval_readable(ctx, folder)
            legacy_allowed = True
        except HTTPException as e:
            exc = e
            legacy_allowed = False

        if getattr(ctx, "rbac_mode", "legacy") == "shadow":
            def _dyn(s_ctx: AuthContext) -> bool:
                try:
                    cls._eval_readable(s_ctx, folder)
                    return True
                except HTTPException:
                    return False

            run_resource_shadow_comparison(
                ctx,
                resource_type="folder",
                permission_code="folder.view",
                legacy_allowed=legacy_allowed,
                dynamic_check=_dyn,
                target_branch_id=getattr(folder, "branch_id", None),
            )

        if exc is not None:
            raise exc
        return folder

    @classmethod
    def _eval_writable(cls, ctx: AuthContext, folder: Optional[Folder]) -> Folder:
        folder = cls._eval_readable(ctx, folder)
        is_enforced = getattr(ctx, "rbac_mode", "legacy") == "enforced"
        if is_enforced:
            if "document.view_company" in ctx.permissions:
                return folder
            if any(p in ctx.permissions for p in ("document.view_branch", "folder.manage", "document.move_folder", "document.copy")):
                if folder.branch_id is None:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Only Company Administrators can manage company-wide folders.",
                    )
                if folder.branch_id not in ctx.assigned_branch_ids:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Folder not found.")
                return folder
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to manage folders.",
            )
        if ctx.is_global_admin:
            return folder
        if ctx.role == UserRole.ADMIN:
            if folder.branch_id is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Only Company Administrators can manage company-wide folders.",
                )
            if folder.branch_id not in ctx.assigned_branch_ids:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Folder not found.")
            return folder
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to manage folders.",
        )

    @classmethod
    def _assert_writable(cls, ctx: AuthContext, folder: Optional[Folder]) -> Folder:
        exc: Optional[HTTPException] = None
        try:
            cls._eval_writable(ctx, folder)
            legacy_allowed = True
        except HTTPException as e:
            exc = e
            legacy_allowed = False

        if getattr(ctx, "rbac_mode", "legacy") == "shadow":
            def _dyn(s_ctx: AuthContext) -> bool:
                try:
                    cls._eval_writable(s_ctx, folder)
                    return True
                except HTTPException:
                    return False

            run_resource_shadow_comparison(
                ctx,
                resource_type="folder",
                permission_code=FOLDER_MANAGE,
                legacy_allowed=legacy_allowed,
                dynamic_check=_dyn,
                target_branch_id=getattr(folder, "branch_id", None),
            )

        if exc is not None:
            raise exc
        return folder

    @classmethod
    def _eval_target_branch_writable(
        cls,
        db: Session,
        ctx: AuthContext,
        branch_id: Optional[int],
    ) -> Optional[Branch]:
        is_enforced = getattr(ctx, "rbac_mode", "legacy") == "enforced"
        is_company_scope = ("document.view_company" in ctx.permissions) if is_enforced else ctx.is_global_admin
        if branch_id is None:
            if not is_company_scope:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Only Company Administrators can manage company-wide folders.",
                )
            return None

        branch = (
            db.query(Branch)
            .filter(Branch.id == branch_id, Branch.company_id == ctx.company_id)
            .first()
        )
        if not branch:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Branch not found.")
        if not is_company_scope and branch_id not in ctx.assigned_branch_ids:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Permission denied: Branch is outside your assigned scope.",
            )
        if (branch.status or "active").lower() == "inactive":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot create or move folders in deactivated branch '{branch.name}'.",
            )
        return branch

    @classmethod
    def _assert_target_branch_writable(
        cls,
        db: Session,
        ctx: AuthContext,
        branch_id: Optional[int],
    ) -> Optional[Branch]:
        exc: Optional[HTTPException] = None
        result: Optional[Branch] = None
        try:
            result = cls._eval_target_branch_writable(db, ctx, branch_id)
            legacy_allowed = True
        except HTTPException as e:
            exc = e
            legacy_allowed = False

        if getattr(ctx, "rbac_mode", "legacy") == "shadow":
            def _dyn(s_ctx: AuthContext) -> bool:
                try:
                    cls._eval_target_branch_writable(db, s_ctx, branch_id)
                    return True
                except HTTPException:
                    return False

            run_resource_shadow_comparison(
                ctx,
                resource_type="branch",
                permission_code=FOLDER_MANAGE,
                legacy_allowed=legacy_allowed,
                dynamic_check=_dyn,
                target_branch_id=branch_id,
                db=db,
            )

        if exc is not None:
            raise exc
        return result

    @staticmethod
    def _visible_doc_counts_map(
        db: Session,
        ctx: AuthContext,
        folder_ids: List[int],
    ) -> Dict[int, int]:
        if not folder_ids:
            return {}
        scoped_q = DocumentAccessPolicy.apply_query_scope(
            ctx,
            db.query(Document.folder_id, func.count(Document.id)),
            Document,
            include_deleted=False,
        )
        rows = (
            scoped_q.filter(Document.folder_id.in_(folder_ids))
            .group_by(Document.folder_id)
            .all()
        )
        return {fid: int(cnt) for fid, cnt in rows if fid is not None}

    @staticmethod
    def _child_folder_counts_map(
        db: Session,
        ctx: AuthContext,
        folder_ids: List[int],
    ) -> Dict[int, int]:
        if not folder_ids:
            return {}
        q = (
            db.query(Folder.parent_folder_id, func.count(Folder.id))
            .filter(
                Folder.company_id == ctx.company_id,
                Folder.deleted_at.is_(None),
                Folder.parent_folder_id.in_(folder_ids),
            )
        )
        permitted = FolderService._permitted_branch_ids(ctx)
        if permitted is not None:
            q = q.filter(Folder.branch_id.is_(None) | Folder.branch_id.in_(permitted))
        rows = q.group_by(Folder.parent_folder_id).all()
        return {pid: int(cnt) for pid, cnt in rows if pid is not None}

    @classmethod
    def _serialize_folders(
        cls,
        db: Session,
        ctx: AuthContext,
        folders: List[Folder],
        *,
        include_counts: bool = True,
    ) -> List[Dict[str, Any]]:
        if not folders:
            return []
        fids = [f.id for f in folders]
        bids = {f.branch_id for f in folders if f.branch_id is not None}
        branch_names: Dict[int, str] = {}
        if bids:
            branch_names = {
                b.id: b.name
                for b in db.query(Branch).filter(Branch.company_id == ctx.company_id, Branch.id.in_(bids)).all()
            }
        doc_counts = cls._visible_doc_counts_map(db, ctx, fids) if include_counts else {}
        child_counts = cls._child_folder_counts_map(db, ctx, fids) if include_counts else {}

        return [
            {
                "id": f.id,
                "company_id": f.company_id,
                "branch_id": f.branch_id,
                "parent_folder_id": f.parent_folder_id,
                "name": f.name,
                "description": f.description,
                "scope": _scope_label(f),
                "branch_name": branch_names.get(f.branch_id) if f.branch_id is not None else None,
                "depth": f.depth,
                "visible_document_count": doc_counts.get(f.id, 0) if include_counts else 0,
                "child_folder_count": child_counts.get(f.id, 0) if include_counts else 0,
                "created_by": f.created_by,
                "updated_by": f.updated_by,
                "created_at": f.created_at,
                "updated_at": f.updated_at,
            }
            for f in folders
        ]

    @classmethod
    def list_folders(
        cls,
        db: Session,
        ctx: AuthContext,
        *,
        parent_folder_id: Optional[int] = None,
        root_only: bool = False,
        branch_id: Optional[int] = None,
        scope: str = "all",
        include_counts: bool = True,
    ) -> List[Dict[str, Any]]:
        scope_norm = (scope or "all").strip().lower()
        if scope_norm not in ("all", "company", "branch"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid scope parameter. Use 'all', 'company', or 'branch'.",
            )

        permitted = cls._permitted_branch_ids(ctx)
        if branch_id is not None:
            branch_exists = (
                db.query(Branch.id)
                .filter(Branch.id == branch_id, Branch.company_id == ctx.company_id)
                .first()
            )
            if not branch_exists:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Branch not found.")
            if permitted is not None and branch_id not in permitted:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Permission denied: You do not have access to folders in this branch.",
                )

        if parent_folder_id is not None:
            parent = db.query(Folder).filter(Folder.id == parent_folder_id).first()
            cls._assert_readable(ctx, parent)

        q = db.query(Folder).filter(
            Folder.company_id == ctx.company_id,
            Folder.deleted_at.is_(None),
        )
        if permitted is not None:
            q = q.filter(Folder.branch_id.is_(None) | Folder.branch_id.in_(permitted))

        if scope_norm == "company":
            q = q.filter(Folder.branch_id.is_(None))
        elif scope_norm == "branch":
            q = q.filter(Folder.branch_id.isnot(None))

        if branch_id is not None:
            q = q.filter(Folder.branch_id == branch_id)

        if parent_folder_id is not None:
            q = q.filter(Folder.parent_folder_id == parent_folder_id)
        elif root_only:
            q = q.filter(Folder.parent_folder_id.is_(None))

        folders = q.order_by(
            Folder.branch_id.asc().nullsfirst(),
            Folder.depth.asc(),
            Folder.normalized_name.asc(),
            Folder.id.asc(),
        ).all()
        return cls._serialize_folders(db, ctx, folders, include_counts=include_counts)

    @classmethod
    def get_folder_detail(
        cls,
        db: Session,
        ctx: AuthContext,
        folder_id: int,
    ) -> Dict[str, Any]:
        folder = db.query(Folder).filter(Folder.id == folder_id).first()
        folder = cls._assert_readable(ctx, folder)

        # Build breadcrumbs iteratively (depth is capped at 10)
        breadcrumbs: List[Dict[str, Any]] = []
        seen: Set[int] = set()
        curr: Optional[Folder] = folder
        while curr is not None and curr.id not in seen:
            seen.add(curr.id)
            cls._assert_readable(ctx, curr)
            breadcrumbs.append({
                "id": curr.id,
                "name": curr.name,
                "branch_id": curr.branch_id,
                "scope": _scope_label(curr),
                "depth": curr.depth,
            })
            if curr.parent_folder_id is None:
                break
            curr = (
                db.query(Folder)
                .filter(
                    Folder.company_id == ctx.company_id,
                    Folder.id == curr.parent_folder_id,
                    Folder.deleted_at.is_(None),
                )
                .first()
            )
        breadcrumbs.reverse()

        children = (
            db.query(Folder)
            .filter(
                Folder.company_id == ctx.company_id,
                Folder.parent_folder_id == folder.id,
                Folder.deleted_at.is_(None),
            )
            .order_by(Folder.normalized_name.asc(), Folder.id.asc())
            .all()
        )
        base = cls._serialize_folders(db, ctx, [folder], include_counts=True)[0]
        base["breadcrumbs"] = breadcrumbs
        base["children"] = cls._serialize_folders(db, ctx, children, include_counts=True)
        return base

    @classmethod
    def get_unfiled_summary(
        cls,
        db: Session,
        ctx: AuthContext,
        *,
        branch_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        permitted = cls._permitted_branch_ids(ctx)
        if branch_id is not None:
            branch_exists = (
                db.query(Branch.id)
                .filter(Branch.id == branch_id, Branch.company_id == ctx.company_id)
                .first()
            )
            if not branch_exists:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Branch not found.")
            if permitted is not None and branch_id not in permitted:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Permission denied: You do not have access to documents in this branch.",
                )

        q = DocumentAccessPolicy.apply_query_scope(
            ctx,
            db.query(func.count(Document.id)),
            Document,
            include_deleted=False,
        ).filter(Document.folder_id.is_(None))
        if branch_id is not None:
            q = q.filter(Document.branch_id == branch_id)
        cnt = int(q.scalar() or 0)
        return {
            "folder_id": None,
            "scope": "unfiled",
            "visible_document_count": cnt,
        }

    @classmethod
    def create_folder(
        cls,
        db: Session,
        ctx: AuthContext,
        *,
        name: str,
        description: Optional[str],
        parent_folder_id: Optional[int],
        branch_id: Optional[int],
        branch_id_provided: bool,
    ) -> Folder:
        cleaned_name = clean_folder_name(name)
        norm_name = normalize_folder_name(cleaned_name)

        target_branch_id = branch_id
        computed_depth = 1

        if parent_folder_id is not None:
            parent = (
                db.query(Folder)
                .filter(
                    Folder.id == parent_folder_id,
                    Folder.company_id == ctx.company_id,
                    Folder.deleted_at.is_(None),
                )
                .with_for_update()
                .first()
            )
            cls._assert_readable(ctx, parent)
            cls._assert_writable(ctx, parent)

            if not branch_id_provided:
                target_branch_id = parent.branch_id
            elif target_branch_id != parent.branch_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Subfolder branch scope must match its parent folder scope.",
                )

            computed_depth = int(parent.depth) + 1
            if computed_depth > MAX_FOLDER_DEPTH:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Maximum folder hierarchy depth of {MAX_FOLDER_DEPTH} exceeded.",
                )

        cls._assert_target_branch_writable(db, ctx, target_branch_id)

        folder = Folder(
            company_id=ctx.company_id,
            branch_id=target_branch_id,
            parent_folder_id=parent_folder_id,
            name=cleaned_name,
            normalized_name=norm_name,
            description=(description.strip() if description and description.strip() else None),
            depth=computed_depth,
            created_by=ctx.user_id,
            updated_by=ctx.user_id,
        )
        db.add(folder)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A folder named '{cleaned_name}' already exists in this location.",
            )
        except DBAPIError as exc:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Folder could not be created due to hierarchy constraint violation.",
            ) from exc

        db.refresh(folder)
        return folder

    @classmethod
    def update_folder(
        cls,
        db: Session,
        ctx: AuthContext,
        *,
        folder_id: int,
        name: Optional[str],
        name_provided: bool,
        description: Optional[str],
        description_provided: bool,
    ) -> Tuple[Folder, Dict[str, Any]]:
        folder = (
            db.query(Folder)
            .filter(
                Folder.id == folder_id,
                Folder.company_id == ctx.company_id,
                Folder.deleted_at.is_(None),
            )
            .with_for_update()
            .first()
        )
        folder = cls._assert_writable(ctx, folder)
        if folder.branch_id is not None:
            cls._assert_branch_active(db, ctx.company_id, folder.branch_id, "update folders")

        changes: Dict[str, Any] = {}
        if name_provided and name is not None:
            cleaned_name = clean_folder_name(name)
            norm_name = normalize_folder_name(cleaned_name)
            if cleaned_name != folder.name:
                changes["previous_folder_name"] = folder.name
                changes["new_folder_name"] = cleaned_name
            folder.name = cleaned_name
            folder.normalized_name = norm_name

        if description_provided:
            folder.description = description.strip() if description and description.strip() else None

        folder.updated_by = ctx.user_id
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A folder named '{folder.name}' already exists in this location.",
            )
        db.refresh(folder)
        return folder, changes

    @classmethod
    def _collect_move_lock_ids(
        cls,
        db: Session,
        company_id: int,
        folder_id: int,
        target_parent_id: Optional[int],
    ) -> List[int]:
        """Gather folder, target parent, descendants of folder, and ancestors of target parent in deterministic order."""
        rows = db.execute(
            text("""
                WITH RECURSIVE descendants AS (
                    SELECT id, parent_folder_id, 1 AS hop
                    FROM folders
                    WHERE company_id = :company_id AND id = :folder_id AND deleted_at IS NULL
                    UNION ALL
                    SELECT f.id, f.parent_folder_id, d.hop + 1
                    FROM folders f
                    JOIN descendants d ON f.parent_folder_id = d.id AND f.company_id = :company_id
                    WHERE f.deleted_at IS NULL AND d.hop < 20
                ),
                ancestors AS (
                    SELECT id, parent_folder_id, 1 AS hop
                    FROM folders
                    WHERE company_id = :company_id AND id = :target_parent_id AND deleted_at IS NULL
                    UNION ALL
                    SELECT f.id, f.parent_folder_id, a.hop + 1
                    FROM folders f
                    JOIN ancestors a ON f.id = a.parent_folder_id AND f.company_id = :company_id
                    WHERE f.deleted_at IS NULL AND a.hop < 20
                )
                SELECT id FROM descendants
                UNION
                SELECT id FROM ancestors
            """),
            {
                "company_id": company_id,
                "folder_id": folder_id,
                "target_parent_id": target_parent_id or -1,
            },
        ).fetchall()
        ids = sorted({int(r[0]) for r in rows} | {folder_id} | ({target_parent_id} if target_parent_id else set()))
        return ids

    @classmethod
    def move_folder(
        cls,
        db: Session,
        ctx: AuthContext,
        *,
        folder_id: int,
        target_parent_folder_id: Optional[int],
    ) -> Tuple[Folder, Optional[int]]:
        if target_parent_folder_id == folder_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot move a folder into itself.",
            )

        # Lock all potentially affected nodes deterministically (sorted by id ASC) to prevent cycle deadlocks
        lock_ids = cls._collect_move_lock_ids(db, ctx.company_id, folder_id, target_parent_folder_id)
        locked_nodes = (
            db.query(Folder)
            .filter(Folder.company_id == ctx.company_id, Folder.id.in_(lock_ids))
            .order_by(Folder.id.asc())
            .with_for_update()
            .all()
        )
        by_id: Dict[int, Folder] = {f.id: f for f in locked_nodes}

        folder = cls._assert_writable(ctx, by_id.get(folder_id))
        if folder.branch_id is not None:
            cls._assert_target_branch_writable(db, ctx, folder.branch_id)

        target_parent: Optional[Folder] = None
        if target_parent_folder_id is not None:
            target_parent = cls._assert_writable(ctx, by_id.get(target_parent_folder_id))
            if target_parent.branch_id != folder.branch_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Cannot move folder between incompatible company-wide and branch scopes.",
                )

            # Cycle check using live locked ancestor chain
            cursor_id: Optional[int] = target_parent.id
            hops = 0
            while cursor_id is not None and hops <= MAX_FOLDER_DEPTH + 2:
                if cursor_id == folder.id:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Cannot move a folder into its own descendant.",
                    )
                node = by_id.get(cursor_id) or (
                    db.query(Folder)
                    .filter(Folder.company_id == ctx.company_id, Folder.id == cursor_id, Folder.deleted_at.is_(None))
                    .first()
                )
                cursor_id = node.parent_folder_id if node else None
                hops += 1

        # Compute max subtree height under `folder` using the deterministically locked nodes
        children_by_parent: Dict[Optional[int], List[Folder]] = {}
        for f in by_id.values():
            if f.deleted_at is None:
                children_by_parent.setdefault(f.parent_folder_id, []).append(f)

        max_rel_height = 0
        stack: List[Tuple[int, int]] = [(folder.id, 0)]
        visited: Set[int] = set()
        while stack:
            nid, rel_h = stack.pop()
            if nid in visited:
                continue
            visited.add(nid)
            max_rel_height = max(max_rel_height, rel_h)
            for child in children_by_parent.get(nid, []):
                stack.append((child.id, rel_h + 1))

        new_depth = (int(target_parent.depth) + 1) if target_parent else 1
        if new_depth + max_rel_height > MAX_FOLDER_DEPTH:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Move would exceed maximum folder depth of {MAX_FOLDER_DEPTH}.",
            )

        prev_parent_id = folder.parent_folder_id
        folder.parent_folder_id = target_parent_folder_id
        folder.depth = new_depth
        folder.updated_by = ctx.user_id

        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A folder named '{folder.name}' already exists in the destination.",
            )
        except DBAPIError as exc:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Folder move rejected due to hierarchy constraint violation.",
            ) from exc

        db.expire_all()
        refreshed = db.query(Folder).filter(Folder.id == folder.id).first()
        return refreshed, prev_parent_id

    @classmethod
    def delete_folder(
        cls,
        db: Session,
        ctx: AuthContext,
        *,
        folder_id: int,
    ) -> Folder:
        folder = (
            db.query(Folder)
            .filter(
                Folder.id == folder_id,
                Folder.company_id == ctx.company_id,
                Folder.deleted_at.is_(None),
            )
            .with_for_update()
            .first()
        )
        folder = cls._assert_writable(ctx, folder)
        if folder.branch_id is not None:
            cls._assert_branch_active(db, ctx.company_id, folder.branch_id, "delete folders")

        # Unfiltered check (including Trash documents purged_at IS NULL & child folders)
        # Returning a generic 409 message avoids leaking inaccessible document existence/counts.
        has_child = (
            db.query(Folder.id)
            .filter(
                Folder.company_id == ctx.company_id,
                Folder.parent_folder_id == folder.id,
                Folder.deleted_at.is_(None),
            )
            .first()
            is not None
        )
        has_non_purged_doc = (
            db.query(Document.id)
            .filter(
                Document.company_id == ctx.company_id,
                Document.folder_id == folder.id,
                Document.purged_at.is_(None),
            )
            .first()
            is not None
        )
        has_active_invoice = (
            db.query(Invoice.id)
            .filter(
                Invoice.company_id == ctx.company_id,
                Invoice.folder_id == folder.id,
                Invoice.deleted_at.is_(None),
            )
            .first()
            is not None
        )
        if has_child or has_non_purged_doc or has_active_invoice:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Folder is not empty and cannot be deleted.",
            )

        folder.deleted_at = datetime.utcnow()
        folder.deleted_by = ctx.user_id
        folder.updated_by = ctx.user_id
        try:
            db.flush()
        except DBAPIError as exc:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Folder is not empty and cannot be deleted.",
            ) from exc
        db.refresh(folder)
        return folder

    # ── Phase 2B: Upload Validation, Filter Validation, Document Move & Copy ─

    @classmethod
    def _assert_branch_active(
        cls,
        db: Session,
        company_id: int,
        branch_id: int,
        action_verb: str = "modify resources",
    ) -> Branch:
        branch = (
            db.query(Branch)
            .filter(Branch.id == branch_id, Branch.company_id == company_id)
            .first()
        )
        if not branch:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Branch not found.")
        if (branch.status or "active").lower() == "inactive":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot {action_verb} in deactivated branch '{branch.name}'.",
            )
        return branch

    @classmethod
    def assert_folder_filter_readable(
        cls,
        db: Session,
        ctx: AuthContext,
        folder_id: int,
    ) -> Folder:
        folder = db.query(Folder).filter(Folder.id == folder_id).first()
        return cls._assert_readable(ctx, folder)

    @classmethod
    def assert_folder_for_upload(
        cls,
        db: Session,
        ctx: AuthContext,
        folder_id: int,
    ) -> Folder:
        folder = db.query(Folder).filter(Folder.id == folder_id).first()
        folder = cls._assert_readable(ctx, folder)
        cls._assert_branch_active(db, ctx.company_id, ctx.branch_id, "upload documents")
        if folder.branch_id is not None:
            cls._assert_branch_active(db, ctx.company_id, folder.branch_id, "upload documents")
            if folder.branch_id != ctx.branch_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Target folder belongs to a different branch than your upload branch.",
                )
        return folder

    @classmethod
    def assert_folder_for_branch_assignment(
        cls,
        db: Session,
        ctx: AuthContext,
        folder_id: int,
        branch_id: int,
    ) -> Folder:
        folder = db.query(Folder).filter(Folder.id == folder_id).first()
        folder = cls._assert_readable(ctx, folder)
        cls._assert_branch_active(db, ctx.company_id, branch_id, "assign invoices to folders")
        if folder.branch_id is not None:
            cls._assert_branch_active(db, ctx.company_id, folder.branch_id, "assign invoices to folders")
            if folder.branch_id != branch_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Selected folder belongs to a different branch than the invoice branch.",
                )
        return folder

    @classmethod
    def _resolve_folder_subtree(
        cls,
        db: Session,
        company_id: int,
        root_folder_id: int,
    ) -> List[Folder]:
        rows = db.execute(
            text("""
                WITH RECURSIVE tree AS (
                    SELECT id, depth, 0 AS rel_depth
                    FROM folders
                    WHERE company_id = :company_id AND id = :root_id AND deleted_at IS NULL
                    UNION ALL
                    SELECT f.id, f.depth, t.rel_depth + 1
                    FROM folders f
                    JOIN tree t ON f.parent_folder_id = t.id AND f.company_id = :company_id
                    WHERE f.deleted_at IS NULL AND t.rel_depth < 20
                )
                SELECT id FROM tree ORDER BY rel_depth ASC, id ASC
            """),
            {"company_id": company_id, "root_id": root_folder_id},
        ).fetchall()
        ordered_ids = [int(r[0]) for r in rows]
        if not ordered_ids:
            return []
        by_id = {
            f.id: f
            for f in db.query(Folder)
            .filter(Folder.company_id == company_id, Folder.id.in_(ordered_ids))
            .all()
        }
        return [by_id[fid] for fid in ordered_ids if fid in by_id]

    @classmethod
    def move_documents(
        cls,
        db: Session,
        ctx: AuthContext,
        *,
        document_ids: List[int],
        target_folder_id: Optional[int],
    ) -> Tuple[List[Document], Dict[int, Optional[int]]]:
        if DOCUMENT_MOVE_FOLDER not in ctx.permissions:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Permission denied: You do not have permission to move documents.",
            )
        ctx.assert_active_company()

        unique_ids: List[int] = []
        seen_ids: Set[int] = set()
        for did in document_ids:
            if did not in seen_ids:
                seen_ids.add(did)
                unique_ids.append(did)
        if not unique_ids:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="At least one document ID is required.",
            )
        if len(unique_ids) > MAX_SYNC_COPY_DOCUMENTS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Bulk move is limited to {MAX_SYNC_COPY_DOCUMENTS} documents per request.",
            )

        target_folder: Optional[Folder] = None
        if target_folder_id is not None:
            raw_target = (
                db.query(Folder)
                .filter(
                    Folder.id == target_folder_id,
                    Folder.company_id == ctx.company_id,
                    Folder.deleted_at.is_(None),
                )
                .with_for_update()
                .first()
            )
            target_folder = cls._assert_writable(ctx, raw_target)
            if target_folder.branch_id is not None:
                cls._assert_branch_active(db, ctx.company_id, target_folder.branch_id, "move documents")

        locked_docs = (
            db.query(Document)
            .filter(Document.company_id == ctx.company_id, Document.id.in_(unique_ids))
            .order_by(Document.id.asc())
            .with_for_update()
            .all()
        )
        doc_map = {d.id: d for d in locked_docs}

        # Pre-fetch any current source folders so Admin write-scope rules are checked consistently
        src_folder_ids = {d.folder_id for d in locked_docs if d.folder_id is not None}
        src_folders: Dict[int, Folder] = {}
        if src_folder_ids:
            src_folders = {
                f.id: f
                for f in db.query(Folder)
                .filter(
                    Folder.company_id == ctx.company_id,
                    Folder.id.in_(src_folder_ids),
                    Folder.deleted_at.is_(None),
                )
                .all()
            }

        prev_folders: Dict[int, Optional[int]] = {}
        ordered_docs: List[Document] = []
        for did in unique_ids:
            doc = doc_map.get(did)
            doc = DocumentAccessPolicy.verify_document_access(
                ctx, DOCUMENT_MOVE_FOLDER, doc, allow_deleted=False
            )
            cls._assert_branch_active(db, ctx.company_id, doc.branch_id, "move documents")

            if doc.folder_id is not None:
                cur_folder = src_folders.get(doc.folder_id)
                if cur_folder is not None:
                    cls._assert_writable(ctx, cur_folder)

            if target_folder is not None and target_folder.branch_id is not None and doc.branch_id != target_folder.branch_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Cannot move document #{doc.id} across branches: "
                        "destination folder belongs to a different branch."
                    ),
                )
            prev_folders[doc.id] = doc.folder_id
            ordered_docs.append(doc)

        for doc in ordered_docs:
            doc.folder_id = target_folder_id

        try:
            db.flush()
        except DBAPIError as exc:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Document move rejected due to folder scope constraint.",
            ) from exc

        for doc in ordered_docs:
            db.refresh(doc)
        return ordered_docs, prev_folders

    @classmethod
    def _resolve_and_verify_copyable_storage(
        cls,
        db: Session,
        doc: Document,
    ) -> StorageObject:
        if doc.purged_at is not None or doc.permanent_delete_status == "purged":
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")
        if doc.deleted_at is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Trashed documents cannot be copied.",
            )
        if doc.permanent_delete_status in ("pending_delete", "deleting", "delete_failed"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Documents undergoing permanent deletion cannot be copied.",
            )

        # Guard: Never copy statutory generated-invoice source documents
        gen_inv = (
            db.query(Invoice.id)
            .filter(
                Invoice.company_id == doc.company_id,
                Invoice.document_id == doc.id,
                Invoice.kind == "generated",
            )
            .first()
        )
        if gen_inv:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Documents linked to generated outbound sales invoices cannot be copied.",
            )

        # Gather all entity pairs associated with the source doc to check retention protection
        entity_pairs: List[Tuple[str, str]] = [
            ("document", str(doc.id)),
            ("document_thumbnail", str(doc.id)),
        ]
        for (sc_id,) in (
            db.query(SupplierInvoiceCopy.id)
            .filter(SupplierInvoiceCopy.company_id == doc.company_id, SupplierInvoiceCopy.document_id == doc.id)
            .all()
        ):
            entity_pairs.append(("supplier_invoice_copy", str(sc_id)))
        for (inv_id,) in (
            db.query(Invoice.id)
            .filter(Invoice.company_id == doc.company_id, Invoice.document_id == doc.id, Invoice.kind == "copy")
            .all()
        ):
            entity_pairs.append(("invoice", str(inv_id)))

        doc_storage_obj: Optional[StorageObject] = None
        for etype, eid in entity_pairs:
            refs = (
                db.query(StorageObjectReference)
                .filter(
                    StorageObjectReference.company_id == doc.company_id,
                    StorageObjectReference.entity_type == etype,
                    StorageObjectReference.entity_id == eid,
                    StorageObjectReference.lifecycle_state != "purged",
                )
                .all()
            )
            for ref in refs:
                obj = (
                    db.query(StorageObject)
                    .filter(StorageObject.id == ref.storage_object_id)
                    .with_for_update()
                    .first()
                )
                if ref.is_retention_protected or (obj and obj.is_retention_protected):
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Retention-protected documents cannot be copied.",
                    )
                if etype == "document" and obj is not None:
                    doc_storage_obj = obj

        if doc_storage_obj is not None:
            if doc_storage_obj.company_id != doc.company_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")
            if doc_storage_obj.status in (*DELETING_OBJECT_STATUSES, "missing"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Source document storage object is unavailable or undergoing deletion.",
                )
            adp, resolved_key = StorageManager.resolve_readable_adapter(doc_storage_obj.storage_key, db=db)
            if not adp.exists(resolved_key):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Source document file is missing from storage and cannot be copied.",
                )
            return doc_storage_obj

        # Legacy pre-backfill document without a StorageObject row: verify file exists & register non-charging
        adp, resolved_key = StorageManager.resolve_document_adapter(db, doc)
        if not doc.storage_key or not adp.exists(resolved_key):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Source document file is missing from storage and cannot be copied.",
            )
        registered_obj = StorageManager._register_existing_file_non_charging(
            db,
            ownership_scope="company",
            company_id=doc.company_id,
            owner_key=build_owner_key("company", doc.company_id),
            branch_id=doc.branch_id,
            storage_key=doc.storage_key,
            category="uploaded_document",
            entity_type="document",
            entity_id=str(doc.id),
            original_filename=doc.original_filename,
            mime_type=doc.mime_type,
            counts_toward_quota=False,
        )
        return registered_obj

    @classmethod
    def _resolve_copy_template_version_id(
        cls,
        db: Session,
        source_doc: Document,
        dest_branch_id: int,
    ) -> Optional[int]:
        """
        Determine independent template binding for a copied document.
        - If CompanyDocumentType specifies an extraction_template_type, resolve active template for destination branch.
        - Otherwise only preserve an explicit template_version_id on same-branch copies if its template scope allows it;
          let review.py lazily handle remaining template resolution on demand.
        """
        if source_doc.document_type_id is not None:
            cdt = (
                db.query(CompanyDocumentType)
                .filter(
                    CompanyDocumentType.company_id == source_doc.company_id,
                    CompanyDocumentType.id == source_doc.document_type_id,
                )
                .first()
            )
            if cdt and cdt.extraction_template_type:
                from app.services.template_service import TemplateResolver
                try:
                    resolved = TemplateResolver.resolve_template(
                        db,
                        company_id=source_doc.company_id,
                        branch_id=dest_branch_id,
                        document_type=cdt.extraction_template_type,
                    )
                    return resolved.id
                except Exception:
                    return None
            if source_doc.branch_id == dest_branch_id and source_doc.template_version_id is not None:
                tv = db.query(TemplateVersion).filter(TemplateVersion.id == source_doc.template_version_id).first()
                if tv and tv.template and tv.template.branch_id in (None, dest_branch_id):
                    return tv.id
            return None

        if source_doc.template_version_id is not None and source_doc.branch_id == dest_branch_id:
            return source_doc.template_version_id
        return None

    @classmethod
    def _create_logical_document_copy(
        cls,
        db: Session,
        ctx: AuthContext,
        *,
        source_doc: Document,
        storage_obj: StorageObject,
        dest_branch_id: int,
        dest_folder_id: Optional[int],
        new_filename: Optional[str] = None,
    ) -> Document:
        """
        Create an independent logical Document sharing `storage_obj` via StorageObjectReference.

        Verified safe copy-field policy (per review.py:171-225):
        - Copies reusable OCR/metadata ONLY when source_doc.ocr_status == COMPLETED.
        - NEVER copies DocumentExtraction, ExtractionEdit, ProcessingJob, Invoice, or SupplierInvoiceCopy.
        - NEVER enqueues OCR/processing jobs.
        - Leaves review/approval status non-existent so review.py lazily initializes at most
          status='extracted' or 'needs_review' with reviewed_by=None, reviewed_at=None, version=1.
        """
        is_completed = source_doc.ocr_status == OcrStatus.COMPLETED
        filename = (new_filename or "").strip() if new_filename else source_doc.original_filename
        if not filename:
            filename = source_doc.original_filename
        if len(filename) > 512:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Document filename cannot exceed 512 characters.",
            )

        copy_storage_key = (
            f"{source_doc.company_id}/{dest_branch_id}/documents/"
            f"{uuid.uuid4().hex}/shared_{storage_obj.id}"
        )
        resolved_tpl_id = cls._resolve_copy_template_version_id(db, source_doc, dest_branch_id)

        copy_doc = Document(
            company_id=source_doc.company_id,
            branch_id=dest_branch_id,
            folder_id=dest_folder_id,
            copied_from_document_id=source_doc.id,
            uploaded_by=ctx.user_id,
            original_filename=filename,
            storage_key=copy_storage_key,
            mime_type=source_doc.mime_type,
            file_size=source_doc.file_size,
            sha256=source_doc.sha256,
            page_count=source_doc.page_count,
            error_code=None,
            template_version_id=resolved_tpl_id,
            category_id=source_doc.category_id,
            document_type_id=source_doc.document_type_id,
            invoice_type=source_doc.invoice_type,
            ocr_status=OcrStatus.COMPLETED if is_completed else OcrStatus.UPLOADED,
            ocr_text=source_doc.ocr_text if is_completed else None,
            structured_data=source_doc.structured_data if is_completed else None,
            invoice_number=source_doc.invoice_number if is_completed else None,
            invoice_date=source_doc.invoice_date if is_completed else None,
            seller_name=source_doc.seller_name if is_completed else None,
            seller_gstin=source_doc.seller_gstin if is_completed else None,
            buyer_name=source_doc.buyer_name if is_completed else None,
            buyer_gstin=source_doc.buyer_gstin if is_completed else None,
            grand_total=source_doc.grand_total if is_completed else None,
            currency=(source_doc.currency or "INR") if is_completed else "INR",
        )
        db.add(copy_doc)
        db.flush()

        StorageManager.attach_reference(
            db,
            storage_object_id=storage_obj.id,
            ownership_scope="company",
            company_id=source_doc.company_id,
            owner_key=build_owner_key("company", source_doc.company_id),
            entity_type="document",
            entity_id=str(copy_doc.id),
            lifecycle_state="active",
        )
        return copy_doc

    @classmethod
    def _assert_copyable_ocr_state(cls, doc: Document) -> None:
        if doc.ocr_status != OcrStatus.COMPLETED:
            status_label = doc.ocr_status.value if hasattr(doc.ocr_status, "value") else str(doc.ocr_status)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Document '{doc.original_filename}' cannot be copied until OCR processing "
                    f"is completed (current status: {status_label})."
                ),
            )

    @classmethod
    def copy_document(
        cls,
        db: Session,
        ctx: AuthContext,
        *,
        doc_id: int,
        target_folder_id: Optional[int],
        confirm_cross_branch: bool = False,
        new_filename: Optional[str] = None,
    ) -> Tuple[Document, bool]:
        if DOCUMENT_COPY not in ctx.permissions:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Permission denied: You do not have permission to copy documents.",
            )
        ctx.assert_active_company()

        # 1. Unlocked pre-check enforces source-document authorization & anti-enumeration
        #    before ever locking or revealing destination folder state.
        pre_doc = (
            db.query(Document)
            .filter(Document.id == doc_id, Document.company_id == ctx.company_id)
            .first()
        )
        pre_verified = DocumentAccessPolicy.verify_document_access(
            ctx, DOCUMENT_COPY, pre_doc, allow_deleted=True
        )
        is_enforced = getattr(ctx, "rbac_mode", "legacy") == "enforced"
        is_company_scope = ("document.view_company" in ctx.permissions) if is_enforced else ctx.is_global_admin
        if pre_verified.folder_id is not None and not is_company_scope:
            pre_src_folder = (
                db.query(Folder)
                .filter(
                    Folder.id == pre_verified.folder_id,
                    Folder.company_id == ctx.company_id,
                    Folder.deleted_at.is_(None),
                )
                .first()
            )
            if pre_src_folder and pre_src_folder.branch_id is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Branch Administrators cannot copy documents from company-wide folders.",
                )
        cls._assert_branch_active(db, ctx.company_id, pre_verified.branch_id, "copy documents")

        # 2. Canonical lock order: Folder -> Document (matches move_documents & copy_folder)
        dest_folder: Optional[Folder] = None
        if target_folder_id is not None:
            raw_dest = (
                db.query(Folder)
                .populate_existing()
                .filter(
                    Folder.id == target_folder_id,
                    Folder.company_id == ctx.company_id,
                    Folder.deleted_at.is_(None),
                )
                .with_for_update()
                .first()
            )
            dest_folder = cls._assert_writable(ctx, raw_dest)
            if dest_folder.branch_id is not None:
                cls._assert_branch_active(db, ctx.company_id, dest_folder.branch_id, "copy documents")

        raw_doc = (
            db.query(Document)
            .populate_existing()
            .filter(Document.id == doc_id, Document.company_id == ctx.company_id)
            .with_for_update()
            .first()
        )
        doc = DocumentAccessPolicy.verify_document_access(
            ctx, DOCUMENT_COPY, raw_doc, allow_deleted=True
        )

        # 3. Revalidate source folder scope & branch state under locks
        if doc.folder_id is not None and not is_company_scope:
            src_folder = (
                db.query(Folder)
                .filter(
                    Folder.id == doc.folder_id,
                    Folder.company_id == ctx.company_id,
                    Folder.deleted_at.is_(None),
                )
                .first()
            )
            if src_folder and src_folder.branch_id is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Branch Administrators cannot copy documents from company-wide folders.",
                )

        if dest_folder is not None and dest_folder.branch_id is not None:
            dest_branch_id = dest_folder.branch_id
            cross_branch = (dest_branch_id != doc.branch_id)
            if cross_branch and not is_company_scope:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Permission denied: Branch Administrators cannot copy documents across branches.",
                )
            if cross_branch and not confirm_cross_branch:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "Cross-branch document copy requires explicit confirmation "
                        "(confirm_cross_branch=true)."
                    ),
                )
        else:
            # Target is Unfiled (NULL) or company-wide folder (branch_id IS NULL): preserve source branch_id
            dest_branch_id = doc.branch_id
            cross_branch = False

        cls._assert_branch_active(db, ctx.company_id, doc.branch_id, "copy documents")
        cls._assert_copyable_ocr_state(doc)

        with db.begin_nested():
            # Acquire Company FOR KEY SHARE before locking StorageObject so lock order matches
            # Company -> StorageObject used by reconcile_storage / purge (prevents AB-BA deadlock).
            db.query(Company.id).filter(Company.id == ctx.company_id).with_for_update(key_share=True).first()
            storage_obj = cls._resolve_and_verify_copyable_storage(db, doc)
            copied = cls._create_logical_document_copy(
                db,
                ctx,
                source_doc=doc,
                storage_obj=storage_obj,
                dest_branch_id=dest_branch_id,
                dest_folder_id=target_folder_id,
                new_filename=new_filename,
            )

        db.refresh(copied)
        return copied, cross_branch

    @classmethod
    def _collect_copy_lock_ids(
        cls,
        db: Session,
        company_id: int,
        folder_id: int,
        target_parent_id: Optional[int],
    ) -> List[int]:
        """Gather source subtree + destination parent & its ancestors in deterministic ID order."""
        return cls._collect_move_lock_ids(db, company_id, folder_id, target_parent_id)

    @classmethod
    def copy_folder(
        cls,
        db: Session,
        ctx: AuthContext,
        *,
        folder_id: int,
        target_parent_folder_id: Optional[int],
        new_name: Optional[str] = None,
        include_documents: bool = False,
        confirm_cross_branch: bool = False,
    ) -> Dict[str, Any]:
        if FOLDER_MANAGE not in ctx.permissions:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to manage folders.",
            )
        if include_documents and DOCUMENT_COPY not in ctx.permissions:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to copy documents.",
            )
        ctx.assert_active_company()

        src_folder: Optional[Folder] = None
        dest_parent: Optional[Folder] = None
        dest_branch_id: Optional[int] = None
        subtree_folders: List[Folder] = []
        subtree_ids: List[int] = []

        for _attempt in range(5):
            lock_ids = cls._collect_copy_lock_ids(db, ctx.company_id, folder_id, target_parent_folder_id)
            locked_nodes = (
                db.query(Folder)
                .populate_existing()
                .filter(Folder.company_id == ctx.company_id, Folder.id.in_(lock_ids))
                .order_by(Folder.id.asc())
                .with_for_update()
                .all()
            )
            locked_map: Dict[int, Folder] = {f.id: f for f in locked_nodes}

            raw_src = locked_map.get(folder_id)
            if not raw_src or raw_src.deleted_at is not None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Folder not found.")
            src_folder = cls._assert_readable(ctx, raw_src)

            if target_parent_folder_id is not None:
                raw_dest = locked_map.get(target_parent_folder_id)
                if not raw_dest or raw_dest.deleted_at is not None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Folder not found.")
                dest_parent = cls._assert_writable(ctx, raw_dest)
                dest_branch_id = dest_parent.branch_id
            else:
                dest_parent = None
                dest_branch_id = src_folder.branch_id
                cls._assert_target_branch_writable(db, ctx, dest_branch_id)

            live_subtree = cls._resolve_folder_subtree(db, ctx.company_id, src_folder.id)
            if not live_subtree:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Folder not found.")
            live_ids = [f.id for f in live_subtree]
            missing_locks = set(live_ids) - set(locked_map.keys())
            if missing_locks:
                # Subtree expanded concurrently before locks stabilized; rollback to preserve id ASC lock order
                db.rollback()
                continue

            valid_set = set(live_ids)
            subtree_folders = []
            for idx, node_stub in enumerate(live_subtree):
                locked_node = locked_map.get(node_stub.id)
                if not locked_node or locked_node.deleted_at is not None:
                    break
                if idx > 0 and locked_node.parent_folder_id not in valid_set:
                    break
                subtree_folders.append(locked_node)

            if len(subtree_folders) != len(live_ids) or subtree_folders[0].id != src_folder.id:
                db.rollback()
                continue

            subtree_ids = [f.id for f in subtree_folders]
            break
        else:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Folder hierarchy is being modified concurrently; please retry.",
            )

        assert src_folder is not None
        if dest_branch_id is not None:
            cls._assert_branch_active(db, ctx.company_id, dest_branch_id, "copy folders")

        # Branch Administrators are strictly restricted to same-branch copies within assigned scope
        is_enforced = getattr(ctx, "rbac_mode", "legacy") == "enforced"
        is_company_scope = ("document.view_company" in ctx.permissions) if is_enforced else ctx.is_global_admin
        if not is_company_scope:
            if src_folder.branch_id is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Only Company Administrators can copy company-wide folders.",
                )
            if dest_branch_id != src_folder.branch_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Permission denied: Branch Administrators cannot copy folders across branches.",
                )

        # Validate company-wide & cross-branch rules when copying documents
        cross_branch_reassigned = False
        if include_documents:
            if src_folder.branch_id is None and not is_company_scope:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Only Company Administrators can copy company-wide folders with documents.",
                )
            if dest_branch_id is not None and src_folder.branch_id != dest_branch_id:
                if not confirm_cross_branch:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            "Copying documents into a different branch requires explicit confirmation "
                            "(confirm_cross_branch=true)."
                        ),
                    )
                cross_branch_reassigned = True

        # Enforce destination depth bounds using freshly locked folders
        src_root_depth = int(src_folder.depth)
        max_rel_height = max((int(f.depth) - src_root_depth) for f in subtree_folders)
        dest_root_depth = (int(dest_parent.depth) + 1) if dest_parent else 1
        if dest_root_depth + max_rel_height > MAX_FOLDER_DEPTH:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Copy would exceed maximum folder depth of {MAX_FOLDER_DEPTH}.",
            )

        root_display_name = clean_folder_name(new_name) if new_name is not None else src_folder.name
        root_norm_name = normalize_folder_name(root_display_name)

        # Pre-check sibling name collision at destination root
        dup_query = db.query(Folder.id).filter(
            Folder.company_id == ctx.company_id,
            Folder.normalized_name == root_norm_name,
            Folder.deleted_at.is_(None),
        )
        dup_query = dup_query.filter(Folder.branch_id.is_(None)) if dest_branch_id is None else dup_query.filter(Folder.branch_id == dest_branch_id)
        dup_query = dup_query.filter(Folder.parent_folder_id.is_(None)) if target_parent_folder_id is None else dup_query.filter(Folder.parent_folder_id == target_parent_folder_id)
        if dup_query.first() is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A folder named '{root_display_name}' already exists in the destination.",
            )

        # Snapshot and lock documents in deterministic ID order when include_documents=True
        skipped_trashed_count = 0
        source_docs: List[Document] = []
        storage_by_doc_id: Dict[int, StorageObject] = {}
        if include_documents:
            _excluded_perm_statuses = ("pending_delete", "deleting", "delete_failed", "purged")
            locked_docs = (
                db.query(Document)
                .populate_existing()
                .filter(
                    Document.company_id == ctx.company_id,
                    Document.folder_id.in_(subtree_ids),
                    Document.purged_at.is_(None),
                )
                .order_by(Document.id.asc())
                .with_for_update()
                .all()
            )
            active_docs = [
                d for d in locked_docs
                if d.deleted_at is None and d.permanent_delete_status not in _excluded_perm_statuses
            ]
            skipped_trashed_count = len(locked_docs) - len(active_docs)

            if active_docs:
                active_ids = [d.id for d in active_docs]
                permitted_ids = {
                    row[0]
                    for row in (
                        DocumentAccessPolicy.apply_query_scope(
                            ctx,
                            db.query(Document.id),
                            Document,
                            include_deleted=False,
                        )
                        .filter(Document.id.in_(active_ids))
                        .all()
                    )
                }
                if len(permitted_ids) != len(active_ids):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Folder contains documents outside your permitted access scope.",
                    )
                if len(active_docs) > MAX_SYNC_COPY_DOCUMENTS:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"Synchronous folder copy is limited to {MAX_SYNC_COPY_DOCUMENTS} documents "
                            f"(folder subtree contains {len(active_docs)} active documents)."
                        ),
                    )

                checked_branches: Set[int] = set()
                if active_docs:
                    db.query(Company.id).filter(Company.id == ctx.company_id).with_for_update(key_share=True).first()
                for sdoc in active_docs:
                    target_doc_branch = dest_branch_id if dest_branch_id is not None else sdoc.branch_id
                    if target_doc_branch not in checked_branches:
                        cls._assert_branch_active(db, ctx.company_id, target_doc_branch, "copy documents")
                        checked_branches.add(target_doc_branch)
                    cls._assert_copyable_ocr_state(sdoc)
                    storage_by_doc_id[sdoc.id] = cls._resolve_and_verify_copyable_storage(db, sdoc)
            source_docs = active_docs

        # Transactional savepoint guarantees zero partial folders, documents, or StorageObjectReferences on failure
        copied_folders: List[Folder] = []
        copied_docs: List[Document] = []
        folder_id_map: Dict[int, int] = {}

        try:
            with db.begin_nested():
                for idx, sf in enumerate(subtree_folders):
                    is_root = (idx == 0)
                    parent_id = target_parent_folder_id if is_root else folder_id_map[sf.parent_folder_id]
                    name_val = root_display_name if is_root else sf.name
                    norm_val = normalize_folder_name(name_val)
                    depth_val = dest_root_depth + (int(sf.depth) - src_root_depth)

                    nf = Folder(
                        company_id=ctx.company_id,
                        branch_id=dest_branch_id,
                        parent_folder_id=parent_id,
                        name=name_val,
                        normalized_name=norm_val,
                        description=sf.description,
                        depth=depth_val,
                        created_by=ctx.user_id,
                        updated_by=ctx.user_id,
                    )
                    db.add(nf)
                    db.flush()
                    folder_id_map[sf.id] = nf.id
                    copied_folders.append(nf)

                if include_documents:
                    for sdoc in source_docs:
                        new_folder_id = folder_id_map[sdoc.folder_id]
                        new_branch_id = dest_branch_id if dest_branch_id is not None else sdoc.branch_id
                        cdoc = cls._create_logical_document_copy(
                            db,
                            ctx,
                            source_doc=sdoc,
                            storage_obj=storage_by_doc_id[sdoc.id],
                            dest_branch_id=new_branch_id,
                            dest_folder_id=new_folder_id,
                        )
                        copied_docs.append(cdoc)
        except IntegrityError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A folder named '{root_display_name}' already exists in the destination.",
            ) from exc
        except DBAPIError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Folder copy aborted due to database constraint violation.",
            ) from exc

        root_copied = copied_folders[0]
        db.refresh(root_copied)
        serialized_root = cls._serialize_folders(db, ctx, [root_copied], include_counts=True)[0]
        return {
            "root_folder": serialized_root,
            "folders_copied": len(copied_folders),
            "documents_copied": len(copied_docs),
            "skipped_trashed_count": skipped_trashed_count,
            "cross_branch_reassigned": cross_branch_reassigned,
            "copied_folder_ids": [f.id for f in copied_folders],
            "copied_document_ids": [d.id for d in copied_docs],
        }
