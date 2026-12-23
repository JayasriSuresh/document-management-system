"""
Module 9 — Durable Document Processing Worker.

Independent worker process that polls the PostgreSQL processing_jobs queue,
claims jobs using SKIP LOCKED, processes documents through the OCR and extraction pipeline,
handles transient retries with exponential backoff, and supports graceful shutdown.

Usage:
  python -m app.worker
  uvicorn / systemd service / standalone daemon
"""

import logging
import os
import signal
import sys
import time
import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.config import settings
from app.models import (
    ProcessingJob, Document, OcrStatus, Company, PlatformSetting, AIUsageLedger
)
from app.logging_redactor import apply_redaction_filters
from app.middleware import configure_logging
from app.services.job_queue import JobQueueService, sanitize_error_message
from app.storage import get_storage_adapter
from app.ai.service import AIExecutionService
from app.ai.base import AIProviderError

# Configure worker logging with request-id and sensitive data redaction
configure_logging(level="INFO")
apply_redaction_filters()
logger = logging.getLogger("dms.worker")

_SAFE_OCR_USER_MESSAGES = {
    "COMPANY_SUSPENDED": "Processing blocked: company account is suspended.",
    "AI_ACCESS_DISABLED": "Processing unavailable: AI operations are disabled for this company.",
    "BRANCH_INACTIVE": "Processing blocked: branch is inactive.",
    "AI_BUDGET_EXCEEDED": "Processing paused: monthly AI budget limit exceeded.",
    "AI_PROVIDER_DISABLED": "Processing failed: configured AI provider is disabled.",
    "AI_MODEL_DISABLED": "Processing failed: configured AI model is disabled.",
    "AI_MODEL_NOT_ALLOWED": "Processing failed: configured AI model is not permitted.",
    "AI_PROVIDER_DISALLOWED": "Processing failed: company has not consented to the configured AI provider.",
    "AI_RATE_LIMITED": "Processing delayed: AI provider rate limit exceeded. Please try again later.",
    "AI_PROVIDER_TIMEOUT": "Processing timed out while contacting the AI provider. Please retry.",
    "AI_PROVIDER_UNAVAILABLE": "The AI extraction service is temporarily unavailable or could not be reached. Please try re-processing in a moment.",
    "AI_INVALID_CREDENTIALS": "Processing failed: AI provider credentials are invalid or missing.",
    "AI_INVALID_INPUT": "Processing failed: document content could not be read for extraction.",
    "AI_MALFORMED_OUTPUT": "The AI service returned an unreadable response. Please try re-processing the document.",
}


def _safe_ocr_failure_message(exc: Exception) -> str:
    """Return a non-sensitive user-facing message for failed OCR/extraction."""
    if isinstance(exc, AIProviderError):
        code = exc.error_code or "AI_ERROR"
        return _SAFE_OCR_USER_MESSAGES.get(
            code,
            "Document processing could not be completed by the AI service. Please try again or contact your administrator.",
        )
    return "Document processing failed due to an internal error. Please try re-processing."


