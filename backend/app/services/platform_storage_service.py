"""
Platform-Level Storage Configuration Service (Local Storage & AWS S3 Integration).

Persists the active backend ('local' | 's3') and S3 configuration in PlatformSetting
under key 'storage_config', encrypting any stored AWS credentials via AES-256-GCM.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.models import PlatformSetting, StorageObject, StorageObjectReplica
from app.security.encryption import (
    StorageEncryptionError,
    StorageEncryptionKeyError,
    decrypt_storage_secret,
    encrypt_storage_secret,
)
from app.storage.base import StorageAdapter
from app.storage.local import LocalStorageAdapter
from app.storage.s3 import (
    S3StorageAdapter,
    S3StorageError,
    parse_s3_bucket_input,
    validate_bucket_name,
    validate_endpoint_url,
    validate_region,
)

STORAGE_CONFIG_KEY = "storage_config"

DEFAULT_STORAGE_CONFIG: Dict[str, Any] = {
    "active_backend": "local",
    "s3_enabled": False,
    "bucket_name": "",
    "region": "ap-south-1",
    "endpoint_url": "",
    "key_prefix": "",
    "auth_method": "iam_role",
    "encryption_mode": "SSE-S3",
    "kms_key_id": "",
    "has_credentials": False,
    "encrypted_access_key_id": None,
    "encrypted_secret_access_key": None,
    "connection_status": "not_configured",
    "last_tested_at": None,
    "last_test_error": None,
    "updated_at": None,
    "updated_by": None,
}


def _mask_access_key(raw_key: Optional[str]) -> Optional[str]:
    if not raw_key:
        return None
    cleaned = raw_key.strip()
    if len(cleaned) <= 8:
        return "*" * len(cleaned)
    return f"{cleaned[:4]}{'*' * (len(cleaned) - 8)}{cleaned[-4:]}"


class PlatformStorageService:
    """Manages platform-wide storage backend selection and S3 configuration."""

    @classmethod
    def get_raw_config(cls, db: Session) -> Dict[str, Any]:
        row = db.query(PlatformSetting).filter(PlatformSetting.key == STORAGE_CONFIG_KEY).first()
        stored = row.value if row and isinstance(row.value, dict) else {}
        return {**DEFAULT_STORAGE_CONFIG, **stored}

    @classmethod
    def _save_raw_config(
        cls,
        db: Session,
        cfg: Dict[str, Any],
        *,
        admin_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        cfg = {**DEFAULT_STORAGE_CONFIG, **cfg}
        cfg["updated_at"] = datetime.utcnow().isoformat() + "Z"
        if admin_id is not None:
            cfg["updated_by"] = admin_id

        row = db.query(PlatformSetting).filter(PlatformSetting.key == STORAGE_CONFIG_KEY).first()
        if not row:
            row = PlatformSetting(key=STORAGE_CONFIG_KEY, value=cfg, updated_by=admin_id)
            db.add(row)
        else:
            row.value = cfg
            row.updated_at = datetime.utcnow()
            row.updated_by = admin_id
        db.flush()
        return cfg

    @classmethod
    def _decrypt_credentials(cls, cfg: Dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
        enc_ak = cfg.get("encrypted_access_key_id")
        enc_sk = cfg.get("encrypted_secret_access_key")
        try:
            ak, _ = decrypt_storage_secret(enc_ak) if enc_ak else (None, False)
            sk, _ = decrypt_storage_secret(enc_sk) if enc_sk else (None, False)
            return ak, sk
        except (StorageEncryptionKeyError, StorageEncryptionError) as exc:
            raise S3StorageError(str(exc)) from exc

    @classmethod
    def build_s3_adapter_from_config(cls, cfg: Dict[str, Any]) -> S3StorageAdapter:
        bucket = (cfg.get("bucket_name") or "").strip()
        if not bucket:
            raise S3StorageError("S3 bucket name is not configured.")
        region = (cfg.get("region") or "ap-south-1").strip()
        endpoint_url = (cfg.get("endpoint_url") or "").strip() or None
        key_prefix = (cfg.get("key_prefix") or "").strip("/")
        auth_method = (cfg.get("auth_method") or "iam_role").strip().lower()
        encryption_mode = (cfg.get("encryption_mode") or "SSE-S3").strip().upper()
        kms_key_id = (cfg.get("kms_key_id") or "").strip() or None
        ak, sk = cls._decrypt_credentials(cfg)
        return S3StorageAdapter(
            bucket_name=bucket,
            region=region,
            endpoint_url=endpoint_url,
            key_prefix=key_prefix,
            auth_method=auth_method,
            access_key_id=ak,
            secret_access_key=sk,
            encryption_mode=encryption_mode,
            kms_key_id=kms_key_id,
        )

    @classmethod
    def get_active_backend(cls, db: Session) -> str:
        cfg = cls.get_raw_config(db)
        backend = (cfg.get("active_backend") or "local").strip().lower()
        return "s3" if backend == "s3" else "local"

    @classmethod
    def get_active_write_adapter(cls, db: Optional[Session]) -> StorageAdapter:
        """
        Resolve the active write adapter for NEW storage objects.
        Never silently falls back to local storage when S3 is active.
        """
        if db is None:
            return LocalStorageAdapter(str(settings.canonical_storage_path))

        cfg = cls.get_raw_config(db)
        active = (cfg.get("active_backend") or "local").strip().lower()
        if active != "s3":
            return LocalStorageAdapter(str(settings.canonical_storage_path))

        if not cfg.get("s3_enabled") or not (cfg.get("bucket_name") or "").strip():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Cloud storage (S3) is active, but S3 configuration is incomplete.",
            )
        try:
            return cls.build_s3_adapter_from_config(cfg)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Cloud storage (S3) is currently unavailable: {exc}",
            )

    @classmethod
    def get_s3_adapter_if_configured(cls, db: Session) -> Optional[S3StorageAdapter]:
        cfg = cls.get_raw_config(db)
        if not (cfg.get("bucket_name") or "").strip():
            return None
        try:
            return cls.build_s3_adapter_from_config(cfg)
        except Exception:
            return None

    @classmethod
    def get_storage_counts(cls, db: Session) -> Dict[str, int]:
        rows = (
            db.query(StorageObject.storage_backend, func.count(StorageObject.id))
            .filter(StorageObject.status != "purged")
            .group_by(StorageObject.storage_backend)
            .all()
        )
        local_count = 0
        s3_count = 0
        for backend, cnt in rows:
            if backend == "s3":
                s3_count += int(cnt)
            else:
                local_count += int(cnt)

        s3_replicas_count = int(
            db.query(func.count(StorageObjectReplica.id))
            .filter(
                StorageObjectReplica.storage_backend == "s3",
                StorageObjectReplica.status != "removed",
            )
            .scalar()
            or 0
        )
        return {
            "local_objects_count": local_count,
            "s3_objects_count": s3_count,
            "s3_replicas_count": s3_replicas_count,
        }

    @classmethod
    def get_public_config(cls, db: Session) -> Dict[str, Any]:
        """Return sanitized storage configuration (never returns secret keys)."""
        cfg = cls.get_raw_config(db)
        counts = cls.get_storage_counts(db)
        encryption_error: Optional[str] = None
        ak: Optional[str] = None
        try:
            ak, _ = cls._decrypt_credentials(cfg)
        except S3StorageError as exc:
            encryption_error = str(exc)

        conn_status = cfg.get("connection_status") or "not_configured"
        if not (cfg.get("bucket_name") or "").strip():
            conn_status = "not_configured"
        elif encryption_error and cfg.get("has_credentials"):
            conn_status = "encryption_key_error"
        elif cfg.get("auth_method") == "access_keys" and not cfg.get("has_credentials"):
            conn_status = "configuration_incomplete"

        health = "healthy"
        if encryption_error and cfg.get("has_credentials"):
            health = "degraded"
        elif cfg.get("active_backend") == "s3" and conn_status in ("connection_failed", "configuration_incomplete", "not_configured"):
            health = "degraded"

        return {
            "active_backend": "s3" if cfg.get("active_backend") == "s3" else "local",
            "s3_enabled": bool(cfg.get("s3_enabled", False)),
            "bucket_name": cfg.get("bucket_name") or "",
            "region": cfg.get("region") or "ap-south-1",
            "endpoint_url": cfg.get("endpoint_url") or "",
            "key_prefix": cfg.get("key_prefix") or "",
            "auth_method": cfg.get("auth_method") or "iam_role",
            "encryption_mode": cfg.get("encryption_mode") or "SSE-S3",
            "kms_key_id": cfg.get("kms_key_id") or "",
            "has_credentials": bool(cfg.get("has_credentials")),
            "masked_access_key": "**** (locked)" if encryption_error and cfg.get("has_credentials") else _mask_access_key(ak),
            "connection_status": conn_status,
            "last_tested_at": cfg.get("last_tested_at"),
            "last_test_error": encryption_error or cfg.get("last_test_error"),
            "updated_at": cfg.get("updated_at"),
            "storage_health": health,
            "local_objects_count": counts["local_objects_count"],
            "s3_objects_count": counts["s3_objects_count"],
            "s3_replicas_count": counts["s3_replicas_count"],
        }

    @classmethod
    def update_s3_config(
        cls,
        db: Session,
        *,
        bucket_input: str,
        region: str,
        endpoint_url: Optional[str] = None,
        key_prefix: Optional[str] = None,
        auth_method: str = "iam_role",
        access_key_id: Optional[str] = None,
        secret_access_key: Optional[str] = None,
        encryption_mode: str = "SSE-S3",
        kms_key_id: Optional[str] = None,
        s3_enabled: Optional[bool] = None,
        admin_id: Optional[int] = None,
    ) -> tuple[Dict[str, Any], bool]:
        """Validate, encrypt credentials, and persist S3 settings. Returns `(public_config, credentials_rotated)`."""
        cfg = cls.get_raw_config(db)

        parsed_bucket, parsed_region, parsed_prefix = parse_s3_bucket_input(bucket_input, fallback_region=region or "ap-south-1")
        clean_bucket = validate_bucket_name(parsed_bucket)
        clean_region = validate_region(region or parsed_region)
        allow_local_http = settings.APP_ENV in ("development", "test")
        clean_endpoint = validate_endpoint_url(endpoint_url, allow_insecure_local=allow_local_http) or ""
        clean_prefix = (key_prefix if key_prefix is not None and key_prefix.strip() else parsed_prefix).strip("/")
        clean_auth = (auth_method or "iam_role").strip().lower()
        if clean_auth not in ("iam_role", "access_keys", "env"):
            raise HTTPException(status_code=400, detail="Unsupported authentication method. Use 'iam_role', 'access_keys', or 'env'.")

        clean_enc = (encryption_mode or "SSE-S3").strip().upper()
        if clean_enc not in ("SSE-S3", "SSE-KMS"):
            raise HTTPException(status_code=400, detail="Encryption mode must be 'SSE-S3' or 'SSE-KMS'.")
        clean_kms = (kms_key_id or "").strip() if clean_enc == "SSE-KMS" else ""
        if clean_enc == "SSE-KMS" and not clean_kms:
            raise HTTPException(status_code=400, detail="KMS Key ID is required when SSE-KMS encryption is selected.")

        creds_rotated = False
        if clean_auth == "access_keys":
            new_ak = (access_key_id or "").strip()
            new_sk = (secret_access_key or "").strip()
            if new_ak and new_sk:
                try:
                    cfg["encrypted_access_key_id"] = encrypt_storage_secret(new_ak)
                    cfg["encrypted_secret_access_key"] = encrypt_storage_secret(new_sk)
                except StorageEncryptionKeyError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                cfg["has_credentials"] = True
                creds_rotated = True
            elif new_ak or new_sk:
                raise HTTPException(status_code=400, detail="Provide both Access Key ID and Secret Access Key when rotating credentials.")
            elif not cfg.get("has_credentials"):
                raise HTTPException(status_code=400, detail="Access Key ID and Secret Access Key are required.")
        else:
            if cfg.get("has_credentials"):
                cfg["encrypted_access_key_id"] = None
                cfg["encrypted_secret_access_key"] = None
                cfg["has_credentials"] = False

        cfg.update(
            {
                "bucket_name": clean_bucket,
                "region": clean_region,
                "endpoint_url": clean_endpoint,
                "key_prefix": clean_prefix,
                "auth_method": clean_auth,
                "encryption_mode": clean_enc,
                "kms_key_id": clean_kms,
                "connection_status": "configured_not_tested",
                "last_test_error": None,
            }
        )
        if s3_enabled is not None:
            if not s3_enabled and cfg.get("active_backend") == "s3":
                raise HTTPException(
                    status_code=400,
                    detail="Switch the active storage backend to Local before disabling S3.",
                )
            cfg["s3_enabled"] = bool(s3_enabled)
        else:
            cfg["s3_enabled"] = True

        cls._save_raw_config(db, cfg, admin_id=admin_id)
        return cls.get_public_config(db), creds_rotated

    @classmethod
    def test_s3_connection(
        cls,
        db: Session,
        *,
        admin_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Run safe health probe against configured S3 bucket without modifying active_backend."""
        cfg = cls.get_raw_config(db)
        if not (cfg.get("bucket_name") or "").strip():
            raise HTTPException(status_code=400, detail="Configure S3 bucket settings before testing connection.")

        try:
            adapter = cls.build_s3_adapter_from_config(cfg)
            result = adapter.test_connection()
            cfg["connection_status"] = "connected"
            cfg["last_tested_at"] = datetime.utcnow().isoformat() + "Z"
            cfg["last_test_error"] = None
            cls._save_raw_config(db, cfg, admin_id=admin_id)
            return {
                "success": True,
                "connection_status": "connected",
                "message": f"Connected to s3://{adapter.bucket_name} ({adapter.region}).",
                **result,
            }
        except S3StorageError as exc:
            cfg["connection_status"] = "connection_failed"
            cfg["last_tested_at"] = datetime.utcnow().isoformat() + "Z"
            cfg["last_test_error"] = str(exc)[:500]
            cls._save_raw_config(db, cfg, admin_id=admin_id)
            return {
                "success": False,
                "connection_status": "connection_failed",
                "message": str(exc),
            }

    @classmethod
    def switch_active_backend(
        cls,
        db: Session,
        *,
        target_backend: str,
        admin_id: Optional[int] = None,
    ) -> tuple[Dict[str, Any], str, str]:
        """
        Switch active backend ('local' <-> 's3').
        Requires successful S3 connection verification before switching local -> s3.
        Returns `(public_config, previous_backend, new_backend)`.
        """
        target = (target_backend or "").strip().lower()
        if target not in ("local", "s3"):
            raise HTTPException(status_code=400, detail="Target backend must be 'local' or 's3'.")

        cfg = cls.get_raw_config(db)
        prev = "s3" if cfg.get("active_backend") == "s3" else "local"

        if target == "s3":
            if not (cfg.get("bucket_name") or "").strip():
                raise HTTPException(status_code=400, detail="Configure S3 bucket settings before switching to S3.")
            if not cfg.get("s3_enabled"):
                cfg["s3_enabled"] = True

            # Verify live S3 connectivity & permissions before activating
            test_res = cls.test_s3_connection(db, admin_id=admin_id)
            if not test_res.get("success"):
                raise HTTPException(
                    status_code=400,
                    detail=f"Cannot switch to S3 until connection test succeeds: {test_res.get('message')}",
                )
            cfg = cls.get_raw_config(db)

        cfg["active_backend"] = target
        cls._save_raw_config(db, cfg, admin_id=admin_id)
        return cls.get_public_config(db), prev, target

    @classmethod
    def remove_s3_config(
        cls,
        db: Session,
        *,
        admin_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Remove S3 configuration only when active_backend is local and zero S3 objects depend on it."""
        cfg = cls.get_raw_config(db)
        if cfg.get("active_backend") == "s3":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Switch the active storage backend to Local Storage before removing S3 configuration.",
            )

        counts = cls.get_storage_counts(db)
        if counts["s3_objects_count"] > 0 or counts["s3_replicas_count"] > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Cannot remove S3 configuration while {counts['s3_objects_count']} "
                    f"storage object(s) and {counts['s3_replicas_count']} replica(s) still depend on S3. "
                    "Migrate or purge them first."
                ),
            )

        cleared = {**DEFAULT_STORAGE_CONFIG, "active_backend": "local"}
        cls._save_raw_config(db, cleared, admin_id=admin_id)
        return cls.get_public_config(db)

    @classmethod
    def rotate_credential_encryption(
        cls,
        db: Session,
        *,
        admin_id: Optional[int] = None,
    ) -> bool:
        """
        Re-encrypt stored S3 credentials using the current STORAGE_ENCRYPTION_KEY
        when they were previously encrypted with a key in STORAGE_ENCRYPTION_PREVIOUS_KEYS.
        Returns True if credentials were re-encrypted, False if already current or absent.
        """
        cfg = cls.get_raw_config(db)
        enc_ak = cfg.get("encrypted_access_key_id")
        enc_sk = cfg.get("encrypted_secret_access_key")
        if not enc_ak and not enc_sk:
            return False

        rotated = False
        if enc_ak:
            ak, ak_prev = decrypt_storage_secret(enc_ak)
            if ak_prev:
                cfg["encrypted_access_key_id"] = encrypt_storage_secret(ak)
                rotated = True
        if enc_sk:
            sk, sk_prev = decrypt_storage_secret(enc_sk)
            if sk_prev:
                cfg["encrypted_secret_access_key"] = encrypt_storage_secret(sk)
                rotated = True

        if rotated:
            cls._save_raw_config(db, cfg, admin_id=admin_id)
        return rotated
