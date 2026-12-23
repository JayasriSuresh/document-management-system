"""
Phase 2 Regression Tests: API Contracts, Sales Invoice Round-Trip,
AI Provider & Request Contracts, Permission Alignment, FX Rate, and Retention.
"""

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
import pytest

from app.main import app
from app.auth import create_access_token
from app.auth import dependencies as auth_deps
from app.auth.permissions import INVOICE_SALES_APPROVE, INVOICE_SALES_CREATE
from app.context import AuthContext, MasterAdminContext
from app.database import get_db
from app.models import AccountStatus, CompanyStatus, UserRole
from app.routers import sales_invoices as sales_invoices_router
from app.services import currency_service, invoice_issuance
from app.services.retention_service import RetentionService


class _QueryStub:
    def __init__(self, first_obj=None, all_objs=None, count_val=0):
        self._first = first_obj
        self._all = list(all_objs) if all_objs is not None else ([] if first_obj is None else [first_obj])
        self._count = count_val

    def filter(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def with_for_update(self, *args, **kwargs):
        return self

    def first(self):
        return self._first

    def one(self):
        return self._first

    def all(self):
        return list(self._all)

    def count(self):
        return self._count

    def update(self, *args, **kwargs):
        return 0


def _user_ctx(*, permissions=None, role=UserRole.ADMIN) -> AuthContext:
    return AuthContext(
        user_id=10,
        user_email="user10@example.com",
        user_name="User 10",
        role=role,
        company_id=100,
        company_name="Test Corp",
        company_code="TEST",
        company_status=CompanyStatus.ACTIVE,
        branch_id=1,
        branch_name="Branch 1",
        branch_code="BR1",
        permissions=set(permissions or set()),
        rbac_mode="enforced",
        dynamic_role_code=role.value,
        dynamic_branch_ids=(1,),
    )


def _master_ctx() -> MasterAdminContext:
    return MasterAdminContext(
        admin_id=1,
        admin_email="root@example.com",
        admin_name="Platform Root",
        status=AccountStatus.ACTIVE,
        token_version=1,
    )


def _user_headers(user_id: int = 10) -> dict[str, str]:
    token = create_access_token({"sub": str(user_id), "token_version": 1, "identity_type": "user"})
    return {"Authorization": f"Bearer {token}"}


def _master_headers(admin_id: int = 1) -> dict[str, str]:
    token = create_access_token({"sub": str(admin_id), "token_version": 1, "identity_type": "master_admin"})
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# F-06: Sales Invoice Tax Preview Contract
# ---------------------------------------------------------------------------

def test_sales_invoice_tax_preview_contract(client, monkeypatch):
    ctx = _user_ctx(permissions={INVOICE_SALES_CREATE})
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda db, payload: ctx)

    # Canonical contract
    r1 = client.post(
        "/api/sales-invoices/preview-tax",
        json={
            "supplier_state_code": "33",
            "place_of_supply": "29",
            "items": [
                {
                    "description": "Consulting",
                    "hsn_sac_code": "998311",
                    "item_type": "services",
                    "quantity": 2,
                    "unit": "hrs",
                    "unit_price": 1000,
                    "gst_rate": 18,
                }
            ],
            "apply_round_off": False,
        },
        headers=_user_headers(),
    )
    assert r1.status_code == 200
    body = r1.json()
    assert body["is_intra_state"] is False
    assert Decimal(str(body["igst_amount"])) == Decimal("360.00")
    assert body["lines"][0]["item_type"] == "services"
    assert body["lines"][0]["classification"] == "services"

    # Legacy alias contract
    r2 = client.post(
        "/api/sales-invoices/preview-tax",
        json={
            "seller_state_code": "33",
            "place_of_supply_state_code": "33",
            "items": [
                {
                    "description": "Monitor",
                    "hsn_sac": "8528",
                    "classification": "goods",
                    "quantity": 1,
                    "unit_price": 1000,
                    "gst_rate": 18,
                }
            ],
        },
        headers=_user_headers(),
    )
    assert r2.status_code == 200
    assert r2.json()["is_intra_state"] is True
    assert Decimal(str(r2.json()["cgst_amount"])) == Decimal("90.00")

    # Missing required state code -> 422
    r_bad = client.post(
        "/api/sales-invoices/preview-tax",
        json={"items": []},
        headers=_user_headers(),
    )
    assert r_bad.status_code == 422


