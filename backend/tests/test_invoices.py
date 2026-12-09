"""
Tests for /api/invoices endpoints: listing, RBAC, and search.
"""

import pytest
from app.models import Invoice


def test_invoices_requires_auth(client):
    resp = client.get("/api/invoices")
    assert resp.status_code == 401


def test_invoices_listing_tenant_isolation(client, auth_headers):
    samrethi_headers = auth_headers("samrethi@example.com")
    resp = client.get("/api/invoices", headers=samrethi_headers)
    assert resp.status_code == 200
    invoices = resp.json()
    assert isinstance(invoices, list)
    for inv in invoices:
        assert inv["tenant_name"] in ("Chennai", "Unknown")


def test_invoices_search(client, auth_headers):
    jayasri_headers = auth_headers("jayasri@example.com")
    resp = client.get("/api/invoices?search=INV", headers=jayasri_headers)
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)


def test_invoices_kind_and_status_filtering(client, auth_headers):
    jayasri_headers = auth_headers("jayasri@example.com")
    
    # Filter by kind=copy
    resp_copy = client.get("/api/invoices?kind=copy", headers=jayasri_headers)
    assert resp_copy.status_code == 200
    for inv in resp_copy.json():
        assert inv["kind"] == "copy"

    # Filter by kind=generated
    resp_gen = client.get("/api/invoices?kind=generated", headers=jayasri_headers)
    assert resp_gen.status_code == 200
    for inv in resp_gen.json():
        assert inv["kind"] == "generated"

    # Filter by status
    resp_stat = client.get("/api/invoices?status=available", headers=jayasri_headers)
    assert resp_stat.status_code == 200
    for inv in resp_stat.json():
        assert inv["status"] == "available"


def test_invoices_stats_endpoint(client, auth_headers):
    jayasri_headers = auth_headers("jayasri@example.com")
    resp = client.get("/api/invoices/stats", headers=jayasri_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert "total_count" in data
    assert "copies_count" in data
    assert "sales_count" in data
    assert "total_billed_value" in data
    assert isinstance(data["total_count"], int)


def test_invoice_folder_summary_filtering_and_move(client, auth_headers, db):
    from app.models import GstRegistration, Customer, User, Folder

    headers = auth_headers("jayasri@example.com")
    jayasri = db.query(User).filter(User.email == "jayasri@example.com").first()
    assert jayasri is not None

    # Clean up any stale test folder from interrupted runs
    stale = db.query(Folder).filter(
        Folder.company_id == jayasri.company_id,
        Folder.name == "Inv Folder Test 2026",
        Folder.deleted_at.is_(None),
    ).all()
    for s in stale:
        db.delete(s)
    if stale:
        db.commit()

    # Pick company's active GST registration & customer
    gst = db.query(GstRegistration).filter(GstRegistration.company_id == jayasri.company_id, GstRegistration.is_active == True).first()
    cust = db.query(Customer).filter(Customer.company_id == jayasri.company_id, Customer.is_active == True).first()
    if not gst or not cust:
        pytest.skip("Company GST registration or customer not seeded in test DB")

    # Create a company-wide folder
    fld_resp = client.post("/api/folders", json={"name": "Inv Folder Test 2026"}, headers=headers)
    assert fld_resp.status_code == 201
    folder = fld_resp.json()
    fid = folder["id"]

    # Create a draft Sales Invoice inside that folder
    draft_payload = {
        "branch_id": jayasri.branch_id,
        "folder_id": fid,
        "gst_registration_id": gst.id,
        "customer_id": cust.id,
        "place_of_supply": "33",
        "items": [
            {"item_order": 1, "description": "Consulting Service", "quantity": 1, "unit": "nos", "unit_price": 1000, "gst_rate": 18, "gst_classification": "TAXABLE"}
        ],
    }
    created_resp = client.post("/api/sales-invoices", json=draft_payload, headers=headers)
    assert created_resp.status_code in (200, 201), created_resp.text
    created = created_resp.json()
    assert created["folder_id"] == fid
    assert created["folder_name"] == "Inv Folder Test 2026"
    inv_id = created["id"]

    try:
        # Folder summary counts it under fid
        sum_resp = client.get("/api/invoices/folder-summary", headers=headers)
        assert sum_resp.status_code == 200
        counts = sum_resp.json()["counts_by_folder"]
        assert counts.get(str(fid), counts.get(fid, 0)) >= 1

        # Filter by folder_id returns the created draft
        list_resp = client.get(f"/api/invoices?folder_id={fid}", headers=headers)
        assert list_resp.status_code == 200
        assert any(i["id"] == inv_id and i["folder_id"] == fid for i in list_resp.json())

        # Deleting non-empty folder containing an invoice is blocked with 409
        del_blocked = client.delete(f"/api/folders/{fid}", headers=headers)
        assert del_blocked.status_code == 409

        # Move invoice to Unfiled (target_folder_id=None)
        move_resp = client.post("/api/invoices/move", json={"invoice_ids": [inv_id], "target_folder_id": None}, headers=headers)
        assert move_resp.status_code == 200
        assert move_resp.json()[0]["folder_id"] is None

        # Verify unfiled=true filter returns it
        uf_resp = client.get("/api/invoices?unfiled=true", headers=headers)
        assert uf_resp.status_code == 200
        assert any(i["id"] == inv_id and i["folder_id"] is None for i in uf_resp.json())
    finally:
        client.delete(f"/api/sales-invoices/{inv_id}", headers=headers)
        client.delete(f"/api/folders/{fid}", headers=headers)
