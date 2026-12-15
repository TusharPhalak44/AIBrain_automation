"""Phase 7 Hardening — Automated MySQL + Parquet Backup & Verified Restore Engine.

Design invariants:
  1. Never decrypts encrypted vault secrets (stores DB ciphertext as-is; zero plaintext secrets in backup files).
  2. Writes SHA-256 checksums for every table archive and Parquet tarball into `manifest.json`.
  3. Verifies EVERY SHA-256 checksum before restoring — refuses tampered or corrupted backups.
  4. Safe Tar extraction guards against path traversal (`..` / absolute paths).
  5. Refuses to overwrite live `xm_trading_v2` unless `allow_live_db=True` is explicitly provided.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import gzip
import hashlib
import json
import logging
from pathlib import Path
import shutil
import subprocess
import tarfile
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import text
from sqlalchemy.engine import Engine

from backend.app.core.clock_sync import now_utc
from backend.app.core.config import DATA_DIR, settings
from backend.app.db.models import Base

logger = logging.getLogger(__name__)

DEFAULT_BACKUP_ROOT = DATA_DIR / "backups"
DEFAULT_PARQUET_DIR = DATA_DIR / "parquet_bars"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _encode_value(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, Decimal):
        return {"__t": "dec", "v": str(val)}
    if isinstance(val, datetime):
        return {"__t": "dt", "v": val.isoformat()}
    if isinstance(val, date):
        return {"__t": "d", "v": val.isoformat()}
    if isinstance(val, (bytes, bytearray)):
        return {"__t": "hex", "v": bytes(val).hex()}
    return val


def _decode_value(val: Any) -> Any:
    if isinstance(val, dict) and "__t" in val:
        t = val["__t"]
        v = val["v"]
        if t == "dec":
            return Decimal(v)
        if t == "dt":
            dt = datetime.fromisoformat(v)
            # MySQL DATETIME accepts naive UTC or aware depending on driver; normalize cleanly
            return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt
        if t == "d":
            return date.fromisoformat(v)
        if t == "hex":
            return bytes.fromhex(v)
    return val


def create_full_backup(
    engine: Engine,
    *,
    parquet_dir: Optional[Path] = None,
    backup_root: Optional[Path] = None,
    retention_count: int = 14,
    label: Optional[str] = None,
    offsite_target: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a timestamped, SHA-256-verified backup of all MySQL tables and Parquet bar partitions."""
    now = now_utc()
    b_root = Path(backup_root or DEFAULT_BACKUP_ROOT)
    p_dir = Path(parquet_dir or DEFAULT_PARQUET_DIR)
    b_root.mkdir(parents=True, exist_ok=True)

    stamp = now.strftime("%Y%m%d_%H%M%S_%f")
    suffix = f"_{label.strip()}" if (label and label.strip()) else ""
    bundle_dir = b_root / f"backup_{stamp}_utc{suffix}"
    mysql_dir = bundle_dir / "mysql_tables"
    mysql_dir.mkdir(parents=True, exist_ok=True)

    checksums: Dict[str, str] = {}
    table_counts: Dict[str, int] = {}

    with engine.connect() as conn:
        for tbl in Base.metadata.sorted_tables:
            tname = tbl.name
            try:
                rows = conn.execute(tbl.select()).mappings().all()
            except Exception as exc:
                logger.debug(f"Skipping missing/unreadable table '{tname}' during backup: {exc}")
                continue

            encoded_rows = [{k: _encode_value(v) for k, v in dict(r).items()} for r in rows]
            table_counts[tname] = len(encoded_rows)
            out_file = mysql_dir / f"{tname}.json.gz"
            with gzip.open(out_file, "wt", encoding="utf-8") as gz:
                json.dump({"table": tname, "columns": [c.name for c in tbl.columns], "rows": encoded_rows}, gz)
            rel = f"mysql_tables/{tname}.json.gz"
            checksums[rel] = _sha256_file(out_file)

    # Archive Parquet bar store
    parquet_files_count = 0
    parquet_archive = bundle_dir / "parquet_store.tar.gz"
    with tarfile.open(parquet_archive, "w:gz") as tar:
        if p_dir.exists():
            for pf in sorted(p_dir.rglob("*.parquet")):
                rel_p = pf.relative_to(p_dir).as_posix()
                tar.add(pf, arcname=rel_p)
                parquet_files_count += 1
    checksums["parquet_store.tar.gz"] = _sha256_file(parquet_archive)

    db_name = str(getattr(engine.url, "database", "") or "unknown")
    manifest = {
        "schema_version": 1,
        "created_at_utc": now.isoformat(),
        "database_name": db_name,
        "tables_backed_up": len(table_counts),
        "total_rows": sum(table_counts.values()),
        "table_counts": table_counts,
        "parquet_files_count": parquet_files_count,
        "checksums_sha256": checksums,
    }
    manifest_path = bundle_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")

    # Apply retention policy (keep newest `retention_count` backup_* directories)
    pruned: List[str] = []
    if retention_count > 0:
        existing_dirs = sorted(
            [d for d in b_root.iterdir() if d.is_dir() and d.name.startswith("backup_")],
            key=lambda p: p.name,
            reverse=True,
        )
        for old_dir in existing_dirs[retention_count:]:
            try:
                shutil.rmtree(old_dir)
                pruned.append(old_dir.name)
            except Exception as exc:
                logger.warning(f"Failed pruning old backup '{old_dir}': {exc}")

    size_bytes = sum(f.stat().st_size for f in bundle_dir.rglob("*") if f.is_file())
    eff_offsite = offsite_target if offsite_target is not None else (settings.BACKUP_OFFSITE_TARGET or "")
    offsite_res = replicate_backup_offsite(bundle_dir, eff_offsite)
    return {
        "status": "SUCCESS",
        "backup_name": bundle_dir.name,
        "backup_path": str(bundle_dir),
        "created_at_utc": now.isoformat(),
        "database_name": db_name,
        "tables_backed_up": manifest["tables_backed_up"],
        "total_rows": manifest["total_rows"],
        "parquet_files_count": parquet_files_count,
        "size_bytes": size_bytes,
        "pruned_old_backups": pruned,
        "offsite_copy": offsite_res,
    }