# ---------------------------------------------------------------------------
# F-07: Sales Invoice Rejection Reason
# ---------------------------------------------------------------------------

def test_sales_invoice_rejection_reason_contract(client, monkeypatch):
    ctx = _user_ctx(permissions={INVOICE_SALES_APPROVE})
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda db, payload: ctx)

    captured = {}
    fake_invoice = SimpleNamespace(
        id=101,
        company_id=100,
        branch_id=1,
        folder_id=None,
        folder=None,
        branch=SimpleNamespace(name="Branch 1"),
        kind="generated",
        status="draft",
        invoice_number=None,
        invoice_date=None,
        due_date=None,
        financial_year="2026-27",
        taxable_amount=Decimal("100.00"),
        cgst_amount=Decimal("9.00"),
        sgst_amount=Decimal("9.00"),
        igst_amount=Decimal("0.00"),
        round_off=Decimal("0.00"),
        grand_total=Decimal("118.00"),
        currency="INR",
        notes="[Rejection Reason]: Wrong GSTIN",
        invoice_type="Tax Invoice",
        pdf_filename=None,
        created_by=10,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        items=[],
        signatures=[],
        sales_detail=SimpleNamespace(
            customer=SimpleNamespace(id=5, name="Acme", gstin=None, is_b2c=True),
            gst_registration=SimpleNamespace(id=2, gstin="33AAAAA0000A1Z5", legal_name="Supplier"),
            billing_address_id=11,
            shipping_address_id=12,
            billing_address=None,
            shipping_address=None,
            place_of_supply="29",
            place_of_supply_state_code="29",
            approved_by=None,
            approved_at=None,
            pdf_sha256=None,
            pdf_generated_at=None,
        ),
    )

    def _fake_reject(db, auth_ctx, invoice_id, rejection_notes=None):
        captured["notes"] = rejection_notes
        return fake_invoice

    monkeypatch.setattr(sales_invoices_router, "reject_sales_invoice", _fake_reject)

    db = MagicMock()
    db.query.return_value = _QueryStub(first_obj=SimpleNamespace(name="User 10"))
    app.dependency_overrides[get_db] = lambda: db
    try:
        # Empty reason -> 422
        r_empty = client.post("/api/sales-invoices/101/reject", json={"reason": "   "}, headers=_user_headers())
        assert r_empty.status_code == 422

        # { reason } payload accepted and forwarded
        r_reason = client.post(
            "/api/sales-invoices/101/reject",
            json={"reason": "Wrong GSTIN"},
            headers=_user_headers(),
        )
        assert r_reason.status_code == 200
        assert captured["notes"] == "Wrong GSTIN"

        # { notes } payload accepted and forwarded
        r_notes = client.post(
            "/api/sales-invoices/101/reject",
            json={"notes": "Fix HSN code"},
            headers=_user_headers(),
        )
        assert r_notes.status_code == 200
        assert captured["notes"] == "Fix HSN code"
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# F-08: Sales Invoice Draft Round-Trip Serialization
# ---------------------------------------------------------------------------

