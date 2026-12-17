"""
Request-ID middleware and structured logging configuration for DMS.

Every inbound request receives a unique X-Request-ID header that is:
  - Echoed back in the response
  - Injected into every log record emitted during that request via contextvars

Usage:
    from app.middleware import RequestIdMiddleware, configure_logging
    configure_logging()
    app.add_middleware(RequestIdMiddleware)
"""

import logging
import time
import uuid
from contextvars import ContextVar
from typing import Optional

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from app.config import settings
from app.logging_redactor import RedactingFormatter, apply_redaction_filters

# ── Context variable so log records can include the request-id ───────────────
_request_id_var: ContextVar[str] = ContextVar("request_id", default="-")


def get_request_id() -> str:
    return _request_id_var.get()


# ── Log filter that injects request-id into every record ────────────────────
class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = _request_id_var.get("-")
        return True


# ── Middleware ────────────────────────────────────────────────────────────────
class RequestIdMiddleware(BaseHTTPMiddleware):
    """
    Assigns a unique request-id to every request and:
      - Stores it in a ContextVar so it appears in all log records
      - Returns it as X-Request-ID response header
      - Logs METHOD path → status_code in N ms
    """

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)
        self._logger = logging.getLogger("dms.access")

    async def dispatch(self, request: Request, call_next) -> Response:
        # Honour client-supplied id or generate a fresh one
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        request.state.request_id = request_id
        token = _request_id_var.set(request_id)

        start = time.perf_counter()
        try:
            response: Response = await call_next(request)
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            _request_id_var.reset(token)

        response.headers["X-Request-ID"] = request_id

        # Sanitised access log (no credentials, no query-string tokens)
        path = request.url.path
        self._logger.info(
            "%s %s → %d  [%.1f ms]  rid=%s",
            request.method,
            path,
            response.status_code,
            elapsed_ms,
            request_id,
        )

        # Record operational telemetry metrics
        try:
            from app.services.metrics_service import metrics_service
            metrics_service.record_http_request(request.method, path, response.status_code, elapsed_ms)
        except Exception:
            pass

        return response


DEFAULT_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "frame-src 'self' blob:; "
    "object-src 'none'; "
    "frame-ancestors 'self'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


TRUSTED_PROXIES = {"127.0.0.1", "::1", "localhost"}


def _is_https_request(request: Optional[Request]) -> bool:
    if request is None:
        return False
    if (request.url.scheme or "").lower() == "https":
        return True
    client_host = request.client.host if request.client else None
    if client_host in TRUSTED_PROXIES:
        forwarded_proto = (request.headers.get("x-forwarded-proto", "") or "").split(",")[0].strip().lower()
        return forwarded_proto == "https"
    return False


def apply_security_headers(response: Response, request: Optional[Request] = None) -> Response:
    """Apply baseline HTTP security headers without overwriting stricter route-level policies."""
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Content-Security-Policy", DEFAULT_CONTENT_SECURITY_POLICY)
    if settings.is_production and _is_https_request(request):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach baseline HTTP security headers across API and static responses."""

    async def dispatch(self, request: Request, call_next) -> Response:
        response: Response = await call_next(request)
        return apply_security_headers(response, request)


# ── Logging configuration ─────────────────────────────────────────────────────
def configure_logging(level: str = "INFO") -> None:
    """
    Set up structured console logging with request-id injection and sensitive data redaction.

    Call once at application startup. Uses a format that is grep-friendly
    and easy to ship to log aggregators.
    """
    fmt = (
        "%(asctime)s | %(levelname)-8s | %(name)s | rid=%(request_id)s | %(message)s"
    )
    handler = logging.StreamHandler()
    handler.addFilter(_RequestIdFilter())
    handler.setFormatter(RedactingFormatter(fmt, datefmt="%Y-%m-%dT%H:%M:%S"))

    root = logging.getLogger()
    root.setLevel(level)
    # Avoid duplicate handlers when uvicorn reloads
    if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        root.addHandler(handler)

    # Persistent rotating file handler for Dynamic RBAC shadow comparison events
    # NOTE: Single-process rotating handler (safe for local single-process Uvicorn).
    # Multi-worker deployments must ship stdout/logs to a centralized collector or per-worker files.
    try:
        import os
        from logging.handlers import RotatingFileHandler
        from pathlib import Path
        from app.logging_redactor import ShadowSafeRedactingFormatter

        class _SecureShadowRotatingFileHandler(RotatingFileHandler):
            """RotatingFileHandler that enforces 0600 POSIX permissions on active and rotated files."""

            def _apply_file_mode(self, path_str: str) -> None:
                if os.name != "posix":
                    return
                p = Path(path_str)
                if p.exists() and not p.is_symlink():
                    os.chmod(p, 0o600)

            def _open(self):
                stream = super()._open()
                self._apply_file_mode(self.baseFilename)
                return stream

            def doRollover(self) -> None:
                super().doRollover()
                self._apply_file_mode(self.baseFilename)
                for idx in range(1, self.backupCount + 1):
                    self._apply_file_mode(f"{self.baseFilename}.{idx}")

        default_shadow_log = Path(__file__).resolve().parent.parent / "logs" / "rbac_shadow.log"
        shadow_log_path = Path(os.getenv("RBAC_SHADOW_LOG_PATH", str(default_shadow_log)))

        if os.name == "posix":
            if shadow_log_path.parent.is_symlink():
                raise PermissionError("Refusing to chmod symlink shadow log directory.")
            shadow_log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(shadow_log_path.parent, 0o700)
            if shadow_log_path.exists():
                if shadow_log_path.is_symlink():
                    raise PermissionError("Refusing to use symlink shadow log file.")
                os.chmod(shadow_log_path, 0o600)
        else:
            shadow_log_path.parent.mkdir(parents=True, exist_ok=True)

        shadow_logger = logging.getLogger("dms.rbac.shadow")
        shadow_logger.setLevel(logging.INFO)
        if not any(isinstance(h, RotatingFileHandler) for h in shadow_logger.handlers):
            shadow_handler = _SecureShadowRotatingFileHandler(
                str(shadow_log_path),
                maxBytes=10 * 1024 * 1024,
                backupCount=10,
                encoding="utf-8",
            )
            shadow_handler.setLevel(logging.INFO)
            shadow_handler.addFilter(_RequestIdFilter())
            shadow_handler.setFormatter(ShadowSafeRedactingFormatter(fmt, datefmt="%Y-%m-%dT%H:%M:%S"))
            shadow_logger.addHandler(shadow_handler)
        if int(os.getenv("WEB_CONCURRENCY", "1") or "1") > 1:
            shadow_logger.warning(
                "RBAC_SHADOW_MULTIPROCESS_WARNING WEB_CONCURRENCY>1 detected; standard RotatingFileHandler is single-process only."
            )
    except Exception:
        # Logging setup failure must never block application startup or requests
        pass

    # Apply redaction filters and formatters across root, Uvicorn, and app loggers
    apply_redaction_filters()

    # Quieten noisy third-party loggers
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("multipart").setLevel(logging.WARNING)
