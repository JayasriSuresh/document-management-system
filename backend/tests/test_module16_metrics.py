"""
Module 16 - Operational Metrics, Monitoring, and Telemetry Validation Tests.

Validates:
  1. Thread-safe in-memory metric tracking (requests, latency percentiles, errors).
  2. AI provider token accounting, latency histograms, and failover tracking.
  3. Security event recording (failed logins, MFA challenges, cross-tenant violations).
  4. Middleware auto-instrumentation of inbound HTTP requests.
  5. Dual-export verification: Clean JSON summary (/api/metrics) and Prometheus exposition format (/metrics).
  6. Multi-threaded concurrency safety.
"""

import threading
import uuid
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.database import SessionLocal
from app.models import (
    AccountStatus,
    Branch,
    Company,
    CompanyStatus,
    MasterAdmin,
    User,
    UserRole,
    UserRoleAssignment,
    UserSession,
)
from app.auth import create_access_token, get_password_hash
from app.config import settings
from app.services.metrics_service import metrics_service

client = TestClient(app)


def setup_function():
    metrics_service.reset()


@pytest.fixture
def metrics_actors():
    """Create Master Admin and all non-Master tenant roles for metrics authorization checks."""
    db = SessionLocal()
    uid = uuid.uuid4().hex[:8]
    pwd_hash = get_password_hash("TestPass@123")

    master = MasterAdmin(
        name=f"Metrics Master {uid}",
        email=f"metrics_master_{uid}@platform.local",
        password_hash=pwd_hash,
        status=AccountStatus.ACTIVE,
        token_version=1,
    )
    company = Company(
        name=f"Metrics Corp {uid}",
        code=f"MTR_{uid}",
        status=CompanyStatus.ACTIVE,
    )
    db.add_all([master, company])
    db.flush()

    branch = Branch(company_id=company.id, name="HQ", code=f"HQ_{uid}", status="active")
    db.add(branch)
    db.flush()

    roles_created = {}
    for role_enum in (UserRole.GLOBAL_ADMIN, UserRole.ADMIN, UserRole.STAFF, UserRole.UPLOADER):
        u = User(
            company_id=company.id,
            branch_id=branch.id,
            name=f"{role_enum.value} {uid}",
            email=f"metrics_{role_enum.value.lower()}_{uid}@example.com",
            password_hash=pwd_hash,
            role=role_enum,
            status=AccountStatus.ACTIVE,
            token_version=1,
        )
        db.add(u)
        db.flush()
        scope_type = "company" if role_enum == UserRole.GLOBAL_ADMIN else "branch"
        scope_id = company.id if role_enum == UserRole.GLOBAL_ADMIN else branch.id
        db.add(UserRoleAssignment(user_id=u.id, role=role_enum.value, scope_type=scope_type, scope_id=scope_id))
        aud = settings.JWT_AUDIENCE_COMPANY if role_enum == UserRole.GLOBAL_ADMIN else settings.JWT_AUDIENCE_APP
        tok = create_access_token(
            {
                "sub": u.email,
                "uid": u.id,
                "user_id": u.id,
                "company_id": company.id,
                "branch_id": branch.id,
                "role": role_enum.value,
                "identity_type": "user",
                "token_version": u.token_version,
            },
            audience=aud,
        )
        roles_created[role_enum.value] = (u.id, {"Authorization": f"Bearer {tok}"})

    db.commit()

    master_tok = create_access_token(
        {
            "sub": master.email,
            "master_admin_id": master.id,
            "identity_type": "master_admin",
            "role": "MASTER_ADMIN",
            "token_version": master.token_version,
        },
        audience=settings.JWT_AUDIENCE_PLATFORM,
    )
    roles_created["MASTER_ADMIN"] = (master.id, {"Authorization": f"Bearer {master_tok}"})

    yield roles_created

    try:
        user_ids = [v[0] for k, v in roles_created.items() if k != "MASTER_ADMIN"]
        if user_ids:
            db.query(UserRoleAssignment).filter(UserRoleAssignment.user_id.in_(user_ids)).delete(synchronize_session=False)
            db.query(UserSession).filter(UserSession.user_id.in_(user_ids)).delete(synchronize_session=False)
            db.query(User).filter(User.id.in_(user_ids)).delete(synchronize_session=False)
        db.query(Branch).filter(Branch.id == branch.id).delete(synchronize_session=False)
        db.query(Company).filter(Company.id == company.id).delete(synchronize_session=False)
        db.query(MasterAdmin).filter(MasterAdmin.id == master.id).delete(synchronize_session=False)
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def test_metrics_authorization_enforced(metrics_actors):
    """Anonymous and all tenant roles must be rejected; only Master Admin succeeds."""
    for path in ("/metrics", "/api/metrics"):
        anon_res = client.get(path)
        assert anon_res.status_code == 401, f"Expected 401 for anon on {path}, got {anon_res.status_code}"

        for forbidden_role in ("STAFF", "UPLOADER", "ADMIN", "GLOBAL_ADMIN"):
            _, headers = metrics_actors[forbidden_role]
            res = client.get(path, headers=headers)
            assert res.status_code == 403, f"Expected 403 for {forbidden_role} on {path}, got {res.status_code}"

        _, master_headers = metrics_actors["MASTER_ADMIN"]
        ok_res = client.get(path, headers=master_headers)
        assert ok_res.status_code == 200, f"Expected 200 for MASTER_ADMIN on {path}, got {ok_res.status_code}"