def test_sales_invoice_draft_round_trip_fields():
    db = MagicMock()
    db.query.return_value = _QueryStub(first_obj=SimpleNamespace(name="User 10"))

    item = SimpleNamespace(
        id=1,
        item_order=1,
        description="Annual Audit",
        hsn_sac_code="998221",
        item_type="services",
        quantity=Decimal("1.00"),
        unit="nos",
        unit_price=Decimal("5000.00"),
        gross_amount=Decimal("5000.00"),
        discount_percent=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        taxable_amount=Decimal("5000.00"),
        gst_classification="TAXABLE",
        gst_rate=Decimal("18.00"),
        cgst_rate=Decimal("0.00"),
        cgst_amount=Decimal("0.00"),
        sgst_rate=Decimal("0.00"),
        sgst_amount=Decimal("0.00"),
        igst_rate=Decimal("18.00"),
        igst_amount=Decimal("900.00"),
        total_tax_amount=Decimal("900.00"),
        line_total=Decimal("5900.00"),
    )
    invoice = SimpleNamespace(
        id=202,
        company_id=100,
        branch_id=1,
        folder_id=None,
        folder=None,
        branch=SimpleNamespace(name="Branch 1"),
        kind="generated",
        status="draft",
        invoice_number=None,
        invoice_date=None,
        due_date=None,
        financial_year="2026-27",
        taxable_amount=Decimal("5000.00"),
        cgst_amount=Decimal("0.00"),
        sgst_amount=Decimal("0.00"),
        igst_amount=Decimal("900.00"),
        round_off=Decimal("0.00"),
        grand_total=Decimal("5900.00"),
        currency="INR",
        notes="Keep services",
        invoice_type="Bill of Supply",
        pdf_filename=None,
        created_by=10,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        items=[item],
        signatures=[],
        sales_detail=SimpleNamespace(
            customer=SimpleNamespace(id=5, name="Acme", gstin=None, is_b2c=True),
            gst_registration=SimpleNamespace(id=2, gstin="33AAAAA0000A1Z5", legal_name="Supplier"),
            billing_address_id=44,
            shipping_address_id=45,
            billing_address=SimpleNamespace(
                id=44, address_line1="123 Main", address_line2=None, city="Bengaluru",
                state_code="29", state_name="Karnataka", pincode="560001",
            ),
            shipping_address=SimpleNamespace(
                id=45, address_line1="456 Park", address_line2=None, city="Bengaluru",
                state_code="29", state_name="Karnataka", pincode="560002",
            ),
            place_of_supply="29",
            place_of_supply_state_code="29",
            payment_terms="Net 30",
            terms_and_conditions="Pay within 30 days",
            approved_by=None,
            approved_at=None,
            pdf_sha256=None,
            pdf_generated_at=None,
        ),
    )

    out = sales_invoices_router._build_sales_invoice_out(db, invoice)
    assert out.place_of_supply == "29"
    assert out.place_of_supply_state_code == "29"
    assert out.billing_address_id == 44
    assert out.shipping_address_id == 45
    assert out.invoice_type == "Bill of Supply"
    assert out.payment_terms == "Net 30"
    assert out.terms_and_conditions == "Pay within 30 days"
    assert out.items[0].item_type == "services"
    assert out.items[0].classification == "services"


