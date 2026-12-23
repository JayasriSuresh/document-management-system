"""
Module 4 – Route-Level Permission Declarations & FastAPI Dependencies.

Provides:
  - require_permission(permission: str) -> FastAPI Dependency
  - @requires(permission: str)          -> Endpoint Decorator
"""

import functools
import inspect
from typing import Any, Callable, Optional, Sequence, Union

import jwt
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.auth.authorization import can
from app.auth.permissions import is_valid_permission
from app.config import settings
from app.context import (
    AuthContext,
    MasterAdminContext,
    _build_auth_context,
    _build_master_admin_context,
)
from app.database import get_db


class PermissionChecker:
    """FastAPI dependency callable enforcing one or more declared permissions (any-of)."""

    def __init__(self, permission: Union[str, Sequence[str]]):
        if isinstance(permission, str):
            perms = (permission,)
        else:
            perms = tuple(permission)
        if not perms:
            raise ValueError("At least one permission identifier must be provided")
        for p in perms:
            if not is_valid_permission(p):
                raise ValueError(f"Unknown permission identifier: '{p}'")
        self.permissions = perms
        self.permission = perms[0]
        self.__required_permission__ = perms[0]

    def __call__(
        self,
        request: Request,
        db: Session = Depends(get_db),
    ) -> Union[AuthContext, MasterAdminContext]:
        # Accept token from Authorization: Bearer <token> or ?token=<token>
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
        else:
            token = request.query_params.get("token")

        if not token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Not authenticated",
                headers={"WWW-Authenticate": "Bearer"},
            )

        ctx: Optional[Union[AuthContext, MasterAdminContext]] = None

        # Inspect unverified token payload to route to the appropriate context builder
        try:
            unverified = jwt.decode(token, options={"verify_signature": False, "verify_aud": False})
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Could not validate credentials",
                headers={"WWW-Authenticate": "Bearer"},
            )

        is_platform = (
            unverified.get("aud") == settings.JWT_AUDIENCE_PLATFORM
            or unverified.get("identity_type") == "master_admin"
            or bool(unverified.get("master_admin_id"))
        )

        if is_platform:
            # Allow Master Admins to access security, platform management, and MFA setup
            allow_unenrolled = any(
                p in ("platform.manage", "mfa.manage_platform")
                for p in self.permissions
            )
            ctx = _build_master_admin_context(token, db, allow_unenrolled_mfa=allow_unenrolled)
        else:
            ctx = _build_auth_context(token, db)

        mode = getattr(ctx, "rbac_mode", "legacy") if isinstance(ctx, AuthContext) else "legacy"
        allowed = any(can(ctx, p) for p in self.permissions)

        if isinstance(ctx, AuthContext) and mode == "shadow":
            from app.auth.dynamic_rbac import run_shadow_comparison
            run_shadow_comparison(
                db,
                company_id=ctx.company_id,
                user_id=ctx.user_id,
                permission_code=self.permission,
                legacy_allowed=allowed,
                requested_branch_id=getattr(ctx, "branch_id", None),
            )

        if not allowed:
            role_hint = "Staff cannot delete documents. " if (getattr(ctx, "is_staff", False) and self.permission == "document.delete") else ""
            if len(self.permissions) > 1:
                req_str = "' or '".join(self.permissions)
                detail = f"{role_hint}Permission denied: Missing required permission ('{req_str}')"
            else:
                detail = f"{role_hint}Permission denied: Missing required permission '{self.permission}'"
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=detail,
            )

        return ctx


def require_permission(permission: str) -> PermissionChecker:
    """FastAPI dependency factory enforcing that the caller possesses the specified permission."""
    return PermissionChecker(permission)


def require_any_permission(*permissions: str) -> PermissionChecker:
    """FastAPI dependency factory enforcing that the caller possesses any of the specified permissions."""
    return PermissionChecker(permissions)


def requires(permission: str) -> Callable:
    """
    Decorator for FastAPI route handlers that declares the required permission on the function.
    Can be used alongside or in addition to require_permission dependency.
    """
    if not is_valid_permission(permission):
        raise ValueError(f"Unknown permission identifier: '{permission}'")

    def decorator(func: Callable) -> Callable:
        setattr(func, "__required_permission__", permission)
        return func

    return decorator
