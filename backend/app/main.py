"""
DMS FastAPI application entry point.

Startup order:
  1. configure_logging()               — structured logs with request-id
  2. validate_production_config()      — hard-fail on bad config in production
  3. Base.metadata.create_all()        — idempotent table creation (dev/test)
  4. Middleware registration           — CORS, request-id
  5. Router registration               — auth, documents, invoices
  6. Error handlers                    — standardized JSON error shape
  7. Static frontend mount             — served last, after all API routes
"""

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.auth.dependencies import require_permission, requires
from app.auth.permissions import PLATFORM_MANAGE
from app.config import settings, validate_production_config
from app.context import MasterAdminContext
from app.database import engine, Base
from app.logging_redactor import apply_redaction_filters
from app.middleware import (
    RequestIdMiddleware,
    SecurityHeadersMiddleware,
    apply_security_headers,
    configure_logging,
    get_request_id,
)
from app.routers import (
    auth,
    documents,
    invoices,
    admin,
    onboarding,
    company,
    audit,
    mfa,
    templates,
    review,
    gst_registrations,
    customers,
    sales_invoices,
    dashboard,
    branch_users,
    document_types,
    folders,
    rbac,
    upload_submissions,
)
from app.routers.ai import platform_ai_router, company_ai_router, branch_ai_router

# ── Logging must be first ──────────────────────────────────────────────────
configure_logging(level="DEBUG" if settings.is_development else "INFO")

logger = logging.getLogger("dms.startup")


# ── Lifespan (startup / shutdown) ─────────────────────────────────────────
@asynccontextmanager
async def lifespan(application: FastAPI):
    # ── Startup ──────────────────────────────────────────────────────────
    apply_redaction_filters()
    validate_production_config(settings)
    logger.info(
        "Starting DMS | env=%s | db=%s",
        settings.APP_ENV,
        settings.DATABASE_URL.split("@")[-1],  # host/db only — no creds
    )

    # Idempotent table creation — Alembic handles migrations in production,
    # but create_all ensures the dev / test environments bootstrap cleanly.
    Base.metadata.create_all(bind=engine)
    logger.info("Database tables verified.")

    yield

    # ── Shutdown ─────────────────────────────────────────────────────────
    logger.info("DMS shutdown complete.")


# ── Application factory ────────────────────────────────────────────────────
app = FastAPI(
    title="DMS API",
    description="Document Management System — backend API",
    version="1.0.0",
    # Disable automatic OpenAPI/Swagger in production to reduce attack surface
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None if settings.is_production else "/redoc",
    openapi_url=None if settings.is_production else "/openapi.json",
    lifespan=lifespan,
)


# ── Middleware ─────────────────────────────────────────────────────────────
# 1. Request-ID (innermost — must wrap business logic)
app.add_middleware(RequestIdMiddleware)

# 2. HTTP security headers (wraps API, static SPA, and handled HTTP errors)
app.add_middleware(SecurityHeadersMiddleware)

# 3. CORS
#    In production, CORS_ORIGINS must be a comma-separated list of
#    allowed frontend origins, not '*'.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Standardised error handlers ────────────────────────────────────────────
def _error_body(status_code: int, detail: str, request_id: str) -> dict:
    return {
        "error": {
            "status": status_code,
            "detail": detail,
            "request_id": request_id,
        }
    }


def _resolve_error_request_id(request: Request) -> str:
    state_rid = getattr(getattr(request, "state", None), "request_id", None)
    if state_rid and state_rid != "-":
        return state_rid
    rid = get_request_id()
    if rid and rid != "-":
        return rid
    return request.headers.get("X-Request-ID") or "-"


def _build_error_response(request: Request, status_code: int, detail: str) -> JSONResponse:
    rid = _resolve_error_request_id(request)
    resp = JSONResponse(
        status_code=status_code,
        content=_error_body(status_code, detail, rid),
    )
    if rid != "-":
        resp.headers.setdefault("X-Request-ID", rid)
    apply_security_headers(resp, request)
    return resp


@app.exception_handler(404)
async def not_found_handler(request: Request, exc):
    return _build_error_response(request, status.HTTP_404_NOT_FOUND, "Resource not found")


@app.exception_handler(405)
async def method_not_allowed_handler(request: Request, exc):
    return _build_error_response(request, status.HTTP_405_METHOD_NOT_ALLOWED, "Method not allowed")


@app.exception_handler(500)
async def internal_error_handler(request: Request, exc):
    rid = _resolve_error_request_id(request)
    logger.exception("Unhandled error [rid=%s]", rid, exc_info=exc)
    return _build_error_response(request, status.HTTP_500_INTERNAL_SERVER_ERROR, "Internal server error")


# ── Routers ────────────────────────────────────────────────────────────────
app.include_router(auth.router)
app.include_router(documents.router)
app.include_router(invoices.router)
app.include_router(admin.router)
app.include_router(onboarding.router)
app.include_router(company.router)
app.include_router(audit.router)
app.include_router(mfa.router)
app.include_router(platform_ai_router)
app.include_router(company_ai_router)
app.include_router(branch_ai_router)
app.include_router(templates.router)
app.include_router(review.router)
app.include_router(gst_registrations.router)
app.include_router(document_types.router)
app.include_router(folders.router)
app.include_router(customers.router)
app.include_router(sales_invoices.router)
app.include_router(dashboard.router)
app.include_router(branch_users.router)
app.include_router(rbac.router)
app.include_router(upload_submissions.router)


# ── Health check ───────────────────────────────────────────────────────────
@app.get("/health", tags=["ops"])
def health():
    return {"status": "ok", "env": settings.APP_ENV}


# ── Operational Metrics & Telemetry ────────────────────────────────────────
@app.get("/metrics", tags=["ops"])
@requires(PLATFORM_MANAGE)
def prometheus_metrics(
    _admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
):
    from fastapi.responses import PlainTextResponse
    from app.services.metrics_service import metrics_service
    return PlainTextResponse(metrics_service.to_prometheus(), media_type="text/plain; version=0.0.4; charset=utf-8")


@app.get("/api/metrics", tags=["ops"])
@requires(PLATFORM_MANAGE)
def json_metrics(
    _admin_ctx: MasterAdminContext = Depends(require_permission(PLATFORM_MANAGE)),
):
    from app.services.metrics_service import metrics_service
    return metrics_service.get_summary()


# ── React frontend static files (must come LAST — after all API routes) ───
frontend_path = Path(__file__).parent.parent.parent / "frontend" / "dist"

if frontend_path.exists():
    app.mount(
        "/assets",
        StaticFiles(directory=frontend_path / "assets"),
        name="frontend-assets",
    )

    @app.api_route("/{full_path:path}", methods=["GET", "HEAD"])
    def serve_frontend(request: Request, full_path: str):
        if full_path.startswith("api/"):
            return _build_error_response(request, status.HTTP_404_NOT_FOUND, "Not found")
        return FileResponse(frontend_path / "index.html")
