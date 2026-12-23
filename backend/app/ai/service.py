"""
Module 10 — Centralized AI Execution Service.

Coordinates:
1. Multi-tier resolution (Platform -> Company -> Branch).
2. Explicit provider consent verification.
3. Concurrency-safe company AI budget reservation and settlement.
4. Provider execution (Gemini, OpenAI GPT, Anthropic Claude).
5. Automatic fallback to secondary provider on primary failure.
6. Attempt-level persistent logging in `ai_processing_logs`.
7. Tamper-resistant audit events for budget and connection tests.
"""

import json
import logging
import time
from datetime import datetime
from typing import Dict, Any, Optional, List, Tuple, Union
from sqlalchemy.orm import Session
from sqlalchemy import text

from app.models import (
    Company, Branch, AIProcessingLog, ProcessingJob, Document, AIUsageLedger
)
from app.services.currency_service import get_usd_to_inr_rate, convert_usd_cents_to_inr
from app.ai.base import (
    AIProvider, ExtractionResult, GenerationResult, AIProviderError
)
from app.ai.pricing import calculate_cost_cents
from app.ai.gemini import GeminiProvider
from app.ai.openai_provider import OpenAIProvider
from app.ai.claude import ClaudeProvider
from app.ai.resolver import (
    resolve_ai_config, resolve_credential, ResolvedAIConfig, ResolvedProviderDetails
)
from app.audit import audit, AI_BUDGET_EXHAUSTED, AI_CONNECTION_TEST

logger = logging.getLogger("dms.ai.service")


