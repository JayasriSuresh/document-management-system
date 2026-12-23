"""
Company-Configurable Document Retention & Automatic Physical Deletion Service.

Responsibilities:
- Manage company-specific retention periods (`companies.document_retention_days`, default 365)
  and platform default (`PlatformSetting` key `'system_defaults'['document_retention_days']`).
- Evaluate document expiry from `Document.uploaded_at + retention_days` (UTC) for ALL documents
  (active folders, Trash, invoices, approved documents — no exceptions).
- Execute daily bounded-batch sweeps with PostgreSQL advisory locking + row-level `SKIP LOCKED`,
  dry-run support, retryable failure tracking, missing-storage reporting, and immutable audit logs.
- Delegate all physical storage deletion and reference counting to `StorageManager`.
"""

from datetime import datetime, timedelta, timezone
import logging
import math
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.audit import events
from app.audit.service import audit
from app.context import AuthContext
from app.models import Company, Document, PlatformSetting, RetentionJobRun, User
from app.services.storage_manager import StorageManager

logger = logging.getLogger("dms.services.retention")

DEFAULT_DOCUMENT_RETENTION_DAYS = 365
MIN_DOCUMENT_RETENTION_DAYS = 1
MAX_DOCUMENT_RETENTION_DAYS = 3650
RETENTION_ADVISORY_LOCK_KEY = 94827105