def test_sales_invoice_draft_create_and_update_persistence_round_trip(monkeypatch):
    from app.schemas import SalesInvoiceDraftCreate, SalesInvoiceDraftUpdate
    from app.models import GstRegistration, Customer, CustomerAddress, Branch, Invoice, OutboundSalesInvoice, InvoiceItem

    monkeypatch.setattr(invoice_issuance.audit, "record_event", lambda **kwargs: None)
    monkeypatch.setattr(invoice_issuance.DocumentAccessPolicy, "verify_invoice_access", lambda ctx, perm, inv: inv)

    ctx = _user_ctx(
        permissions={
            INVOICE_SALES_CREATE,
            "invoice.sales.edit",
            "invoice.sales.view",
            "document.view_branch",
        }
    )
    branch = Branch(id=1, company_id=100, name="Branch 1")
    gst_reg = GstRegistration(id=2, company_id=100, gstin="33AAAAA0000A1Z5", legal_name="Supplier", state_code="33", is_active=True)
    customer = Customer(id=5, company_id=100, name="Acme", gstin="29BBBBB0000B1Z5", is_b2c=False, is_active=True)
    addr1 = CustomerAddress(id=44, customer_id=5, address_line1="123 Main", address_line2=None, city="Bengaluru", state_code="29", state_name="Karnataka", pincode="560001")
    addr2 = CustomerAddress(id=45, customer_id=5, address_line1="456 Park", address_line2=None, city="Bengaluru", state_code="29", state_name="Karnataka", pincode="560002")

    store = {"invoice": None, "sales": None, "items": []}

    def _make_db():
        db = MagicMock()
        def _query(model):
            name = getattr(model, "__name__", "")
            if name == "Branch":
                return _QueryStub(first_obj=branch)
            if name == "GstRegistration":
                return _QueryStub(first_obj=gst_reg)
            if name == "Customer":
                return _QueryStub(first_obj=customer)
            if name == "CustomerAddress":
                return _QueryStub(first_obj=addr1)
            if name == "Invoice":
                return _QueryStub(first_obj=store["invoice"])
            if name == "InvoiceItem":
                return _QueryStub(all_objs=store["items"])
            return _QueryStub(first_obj=SimpleNamespace(name="User 10"))

        def _add(obj):
            if isinstance(obj, Invoice):
                obj.id = 777
                obj.branch = branch
                obj.folder = None
                obj.signatures = []
                obj.items = store["items"]
                store["invoice"] = obj
            elif isinstance(obj, OutboundSalesInvoice):
                obj.id = 888
                obj.customer = customer
                obj.gst_registration = gst_reg
                obj.billing_address = addr1
                obj.shipping_address = addr2
                obj.place_of_supply = obj.place_of_supply_state_code
                store["sales"] = obj
                if store["invoice"]:
                    store["invoice"].sales_detail = obj
            elif isinstance(obj, InvoiceItem):
                obj.id = len(store["items"]) + 1
                obj.item_order = obj.line_number
                obj.description = obj.item_description
                obj.hsn_sac_code = obj.hsn_sac
                obj.taxable_amount = obj.taxable_value
                store["items"].append(obj)
                if store["invoice"]:
                    store["invoice"].items.append(obj)

        db.query.side_effect = _query
        db.add.side_effect = _add
        return db

    db = _make_db()
    create_payload = SalesInvoiceDraftCreate(
        branch_id=1,
        gst_registration_id=2,
        customer_id=5,
        billing_address_id=44,
        shipping_address_id=45,
        place_of_supply="29",
        payment_terms="Net 30",
        terms_and_conditions="Pay within 30 days",
        items=[
            {
                "description": "Cloud Retainer",
                "hsn_sac_code": "998314",
                "classification": "services",
                "quantity": 1,
                "unit_price": 2000,
                "gst_rate": 18,
            }
        ],
    )
    created_inv = invoice_issuance.create_sales_invoice_draft(db, ctx, create_payload)
    out1 = sales_invoices_router._build_sales_invoice_out(db, created_inv)
    assert out1.payment_terms == "Net 30"
    assert out1.terms_and_conditions == "Pay within 30 days"
    assert out1.place_of_supply == "29"
    assert out1.billing_address_id == 44
    assert out1.shipping_address_id == 45
    assert out1.items[0].item_type == "services"

    # Update payment_terms and terms_and_conditions
    update_payload = SalesInvoiceDraftUpdate(
        payment_terms="Net 45",
        terms_and_conditions="Updated SLA terms",
    )
    updated_inv = invoice_issuance.update_sales_invoice_draft(db, ctx, 777, update_payload)
    out2 = sales_invoices_router._build_sales_invoice_out(db, updated_inv)
    assert out2.payment_terms == "Net 45"
    assert out2.terms_and_conditions == "Updated SLA terms"
    assert out2.place_of_supply == "29"


def test_currency_service_rejects_invalid_rates():
    db = MagicMock()
    for bad in (0, -10, float("nan"), float("inf"), 10001):
        with pytest.raises(ValueError):
            currency_service.set_usd_to_inr_rate(db, bad)


