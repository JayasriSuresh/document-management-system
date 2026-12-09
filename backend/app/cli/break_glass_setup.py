"""
Break-Glass Recovery Credential Store & Provisioning CLI.

Generates and verifies a high-entropy offline recovery key stored as a bcrypt hash
in a restricted operator file (0600 permissions) outside the database and repo .env.

Usage:
  cd backend
  ./venv/bin/python -m app.cli.break_glass_setup
"""

import json
import os
import secrets
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional

from app.auth import get_password_hash, verify_password
from app.config import BACKEND_DIR, settings

MAX_BREAK_GLASS_FAILURES = 5
BREAK_GLASS_LOCKOUT_MINUTES = 30


def resolve_break_glass_path() -> Path:
    p = Path(settings.BREAK_GLASS_CREDENTIALS_PATH).expanduser()
    if not p.is_absolute():
        p = BACKEND_DIR / p
    return p.resolve()


def _write_secure_json(target_path: Path, data: Dict[str, Any]) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(str(target_path), flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def provision_break_glass_credential(creds_path: Optional[Path] = None) -> Dict[str, str]:
    """Generate a fresh break-glass secret and save only its bcrypt hash (0600)."""
    target_path = creds_path or resolve_break_glass_path()
    raw_secret = f"DMS-BG-{secrets.token_urlsafe(32)}"
    key_id = secrets.token_hex(8)
    payload: Dict[str, Any] = {
        "key_id": key_id,
        "secret_hash": get_password_hash(raw_secret),
        "created_at": datetime.utcnow().isoformat(),
        "failed_attempts": 0,
        "locked_until": None,
    }
    _write_secure_json(target_path, payload)
    return {"key_id": key_id, "recovery_key": raw_secret, "path": str(target_path)}


def verify_break_glass_credential(raw_secret: str, creds_path: Optional[Path] = None) -> str:
    """
    Validate recovery credential against stored bcrypt hash with attempt lockout.
    Returns key_id on success or raises ValueError / RuntimeError on failure.
    """
    target_path = creds_path or resolve_break_glass_path()
    if not target_path.exists():
        raise RuntimeError(
            f"Break-glass credential file not found at {target_path}. "
            "Provision it first via: python -m app.cli.break_glass_setup"
        )

    data = json.loads(target_path.read_text(encoding="utf-8"))
    now = datetime.utcnow()
    locked_until_str = data.get("locked_until")
    if locked_until_str:
        locked_until = datetime.fromisoformat(locked_until_str)
        if locked_until > now:
            raise ValueError(f"Break-glass credential locked until {locked_until.isoformat()} UTC due to failed attempts.")
        data["locked_until"] = None
        data["failed_attempts"] = 0

    secret_hash = data.get("secret_hash")
    if not secret_hash or not raw_secret or not verify_password(raw_secret.strip(), secret_hash):
        fails = int(data.get("failed_attempts") or 0) + 1
        data["failed_attempts"] = fails
        if fails >= MAX_BREAK_GLASS_FAILURES:
            data["locked_until"] = (now + timedelta(minutes=BREAK_GLASS_LOCKOUT_MINUTES)).isoformat()
        _write_secure_json(target_path, data)
        raise ValueError("Invalid break-glass recovery credential.")

    # Reset failure counter on valid authentication
    data["failed_attempts"] = 0
    data["locked_until"] = None
    data["last_used_at"] = now.isoformat()
    _write_secure_json(target_path, data)
    return str(data.get("key_id") or "unknown")


def main() -> int:
    result = provision_break_glass_credential()
    print("=== DMS Break-Glass Recovery Credential Provisioned ===")
    print(f"Key ID       : {result['key_id']}")
    print(f"Stored Hash  : {result['path']} (mode 0600)")
    print(f"Recovery Key : {result['recovery_key']}")
    print("Store this Recovery Key securely offline (e.g. hardware vault / sealed safe). It will NOT be shown again.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