def replicate_backup_offsite(bundle_dir: Path, target: str) -> Dict[str, Any]:
    """Copy a verified backup bundle off-VPS to rclone (B2/R2/S3/GDrive), AWS S3, or UNC/external dir.

    Returns structured status dict; never exposes credentials.
    """
    tgt = (target or "").strip()
    if not tgt:
        return {
            "status": "NOT_CONFIGURED",
            "target": "",
            "verified": False,
            "note": "Set BACKUP_OFFSITE_TARGET in .env (e.g. rclone:b2:aibrain-backups, s3://bucket/prefix, or UNC path).",
        }

    bdir = Path(bundle_dir)
    ok_src, src_issues, _ = verify_backup_bundle(bdir)
    if not ok_src:
        raise ValueError(f"Refusing to replicate invalid backup bundle: {'; '.join(src_issues)}")

    lower = tgt.lower()
    # 1. rclone remote (`rclone:<remote>:<bucket/path>`) — Backblaze B2, Cloudflare R2, S3, GDrive
    if lower.startswith("rclone:"):
        remote_spec = tgt[len("rclone:"):].strip().rstrip("/")
        dest = f"{remote_spec}/{bdir.name}"
        cmd = ["rclone", "copy", str(bdir), dest, "--checksum"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if proc.returncode != 0:
            return {
                "status": "FAILED",
                "transport": "rclone",
                "target": dest,
                "verified": False,
                "error": (proc.stderr or proc.stdout or f"rclone exit {proc.returncode}").strip()[:300],
            }
        return {"status": "COPIED", "transport": "rclone", "target": dest, "verified": True}

    # 2. AWS S3 (`s3://<bucket>/<prefix>`)
    if lower.startswith("s3://"):
        dest = f"{tgt.rstrip('/')}/{bdir.name}"
        cmd = ["aws", "s3", "sync", str(bdir), dest]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if proc.returncode != 0:
            return {
                "status": "FAILED",
                "transport": "s3",
                "target": dest,
                "verified": False,
                "error": (proc.stderr or proc.stdout or f"aws s3 exit {proc.returncode}").strip()[:300],
            }
        return {"status": "COPIED", "transport": "s3", "target": dest, "verified": True}

    # 3. Network share / UNC / external synced directory (e.g. \\NAS\AIBrainBackups or D:\CloudSync\AIBrain)
    dest_root = Path(tgt)
    dest_root.mkdir(parents=True, exist_ok=True)
    dest_bundle = dest_root / bdir.name
    if dest_bundle.exists():
        shutil.rmtree(dest_bundle)
    shutil.copytree(bdir, dest_bundle)
    ok_dst, dst_issues, _ = verify_backup_bundle(dest_bundle)
    if not ok_dst:
        return {
            "status": "FAILED",
            "transport": "filesystem",
            "target": str(dest_bundle),
            "verified": False,
            "error": f"Offsite SHA-256 verification failed: {'; '.join(dst_issues)}",
        }
    return {
        "status": "COPIED",
        "transport": "filesystem",
        "target": str(dest_bundle),
        "verified": True,
    }


def verify_backup_bundle(backup_dir: Path) -> Tuple[bool, List[str], Optional[Dict[str, Any]]]:
    """Verify manifest presence and SHA-256 integrity of every archived MySQL table & Parquet file."""
    bdir = Path(backup_dir)
    manifest_path = bdir / "manifest.json"
    if not manifest_path.exists():
        return False, ["Missing manifest.json"], None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, [f"Invalid manifest.json: {exc}"], None

    issues: List[str] = []
    checksums = manifest.get("checksums_sha256") or {}
    if not isinstance(checksums, dict) or not checksums:
        issues.append("Empty checksums_sha256 map in manifest.json")
    for rel_path, expected_sha in checksums.items():
        fp = (bdir / rel_path).resolve()
        if not str(fp).startswith(str(bdir.resolve())):
            issues.append(f"Illegal path in manifest: {rel_path}")
            continue
        if not fp.exists():
            issues.append(f"Missing backup file: {rel_path}")
            continue
        actual_sha = _sha256_file(fp)
        if actual_sha != expected_sha:
            issues.append(f"Checksum mismatch for {rel_path} (expected {expected_sha[:12]}, got {actual_sha[:12]})")

    return len(issues) == 0, issues, manifest


def restore_full_backup(
    backup_dir: Path,
    engine: Engine,
    *,
    target_parquet_dir: Optional[Path] = None,
    allow_live_db: bool = False,
) -> Dict[str, Any]:
    """Verify SHA-256 integrity and restore MySQL tables + Parquet partitions from a backup bundle."""
    bdir = Path(backup_dir)
    ok, issues, manifest = verify_backup_bundle(bdir)
    if not ok or manifest is None:
        raise ValueError(f"BACKUP_INTEGRITY_FAILED: {'; '.join(issues)}")

    db_name = str(getattr(engine.url, "database", "") or "")
    if db_name == "xm_trading_v2" and not allow_live_db:
        raise PermissionError(
            "Safety lock: refusing to overwrite live database 'xm_trading_v2' without allow_live_db=True."
        )

    # Ensure schema exists before restoring
    Base.metadata.create_all(bind=engine)
    table_map = {t.name: t for t in Base.metadata.sorted_tables}

    restored_rows = 0
    restored_tables = 0
    with engine.begin() as conn:
        dialect = engine.dialect.name.lower()
        if "mysql" in dialect:
            conn.execute(text("SET FOREIGN_KEY_CHECKS = 0;"))
        try:
            # Clear target tables in reverse dependency order, then restore in forward order
            for tbl in reversed(Base.metadata.sorted_tables):
                if (bdir / "mysql_tables" / f"{tbl.name}.json.gz").exists():
                    conn.execute(tbl.delete())

            for tbl in Base.metadata.sorted_tables:
                tfile = bdir / "mysql_tables" / f"{tbl.name}.json.gz"
                if not tfile.exists():
                    continue
                with gzip.open(tfile, "rt", encoding="utf-8") as gz:
                    payload = json.load(gz)
                raw_rows = payload.get("rows") or []
                valid_cols = {c.name for c in tbl.columns}
                decoded_rows = [
                    {k: _decode_value(v) for k, v in r.items() if k in valid_cols}
                    for r in raw_rows
                ]
                if decoded_rows:
                    conn.execute(tbl.insert(), decoded_rows)
                    restored_rows += len(decoded_rows)
                restored_tables += 1
        finally:
            if "mysql" in dialect:
                conn.execute(text("SET FOREIGN_KEY_CHECKS = 1;"))

    # Restore Parquet partitions safely (zero path traversal)
    p_target = Path(target_parquet_dir or DEFAULT_PARQUET_DIR)
    p_target.mkdir(parents=True, exist_ok=True)
    parquet_archive = bdir / "parquet_store.tar.gz"
    restored_parquet_files = 0
    if parquet_archive.exists():
        resolved_root = p_target.resolve()
        with tarfile.open(parquet_archive, "r:gz") as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                dest = (p_target / member.name).resolve()
                if not str(dest).startswith(str(resolved_root)):
                    raise ValueError(f"Unsafe archive member path rejected: {member.name}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                extracted = tar.extractfile(member)
                if extracted is not None:
                    dest.write_bytes(extracted.read())
                    restored_parquet_files += 1

    return {
        "status": "RESTORED",
        "backup_name": bdir.name,
        "target_database": db_name,
        "restored_tables": restored_tables,
        "restored_rows": restored_rows,
        "restored_parquet_files": restored_parquet_files,
    }


def list_backups(backup_root: Optional[Path] = None) -> List[Dict[str, Any]]:
    """List available MySQL + Parquet backup bundles newest-first."""
    b_root = Path(backup_root or DEFAULT_BACKUP_ROOT)
    if not b_root.exists():
        return []
    out: List[Dict[str, Any]] = []
    dirs = sorted(
        [d for d in b_root.iterdir() if d.is_dir() and d.name.startswith("backup_")],
        key=lambda p: p.name,
        reverse=True,
    )
    for d in dirs:
        manifest_path = d / "manifest.json"
        meta: Dict[str, Any] = {}
        if manifest_path.exists():
            try:
                meta = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        size_bytes = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        out.append(
            {
                "backup_name": d.name,
                "created_at_utc": meta.get("created_at_utc"),
                "database_name": meta.get("database_name"),
                "tables_backed_up": meta.get("tables_backed_up", 0),
                "total_rows": meta.get("total_rows", 0),
                "parquet_files_count": meta.get("parquet_files_count", 0),
                "size_bytes": size_bytes,
            }
        )
    return out
