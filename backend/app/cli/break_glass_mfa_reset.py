"""
Restricted Break-Glass MFA Reset CLI for Sole / Unavailable Master Admin Recovery.

Safeguards:
  1. Requires server shell/operator access.
  2. Authenticates against the offline bcrypt-hashed break-glass credential file
     (never an ordinary permanent env var).
  3. Requires explicit target MasterAdmin email (--email) and mandatory reason (--reason).
  4. Refuses execution if another healthy Master Admin is available unless --force-emergency is passed.
  5. Never disables platform MFA policy; clears target's old TOTP + recovery codes + sessions,
     requires registered-email verification before re-enrollment, and writes immutable AuditLog.

Usage:
  cd backend
  ./venv/bin/python -m app.cli.break_glass_mfa_reset --email master@platform.local --reason "Sole Master Admin device lost"
"""

import argparse
import getpass
import sys
from pathlib import Path
from typing import Optional

from app.audit import AUTH_MFA_BREAK_GLASS_RESET, ActorType, audit
from app.cli.break_glass_setup import verify_break_glass_credential
from app.database import SessionLocal
from app.services.mfa_reset_service import MfaResetService


def run_break_glass_cli(
    email: str,
    reason: str,
    recovery_key: str,
    force_emergency: bool = False,
    creds_path: Optional[Path] = None,
    operator_user: Optional[str] = None,
) -> dict:
    db = SessionLocal()
    op_user = operator_user or getpass.getuser()
    try:
        try:
            verify_break_glass_credential(recovery_key, creds_path=creds_path)
        except Exception as auth_exc:
            # Record failed break-glass attempt in immutable audit log cleanly
            try:
                audit.record(
                    db=db,
                    action=AUTH_MFA_BREAK_GLASS_RESET,
                    actor_type=ActorType.SYSTEM,
                    object_type="master_admin",
                    object_id=email.strip().lower(),
                    metadata={
                        "email": email.strip().lower(),
                        "source": "break_glass_cli",
                        "operator_user": op_user,
                        "delivery_status": "REJECTED_BAD_CREDENTIAL",
                        "reason": reason[:200],
                    },
                )
                db.commit()
            except Exception:
                db.rollback()
            raise auth_exc

        return MfaResetService.execute_break_glass_reset(
            db=db,
            target_email=email,
            reason=reason,
            operator_user=op_user,
            force_emergency=force_emergency,
        )
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Restricted Break-Glass MFA Reset for Sole/Unavailable Master Admin"
    )
    parser.add_argument("--email", required=True, help="Target MasterAdmin registered email")
    parser.add_argument("--reason", required=True, help="Mandatory incident/recovery reason (>= 15 chars)")
    parser.add_argument(
        "--force-emergency",
        action="store_true",
        help="Allow execution when peer Master Admins exist but are unreachable",
    )
    parser.add_argument(
        "--creds-path",
        default=None,
        help="Optional override path to break-glass hashed credential file",
    )
    args = parser.parse_args()

    recovery_key = getpass.getpass("Enter offline Break-Glass Recovery Key: ")
    creds = Path(args.creds_path) if args.creds_path else None

    try:
        res = run_break_glass_cli(
            email=args.email,
            reason=args.reason,
            recovery_key=recovery_key,
            force_emergency=args.force_emergency,
            creds_path=creds,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print("Break-glass MFA reset approved & initiated:")
    print(f"  Request ID           : #{res['request_id']}")
    print(f"  Target Master Admin  : {res['target_email']}")
    print(f"  Enrollment Window Ends: {res['enrollment_window_expires_at']} UTC")
    print(f"  Verification Email   : {res['email_dispatch_status']}")
    print("Note: Registered email verification and new TOTP enrollment remain mandatory.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
