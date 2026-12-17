"""
Platform-Level Storage Management (Local Storage & AWS S3) Test Suite.

Uses an in-memory httpx.MockTransport simulating an S3 bucket so zero real AWS
credentials or external network calls are required.
"""

from __future__ import annotations

import io
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, Tuple
from unittest.mock import patch

import httpx
import pytest
from PIL import Image
from sqlalchemy.orm import Session
from starlette.testclient import TestClient

from app.auth import create_access_token, get_password_hash
from app.config import settings
from app.models import (
    AccountStatus,
    AuditLog,
    Branch,
    Company,
    CompanyDocumentType,
    CompanyStatus,
    Document,
    MasterAdmin,
    OcrStatus,
    PlatformSetting,
    StorageObject,
    StorageObjectReference,
    User,
    UserRole,
    UserRoleAssignment,
)
from app.services.platform_storage_service import PlatformStorageService, STORAGE_CONFIG_KEY
from app.services.retention_service import RetentionService
from app.services.storage_manager import StorageManager
from app.storage.local import StorageSecurityError
from app.storage.s3 import S3StorageAdapter, S3StorageError, normalize_s3_key


class InMemoryS3Server:
    """Thread-safe in-memory S3 HTTP mock compatible with S3StorageAdapter."""

    def __init__(self, bucket_name: str = "dms-test-bucket"):
        self.bucket_name = bucket_name
        self.objects: Dict[str, Tuple[bytes, Dict[str, str]]] = {}
        self.fail_next_put = False
        self.fail_next_delete = False
        self.deny_all = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.deny_all:
            return httpx.Response(403, text="AccessDenied")

        path = request.url.path.lstrip("/")
        method = request.method.upper()

        # Bucket-level HEAD
        if path == "" or path == self.bucket_name:
            if method == "HEAD":
                return httpx.Response(200)
            return httpx.Response(405)

        key = path
        if method == "PUT":
            if self.fail_next_put:
                self.fail_next_put = False
                return httpx.Response(503, text="ServiceUnavailable")
            copy_src = request.headers.get("x-amz-copy-source")
            if copy_src:
                src_clean = copy_src.lstrip("/")
                if src_clean.startswith(f"{self.bucket_name}/"):
                    src_clean = src_clean[len(self.bucket_name) + 1 :]
                if src_clean not in self.objects:
                    return httpx.Response(404)
                src_bytes, src_hdrs = self.objects[src_clean]
                self.objects[key] = (src_bytes, dict(src_hdrs))
                return httpx.Response(200)
            self.objects[key] = (
                request.content or b"",
                {"content-type": request.headers.get("content-type", "application/octet-stream")},
            )
            return httpx.Response(200, headers={"ETag": '"mock-etag"'})

        if method == "HEAD":
            if key not in self.objects:
                return httpx.Response(404)
            data, hdrs = self.objects[key]
            return httpx.Response(
                200,
                headers={
                    "content-length": str(len(data)),
                    "content-type": hdrs.get("content-type", "application/octet-stream"),
                    "last-modified": "Wed, 16 Dec 2026 10:00:00 GMT",
                    "etag": '"mock-etag"',
                },
            )

        if method == "GET":
            if key not in self.objects:
                return httpx.Response(404)
            data, hdrs = self.objects[key]
            return httpx.Response(200, content=data, headers={"content-type": hdrs.get("content-type", "application/octet-stream")})

        if method == "DELETE":
            if self.fail_next_delete:
                self.fail_next_delete = False
                return httpx.Response(500, text="InternalError")
            if key in self.objects:
                del self.objects[key]
            return httpx.Response(204)

        return httpx.Response(405)