class AIExecutionService:
    """Centralized service for multi-provider AI document extraction and generation."""

    @staticmethod
    def get_provider_adapter(provider_key: str, api_key: str, model: str) -> AIProvider:
        """Factory method returning initialized AIProvider adapter."""
        key = provider_key.lower().strip()
        if key == "gemini":
            return GeminiProvider(api_key=api_key, default_model=model)
        elif key == "openai":
            return OpenAIProvider(api_key=api_key, default_model=model)
        elif key == "anthropic":
            return ClaudeProvider(api_key=api_key, default_model=model)
        else:
            raise AIProviderError(
                "UNSUPPORTED_PROVIDER",
                f"Provider '{provider_key}' is not supported by the platform.",
                is_retryable=False,
            )

    @classmethod
    def _check_and_reserve_budget(
        cls,
        db: Session,
        company_id: int,
        estimated_cents: int = 5,
    ) -> Company:
        """
        Concurrency-safe budget check using row-level locking (SELECT ... FOR UPDATE).
        Prevents race conditions from exceeding company monthly AI budget.
        """
        company = (
            db.query(Company)
            .filter(Company.id == company_id)
            .with_for_update()
            .first()
        )
        if not company:
            raise AIProviderError("COMPANY_NOT_FOUND", f"Company #{company_id} not found.", is_retryable=False)

        monthly_limit = company.monthly_ai_budget_cents
        current_spent = company.ai_budget_spent_cents or 0

        if monthly_limit is not None and monthly_limit > 0:
            if current_spent + estimated_cents > monthly_limit:
                # Log audit event for exhausted budget
                try:
                    audit.record(
                        db=db,
                        action=AI_BUDGET_EXHAUSTED,
                        actor_type="system",
                        company_id=company_id,
                        object_type="company",
                        object_id=company_id,
                        metadata={"description": f"Monthly AI budget exhausted ({current_spent}/{monthly_limit} cents). Execution blocked."},
                    )
                except Exception as audit_err:
                    logger.warning("Failed to record AI_BUDGET_EXHAUSTED audit log: %s", audit_err)

                raise AIProviderError(
                    "AI_BUDGET_EXHAUSTED",
                    f"Company monthly AI budget of ${monthly_limit / 100:.2f} has been reached or exceeded.",
                    is_retryable=False,
                )

        db.commit()
        return company

    @classmethod
    def _settle_budget(
        cls,
        db: Session,
        company_id: int,
        cost_cents: int,
    ) -> None:
        """Settle and commit incurred cost to company monthly spend in USD and reporting INR."""
        if cost_cents <= 0:
            return
        company = (
            db.query(Company)
            .filter(Company.id == company_id)
            .with_for_update()
            .first()
        )
        if company:
            company.ai_budget_spent_cents = (company.ai_budget_spent_cents or 0) + cost_cents
            rate = get_usd_to_inr_rate(db)
            inr_cost = convert_usd_cents_to_inr(cost_cents, rate)
            company.ai_budget_spent_inr = round(float(company.ai_budget_spent_inr or 0.0) + inr_cost, 4)
            db.commit()

    @classmethod
    def _log_attempt(
        cls,
        db: Session,
        company_id: int,
        branch_id: Optional[int],
        document_id: Optional[int],
        job_id: Optional[int],
        operation: str,
        provider: str,
        model: str,
        is_fallback: bool,
        attempt_number: int,
        tokens_in: int,
        tokens_out: int,
        cost_cents: int,
        latency_ms: int,
        success: bool,
        error_code: Optional[str] = None,
    ) -> AIProcessingLog:
        """
        Persist attempt log row into ai_processing_logs with dual currency INR conversion snapshot,
        and synchronize with ai_usage_ledger.
        """
        rate = get_usd_to_inr_rate(db)
        cost_inr = convert_usd_cents_to_inr(cost_cents or 0, rate)
        now = datetime.utcnow()

        log_entry = AIProcessingLog(
            company_id=company_id,
            branch_id=branch_id,
            document_id=document_id,
            job_id=job_id,
            operation=operation,
            provider=provider,
            model=model,
            is_fallback=is_fallback,
            attempt_number=attempt_number,
            tokens_in=tokens_in or 0,
            tokens_out=tokens_out or 0,
            cost_cents=cost_cents or 0,
            cost_inr=cost_inr,
            exchange_rate=rate,
            converted_at=now,
            currency="INR",
            latency_ms=latency_ms or 0,
            success=success,
            error_code=error_code,
        )
        try:
            db.add(log_entry)
            ledger_status = "success" if success else ("timeout" if error_code and "TIMEOUT" in str(error_code).upper() else "failed")
            ledger_entry = AIUsageLedger(
                company_id=company_id,
                branch_id=branch_id or 1,
                provider=provider,
                model=model,
                operation=operation,
                tokens_in=tokens_in or 0,
                tokens_out=tokens_out or 0,
                cost_cents=cost_cents or 0,
                cost_inr=cost_inr,
                exchange_rate=rate,
                converted_at=now,
                currency="INR",
                status=ledger_status,
            )
            db.add(ledger_entry)
            db.commit()
            db.refresh(log_entry)
        except Exception as e:
            logger.error("Failed to persist AI processing/usage log: %s", e)
            db.rollback()
        return log_entry

    @staticmethod
    def _is_retryable_failure(exc: Optional[Exception], result: Any = None) -> bool:
        if exc is not None:
            if isinstance(exc, AIProviderError):
                return bool(exc.is_retryable)
            if isinstance(exc, TimeoutError):
                return True
            msg = str(exc).lower()
            return any(tok in msg for tok in ("timeout", "timed out", "rate limit", "429", "502", "503", "504", "connection"))
        if result is not None:
            code = str(getattr(result, "error_code", "") or "").upper()
            non_retryable = ("INVALID", "AUTH", "UNSUPPORTED", "DISABLED", "NOT_ALLOWED", "CONSENT", "BUDGET", "BAD_REQUEST")
            return not any(tok in code for tok in non_retryable)
        return False

    @classmethod
    def _execute_provider_with_retries(
        cls,
        *,
        db: Session,
        company_id: int,
        branch_id: int,
        document_id: Optional[int],
        job_id: Optional[int],
        operation: str,
        details: ResolvedProviderDetails,
        is_fallback: bool,
        start_attempt: int,
        invoke_fn,
    ) -> Tuple[Optional[Any], Optional[Exception], int]:
        """Execute a provider call with bounded retries for transient errors only."""
        max_attempts = max(1, 1 + int(getattr(details, "max_retries", 0) or 0))
        adapter = cls.get_provider_adapter(
            provider_key=details.provider_key,
            api_key=details.api_key,
            model=details.model,
        )
        cfg = {
            "timeout_seconds": details.timeout_seconds,
            "timeout": details.timeout_seconds,
        }

        last_exc: Optional[Exception] = None
        last_result: Optional[Any] = None
        attempt_num = start_attempt - 1

        for idx in range(max_attempts):
            attempt_num = start_attempt + idx
            last_exc = None
            last_result = None
            t0 = time.monotonic()
            try:
                last_result = invoke_fn(adapter, cfg)
            except TimeoutError as exc:
                last_exc = AIProviderError("AI_TIMEOUT", f"AI provider '{details.provider_key}' timed out.", is_retryable=True, raw_error=exc)
            except Exception as exc:
                last_exc = exc

            elapsed_ms = int((time.monotonic() - t0) * 1000)
            if last_result and last_result.is_success:
                cost = calculate_cost_cents(
                    last_result.model,
                    last_result.tokens_in or 0,
                    last_result.tokens_out or 0,
                    db=db,
                    provider=last_result.provider,
                )
                cls._log_attempt(
                    db=db,
                    company_id=company_id,
                    branch_id=branch_id,
                    document_id=document_id,
                    job_id=job_id,
                    operation=operation,
                    provider=last_result.provider,
                    model=last_result.model,
                    is_fallback=is_fallback,
                    attempt_number=attempt_num,
                    tokens_in=last_result.tokens_in or 0,
                    tokens_out=last_result.tokens_out or 0,
                    cost_cents=cost,
                    latency_ms=getattr(last_result, "latency_ms", None) or elapsed_ms,
                    success=True,
                    error_code=None,
                )
                cls._settle_budget(db, company_id=company_id, cost_cents=cost)
                return last_result, None, attempt_num

            err_code = (
                last_exc.error_code
                if isinstance(last_exc, AIProviderError)
                else (getattr(last_result, "error_code", None) or "AI_PROVIDER_FAILED")
            )
            cls._log_attempt(
                db=db,
                company_id=company_id,
                branch_id=branch_id,
                document_id=document_id,
                job_id=job_id,
                operation=operation,
                provider=details.provider_key,
                model=details.model,
                is_fallback=is_fallback,
                attempt_number=attempt_num,
                tokens_in=getattr(last_result, "tokens_in", 0) or 0,
                tokens_out=getattr(last_result, "tokens_out", 0) or 0,
                cost_cents=0,
                latency_ms=getattr(last_result, "latency_ms", None) or elapsed_ms,
                success=False,
                error_code=err_code,
            )

            if not cls._is_retryable_failure(last_exc, last_result):
                break

        return last_result, last_exc, attempt_num

    @classmethod
    def extract_document(
        cls,
        db: Session,
        company_id: int,
        branch_id: int,
        images: List[bytes],
        mime_type: str = "image/jpeg",
        schema: Optional[Dict[str, Any]] = None,
        prompt: Optional[str] = None,
        document_id: Optional[int] = None,
        job_id: Optional[int] = None,
        operation: Optional[str] = None,
    ) -> ExtractionResult:
        """
        Execute document extraction through the configured provider hierarchy.
        Supports automatic fallback, token tracking, budget settlement, and logging.
        """
        op = operation or ("extraction" if schema else "ocr")
        # 1. Resolve configuration & credentials
        config = resolve_ai_config(db, company_id=company_id, branch_id=branch_id, operation=op)

        # 2. Check budget reservation
        cls._check_and_reserve_budget(db, company_id=company_id, estimated_cents=5)

        primary_details = config.primary
        fallback_details = config.fallback

        # 3. Attempt Primary Provider with bounded transient retries
        result, primary_error, last_attempt = cls._execute_provider_with_retries(
            db=db,
            company_id=company_id,
            branch_id=branch_id,
            document_id=document_id,
            job_id=job_id,
            operation=op,
            details=primary_details,
            is_fallback=False,
            start_attempt=1,
            invoke_fn=lambda adapter, cfg: adapter.extract(
                images=images,
                mime_type=mime_type,
                schema=schema,
                prompt=prompt,
                config=cfg,
            ),
        )
        if result and result.is_success:
            return result

        err_code = (
            primary_error.error_code
            if isinstance(primary_error, AIProviderError)
            else (result.error_code if result and result.error_code else "PRIMARY_EXTRACTION_FAILED")
        )
        err_msg = str(primary_error) if primary_error else (result.error_message if result else "Primary extraction failed")

        logger.warning(
            "Primary AI provider '%s' failed after attempt #%s for Company #%s, Branch #%s: %s",
            primary_details.provider_key, last_attempt, company_id, branch_id, err_code,
        )

        # 4. Attempt Fallback Provider if configured
        if fallback_details and fallback_details.provider_key != primary_details.provider_key:
            fb_result, fb_exc, _ = cls._execute_provider_with_retries(
                db=db,
                company_id=company_id,
                branch_id=branch_id,
                document_id=document_id,
                job_id=job_id,
                operation=op,
                details=fallback_details,
                is_fallback=True,
                start_attempt=last_attempt + 1,
                invoke_fn=lambda adapter, cfg: adapter.extract(
                    images=images,
                    mime_type=mime_type,
                    schema=schema,
                    prompt=prompt,
                    config=cfg,
                ),
            )
            if fb_result and fb_result.is_success:
                return fb_result

        # Neither succeeded: raise normalized AIProviderError
        if primary_error:
            if isinstance(primary_error, AIProviderError):
                raise primary_error
            raise AIProviderError("AI_EXTRACTION_FAILED", f"Document extraction failed: {err_msg}", is_retryable=True, raw_error=primary_error)
        raise AIProviderError(err_code, f"Document extraction failed: {err_msg}", is_retryable=cls._is_retryable_failure(None, result))

    @classmethod
    def generate_document(
        cls,
        db: Session,
        company_id: int,
        branch_id: int,
        input_data: Any,
        schema: Optional[Dict[str, Any]] = None,
        system_prompt: Optional[str] = None,
        job_id: Optional[int] = None,
    ) -> GenerationResult:
        """
        Execute document/invoice generation through the configured provider hierarchy.
        Supports automatic fallback, token tracking, budget settlement, and logging.
        """
        # 1. Resolve configuration & credentials
        config = resolve_ai_config(db, company_id=company_id, branch_id=branch_id, operation="generate")

        # 2. Check budget reservation
        cls._check_and_reserve_budget(db, company_id=company_id, estimated_cents=5)

        primary_details = config.primary
        fallback_details = config.fallback

        # 3. Attempt Primary Provider with bounded transient retries
        result, primary_error, last_attempt = cls._execute_provider_with_retries(
            db=db,
            company_id=company_id,
            branch_id=branch_id,
            document_id=None,
            job_id=job_id,
            operation="generate",
            details=primary_details,
            is_fallback=False,
            start_attempt=1,
            invoke_fn=lambda adapter, cfg: adapter.generate(
                input_data=input_data,
                schema=schema,
                system_prompt=system_prompt,
                config=cfg,
            ),
        )
        if result and result.is_success:
            return result

        err_code = (
            primary_error.error_code
            if isinstance(primary_error, AIProviderError)
            else (result.error_code if result and result.error_code else "PRIMARY_GENERATION_FAILED")
        )
        err_msg = str(primary_error) if primary_error else (result.error_message if result else "Primary generation failed")

        logger.warning(
            "Primary generation provider '%s' failed after attempt #%s for Company #%s, Branch #%s: %s",
            primary_details.provider_key, last_attempt, company_id, branch_id, err_code,
        )

        # 4. Attempt Fallback Provider if configured
        if fallback_details and fallback_details.provider_key != primary_details.provider_key:
            fb_result, _, _ = cls._execute_provider_with_retries(
                db=db,
                company_id=company_id,
                branch_id=branch_id,
                document_id=None,
                job_id=job_id,
                operation="generate",
                details=fallback_details,
                is_fallback=True,
                start_attempt=last_attempt + 1,
                invoke_fn=lambda adapter, cfg: adapter.generate(
                    input_data=input_data,
                    schema=schema,
                    system_prompt=system_prompt,
                    config=cfg,
                ),
            )
            if fb_result and fb_result.is_success:
                return fb_result

        if primary_error:
            if isinstance(primary_error, AIProviderError):
                raise primary_error
            raise AIProviderError("AI_GENERATION_FAILED", f"Document generation failed: {err_msg}", is_retryable=True, raw_error=primary_error)
        raise AIProviderError(err_code, f"Document generation failed: {err_msg}", is_retryable=cls._is_retryable_failure(None, result))

    @classmethod
    def test_provider_connection(
        cls,
        db: Session,
        provider_key: str,
        model: str,
        company_id: Optional[int] = None,
        branch_id: Optional[int] = None,
        api_key: Optional[str] = None,
        actor_user_id: Optional[int] = None,
    ) -> Tuple[bool, str, int]:
        """
        Perform a safe, live connection test without submitting user documents.
        Logs an audit event on execution.
        Returns (success: bool, sanitized_message: str, latency_ms: int).
        """
        # Resolve API key if not supplied
        if not api_key:
            api_key, _ = resolve_credential(db, provider_key, company_id or 0, branch_id or 0)

        if not api_key:
            return False, f"No active credential configured for AI provider '{provider_key}'.", 0

        try:
            adapter = cls.get_provider_adapter(provider_key=provider_key, api_key=api_key, model=model)
            success, message, latency = adapter.test_connection(api_key=api_key, model=model)
        except Exception as exc:
            success = False
            message = str(exc)
            latency = 0

        # Record audit event
        try:
            audit.record(
                db=db,
                action=AI_CONNECTION_TEST,
                actor_type="company_admin" if company_id else "master_admin",
                actor_id=actor_user_id,
                company_id=company_id,
                object_type="ai_provider",
                object_id=0,
                metadata={"description": f"AI connection test for '{provider_key}' model '{model}': {'SUCCESS' if success else 'FAILED'} ({latency}ms)."},
            )
        except Exception as audit_err:
            logger.warning("Failed to record AI_CONNECTION_TEST audit log: %s", audit_err)

        return success, message, latency