# ---------------------------------------------------------------------------
# F-09: Master AI Model Request Rejection Contract
# ---------------------------------------------------------------------------

def test_master_ai_model_request_rejection_contract(client, monkeypatch):
    monkeypatch.setattr(auth_deps, "_build_master_admin_context", lambda *args, **kwargs: _master_ctx())
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda db, payload: _user_ctx())

    req_rec = SimpleNamespace(
        id=88,
        company_id=100,
        status="pending",
        decision_by=None,
        decision_reason=None,
        decided_at=None,
    )
    db = MagicMock()
    db.query.return_value = _QueryStub(first_obj=req_rec)
    app.dependency_overrides[get_db] = lambda: db
    try:
        # Non-master admin rejected -> 403
        r_user = client.post(
            "/api/admin/ai/requests/88/reject",
            json={"rejection_reason": "Denied"},
            headers=_user_headers(),
        )
        assert r_user.status_code == 403

        # Empty rejection reason -> 422
        r_empty = client.post(
            "/api/admin/ai/requests/88/reject",
            json={"rejection_reason": "   "},
            headers=_master_headers(),
        )
        assert r_empty.status_code == 422

        # Valid rejection_reason persisted
        r_ok = client.post(
            "/api/admin/ai/requests/88/reject",
            json={"rejection_reason": "Model deprecated"},
            headers=_master_headers(),
        )
        assert r_ok.status_code == 200
        assert req_rec.status == "rejected"
        assert req_rec.decision_reason == "Model deprecated"
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# F-10: AI Provider Creation & Update Contract
# ---------------------------------------------------------------------------

def test_ai_provider_creation_and_update_contract(client, monkeypatch):
    monkeypatch.setattr(auth_deps, "_build_master_admin_context", lambda *args, **kwargs: _master_ctx())

    created_objs = []

    def _override_db_create():
        db = MagicMock()
        db.query.return_value = _QueryStub(first_obj=None)
        def _add(obj):
            obj.id = 12
            created_objs.append(obj)
        db.add.side_effect = _add
        return db

    app.dependency_overrides[get_db] = _override_db_create
    try:
        # Malformed operation -> 422
        r_bad_op = client.post(
            "/api/admin/ai/providers",
            json={
                "provider_key": "mistral",
                "display_name": "Mistral AI",
                "supported_models": ["mistral-large"],
                "supported_operations": ["invalid_op"],
            },
            headers=_master_headers(),
        )
        assert r_bad_op.status_code == 422

        # Frontend supported_models + description accepted and persisted as model_allow_list
        r_ok = client.post(
            "/api/admin/ai/providers",
            json={
                "provider_key": "mistral",
                "display_name": "Mistral AI",
                "description": "Fast EU models",
                "supported_models": ["mistral-large", "mistral-small"],
                "supported_operations": ["read", "generate"],
            },
            headers=_master_headers(),
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["model_allow_list"] == ["mistral-large", "mistral-small"]
        assert body["supported_models"] == ["mistral-large", "mistral-small"]
        assert body["supported_operations"] == ["read", "generate"]
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# F-11: Sales Invoice Permission Naming Alignment
# ---------------------------------------------------------------------------

def test_sales_invoice_create_permission_alignment(client, monkeypatch):
    invoices_page = Path(__file__).resolve().parents[2] / "frontend" / "src" / "pages" / "InvoicesPage.jsx"
    content = invoices_page.read_text(encoding="utf-8")
    assert "invoice.sales_create" not in content
    assert "invoice.sales.create" in content

    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda db, payload: _user_ctx(permissions=set()))
    db = MagicMock()
    app.dependency_overrides[get_db] = lambda: db
    try:
        r = client.post(
            "/api/sales-invoices",
            json={"branch_id": 1, "gst_registration_id": 1, "customer_id": 1, "place_of_supply": "33"},
            headers=_user_headers(),
        )
        assert r.status_code == 403
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# F-12: USD-to-INR Exchange Rate Configuration
# ---------------------------------------------------------------------------

