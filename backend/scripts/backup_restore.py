"""CLI for AIBrain V5 MySQL + Parquet Backup, Integrity Verification & Restore.

Examples:
  python -m backend.scripts.backup_restore backup --retention 14
  python -m backend.scripts.backup_restore list
  python -m backend.scripts.backup_restore verify --path backend/app/data/backups/backup_...
  python -m backend.scripts.backup_restore restore --path backend/app/data/backups/backup_... --allow-live-db
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from backend.app.core.backup_restore import (
    DEFAULT_BACKUP_ROOT,
    DEFAULT_PARQUET_DIR,
    create_full_backup,
    list_backups,
    restore_full_backup,
    verify_backup_bundle,
)
from backend.app.db.session import engine


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AIBrain V5 MySQL + Parquet Backup & Restore CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_bak = sub.add_parser("backup", help="Create a SHA-256 verified MySQL + Parquet backup bundle")
    p_bak.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT)
    p_bak.add_argument("--parquet-dir", type=Path, default=DEFAULT_PARQUET_DIR)
    p_bak.add_argument("--retention", type=int, default=14)
    p_bak.add_argument("--label", type=str, default=None)
    p_bak.add_argument("--offsite-target", type=str, default=None, help="Override BACKUP_OFFSITE_TARGET")

    p_list = sub.add_parser("list", help="List available backup bundles")
    p_list.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT)

    p_ver = sub.add_parser("verify", help="Verify SHA-256 checksums of a backup bundle")
    p_ver.add_argument("--path", type=Path, required=True)

    p_res = sub.add_parser("restore", help="Verify and restore MySQL + Parquet from a backup bundle")
    p_res.add_argument("--path", type=Path, required=True)
    p_res.add_argument("--parquet-dir", type=Path, default=DEFAULT_PARQUET_DIR)
    p_res.add_argument("--allow-live-db", action="store_true", help="Explicitly confirm overwriting live xm_trading_v2")

    args = parser.parse_args(argv)

    if args.command == "backup":
        res = create_full_backup(
            engine,
            parquet_dir=args.parquet_dir,
            backup_root=args.backup_root,
            retention_count=args.retention,
            label=args.label,
            offsite_target=args.offsite_target,
        )
        print(json.dumps(res, indent=2))
        return 0

    if args.command == "list":
        print(json.dumps({"backups": list_backups(args.backup_root)}, indent=2))
        return 0

    if args.command == "verify":
        ok, issues, manifest = verify_backup_bundle(args.path)
        print(json.dumps({"valid": ok, "issues": issues, "manifest": manifest}, indent=2))
        return 0 if ok else 1

    if args.command == "restore":
        res = restore_full_backup(
            args.path,
            engine,
            target_parquet_dir=args.parquet_dir,
            allow_live_db=bool(args.allow_live_db),
        )
        print(json.dumps(res, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
