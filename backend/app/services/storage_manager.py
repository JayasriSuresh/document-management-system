"""
Centralized Storage Management & Quota Accounting Engine.

Provides a single authoritative service (`StorageManager`) for:
  - Tenant-isolated physical storage registration (`owner_key` + composite FK)
  - Crash-recoverable reservation -> staging -> atomic promotion -> ledger accounting
  - Quota enforcement (blocking over-quota writes while permitting delete/restore/admin)
  - Soft-delete retention scheduling & 30-day Trash purging
  - Multi-step idempotent permanent deletion with shared-reference & retention guards
  - Onboarding pre-approval storage & audited post-approval company transfer
  - Legacy multi-root backfill, reconciliation, missing-file reverse recovery,
    and verified legacy replica cleanup.
"""

import logging
import os
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import HTTPException, status
from sqlalchemy import String, and_, cast, func, or_, text
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    Company,
    CompanyOnboarding,
    CompanyStatus,
    Document,
    Invoice,
    OutboundSalesInvoice,
    PlatformSetting,
    SalesInvoiceSignature,
    StorageLedger,
    StorageObject,
    StorageObjectReference,
    StorageObjectReplica,
    StorageReconciliationItem,
    StorageReconciliationRun,
    StorageReservation,
    SupplierInvoiceCopy,
    TemporarySignatureUpload,
)
from app.storage import (
    LocalStorageAdapter,
    S3StorageAdapter,
    StorageAdapter,
    StorageNotFoundError,
    compute_sha256_bytes,
    compute_sha256_file,
    get_legacy_onboarding_adapters,
    get_legacy_storage_adapters,
    get_onboarding_storage_adapter,
    get_storage_adapter,
)

logger = logging.getLogger("dms.storage_manager")

ACTIVE_QUOTA_OBJECT_STATUSES = (
    "active",
    "soft_deleted",
    "pending_delete",
    "deleting",
    "delete_failed",
)

DELETING_OBJECT_STATUSES = (
    "pending_delete",
    "deleting",
    "delete_failed",
    "purged",
)


# ── Domain & HTTP Exceptions ─────────────────────────────────────────────────

class StorageQuotaExceededError(HTTPException):
    def __init__(
        self,
        *,
        company_id: int,
        used_bytes: int,
        reserved_bytes: int,
        limit_bytes: int,
        required_bytes: int,
    ):
        effective_used = used_bytes + reserved_bytes
        available = max(0, limit_bytes - effective_used)
        over_quota = effective_used > limit_bytes
        self.quota_info = {
            "error_code": "STORAGE_QUOTA_EXCEEDED",
            "message": (
                f"Company storage quota exceeded. Available: {available} bytes, "
                f"required: {required_bytes} bytes (limit: {limit_bytes} bytes)."
            ),
            "company_id": company_id,
            "used_bytes": used_bytes,
            "reserved_bytes": reserved_bytes,
            "effective_used_bytes": effective_used,
            "limit_bytes": limit_bytes,
            "required_bytes": required_bytes,
            "available_bytes": available,
            "over_quota": over_quota,
        }
        super().__init__(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=self.quota_info["message"],
            headers={
                "X-Error-Code": "STORAGE_QUOTA_EXCEEDED",
                "X-Storage-Used-Bytes": str(used_bytes),
                "X-Storage-Reserved-Bytes": str(reserved_bytes),
                "X-Storage-Limit-Bytes": str(limit_bytes),
                "X-Storage-Available-Bytes": str(available),
            },
        )


class StorageTenantIsolationError(HTTPException):
    def __init__(self, detail: str = "Cross-company storage object access denied"):
        super().__init__(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


class ImmutableRetentionProtectedError(HTTPException):
    def __init__(self, detail: str = "Retention-protected statutory invoice/signature cannot be permanently deleted"):
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": "IMMUTABLE_INVOICE_PROTECTED", "message": detail},
        )


class StorageReservationExpiredError(HTTPException):
    def __init__(self, detail: str = "Upload storage reservation expired or invalid"):
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": "STORAGE_RESERVATION_EXPIRED", "message": detail},
        )


class StorageIntegrityError(HTTPException):
    def __init__(self, detail: str = "Restored file failed integrity verification"):
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": "STORAGE_INTEGRITY_MISMATCH", "message": detail},
        )


# ── Helpers ───────────────────────────────────────────────────────────────────

def build_owner_key(ownership_scope: str, owner_id: Optional[int] = None) -> str:
    if ownership_scope == "company":
        if owner_id is None:
            raise ValueError("company ownership_scope requires company_id")
        return f"company:{int(owner_id)}"
    if ownership_scope == "onboarding":
        if owner_id is None:
            raise ValueError("onboarding ownership_scope requires onboarding_id")
        return f"onboarding:{int(owner_id)}"
    if ownership_scope == "platform":
        return "platform"
    raise ValueError(f"Unsupported ownership_scope: {ownership_scope}")


def _extract_logo_storage_key(logo_url: Optional[str]) -> Optional[str]:
    if not logo_url:
        return None
    if logo_url.startswith("company_logos/"):
        return logo_url
    if "/api/company/" in logo_url and "/logo" in logo_url:
        # Logo route serves company_logos/{company_id}_logo*
        return None
    return logo_url


def _record_ledger_idempotent(
    db: Session,
    *,
    company_id: int,
    event_type: str,
    delta_bytes: int,
    balance_after_bytes: int,
    idempotency_key: str,
    storage_object_id: Optional[int] = None,
    reservation_id: Optional[int] = None,
    actor_type: Optional[str] = None,
    actor_id: Optional[int] = None,
    description: Optional[str] = None,
    metadata_json: Optional[Dict[str, Any]] = None,
) -> Optional[StorageLedger]:
    existing = db.query(StorageLedger).filter(StorageLedger.idempotency_key == idempotency_key).first()
    if existing:
        return None
    entry = StorageLedger(
        company_id=company_id,
        storage_object_id=storage_object_id,
        reservation_id=reservation_id,
        event_type=event_type,
        delta_bytes=int(delta_bytes),
        balance_after_bytes=int(balance_after_bytes),
        idempotency_key=idempotency_key,
        actor_type=actor_type,
        actor_id=actor_id,
        description=description,
        metadata_json=metadata_json,
    )
    db.add(entry)
    db.flush()
    return entry