def _make_png_bytes(color=(200, 40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def s3_test_env(db: Session, client: TestClient, monkeypatch):
    monkeypatch.setenv("STORAGE_ENCRYPTION_KEY", "a" * 64)
    monkeypatch.delenv("STORAGE_ENCRYPTION_PREVIOUS_KEYS", raising=False)
    uid = uuid.uuid4().hex[:6]
    pwd = get_password_hash("TestPass@123")

    # Preserve existing platform storage_config row if any
    prev_row = db.query(PlatformSetting).filter(PlatformSetting.key == STORAGE_CONFIG_KEY).first()
    prev_value = dict(prev_row.value) if prev_row and isinstance(prev_row.value, dict) else None
    if prev_row:
        db.delete(prev_row)
        db.commit()

    ma = MasterAdmin(
        email=f"ma_s3_{uid}@platform.test",
        password_hash=pwd,
        name="Master Storage Admin",
        status=AccountStatus.ACTIVE,
        token_version=1,
    )
    comp = Company(
        name=f"S3 Test Corp {uid}",
        code=f"S3C_{uid}",
        status=CompanyStatus.ACTIVE,
        max_branches=2,
        max_users=5,
        storage_limit_bytes=10 * 1024 * 1024,
        monthly_ai_budget_cents=5000,
    )
    db.add_all([ma, comp])
    db.flush()

    br = Branch(company_id=comp.id, name=f"HQ {uid}", code=f"HQ_{uid}", status="active")
    db.add(br)
    db.flush()

    cdt = CompanyDocumentType(
        company_id=comp.id,
        code="GENERAL",
        name="General Document",
        normalized_name="general document",
        is_system_fallback=True,
        is_active=True,
    )
    db.add(cdt)

    users = {}
    for role_enum, label in [
        (UserRole.GLOBAL_ADMIN, "ga"),
        (UserRole.ADMIN, "ba"),
        (UserRole.STAFF, "staff"),
        (UserRole.UPLOADER, "uploader"),
    ]:
        u = User(
            company_id=comp.id,
            branch_id=br.id,
            name=f"User {label}",
            email=f"{label}_s3_{uid}@test.local",
            password_hash=pwd,
            role=role_enum,
            status=AccountStatus.ACTIVE,
            token_version=1,
        )
        db.add(u)
        db.flush()
        db.add(
            UserRoleAssignment(
                company_id=comp.id,
                user_id=u.id,
                role=role_enum.value,
                scope_type="company" if role_enum == UserRole.GLOBAL_ADMIN else "branch",
                scope_id=comp.id if role_enum == UserRole.GLOBAL_ADMIN else br.id,
                status="active",
            )
        )
        users[label] = u
    db.commit()

    ma_token = create_access_token(
        data={"sub": ma.email, "master_admin_id": ma.id, "identity_type": "master_admin", "role": "MASTER_ADMIN", "token_version": 1},
        audience=settings.JWT_AUDIENCE_PLATFORM,
    )
    tokens = {"ma": {"Authorization": f"Bearer {ma_token}"}}
    for label, u in users.items():
        aud = settings.JWT_AUDIENCE_COMPANY if u.role == UserRole.GLOBAL_ADMIN else settings.JWT_AUDIENCE_APP
        tok = create_access_token(
            data={"sub": u.email, "uid": u.id, "user_id": u.id, "company_id": comp.id, "branch_id": br.id, "role": u.role.value, "identity_type": "user", "token_version": 1},
            audience=aud,
        )
        tokens[label] = {"Authorization": f"Bearer {tok}"}

    yield {
        "ma": ma,
        "company": comp,
        "branch": br,
        "users": users,
        "headers": tokens,
    }

    # Cleanup test rows & restore prior storage_config
    try:
        db.query(Document).filter(Document.company_id == comp.id).delete(synchronize_session=False)
        db.query(StorageObjectReference).filter(StorageObjectReference.company_id == comp.id).delete(synchronize_session=False)
        db.query(StorageObject).filter(StorageObject.company_id == comp.id).delete(synchronize_session=False)
        db.query(Company).filter(Company.id == comp.id).delete(synchronize_session=False)
        db.query(MasterAdmin).filter(MasterAdmin.id == ma.id).delete(synchronize_session=False)
        cur_row = db.query(PlatformSetting).filter(PlatformSetting.key == STORAGE_CONFIG_KEY).first()
        if prev_value is not None:
            if cur_row:
                cur_row.value = prev_value
            else:
                db.add(PlatformSetting(key=STORAGE_CONFIG_KEY, value=prev_value))
        elif cur_row:
            db.delete(cur_row)
        db.commit()
    except Exception:
        db.rollback()


def test_storage_config_defaults_and_master_admin_only_rbac(client: TestClient, s3_test_env):
    """Verify default backend is local and non-Master-Admin roles get 403 on all storage config endpoints."""
    ma_headers = s3_test_env["headers"]["ma"]

    r_def = client.get("/api/admin/storage/config", headers=ma_headers)
    assert r_def.status_code == 200
    assert r_def.json()["active_backend"] == "local"
    assert r_def.json()["connection_status"] == "not_configured"

    for role_key in ("ga", "ba", "staff", "uploader"):
        hdrs = s3_test_env["headers"][role_key]
        assert client.get("/api/admin/storage/config", headers=hdrs).status_code == 403
        assert client.put("/api/admin/storage/config", headers=hdrs, json={"bucket_name": "evil", "region": "us-east-1"}).status_code == 403
        assert client.post("/api/admin/storage/test-connection", headers=hdrs).status_code == 403
        assert client.post("/api/admin/storage/switch-backend", headers=hdrs, json={"target_backend": "s3", "confirmed": True}).status_code == 403
        assert client.delete("/api/admin/storage/s3-config", headers=hdrs).status_code == 403


def test_s3_key_traversal_blocked():
    """Unsafe S3 keys and path traversal attempts must raise StorageSecurityError."""
    with pytest.raises(StorageSecurityError):
        normalize_s3_key("../secrets/key.pdf")
    with pytest.raises(StorageSecurityError):
        normalize_s3_key("/etc/passwd")
    assert normalize_s3_key("24/10/documents/abc/original", prefix="prod") == "prod/companies/24/10/documents/abc/original"


def test_s3_config_encryption_test_connection_and_mixed_storage_lifecycle(client: TestClient, db: Session, s3_test_env):
    """
    End-to-end verification of:
    - Encrypted credential storage (secrets never exposed in API or audit logs)
    - Connection test failure blocking switch, then success enabling switch
    - Mixed storage: local upload stays local, S3 upload goes to S3, both readable after switching
    - S3 failure does NOT fall back to local storage
    - Retention/deletion removes S3 object & respects shared references
    - S3 config removal blocked while S3 objects remain, allowed once purged
    """
    ma_headers = s3_test_env["headers"]["ma"]
    ga_headers = s3_test_env["headers"]["ga"]
    comp = s3_test_env["company"]

    mock_s3 = InMemoryS3Server(bucket_name="dms-test-bucket")
    mock_transport = httpx.MockTransport(mock_s3.handler)

    orig_build = PlatformStorageService.build_s3_adapter_from_config

    def _patched_build(cfg):
        adp = orig_build(cfg)
        adp._transport = mock_transport
        return adp

    # 1. Upload document #1 while LOCAL is active
    png1 = _make_png_bytes()
    up_local = client.post(
        "/api/documents",
        headers=ga_headers,
        files={"file": ("local_doc.png", io.BytesIO(png1), "image/png")},
    )
    assert up_local.status_code in (200, 201), up_local.text
    local_doc_id = up_local.json()["id"]

    # 2. Configure S3 via Master Admin (with secret access key)
    secret_ak = "AKIATESTACCESSKEY1234"
    secret_sk = "SuperSecretS3KeyValueShouldNeverLeak!"
    r_cfg = client.put(
        "/api/admin/storage/config",
        headers=ma_headers,
        json={
            "bucket_name": "s3://dms-test-bucket/tenant-files",
            "region": "ap-south-1",
            "auth_method": "access_keys",
            "access_key_id": secret_ak,
            "secret_access_key": secret_sk,
            "encryption_mode": "SSE-S3",
        },
    )
    assert r_cfg.status_code == 200, r_cfg.text
    cfg_body = r_cfg.json()
    assert cfg_body["bucket_name"] == "dms-test-bucket"
    assert cfg_body["key_prefix"] == "tenant-files"
    assert cfg_body["has_credentials"] is True
    assert secret_sk not in r_cfg.text
    assert secret_ak not in r_cfg.text

    # Audit logs must never contain raw secret
    for log_row in db.query(AuditLog).order_by(AuditLog.id.desc()).limit(5).all():
        assert secret_sk not in str(log_row.event_metadata or "")

    with patch.object(PlatformStorageService, "build_s3_adapter_from_config", side_effect=_patched_build):
        # 3. Failed connection test keeps backend local and blocks switch
        mock_s3.deny_all = True
        r_fail = client.post("/api/admin/storage/test-connection", headers=ma_headers)
        assert r_fail.status_code == 200
        assert r_fail.json()["success"] is False
        assert r_fail.json()["connection_status"] == "connection_failed"

        r_sw_fail = client.post(
            "/api/admin/storage/switch-backend",
            headers=ma_headers,
            json={"target_backend": "s3", "confirmed": True, "password": "TestPass@123"},
        )
        assert r_sw_fail.status_code == 400
        assert client.get("/api/admin/storage/config", headers=ma_headers).json()["active_backend"] == "local"

        # 4. Passing connection test allows switching local -> s3
        mock_s3.deny_all = False
        r_ok = client.post("/api/admin/storage/test-connection", headers=ma_headers)
        assert r_ok.status_code == 200
        assert r_ok.json()["success"] is True
        assert r_ok.json()["connection_status"] == "connected"
        # Probe file must have been cleaned up
        assert all("_dms_health_probe" not in k for k in mock_s3.objects)

        r_sw_ok = client.post(
            "/api/admin/storage/switch-backend",
            headers=ma_headers,
            json={"target_backend": "s3", "confirmed": True, "reason": "Enable S3", "password": "TestPass@123"},
        )
        assert r_sw_ok.status_code == 200
        assert r_sw_ok.json()["active_backend"] == "s3"

        # 5. Existing local document remains downloadable while S3 is active
        dl_local = client.get(f"/api/documents/{local_doc_id}/file?download=true", headers=ga_headers)
        assert dl_local.status_code == 200
        assert dl_local.content == png1

        # 6. New upload goes to S3 under company-prefixed key
        png2 = _make_png_bytes((40, 120, 200))
        up_s3 = client.post(
            "/api/documents",
            headers=ga_headers,
            files={"file": ("cloud_doc.png", io.BytesIO(png2), "image/png")},
        )
        assert up_s3.status_code in (200, 201), up_s3.text
        s3_doc_id = up_s3.json()["id"]

        s3_obj = (
            db.query(StorageObject)
            .join(StorageObjectReference, StorageObjectReference.storage_object_id == StorageObject.id)
            .filter(
                StorageObjectReference.entity_type == "document",
                StorageObjectReference.entity_id == str(s3_doc_id),
            )
            .one()
        )
        branch = s3_test_env["branch"]
        assert s3_obj.storage_backend == "s3"
        assert s3_obj.canonical_path.startswith(f"s3://dms-test-bucket/tenant-files/companies/{comp.id}/{branch.id}/documents/")
        assert any(k.startswith(f"tenant-files/companies/{comp.id}/{branch.id}/documents/") for k in mock_s3.objects)

        # 7. S3 failure during upload must NOT silently fall back to local storage
        mock_s3.fail_next_put = True
        up_s3_fail = client.post(
            "/api/documents",
            headers=ga_headers,
            files={"file": ("fail_doc.png", io.BytesIO(_make_png_bytes((40, 200, 80))), "image/png")},
        )
        assert up_s3_fail.status_code >= 500
        assert db.query(Document).filter(Document.company_id == comp.id, Document.original_filename == "fail_doc.png").first() is None

        # 8. Switch S3 -> Local: S3 document remains downloadable from S3
        r_sw_back = client.post(
            "/api/admin/storage/switch-backend",
            headers=ma_headers,
            json={"target_backend": "local", "confirmed": True, "password": "TestPass@123"},
        )
        assert r_sw_back.status_code == 200
        assert r_sw_back.json()["active_backend"] == "local"

        dl_s3_after_switch = client.get(f"/api/documents/{s3_doc_id}/file?download=true", headers=ga_headers)
        assert dl_s3_after_switch.status_code == 200
        assert dl_s3_after_switch.content == png2

        # 9. Removing S3 config is blocked while S3 objects depend on it
        r_rm_blocked = client.delete("/api/admin/storage/s3-config", headers=ma_headers)
        assert r_rm_blocked.status_code == 409

        # 10. Retention purge deletes S3 physical object (and respects retry on failure)
        s3_doc = db.query(Document).filter(Document.id == s3_doc_id).one()
        s3_doc.uploaded_at = datetime.now(timezone.utc) - timedelta(days=400)
        db.commit()

        mock_s3.fail_next_delete = True
        sweep_retry = RetentionService.run_retention_sweep(db, company_id=comp.id)
        assert sweep_retry["failed_count"] >= 1
        assert sweep_retry["retryable_failed_count"] >= 1
        assert s3_obj.id in [o.id for o in db.query(StorageObject).filter(StorageObject.status == "delete_failed").all()]

        # Retry succeeds
        StorageManager.retry_failed_deletions(db)
        db.expire_all()
        assert db.query(StorageObject).filter(StorageObject.id == s3_obj.id).one().status == "purged"
        assert not any(k.startswith(f"tenant-files/companies/{comp.id}/documents/") for k in mock_s3.objects)

        # Clean up local_doc too and verify S3 config removal now succeeds
        r_del_local = client.delete(f"/api/documents/{local_doc_id}", headers=ga_headers)
        assert r_del_local.status_code == 200
        r_rm_ok = client.delete("/api/admin/storage/s3-config", headers=ma_headers)
        assert r_rm_ok.status_code == 200
        assert r_rm_ok.json()["bucket_name"] == ""


def test_s3_shared_reference_deduplication_and_purge(client, db, s3_test_env):
    """Uploading identical content twice under S3 deduplicates to one S3 object;
    deleting one document preserves the S3 object until the final reference is removed.
    """
    ma_headers = s3_test_env["headers"]["ma"]
    ga_headers = s3_test_env["headers"]["ga"]
    comp = s3_test_env["company"]

    mock_s3 = InMemoryS3Server(bucket_name="dms-test-bucket")
    mock_transport = httpx.MockTransport(mock_s3.handler)

    orig_build = PlatformStorageService.build_s3_adapter_from_config

    def _patched_build(cfg):
        adp = orig_build(cfg)
        adp._transport = mock_transport
        return adp

    r_cfg = client.put(
        "/api/admin/storage/config",
        headers=ma_headers,
        json={
            "bucket_name": "s3://dms-test-bucket/tenant-files",
            "region": "ap-south-1",
            "auth_method": "access_keys",
            "access_key_id": "AKIADEDUPTEST1234",
            "secret_access_key": "SuperSecretDedupTestKey!",
            "encryption_mode": "SSE-S3",
        },
    )
    assert r_cfg.status_code == 200, r_cfg.text

    with patch.object(PlatformStorageService, "build_s3_adapter_from_config", side_effect=_patched_build):
        r_test = client.post("/api/admin/storage/test-connection", headers=ma_headers)
        assert r_test.status_code == 200
        assert r_test.json()["success"] is True

        r_sw = client.post(
            "/api/admin/storage/switch-backend",
            headers=ma_headers,
            json={"target_backend": "s3", "confirmed": True, "reason": "Enable S3 for dedup test", "password": "TestPass@123"},
        )
        assert r_sw.status_code == 200

        branch = s3_test_env["branch"]
        shared_png = _make_png_bytes()
        up1 = client.post(
            "/api/documents",
            headers=ga_headers,
            files={"file": ("dedup_one.png", io.BytesIO(shared_png), "image/png")},
        )
        assert up1.status_code in (200, 201), up1.text
        doc1_id = up1.json()["id"]

        db.expire_all()
        s3_obj = (
            db.query(StorageObject)
            .join(StorageObjectReference, StorageObjectReference.storage_object_id == StorageObject.id)
            .filter(
                StorageObjectReference.entity_type == "document",
                StorageObjectReference.entity_id == str(doc1_id),
            )
            .one()
        )
        s3_obj_id = s3_obj.id

        # Attach a second shared reference in the same company to the same StorageObject
        StorageManager.attach_reference(
            db,
            storage_object_id=s3_obj_id,
            ownership_scope="company",
            company_id=comp.id,
            owner_key=f"company:{comp.id}",
            entity_type="document_export",
            entity_id="export-shared-1",
        )
        db.commit()
        db.expire_all()

        s3_obj = db.query(StorageObject).filter(StorageObject.id == s3_obj_id).one()
        assert s3_obj.storage_backend == "s3"
        active_refs = (
            db.query(StorageObjectReference)
            .filter(
                StorageObjectReference.storage_object_id == s3_obj_id,
                StorageObjectReference.lifecycle_state != "purged",
            )
            .count()
        )
        assert active_refs == 2

        s3_doc_keys = [
            k for k in mock_s3.objects
            if k.startswith(f"tenant-files/companies/{comp.id}/{branch.id}/documents/")
        ]
        assert len(s3_doc_keys) == 1

        # Move doc1 to Trash -> S3 object remains active
        del1 = client.delete(f"/api/documents/{doc1_id}", headers=ga_headers)
        assert del1.status_code == 200, del1.text

        # Detach doc1 reference -> S3 object MUST remain because export-shared-1 still references it
        to_purge_1 = StorageManager.detach_and_mark_entity_for_purge(
            db,
            ownership_scope="company",
            company_id=comp.id,
            entity_type="document",
            entity_id=str(doc1_id),
        )
        db.commit()
        db.expire_all()

        assert to_purge_1 == []
        s3_obj = db.query(StorageObject).filter(StorageObject.id == s3_obj_id).one()
        assert s3_obj.status == "active"
        remaining_refs = (
            db.query(StorageObjectReference)
            .filter(
                StorageObjectReference.storage_object_id == s3_obj_id,
                StorageObjectReference.lifecycle_state != "purged",
            )
            .count()
        )
        assert remaining_refs == 1
        assert s3_doc_keys[0] in mock_s3.objects

        # Detach final reference -> S3 object MUST now be marked pending_delete and purged from S3
        to_purge_2 = StorageManager.detach_and_mark_entity_for_purge(
            db,
            ownership_scope="company",
            company_id=comp.id,
            entity_type="document_export",
            entity_id="export-shared-1",
        )
        db.commit()
        assert to_purge_2 == [s3_obj_id]
        StorageManager.execute_storage_object_purge(db, s3_obj_id)
        db.expire_all()

        s3_obj = db.query(StorageObject).filter(StorageObject.id == s3_obj_id).one()
        assert s3_obj.status == "purged"
        final_refs = (
            db.query(StorageObjectReference)
            .filter(
                StorageObjectReference.storage_object_id == s3_obj_id,
                StorageObjectReference.lifecycle_state != "purged",
            )
            .count()
        )
        assert final_refs == 0
        assert not any(
            k.startswith(f"tenant-files/companies/{comp.id}/{branch.id}/documents/")
            for k in mock_s3.objects
        )


def test_dedicated_storage_encryption_key_isolation_and_rotation(client, db, s3_test_env, monkeypatch):
    """Verify S3 credential encryption uses dedicated STORAGE_ENCRYPTION_KEY (independent of JWT SECRET_KEY),
    fails safely when missing/wrong without overwriting ciphertext, and supports key rotation.
    """
    ma_headers = s3_test_env["headers"]["ma"]

    # 1. Missing STORAGE_ENCRYPTION_KEY -> clear 400 failure when saving access keys
    monkeypatch.delenv("STORAGE_ENCRYPTION_KEY", raising=False)
    monkeypatch.setattr("app.config.settings.STORAGE_ENCRYPTION_KEY", None)
    r_missing = client.put(
        "/api/admin/storage/config",
        headers=ma_headers,
        json={
            "bucket_name": "dms-test-bucket",
            "region": "ap-south-1",
            "auth_method": "access_keys",
            "access_key_id": "AKIAKEYTEST1111",
            "secret_access_key": "SecretKeyValueForRotationTest!",
            "encryption_mode": "SSE-S3",
        },
    )
    assert r_missing.status_code == 400
    assert "STORAGE_ENCRYPTION_KEY" in r_missing.json()["detail"]

    # 2. Configure dedicated key K1 and save credentials
    key_1 = "1" * 64
    key_2 = "2" * 64
    monkeypatch.setenv("STORAGE_ENCRYPTION_KEY", key_1)
    r_save = client.put(
        "/api/admin/storage/config",
        headers=ma_headers,
        json={
            "bucket_name": "dms-test-bucket",
            "region": "ap-south-1",
            "auth_method": "access_keys",
            "access_key_id": "AKIAKEYTEST1111",
            "secret_access_key": "SecretKeyValueForRotationTest!",
            "encryption_mode": "SSE-S3",
        },
    )
    assert r_save.status_code == 200, r_save.text
    raw_before = PlatformStorageService.get_raw_config(db)
    orig_enc_sk = raw_before["encrypted_secret_access_key"]
    assert orig_enc_sk and orig_enc_sk.startswith("v1:")

    # 3. Changing JWT SECRET_KEY must NOT break S3 credential decryption
    with monkeypatch.context() as m:
        m.setattr("app.config.settings.SECRET_KEY", "completely-different-jwt-secret-key-value-12345")
        ak, sk = PlatformStorageService._decrypt_credentials(PlatformStorageService.get_raw_config(db))
        assert ak == "AKIAKEYTEST1111"
        assert sk == "SecretKeyValueForRotationTest!"

    # 4. Wrong STORAGE_ENCRYPTION_KEY -> safe degraded status, ciphertext preserved
    monkeypatch.setenv("STORAGE_ENCRYPTION_KEY", key_2)
    r_wrong = client.get("/api/admin/storage/config", headers=ma_headers)
    assert r_wrong.status_code == 200
    assert r_wrong.json()["connection_status"] == "encryption_key_error"
    assert r_wrong.json()["storage_health"] == "degraded"
    assert r_wrong.json()["masked_access_key"] == "**** (locked)"
    assert PlatformStorageService.get_raw_config(db)["encrypted_secret_access_key"] == orig_enc_sk

    # 5. Rotate from key_1 -> key_2 using STORAGE_ENCRYPTION_PREVIOUS_KEYS
    monkeypatch.setenv("STORAGE_ENCRYPTION_PREVIOUS_KEYS", key_1)
    rotated = PlatformStorageService.rotate_credential_encryption(db, admin_id=s3_test_env["ma"].id)
    assert rotated is True
    db.commit()

    # Now remove key_1 from previous keys -> key_2 alone decrypts!
    monkeypatch.delenv("STORAGE_ENCRYPTION_PREVIOUS_KEYS", raising=False)
    ak2, sk2 = PlatformStorageService._decrypt_credentials(PlatformStorageService.get_raw_config(db))
    assert ak2 == "AKIAKEYTEST1111"
    assert sk2 == "SecretKeyValueForRotationTest!"
    assert PlatformStorageService.get_raw_config(db)["encrypted_secret_access_key"] != orig_enc_sk


def test_sigv4_signing_presigned_url_and_clock_skew_error():
    """Verify SigV4 Authorization header format, %2F query encoding in presigned URLs,
    and safe XML <Code> extraction on clock skew / auth errors.
    """
    captured: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.path == "/" and request.method == "HEAD":
            return httpx.Response(
                403,
                text="<Error><Code>RequestTimeTooSkewed</Code><Message>Clock skew</Message></Error>",
            )
        return httpx.Response(200)

    adp = S3StorageAdapter(
        bucket_name="dms-sigv4-bucket",
        region="ap-south-1",
        auth_method="access_keys",
        access_key_id="AKIASIGV4TEST999",
        secret_access_key="SecretSigV4TestKey999!",
        transport=httpx.MockTransport(_handler),
    )

    with pytest.raises(S3StorageError) as exc_info:
        adp.test_connection()
    assert "RequestTimeTooSkewed" in str(exc_info.value)
    assert "SecretSigV4TestKey999!" not in str(exc_info.value)

    assert len(captured) == 1
    auth_hdr = captured[0].headers.get("authorization", "")
    assert auth_hdr.startswith("AWS4-HMAC-SHA256 Credential=AKIASIGV4TEST999/")
    assert "/ap-south-1/s3/aws4_request" in auth_hdr
    assert "SignedHeaders=" in auth_hdr
    assert "x-amz-content-sha256" in captured[0].headers
    assert "x-amz-date" in captured[0].headers

    presigned = adp.generate_presigned_url("10/2/documents/test file.pdf", expires_seconds=300)
    assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in presigned
    assert "X-Amz-Credential=AKIASIGV4TEST999%2F" in presigned
    assert "%2Fap-south-1%2Fs3%2Faws4_request" in presigned
    assert "X-Amz-Signature=" in presigned
    assert "SecretSigV4TestKey999!" not in presigned


def test_s3_thumbnail_generation_and_worker_ocr_adapter_resolution(client, db, s3_test_env):
    """Verify thumbnail endpoint and worker adapter resolution read S3-backed documents cleanly."""
    ma_headers = s3_test_env["headers"]["ma"]
    ga_headers = s3_test_env["headers"]["ga"]
    comp = s3_test_env["company"]

    mock_s3 = InMemoryS3Server(bucket_name="dms-test-bucket")
    mock_transport = httpx.MockTransport(mock_s3.handler)
    orig_build = PlatformStorageService.build_s3_adapter_from_config

    def _patched_build(cfg):
        adp = orig_build(cfg)
        adp._transport = mock_transport
        return adp

    client.put(
        "/api/admin/storage/config",
        headers=ma_headers,
        json={
            "bucket_name": "s3://dms-test-bucket/tenant-files",
            "region": "ap-south-1",
            "auth_method": "access_keys",
            "access_key_id": "AKIATHUMBTEST123",
            "secret_access_key": "SuperSecretThumbTestKey!",
            "encryption_mode": "SSE-S3",
        },
    )

    with patch.object(PlatformStorageService, "build_s3_adapter_from_config", side_effect=_patched_build):
        assert client.post("/api/admin/storage/test-connection", headers=ma_headers).json()["success"] is True
        assert client.post(
            "/api/admin/storage/switch-backend",
            headers=ma_headers,
            json={"target_backend": "s3", "confirmed": True, "password": "TestPass@123"},
        ).status_code == 200

        png_bytes = _make_png_bytes((10, 120, 220))
        up = client.post(
            "/api/documents",
            headers=ga_headers,
            files={"file": ("thumb_s3.png", io.BytesIO(png_bytes), "image/png")},
        )
        assert up.status_code in (200, 201), up.text
        doc_id = up.json()["id"]

        # Thumbnail generation reads S3 source and caches thumbnail in S3
        th = client.get(f"/api/documents/{doc_id}/thumbnail", headers=ga_headers)
        assert th.status_code == 200
        assert th.headers["content-type"].startswith("image/jpeg")
        assert len(th.content) > 0

        # Worker adapter resolution resolves S3 adapter directly
        doc = db.query(Document).filter(Document.id == doc_id).one()
        w_adp, w_key = StorageManager.resolve_document_adapter(db, doc)
        assert isinstance(w_adp, S3StorageAdapter)
        assert w_adp.read(w_key) == png_bytes


def test_s3_replica_blocks_config_removal(client, db, s3_test_env):
    """Even if no primary StorageObject has storage_backend='s3', an active S3 StorageObjectReplica
    must block DELETE /api/admin/storage/s3-config with 409 Conflict.
    """
    from app.models import StorageObjectReplica

    ma_headers = s3_test_env["headers"]["ma"]
    ga_headers = s3_test_env["headers"]["ga"]
    comp = s3_test_env["company"]

    client.put(
        "/api/admin/storage/config",
        headers=ma_headers,
        json={
            "bucket_name": "dms-test-bucket",
            "region": "ap-south-1",
            "auth_method": "iam_role",
            "encryption_mode": "SSE-S3",
        },
    )

    up = client.post(
        "/api/documents",
        headers=ga_headers,
        files={"file": ("rep_local.png", io.BytesIO(_make_png_bytes()), "image/png")},
    )
    assert up.status_code in (200, 201)
    doc_id = up.json()["id"]

    obj = (
        db.query(StorageObject)
        .join(StorageObjectReference, StorageObjectReference.storage_object_id == StorageObject.id)
        .filter(StorageObjectReference.entity_type == "document", StorageObjectReference.entity_id == str(doc_id))
        .one()
    )
    rep = StorageObjectReplica(
        storage_object_id=obj.id,
        storage_backend="s3",
        root_path="s3://dms-test-bucket",
        storage_key=f"replica/{obj.storage_key}",
        canonical_path=f"s3://dms-test-bucket/companies/{obj.storage_key}",
        size_bytes=obj.size_bytes,
        sha256=obj.sha256,
        status="active",
    )
    db.add(rep)
    db.commit()

    r_rm = client.delete("/api/admin/storage/s3-config", headers=ma_headers)
    assert r_rm.status_code == 409
    assert "replica" in r_rm.json()["detail"].lower()

    db.delete(rep)
    db.commit()


def test_inflight_upload_retains_resolved_backend_across_switch(client, db, s3_test_env):
    """An upload that resolves its write adapter while Local is active must complete
    on Local even if Master Admin switches active_backend to S3 mid-operation.
    """
    ma_headers = s3_test_env["headers"]["ma"]
    comp = s3_test_env["company"]
    mock_s3 = InMemoryS3Server(bucket_name="dms-test-bucket")
    mock_transport = httpx.MockTransport(mock_s3.handler)
    orig_build = PlatformStorageService.build_s3_adapter_from_config

    def _patched_build(cfg):
        adp = orig_build(cfg)
        adp._transport = mock_transport
        return adp

    client.put(
        "/api/admin/storage/config",
        headers=ma_headers,
        json={
            "bucket_name": "dms-test-bucket",
            "region": "ap-south-1",
            "auth_method": "access_keys",
            "access_key_id": "AKIACONCURTEST12",
            "secret_access_key": "SuperSecretConcurTestKey!",
            "encryption_mode": "SSE-S3",
        },
    )

    with patch.object(PlatformStorageService, "build_s3_adapter_from_config", side_effect=_patched_build):
        assert client.post("/api/admin/storage/test-connection", headers=ma_headers).json()["success"] is True

        # Step 1: In-flight upload captures Local write adapter before backend switch
        inflight_adp = StorageManager.get_active_write_adapter(db)
        assert StorageManager._adapter_backend_name(inflight_adp) == "local"

        # Step 2: Master Admin switches backend to S3 mid-flight
        assert client.post(
            "/api/admin/storage/switch-backend",
            headers=ma_headers,
            json={"target_backend": "s3", "confirmed": True, "password": "TestPass@123"},
        ).status_code == 200

        # Step 3: In-flight store completes using captured adapter -> recorded as local, not S3!
        obj, _ref = StorageManager.store_and_register_object(
            db,
            data=_make_png_bytes((99, 88, 77)),
            storage_key=f"{comp.id}/inflight/test_inflight.png",
            category="uploaded_document",
            ownership_scope="company",
            company_id=comp.id,
            entity_type="document",
            entity_id=f"inflight-{uuid.uuid4().hex[:6]}",
            original_filename="test_inflight.png",
            mime_type="image/png",
            counts_toward_quota=False,
            adapter=inflight_adp,
        )
        db.commit()
        assert obj.storage_backend == "local"
        assert len(mock_s3.objects) == 0


def test_switch_backend_requires_password_and_tfa_when_enabled(client, db, s3_test_env):
    """Switching between local and s3 requires Master Admin password, and also requires TOTP when TFA is enabled."""
    import pyotp
    from app.models import UserMfa
    from app.security.encryption import encrypt_mfa_secret

    ma = s3_test_env["ma"]
    ma_headers = s3_test_env["headers"]["ma"]
    mock_s3 = InMemoryS3Server(bucket_name="dms-test-bucket")
    mock_transport = httpx.MockTransport(mock_s3.handler)
    orig_build = PlatformStorageService.build_s3_adapter_from_config

    def _patched_build(cfg):
        adp = orig_build(cfg)
        adp._transport = mock_transport
        return adp

    client.put(
        "/api/admin/storage/config",
        headers=ma_headers,
        json={
            "bucket_name": "dms-test-bucket",
            "region": "ap-south-1",
            "auth_method": "access_keys",
            "access_key_id": "AKIATFATEST12345",
            "secret_access_key": "SuperSecretTfaTestKey123!",
            "encryption_mode": "SSE-S3",
        },
    )

    with patch.object(PlatformStorageService, "build_s3_adapter_from_config", side_effect=_patched_build):
        assert client.post("/api/admin/storage/test-connection", headers=ma_headers).json()["success"] is True

        # 1. Missing password -> 403
        r_no_pwd = client.post(
            "/api/admin/storage/switch-backend",
            headers=ma_headers,
            json={"target_backend": "s3", "confirmed": True},
        )
        assert r_no_pwd.status_code == 403

        # 2. Wrong password -> 403
        r_bad_pwd = client.post(
            "/api/admin/storage/switch-backend",
            headers=ma_headers,
            json={"target_backend": "s3", "confirmed": True, "password": "WrongPassword!"},
        )
        assert r_bad_pwd.status_code == 403

        # 3. Valid password (TFA disabled) -> 200
        assert client.get("/api/admin/storage/config", headers=ma_headers).json()["tfa_enabled"] is False
        r_ok_no_tfa = client.post(
            "/api/admin/storage/switch-backend",
            headers=ma_headers,
            json={"target_backend": "s3", "confirmed": True, "password": "TestPass@123"},
        )
        assert r_ok_no_tfa.status_code == 200
        assert r_ok_no_tfa.json()["active_backend"] == "s3"

        # 4. Enable TFA for Master Admin
        totp_secret = pyotp.random_base32()
        mfa_row = UserMfa(
            master_admin_id=ma.id,
            encrypted_secret=encrypt_mfa_secret(totp_secret),
            enabled_at=datetime.now(timezone.utc),
        )
        db.add(mfa_row)
        db.commit()

        try:
            assert client.get("/api/admin/storage/config", headers=ma_headers).json()["tfa_enabled"] is True

            # Password alone without TOTP -> 403
            r_no_totp = client.post(
                "/api/admin/storage/switch-backend",
                headers=ma_headers,
                json={"target_backend": "local", "confirmed": True, "password": "TestPass@123"},
            )
            assert r_no_totp.status_code == 403

            # Invalid TOTP -> 403
            r_bad_totp = client.post(
                "/api/admin/storage/switch-backend",
                headers=ma_headers,
                json={"target_backend": "local", "confirmed": True, "password": "TestPass@123", "totp_code": "000000"},
            )
            assert r_bad_totp.status_code == 403

            # Valid password + valid TOTP -> 200
            valid_code = pyotp.TOTP(totp_secret).now()
            r_ok_tfa = client.post(
                "/api/admin/storage/switch-backend",
                headers=ma_headers,
                json={"target_backend": "local", "confirmed": True, "password": "TestPass@123", "totp_code": valid_code},
            )
            assert r_ok_tfa.status_code == 200
            assert r_ok_tfa.json()["active_backend"] == "local"
        finally:
            db.query(UserMfa).filter(UserMfa.master_admin_id == ma.id).delete(synchronize_session=False)
            db.commit()