class DocumentWorker:
    """Production document processing worker with graceful shutdown."""

    def __init__(self, worker_id: Optional[str] = None):
        self.worker_id = worker_id or f"worker-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.running = True
        self._register_signals()

    def _register_signals(self):
        try:
            signal.signal(signal.SIGINT, self._handle_signal)
            signal.signal(signal.SIGTERM, self._handle_signal)
        except (ValueError, AttributeError):
            # In non-main threads or restricted environments
            pass

    def _handle_signal(self, signum, frame):
        logger.info(f"Received termination signal ({signum}). Initiating graceful worker shutdown...")
        self.running = False

    def stop(self):
        """Request worker shutdown after finishing current task."""
        self.running = False

    def process_one_job(self, db: Session, job: ProcessingJob) -> bool:
        """
        Execute document processing for a claimed job.
        Returns True on success, False on failure.
        """
        doc_id = job.document_id
        start_time = time.time()
        logger.info(f"[{self.worker_id}] Starting Job #{job.id} (Doc #{doc_id}, Attempt {job.attempts}/{job.max_attempts})")

        doc = db.query(Document).filter(Document.id == doc_id).first()
        if not doc:
            logger.warning(f"Job #{job.id} targeted missing document #{doc_id}. Marking job completed.")
            JobQueueService.complete_job(db, job.id, self.worker_id)
            return True

        # Check if document was soft-deleted while waiting in queue
        if doc.deleted_at is not None:
            logger.info(f"Document #{doc_id} was deleted before processing. Cancelling Job #{job.id}.")
            JobQueueService.complete_job(db, job.id, self.worker_id)
            return True

        # Check company active status
        company = db.query(Company).filter(Company.id == doc.company_id).first()
        if company and (company.status or "").lower() == "suspended":
            logger.warning(f"Company #{doc.company_id} is suspended. Failing Job #{job.id}.")
            doc.ocr_status = OcrStatus.FAILED
            doc.error_code = "COMPANY_SUSPENDED"
            db.commit()
            JobQueueService.fail_job(
                db, job.id, self.worker_id,
                error_message="Cannot process documents for a suspended company.",
                error_code="COMPANY_SUSPENDED",
                is_retryable=False,
            )
            return False

        # Update document status to processing
        doc.ocr_status = OcrStatus.PROCESSING
        db.commit()

        from app.services.storage_manager import StorageManager
        storage, resolved_key = StorageManager.resolve_document_adapter(db, doc)

        if not storage.exists(resolved_key):
            err_msg = f"Original file '{doc.storage_key}' not found in storage."
            logger.error(f"Job #{job.id} error: {err_msg}")
            doc.ocr_status = OcrStatus.FAILED
            doc.error_code = "FILE_NOT_FOUND"
            db.commit()
            JobQueueService.fail_job(
                db, job.id, self.worker_id,
                error_message=err_msg,
                error_code="FILE_NOT_FOUND",
                is_retryable=False,
            )
            return False

        # Execute OCR & extraction pipeline
        try:
            self._execute_pipeline(db, doc, company, job=job)
            JobQueueService.complete_job(db, job.id, self.worker_id)
            duration = time.time() - start_time
            logger.info(f"[{self.worker_id}] Job #{job.id} completed successfully in {duration:.2f}s")
            return True
        except Exception as exc:
            err_str = str(exc)
            duration = time.time() - start_time
            logger.error(f"[{self.worker_id}] Job #{job.id} failed after {duration:.2f}s: {err_str}")

            is_retryable = self._is_retryable_error(exc)
            if not is_retryable or job.attempts >= job.max_attempts:
                doc.ocr_status = OcrStatus.FAILED
                doc.error_code = exc.error_code if isinstance(exc, AIProviderError) and exc.error_code else "PROCESSING_FAILED"
                doc.ocr_text = _safe_ocr_failure_message(exc)
                db.commit()

            JobQueueService.fail_job(
                db, job.id, self.worker_id,
                error_message=err_str,
                error_code="OCR_EXTRACTION_ERROR",
                is_retryable=is_retryable,
            )
            return False

    def _is_retryable_error(self, exc: Exception) -> bool:
        """Classify whether an exception is transient (network/rate-limit) or permanent."""
        if isinstance(exc, AIProviderError):
            return exc.is_retryable
        s = str(exc).lower()
        if "429" in s or "resource_exhausted" in s or "rate limit" in s:
            return True
        if "503" in s or "service unavailable" in s or "timeout" in s or "connection" in s:
            return True
        # Permanent validation or configuration errors
        if "budget" in s or "consent" in s or "disabled" in s or "disallowed" in s or "credential" in s:
            return False
        return True

    def _execute_pipeline(self, db: Session, doc: Document, company: Optional[Company], job: Optional[ProcessingJob] = None):
        """Run multi-provider AI document extraction pipeline."""
        from app.services.storage_manager import StorageManager
        storage, resolved_key = StorageManager.resolve_document_adapter(db, doc)
        file_bytes = storage.read(resolved_key)

        target_bytes = file_bytes
        target_mime = doc.mime_type or "image/jpeg"

        # Convert PDF first page to JPEG for OCR if PDF
        if doc.mime_type == "application/pdf":
            import tempfile, pdf2image
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp_pdf:
                tmp_pdf.write(file_bytes)
                tmp_pdf_path = tmp_pdf.name
            try:
                images = pdf2image.convert_from_path(tmp_pdf_path, dpi=200, first_page=1, last_page=1)
                if images:
                    import io
                    buf = io.BytesIO()
                    images[0].save(buf, format="JPEG")
                    target_bytes = buf.getvalue()
                    target_mime = "image/jpeg"
            finally:
                if os.path.exists(tmp_pdf_path):
                    try:
                        os.unlink(tmp_pdf_path)
                    except OSError:
                        pass

        # Resolve or retrieve pinned template version
        from app.services.template_service import TemplateResolver
        from app.services.validation_engine import validate_extraction
        from app.models import TemplateVersion, DocumentExtraction, CompanyDocumentType

        doc_type_obj = None
        if getattr(doc, "document_type_id", None) is not None:
            doc_type_obj = (
                db.query(CompanyDocumentType)
                .filter(
                    CompanyDocumentType.company_id == doc.company_id,
                    CompanyDocumentType.id == doc.document_type_id,
                )
                .first()
            )

        tmpl_version = None
        if doc.template_version_id:
            tmpl_version = db.query(TemplateVersion).filter(TemplateVersion.id == doc.template_version_id).first()

        if not tmpl_version:
            if doc_type_obj is not None:
                # Only resolve a structured extraction template when the company's document type specifies one
                if doc_type_obj.extraction_template_type:
                    try:
                        tmpl_version = TemplateResolver.resolve_template(
                            db,
                            company_id=doc.company_id,
                            branch_id=doc.branch_id,
                            document_type=doc_type_obj.extraction_template_type,
                        )
                        doc.template_version_id = tmpl_version.id
                        db.flush()
                    except Exception as te:
                        logger.warning(f"Could not resolve template '{doc_type_obj.extraction_template_type}' for document {doc.id}: {te}")
            else:
                # Legacy direct-ORM documents with no document_type_id preserve historical gst_invoice fallback
                try:
                    tmpl_version = TemplateResolver.resolve_template(
                        db,
                        company_id=doc.company_id,
                        branch_id=doc.branch_id,
                        document_type="gst_invoice",
                    )
                    doc.template_version_id = tmpl_version.id
                    db.flush()
                except Exception as te:
                    logger.warning(f"Could not resolve template for document {doc.id}: {te}")

        if tmpl_version:
            schema_json = tmpl_version.schema_json
            base_instructions = tmpl_version.extraction_instructions or ""
            if doc_type_obj:
                context_prefix = f"Business Document Classification: {doc_type_obj.name}."
                if doc_type_obj.description:
                    context_prefix += f" Description: {doc_type_obj.description}."
                instructions = f"{context_prefix}\n{base_instructions}".strip()
            else:
                instructions = base_instructions or None
            ai_operation = "extraction"
        else:
            schema_json = None
            doc_type_label = doc_type_obj.name if doc_type_obj else "General Document"
            doc_type_desc = f" ({doc_type_obj.description})" if (doc_type_obj and doc_type_obj.description) else ""
            instructions = (
                f"Perform neutral OCR and general metadata extraction on this document.\n"
                f"Business Document Classification: {doc_type_label}{doc_type_desc}.\n"
                "Do NOT assume this document is a GST tax invoice unless clearly stated in the text.\n"
                "Return strictly valid JSON with structure: "
                "{\"document_title\": \"\", \"document_type\": \""
                + doc_type_label.replace('"', "")
                + "\", \"date\": \"\", \"reference_number\": \"\", "
                "\"parties\": [{\"role\": \"\", \"name\": \"\"}], "
                "\"summary\": \"\", \"raw_text\": \"\"}"
            )
            ai_operation = "ocr"

        # Execute extraction through Module 10 multi-provider architecture
        # (Handles platform checks, branch config, credentials, consent, row-level budget, fallback, and logs)
        try:
            result = AIExecutionService.extract_document(
                db=db,
                company_id=doc.company_id,
                branch_id=doc.branch_id,
                images=[target_bytes],
                mime_type=target_mime,
                schema=schema_json,
                prompt=instructions,
                document_id=doc.id,
                job_id=job.id if job else None,
                operation=ai_operation,
            )

            import json
            doc.ocr_text = result.raw_text or "[No text detected]"
            doc.structured_data = json.dumps(result.structured_data) if result.structured_data else "{}"
            doc.ocr_status = OcrStatus.COMPLETED
            doc.error_code = None

            # Module 11: Deterministic validation & DocumentExtraction persistence
            if tmpl_version:
                validation_res = validate_extraction(result.structured_data, tmpl_version)
                extraction_status = "needs_review" if validation_res.has_errors else "extracted"

                extraction = db.query(DocumentExtraction).filter(DocumentExtraction.document_id == doc.id).first()
                flags_dict_list = [f.to_dict() for f in validation_res.flags]
                if extraction:
                    extraction.template_version_id = tmpl_version.id
                    extraction.data = result.structured_data or {}
                    extraction.raw_text = result.raw_text or ""
                    extraction.validation_flags = flags_dict_list
                    extraction.status = extraction_status
                    extraction.updated_at = datetime.utcnow()
                else:
                    extraction = DocumentExtraction(
                        document_id=doc.id,
                        template_version_id=tmpl_version.id,
                        data=result.structured_data or {},
                        raw_text=result.raw_text or "",
                        validation_flags=flags_dict_list,
                        status=extraction_status,
                    )
                    db.add(extraction)

            # Module 12: Synchronize structured search columns & update search_vector
            from app.services.search_service import sync_document_search_metadata
            sync_document_search_metadata(doc, result.structured_data)

            db.commit()
        except AIProviderError as aie:
            logger.error(
                "AI extraction error for doc #%s [code=%s]: %s",
                doc.id,
                aie.error_code,
                aie.message,
            )
            doc.ocr_status = OcrStatus.FAILED
            doc.ocr_text = _safe_ocr_failure_message(aie)
            doc.error_code = aie.error_code
            db.commit()
            raise aie

    def run_loop(self, poll_interval: Optional[float] = None):
        """Continuous polling worker loop."""
        interval = poll_interval or settings.QUEUE_POLL_INTERVAL_SECONDS
        logger.info(f"DMS Worker '{self.worker_id}' started. Polling every {interval}s...")

        last_hourly_cleanup = 0.0
        last_fast_maintenance = 0.0
        last_daily_retention = 0.0
        retention_interval = max(
            60,
            int(os.getenv("RETENTION_JOB_INTERVAL_SECONDS", "86400") or 86400),
        )
        while self.running:
            db = SessionLocal()
            try:
                now = time.time()
                # Frequent storage recovery & MFA reset workflow maintenance (60s)
                if now - last_fast_maintenance > 60:
                    try:
                        from app.services.storage_manager import StorageManager
                        from app.services.mfa_reset_service import MfaResetService
                        StorageManager.expire_stale_reservations(db)
                        StorageManager.retry_failed_deletions(db)
                        MfaResetService.run_periodic_sweeps(db)
                        last_fast_maintenance = now
                    except Exception as err:
                        logger.warning(f"Error during fast worker maintenance: {err}")

                # Hourly cleanup (expired temporary signatures + expired 30-day Trash purge)
                if now - last_hourly_cleanup > 3600:
                    try:
                        from app.services.invoice_issuance import cleanup_expired_signature_uploads
                        from app.services.storage_manager import StorageManager
                        cleaned = cleanup_expired_signature_uploads(db)
                        if cleaned > 0:
                            logger.info(f"Cleaned up {cleaned} expired temporary signature uploads")
                        purged_trash = StorageManager.purge_expired_trash(db)
                        if purged_trash > 0:
                            logger.info(f"Auto-purged {purged_trash} expired Trash documents")
                        from app.services.pending_upload_service import PendingUploadService
                        expired_subs = PendingUploadService.cleanup_expired_submissions(db)
                        if expired_subs > 0:
                            logger.info(f"Cleaned up {expired_subs} expired pending upload submissions")
                        retried_temp = PendingUploadService.retry_pending_temp_cleanups(db)
                        if retried_temp > 0:
                            logger.info(f"Retried cleanup of {retried_temp} pending upload temp files")
                        last_hourly_cleanup = now
                    except Exception as err:
                        logger.warning(f"Error during hourly storage cleanup: {err}")

                # Daily document retention sweep (every 24h by default)
                if now - last_daily_retention > retention_interval:
                    try:
                        from app.services.retention_service import RetentionService
                        summary = RetentionService.run_retention_sweep(
                            db,
                            dry_run=False,
                            triggered_by="scheduler",
                        )
                        logger.info(
                            "Daily retention sweep finished: status=%s deleted=%s failed=%s",
                            summary.get("status"),
                            summary.get("deleted_count"),
                            summary.get("failed_count"),
                        )
                        last_daily_retention = now
                    except Exception as err:
                        logger.warning(f"Error during daily document retention sweep: {err}")

                job = JobQueueService.claim_next_job(db, self.worker_id)
                if job:
                    self.process_one_job(db, job)
                else:
                    # Idle sleep with interrupt check
                    time.sleep(interval)
            except Exception as e:
                logger.error(f"Unexpected error in worker loop: {e}", exc_info=True)
                time.sleep(interval)
            finally:
                db.close()

        logger.info(f"DMS Worker '{self.worker_id}' stopped gracefully.")


def main():
    worker = DocumentWorker()
    worker.run_loop()


if __name__ == "__main__":
    main()