class RetentionService:
    @staticmethod
    def validate_retention_days(days: int) -> int:
        try:
            val = int(days)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Document retention period must be a positive integer.",
            )
        if val < MIN_DOCUMENT_RETENTION_DAYS or val > MAX_DOCUMENT_RETENTION_DAYS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Document retention period must be between {MIN_DOCUMENT_RETENTION_DAYS} "
                    f"and {MAX_DOCUMENT_RETENTION_DAYS} days."
                ),
            )
        return val

    @staticmethod
    def get_platform_default_retention_days(db: Session) -> int:
        row = db.query(PlatformSetting).filter(PlatformSetting.key == "system_defaults").first()
        if row and isinstance(row.value, dict):
            raw = row.value.get("document_retention_days")
            try:
                val = int(raw)
                if MIN_DOCUMENT_RETENTION_DAYS <= val <= MAX_DOCUMENT_RETENTION_DAYS:
                    return val
            except (TypeError, ValueError):
                pass
        return DEFAULT_DOCUMENT_RETENTION_DAYS

    @staticmethod
    def get_company_retention_policy(db: Session, company_id: int) -> Dict[str, Any]:
        company = db.query(Company).filter(Company.id == company_id).first()
        if not company:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")

        platform_default = RetentionService.get_platform_default_retention_days(db)
        updated_at = getattr(company, "document_retention_updated_at", None)
        updated_by = getattr(company, "document_retention_updated_by", None)
        if updated_at is not None and getattr(company, "document_retention_days", None) is not None:
            days = int(company.document_retention_days)
            is_customized = True
        else:
            days = platform_default
            is_customized = False
        updated_by_name: Optional[str] = None
        if updated_by:
            u = db.query(User.name).filter(User.id == updated_by).first()
            if u:
                updated_by_name = u[0]

        return {
            "company_id": company.id,
            "document_retention_days": days,
            "platform_default_days": platform_default,
            "is_customized": is_customized,
            "updated_at": updated_at.isoformat() if updated_at else None,
            "updated_by": updated_by,
            "updated_by_name": updated_by_name,
        }

    @staticmethod
    def update_company_retention_policy(
        db: Session,
        ctx: AuthContext,
        days: int,
    ) -> Dict[str, Any]:
        validated = RetentionService.validate_retention_days(days)
        company = (
            db.query(Company)
            .filter(Company.id == ctx.company_id)
            .with_for_update()
            .first()
        )
        if not company:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")

        prev_days = int(getattr(company, "document_retention_days", None) or DEFAULT_DOCUMENT_RETENTION_DAYS)
        now_utc = datetime.now(timezone.utc)
        company.document_retention_days = validated
        company.document_retention_updated_at = now_utc
        company.document_retention_updated_by = ctx.user_id
        db.commit()
        db.refresh(company)

        audit.record_event(
            db=db,
            action=events.COMPANY_RETENTION_UPDATE,
            auth_context=ctx,
            object_type=events.ObjectType.COMPANY.value,
            object_id=company.id,
            metadata={
                "company_id": company.id,
                "previous_retention_days": prev_days,
                "new_retention_days": validated,
                "actor_user_id": ctx.user_id,
                "timestamp": now_utc.isoformat(),
            },
        )
        db.commit()
        return RetentionService.get_company_retention_policy(db, company.id)

    @staticmethod
    def get_company_retention_days(db: Session, company_id: int) -> int:
        row = (
            db.query(Company.document_retention_days, Company.document_retention_updated_at)
            .filter(Company.id == company_id)
            .first()
        )
        raw = row[0] if row else None
        updated_at = row[1] if row and len(row) > 1 else None
        if updated_at is None:
            return RetentionService.get_platform_default_retention_days(db)
        try:
            val = int(raw) if raw is not None else RetentionService.get_platform_default_retention_days(db)
            if MIN_DOCUMENT_RETENTION_DAYS <= val <= MAX_DOCUMENT_RETENTION_DAYS:
                return val
        except (TypeError, ValueError):
            pass
        return RetentionService.get_platform_default_retention_days(db)

    @staticmethod
    def compute_retention_countdown(
        uploaded_at: Optional[datetime],
        retention_days: int,
        storage_status: Optional[str] = "active",
        now: Optional[datetime] = None,
    ) -> Tuple[Optional[datetime], Optional[int]]:
        """Return (expiry_utc, days_remaining) for active documents, or (None, None) otherwise."""
        if (storage_status or "active").strip().lower() != "active":
            return None, None
        expiry = RetentionService.compute_expiry_at(uploaded_at, retention_days)
        if expiry is None:
            return None, None
        ref_now = now or datetime.now(timezone.utc)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=timezone.utc)
        else:
            ref_now = ref_now.astimezone(timezone.utc)
        remaining_seconds = (expiry - ref_now).total_seconds()
        if remaining_seconds <= 0:
            return expiry, 0
        return expiry, math.ceil(remaining_seconds / 86400)

    @staticmethod
    def compute_expiry_at(uploaded_at: Optional[datetime], retention_days: int) -> Optional[datetime]:
        if uploaded_at is None or not isinstance(uploaded_at, datetime):
            return None
        if uploaded_at.tzinfo is None:
            utc_ts = uploaded_at.replace(tzinfo=timezone.utc)
        else:
            utc_ts = uploaded_at.astimezone(timezone.utc)
        return utc_ts + timedelta(days=int(retention_days))

    @staticmethod
    def is_document_expired(
        uploaded_at: Optional[datetime],
        retention_days: int,
        now: Optional[datetime] = None,
    ) -> bool:
        expiry = RetentionService.compute_expiry_at(uploaded_at, retention_days)
        if expiry is None:
            return False
        ref_now = now or datetime.now(timezone.utc)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=timezone.utc)
        else:
            ref_now = ref_now.astimezone(timezone.utc)
        return ref_now >= expiry

    @staticmethod
    def _record_system_audit(
        db: Session,
        *,
        action: str,
        company_id: int,
        document_id: int,
        metadata: Dict[str, Any],
    ) -> None:
        try:
            audit.record(
                db=db,
                action=action,
                actor_type=events.ActorType.SYSTEM,
                actor_id=None,
                company_id=company_id,
                object_type=events.ObjectType.DOCUMENT.value,
                object_id=document_id,
                metadata={**metadata, "job_identity": "retention_scheduler"},
            )
            db.commit()
        except Exception as exc:
            logger.warning("Failed to record retention audit event %s for doc=%s: %s", action, document_id, type(exc).__name__)

    @staticmethod
    def run_retention_sweep(
        db: Session,
        *,
        dry_run: bool = False,
        batch_size: int = 100,
        company_id: Optional[int] = None,
        triggered_by: str = "scheduler",
        now: Optional[datetime] = None,
        use_advisory_lock: bool = True,
    ) -> Dict[str, Any]:
        """
        Execute a bounded-batch document retention sweep across all companies (or a single company).
        In `dry_run=True` mode, no database records or storage files are modified.
        """
        bounded_batch = max(1, min(int(batch_size or 100), 1000))
        sweep_now = now or datetime.now(timezone.utc)
        if sweep_now.tzinfo is None:
            sweep_now = sweep_now.replace(tzinfo=timezone.utc)
        else:
            sweep_now = sweep_now.astimezone(timezone.utc)

        locked = False
        if use_advisory_lock:
            locked = bool(
                db.execute(
                    text("SELECT pg_try_advisory_lock(:k)"),
                    {"k": RETENTION_ADVISORY_LOCK_KEY},
                ).scalar()
            )
            if not locked:
                logger.info("Retention sweep skipped: another worker holds advisory lock %s", RETENTION_ADVISORY_LOCK_KEY)
                return {
                    "status": "skipped_locked",
                    "dry_run": dry_run,
                    "triggered_by": triggered_by,
                    "scanned_count": 0,
                    "eligible_count": 0,
                    "deleted_count": 0,
                    "already_processed_count": 0,
                    "failed_count": 0,
                    "retryable_failed_count": 0,
                    "missing_storage_count": 0,
                    "invalid_timestamp_count": 0,
                    "eligible_documents": [],
                    "failures": [],
                }

        run_row: Optional[RetentionJobRun] = None
        if not dry_run:
            run_row = RetentionJobRun(
                started_at=sweep_now,
                status="running",
                dry_run=False,
                triggered_by=triggered_by,
                batch_size=bounded_batch,
            )
            db.add(run_row)
            db.commit()
            db.refresh(run_row)

        scanned_count = 0
        eligible_count = 0
        deleted_count = 0
        already_processed_count = 0
        failed_count = 0
        retryable_failed_count = 0
        missing_storage_count = 0
        invalid_timestamp_count = 0
        eligible_documents: List[Dict[str, Any]] = []
        invalid_documents: List[Dict[str, Any]] = []
        failures: List[Dict[str, Any]] = []

        try:
            comp_q = db.query(Company)
            if company_id is not None:
                comp_q = comp_q.filter(Company.id == company_id)
            companies = comp_q.order_by(Company.id.asc()).all()

            platform_default = RetentionService.get_platform_default_retention_days(db)
            for comp in companies:
                if getattr(comp, "document_retention_updated_at", None) is not None and getattr(comp, "document_retention_days", None) is not None:
                    retention_days = int(comp.document_retention_days)
                else:
                    retention_days = platform_default

                # 1. Detect & report invalid/NULL uploaded_at without guessing age
                null_ts_docs = (
                    db.query(Document.id, Document.company_id)
                    .filter(
                        Document.company_id == comp.id,
                        Document.purged_at.is_(None),
                        Document.storage_status == "active",
                        Document.uploaded_at.is_(None),
                    )
                    .order_by(Document.id.asc())
                    .limit(bounded_batch)
                    .all()
                )
                for ndoc_id, ncid in null_ts_docs:
                    invalid_timestamp_count += 1
                    invalid_documents.append({"document_id": ndoc_id, "company_id": ncid, "reason": "missing_uploaded_at"})
                    if not dry_run:
                        RetentionService._record_system_audit(
                            db,
                            action=events.DOCUMENT_RETENTION_INVALID_TIMESTAMP,
                            company_id=ncid,
                            document_id=ndoc_id,
                            metadata={
                                "company_id": ncid,
                                "document_id": ndoc_id,
                                "retention_days": retention_days,
                                "outcome": "skipped_invalid_timestamp",
                                "timestamp": sweep_now.isoformat(),
                            },
                        )

                # 2. Scan active-storage documents in bounded batches
                last_id = 0
                while True:
                    batch = (
                        db.query(Document)
                        .filter(
                            Document.company_id == comp.id,
                            Document.purged_at.is_(None),
                            Document.storage_status == "active",
                            Document.uploaded_at.isnot(None),
                            Document.id > last_id,
                        )
                        .order_by(Document.id.asc())
                        .limit(bounded_batch)
                        .all()
                    )
                    if not batch:
                        break
                    last_id = batch[-1].id

                    for doc in batch:
                        scanned_count += 1
                        expiry_at = RetentionService.compute_expiry_at(doc.uploaded_at, retention_days)
                        if expiry_at is None:
                            invalid_timestamp_count += 1
                            continue
                        if sweep_now < expiry_at:
                            continue

                        eligible_count += 1
                        if dry_run:
                            eligible_documents.append(
                                {
                                    "document_id": doc.id,
                                    "company_id": comp.id,
                                    "branch_id": doc.branch_id,
                                    "uploaded_at": doc.uploaded_at.isoformat() if doc.uploaded_at else None,
                                    "retention_days": retention_days,
                                    "expires_at": expiry_at.isoformat(),
                                    "in_trash": doc.deleted_at is not None,
                                }
                            )
                            continue

                        try:
                            # Lock row with SKIP LOCKED to guard against concurrent workers
                            locked_doc = (
                                db.query(Document)
                                .filter(Document.company_id == comp.id, Document.id == doc.id)
                                .with_for_update(skip_locked=True)
                                .first()
                            )
                            if not locked_doc:
                                continue
                            if getattr(locked_doc, "storage_status", "active") == "automatically_deleted":
                                already_processed_count += 1
                                continue

                            is_retry = bool(locked_doc.permanent_delete_error)
                            RetentionService._record_system_audit(
                                db,
                                action=(
                                    events.DOCUMENT_RETENTION_DELETE_RETRY
                                    if is_retry
                                    else events.DOCUMENT_RETENTION_DELETE_ATTEMPT
                                ),
                                company_id=comp.id,
                                document_id=locked_doc.id,
                                metadata={
                                    "company_id": comp.id,
                                    "document_id": locked_doc.id,
                                    "retention_days": retention_days,
                                    "is_retry": is_retry,
                                    "timestamp": sweep_now.isoformat(),
                                },
                            )

                            res = StorageManager.automatically_delete_document_storage(
                                db,
                                comp.id,
                                locked_doc.id,
                                retention_days=retention_days,
                                actor_type=events.ActorType.SYSTEM.value,
                                actor_id=None,
                            )
                            st = res.get("status")
                            if st == "already_processed":
                                already_processed_count += 1
                            elif st == "automatically_deleted":
                                deleted_count += 1
                                if res.get("missing_storage"):
                                    missing_storage_count += 1
                                    RetentionService._record_system_audit(
                                        db,
                                        action=events.DOCUMENT_RETENTION_MISSING_STORAGE,
                                        company_id=comp.id,
                                        document_id=locked_doc.id,
                                        metadata={
                                            "company_id": comp.id,
                                            "document_id": locked_doc.id,
                                            "retention_days": retention_days,
                                            "outcome": "missing_storage_tombstoned",
                                            "timestamp": sweep_now.isoformat(),
                                        },
                                    )
                                RetentionService._record_system_audit(
                                    db,
                                    action=events.DOCUMENT_RETENTION_DELETE_SUCCESS,
                                    company_id=comp.id,
                                    document_id=locked_doc.id,
                                    metadata={
                                        "company_id": comp.id,
                                        "document_id": locked_doc.id,
                                        "retention_days": retention_days,
                                        "released_bytes": res.get("released_bytes", 0),
                                        "missing_storage": bool(res.get("missing_storage")),
                                        "timestamp": sweep_now.isoformat(),
                                    },
                                )
                            else:
                                failed_count += 1
                                retryable_failed_count += 1
                                failures.append(
                                    {
                                        "document_id": locked_doc.id,
                                        "company_id": comp.id,
                                        "status": st,
                                    }
                                )
                                RetentionService._record_system_audit(
                                    db,
                                    action=events.DOCUMENT_RETENTION_DELETE_FAILED,
                                    company_id=comp.id,
                                    document_id=locked_doc.id,
                                    metadata={
                                        "company_id": comp.id,
                                        "document_id": locked_doc.id,
                                        "retention_days": retention_days,
                                        "outcome": "delete_failed",
                                        "timestamp": sweep_now.isoformat(),
                                    },
                                )
                        except Exception as doc_exc:
                            db.rollback()
                            failed_count += 1
                            retryable_failed_count += 1
                            failures.append(
                                {
                                    "document_id": doc.id,
                                    "company_id": comp.id,
                                    "error_class": type(doc_exc).__name__,
                                }
                            )
                            logger.error(
                                "Retention sweep failed for company=%s doc=%s: %s",
                                comp.id,
                                doc.id,
                                type(doc_exc).__name__,
                                exc_info=True,
                            )
                            RetentionService._record_system_audit(
                                db,
                                action=events.DOCUMENT_RETENTION_DELETE_FAILED,
                                company_id=comp.id,
                                document_id=doc.id,
                                metadata={
                                    "company_id": comp.id,
                                    "document_id": doc.id,
                                    "retention_days": retention_days,
                                    "error_class": type(doc_exc).__name__,
                                    "timestamp": sweep_now.isoformat(),
                                },
                            )

            summary = {
                "run_id": run_row.id if run_row else None,
                "status": "completed",
                "dry_run": dry_run,
                "triggered_by": triggered_by,
                "scanned_count": scanned_count,
                "eligible_count": eligible_count,
                "deleted_count": deleted_count,
                "already_processed_count": already_processed_count,
                "failed_count": failed_count,
                "retryable_failed_count": retryable_failed_count,
                "missing_storage_count": missing_storage_count,
                "invalid_timestamp_count": invalid_timestamp_count,
                "eligible_documents": eligible_documents[:200] if dry_run else [],
                "invalid_documents": invalid_documents[:100],
                "failures": failures[:100],
            }

            if run_row is not None:
                run_row.finished_at = datetime.now(timezone.utc)
                run_row.status = "completed"
                run_row.scanned_count = scanned_count
                run_row.eligible_count = eligible_count
                run_row.deleted_count = deleted_count
                run_row.already_processed_count = already_processed_count
                run_row.failed_count = failed_count
                run_row.retryable_failed_count = retryable_failed_count
                run_row.missing_storage_count = missing_storage_count
                run_row.invalid_timestamp_count = invalid_timestamp_count
                run_row.details_json = {
                    "invalid_documents": invalid_documents[:100],
                    "failures": failures[:100],
                }
                db.commit()

            logger.info(
                "RETENTION_SWEEP_SUMMARY dry_run=%s scanned=%s eligible=%s deleted=%s already_processed=%s failed=%s retryable=%s missing_storage=%s invalid_ts=%s",
                dry_run,
                scanned_count,
                eligible_count,
                deleted_count,
                already_processed_count,
                failed_count,
                retryable_failed_count,
                missing_storage_count,
                invalid_timestamp_count,
            )
            return summary
        except Exception as exc:
            if run_row is not None:
                try:
                    db.rollback()
                    r = db.query(RetentionJobRun).filter(RetentionJobRun.id == run_row.id).first()
                    if r:
                        r.finished_at = datetime.now(timezone.utc)
                        r.status = "failed"
                        r.error_message = type(exc).__name__
                        db.commit()
                except Exception:
                    pass
            raise
        finally:
            if locked:
                try:
                    db.execute(
                        text("SELECT pg_advisory_unlock(:k)"),
                        {"k": RETENTION_ADVISORY_LOCK_KEY},
                    )
                    db.commit()
                except Exception:
                    pass