class StorageManager:
    """Authoritative service encapsulating storage accounting, lifecycle, and recovery."""

    # ── Settings & Modes ──────────────────────────────────────────────────────

    @staticmethod
    def get_trash_retention_days(db: Session) -> int:
        row = db.query(PlatformSetting).filter(PlatformSetting.key == "system_defaults").first()
        if row and isinstance(row.value, dict):
            days = row.value.get("trash_retention_days")
            if isinstance(days, int) and days >= 1:
                return days
        return settings.DEFAULT_TRASH_RETENTION_DAYS

    @staticmethod
    def get_architecture_mode(db: Session) -> str:
        row = db.query(PlatformSetting).filter(PlatformSetting.key == "storage_architecture_mode").first()
        if row and isinstance(row.value, dict):
            return row.value.get("mode") or "legacy"
        return "legacy"

    @staticmethod
    def set_architecture_mode(db: Session, mode: str) -> None:
        if mode not in ("legacy", "backfilled", "active"):
            raise ValueError(f"Invalid architecture mode: {mode}")
        row = db.query(PlatformSetting).filter(PlatformSetting.key == "storage_architecture_mode").first()
        payload = {
            "mode": mode,
            "activated_at": datetime.utcnow().isoformat() if mode == "active" else None,
        }
        if row:
            row.value = payload
            row.updated_at = datetime.utcnow()
        else:
            db.add(PlatformSetting(key="storage_architecture_mode", value=payload))
        db.flush()

    # ── Read Helpers (Canonical + Legacy Fallbacks) ───────────────────────────

    @staticmethod
    def get_active_write_adapter(db: Optional[Session]) -> StorageAdapter:
        """Return the configured active write adapter ('local' or 's3') for new objects."""
        from app.services.platform_storage_service import PlatformStorageService

        return PlatformStorageService.get_active_write_adapter(db)

    @staticmethod
    def _adapter_backend_name(adapter: StorageAdapter, ownership_scope: str = "company") -> str:
        if isinstance(adapter, S3StorageAdapter):
            return "s3"
        return "local_onboarding" if ownership_scope == "onboarding" else "local"

    @staticmethod
    def resolve_readable_adapter(
        storage_key: str,
        *,
        db: Optional[Session] = None,
        onboarding: bool = False,
    ) -> Tuple[StorageAdapter, str]:
        """
        Resolve which storage adapter currently has `storage_key`.
        Checks recorded StorageObject backend first (supporting mixed S3 + local),
        then canonical root, registered replicas, and legacy directories.
        """
        if onboarding:
            primary = get_onboarding_storage_adapter()
            if primary.exists(storage_key):
                return primary, storage_key
            for leg in get_legacy_onboarding_adapters():
                if leg.exists(storage_key):
                    return leg, storage_key
            return primary, storage_key

        if db is not None and storage_key:
            obj = (
                db.query(StorageObject)
                .filter(StorageObject.storage_key == storage_key, StorageObject.status != "purged")
                .order_by(StorageObject.id.desc())
                .first()
            )
            if obj and obj.storage_backend == "s3":
                from app.services.platform_storage_service import PlatformStorageService

                s3_adp = PlatformStorageService.get_s3_adapter_if_configured(db)
                if s3_adp is not None:
                    return s3_adp, storage_key

        primary = get_storage_adapter()
        if primary.exists(storage_key):
            return primary, storage_key

        if db is not None:
            obj = (
                db.query(StorageObject)
                .filter(StorageObject.storage_key == storage_key, StorageObject.status != "purged")
                .first()
            )
            if obj:
                for rep in (
                    db.query(StorageObjectReplica)
                    .filter(
                        StorageObjectReplica.storage_object_id == obj.id,
                        StorageObjectReplica.status.in_(("active", "pending_cleanup")),
                    )
                    .all()
                ):
                    if rep.storage_backend == "s3":
                        from app.services.platform_storage_service import PlatformStorageService

                        s3_adp = PlatformStorageService.get_s3_adapter_if_configured(db)
                        if s3_adp is not None:
                            return s3_adp, rep.storage_key
                    elif rep.canonical_path and os.path.isfile(rep.canonical_path):
                        return LocalStorageAdapter(rep.root_path), rep.storage_key

        for leg in get_legacy_storage_adapters():
            if leg.exists(storage_key):
                return leg, storage_key

        return primary, storage_key

    @staticmethod
    def resolve_document_adapter(db: Optional[Session], doc: Document) -> Tuple[StorageAdapter, str]:
        """Resolve adapter & key for a Document (supports S3, local, shared-object references, and legacy roots)."""
        if db is not None:
            ref = (
                db.query(StorageObjectReference)
                .filter(
                    StorageObjectReference.company_id == doc.company_id,
                    StorageObjectReference.entity_type == "document",
                    StorageObjectReference.entity_id == str(doc.id),
                    StorageObjectReference.lifecycle_state != "purged",
                )
                .order_by(StorageObjectReference.id.desc())
                .first()
            )
            if ref and ref.storage_object and ref.storage_object.status != "purged":
                return StorageManager.resolve_readable_adapter(ref.storage_object.storage_key, db=db)

        primary = get_storage_adapter()
        if doc.storage_key and primary.exists(doc.storage_key):
            return primary, doc.storage_key

        return StorageManager.resolve_readable_adapter(doc.storage_key, db=db)

    @staticmethod
    def get_document_main_storage_object_id(db: Session, doc: Document) -> Optional[int]:
        """Return active/soft-deleted/pending StorageObject id referenced as primary doc asset."""
        ref = (
            db.query(StorageObjectReference)
            .filter(
                StorageObjectReference.company_id == doc.company_id,
                StorageObjectReference.entity_type == "document",
                StorageObjectReference.entity_id == str(doc.id),
                StorageObjectReference.lifecycle_state != "purged",
            )
            .order_by(StorageObjectReference.id.desc())
            .first()
        )
        if not ref:
            return None
        obj = db.query(StorageObject).filter(StorageObject.id == ref.storage_object_id).first()
        if not obj or obj.status == "purged":
            return None
        return obj.id

    @staticmethod
    def has_valid_main_storage(db: Session, doc: Document) -> Tuple[bool, Optional[str], int]:
        """
        Validate whether a document's required main storage reference and physical
        backing file are intact and available for read/restore.
        Returns `(is_valid, reason, suggested_http_status)`.
        """
        if getattr(doc, "storage_status", "active") == "automatically_deleted":
            return (
                False,
                getattr(doc, "storage_deletion_reason", None)
                or "This file was automatically deleted due to document retention policy.",
                status.HTTP_410_GONE,
            )
        if getattr(doc, "purged_at", None) is not None or getattr(doc, "permanent_delete_status", None) in ("deleting", "purged"):
            return False, "Document has been permanently deleted and cannot be restored", status.HTTP_404_NOT_FOUND

        refs = (
            db.query(StorageObjectReference)
            .filter(
                StorageObjectReference.company_id == doc.company_id,
                StorageObjectReference.entity_type == "document",
                StorageObjectReference.entity_id == str(doc.id),
            )
            .all()
        )
        if refs:
            non_purged = [r for r in refs if r.lifecycle_state != "purged"]
            if not non_purged:
                return False, "Cannot restore document: main storage reference has been permanently purged.", status.HTTP_409_CONFLICT
            active_ref = non_purged[-1]
            obj = db.query(StorageObject).filter(StorageObject.id == active_ref.storage_object_id).first()
            if not obj or obj.status in ("deleting", "purged"):
                return False, "Cannot restore document: main storage object has been purged or is undergoing deletion.", status.HTTP_409_CONFLICT
            adp, resolved_key = StorageManager.resolve_readable_adapter(obj.storage_key, db=db)
            if not adp.exists(resolved_key):
                return False, "Original file is missing from storage and cannot be restored.", status.HTTP_400_BAD_REQUEST
            return True, None, status.HTTP_200_OK

        # Legacy document with zero StorageObjectReference rows: validate disk file
        if not doc.storage_key:
            return False, "Original file is missing from storage and cannot be restored.", status.HTTP_400_BAD_REQUEST
        adp, resolved_key = StorageManager.resolve_document_adapter(db, doc)
        if not adp.exists(resolved_key):
            return False, "Original file is missing from storage and cannot be restored.", status.HTTP_400_BAD_REQUEST
        return True, None, status.HTTP_200_OK

    @staticmethod
    def is_registered_main_storage_unavailable(db: Session, doc: Document) -> bool:
        """
        Return True when a document has a registered StorageObjectReference that is purged
        or physically missing/deleting, or when permanent_delete_status indicates deletion/failure.
        Preserves compatibility for synthetic test documents created without storage registration.
        """
        if getattr(doc, "storage_status", "active") == "automatically_deleted":
            return False
        if getattr(doc, "purged_at", None) is not None:
            return True
        if getattr(doc, "permanent_delete_status", None) in ("pending_delete", "deleting", "delete_failed", "purged"):
            return True
        has_any_ref = (
            db.query(StorageObjectReference.id)
            .filter(
                StorageObjectReference.company_id == doc.company_id,
                StorageObjectReference.entity_type == "document",
                StorageObjectReference.entity_id == str(doc.id),
            )
            .first()
            is not None
        )
        if not has_any_ref:
            return False
        ok, _, _ = StorageManager.has_valid_main_storage(db, doc)
        return not ok

    # ── Quota Telemetry & Summaries ───────────────────────────────────────────

    @staticmethod
    def get_company_storage_summary(db: Session, company_id: int) -> Dict[str, Any]:
        company = db.query(Company).filter(Company.id == company_id).first()
        if not company:
            raise HTTPException(status_code=404, detail="Company not found")

        used_bytes = int(company.storage_used_bytes or 0)
        reserved_bytes = int(company.storage_reserved_bytes or 0)
        limit_bytes = int(company.storage_limit_bytes or 0)
        effective_used = used_bytes + reserved_bytes
        remaining_bytes = max(0, limit_bytes - effective_used)
        over_quota = effective_used > limit_bytes
        overage_bytes = max(0, effective_used - limit_bytes)
        warning_pct = int(company.storage_warning_threshold_pct or 90)
        usage_pct = round((effective_used / limit_bytes) * 100, 2) if limit_bytes > 0 else (100.0 if effective_used > 0 else 0.0)
        is_warning = usage_pct >= warning_pct

        # Category & status breakdown from authoritative storage_objects
        rows = (
            db.query(
                StorageObject.category,
                StorageObject.status,
                StorageObject.is_retention_protected,
                func.coalesce(func.sum(StorageObject.size_bytes), 0),
                func.count(StorageObject.id),
            )
            .filter(
                StorageObject.ownership_scope == "company",
                StorageObject.company_id == company_id,
                StorageObject.status != "purged",
            )
            .group_by(
                StorageObject.category,
                StorageObject.status,
                StorageObject.is_retention_protected,
            )
            .all()
        )

        category_breakdown: Dict[str, Dict[str, Any]] = {}
        active_bytes = 0
        soft_deleted_bytes = 0
        protected_bytes = 0
        temporary_bytes = 0
        missing_count = 0
        delete_failed_count = 0

        for cat, st, protected, total_b, cnt in rows:
            b = int(total_b or 0)
            c = int(cnt or 0)
            if st == "missing":
                missing_count += c
            if st == "delete_failed":
                delete_failed_count += c

            if cat == "temporary":
                if st in ("active", "soft_deleted"):
                    temporary_bytes += b
                continue

            if st in ACTIVE_QUOTA_OBJECT_STATUSES:
                entry = category_breakdown.setdefault(cat, {"bytes": 0, "count": 0})
                entry["bytes"] += b
                entry["count"] += c
                if st == "soft_deleted":
                    soft_deleted_bytes += b
                else:
                    active_bytes += b
                if protected:
                    protected_bytes += b

        # Physical storage footprint across replicas (canonical + legacy mirrors + temp)
        rep_row = (
            db.query(
                func.coalesce(func.sum(StorageObjectReplica.size_bytes), 0),
                func.count(StorageObjectReplica.id),
            )
            .join(StorageObject, StorageObject.id == StorageObjectReplica.storage_object_id)
            .filter(
                StorageObject.ownership_scope == "company",
                StorageObject.company_id == company_id,
                StorageObjectReplica.status.in_(("active", "pending_cleanup")),
            )
            .first()
        )
        physical_bytes = int(rep_row[0] or 0) if rep_row else 0
        replica_count = int(rep_row[1] or 0) if rep_row else 0

        # Active staging/uncommitted reservations also add physical overhead if written
        if physical_bytes == 0 and used_bytes > 0 and not rows:
            # Before first backfill completes, show legacy fallback gracefully
            physical_bytes = used_bytes

        return {
            "company_id": company_id,
            "used_bytes": used_bytes,
            "reserved_bytes": reserved_bytes,
            "effective_used_bytes": effective_used,
            "limit_bytes": limit_bytes,
            "remaining_bytes": remaining_bytes,
            "usage_pct": min(usage_pct, 999.9) if usage_pct > 0 else 0.0,
            "warning_threshold_pct": warning_pct,
            "is_warning": is_warning,
            "is_over_quota": over_quota,
            "overage_bytes": overage_bytes,
            "active_bytes": active_bytes,
            "soft_deleted_bytes": soft_deleted_bytes,
            "protected_bytes": protected_bytes,
            "physical_bytes": physical_bytes,
            "temporary_bytes": temporary_bytes,
            "replica_count": replica_count,
            "missing_object_count": missing_count,
            "delete_failed_count": delete_failed_count,
            "trash_retention_days": StorageManager.get_trash_retention_days(db),
            "category_breakdown": category_breakdown,
        }

    # ── Crash-Recoverable Reservations & Finalization ─────────────────────────

    @staticmethod
    def reserve_bytes(
        db: Session,
        *,
        company_id: int,
        user_id: Optional[int],
        category: str,
        estimated_bytes: int,
        filename: str = "upload.bin",
        target_storage_key: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        ttl_seconds: Optional[int] = None,
        allow_over_quota: bool = False,
    ) -> StorageReservation:
        """
        TX1: Lock Company FOR UPDATE, verify available quota, reserve bytes,
        and bind a deterministic staging key.
        """
        if estimated_bytes < 0:
            raise ValueError("estimated_bytes must be non-negative")

        if idempotency_key:
            existing = (
                db.query(StorageReservation)
                .filter(StorageReservation.idempotency_key == idempotency_key)
                .first()
            )
            if existing and existing.status == "reserved":
                return existing

        company = (
            db.query(Company)
            .filter(Company.id == company_id)
            .with_for_update()
            .first()
        )
        if not company:
            raise HTTPException(status_code=404, detail="Company not found")

        used = int(company.storage_used_bytes or 0)
        reserved = int(company.storage_reserved_bytes or 0)
        limit = int(company.storage_limit_bytes or 0)

        if not allow_over_quota and (used + reserved + estimated_bytes) > limit:
            raise StorageQuotaExceededError(
                company_id=company_id,
                used_bytes=used,
                reserved_bytes=reserved,
                limit_bytes=limit,
                required_bytes=estimated_bytes,
            )

        token = uuid.uuid4().hex
        safe_name = os.path.basename(filename or "payload.bin")[:120] or "payload.bin"
        staged_key = f"staging/{company_id}/{token}/{safe_name}"
        ttl = ttl_seconds or settings.STORAGE_RESERVATION_TTL_SECONDS

        company.storage_reserved_bytes = reserved + estimated_bytes
        res = StorageReservation(
            reservation_token=token,
            company_id=company_id,
            user_id=user_id,
            category=category,
            staged_storage_key=staged_key,
            target_storage_key=target_storage_key,
            reserved_bytes=estimated_bytes,
            status="reserved",
            idempotency_key=idempotency_key,
            expires_at=datetime.utcnow() + timedelta(seconds=ttl),
        )
        db.add(res)
        db.flush()
        return res

    @staticmethod
    def write_staged_bytes(
        reservation: StorageReservation,
        data: bytes,
        adapter: Optional[StorageAdapter] = None,
        db: Optional[Session] = None,
    ) -> Dict[str, Any]:
        """Write payload to the reservation's staging key and verify byte size + sha256."""
        if adapter is not None:
            adp = adapter
        elif db is not None:
            adp = StorageManager.get_active_write_adapter(db)
        else:
            from app.database import SessionLocal
            session = SessionLocal()
            try:
                adp = StorageManager.get_active_write_adapter(session)
            finally:
                session.close()
        if adp is None:
            raise RuntimeError("No active storage adapter available for staged write.")
        adp.save(reservation.staged_storage_key, data)
        return {
            "staged_storage_key": reservation.staged_storage_key,
            "actual_bytes": len(data),
            "sha256": compute_sha256_bytes(data),
        }

    @staticmethod
    def finalize_reservation_and_promote(
        db: Session,
        *,
        reservation_id: int,
        target_storage_key: str,
        category: str,
        ownership_scope: str = "company",
        company_id: Optional[int] = None,
        branch_id: Optional[int] = None,
        entity_type: Optional[str] = None,
        entity_id: Optional[str] = None,
        reference_role: str = "primary",
        original_filename: Optional[str] = None,
        mime_type: Optional[str] = None,
        counts_toward_quota: bool = True,
        is_retention_protected: bool = False,
        retention_reason: Optional[str] = None,
        actor_type: str = "user",
        actor_id: Optional[int] = None,
        allow_over_quota: bool = False,
        adapter: Optional[StorageAdapter] = None,
    ) -> Tuple[StorageObject, Optional[StorageObjectReference]]:
        """
        Promote staged file -> target_storage_key, then atomically lock Company -> Reservation,
        commit StorageObject + Replica + Reference + StorageLedger and release reserved_bytes.
        """
        adp = adapter or StorageManager.get_active_write_adapter(db)

        # Lock Company -> Reservation FIRST if possible? Wait: promote touches disk, so we promote
        # ONLY if reservation is still active; check quickly or lock before DB mutations:
        res_pre = db.query(StorageReservation).filter(StorageReservation.id == reservation_id).first()
        if not res_pre:
            raise StorageReservationExpiredError("Reservation not found")
        if res_pre.status == "finalized" and res_pre.storage_object_id:
            obj = db.query(StorageObject).filter(StorageObject.id == res_pre.storage_object_id).first()
            ref = None
            if obj and entity_type and entity_id is not None:
                ref = (
                    db.query(StorageObjectReference)
                    .filter(
                        StorageObjectReference.storage_object_id == obj.id,
                        StorageObjectReference.entity_type == entity_type,
                        StorageObjectReference.entity_id == str(entity_id),
                        StorageObjectReference.lifecycle_state != "purged",
                    )
                    .first()
                )
            return obj, ref
        if res_pre.status in ("expired", "released"):
            raise StorageReservationExpiredError(f"Reservation already {res_pre.status}")

        # Promote staged -> target (or inspect target if already promoted during retry)
        if adp.exists(res_pre.staged_storage_key):
            adp.promote(res_pre.staged_storage_key, target_storage_key)
        elif not adp.exists(target_storage_key):
            raise StorageNotFoundError(f"Staged file '{res_pre.staged_storage_key}' missing before finalization")

        disk_info = adp.stat_and_hash(target_storage_key)
        actual_bytes = int(disk_info["size_bytes"])
        file_sha = disk_info["sha256"]
        backend_name = StorageManager._adapter_backend_name(adp, ownership_scope)
        if isinstance(adp, S3StorageAdapter):
            canonical_path = adp.canonical_uri(target_storage_key)
            root_path = adp.root_uri
        else:
            canonical_path = disk_info.get("canonical_path") or os.path.abspath(
                os.path.join(getattr(adp, "root_path", settings.STORAGE_PATH), target_storage_key)
            )
            root_path = os.path.abspath(getattr(adp, "root_path", settings.STORAGE_PATH))

        cid = company_id if ownership_scope == "company" else res_pre.company_id

        # Consistent Lock Order: Company -> StorageReservation -> StorageObject
        company = (
            db.query(Company)
            .filter(Company.id == res_pre.company_id)
            .with_for_update()
            .first()
        )
        res = (
            db.query(StorageReservation)
            .filter(StorageReservation.id == reservation_id)
            .with_for_update()
            .first()
        )
        if not res or res.status != "reserved":
            # Cleanup uncommitted target file only if no committed StorageObject owns it
            existing_owner = (
                db.query(StorageObject)
                .filter(StorageObject.storage_key == target_storage_key, StorageObject.status != "purged")
                .first()
            )
            if not existing_owner:
                adp.delete(target_storage_key)
            raise StorageReservationExpiredError("Reservation is no longer active")

        extra_bytes = actual_bytes - int(res.reserved_bytes)
        if (
            counts_toward_quota
            and not allow_over_quota
            and extra_bytes > 0
            and (int(company.storage_used_bytes) + int(company.storage_reserved_bytes) + extra_bytes) > int(company.storage_limit_bytes)
        ):
            adp.delete(target_storage_key)
            company.storage_reserved_bytes = max(0, int(company.storage_reserved_bytes) - int(res.reserved_bytes))
            res.status = "released"
            res.released_at = datetime.utcnow()
            res.error_message = "Actual file size exceeded available quota"
            db.flush()
            raise StorageQuotaExceededError(
                company_id=company.id,
                used_bytes=int(company.storage_used_bytes),
                reserved_bytes=int(company.storage_reserved_bytes),
                limit_bytes=int(company.storage_limit_bytes),
                required_bytes=actual_bytes,
            )

        owner_key = build_owner_key(ownership_scope, cid if ownership_scope == "company" else None)

        obj = StorageObject(
            ownership_scope=ownership_scope,
            company_id=cid if ownership_scope == "company" else None,
            owner_key=owner_key,
            branch_id=branch_id,
            storage_backend=backend_name,
            storage_key=target_storage_key,
            canonical_path=canonical_path,
            category=category,
            counts_toward_quota=counts_toward_quota,
            is_retention_protected=is_retention_protected,
            retention_reason=retention_reason,
            original_filename=original_filename,
            stored_filename=os.path.basename(target_storage_key),
            mime_type=mime_type,
            size_bytes=actual_bytes,
            expected_size_bytes=actual_bytes,
            sha256=file_sha,
            status="active",
        )
        db.add(obj)
        db.flush()

        replica = StorageObjectReplica(
            storage_object_id=obj.id,
            storage_backend=backend_name,
            root_path=root_path,
            storage_key=target_storage_key,
            canonical_path=canonical_path,
            is_primary=True,
            size_bytes=actual_bytes,
            sha256=file_sha,
            status="active",
            verified_at=datetime.utcnow(),
        )
        db.add(replica)

        ref = None
        if entity_type and entity_id is not None:
            ref = StorageObjectReference(
                storage_object_id=obj.id,
                ownership_scope=ownership_scope,
                company_id=cid if ownership_scope == "company" else None,
                owner_key=owner_key,
                entity_type=entity_type,
                entity_id=str(entity_id),
                reference_role=reference_role,
                lifecycle_state="active",
                is_retention_protected=is_retention_protected,
            )
            db.add(ref)

        company.storage_reserved_bytes = max(0, int(company.storage_reserved_bytes) - int(res.reserved_bytes))
        charged = actual_bytes if counts_toward_quota else 0
        if charged > 0:
            company.storage_used_bytes = int(company.storage_used_bytes) + charged

        res.status = "finalized"
        res.actual_bytes = actual_bytes
        res.target_storage_key = target_storage_key
        res.storage_object_id = obj.id
        res.finalized_at = datetime.utcnow()
        db.flush()

        _record_ledger_idempotent(
            db,
            company_id=company.id,
            storage_object_id=obj.id,
            reservation_id=res.id,
            event_type="allocate",
            delta_bytes=charged,
            balance_after_bytes=int(company.storage_used_bytes),
            idempotency_key=f"alloc:{res.id}",
            actor_type=actor_type,
            actor_id=actor_id,
            description=f"Allocated {charged} bytes for {category} ({target_storage_key})",
            metadata_json={"entity_type": entity_type, "entity_id": str(entity_id) if entity_id else None},
        )
        return obj, ref

    @staticmethod
    def release_reservation(
        db: Session,
        reservation_id: int,
        *,
        reason: str = "released",
        adapter: Optional[StorageAdapter] = None,
    ) -> bool:
        """Cleanly abort an active reservation and unlink any uncommitted staged payload."""
        adp = adapter or StorageManager.get_active_write_adapter(db)
        res_pre = db.query(StorageReservation).filter(StorageReservation.id == reservation_id).first()
        if not res_pre or res_pre.status != "reserved":
            return False

        company = (
            db.query(Company)
            .filter(Company.id == res_pre.company_id)
            .with_for_update()
            .first()
        )
        res = (
            db.query(StorageReservation)
            .filter(StorageReservation.id == reservation_id)
            .with_for_update()
            .first()
        )
        if not res or res.status != "reserved":
            return False

        if adp.exists(res.staged_storage_key):
            adp.delete(res.staged_storage_key)

        if company:
            company.storage_reserved_bytes = max(0, int(company.storage_reserved_bytes) - int(res.reserved_bytes))
        res.status = "released"
        res.released_at = datetime.utcnow()
        res.error_message = reason
        db.flush()
        return True

    @staticmethod
    def expire_stale_reservations(db: Session, limit: int = 100, adapter: Optional[StorageAdapter] = None) -> int:
        """
        Crash-recovery cleanup for expired reservations.
        NEVER deletes a file that has already been committed in storage_objects.
        """
        adp = adapter or StorageManager.get_active_write_adapter(db)
        now = datetime.utcnow()
        stale_ids = [
            r[0]
            for r in (
                db.query(StorageReservation.id)
                .filter(StorageReservation.status == "reserved", StorageReservation.expires_at < now)
                .order_by(StorageReservation.expires_at.asc())
                .limit(limit)
                .all()
            )
        ]
        processed = 0
        for rid in stale_ids:
            try:
                res_peek = db.query(StorageReservation).filter(StorageReservation.id == rid).first()
                if not res_peek or res_peek.status != "reserved":
                    continue
                company = (
                    db.query(Company)
                    .filter(Company.id == res_peek.company_id)
                    .with_for_update()
                    .first()
                )
                res = (
                    db.query(StorageReservation)
                    .filter(StorageReservation.id == rid)
                    .with_for_update(skip_locked=True)
                    .first()
                )
                if not res or res.status != "reserved":
                    db.rollback()
                    continue

                # Check whether a committed StorageObject already claimed target_storage_key
                committed_obj = None
                if res.storage_object_id:
                    committed_obj = (
                        db.query(StorageObject)
                        .filter(StorageObject.id == res.storage_object_id, StorageObject.status != "purged")
                        .first()
                    )
                if not committed_obj and res.target_storage_key:
                    committed_obj = (
                        db.query(StorageObject)
                        .filter(
                            StorageObject.storage_key == res.target_storage_key,
                            StorageObject.status != "purged",
                        )
                        .first()
                    )

                if committed_obj:
                    # Object already committed safely — never delete! Just release reservation counter.
                    if company:
                        company.storage_reserved_bytes = max(
                            0, int(company.storage_reserved_bytes) - int(res.reserved_bytes)
                        )
                    res.status = "finalized"
                    res.storage_object_id = committed_obj.id
                    res.finalized_at = res.finalized_at or datetime.utcnow()
                    # Only unlink residual staging copy if canonical file already exists
                    if adp.exists(res.staged_storage_key) and res.staged_storage_key != committed_obj.storage_key:
                        adp.delete(res.staged_storage_key)
                else:
                    # Safe orphan removal
                    if adp.exists(res.staged_storage_key):
                        adp.delete(res.staged_storage_key)
                    if res.target_storage_key and adp.exists(res.target_storage_key):
                        # Double check no StorageObject owns target_storage_key
                        any_owner = (
                            db.query(StorageObject.id)
                            .filter(StorageObject.storage_key == res.target_storage_key, StorageObject.status != "purged")
                            .first()
                        )
                        if not any_owner:
                            adp.delete(res.target_storage_key)
                    if company:
                        company.storage_reserved_bytes = max(
                            0, int(company.storage_reserved_bytes) - int(res.reserved_bytes)
                        )
                    res.status = "expired"
                    res.released_at = datetime.utcnow()
                    res.error_message = "Reservation expired and cleaned up"

                db.commit()
                processed += 1
            except Exception as err:
                db.rollback()
                logger.warning(f"Failed expiring reservation #{rid}: {err}")
        return processed

    # ── Shared & Non-Upload Object Registration ───────────────────────────────

    @staticmethod
    def find_company_object_by_sha256(
        db: Session,
        *,
        company_id: int,
        sha256: str,
        category: Optional[str] = None,
    ) -> Optional[StorageObject]:
        """Strictly company-scoped deduplication lookup (NEVER cross-tenant)."""
        q = db.query(StorageObject).filter(
            StorageObject.ownership_scope == "company",
            StorageObject.company_id == company_id,
            StorageObject.sha256 == sha256,
            StorageObject.status.in_(("active", "soft_deleted")),
        )
        if category:
            q = q.filter(StorageObject.category == category)
        return q.order_by(StorageObject.id.asc()).first()

    @staticmethod
    def attach_reference(
        db: Session,
        *,
        storage_object_id: int,
        ownership_scope: str,
        company_id: Optional[int],
        owner_key: str,
        entity_type: str,
        entity_id: str,
        reference_role: str = "primary",
        lifecycle_state: str = "active",
        is_retention_protected: bool = False,
        retention_reason: Optional[str] = None,
    ) -> StorageObjectReference:
        """Attach a new business reference to an existing StorageObject safely."""
        obj = (
            db.query(StorageObject)
            .filter(StorageObject.id == storage_object_id)
            .with_for_update()
            .first()
        )
        if not obj:
            raise HTTPException(status_code=404, detail="Storage object not found")

        if obj.ownership_scope != ownership_scope or obj.owner_key != owner_key or obj.company_id != company_id:
            raise StorageTenantIsolationError(
                f"Cannot attach {owner_key} reference to StorageObject owned by {obj.owner_key}"
            )

        if obj.status in DELETING_OBJECT_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot attach reference to a storage object undergoing deletion",
            )

        existing = (
            db.query(StorageObjectReference)
            .filter(
                StorageObjectReference.storage_object_id == obj.id,
                StorageObjectReference.entity_type == entity_type,
                StorageObjectReference.entity_id == str(entity_id),
                StorageObjectReference.reference_role == reference_role,
                StorageObjectReference.lifecycle_state != "purged",
            )
            .with_for_update()
            .first()
        )
        if existing:
            if lifecycle_state == "active" and existing.lifecycle_state == "soft_deleted":
                existing.lifecycle_state = "active"
                existing.deleted_at = None
                existing.scheduled_purge_at = None
            if is_retention_protected and not existing.is_retention_protected:
                existing.is_retention_protected = True
            if is_retention_protected and not obj.is_retention_protected:
                obj.is_retention_protected = True
                if retention_reason:
                    obj.retention_reason = retention_reason
            if lifecycle_state == "active" and obj.status == "soft_deleted":
                obj.status = "active"
                obj.deleted_at = None
                obj.scheduled_purge_at = None
            db.flush()
            return existing

        ref = StorageObjectReference(
            storage_object_id=obj.id,
            ownership_scope=ownership_scope,
            company_id=company_id,
            owner_key=owner_key,
            entity_type=entity_type,
            entity_id=str(entity_id),
            reference_role=reference_role,
            lifecycle_state=lifecycle_state,
            is_retention_protected=is_retention_protected,
        )
        db.add(ref)
        if is_retention_protected:
            obj.is_retention_protected = True
            if retention_reason:
                obj.retention_reason = retention_reason
        if lifecycle_state == "active" and obj.status == "soft_deleted":
            obj.status = "active"
            obj.deleted_at = None
            obj.scheduled_purge_at = None
        db.flush()
        return ref

    @staticmethod
    def store_and_register_object(
        db: Session,
        *,
        data: bytes,
        storage_key: str,
        category: str,
        ownership_scope: str = "company",
        company_id: Optional[int] = None,
        onboarding_id: Optional[int] = None,
        branch_id: Optional[int] = None,
        entity_type: Optional[str] = None,
        entity_id: Optional[str] = None,
        reference_role: str = "primary",
        original_filename: Optional[str] = None,
        mime_type: Optional[str] = None,
        counts_toward_quota: bool = True,
        is_retention_protected: bool = False,
        retention_reason: Optional[str] = None,
        allow_over_quota: bool = False,
        actor_type: str = "user",
        actor_id: Optional[int] = None,
        adapter: Optional[StorageAdapter] = None,
    ) -> Tuple[StorageObject, Optional[StorageObjectReference]]:
        """
        Save & register a persistent or tracked file through centralized quota control.
        - Company quota-counted files flow through reserve -> stage -> promote -> ledger.
        - Pre-approval onboarding or non-quota temporary files register without charging company quota.
        - Wait: if an active StorageObject already exists at `storage_key` (overwriting/re-saving),
          updates byte delta safely via StorageLedger.
        """
        adp = adapter or (
            get_onboarding_storage_adapter()
            if ownership_scope == "onboarding"
            else StorageManager.get_active_write_adapter(db)
        )
        owner_id = company_id if ownership_scope == "company" else onboarding_id
        owner_key = build_owner_key(ownership_scope, owner_id)
        backend_name = StorageManager._adapter_backend_name(adp, ownership_scope)

        # Handle updating an existing non-purged object at the exact same storage_key
        existing_obj = (
            db.query(StorageObject)
            .filter(
                StorageObject.storage_backend == backend_name,
                StorageObject.storage_key == storage_key,
                StorageObject.status != "purged",
            )
            .first()
        )
        if existing_obj:
            if existing_obj.owner_key != owner_key:
                raise StorageTenantIsolationError("Existing storage key belongs to another tenant/scope")

            new_size = len(data)
            new_sha = compute_sha256_bytes(data)
            delta = new_size - int(existing_obj.size_bytes)

            if counts_toward_quota and ownership_scope == "company":
                company = (
                    db.query(Company)
                    .filter(Company.id == company_id)
                    .with_for_update()
                    .first()
                )
                if not company:
                    raise HTTPException(status_code=404, detail="Company not found")
                if not allow_over_quota and delta > 0:
                    eff = int(company.storage_used_bytes) + int(company.storage_reserved_bytes)
                    if eff + delta > int(company.storage_limit_bytes):
                        raise StorageQuotaExceededError(
                            company_id=company.id,
                            used_bytes=int(company.storage_used_bytes),
                            reserved_bytes=int(company.storage_reserved_bytes),
                            limit_bytes=int(company.storage_limit_bytes),
                            required_bytes=delta,
                        )
                existing_obj = (
                    db.query(StorageObject)
                    .filter(StorageObject.id == existing_obj.id)
                    .with_for_update()
                    .first()
                )
                adp.save(storage_key, data)
                if isinstance(adp, S3StorageAdapter):
                    canonical_path = adp.canonical_uri(storage_key)
                    rep_root_path = adp.root_uri
                else:
                    canonical_path = os.path.realpath(
                        os.path.join(getattr(adp, "root_path", settings.STORAGE_PATH), storage_key)
                    )
                    rep_root_path = os.path.abspath(getattr(adp, "root_path", settings.STORAGE_PATH))
                company.storage_used_bytes = max(0, int(company.storage_used_bytes) + delta)
                existing_obj.size_bytes = new_size
                existing_obj.expected_size_bytes = new_size
                existing_obj.sha256 = new_sha
                existing_obj.canonical_path = canonical_path
                existing_obj.status = "active"
                if is_retention_protected:
                    existing_obj.is_retention_protected = True
                    if retention_reason:
                        existing_obj.retention_reason = retention_reason
                if delta != 0:
                    _record_ledger_idempotent(
                        db,
                        company_id=company.id,
                        storage_object_id=existing_obj.id,
                        event_type="replace",
                        delta_bytes=delta,
                        balance_after_bytes=int(company.storage_used_bytes),
                        idempotency_key=f"replace:{existing_obj.id}:{new_sha}:{int(datetime.utcnow().timestamp() * 1000)}",
                        actor_type=actor_type,
                        actor_id=actor_id,
                        description=f"Updated {storage_key} ({delta:+} bytes)",
                    )
                # Ensure primary replica row matches
                rep = (
                    db.query(StorageObjectReplica)
                    .filter(
                        StorageObjectReplica.storage_object_id == existing_obj.id,
                        StorageObjectReplica.canonical_path == canonical_path,
                    )
                    .first()
                )
                if rep:
                    rep.size_bytes = new_size
                    rep.sha256 = new_sha
                    rep.status = "active"
                    rep.verified_at = datetime.utcnow()
                else:
                    db.add(
                        StorageObjectReplica(
                            storage_object_id=existing_obj.id,
                            storage_backend=existing_obj.storage_backend,
                            root_path=rep_root_path,
                            storage_key=storage_key,
                            canonical_path=canonical_path,
                            is_primary=True,
                            size_bytes=new_size,
                            sha256=new_sha,
                            status="active",
                            verified_at=datetime.utcnow(),
                        )
                    )
                ref = None
                if entity_type and entity_id is not None:
                    ref = StorageManager.attach_reference(
                        db,
                        storage_object_id=existing_obj.id,
                        ownership_scope=ownership_scope,
                        company_id=company_id,
                        owner_key=owner_key,
                        entity_type=entity_type,
                        entity_id=str(entity_id),
                        reference_role=reference_role,
                        is_retention_protected=is_retention_protected,
                        retention_reason=retention_reason,
                    )
                return existing_obj, ref

        # Company quota-tracked files use full reserve -> stage -> promote -> finalize flow
        if ownership_scope == "company" and counts_toward_quota:
            res = StorageManager.reserve_bytes(
                db,
                company_id=company_id,
                user_id=actor_id if actor_type == "user" else None,
                category=category,
                estimated_bytes=len(data),
                filename=original_filename or os.path.basename(storage_key),
                target_storage_key=storage_key,
                allow_over_quota=allow_over_quota,
            )
            StorageManager.write_staged_bytes(res, data, adapter=adp)
            return StorageManager.finalize_reservation_and_promote(
                db,
                reservation_id=res.id,
                target_storage_key=storage_key,
                category=category,
                ownership_scope="company",
                company_id=company_id,
                branch_id=branch_id,
                entity_type=entity_type,
                entity_id=entity_id,
                reference_role=reference_role,
                original_filename=original_filename,
                mime_type=mime_type,
                counts_toward_quota=True,
                is_retention_protected=is_retention_protected,
                retention_reason=retention_reason,
                actor_type=actor_type,
                actor_id=actor_id,
                allow_over_quota=allow_over_quota,
                adapter=adp,
            )

        # Non-quota (onboarding / temporary signature / platform) direct safe save
        adp.save(storage_key, data)
        info = adp.stat_and_hash(storage_key)
        if isinstance(adp, S3StorageAdapter):
            root_path = adp.root_uri
            canon_path = adp.canonical_uri(storage_key)
        else:
            root_path = os.path.abspath(
                getattr(adp, "root_path", str(settings.canonical_onboarding_storage_path if ownership_scope == "onboarding" else settings.canonical_storage_path))
            )
            canon_path = info.get("canonical_path")
        obj = StorageObject(
            ownership_scope=ownership_scope,
            company_id=company_id if ownership_scope == "company" else None,
            owner_key=owner_key,
            branch_id=branch_id,
            storage_backend=backend_name,
            storage_key=storage_key,
            canonical_path=canon_path,
            category=category,
            counts_toward_quota=False,
            is_retention_protected=is_retention_protected,
            retention_reason=retention_reason,
            original_filename=original_filename,
            stored_filename=os.path.basename(storage_key),
            mime_type=mime_type,
            size_bytes=int(info["size_bytes"]),
            expected_size_bytes=int(info["size_bytes"]),
            sha256=info["sha256"],
            status="active",
        )
        db.add(obj)
        db.flush()

        db.add(
            StorageObjectReplica(
                storage_object_id=obj.id,
                storage_backend=backend_name,
                root_path=root_path,
                storage_key=storage_key,
                canonical_path=canon_path or os.path.join(root_path, storage_key),
                is_primary=True,
                size_bytes=int(info["size_bytes"]),
                sha256=info["sha256"],
                status="active",
                verified_at=datetime.utcnow(),
            )
        )
        ref = None
        if entity_type and entity_id is not None:
            ref = StorageObjectReference(
                storage_object_id=obj.id,
                ownership_scope=ownership_scope,
                company_id=company_id if ownership_scope == "company" else None,
                owner_key=owner_key,
                entity_type=entity_type,
                entity_id=str(entity_id),
                reference_role=reference_role,
                lifecycle_state="active",
                is_retention_protected=is_retention_protected,
            )
            db.add(ref)
        db.flush()
        return obj, ref

    @staticmethod
    def promote_temporary_object_to_permanent(
        db: Session,
        *,
        company_id: int,
        branch_id: int,
        temp_storage_key: str,
        perm_storage_key: str,
        category: str,
        entity_type: str,
        entity_id: str,
        original_filename: Optional[str] = None,
        mime_type: Optional[str] = None,
        is_retention_protected: bool = False,
        retention_reason: Optional[str] = None,
        actor_id: Optional[int] = None,
    ) -> Tuple[StorageObject, StorageObjectReference]:
        """Promote a non-quota temporary file into a quota-counted persistent company object."""
        adp, resolved_temp_key = StorageManager.resolve_readable_adapter(temp_storage_key, db=db)
        data = adp.read(resolved_temp_key)
        obj, ref = StorageManager.store_and_register_object(
            db,
            data=data,
            storage_key=perm_storage_key,
            category=category,
            ownership_scope="company",
            company_id=company_id,
            branch_id=branch_id,
            entity_type=entity_type,
            entity_id=entity_id,
            original_filename=original_filename,
            mime_type=mime_type,
            counts_toward_quota=True,
            is_retention_protected=is_retention_protected,
            retention_reason=retention_reason,
            actor_id=actor_id,
        )
        return obj, ref

    # ── Retention Marking ─────────────────────────────────────────────────────

    @staticmethod
    def mark_entity_retention_protected(
        db: Session,
        *,
        company_id: int,
        entity_type: str,
        entity_id: str,
        reason: str,
    ) -> None:
        refs = (
            db.query(StorageObjectReference)
            .filter(
                StorageObjectReference.company_id == company_id,
                StorageObjectReference.entity_type == entity_type,
                StorageObjectReference.entity_id == str(entity_id),
                StorageObjectReference.lifecycle_state != "purged",
            )
            .with_for_update()
            .all()
        )
        for ref in refs:
            ref.is_retention_protected = True
            obj = (
                db.query(StorageObject)
                .filter(StorageObject.id == ref.storage_object_id)
                .with_for_update()
                .first()
            )
            if obj:
                obj.is_retention_protected = True
                obj.retention_reason = reason
        db.flush()

    # ── Soft-Delete & Restore ─────────────────────────────────────────────────

    @staticmethod
    def soft_delete_document_objects(
        db: Session,
        *,
        document: Document,
        deleted_at: Optional[datetime] = None,
    ) -> datetime:
        """
        Soft-delete document references and schedule automatic Trash purge.
        IMPORTANT: Does NOT release quota (`storage_used_bytes` stays unchanged).
        """
        now = deleted_at or datetime.utcnow()
        retention_days = StorageManager.get_trash_retention_days(db)
        purge_at = now + timedelta(days=retention_days)

        document.deleted_at = now
        document.scheduled_purge_at = purge_at

        entity_pairs: List[Tuple[str, str]] = [
            ("document", str(document.id)),
            ("document_thumbnail", str(document.id)),
        ]
        for sc in (
            db.query(SupplierInvoiceCopy)
            .filter(SupplierInvoiceCopy.company_id == document.company_id, SupplierInvoiceCopy.document_id == document.id)
            .all()
        ):
            entity_pairs.append(("supplier_invoice_copy", str(sc.id)))
        for inv in (
            db.query(Invoice)
            .filter(Invoice.company_id == document.company_id, Invoice.document_id == document.id, Invoice.kind == "copy")
            .all()
        ):
            entity_pairs.append(("invoice", str(inv.id)))

        for etype, eid in entity_pairs:
            refs = (
                db.query(StorageObjectReference)
                .filter(
                    StorageObjectReference.company_id == document.company_id,
                    StorageObjectReference.entity_type == etype,
                    StorageObjectReference.entity_id == eid,
                    StorageObjectReference.lifecycle_state == "active",
                )
                .with_for_update()
                .all()
            )
            for ref in refs:
                ref.lifecycle_state = "soft_deleted"
                ref.deleted_at = now
                ref.scheduled_purge_at = purge_at

                obj = (
                    db.query(StorageObject)
                    .filter(StorageObject.id == ref.storage_object_id)
                    .with_for_update()
                    .first()
                )
                if obj and obj.status == "active":
                    active_remaining = (
                        db.query(StorageObjectReference.id)
                        .filter(
                            StorageObjectReference.storage_object_id == obj.id,
                            StorageObjectReference.lifecycle_state == "active",
                        )
                        .count()
                    )
                    if active_remaining == 0:
                        obj.status = "soft_deleted"
                        obj.deleted_at = now
                        obj.scheduled_purge_at = purge_at

        db.flush()
        return purge_at

    @staticmethod
    def restore_document_objects(db: Session, *, document: Document) -> None:
        """
        Restore soft-deleted document references.
        Allowed EVEN IF company is currently over quota (files remain physically stored & billed).
        Refuses restoration if main storage reference was purged or disk file is unavailable.
        """
        ok, reason, err_code = StorageManager.has_valid_main_storage(db, document)
        if not ok:
            raise HTTPException(
                status_code=err_code,
                detail=reason or "Document storage is unavailable and cannot be restored",
            )

        entity_pairs: List[Tuple[str, str]] = [
            ("document", str(document.id)),
            ("document_thumbnail", str(document.id)),
        ]
        for sc in (
            db.query(SupplierInvoiceCopy)
            .filter(SupplierInvoiceCopy.company_id == document.company_id, SupplierInvoiceCopy.document_id == document.id)
            .all()
        ):
            entity_pairs.append(("supplier_invoice_copy", str(sc.id)))
        for inv in (
            db.query(Invoice)
            .filter(Invoice.company_id == document.company_id, Invoice.document_id == document.id, Invoice.kind == "copy")
            .all()
        ):
            entity_pairs.append(("invoice", str(inv.id)))

        now = datetime.utcnow()
        for etype, eid in entity_pairs:
            refs = (
                db.query(StorageObjectReference)
                .filter(
                    StorageObjectReference.company_id == document.company_id,
                    StorageObjectReference.entity_type == etype,
                    StorageObjectReference.entity_id == eid,
                    StorageObjectReference.lifecycle_state.in_(("soft_deleted", "pending_delete")),
                )
                .with_for_update()
                .all()
            )
            for ref in refs:
                obj = (
                    db.query(StorageObject)
                    .filter(StorageObject.id == ref.storage_object_id)
                    .with_for_update()
                    .first()
                )
                if etype == "document":
                    if not obj or obj.status in ("deleting", "purged"):
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail="Cannot restore document while storage object is being purged",
                        )
                    adp, rk = StorageManager.resolve_readable_adapter(obj.storage_key, db=db)
                    if not adp.exists(rk):
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Original file is missing from storage and cannot be restored.",
                        )
                else:
                    # Associated asset (e.g. thumbnail cache) already purged or missing on disk: purge stale ref
                    if not obj or obj.status in ("deleting", "purged"):
                        ref.lifecycle_state = "purged"
                        ref.purged_at = ref.purged_at or now
                        continue
                    adp, rk = StorageManager.resolve_readable_adapter(obj.storage_key, db=db)
                    if not adp.exists(rk):
                        ref.lifecycle_state = "purged"
                        ref.purged_at = ref.purged_at or now
                        continue

                ref.lifecycle_state = "active"
                ref.deleted_at = None
                ref.scheduled_purge_at = None
                if obj and obj.status in ("soft_deleted", "pending_delete", "delete_failed"):
                    obj.status = "active"
                    obj.deleted_at = None
                    obj.scheduled_purge_at = None

        document.deleted_at = None
        document.deleted_by = None
        document.scheduled_purge_at = None
        if document.permanent_delete_status in ("pending_delete", "delete_failed"):
            document.permanent_delete_status = None
            document.permanent_delete_error = None

        db.flush()

    # ── Multi-Step Recoverable Permanent Deletion ─────────────────────────────

    @staticmethod
    def detach_and_mark_entity_for_purge(
        db: Session,
        *,
        ownership_scope: str,
        company_id: Optional[int],
        entity_type: str,
        entity_id: str,
        reference_role: Optional[str] = None,
    ) -> List[int]:
        """
        TX1 Intent: Detach references for `(entity_type, entity_id)`.
        - Rejects immediately if any target StorageObject/ref is retention-protected.
        - If other active/soft_deleted references remain on a shared object, ONLY purges this reference.
        - If zero references remain, marks StorageObject.status = 'pending_delete' and returns its id.
        """
        q = db.query(StorageObjectReference).filter(
            StorageObjectReference.ownership_scope == ownership_scope,
            StorageObjectReference.entity_type == entity_type,
            StorageObjectReference.entity_id == str(entity_id),
            StorageObjectReference.lifecycle_state != "purged",
        )
        if company_id is not None:
            q = q.filter(StorageObjectReference.company_id == company_id)
        if reference_role is not None:
            q = q.filter(StorageObjectReference.reference_role == reference_role)

        refs = q.with_for_update().all()
        objects_to_purge: List[int] = []
        now = datetime.utcnow()

        for ref in refs:
            obj = (
                db.query(StorageObject)
                .filter(StorageObject.id == ref.storage_object_id)
                .with_for_update()
                .first()
            )
            if not obj:
                ref.lifecycle_state = "purged"
                ref.purged_at = now
                continue

            if ref.is_retention_protected or obj.is_retention_protected:
                raise ImmutableRetentionProtectedError(
                    f"Storage object #{obj.id} ({obj.retention_reason or 'retention_protected'}) cannot be deleted"
                )

            ref.lifecycle_state = "pending_delete"
            db.flush()

            remaining = (
                db.query(StorageObjectReference.id)
                .filter(
                    StorageObjectReference.storage_object_id == obj.id,
                    StorageObjectReference.id != ref.id,
                    StorageObjectReference.lifecycle_state.in_(("active", "soft_deleted", "pending_delete")),
                )
                .count()
            )
            if remaining > 0:
                # Shared physical object: detach only this reference; keep disk & quota untouched
                ref.lifecycle_state = "purged"
                ref.purged_at = now
            else:
                if obj.status not in ("deleting", "purged"):
                    obj.status = "pending_delete"
                objects_to_purge.append(obj.id)

        db.flush()
        return objects_to_purge

    @staticmethod
    def execute_storage_object_purge(
        db: Session,
        storage_object_id: int,
        *,
        actor_type: str = "system",
        actor_id: Optional[int] = None,
    ) -> bool:
        """
        TX2/TX3 Recoverable Physical Unlink + Atomic Quota Release.
        1. Validates retention protection and zero remaining active/soft_deleted refs.
        2. Marks 'deleting', unlinks ALL physical replicas on disk and verifies gone.
        3. On FS error -> marks 'delete_failed' without altering quota!
        4. After ALL replicas verified gone -> locks Company & releases quota idempotently once.
        """
        obj_query = db.query(StorageObject).filter(StorageObject.id == storage_object_id)
        if actor_type == "worker":
            obj_query = obj_query.with_for_update(skip_locked=True)
        else:
            obj_query = obj_query.with_for_update()
        obj = obj_query.first()
        if not obj:
            if actor_type == "worker":
                # Could be locked by a concurrent worker or genuinely deleted
                exists = db.query(StorageObject.id).filter(StorageObject.id == storage_object_id).first()
                if exists:
                    return False
            return True
        if obj.status == "purged":
            return True
        if obj.is_retention_protected:
            raise ImmutableRetentionProtectedError()

        remaining = (
            db.query(StorageObjectReference.id)
            .filter(
                StorageObjectReference.storage_object_id == obj.id,
                StorageObjectReference.lifecycle_state.in_(("active", "soft_deleted")),
            )
            .count()
        )
        if remaining > 0:
            # Do not physically delete shared objects while valid refs exist
            if obj.status in ("pending_delete", "delete_failed"):
                obj.status = "active"
                db.flush()
            return False

        obj.status = "deleting"
        obj.delete_attempts = int(obj.delete_attempts or 0) + 1
        db.flush()
        db.commit()

        # Re-query replicas and unlink outside holding Company lock
        replicas = (
            db.query(StorageObjectReplica)
            .filter(
                StorageObjectReplica.storage_object_id == storage_object_id,
                StorageObjectReplica.status != "removed",
            )
            .all()
        )

        unlink_errors: List[str] = []
        for rep in replicas:
            try:
                if rep.storage_backend == "s3":
                    from app.services.platform_storage_service import PlatformStorageService

                    s3_adp = PlatformStorageService.get_s3_adapter_if_configured(db)
                    if s3_adp is None:
                        unlink_errors.append(f"Replica #{rep.id} S3 adapter is not configured")
                    else:
                        s3_adp.delete(rep.storage_key)
                        if s3_adp.exists(rep.storage_key):
                            unlink_errors.append(f"Replica #{rep.id} still exists in S3 at {rep.canonical_path}")
                        else:
                            rep.status = "removed"
                            rep.removed_at = datetime.utcnow()
                            rep.last_error = None
                else:
                    if rep.canonical_path and os.path.exists(rep.canonical_path):
                        os.unlink(rep.canonical_path)
                    # Also attempt adapter delete cleanly for relative keys
                    adp = LocalStorageAdapter(rep.root_path)
                    if adp.exists(rep.storage_key):
                        adp.delete(rep.storage_key)
                    still_exists = (rep.canonical_path and os.path.exists(rep.canonical_path)) or adp.exists(rep.storage_key)
                    if still_exists:
                        unlink_errors.append(f"Replica #{rep.id} still exists at {rep.canonical_path}")
                    else:
                        rep.status = "removed"
                        rep.removed_at = datetime.utcnow()
                        rep.last_error = None
            except Exception as exc:
                rep.last_error = str(exc)
                unlink_errors.append(f"Replica #{rep.id} unlink failed: {exc}")

        if unlink_errors:
            obj = db.query(StorageObject).filter(StorageObject.id == storage_object_id).with_for_update().first()
            if obj:
                obj.status = "delete_failed"
                obj.last_delete_error = "; ".join(unlink_errors)[:1000]
            db.commit()
            return False

        # Fallback: if no replica rows existed, still unlink canonical & legacy paths safely if unshared
        if not replicas and obj.ownership_scope == "company":
            fallback_errors: List[str] = []
            try:
                if obj.storage_backend == "s3":
                    from app.services.platform_storage_service import PlatformStorageService

                    s3_adp = PlatformStorageService.get_s3_adapter_if_configured(db)
                    if s3_adp is None:
                        fallback_errors.append("S3 adapter is not configured")
                    elif s3_adp.exists(obj.storage_key):
                        s3_adp.delete(obj.storage_key)
                else:
                    adp = get_storage_adapter()
                    if adp.exists(obj.storage_key):
                        adp.delete(obj.storage_key)
                    for leg in get_legacy_storage_adapters():
                        if leg.exists(obj.storage_key):
                            leg.delete(obj.storage_key)
            except Exception as exc:
                fallback_errors.append(f"Fallback unlink failed: {exc}")
            if fallback_errors:
                obj = db.query(StorageObject).filter(StorageObject.id == storage_object_id).with_for_update().first()
                if obj:
                    obj.status = "delete_failed"
                    obj.last_delete_error = "; ".join(fallback_errors)[:1000]
                db.commit()
                return False

        # TX3: Lock Company -> StorageObject and release quota idempotently once
        company = None
        if obj.company_id is not None:
            company = (
                db.query(Company)
                .filter(Company.id == obj.company_id)
                .with_for_update()
                .first()
            )
        obj = (
            db.query(StorageObject)
            .filter(StorageObject.id == storage_object_id)
            .with_for_update()
            .first()
        )
        if not obj or obj.status == "purged":
            db.commit()
            return True

        release_bytes = int(obj.size_bytes or 0) if obj.counts_toward_quota else 0
        idemp_key = f"release:{obj.id}"
        already_logged = db.query(StorageLedger.id).filter(StorageLedger.idempotency_key == idemp_key).first()

        if company is not None and not already_logged:
            if release_bytes > 0:
                company.storage_used_bytes = max(0, int(company.storage_used_bytes) - release_bytes)
            _record_ledger_idempotent(
                db,
                company_id=company.id,
                storage_object_id=obj.id,
                event_type="release",
                delta_bytes=-release_bytes,
                balance_after_bytes=int(company.storage_used_bytes),
                idempotency_key=idemp_key,
                actor_type=actor_type,
                actor_id=actor_id,
                description=f"Purged storage object #{obj.id} ({obj.storage_key})",
                metadata_json={"category": obj.category, "size_released": release_bytes},
            )

        now = datetime.utcnow()
        obj.status = "purged"
        obj.purged_at = now
        obj.size_bytes = 0
        obj.last_delete_error = None

        (
            db.query(StorageObjectReference)
            .filter(
                StorageObjectReference.storage_object_id == obj.id,
                StorageObjectReference.lifecycle_state != "purged",
            )
            .update({"lifecycle_state": "purged", "purged_at": now}, synchronize_session=False)
        )
        db.commit()
        return True

    @staticmethod
    def permanently_delete_document(
        db: Session,
        *,
        document_id: int,
        actor_type: str = "user",
        actor_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Recoverably permanently delete a Document, its thumbnail, and any derived
        SupplierInvoiceCopy / Invoice(kind='copy') assets while preserving AuditLog
        & StorageLedger and blocking any retention-protected objects.
        """
        doc = db.query(Document).filter(Document.id == document_id).with_for_update().first()
        if not doc:
            raise HTTPException(status_code=404, detail="Document not found")
        if doc.purged_at is not None:
            return {"document_id": doc.id, "status": "purged", "released_bytes": 0}

        # Guard: Never delete a document attached to an issued/generated invoice
        gen_inv = (
            db.query(Invoice)
            .filter(Invoice.document_id == doc.id, Invoice.kind == "generated")
            .first()
        )
        if gen_inv:
            raise ImmutableRetentionProtectedError("Document linked to an outbound sales invoice cannot be deleted")

        company_id = doc.company_id
        copy_rows = (
            db.query(SupplierInvoiceCopy)
            .filter(SupplierInvoiceCopy.company_id == company_id, SupplierInvoiceCopy.document_id == doc.id)
            .all()
        )
        inv_copy_rows = (
            db.query(Invoice)
            .filter(Invoice.company_id == company_id, Invoice.document_id == doc.id, Invoice.kind == "copy")
            .all()
        )

        # Ensure doc + thumb objects exist in registry if this DB predates backfill
        StorageManager._ensure_document_registered_before_delete(db, doc, copy_rows, inv_copy_rows)

        # Pre-check retention protection on BOTH secondary assets and main document ref
        # before modifying any references or unlinking any files.
        all_entity_pairs = (
            [("document_thumbnail", str(doc.id))]
            + [("supplier_invoice_copy", str(c.id)) for c in copy_rows]
            + [("invoice", str(i.id)) for i in inv_copy_rows]
            + [("document", str(doc.id))]
        )
        for etype, eid in all_entity_pairs:
            non_purged_refs = (
                db.query(StorageObjectReference)
                .filter(
                    StorageObjectReference.company_id == company_id,
                    StorageObjectReference.entity_type == etype,
                    StorageObjectReference.entity_id == eid,
                    StorageObjectReference.lifecycle_state != "purged",
                )
                .with_for_update()
                .all()
            )
            for ref in non_purged_refs:
                obj = db.query(StorageObject).filter(StorageObject.id == ref.storage_object_id).first()
                if ref.is_retention_protected or (obj and obj.is_retention_protected):
                    raise ImmutableRetentionProtectedError(
                        f"Storage object #{ref.storage_object_id} cannot be deleted"
                    )

        # TX1 Intent: Remove document from active visibility immediately and mark main ref pending_delete
        # (NEVER mark main ref 'purged' before secondary assets complete deletion).
        now = datetime.utcnow()
        doc.deleted_at = doc.deleted_at or now
        if doc.deleted_by is None and actor_type == "user" and actor_id is not None:
            doc.deleted_by = actor_id
        doc.permanent_delete_status = "pending_delete"
        doc.permanent_delete_error = None

        main_refs = (
            db.query(StorageObjectReference)
            .filter(
                StorageObjectReference.company_id == company_id,
                StorageObjectReference.entity_type == "document",
                StorageObjectReference.entity_id == str(doc.id),
                StorageObjectReference.lifecycle_state != "purged",
            )
            .with_for_update()
            .all()
        )
        for mref in main_refs:
            if mref.lifecycle_state in ("active", "soft_deleted"):
                mref.lifecycle_state = "pending_delete"

        # Step 1: Queue and purge ALL secondary/associated assets FIRST
        secondary_object_ids: List[int] = []
        for etype, eid in (
            [("document_thumbnail", str(doc.id))]
            + [("supplier_invoice_copy", str(c.id)) for c in copy_rows]
            + [("invoice", str(i.id)) for i in inv_copy_rows]
        ):
            secondary_object_ids.extend(
                StorageManager.detach_and_mark_entity_for_purge(
                    db,
                    ownership_scope="company",
                    company_id=company_id,
                    entity_type=etype,
                    entity_id=eid,
                )
            )

        seen_sec = set()
        unique_sec_ids = [oid for oid in secondary_object_ids if not (oid in seen_sec or seen_sec.add(oid))]
        sec_pre_sizes = {}
        for oid in unique_sec_ids:
            o = db.query(StorageObject).filter(StorageObject.id == oid).first()
            if o:
                sec_pre_sizes[oid] = int(o.size_bytes or 0) if o.counts_toward_quota else 0

        db.commit()

        all_secondary_purged = True
        released_bytes = 0
        for oid in unique_sec_ids:
            ok = StorageManager.execute_storage_object_purge(
                db, oid, actor_type=actor_type, actor_id=actor_id
            )
            if ok:
                released_bytes += sec_pre_sizes.get(oid, 0)
            else:
                all_secondary_purged = False

        if not all_secondary_purged:
            doc = db.query(Document).filter(Document.id == document_id).with_for_update().first()
            if not doc:
                return {"document_id": document_id, "status": "purged", "released_bytes": released_bytes}
            doc.permanent_delete_status = "delete_failed"
            doc.permanent_delete_error = "One or more associated assets failed to delete; retry queued"
            db.commit()
            return {"document_id": doc.id, "status": "delete_failed", "released_bytes": released_bytes}

        # Step 2: Only after secondary assets succeed, detach & purge the MAIN document asset
        main_object_ids = StorageManager.detach_and_mark_entity_for_purge(
            db,
            ownership_scope="company",
            company_id=company_id,
            entity_type="document",
            entity_id=str(doc.id),
        )
        seen_main = set()
        unique_main_ids = [oid for oid in main_object_ids if not (oid in seen_main or seen_main.add(oid))]
        main_pre_sizes = {}
        for oid in unique_main_ids:
            o = db.query(StorageObject).filter(StorageObject.id == oid).first()
            if o:
                main_pre_sizes[oid] = int(o.size_bytes or 0) if o.counts_toward_quota else 0

        db.commit()

        all_main_purged = True
        for oid in unique_main_ids:
            ok = StorageManager.execute_storage_object_purge(
                db, oid, actor_type=actor_type, actor_id=actor_id
            )
            if ok:
                released_bytes += main_pre_sizes.get(oid, 0)
            else:
                all_main_purged = False

        # Re-lock document and finalize Tombstone or record main-object failure
        doc = db.query(Document).filter(Document.id == document_id).with_for_update().first()
        if not doc:
            return {"document_id": document_id, "status": "purged", "released_bytes": released_bytes}

        if all_main_purged:
            for c in db.query(SupplierInvoiceCopy).filter(SupplierInvoiceCopy.document_id == doc.id).all():
                db.delete(c)
            for inv in (
                db.query(Invoice)
                .filter(Invoice.company_id == doc.company_id, Invoice.document_id == doc.id, Invoice.kind == "copy")
                .all()
            ):
                db.delete(inv)
            final_now = datetime.utcnow()
            doc.deleted_at = doc.deleted_at or final_now
            doc.scheduled_purge_at = None
            doc.permanent_delete_status = "purged"
            doc.permanent_delete_error = None
            doc.purged_at = final_now
            db.commit()
            return {"document_id": doc.id, "status": "purged", "released_bytes": released_bytes}
        else:
            doc.permanent_delete_status = "delete_failed"
            doc.permanent_delete_error = "One or more physical files failed to delete; retry queued"
            db.commit()
            return {"document_id": doc.id, "status": "delete_failed", "released_bytes": released_bytes}

    @staticmethod
    def automatically_delete_document_storage(
        db: Session,
        company_id: int,
        document_id: int,
        *,
        retention_days: int,
        actor_type: str = "system",
        actor_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Permanently delete physical storage for a retention-expired document while
        retaining the Document DB row as a metadata tombstone (`storage_status='automatically_deleted'`).
        Reuses StorageObjectReference counting and execute_storage_object_purge().
        """
        doc = (
            db.query(Document)
            .filter(Document.company_id == company_id, Document.id == document_id)
            .with_for_update()
            .first()
        )
        if not doc:
            return {"document_id": document_id, "status": "not_found", "released_bytes": 0, "missing_storage": False}
        if getattr(doc, "storage_status", "active") == "automatically_deleted":
            return {"document_id": document_id, "status": "already_processed", "released_bytes": 0, "missing_storage": False}
        if doc.purged_at is not None or doc.permanent_delete_status == "purged":
            return {"document_id": document_id, "status": "already_processed", "released_bytes": 0, "missing_storage": False}

        StorageManager._ensure_document_registered_before_delete(db, doc, [], [])

        # Detect whether main storage file is already missing prior to purge
        missing_storage = False
        main_refs = (
            db.query(StorageObjectReference)
            .filter(
                StorageObjectReference.company_id == company_id,
                StorageObjectReference.entity_type == "document",
                StorageObjectReference.entity_id == str(doc.id),
                StorageObjectReference.lifecycle_state != "purged",
            )
            .all()
        )
        for ref in main_refs:
            obj = db.query(StorageObject).filter(StorageObject.id == ref.storage_object_id).first()
            if obj:
                if obj.status == "missing":
                    missing_storage = True
                else:
                    try:
                        adp, rkey = StorageManager.resolve_readable_adapter(obj.storage_key, db=db)
                        if not adp.exists(rkey):
                            missing_storage = True
                    except Exception:
                        missing_storage = True

        # Step 1: Detach & purge secondary thumbnail assets
        sec_object_ids = StorageManager.detach_and_mark_entity_for_purge(
            db,
            ownership_scope="company",
            company_id=company_id,
            entity_type="document_thumbnail",
            entity_id=str(doc.id),
        )
        seen_sec = set()
        unique_sec_ids = [oid for oid in sec_object_ids if not (oid in seen_sec or seen_sec.add(oid))]
        sec_pre_sizes: Dict[int, int] = {}
        for oid in unique_sec_ids:
            o = db.query(StorageObject).filter(StorageObject.id == oid).first()
            if o:
                sec_pre_sizes[oid] = int(o.size_bytes or 0) if o.counts_toward_quota else 0

        db.commit()

        released_bytes = 0
        all_secondary_purged = True
        for oid in unique_sec_ids:
            ok = StorageManager.execute_storage_object_purge(db, oid, actor_type=actor_type, actor_id=actor_id)
            if ok:
                released_bytes += sec_pre_sizes.get(oid, 0)
            else:
                all_secondary_purged = False

        if not all_secondary_purged:
            doc = db.query(Document).filter(Document.company_id == company_id, Document.id == document_id).with_for_update().first()
            if doc:
                doc.permanent_delete_error = "Thumbnail asset failed to delete during retention sweep; retry queued"
                db.commit()
            return {"document_id": document_id, "status": "delete_failed", "released_bytes": released_bytes, "missing_storage": missing_storage}

        # Step 2: Detach & purge main document asset (shared StorageObjects remain intact if referenced elsewhere)
        main_object_ids = StorageManager.detach_and_mark_entity_for_purge(
            db,
            ownership_scope="company",
            company_id=company_id,
            entity_type="document",
            entity_id=str(doc.id),
        )
        # Also include any previously detached StorageObjects stuck in pending_delete/delete_failed (retry path)
        retry_refs = (
            db.query(StorageObjectReference.storage_object_id)
            .join(StorageObject, StorageObject.id == StorageObjectReference.storage_object_id)
            .filter(
                StorageObjectReference.company_id == company_id,
                StorageObjectReference.entity_type == "document",
                StorageObjectReference.entity_id == str(doc.id),
                StorageObject.status.in_(("pending_delete", "delete_failed")),
            )
            .all()
        )
        main_object_ids.extend([r[0] for r in retry_refs])
        seen_main = set()
        unique_main_ids = [oid for oid in main_object_ids if not (oid in seen_main or seen_main.add(oid))]
        main_pre_sizes: Dict[int, int] = {}
        for oid in unique_main_ids:
            o = db.query(StorageObject).filter(StorageObject.id == oid).first()
            if o:
                main_pre_sizes[oid] = int(o.size_bytes or 0) if o.counts_toward_quota else 0

        db.commit()

        all_main_purged = True
        for oid in unique_main_ids:
            ok = StorageManager.execute_storage_object_purge(db, oid, actor_type=actor_type, actor_id=actor_id)
            if ok:
                released_bytes += main_pre_sizes.get(oid, 0)
            else:
                all_main_purged = False

        doc = db.query(Document).filter(Document.company_id == company_id, Document.id == document_id).with_for_update().first()
        if not doc:
            return {"document_id": document_id, "status": "not_found", "released_bytes": released_bytes, "missing_storage": missing_storage}

        if all_main_purged:
            doc.storage_status = "automatically_deleted"
            doc.storage_deleted_at = datetime.now(timezone.utc)
            doc.storage_deletion_reason = (
                f"This file was automatically deleted because the company's document retention period of {retention_days} days had expired."
            )
            doc.permanent_delete_error = None
            db.commit()
            return {
                "document_id": doc.id,
                "status": "automatically_deleted",
                "released_bytes": released_bytes,
                "missing_storage": missing_storage,
            }
        else:
            doc.permanent_delete_error = "Physical file failed to delete during retention sweep; retry queued"
            db.commit()
            return {
                "document_id": doc.id,
                "status": "delete_failed",
                "released_bytes": released_bytes,
                "missing_storage": missing_storage,
            }

    @staticmethod
    def _ensure_document_registered_before_delete(
        db: Session,
        doc: Document,
        copy_rows: List[SupplierInvoiceCopy],
        inv_copy_rows: List[Invoice],
    ) -> None:
        """If deleting a legacy doc before backfill ran, register its objects right away so cleanup is clean."""
        owner_key = build_owner_key("company", doc.company_id)
        existing_ref = (
            db.query(StorageObjectReference.id)
            .filter(
                StorageObjectReference.company_id == doc.company_id,
                StorageObjectReference.entity_type == "document",
                StorageObjectReference.entity_id == str(doc.id),
                StorageObjectReference.lifecycle_state != "purged",
            )
            .first()
        )
        if not existing_ref and doc.storage_key:
            StorageManager._register_existing_file_non_charging(
                db,
                ownership_scope="company",
                company_id=doc.company_id,
                owner_key=owner_key,
                branch_id=doc.branch_id,
                storage_key=doc.storage_key,
                category="uploaded_document",
                entity_type="document",
                entity_id=str(doc.id),
                original_filename=doc.original_filename,
                mime_type=doc.mime_type,
                counts_toward_quota=False,  # don't double decrement if company wasn't backfilled yet
            )
        # Also register thumbnail if present on disk without ref
        if doc.storage_key:
            thumb_key = f"{doc.storage_key}_thumb_200.jpg"
            existing_thumb = (
                db.query(StorageObjectReference.id)
                .filter(
                    StorageObjectReference.company_id == doc.company_id,
                    StorageObjectReference.entity_type == "document_thumbnail",
                    StorageObjectReference.entity_id == str(doc.id),
                    StorageObjectReference.lifecycle_state != "purged",
                )
                .first()
            )
            if not existing_thumb:
                adp, rk = StorageManager.resolve_readable_adapter(thumb_key, db=db)
                if adp.exists(rk):
                    StorageManager._register_existing_file_non_charging(
                        db,
                        ownership_scope="company",
                        company_id=doc.company_id,
                        owner_key=owner_key,
                        branch_id=doc.branch_id,
                        storage_key=thumb_key,
                        category="thumbnail",
                        entity_type="document_thumbnail",
                        entity_id=str(doc.id),
                        mime_type="image/jpeg",
                        counts_toward_quota=False,
                    )

    @staticmethod
    def _register_existing_file_non_charging(
        db: Session,
        *,
        ownership_scope: str,
        company_id: Optional[int],
        owner_key: str,
        branch_id: Optional[int],
        storage_key: str,
        category: str,
        entity_type: str,
        entity_id: str,
        original_filename: Optional[str] = None,
        mime_type: Optional[str] = None,
        counts_toward_quota: bool = False,
    ) -> Optional[StorageObject]:
        matches: List[Tuple[LocalStorageAdapter, Dict[str, Any]]] = []
        primary = get_storage_adapter()
        if primary.exists(storage_key):
            matches.append((primary, primary.stat_and_hash(storage_key)))
        for leg in get_legacy_storage_adapters():
            if leg.exists(storage_key):
                matches.append((leg, leg.stat_and_hash(storage_key)))
        if not matches:
            return None

        primary_adp, primary_info = matches[0]
        obj = (
            db.query(StorageObject)
            .filter(
                StorageObject.storage_backend == "local",
                StorageObject.storage_key == storage_key,
                StorageObject.status != "purged",
            )
            .first()
        )
        if not obj:
            obj = StorageObject(
                ownership_scope=ownership_scope,
                company_id=company_id,
                owner_key=owner_key,
                branch_id=branch_id,
                storage_backend="local",
                storage_key=storage_key,
                canonical_path=primary_info["canonical_path"],
                category=category,
                counts_toward_quota=counts_toward_quota,
                original_filename=original_filename,
                stored_filename=os.path.basename(storage_key),
                mime_type=mime_type,
                size_bytes=int(primary_info["size_bytes"]),
                expected_size_bytes=int(primary_info["size_bytes"]),
                sha256=primary_info["sha256"],
                status="active",
            )
            db.add(obj)
            db.flush()

        for idx, (adp, info) in enumerate(matches):
            cp = info["canonical_path"]
            existing_rep = (
                db.query(StorageObjectReplica)
                .filter(StorageObjectReplica.canonical_path == cp, StorageObjectReplica.status != "removed")
                .first()
            )
            if not existing_rep:
                db.add(
                    StorageObjectReplica(
                        storage_object_id=obj.id,
                        storage_backend="local",
                        root_path=adp.root_path,
                        storage_key=storage_key,
                        canonical_path=cp,
                        is_primary=(idx == 0),
                        size_bytes=int(info["size_bytes"]),
                        sha256=info["sha256"],
                        status="active",
                        verified_at=datetime.utcnow(),
                    )
                )

        StorageManager.attach_reference(
            db,
            storage_object_id=obj.id,
            ownership_scope=ownership_scope,
            company_id=company_id,
            owner_key=owner_key,
            entity_type=entity_type,
            entity_id=entity_id,
        )
        db.flush()
        return obj

    @staticmethod
    def _record_worker_storage_audit(
        db: Session,
        *,
        company_id: Optional[int],
        branch_id: Optional[int],
        object_type: str,
        object_id: int,
        metadata: Dict[str, Any],
    ) -> None:
        """Emit sanitized worker/system permanent-deletion audit log without breaking storage lifecycle."""
        try:
            from app.audit import audit, ActorType
            from app.audit.events import DOCUMENT_PERMANENT_DELETE

            audit.record(
                db=db,
                action=DOCUMENT_PERMANENT_DELETE,
                actor_type=ActorType.SYSTEM,
                actor_id=None,
                company_id=company_id,
                branch_id=branch_id,
                object_type=object_type,
                object_id=object_id,
                metadata=metadata,
            )
            db.commit()
        except Exception as audit_err:
            db.rollback()
            logger.warning(f"Worker audit logging failed for {object_type} #{object_id}: {audit_err}")

    @staticmethod
    def retry_failed_deletions(db: Session, limit: int = 50) -> int:
        """
        Worker task: retry pending_delete / delete_failed objects & finalize pending docs.
        Guarantees at most one retry execution per StorageObject per worker cycle and uses
        SKIP LOCKED so concurrent workers do not double-process the same item.
        """
        from app.audit.events import ObjectType

        candidate_objs = (
            db.query(StorageObject.id)
            .filter(StorageObject.status.in_(("pending_delete", "delete_failed")))
            .order_by(StorageObject.updated_at.asc(), StorageObject.id.asc())
            .with_for_update(skip_locked=True)
            .limit(limit)
            .all()
        )
        obj_ids = [row[0] for row in candidate_objs]
        # Release any skip_locked scan lock cleanly before per-object commits
        db.rollback()

        retried = 0
        attempted_obj_ids: Set[int] = set()
        failed_obj_ids: Set[int] = set()

        for oid in obj_ids:
            if oid in attempted_obj_ids:
                continue
            attempted_obj_ids.add(oid)
            try:
                ok = StorageManager.execute_storage_object_purge(db, oid, actor_type="worker")
                refreshed = db.query(StorageObject).filter(StorageObject.id == oid).first()
                if ok:
                    retried += 1
                else:
                    failed_obj_ids.add(oid)
                if refreshed and refreshed.status in ("purged", "delete_failed"):
                    StorageManager._record_worker_storage_audit(
                        db,
                        company_id=refreshed.company_id,
                        branch_id=refreshed.branch_id,
                        object_type=ObjectType.STORAGE,
                        object_id=oid,
                        metadata={
                            "storage_object_id": oid,
                            "permanent_delete_status": refreshed.status,
                            "retry_attempts": int(refreshed.delete_attempts or 0),
                            "worker_operation": "retry_failed_storage_object",
                        },
                    )
            except Exception as err:
                db.rollback()
                failed_obj_ids.add(oid)
                logger.warning(f"Retry purge failed for StorageObject #{oid}: {err}")

        # Finalize any Document stuck in pending_delete/delete_failed, skipping docs whose
        # StorageObject already failed earlier in THIS same cycle.
        stuck_doc_rows = (
            db.query(Document.id)
            .filter(
                Document.permanent_delete_status.in_(("pending_delete", "delete_failed")),
                Document.purged_at.is_(None),
            )
            .order_by(Document.id.asc())
            .with_for_update(skip_locked=True)
            .limit(limit)
            .all()
        )
        stuck_doc_ids = [row[0] for row in stuck_doc_rows]
        db.rollback()

        for did in stuck_doc_ids:
            doc_obj_ids = {
                r[0]
                for r in (
                    db.query(StorageObjectReference.storage_object_id)
                    .filter(
                        StorageObjectReference.entity_type == "document",
                        StorageObjectReference.entity_id == str(did),
                        StorageObjectReference.lifecycle_state != "purged",
                    )
                    .all()
                )
            }
            if doc_obj_ids & failed_obj_ids:
                # Already attempted and failed this cycle; defer to next worker cycle
                continue
            try:
                doc_row = db.query(Document).filter(Document.id == did).first()
                if not doc_row or doc_row.purged_at is not None:
                    continue
                res = StorageManager.permanently_delete_document(db, document_id=did, actor_type="worker")
                if res.get("status") == "delete_failed":
                    failed_obj_ids.update(doc_obj_ids)
                if res.get("status") in ("purged", "delete_failed"):
                    StorageManager._record_worker_storage_audit(
                        db,
                        company_id=doc_row.company_id,
                        branch_id=doc_row.branch_id,
                        object_type=ObjectType.DOCUMENT,
                        object_id=did,
                        metadata={
                            "document_id": did,
                            "permanent_delete_status": res.get("status"),
                            "released_bytes": int(res.get("released_bytes") or 0),
                            "worker_operation": "retry_failed_document",
                        },
                    )
            except Exception as err:
                db.rollback()
                failed_obj_ids.update(doc_obj_ids)
                logger.warning(f"Retry finalize failed for Document #{did}: {err}")
        return retried

    @staticmethod
    def purge_expired_trash(db: Session, limit: int = 100) -> int:
        """
        Worker task: permanently delete soft-deleted documents past `scheduled_purge_at`.
        Uses SQL retention-protection exclusion + keyset pagination so protected/blocked
        documents never starve later eligible documents.
        """
        from app.audit.events import ObjectType

        now = datetime.utcnow()
        purged = 0
        scanned = 0
        max_scan = max(limit * 5, 500)
        cursor_ts: Optional[datetime] = None
        cursor_id: int = 0

        gen_inv_doc_ids = db.query(Invoice.document_id).filter(
            Invoice.kind == "generated",
            Invoice.document_id.isnot(None),
        )
        protected_ref_doc_ids = (
            db.query(StorageObjectReference.entity_id)
            .join(StorageObject, StorageObject.id == StorageObjectReference.storage_object_id)
            .filter(
                StorageObjectReference.entity_type == "document",
                StorageObjectReference.lifecycle_state != "purged",
                or_(
                    StorageObjectReference.is_retention_protected.is_(True),
                    StorageObject.is_retention_protected.is_(True),
                ),
            )
        )

        while purged < limit and scanned < max_scan:
            q = db.query(Document.id, Document.scheduled_purge_at).filter(
                Document.deleted_at.isnot(None),
                Document.purged_at.is_(None),
                Document.scheduled_purge_at.isnot(None),
                Document.scheduled_purge_at <= now,
                Document.permanent_delete_status.is_(None),
                ~Document.id.in_(gen_inv_doc_ids),
                ~cast(Document.id, String).in_(protected_ref_doc_ids),
            )
            if cursor_ts is not None:
                q = q.filter(
                    or_(
                        Document.scheduled_purge_at > cursor_ts,
                        and_(
                            Document.scheduled_purge_at == cursor_ts,
                            Document.id > cursor_id,
                        ),
                    )
                )
            batch = (
                q.order_by(Document.scheduled_purge_at.asc(), Document.id.asc())
                .limit(limit)
                .all()
            )
            if not batch:
                break

            for did, sched_ts in batch:
                cursor_ts = sched_ts
                cursor_id = did
                scanned += 1
                doc_meta = db.query(Document.company_id, Document.branch_id).filter(Document.id == did).first()
                comp_id = doc_meta[0] if doc_meta else None
                br_id = doc_meta[1] if doc_meta else None
                try:
                    res = StorageManager.permanently_delete_document(db, document_id=did, actor_type="system")
                    status_val = res.get("status")
                    if status_val == "purged":
                        purged += 1
                    if status_val in ("purged", "delete_failed"):
                        StorageManager._record_worker_storage_audit(
                            db,
                            company_id=comp_id,
                            branch_id=br_id,
                            object_type=ObjectType.DOCUMENT,
                            object_id=did,
                            metadata={
                                "document_id": did,
                                "permanent_delete_status": status_val,
                                "released_bytes": int(res.get("released_bytes") or 0),
                                "worker_operation": "purge_expired_trash",
                                "reason": "trash_retention_expired",
                            },
                        )
                    if purged >= limit:
                        break
                except ImmutableRetentionProtectedError:
                    logger.info(f"Skipping automatic Trash purge for retention-protected Document #{did}")
                    db.rollback()
                except Exception as err:
                    db.rollback()
                    logger.warning(f"Auto Trash purge error for Document #{did}: {err}")
        return purged

    # ── Onboarding Transfer ───────────────────────────────────────────────────

    @staticmethod
    def transfer_onboarding_to_company(
        db: Session,
        *,
        onboarding: CompanyOnboarding,
        company: Company,
        actor_id: Optional[int] = None,
    ) -> int:
        """
        Safely promote pre-approval onboarding files into the newly provisioned company:
        - Copies from onboarding storage -> canonical company storage key `{company.id}/onboarding/...`
        - Verifies SHA-256 before updating owner_key (`ON UPDATE CASCADE` updates references!)
        - Sets `counts_toward_quota=True` and updates `company.storage_used_bytes` + ledger.
        Preserves files even if company initially starts over quota after transfer.
        """
        old_owner_key = build_owner_key("onboarding", onboarding.id)
        new_owner_key = build_owner_key("company", company.id)

        company = db.query(Company).filter(Company.id == company.id).with_for_update().first()
        objs = (
            db.query(StorageObject)
            .filter(StorageObject.owner_key == old_owner_key, StorageObject.status != "purged")
            .with_for_update()
            .all()
        )
        # Ensure any onboarding JSON docs missing a StorageObject row are also captured
        onb_docs = onboarding.uploaded_documents or {}
        primary_doc_adp = get_storage_adapter()
        transferred = 0

        # Build lookup from doc_type -> obj or file
        for doc_type, meta in list(onb_docs.items()):
            s_key = meta.get("storage_key") if isinstance(meta, dict) else None
            if not s_key:
                continue
            obj = next((o for o in objs if o.storage_key == s_key), None)
            onb_adp, resolved_key = StorageManager.resolve_readable_adapter(s_key, db=db, onboarding=True)
            if not onb_adp.exists(resolved_key):
                continue

            data = onb_adp.read(resolved_key)
            src_sha = compute_sha256_bytes(data)
            ext = Path(s_key).suffix or ".bin"
            new_key = f"{company.id}/onboarding/{uuid.uuid4().hex}_{doc_type}{ext}"
            primary_doc_adp.save(new_key, data)
            dst_info = primary_doc_adp.stat_and_hash(new_key)
            if dst_info["sha256"] != src_sha:
                primary_doc_adp.delete(new_key)
                raise StorageIntegrityError(f"Checksum mismatch copying onboarding doc {doc_type}")

            if obj:
                obj.ownership_scope = "company"
                obj.company_id = company.id
                obj.owner_key = new_owner_key
                obj.storage_backend = "local"
                obj.storage_key = new_key
                obj.canonical_path = dst_info["canonical_path"]
                obj.stored_filename = os.path.basename(new_key)
                obj.size_bytes = int(dst_info["size_bytes"])
                obj.expected_size_bytes = int(dst_info["size_bytes"])
                obj.sha256 = src_sha
                obj.counts_toward_quota = True

                # Update references ownership_scope & company_id (owner_key cascades or match explicitly)
                for ref in obj.references:
                    ref.ownership_scope = "company"
                    ref.company_id = company.id
                    ref.owner_key = new_owner_key
                for rep in obj.replicas:
                    rep.status = "pending_cleanup"
                db.add(
                    StorageObjectReplica(
                        storage_object_id=obj.id,
                        storage_backend="local",
                        root_path=primary_doc_adp.root_path,
                        storage_key=new_key,
                        canonical_path=dst_info["canonical_path"],
                        is_primary=True,
                        size_bytes=int(dst_info["size_bytes"]),
                        sha256=src_sha,
                        status="active",
                        verified_at=datetime.utcnow(),
                    )
                )
            else:
                obj = StorageObject(
                    ownership_scope="company",
                    company_id=company.id,
                    owner_key=new_owner_key,
                    storage_backend="local",
                    storage_key=new_key,
                    canonical_path=dst_info["canonical_path"],
                    category="onboarding_document",
                    counts_toward_quota=True,
                    original_filename=meta.get("filename") if isinstance(meta, dict) else os.path.basename(s_key),
                    stored_filename=os.path.basename(new_key),
                    mime_type=meta.get("mime_type") if isinstance(meta, dict) else None,
                    size_bytes=int(dst_info["size_bytes"]),
                    expected_size_bytes=int(dst_info["size_bytes"]),
                    sha256=src_sha,
                    status="active",
                )
                db.add(obj)
                db.flush()
                db.add(
                    StorageObjectReplica(
                        storage_object_id=obj.id,
                        storage_backend="local",
                        root_path=primary_doc_adp.root_path,
                        storage_key=new_key,
                        canonical_path=dst_info["canonical_path"],
                        is_primary=True,
                        size_bytes=int(dst_info["size_bytes"]),
                        sha256=src_sha,
                        status="active",
                        verified_at=datetime.utcnow(),
                    )
                )
                db.add(
                    StorageObjectReference(
                        storage_object_id=obj.id,
                        ownership_scope="company",
                        company_id=company.id,
                        owner_key=new_owner_key,
                        entity_type="onboarding_document",
                        entity_id=f"{onboarding.id}:{doc_type}",
                        lifecycle_state="active",
                    )
                )

            company.storage_used_bytes = int(company.storage_used_bytes) + int(dst_info["size_bytes"])
            _record_ledger_idempotent(
                db,
                company_id=company.id,
                storage_object_id=obj.id,
                event_type="onboarding_transfer",
                delta_bytes=int(dst_info["size_bytes"]),
                balance_after_bytes=int(company.storage_used_bytes),
                idempotency_key=f"onb_xfer:{onboarding.id}:{obj.id}",
                actor_type="master_admin" if actor_id else "system",
                actor_id=actor_id,
                description=f"Transferred onboarding {doc_type} document into company #{company.id}",
            )
            # Remove old onboarding copy once verified in canonical company root
            onb_adp.delete(resolved_key)
            transferred += 1

        db.flush()
        return transferred

    # ── Backfill, Reconciliation, Missing Recovery & Replica Cleanup ──────────

    @staticmethod
    def _find_all_disk_copies(
        storage_key: str,
        *,
        onboarding: bool = False,
    ) -> List[Tuple[LocalStorageAdapter, Dict[str, Any], bool]]:
        """Locate all physical copies across canonical (first) and legacy roots."""
        results: List[Tuple[LocalStorageAdapter, Dict[str, Any], bool]] = []
        if onboarding:
            primary = get_onboarding_storage_adapter()
            if primary.exists(storage_key):
                results.append((primary, primary.stat_and_hash(storage_key), True))
            for leg in get_legacy_onboarding_adapters():
                if leg.exists(storage_key):
                    results.append((leg, leg.stat_and_hash(storage_key), False))
            return results

        primary = get_storage_adapter()
        if primary.exists(storage_key):
            results.append((primary, primary.stat_and_hash(storage_key), True))
        for leg in get_legacy_storage_adapters():
            if leg.exists(storage_key):
                results.append((leg, leg.stat_and_hash(storage_key), False))
        return results

    @staticmethod
    def _upsert_backfill_asset(
        db: Session,
        run: StorageReconciliationRun,
        *,
        ownership_scope: str,
        company_id: Optional[int],
        onboarding_id: Optional[int] = None,
        branch_id: Optional[int] = None,
        storage_key: str,
        category: str,
        entity_type: str,
        entity_id: str,
        expected_size: int = 0,
        original_filename: Optional[str] = None,
        mime_type: Optional[str] = None,
        lifecycle_state: str = "active",
        deleted_at: Optional[datetime] = None,
        scheduled_purge_at: Optional[datetime] = None,
        counts_toward_quota: bool = True,
        is_retention_protected: bool = False,
        retention_reason: Optional[str] = None,
    ) -> StorageObject:
        owner_key = build_owner_key(ownership_scope, company_id if ownership_scope == "company" else onboarding_id)
        backend_name = "local_onboarding" if ownership_scope == "onboarding" else "local"

        disk_copies = StorageManager._find_all_disk_copies(
            storage_key, onboarding=(ownership_scope == "onboarding")
        )

        obj = (
            db.query(StorageObject)
            .filter(
                StorageObject.storage_backend == backend_name,
                StorageObject.storage_key == storage_key,
                StorageObject.status != "purged",
            )
            .first()
        )

        if not disk_copies:
            # Missing physical file: preserve business record, size_bytes=0, flag discrepancy
            if not obj:
                obj = StorageObject(
                    ownership_scope=ownership_scope,
                    company_id=company_id,
                    owner_key=owner_key,
                    branch_id=branch_id,
                    storage_backend=backend_name,
                    storage_key=storage_key,
                    canonical_path=None,
                    category=category,
                    counts_toward_quota=counts_toward_quota,
                    is_retention_protected=is_retention_protected,
                    retention_reason=retention_reason,
                    original_filename=original_filename,
                    stored_filename=os.path.basename(storage_key),
                    mime_type=mime_type,
                    size_bytes=0,
                    expected_size_bytes=max(0, int(expected_size or 0)),
                    sha256=None,
                    status="missing",
                    deleted_at=deleted_at,
                    scheduled_purge_at=scheduled_purge_at,
                )
                db.add(obj)
                db.flush()
            else:
                obj.expected_size_bytes = obj.expected_size_bytes or max(int(obj.size_bytes or 0), int(expected_size or 0))
                if obj.status != "missing":
                    obj.size_bytes = 0
                    obj.status = "missing"
                    obj.reconciliation_epoch += 1

            StorageManager.attach_reference(
                db,
                storage_object_id=obj.id,
                ownership_scope=ownership_scope,
                company_id=company_id,
                owner_key=owner_key,
                entity_type=entity_type,
                entity_id=str(entity_id),
                lifecycle_state=lifecycle_state,
                is_retention_protected=is_retention_protected,
                retention_reason=retention_reason,
            )

            existing_open = (
                db.query(StorageReconciliationItem)
                .filter(
                    StorageReconciliationItem.storage_object_id == obj.id,
                    StorageReconciliationItem.discrepancy_type == "missing_physical_file",
                    StorageReconciliationItem.resolution_status == "open",
                )
                .first()
            )
            if not existing_open:
                db.add(
                    StorageReconciliationItem(
                        run_id=run.id,
                        company_id=company_id,
                        storage_object_id=obj.id,
                        discrepancy_type="missing_physical_file",
                        severity="high",
                        resolution_status="open",
                        details_json={
                            "storage_key": storage_key,
                            "entity_type": entity_type,
                            "entity_id": str(entity_id),
                            "expected_size_bytes": obj.expected_size_bytes,
                            "category": category,
                        },
                    )
                )
            return obj

        # Physical copy (or legacy mirror copies) exist on disk
        primary_adp, primary_info, is_canonical = disk_copies[0]
        actual_size = int(primary_info["size_bytes"])
        actual_sha = primary_info["sha256"]
        target_status = "soft_deleted" if lifecycle_state == "soft_deleted" else "active"

        if not obj:
            obj = StorageObject(
                ownership_scope=ownership_scope,
                company_id=company_id,
                owner_key=owner_key,
                branch_id=branch_id,
                storage_backend=backend_name,
                storage_key=storage_key,
                canonical_path=primary_info["canonical_path"],
                category=category,
                counts_toward_quota=counts_toward_quota,
                is_retention_protected=is_retention_protected,
                retention_reason=retention_reason,
                original_filename=original_filename,
                stored_filename=os.path.basename(storage_key),
                mime_type=mime_type,
                size_bytes=actual_size,
                expected_size_bytes=actual_size,
                sha256=actual_sha,
                status=target_status,
                deleted_at=deleted_at,
                scheduled_purge_at=scheduled_purge_at,
            )
            db.add(obj)
            db.flush()
        else:
            if obj.owner_key != owner_key:
                raise StorageTenantIsolationError("StorageObject ownership mismatch during backfill")
            obj.size_bytes = actual_size
            obj.expected_size_bytes = obj.expected_size_bytes or actual_size
            obj.sha256 = obj.sha256 or actual_sha
            obj.canonical_path = primary_info["canonical_path"]
            if obj.status in ("missing", "soft_deleted", "active"):
                obj.status = target_status
            if is_retention_protected:
                obj.is_retention_protected = True
                if retention_reason:
                    obj.retention_reason = retention_reason
            if counts_toward_quota and not obj.counts_toward_quota:
                obj.counts_toward_quota = True

        # Register every replica found (canonical & legacy mirrors)
        for idx, (adp, info, is_can) in enumerate(disk_copies):
            cp = info["canonical_path"]
            rep = (
                db.query(StorageObjectReplica)
                .filter(StorageObjectReplica.canonical_path == cp, StorageObjectReplica.status != "removed")
                .first()
            )
            if not rep:
                db.add(
                    StorageObjectReplica(
                        storage_object_id=obj.id,
                        storage_backend=backend_name,
                        root_path=adp.root_path,
                        storage_key=storage_key,
                        canonical_path=cp,
                        is_primary=(is_can or idx == 0),
                        size_bytes=int(info["size_bytes"]),
                        sha256=info["sha256"],
                        status="active",
                        verified_at=datetime.utcnow(),
                    )
                )
            else:
                rep.status = "active"
                rep.verified_at = datetime.utcnow()

        ref = StorageManager.attach_reference(
            db,
            storage_object_id=obj.id,
            ownership_scope=ownership_scope,
            company_id=company_id,
            owner_key=owner_key,
            entity_type=entity_type,
            entity_id=str(entity_id),
            lifecycle_state=lifecycle_state,
            is_retention_protected=is_retention_protected,
            retention_reason=retention_reason,
        )
        if deleted_at and ref.lifecycle_state == "soft_deleted":
            ref.deleted_at = deleted_at
            ref.scheduled_purge_at = scheduled_purge_at

        # Flag duplicate legacy replica if >1 replica exists
        if len(disk_copies) > 1:
            existing_dup = (
                db.query(StorageReconciliationItem)
                .filter(
                    StorageReconciliationItem.storage_object_id == obj.id,
                    StorageReconciliationItem.discrepancy_type == "legacy_duplicate_replica",
                    StorageReconciliationItem.resolution_status == "open",
                )
                .first()
            )
            if not existing_dup:
                db.add(
                    StorageReconciliationItem(
                        run_id=run.id,
                        company_id=company_id,
                        storage_object_id=obj.id,
                        discrepancy_type="legacy_duplicate_replica",
                        severity="low",
                        resolution_status="open",
                        details_json={
                            "storage_key": storage_key,
                            "replica_paths": [d[1]["canonical_path"] for d in disk_copies],
                        },
                    )
                )

        return obj

    @staticmethod
    def run_backfill(
        db: Session,
        *,
        company_id: Optional[int] = None,
        triggered_by: Optional[int] = None,
        activate: bool = True,
    ) -> Dict[str, Any]:
        """
        Idempotently scan all existing persistent entities across canonical and legacy storage roots,
        populate `storage_objects`, `storage_object_references`, `storage_object_replicas`,
        detect missing files & legacy mirrors, and synchronize `companies.storage_used_bytes`.
        """
        run = StorageReconciliationRun(
            trigger_type="backfill",
            triggered_by=triggered_by,
            company_id=company_id,
            status="running",
            summary_json={},
        )
        db.add(run)
        db.flush()

        retention_days = StorageManager.get_trash_retention_days(db)
        counts = {
            "documents": 0,
            "thumbnails": 0,
            "supplier_copies": 0,
            "sales_invoices": 0,
            "legacy_invoices": 0,
            "signatures": 0,
            "temp_signatures": 0,
            "logos": 0,
            "onboardings": 0,
            "missing_files": 0,
            "duplicate_replicas": 0,
        }

        # 1. Documents (both active & soft-deleted in Trash; skip purged)
        doc_q = db.query(Document).filter(Document.purged_at.is_(None))
        if company_id is not None:
            doc_q = doc_q.filter(Document.company_id == company_id)
        for doc in doc_q.all():
            is_soft = doc.deleted_at is not None
            sched = doc.scheduled_purge_at
            if is_soft and sched is None:
                sched = doc.deleted_at + timedelta(days=retention_days)
                doc.scheduled_purge_at = sched
            if doc.storage_key:
                obj = StorageManager._upsert_backfill_asset(
                    db,
                    run,
                    ownership_scope="company",
                    company_id=doc.company_id,
                    branch_id=doc.branch_id,
                    storage_key=doc.storage_key,
                    category="uploaded_document",
                    entity_type="document",
                    entity_id=str(doc.id),
                    expected_size=int(doc.file_size or 0),
                    original_filename=doc.original_filename,
                    mime_type=doc.mime_type,
                    lifecycle_state="soft_deleted" if is_soft else "active",
                    deleted_at=doc.deleted_at,
                    scheduled_purge_at=sched,
                    counts_toward_quota=True,
                )
                counts["documents"] += 1
                if obj.status == "missing":
                    counts["missing_files"] += 1

                # Cached thumbnail if generated on disk
                thumb_key = f"{doc.storage_key}_thumb_200.jpg"
                if StorageManager._find_all_disk_copies(thumb_key):
                    StorageManager._upsert_backfill_asset(
                        db,
                        run,
                        ownership_scope="company",
                        company_id=doc.company_id,
                        branch_id=doc.branch_id,
                        storage_key=thumb_key,
                        category="thumbnail",
                        entity_type="document_thumbnail",
                        entity_id=str(doc.id),
                        mime_type="image/jpeg",
                        lifecycle_state="soft_deleted" if is_soft else "active",
                        deleted_at=doc.deleted_at,
                        scheduled_purge_at=sched,
                        counts_toward_quota=True,
                    )
                    counts["thumbnails"] += 1

        # 2. SupplierInvoiceCopy PDFs
        sc_q = db.query(SupplierInvoiceCopy)
        if company_id is not None:
            sc_q = sc_q.filter(SupplierInvoiceCopy.company_id == company_id)
        for sc in sc_q.all():
            doc = db.query(Document).filter(Document.id == sc.document_id).first()
            is_soft = bool(doc and doc.deleted_at is not None)
            StorageManager._upsert_backfill_asset(
                db,
                run,
                ownership_scope="company",
                company_id=sc.company_id,
                branch_id=doc.branch_id if doc else None,
                storage_key=sc.pdf_storage_key,
                category="supplier_copy_pdf",
                entity_type="supplier_invoice_copy",
                entity_id=str(sc.id),
                mime_type="application/pdf",
                lifecycle_state="soft_deleted" if is_soft else "active",
                deleted_at=doc.deleted_at if doc else None,
                scheduled_purge_at=doc.scheduled_purge_at if doc else None,
                counts_toward_quota=True,
            )
            counts["supplier_copies"] += 1

        # 3. OutboundSalesInvoice PDFs (protected if approved/cancelled)
        inv_q = db.query(Invoice).filter(Invoice.kind == "generated")
        if company_id is not None:
            inv_q = inv_q.filter(Invoice.company_id == company_id)
        for inv in inv_q.all():
            s_key = (inv.sales_detail.pdf_storage_key if inv.sales_detail else None) or inv.pdf_filename
            if not s_key:
                continue
            protected = inv.status in ("approved", "cancelled")
            reason = f"{inv.status}_sales_invoice" if protected else None
            StorageManager._upsert_backfill_asset(
                db,
                run,
                ownership_scope="company",
                company_id=inv.company_id,
                branch_id=inv.branch_id,
                storage_key=s_key,
                category="sales_invoice_pdf",
                entity_type="invoice",
                entity_id=str(inv.id),
                expected_size=int(inv.file_size or 0),
                mime_type="application/pdf",
                lifecycle_state="active",
                counts_toward_quota=True,
                is_retention_protected=protected,
                retention_reason=reason,
            )
            counts["sales_invoices"] += 1

        # 4. Legacy Invoice PDFs (kind='copy' with pdf_filename and no SupplierInvoiceCopy pointing to same key)
        leg_inv_q = db.query(Invoice).filter(Invoice.kind == "copy", Invoice.pdf_filename.isnot(None))
        if company_id is not None:
            leg_inv_q = leg_inv_q.filter(Invoice.company_id == company_id)
        for inv in leg_inv_q.all():
            if not inv.pdf_filename:
                continue
            doc = db.query(Document).filter(Document.id == inv.document_id).first() if inv.document_id else None
            is_soft = bool(doc and doc.deleted_at is not None)
            if StorageManager._find_all_disk_copies(inv.pdf_filename):
                StorageManager._upsert_backfill_asset(
                    db,
                    run,
                    ownership_scope="company",
                    company_id=inv.company_id,
                    branch_id=inv.branch_id,
                    storage_key=inv.pdf_filename,
                    category="supplier_copy_pdf",
                    entity_type="invoice",
                    entity_id=str(inv.id),
                    expected_size=int(inv.file_size or 0),
                    mime_type="application/pdf",
                    lifecycle_state="soft_deleted" if is_soft else "active",
                    deleted_at=doc.deleted_at if doc else None,
                    scheduled_purge_at=doc.scheduled_purge_at if doc else None,
                    counts_toward_quota=True,
                )
                counts["legacy_invoices"] += 1

        # 5. SalesInvoiceSignatures (protected if linked invoice is approved/cancelled)
        sig_q = db.query(SalesInvoiceSignature)
        if company_id is not None:
            sig_q = sig_q.filter(SalesInvoiceSignature.company_id == company_id)
        for sig in sig_q.all():
            inv = db.query(Invoice).filter(Invoice.id == sig.invoice_id).first()
            protected = bool(inv and inv.kind == "generated" and inv.status in ("approved", "cancelled"))
            StorageManager._upsert_backfill_asset(
                db,
                run,
                ownership_scope="company",
                company_id=sig.company_id,
                branch_id=inv.branch_id if inv else None,
                storage_key=sig.storage_key,
                category="signature_image",
                entity_type="sales_invoice_signature",
                entity_id=str(sig.id),
                expected_size=int(sig.file_size or 0),
                original_filename=sig.original_filename,
                mime_type=sig.mime_type,
                lifecycle_state="active",
                counts_toward_quota=True,
                is_retention_protected=protected,
                retention_reason="approved_invoice_signature" if protected else None,
            )
            counts["signatures"] += 1

        # 6. TemporarySignatureUpload (tracked, NOT counted toward quota)
        tsig_q = db.query(TemporarySignatureUpload)
        if company_id is not None:
            tsig_q = tsig_q.filter(TemporarySignatureUpload.company_id == company_id)
        for tsig in tsig_q.all():
            if StorageManager._find_all_disk_copies(tsig.storage_key):
                StorageManager._upsert_backfill_asset(
                    db,
                    run,
                    ownership_scope="company",
                    company_id=tsig.company_id,
                    branch_id=tsig.branch_id,
                    storage_key=tsig.storage_key,
                    category="temporary",
                    entity_type="temporary_signature_upload",
                    entity_id=tsig.upload_token_hash,
                    expected_size=int(tsig.file_size or 0),
                    original_filename=tsig.original_filename,
                    mime_type=tsig.mime_type,
                    lifecycle_state="active",
                    counts_toward_quota=False,
                )
                counts["temp_signatures"] += 1

        # 7. Company Logos (discover company_logos/{cid}_logo*)
        comp_q = db.query(Company)
        if company_id is not None:
            comp_q = comp_q.filter(Company.id == company_id)
        for comp in comp_q.all():
            for ext in ("png", "jpg", "jpeg", "webp"):
                lkey = f"company_logos/{comp.id}_logo.{ext}"
                if StorageManager._find_all_disk_copies(lkey):
                    StorageManager._upsert_backfill_asset(
                        db,
                        run,
                        ownership_scope="company",
                        company_id=comp.id,
                        storage_key=lkey,
                        category="company_logo",
                        entity_type="company_logo",
                        entity_id=str(comp.id),
                        mime_type=f"image/{'jpeg' if ext == 'jpg' else ext}",
                        lifecycle_state="active",
                        counts_toward_quota=True,
                    )
                    counts["logos"] += 1

        # 8. Unapproved CompanyOnboardings (onboarding-scoped, not counted toward quota)
        if company_id is None:
            for onb in db.query(CompanyOnboarding).filter(CompanyOnboarding.company_id.is_(None)).all():
                for doc_type, meta in (onb.uploaded_documents or {}).items():
                    s_key = meta.get("storage_key") if isinstance(meta, dict) else None
                    if not s_key:
                        continue
                    StorageManager._upsert_backfill_asset(
                        db,
                        run,
                        ownership_scope="onboarding",
                        company_id=None,
                        onboarding_id=onb.id,
                        storage_key=s_key,
                        category="onboarding_document",
                        entity_type="onboarding_document",
                        entity_id=f"{onb.id}:{doc_type}",
                        expected_size=int(meta.get("file_size") or 0) if isinstance(meta, dict) else 0,
                        original_filename=meta.get("filename") if isinstance(meta, dict) else None,
                        mime_type=meta.get("mime_type") if isinstance(meta, dict) else None,
                        lifecycle_state="active",
                        counts_toward_quota=False,
                    )
                    counts["onboardings"] += 1

        # 9. Sync authoritative company counters from StorageObjects
        sync_q = db.query(Company)
        if company_id is not None:
            sync_q = sync_q.filter(Company.id == company_id)
        for comp in sync_q.with_for_update().all():
            computed_used = (
                db.query(func.coalesce(func.sum(StorageObject.size_bytes), 0))
                .filter(
                    StorageObject.ownership_scope == "company",
                    StorageObject.company_id == comp.id,
                    StorageObject.counts_toward_quota.is_(True),
                    StorageObject.status.in_(ACTIVE_QUOTA_OBJECT_STATUSES),
                )
                .scalar()
                or 0
            )
            computed_used = int(computed_used)
            old_used = int(comp.storage_used_bytes or 0)
            delta = computed_used - old_used
            comp.storage_used_bytes = computed_used
            if delta != 0:
                _record_ledger_idempotent(
                    db,
                    company_id=comp.id,
                    event_type="backfill",
                    delta_bytes=delta,
                    balance_after_bytes=computed_used,
                    idempotency_key=f"backfill:{comp.id}:run{run.id}",
                    actor_type="master_admin" if triggered_by else "system",
                    actor_id=triggered_by,
                    description=f"Backfill storage accounting sync ({old_used} -> {computed_used})",
                )

        if activate:
            StorageManager.set_architecture_mode(db, "active")
        elif StorageManager.get_architecture_mode(db) == "legacy":
            StorageManager.set_architecture_mode(db, "backfilled")

        counts["duplicate_replicas"] = (
            db.query(StorageReconciliationItem)
            .filter(
                StorageReconciliationItem.run_id == run.id,
                StorageReconciliationItem.discrepancy_type == "legacy_duplicate_replica",
            )
            .count()
        )
        run.status = "completed"
        run.summary_json = counts
        run.completed_at = datetime.utcnow()
        db.commit()
        return {"run_id": run.id, "summary": counts, "architecture_mode": StorageManager.get_architecture_mode(db)}

    @staticmethod
    def reconcile_storage(
        db: Session,
        *,
        company_id: Optional[int] = None,
        triggered_by: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Full reconciliation pass:
        1. Detects missing files (`active`/`soft_deleted` -> `missing`), decrementing quota once per epoch.
        2. Detects restored missing files (`missing` -> `active`/`soft_deleted`), verifying hash & restoring quota once.
        3. Expires stale reservations & retries failed deletions.
        4. Corrects any counter drift on `companies.storage_used_bytes` idempotently.
        """
        StorageManager.expire_stale_reservations(db)
        StorageManager.retry_failed_deletions(db)

        run = StorageReconciliationRun(
            trigger_type="manual" if triggered_by else "scheduled",
            triggered_by=triggered_by,
            company_id=company_id,
            status="running",
            summary_json={},
        )
        db.add(run)
        db.flush()

        stats = {
            "checked_objects": 0,
            "newly_missing": 0,
            "restored_missing": 0,
            "checksum_mismatch": 0,
            "counters_corrected": 0,
        }

        _quota_counted_categories = (
            "uploaded_document",
            "supplier_invoice_copy",
            "generated_invoice",
            "signature",
            "company_logo",
        )
        obj_q = (
            db.query(StorageObject)
            .filter(StorageObject.status.in_(("active", "soft_deleted", "missing")))
        )
        if company_id is not None:
            obj_q = obj_q.filter(StorageObject.company_id == company_id)

        for obj_row in obj_q.order_by(StorageObject.id.asc()).all():
            stats["checked_objects"] += 1
            comp = None
            if obj_row.company_id is not None:
                comp = db.query(Company).filter(Company.id == obj_row.company_id).with_for_update().first()
            obj = (
                db.query(StorageObject)
                .filter(StorageObject.id == obj_row.id)
                .with_for_update()
                .first()
            )
            if not obj:
                continue

            if (
                obj.ownership_scope == "company"
                and obj.category in _quota_counted_categories
                and not obj.counts_toward_quota
            ):
                has_live_ref = (
                    db.query(StorageObjectReference.id)
                    .filter(
                        StorageObjectReference.storage_object_id == obj.id,
                        StorageObjectReference.lifecycle_state != "purged",
                    )
                    .first()
                    is not None
                )
                if has_live_ref:
                    obj.counts_toward_quota = True
                    db.flush()

            if obj.storage_backend == "s3":
                from app.services.platform_storage_service import PlatformStorageService

                s3_adp = PlatformStorageService.get_s3_adapter_if_configured(db)
                copies = []
                if s3_adp is not None:
                    try:
                        if s3_adp.exists(obj.storage_key):
                            s3_info = s3_adp.stat_and_hash(obj.storage_key)
                            copies = [(s3_adp, s3_info, True)]
                    except Exception:
                        copies = []
            else:
                copies = StorageManager._find_all_disk_copies(
                    obj.storage_key, onboarding=(obj.ownership_scope == "onboarding")
                )

            if obj.status in ("active", "soft_deleted") and not copies:
                # Newly disappeared physical file
                lost_bytes = int(obj.size_bytes or 0)
                obj.expected_size_bytes = obj.expected_size_bytes or lost_bytes
                obj.size_bytes = 0
                obj.status = "missing"
                obj.reconciliation_epoch += 1
                for rep in obj.replicas:
                    if rep.status in ("active", "pending_cleanup"):
                        rep.status = "missing"

                if comp is not None and lost_bytes > 0 and obj.counts_toward_quota:
                    comp.storage_used_bytes = max(0, int(comp.storage_used_bytes) - lost_bytes)
                    _record_ledger_idempotent(
                        db,
                        company_id=comp.id,
                        storage_object_id=obj.id,
                        event_type="reconcile_missing",
                        delta_bytes=-lost_bytes,
                        balance_after_bytes=int(comp.storage_used_bytes),
                        idempotency_key=f"reconcile_missing:{obj.id}:ep{obj.reconciliation_epoch}",
                        actor_type="master_admin" if triggered_by else "system",
                        actor_id=triggered_by,
                        description=f"Physical file missing during reconciliation ({obj.storage_key})",
                    )

                db.add(
                    StorageReconciliationItem(
                        run_id=run.id,
                        company_id=obj.company_id,
                        storage_object_id=obj.id,
                        discrepancy_type="missing_physical_file",
                        severity="high",
                        resolution_status="open",
                        details_json={"storage_key": obj.storage_key, "epoch": obj.reconciliation_epoch},
                    )
                )
                stats["newly_missing"] += 1

            elif obj.status == "missing" and copies:
                # Physical file reappeared! Attempt reverse recovery
                primary_adp, info, _ = copies[0]
                actual_size = int(info["size_bytes"])
                actual_sha = info["sha256"]
                if obj.sha256 and actual_sha != obj.sha256:
                    db.add(
                        StorageReconciliationItem(
                            run_id=run.id,
                            company_id=obj.company_id,
                            storage_object_id=obj.id,
                            discrepancy_type="checksum_mismatch",
                            severity="high",
                            resolution_status="open",
                            details_json={
                                "expected_sha256": obj.sha256,
                                "actual_sha256": actual_sha,
                                "storage_key": obj.storage_key,
                            },
                        )
                    )
                    stats["checksum_mismatch"] += 1
                    continue

                StorageManager._apply_missing_object_restoration(
                    db,
                    obj=obj,
                    company=comp,
                    adapter=primary_adp,
                    info=info,
                    actor_id=triggered_by,
                )
                stats["restored_missing"] += 1

        # Authoritative counter drift check
        comp_q = db.query(Company)
        if company_id is not None:
            comp_q = comp_q.filter(Company.id == company_id)
        for comp in comp_q.with_for_update().all():
            computed_used = int(
                db.query(func.coalesce(func.sum(StorageObject.size_bytes), 0))
                .filter(
                    StorageObject.ownership_scope == "company",
                    StorageObject.company_id == comp.id,
                    StorageObject.counts_toward_quota.is_(True),
                    StorageObject.status.in_(ACTIVE_QUOTA_OBJECT_STATUSES),
                )
                .scalar()
                or 0
            )
            old_used = int(comp.storage_used_bytes or 0)
            if computed_used != old_used:
                delta = computed_used - old_used
                comp.storage_used_bytes = computed_used
                _record_ledger_idempotent(
                    db,
                    company_id=comp.id,
                    event_type="reconcile_counter",
                    delta_bytes=delta,
                    balance_after_bytes=computed_used,
                    idempotency_key=f"reconcile_counter:{comp.id}:run{run.id}",
                    actor_type="master_admin" if triggered_by else "system",
                    actor_id=triggered_by,
                    description=f"Counter drift corrected ({old_used} -> {computed_used})",
                )
                stats["counters_corrected"] += 1

        run.status = "completed"
        run.summary_json = stats
        run.completed_at = datetime.utcnow()
        db.commit()
        return {"run_id": run.id, "summary": stats}

    @staticmethod
    def _apply_missing_object_restoration(
        db: Session,
        *,
        obj: StorageObject,
        company: Optional[Company],
        adapter: LocalStorageAdapter,
        info: Dict[str, Any],
        actor_id: Optional[int] = None,
    ) -> StorageObject:
        actual_size = int(info["size_bytes"])
        actual_sha = info["sha256"]
        cp = info["canonical_path"]

        has_active_ref = (
            db.query(StorageObjectReference.id)
            .filter(
                StorageObjectReference.storage_object_id == obj.id,
                StorageObjectReference.lifecycle_state == "active",
            )
            .count()
            > 0
        )
        obj.status = "active" if has_active_ref else "soft_deleted"
        obj.size_bytes = actual_size
        obj.expected_size_bytes = actual_size
        obj.sha256 = obj.sha256 or actual_sha
        obj.canonical_path = cp
        obj.reconciliation_epoch += 1

        rep = (
            db.query(StorageObjectReplica)
            .filter(StorageObjectReplica.canonical_path == cp, StorageObjectReplica.status != "removed")
            .first()
        )
        if rep:
            rep.status = "active"
            rep.size_bytes = actual_size
            rep.sha256 = actual_sha
            rep.verified_at = datetime.utcnow()
        else:
            db.add(
                StorageObjectReplica(
                    storage_object_id=obj.id,
                    storage_backend=obj.storage_backend,
                    root_path=adapter.root_path,
                    storage_key=obj.storage_key,
                    canonical_path=cp,
                    is_primary=True,
                    size_bytes=actual_size,
                    sha256=actual_sha,
                    status="active",
                    verified_at=datetime.utcnow(),
                )
            )

        if company is not None and obj.counts_toward_quota and actual_size > 0:
            company.storage_used_bytes = int(company.storage_used_bytes) + actual_size
            _record_ledger_idempotent(
                db,
                company_id=company.id,
                storage_object_id=obj.id,
                event_type="reconcile_restore",
                delta_bytes=actual_size,
                balance_after_bytes=int(company.storage_used_bytes),
                idempotency_key=f"reconcile_restore:{obj.id}:ep{obj.reconciliation_epoch}",
                actor_type="master_admin" if actor_id else "system",
                actor_id=actor_id,
                description=f"Missing file restored at epoch {obj.reconciliation_epoch} ({obj.storage_key})",
            )

        now = datetime.utcnow()
        (
            db.query(StorageReconciliationItem)
            .filter(
                StorageReconciliationItem.storage_object_id == obj.id,
                StorageReconciliationItem.discrepancy_type.in_(("missing_physical_file", "checksum_mismatch")),
                StorageReconciliationItem.resolution_status == "open",
            )
            .update({"resolution_status": "resolved", "resolved_at": now, "resolved_by": actor_id}, synchronize_session=False)
        )
        db.flush()
        return obj

    @staticmethod
    def restore_missing_object(
        db: Session,
        *,
        storage_object_id: int,
        force: bool = False,
        restored_by: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Explicit reverse recovery for a `'missing'` StorageObject when its file reappears."""
        obj_peek = db.query(StorageObject).filter(StorageObject.id == storage_object_id).first()
        if not obj_peek:
            raise HTTPException(status_code=404, detail="Storage object not found")
        if obj_peek.status != "missing":
            raise HTTPException(status_code=409, detail=f"Storage object status is '{obj_peek.status}', not 'missing'")

        company = None
        if obj_peek.company_id is not None:
            company = db.query(Company).filter(Company.id == obj_peek.company_id).with_for_update().first()
        obj = (
            db.query(StorageObject)
            .filter(StorageObject.id == storage_object_id)
            .with_for_update()
            .first()
        )
        copies = StorageManager._find_all_disk_copies(
            obj.storage_key, onboarding=(obj.ownership_scope == "onboarding")
        )
        if not copies:
            raise HTTPException(status_code=404, detail="Physical file still missing on disk")

        primary_adp, info, _ = copies[0]
        if obj.sha256 and info["sha256"] != obj.sha256 and not force:
            raise StorageIntegrityError(
                f"Restored file SHA-256 ({info['sha256'][:12]}...) does not match expected ({obj.sha256[:12]}...)"
            )
        if force:
            obj.sha256 = info["sha256"]

        StorageManager._apply_missing_object_restoration(
            db,
            obj=obj,
            company=company,
            adapter=primary_adp,
            info=info,
            actor_id=restored_by,
        )
        db.commit()
        return {
            "storage_object_id": obj.id,
            "status": obj.status,
            "size_bytes": obj.size_bytes,
            "reconciliation_epoch": obj.reconciliation_epoch,
        }

    @staticmethod
    def cleanup_verified_legacy_replicas(
        db: Session,
        *,
        company_id: Optional[int] = None,
        triggered_by: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Copy-Before-Cleanup for legacy multi-root directories:
        1. If an object exists ONLY in a legacy root, copy it to canonical STORAGE_PATH and verify SHA-256.
        2. Once a canonical primary replica is verified on disk with identical SHA-256 + size,
           unlink redundant legacy replicas and mark their replica rows `'removed'`.
        Never adjusts quota (`storage_used_bytes` counts logical object once).
        """
        canonical_root = str(settings.canonical_storage_path)
        canonical_adp = get_storage_adapter()

        q = db.query(StorageObject).filter(
            StorageObject.ownership_scope == "company",
            StorageObject.status.in_(("active", "soft_deleted")),
        )
        if company_id is not None:
            q = q.filter(StorageObject.company_id == company_id)

        promoted_to_canonical = 0
        removed_legacy_replicas = 0
        errors: List[str] = []

        for obj in q.all():
            reps = (
                db.query(StorageObjectReplica)
                .filter(
                    StorageObjectReplica.storage_object_id == obj.id,
                    StorageObjectReplica.status.in_(("active", "pending_cleanup")),
                )
                .all()
            )
            canonical_rep = next(
                (r for r in reps if os.path.abspath(r.root_path) == os.path.abspath(canonical_root) and os.path.isfile(r.canonical_path)),
                None,
            )

            if not canonical_rep:
                # Find a readable legacy replica and copy + verify into canonical root
                src_rep = next((r for r in reps if os.path.isfile(r.canonical_path)), None)
                if not src_rep:
                    continue
                try:
                    data = Path(src_rep.canonical_path).read_bytes()
                    src_sha = compute_sha256_bytes(data)
                    if obj.sha256 and src_sha != obj.sha256:
                        errors.append(f"Obj #{obj.id}: source legacy sha256 mismatch")
                        continue
                    canonical_adp.save(obj.storage_key, data)
                    dst_info = canonical_adp.stat_and_hash(obj.storage_key)
                    if dst_info["sha256"] != src_sha or int(dst_info["size_bytes"]) != len(data):
                        canonical_adp.delete(obj.storage_key)
                        errors.append(f"Obj #{obj.id}: canonical copy verification failed")
                        continue
                    canonical_rep = StorageObjectReplica(
                        storage_object_id=obj.id,
                        storage_backend="local",
                        root_path=canonical_adp.root_path,
                        storage_key=obj.storage_key,
                        canonical_path=dst_info["canonical_path"],
                        is_primary=True,
                        size_bytes=int(dst_info["size_bytes"]),
                        sha256=dst_info["sha256"],
                        status="active",
                        verified_at=datetime.utcnow(),
                    )
                    db.add(canonical_rep)
                    obj.canonical_path = dst_info["canonical_path"]
                    promoted_to_canonical += 1
                    db.flush()
                except Exception as exc:
                    errors.append(f"Obj #{obj.id} promote failed: {exc}")
                    continue

            # Verify canonical primary is valid before removing non-canonical legacy copies
            if not canonical_rep or not os.path.isfile(canonical_rep.canonical_path):
                continue
            can_sha = compute_sha256_file(canonical_rep.canonical_path)
            if obj.sha256 and can_sha != obj.sha256:
                errors.append(f"Obj #{obj.id}: canonical sha mismatch, skipping legacy cleanup")
                continue

            canonical_rep.is_primary = True
            for rep in reps:
                if rep.id == canonical_rep.id:
                    continue
                if os.path.abspath(rep.root_path) == os.path.abspath(canonical_root):
                    continue
                try:
                    rep.status = "pending_cleanup"
                    db.flush()
                    if os.path.isfile(rep.canonical_path):
                        os.unlink(rep.canonical_path)
                    rep.status = "removed"
                    rep.removed_at = datetime.utcnow()
                    removed_legacy_replicas += 1
                except Exception as exc:
                    rep.last_error = str(exc)
                    errors.append(f"Replica #{rep.id} unlink failed: {exc}")

            (
                db.query(StorageReconciliationItem)
                .filter(
                    StorageReconciliationItem.storage_object_id == obj.id,
                    StorageReconciliationItem.discrepancy_type == "legacy_duplicate_replica",
                    StorageReconciliationItem.resolution_status == "open",
                )
                .update(
                    {"resolution_status": "resolved", "resolved_at": datetime.utcnow(), "resolved_by": triggered_by},
                    synchronize_session=False,
                )
            )

        db.commit()
        return {
            "promoted_to_canonical": promoted_to_canonical,
            "removed_legacy_replicas": removed_legacy_replicas,
            "errors": errors,
        }
