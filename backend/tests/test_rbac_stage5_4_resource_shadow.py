"""
Stage 5.4 Tests — Resource-Level Dynamic RBAC Shadow Parity & Aggregation.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
from pathlib import Path
from types import SimpleNamespace
import uuid

from fastapi import HTTPException
import pytest
from app.auth.document_access_policy import DocumentAccessPolicy
from app.auth.dynamic_rbac import (
    run_resource_shadow_comparison,
    shadow_stats,
)
from app.auth.permissions import (
    DOCUMENT_VIEW_BRANCH,
    DOCUMENT_VIEW_OWN,
    FOLDER_MANAGE,
    INVOICE_SALES_APPROVE,
    INVOICE_SALES_MANAGE_ALL_DRAFTS,
)
from app.cli.rbac_shadow_report import parse_shadow_log_file
from app.context import MasterAdminContext, _build_auth_context
from app.models import (
    AccountStatus,
    Customer,
    Document,
    Folder,
    GstRegistration,
    Invoice,
    OutboundSalesInvoice,
    User,
    UserBranchAssignment,
    UserRole,
    UserRoleAssignment,
)
from app.schemas import SalesInvoiceDraftUpdate
from app.services.folder_service import FolderService
from app.services.invoice_issuance import (
    approve_and_issue_sales_invoice,
    discard_sales_invoice_draft,
    update_sales_invoice_draft,
)
from tests.test_rbac_phase2_evaluator import _login
from tests.test_rbac_stage5_2_enforcement import _seed_enforced_fixture


def _ctx_for_user(client, db, email: str, pwd: str, portal: str = "app"):
    hdr = _login(client, email, pwd, portal=portal)
    token = hdr["Authorization"].split(" ", 1)[1]
    return _build_auth_context(token, db)


def _extract_shadow_events(caplog) -> list[dict]:
    out = []
    for rec in caplog.records:
        msg = rec.getMessage()
        if msg.startswith(("RBAC_SHADOW_MATCH ", "RBAC_SHADOW_MISMATCH ")):
            out.append(json.loads(msg.split(" ", 1)[1]))
    return out


def test_resource_shadow_4_decision_combinations_and_exception_resilience(client, db, caplog, monkeypatch):
    shadow_stats.reset()
    suffix = uuid.uuid4().hex[:6]
    s = _seed_enforced_fixture(db, suffix, rbac_mode="shadow")
    ctx = _ctx_for_user(client, db, s["u_staff1"].email, s["pwd"], portal="app")

    with caplog.at_level(logging.INFO, logger="dms.rbac.shadow"):
        # 1. Legacy Allow + Dynamic Allow -> MATCH
        e1 = run_resource_shadow_comparison(
            ctx,
            resource_type="document",
            permission_code=DOCUMENT_VIEW_OWN,
            legacy_allowed=True,
            dynamic_check=lambda s_ctx: s_ctx.rbac_mode == "enforced",
            target_branch_id=s["b1"].id,
            db=db,
            request_id="req-res-1",
        )
        assert e1["mismatch_category"] is None
        assert e1["authz_layer"] == "resource"
        assert e1["resource_type"] == "document"
        assert e1["branch_id"] == s["b1"].id

        # 2. Legacy Allow + Dynamic Deny -> MISMATCH
        e2 = run_resource_shadow_comparison(
            ctx,
            resource_type="folder",
            permission_code=FOLDER_MANAGE,
            legacy_allowed=True,
            dynamic_check=lambda s_ctx: False,
            target_branch_id=s["b2"].id,
            db=db,
            request_id="req-res-2",
        )
        assert e2["mismatch_category"] is not None
        assert e2["legacy_allowed"] is True
        assert e2["dynamic_allowed"] is False

        # 3. Legacy Deny + Dynamic Allow -> MISMATCH
        e3 = run_resource_shadow_comparison(
            ctx,
            resource_type="sales_invoice_draft",
            permission_code=INVOICE_SALES_MANAGE_ALL_DRAFTS,
            legacy_allowed=False,
            dynamic_check=lambda s_ctx: True,
            target_branch_id=s["b1"].id,
            db=db,
            request_id="req-res-3",
        )
        assert e3["mismatch_category"] is not None
        assert e3["legacy_allowed"] is False
        assert e3["dynamic_allowed"] is True

        # 4. Legacy Deny + Dynamic Deny -> MATCH
        e4 = run_resource_shadow_comparison(
            ctx,
            resource_type="branch",
            permission_code=FOLDER_MANAGE,
            legacy_allowed=False,
            dynamic_check=lambda s_ctx: False,
            target_branch_id=s["b2"].id,
            db=db,
            request_id="req-res-4",
        )
        assert e4["mismatch_category"] is None

        # 5. Evaluator exception -> dynamic_evaluator_error, never raises
        e5 = run_resource_shadow_comparison(
            ctx,
            resource_type="document",
            permission_code=DOCUMENT_VIEW_OWN,
            legacy_allowed=True,
            dynamic_check=lambda s_ctx: (_ for _ in ()).throw(RuntimeError("eval boom")),
            target_branch_id=s["b1"].id,
            db=db,
            request_id="req-res-5",
        )
        assert e5["mismatch_category"] == "dynamic_evaluator_error"

    # 6. Logging failure must not crash
    from app.auth import dynamic_rbac
    monkeypatch.setattr(dynamic_rbac.shadow_logger, "info", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(dynamic_rbac.shadow_logger, "warning", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    e6 = run_resource_shadow_comparison(
        ctx,
        resource_type="document",
        permission_code=DOCUMENT_VIEW_OWN,
        legacy_allowed=True,
        dynamic_check=lambda s_ctx: True,
        target_branch_id=s["b1"].id,
        db=db,
    )
    assert e6 is not None
    assert e6["error_class"] == "OSError"
    assert e6["mismatch_category"] == "dynamic_evaluator_error"


def test_resource_shadow_document_access_and_30_day_uploader(client, db, caplog):
    shadow_stats.reset()
    suffix = uuid.uuid4().hex[:6]
    s = _seed_enforced_fixture(db, suffix, rbac_mode="shadow")

    u_up = User(
        company_id=s["c"].id,
        branch_id=s["b1"].id,
        email=f"up_{suffix}@example.com",
        password_hash=s["u_staff1"].password_hash,
        name=f"Uploader {suffix}",
        role=UserRole.UPLOADER,
        status=AccountStatus.ACTIVE,
    )
    u_multi = User(
        company_id=s["c"].id,
        branch_id=s["b1"].id,
        email=f"multi_{suffix}@example.com",
        password_hash=s["u_staff1"].password_hash,
        name=f"Multi {suffix}",
        role=UserRole.ADMIN,
        status=AccountStatus.ACTIVE,
    )
    db.add_all([u_up, u_multi])
    db.flush()
    db.add_all([
        UserBranchAssignment(user_id=u_up.id, company_id=s["c"].id, branch_id=s["b1"].id, is_primary=True),
        UserRoleAssignment(user_id=u_up.id, company_id=s["c"].id, role_id=s["roles"]["UPLOADER"].id, role="UPLOADER", scope_type="branch", scope_id=s["b1"].id, status="active"),
        UserBranchAssignment(user_id=u_multi.id, company_id=s["c"].id, branch_id=s["b1"].id, is_primary=True),
        UserBranchAssignment(user_id=u_multi.id, company_id=s["c"].id, branch_id=s["b2"].id, is_primary=False),
        UserRoleAssignment(user_id=u_multi.id, company_id=s["c"].id, role_id=s["roles"]["ADMIN"].id, role="ADMIN", scope_type="branch", scope_id=s["b1"].id, status="active"),
    ])
    db.commit()

    now = datetime.now(timezone.utc)
    doc_b1 = Document(
        company_id=s["c"].id,
        branch_id=s["b1"].id,
        uploaded_by=u_up.id,
        created_at=now - timedelta(days=5),
    )
    doc_b1_old = Document(
        company_id=s["c"].id,
        branch_id=s["b1"].id,
        uploaded_by=u_up.id,
        created_at=now - timedelta(days=45),
    )
    doc_b2 = Document(
        company_id=s["c"].id,
        branch_id=s["b2"].id,
        uploaded_by=s["u_admin"].id,
        created_at=now,
    )
    doc_other_co = Document(
        company_id=s["c"].id + 9999,
        branch_id=s["b1"].id,
        uploaded_by=s["u_ga"].id,
        created_at=now,
    )

    ctx_up = _ctx_for_user(client, db, u_up.email, s["pwd"], portal="app")
    ctx_multi = _ctx_for_user(client, db, u_multi.email, s["pwd"], portal="app")

    with caplog.at_level(logging.INFO, logger="dms.rbac.shadow"):
        # Uploader own doc within 30 days -> allowed (MATCH)
        DocumentAccessPolicy.verify_document_access(ctx_up, DOCUMENT_VIEW_OWN, doc_b1)
        # Uploader own doc > 30 days -> denied 404 (MATCH)
        with pytest.raises(HTTPException) as exc_old:
            DocumentAccessPolicy.verify_document_access(ctx_up, DOCUMENT_VIEW_OWN, doc_b1_old)
        assert exc_old.value.status_code == 404
        # Cross-company doc -> denied 404 (MATCH)
        with pytest.raises(HTTPException) as exc_co:
            DocumentAccessPolicy.verify_document_access(ctx_up, DOCUMENT_VIEW_OWN, doc_other_co)
        assert exc_co.value.status_code == 404
        # Multi-branch user accessing b2 doc -> allowed (MATCH)
        DocumentAccessPolicy.verify_document_access(ctx_multi, DOCUMENT_VIEW_BRANCH, doc_b2)

    events = _extract_shadow_events(caplog)
    res_events = [e for e in events if e.get("authz_layer") == "resource" and e.get("resource_type") == "document"]
    assert len(res_events) >= 4
    assert all(e["mismatch_category"] is None for e in res_events)


def test_resource_shadow_folder_and_target_branch(client, db, caplog):
    shadow_stats.reset()
    suffix = uuid.uuid4().hex[:6]
    s = _seed_enforced_fixture(db, suffix, rbac_mode="shadow")

    f_b1 = Folder(company_id=s["c"].id, branch_id=s["b1"].id, name=f"F1_{suffix}", normalized_name=f"f1_{suffix}", depth=1, created_by=s["u_admin"].id)
    f_b2 = Folder(company_id=s["c"].id, branch_id=s["b2"].id, name=f"F2_{suffix}", normalized_name=f"f2_{suffix}", depth=1, created_by=s["u_ga"].id)
    f_co = Folder(company_id=s["c"].id, branch_id=None, name=f"FCo_{suffix}", normalized_name=f"fco_{suffix}", depth=1, created_by=s["u_ga"].id)
    db.add_all([f_b1, f_b2, f_co])
    db.commit()

    ctx_admin = _ctx_for_user(client, db, s["u_admin"].email, s["pwd"], portal="app")
    ctx_ga = _ctx_for_user(client, db, s["u_ga"].email, s["pwd"], portal="company")

    with caplog.at_level(logging.INFO, logger="dms.rbac.shadow"):
        FolderService._assert_readable(ctx_admin, f_b1)
        FolderService._assert_writable(ctx_admin, f_b1)
        FolderService._assert_target_branch_writable(db, ctx_admin, s["b1"].id)

        # Branch Admin cannot write to company-wide folder or unassigned branch b2
        with pytest.raises(HTTPException) as exc_co:
            FolderService._assert_writable(ctx_admin, f_co)
        assert exc_co.value.status_code == 403

        with pytest.raises(HTTPException) as exc_b2:
            FolderService._assert_target_branch_writable(db, ctx_admin, s["b2"].id)
        assert exc_b2.value.status_code == 403

        # Global Admin can write company-wide target branch
        FolderService._assert_target_branch_writable(db, ctx_ga, None)

    events = _extract_shadow_events(caplog)
    folder_events = [e for e in events if e.get("authz_layer") == "resource" and e.get("resource_type") in ("folder", "branch")]
    assert len(folder_events) >= 6
    assert all(e["mismatch_category"] is None for e in folder_events)


def test_resource_shadow_invoice_drafts_and_sod(client, db, caplog):
    shadow_stats.reset()
    suffix = uuid.uuid4().hex[:6]
    s = _seed_enforced_fixture(db, suffix, rbac_mode="shadow")

    cust = Customer(company_id=s["c"].id, name=f"Cust_{suffix}", email=f"cust_{suffix}@example.com")
    gst = GstRegistration(
        company_id=s["c"].id,
        gstin=f"27AAAAA{s['c'].id:04d}A1Z5",
        legal_name=f"Legal_{suffix}",
        state_code="27",
        state_name="Maharashtra",
        registered_address="123 Test St",
        is_default=True,
    )
    db.add_all([cust, gst])
    db.flush()

    inv_staff = Invoice(
        company_id=s["c"].id,
        branch_id=s["b1"].id,
        gst_registration_id=gst.id,
        kind="generated",
        status="draft",
        created_by=s["u_staff1"].id,
    )
    inv_ga = Invoice(
        company_id=s["c"].id,
        branch_id=s["b1"].id,
        gst_registration_id=gst.id,
        kind="generated",
        status="pending_approval",
        invoice_date=datetime.now(timezone.utc).date(),
        taxable_amount=Decimal("100.00"),
        grand_total=Decimal("100.00"),
        created_by=s["u_ga"].id,
    )
    db.add_all([inv_staff, inv_ga])
    db.flush()
    db.add_all([
        OutboundSalesInvoice(company_id=s["c"].id, invoice_id=inv_staff.id, customer_id=cust.id, gst_registration_id=gst.id, financial_year="2026-27", place_of_supply_state_code="27", place_of_supply_state_name="Maharashtra"),
        OutboundSalesInvoice(company_id=s["c"].id, invoice_id=inv_ga.id, customer_id=cust.id, gst_registration_id=gst.id, financial_year="2026-27", place_of_supply_state_code="27", place_of_supply_state_name="Maharashtra"),
    ])
    u_staff_b1 = User(
        company_id=s["c"].id,
        branch_id=s["b1"].id,
        email=f"staff_b1_{suffix}@example.com",
        password_hash=s["u_staff1"].password_hash,
        name=f"Staff B1 {suffix}",
        role=UserRole.STAFF,
        status=AccountStatus.ACTIVE,
    )
    db.add(u_staff_b1)
    db.flush()
    db.add_all([
        UserBranchAssignment(user_id=u_staff_b1.id, company_id=s["c"].id, branch_id=s["b1"].id, is_primary=True),
        UserRoleAssignment(user_id=u_staff_b1.id, company_id=s["c"].id, role_id=s["roles"]["STAFF"].id, role="STAFF", scope_type="branch", scope_id=s["b1"].id, status="active"),
    ])
    db.commit()

    ctx_admin = _ctx_for_user(client, db, s["u_admin"].email, s["pwd"], portal="app")
    ctx_ga = _ctx_for_user(client, db, s["u_ga"].email, s["pwd"], portal="company")

    with caplog.at_level(logging.INFO, logger="dms.rbac.shadow"):
        # ADMIN (b1) editing STAFF1's draft (b1) exercises sales_invoice_draft shadow comparison
        try:
            update_sales_invoice_draft(db, ctx_admin, inv_staff.id, SalesInvoiceDraftUpdate(notes="x"))
        except HTTPException as exc_edit:
            assert exc_edit.status_code == 403

        # ADMIN (b1) discarding STAFF1's draft (b1) exercises sales_invoice_draft shadow comparison
        try:
            discard_sales_invoice_draft(db, ctx_admin, inv_staff.id)
        except HTTPException as exc_disc:
            assert exc_disc.status_code == 403

        # GA cannot approve own invoice (SoD) -> 403 (MATCH)
        with pytest.raises(HTTPException) as exc_sod:
            approve_and_issue_sales_invoice(db, ctx_ga, inv_ga.id)
        assert exc_sod.value.status_code == 403

    events = _extract_shadow_events(caplog)
    draft_events = [e for e in events if e.get("resource_type") == "sales_invoice_draft"]
    sod_events = [e for e in events if e.get("resource_type") == "sales_invoice_approval"]
    assert len(draft_events) == 2
    assert all(e["mismatch_category"] is None for e in draft_events)
    assert len(sod_events) == 1
    assert sod_events[0]["mismatch_category"] is None


def test_resource_shadow_master_admin_and_cli_aggregation(tmp_path: Path):
    shadow_stats.reset()
    ma_ctx = MasterAdminContext(
        admin_id=1,
        admin_email="ma@example.com",
        admin_name="Master Admin",
        status=AccountStatus.ACTIVE,
        token_version=1,
    )
    assert run_resource_shadow_comparison(
        ma_ctx,
        resource_type="document",
        permission_code=DOCUMENT_VIEW_OWN,
        legacy_allowed=True,
        dynamic_check=lambda s: True,
    ) is None

    log_file = tmp_path / "shadow_54.log"
    lines = [
        '2026-12-10 10:00:00 INFO [dms.rbac.shadow] RBAC_SHADOW_MATCH {"company_id": 99, "user_id": 1, "role_code": "STAFF", "permission_code": "document.view_own", "authz_layer": "permission_gate", "resource_type": null, "mismatch_category": null, "request_id": "r1", "timestamp": "2026-12-10T10:00:00Z"}',
        '2026-12-10 10:00:01 INFO [dms.rbac.shadow] RBAC_SHADOW_MATCH {"company_id": 99, "user_id": 1, "role_code": "STAFF", "permission_code": "document.view_own", "authz_layer": "resource", "resource_type": "document", "mismatch_category": null, "request_id": "r2", "timestamp": "2026-12-10T10:00:01Z"}',
        '2026-12-10 10:00:02 WARNING [dms.rbac.shadow] RBAC_SHADOW_MISMATCH {"company_id": 99, "user_id": 2, "role_code": "ADMIN", "permission_code": "folder.manage", "authz_layer": "resource", "resource_type": "folder", "mismatch_category": "branch_scope_mismatch", "request_id": "r3", "timestamp": "2026-12-10T10:00:02Z"}',
    ]
    log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    parsed = parse_shadow_log_file(log_file, company_id=99)
    assert parsed["total_comparisons"] == 3
    assert parsed["total_mismatches"] == 1
    assert parsed["by_layer"]["permission_gate"]["total"] == 1
    assert parsed["by_layer"]["resource"]["total"] == 2
    assert parsed["by_layer"]["resource"]["mismatches"] == 1
    assert parsed["by_resource_type"]["document"]["total"] == 1
    assert parsed["by_resource_type"]["document"]["mismatches"] == 0
    assert parsed["by_resource_type"]["folder"]["mismatches"] == 1