def test_platform_exchange_rate_master_admin_only(client, monkeypatch):
    monkeypatch.setattr(auth_deps, "_build_master_admin_context", lambda *args, **kwargs: _master_ctx())
    monkeypatch.setattr(auth_deps, "_build_auth_context", lambda db, payload: _user_ctx())

    setting_store = {"obj": None}

    def _override_db():
        db = MagicMock()
        def _query(model):
            return _QueryStub(first_obj=setting_store["obj"])
        def _add(obj):
            if getattr(obj, "key", None) == "usd_to_inr_exchange_rate":
                setting_store["obj"] = obj
        db.query.side_effect = _query
        db.add.side_effect = _add
        return db

    app.dependency_overrides[get_db] = _override_db
    try:
        # Company user forbidden -> 403
        r_user = client.put("/api/admin/ai/exchange-rate", json={"rate": 87.5}, headers=_user_headers())
        assert r_user.status_code == 403

        # Invalid rate -> 422
        r_bad = client.put("/api/admin/ai/exchange-rate", json={"rate": -5}, headers=_master_headers())
        assert r_bad.status_code == 422

        # Master Admin update & retrieve
        r_put = client.put("/api/admin/ai/exchange-rate", json={"rate": 87.25}, headers=_master_headers())
        assert r_put.status_code == 200
        assert r_put.json()["usd_to_inr_rate"] == 87.25

        r_get = client.get("/api/admin/ai/exchange-rate", headers=_master_headers())
        assert r_get.status_code == 200
        assert r_get.json()["usd_to_inr_rate"] == 87.25
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# F-13: Platform Document Retention Default Propagation
# ---------------------------------------------------------------------------

def test_retention_platform_default_propagation():
    state = {
        "platform_default": 540,
        "company_no_override": SimpleNamespace(
            id=10, document_retention_days=365, document_retention_updated_at=None, document_retention_updated_by=None
        ),
        "company_with_override": SimpleNamespace(
            id=20,
            document_retention_days=180,
            document_retention_updated_at=datetime.now(timezone.utc),
            document_retention_updated_by=5,
        ),
    }

    def _make_db(comp_key: str):
        comp = state[comp_key]
        db = MagicMock()
        def _query(*entities):
            first_ent = entities[0]
            ent_name = getattr(first_ent, "__name__", "")
            class_name = getattr(getattr(first_ent, "class_", None), "__name__", "")
            if ent_name == "PlatformSetting":
                return _QueryStub(first_obj=SimpleNamespace(value={"document_retention_days": state["platform_default"]}))
            if ent_name == "Company" or class_name == "Company":
                if len(entities) == 2:
                    return _QueryStub(first_obj=(comp.document_retention_days, comp.document_retention_updated_at))
                return _QueryStub(first_obj=comp)
            return _QueryStub(first_obj=None)
        db.query.side_effect = _query
        return db

    # 1 & 2: New/existing company with no override uses platform default (540)
    assert RetentionService.get_company_retention_days(_make_db("company_no_override"), 10) == 540
    pol_no_ov = RetentionService.get_company_retention_policy(_make_db("company_no_override"), 10)
    assert pol_no_ov["document_retention_days"] == 540
    assert pol_no_ov["is_customized"] is False

    # 3: Company with explicit override uses its own period (180)
    assert RetentionService.get_company_retention_days(_make_db("company_with_override"), 20) == 180
    pol_ov = RetentionService.get_company_retention_policy(_make_db("company_with_override"), 20)
    assert pol_ov["document_retention_days"] == 180
    assert pol_ov["is_customized"] is True

    # 4 & 5: Platform default changes to 730 -> override stays 180, non-override becomes 730
    state["platform_default"] = 730
    assert RetentionService.get_company_retention_days(_make_db("company_with_override"), 20) == 180
    assert RetentionService.get_company_retention_days(_make_db("company_no_override"), 10) == 730