def test_9_1_http_metrics_auto_collection(metrics_actors):
    """Verify middleware automatically records request count, status code, and latency."""
    _, master_headers = metrics_actors["MASTER_ADMIN"]

    res1 = client.get("/health")
    assert res1.status_code == 200

    res2 = client.get("/health")
    assert res2.status_code == 200

    res3 = client.get("/api/metrics", headers=master_headers)
    assert res3.status_code == 200
    data = res3.json()

    assert data["http"]["total_requests"] >= 2
    assert "2xx" in data["http"]["status_breakdown"]
    assert data["http"]["latency_stats"]["count"] >= 2
    assert data["http"]["latency_stats"]["p50"] >= 0.0


def test_9_2_prometheus_exposition_format(metrics_actors):
    """Verify /metrics exports valid Prometheus format with HELP, TYPE, and labels."""
    _, master_headers = metrics_actors["MASTER_ADMIN"]

    # Seed some metrics
    metrics_service.record_http_request("POST", "/api/documents", 201, 145.2)
    metrics_service.record_http_request("POST", "/api/documents", 400, 22.1)
    metrics_service.record_ai_request("gemini", "gemini-2.0-flash", 1200, 450, 850.0, success=True)
    metrics_service.record_ai_fallback("gemini", "openai", reason="quota_exceeded")
    metrics_service.record_security_event("cross_tenant_attempt")
    metrics_service.record_job_execution("ocr_processing", 320.0, success=True)

    res = client.get("/metrics", headers=master_headers)
    assert res.status_code == 200
    assert "text/plain" in res.headers.get("content-type", "")
    content = res.text

    # Verify standard Prometheus structure
    assert "# HELP dms_http_requests_total" in content
    assert "# TYPE dms_http_requests_total counter" in content
    assert 'dms_http_requests_total{method="POST",status="201",family="2xx"} 1' in content

    assert "# HELP dms_ai_requests_total" in content
    assert 'dms_ai_requests_total{provider="gemini",model="gemini-2.0-flash",status="success"} 1' in content
    assert 'dms_ai_tokens_total{provider="gemini",type="input"} 1200' in content
    assert 'dms_ai_tokens_total{provider="gemini",type="output"} 450' in content

    assert "# HELP dms_ai_fallbacks_total" in content
    assert 'dms_ai_fallbacks_total{from_provider="gemini",to_provider="openai"} 1' in content

    assert "# HELP dms_security_events_total" in content
    assert 'dms_security_events_total{event_type="cross_tenant_attempt"} 1' in content

    assert "# HELP dms_background_jobs_total" in content
    assert 'dms_background_jobs_total{job_type="ocr_processing",status="success"} 1' in content


def test_9_3_latency_percentile_computation():
    """Verify p50, p90, p95, and p99 percentiles are mathematically accurate."""
    # Insert 100 known values: 1ms to 100ms
    for i in range(1, 101):
        metrics_service.record_http_request("GET", "/test", 200, float(i))

    summary = metrics_service.get_summary()
    lat = summary["http"]["latency_stats"]

    assert lat["count"] == 100
    assert lat["p50"] == 50.0
    assert lat["p90"] == 90.0
    assert lat["p95"] == 95.0
    assert lat["p99"] == 99.0
    assert lat["avg"] == 50.5


def test_9_4_security_event_aggregation():
    """Verify security event tracking captures and aggregates threat metrics."""
    metrics_service.record_security_event("failed_login")
    metrics_service.record_security_event("failed_login")
    metrics_service.record_security_event("failed_login")
    metrics_service.record_security_event("mfa_challenge_failed")
    metrics_service.record_security_event("rate_limit_exceeded")

    summary = metrics_service.get_summary()
    sec = summary["security"]

    assert sec["failed_login"] == 3
    assert sec["mfa_challenge_failed"] == 1
    assert sec["rate_limit_exceeded"] == 1


def test_9_5_concurrent_metrics_recording_safety():
    """Verify thread-safety when dozens of threads record metrics simultaneously."""
    def worker(worker_id: int):
        for i in range(50):
            metrics_service.record_http_request("GET", f"/api/{worker_id}", 200, float(i))
            metrics_service.record_ai_request("gemini", "flash", 10, 5, 50.0)
            metrics_service.record_security_event("failed_login")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    summary = metrics_service.get_summary()
    assert summary["http"]["total_requests"] == 500
    assert summary["security"]["failed_login"] == 500
    assert summary["ai"]["providers"]["gemini"]["requests_total"] == 500
    assert summary["ai"]["providers"]["gemini"]["tokens_input"] == 5000
