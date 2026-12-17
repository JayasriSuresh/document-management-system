"""
Stage 5.3 Tests — Shadow Mode Validation, Mismatch Classification, Monitoring & Pilot Readiness.
"""

from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import uuid

from app.auth.dynamic_rbac import (
    DynamicEvaluationResult,
    PLATFORM_TENANT_PROHIBITED,
    classify_shadow_mismatch,
    run_shadow_comparison,
    shadow_stats,
)
from app.auth.permissions import (
    DOCUMENT_DELETE,
    DOCUMENT_UPLOAD,
    FOLDER_MANAGE,
    FOLDER_VIEW,
    PLATFORM_MANAGE,
)
from app.cli.rbac_shadow_report import assess_company_readiness, parse_shadow_log_file
from app.models import (
    CompanyAdminPolicy,
    CompanyRole,
    CompanyRoleVersion,
    UserBranchAssignment,
    UserRole,
    UserRoleAssignment,
)
from tests.test_rbac_phase2_evaluator import _login
from tests.test_rbac_stage5_2_enforcement import _seed_enforced_fixture


def test_shadow_mode_authoritative_legacy_and_mismatch_classification(client, db, caplog, monkeypatch):
    shadow_stats.reset()
    suffix = uuid.uuid4().hex[:6]
    s = _seed_enforced_fixture(db, suffix, rbac_mode="shadow")

    # 1. Legacy allow + Dynamic allow (match)
    hdr_staff = _login(client, s["u_staff1"].email, s["pwd"], portal="app")
    r1 = client.get("/api/folders", headers=hdr_staff)
    assert r1.status_code == 200

    # 2. Legacy allow + Dynamic deny (missing_code_owned_permission):
    # Give STAFF an empty v2 snapshot while company stays in shadow mode -> legacy MUST STILL ALLOW (200)
    staff_role = s["roles"]["STAFF"]
    db.add(CompanyRoleVersion(company_id=s["c"].id, role_id=staff_role.id, version=2, permissions_json=[]))
    staff_role.version = 2
    db.commit()

    with caplog.at_level(logging.WARNING, logger="dms.rbac.shadow"):
        r2 = client.get("/api/folders", headers={**hdr_staff, "X-Request-ID": "req-shadow-53-test"})
    assert r2.status_code == 200, "Shadow mode must NEVER block legacy-allowed request"

    # 3. Legacy deny + Dynamic allow:
    # Legacy STAFF lacks DOCUMENT_DELETE / FOLDER_MANAGE, even if v3 grants FOLDER_MANAGE -> legacy MUST DENY (403)
    db.add(CompanyRoleVersion(company_id=s["c"].id, role_id=staff_role.id, version=3, permissions_json=[FOLDER_VIEW, FOLDER_MANAGE]))
    staff_role.version = 3
    db.commit()
    r3 = client.post("/api/folders", headers=hdr_staff, json={"name": f"ShadowDeny_{suffix}", "branch_id": s["b1"].id})
    assert r3.status_code == 403, "Shadow mode must NEVER grant legacy-denied request"

    # 4. Dynamic evaluator exception must NOT alter legacy outcome and must record dynamic_evaluator_error
    from app.auth import dynamic_rbac
    monkeypatch.setattr(dynamic_rbac, "evaluate_permission", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    r4 = client.get("/api/folders", headers=hdr_staff)
    assert r4.status_code == 200
    snap = shadow_stats.snapshot(company_id=s["c"].id)
    assert snap["dynamic_evaluation_errors"] >= 1
    assert snap["mismatch_categories"].get("dynamic_evaluator_error", 0) >= 1

    # 5. Sensitive info check in logs
    log_text = "\n".join(rec.getMessage() for rec in caplog.records if rec.name == "dms.rbac.shadow")
    assert "req-shadow-53-test" in log_text
    assert s["pwd"] not in log_text
    assert "Bearer " not in log_text


def test_shadow_mismatch_categories_and_log_parser(db, tmp_path: Path):
    shadow_stats.reset()
    suffix = uuid.uuid4().hex[:6]
    s = _seed_enforced_fixture(db, suffix, rbac_mode="shadow")

    # Verify all required classification categories map deterministically
    cases = [
        ("no_active_assignment", "missing_active_role_assignment"),
        ("multiple_active_assignments", "multiple_active_role_assignments"),
        ("expired", "invalid_or_expired_role_assignment"),
        ("null_role_id", "invalid_or_expired_role_assignment"),
        ("inactive_role", "retired_or_inactive_company_role"),
        ("missing_role_version", "missing_or_invalid_role_version"),
        ("missing_permission", "missing_code_owned_permission"),
        ("company_admin_policy_denied", "company_admin_policy_restriction"),
        ("branch_scope_denied", "branch_assignment_mismatch"),
        ("inactive_branch", "branch_lifecycle_mismatch"),
        ("company_only_permission_on_branch_role", "company_scope_mismatch"),
    ]
    for reason, expected_cat in cases:
        ev = DynamicEvaluationResult(allowed=False, reason=reason, company_id=s["c"].id, user_id=s["u_staff1"].id)
        classified = classify_shadow_mismatch(True, ev)
        assert classified is not None
        assert classified["direction"] == "legacy_allow_dynamic_deny"
        assert classified["category"] == expected_cat

    ev_ok = DynamicEvaluationResult(allowed=True, reason="allowed", company_id=s["c"].id, user_id=s["u_staff1"].id)
    scope_div = classify_shadow_mismatch(True, ev_ok, resource_scope_mismatch=True)
    assert scope_div is not None and scope_div["category"] == "resource_scope_mismatch"

    # Run direct shadow comparisons and verify log file parser + aggregation
    r_match = run_shadow_comparison(
        db,
        company_id=s["c"].id,
        user_id=s["u_staff1"].id,
        permission_code=DOCUMENT_UPLOAD,
        legacy_allowed=True,
        requested_branch_id=s["b1"].id,
        request_id="corr-1",
    )
    r_mismatch = run_shadow_comparison(
        db,
        company_id=s["c"].id,
        user_id=s["u_staff1"].id,
        permission_code=DOCUMENT_DELETE,
        legacy_allowed=True,
        requested_branch_id=s["b1"].id,
        request_id="corr-2",
    )
    assert r_match["mismatch_category"] is None
    assert r_mismatch["mismatch_category"] == "missing_code_owned_permission"

    import json
    log_file = tmp_path / "shadow.log"
    log_file.write_text(
        f"2026-12-10 INFO RBAC_SHADOW_MATCH {json.dumps(r_match)}\n"
        f"2026-12-10 WARN RBAC_SHADOW_MISMATCH {json.dumps(r_mismatch)}\n"
        "2026-12-10 WARN RBAC_SHADOW_MISMATCH {malformed_json\n",
        encoding="utf-8",
    )
    parsed = parse_shadow_log_file(log_file, company_id=s["c"].id)
    assert parsed["monitoring_status"] == "degraded_malformed_lines"
    assert parsed["malformed_line_count"] == 1
    assert parsed["total_comparisons"] == 2
    assert parsed["total_mismatches"] == 1
    assert parsed["mismatch_rate"] == 0.5
    assert parsed["by_permission"][DOCUMENT_DELETE]["mismatches"] == 1
    assert "STAFF" in parsed["role_coverage"]

    # Missing vs zero-event log distinction
    missing_parsed = parse_shadow_log_file(tmp_path / "does_not_exist.log")
    assert missing_parsed["monitoring_status"] == "log_file_missing"
    empty_file = tmp_path / "empty.log"
    empty_file.write_text("", encoding="utf-8")
    empty_parsed = parse_shadow_log_file(empty_file)
    assert empty_parsed["monitoring_status"] == "zero_events_recorded"


def test_shadow_redaction_preserves_codes_and_redacts_secrets():
    import json
    import logging
    from app.logging_redactor import RedactingFormatter, ShadowSafeRedactingFormatter, redact_shadow_log_line

    payload = {
        "company_id": 24,
        "permission_code": "invoice.sales.manage_all_drafts",
        "role_code": "GLOBAL_ADMIN",
        "password": "SuperSecretPassword!",
        "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxIn0.sig",
        "api_key": "sk-secret-123",
        "mfa_secret": "JBSWY3DPEHPK3PXP",
        "nested": {"recovery_code": "ABCD-1234", "token": "tok_xyz"},
    }
    raw = f"RBAC_SHADOW_MISMATCH {json.dumps(payload)}"
    fmt_shadow = ShadowSafeRedactingFormatter("%(message)s")
    rec = logging.LogRecord("dms.rbac.shadow", logging.WARNING, "", 0, raw, None, None)
    out = fmt_shadow.format(rec)
    parsed = json.loads(out.split("RBAC_SHADOW_MISMATCH ", 1)[1])

    assert parsed["permission_code"] == "invoice.sales.manage_all_drafts"
    assert parsed["role_code"] == "GLOBAL_ADMIN"
    assert parsed["password"] == "[REDACTED]"
    assert parsed["access_token"] == "[REDACTED]"
    assert parsed["api_key"] == "[REDACTED]"
    assert parsed["mfa_secret"] == "[REDACTED]"
    assert parsed["nested"]["recovery_code"] == "[REDACTED]"
    assert parsed["nested"]["token"] == "[REDACTED]"

    # Other loggers still redact generic 'code'
    other_fmt = RedactingFormatter("%(message)s")
    other_rec = logging.LogRecord("dms.access", logging.INFO, "", 0, '{"code": "secret_code"}', None, None)
    assert "[REDACTED]" in other_fmt.format(other_rec)
    assert redact_shadow_log_line("Bearer mysecrettoken123") == "Bearer [REDACTED]"


def test_shadow_filesystem_permissions_and_symlink_safety(tmp_path: Path, monkeypatch):
    import logging
    import os
    import stat
    from logging.handlers import RotatingFileHandler
    from app.middleware import configure_logging

    shadow_logger = logging.getLogger("dms.rbac.shadow")
    old_handlers = [h for h in shadow_logger.handlers if isinstance(h, RotatingFileHandler)]
    for h in old_handlers:
        shadow_logger.removeHandler(h)

    try:
        # 1. Overly permissive existing dir (0777) & file (0666) get restricted to 0700 / 0600
        log_dir = tmp_path / "sec_logs"
        log_dir.mkdir(mode=0o777)
        os.chmod(log_dir, 0o777)
        log_file = log_dir / "rbac_shadow.log"
        log_file.write_text("", encoding="utf-8")
        os.chmod(log_file, 0o666)

        monkeypatch.setenv("RBAC_SHADOW_LOG_PATH", str(log_file))
        configure_logging(level=logging.INFO)

        if os.name == "posix":
            assert stat.S_IMODE(log_dir.stat().st_mode) == 0o700
            assert stat.S_IMODE(log_file.stat().st_mode) == 0o600

        # 2. Symlink log file is safely refused without modifying target permissions or crashing startup
        for h in [h for h in shadow_logger.handlers if isinstance(h, RotatingFileHandler)]:
            shadow_logger.removeHandler(h)
            h.close()
        target_file = tmp_path / "outside_target.txt"
        target_file.write_text("keep", encoding="utf-8")
        os.chmod(target_file, 0o644)
        sym_log = log_dir / "sym_shadow.log"
        sym_log.symlink_to(target_file)
        monkeypatch.setenv("RBAC_SHADOW_LOG_PATH", str(sym_log))
        configure_logging(level=logging.INFO)
        if os.name == "posix":
            assert stat.S_IMODE(target_file.stat().st_mode) == 0o644
    finally:
        for h in [h for h in shadow_logger.handlers if isinstance(h, RotatingFileHandler)]:
            shadow_logger.removeHandler(h)
            h.close()
        for h in old_handlers:
            shadow_logger.addHandler(h)


def test_shadow_reporting_rotation_aware_and_deduplicated(tmp_path: Path):
    import json
    from app.cli.rbac_shadow_report import discover_shadow_log_files

    active = tmp_path / "rbac_shadow.log"
    rot1 = tmp_path / "rbac_shadow.log.1"
    rot2 = tmp_path / "rbac_shadow.log.2"

    ev_rot2 = {
        "company_id": 24,
        "user_id": 1,
        "permission_code": DOCUMENT_UPLOAD,
        "role_code": "UPLOADER",
        "legacy_allowed": True,
        "dynamic_allowed": True,
        "mismatch_category": None,
        "mismatch_direction": None,
        "mismatch_type": None,
        "request_id": "r-rot2",
        "timestamp": "2026-12-10T01:00:00+00:00",
        "error_class": None,
    }
    ev_rot1 = {
        "company_id": 24,
        "user_id": 2,
        "permission_code": DOCUMENT_DELETE,
        "role_code": "STAFF",
        "legacy_allowed": True,
        "dynamic_allowed": False,
        "mismatch_category": "missing_code_owned_permission",
        "mismatch_direction": "legacy_allow_dynamic_deny",
        "mismatch_type": "legacy_allow_dynamic_deny:missing_permission",
        "request_id": "r-rot1",
        "timestamp": "2026-12-10T02:00:00+00:00",
        "error_class": None,
    }
    ev_active = {
        "company_id": 40,
        "user_id": 3,
        "permission_code": FOLDER_VIEW,
        "role_code": "ADMIN",
        "legacy_allowed": True,
        "dynamic_allowed": False,
        "mismatch_category": "dynamic_evaluator_error",
        "mismatch_direction": "evaluator_error",
        "mismatch_type": "evaluator_error:dynamic_evaluator_error",
        "request_id": "r-act",
        "timestamp": "2026-12-10T03:00:00+00:00",
        "error_class": "RuntimeError",
    }

    # Include duplicate of ev_rot2 in rot1 to verify deduplication
    rot2.write_text(f"2026-12-10 INFO RBAC_SHADOW_MATCH {json.dumps(ev_rot2)}\n", encoding="utf-8")
    rot1.write_text(
        f"2026-12-10 INFO RBAC_SHADOW_MATCH {json.dumps(ev_rot2)}\n"
        f"2026-12-10 WARN RBAC_SHADOW_MISMATCH {json.dumps(ev_rot1)}\n",
        encoding="utf-8",
    )
    active.write_text(f"2026-12-10 ERROR RBAC_SHADOW_ERROR {json.dumps(ev_active)}\n", encoding="utf-8")

    ordered = discover_shadow_log_files(active)
    assert ordered == [rot2, rot1, active]

    rep_all = parse_shadow_log_file(active)
    assert rep_all["monitoring_status"] == "ok"
    assert rep_all["total_comparisons"] == 3
    assert rep_all["total_mismatches"] == 2
    assert rep_all["dynamic_evaluation_errors"] == 1
    assert rep_all["by_permission"][DOCUMENT_UPLOAD]["total"] == 1
    assert rep_all["by_permission"][DOCUMENT_DELETE]["mismatches"] == 1
    assert rep_all["role_coverage"] == ["ADMIN", "STAFF", "UPLOADER"]

    # Company filter isolates Company 24 (events only in rotated files .2 and .1)
    rep_24 = parse_shadow_log_file(active, company_id=24)
    assert rep_24["total_comparisons"] == 2
    assert rep_24["total_mismatches"] == 1
    assert rep_24["role_coverage"] == ["STAFF", "UPLOADER"]


def test_shadow_match_logged_at_info_and_persisted_to_rotating_file(db, tmp_path: Path, monkeypatch):
    import logging
    from logging.handlers import RotatingFileHandler
    from app.middleware import configure_logging

    shadow_log_path = tmp_path / "rbac_shadow_test.log"
    monkeypatch.setenv("RBAC_SHADOW_LOG_PATH", str(shadow_log_path))
    shadow_logger = logging.getLogger("dms.rbac.shadow")
    # Clear existing RotatingFileHandlers for isolated test
    old_handlers = [h for h in shadow_logger.handlers if isinstance(h, RotatingFileHandler)]
    for h in old_handlers:
        shadow_logger.removeHandler(h)

    try:
        configure_logging(level=logging.INFO)
        suffix = uuid.uuid4().hex[:6]
        s = _seed_enforced_fixture(db, suffix, rbac_mode="shadow")

        rec = run_shadow_comparison(
            db,
            company_id=s["c"].id,
            user_id=s["u_staff1"].id,
            permission_code=DOCUMENT_UPLOAD,
            legacy_allowed=True,
            requested_branch_id=s["b1"].id,
            request_id="req-persist-1",
        )
        assert rec is not None and rec["mismatch_category"] is None
        for h in shadow_logger.handlers:
            h.flush()

        assert shadow_log_path.exists()
        parsed = parse_shadow_log_file(shadow_log_path, company_id=s["c"].id)
        assert parsed["monitoring_status"] == "ok"
        assert parsed["total_comparisons"] == 1
        assert parsed["total_mismatches"] == 0
        assert parsed["by_permission"][DOCUMENT_UPLOAD]["total"] == 1
        assert parsed["role_coverage"] == ["STAFF"]
    finally:
        for h in [h for h in shadow_logger.handlers if isinstance(h, RotatingFileHandler)]:
            shadow_logger.removeHandler(h)
            h.close()
        for h in old_handlers:
            shadow_logger.addHandler(h)


def test_readiness_assessment_and_master_admin_endpoints(client, db, monkeypatch):
    suffix = uuid.uuid4().hex[:6]
    s = _seed_enforced_fixture(db, suffix, rbac_mode="legacy")

    # 1. Clean legacy company -> READY WITH CONDITIONS (shadow_observation_pending)
    rep_ok = assess_company_readiness(db, s["c"].id)
    assert rep_ok["verdict"] == "READY WITH CONDITIONS"
    assert rep_ok["blockers"] == []

    # 2. Tenant user CANNOT access Master Admin shadow/readiness endpoints
    hdr_ga = _login(client, s["u_ga"].email, s["pwd"], portal="company")
    assert client.get("/api/admin/rbac/shadow-summary", headers=hdr_ga).status_code in (401, 403)
    assert client.get(f"/api/admin/rbac/companies/{s['c'].id}/readiness", headers=hdr_ga).status_code in (401, 403)

    # 3. Expired assignment -> NOT READY
    ura = db.query(UserRoleAssignment).filter_by(user_id=s["u_staff1"].id, status="active").first()
    ura.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5)
    db.commit()
    rep_exp = assess_company_readiness(db, s["c"].id)
    assert rep_exp["verdict"] == "NOT READY"
    assert any(b["code"] == "expired_active_assignment" for b in rep_exp["blockers"])
    ura.expires_at = None
    db.commit()

    # 4. Retired role -> NOT READY
    staff_role = s["roles"]["STAFF"]
    staff_role.is_active = False
    db.commit()
    rep_ret = assess_company_readiness(db, s["c"].id)
    assert rep_ret["verdict"] == "NOT READY"
    assert any(b["code"] == "retired_or_inactive_role" for b in rep_ret["blockers"])
    staff_role.is_active = True
    db.commit()

    # 5. Platform-prohibited permission in snapshot -> NOT READY
    prohibited_perm = next(iter(PLATFORM_TENANT_PROHIBITED))
    db.add(CompanyRoleVersion(company_id=s["c"].id, role_id=staff_role.id, version=2, permissions_json=[DOCUMENT_UPLOAD, prohibited_perm]))
    staff_role.version = 2
    db.commit()
    rep_proh = assess_company_readiness(db, s["c"].id)
    assert rep_proh["verdict"] == "NOT READY"
    assert any(b["code"] == "platform_prohibited_in_snapshot" for b in rep_proh["blockers"])

    # 6. Branch lifecycle / assignment mismatch -> NOT READY
    s["b1"].status = "inactive"
    db.commit()
    rep_br = assess_company_readiness(db, s["c"].id)
    assert rep_br["verdict"] == "NOT READY"
    assert any(b["code"] == "inactive_or_missing_branch" for b in rep_br["blockers"])
    s["b1"].status = "active"
    db.commit()

    # 7. Evaluator exception -> NOT READY
    from app.cli import rbac_shadow_report
    monkeypatch.setattr(rbac_shadow_report, "resolve_dynamic_authz", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("eval_err")))
    rep_err = assess_company_readiness(db, s["c"].id)
    assert rep_err["verdict"] == "NOT READY"
    assert any(b["code"] == "evaluator_error" for b in rep_err["blockers"])
