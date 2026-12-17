"""
CLI / Cron entrypoint for daily Document Retention & Automatic Physical Deletion.

Usage:
    python -m app.cli.document_retention_sweep [--dry-run] [--batch-size 100] [--company-id ID]
"""

import argparse
import json
import sys

from app.database import SessionLocal
from app.services.retention_service import RetentionService


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run DMS document retention physical deletion sweep")
    parser.add_argument("--dry-run", action="store_true", help="Inspect eligible documents without deleting")
    parser.add_argument("--batch-size", type=int, default=100, help="Bounded batch size per query (1..1000)")
    parser.add_argument("--company-id", type=int, default=None, help="Optional single company ID filter")
    args = parser.parse_args(argv)

    db = SessionLocal()
    try:
        summary = RetentionService.run_retention_sweep(
            db,
            dry_run=args.dry_run,
            batch_size=args.batch_size,
            company_id=args.company_id,
            triggered_by="cron",
        )
        print(json.dumps(summary, indent=2, default=str))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
