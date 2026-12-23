"""Manual CLI migration runner for MySQL 8 (never runs automatically on app startup).

Usage:
    python -m database.migration_runner plan
    python -m database.migration_runner status
    python -m database.migration_runner upgrade --confirm-backup
    python -m database.migration_runner upgrade --confirm-backup --approve-destructive

Important MySQL safety note:
    MySQL 8 DDL statements (CREATE TABLE, ALTER TABLE, DROP TABLE) trigger implicit
    commits and are NOT fully transactional. Always take and verify a database backup
    before executing `upgrade --confirm-backup`.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from database.config import MySQLConfig
from database.exceptions import DatabaseError, MigrationError
from database.migration_registry import MigrationSpec, discover_migrations
from database.pool import MySQLConnectionPool, close_pool, init_pool
from database.transaction import get_cursor

if TYPE_CHECKING:
    from app.repositories.schema_version_repository import SchemaVersionRepository

logger = logging.getLogger("database.migration_runner")


def _serialize_plan_item(
    spec: MigrationSpec,
    status: str,
    recorded_checksum: str | None = None,
) -> dict[str, Any]:
    return {
        "version": spec.version,
        "filename": spec.filename,
        "checksum_sha256": spec.checksum_sha256,
        "recorded_checksum_sha256": recorded_checksum,
        "status": status,
        "statement_count": len(spec.statements),
        "contains_ddl": spec.contains_ddl,
        "is_destructive": spec.is_destructive,
        "requires_table_rebuild": spec.requires_table_rebuild,
        "ddl_transactional_note": (
            "MySQL DDL triggers implicit commits and cannot be fully rolled back."
            if spec.contains_ddl
            else "DML only."
        ),
    }


def plan_migrations(
    *,
    migrations_dir: Path | None = None,
    version_repo: SchemaVersionRepository | None = None,
) -> dict[str, Any]:
    """Build a dry-run migration plan without modifying the database.

    When `version_repo` is omitted, plans strictly offline against local SQL files.
    """
    specs = discover_migrations(migrations_dir)
    items: list[dict[str, Any]] = []
    pending_count = 0
    applied_count = 0

    for spec in specs:
        if version_repo is None:
            items.append(_serialize_plan_item(spec, "PENDING_OFFLINE_CHECK"))
            pending_count += 1
            continue
        existing = version_repo.verify_checksum(
            version=spec.version,
            expected_checksum=spec.checksum_sha256,
        )
        if existing is not None and existing.get("status") == "APPLIED":
            items.append(
                _serialize_plan_item(
                    spec,
                    "APPLIED",
                    recorded_checksum=str(existing.get("checksum_sha256") or ""),
                )
            )
            applied_count += 1
        elif existing is not None and existing.get("status") == "FAILED":
            items.append(
                _serialize_plan_item(
                    spec,
                    "FAILED_RETRY_ELIGIBLE",
                    recorded_checksum=str(existing.get("checksum_sha256") or ""),
                )
            )
            pending_count += 1
        else:
            items.append(_serialize_plan_item(spec, "PENDING"))
            pending_count += 1

    return {
        "total_files": len(specs),
        "applied_count": applied_count,
        "pending_count": pending_count,
        "has_destructive": any(s.is_destructive for s in specs),
        "migrations": items,
    }


def get_migration_status(
    *,
    pool: MySQLConnectionPool,
    migrations_dir: Path | None = None,
) -> dict[str, Any]:
    """Inspect `schema_migrations` table and verify checksums against local SQL files."""
    from app.repositories.schema_version_repository import SchemaVersionRepository

    repo = SchemaVersionRepository(pool=pool)
    repo.ensure_tracking_table()
    return plan_migrations(migrations_dir=migrations_dir, version_repo=repo)


def apply_migrations(
    *,
    pool: MySQLConnectionPool,
    migrations_dir: Path | None = None,
    confirm_backup: bool = False,
    approve_destructive: bool = False,
) -> dict[str, Any]:
    """Apply pending manual MySQL migrations sequentially with explicit safety gates."""
    if not confirm_backup:
        raise MigrationError(
            "Refusing to run upgrade without --confirm-backup. "
            "Take and verify a full MySQL backup before applying migrations."
        )

    from app.repositories.schema_version_repository import SchemaVersionRepository

    specs = discover_migrations(migrations_dir)
    repo = SchemaVersionRepository(pool=pool)
    repo.ensure_tracking_table()

    # Pre-validate ALL checksums and destructive gates BEFORE running any statement
    pending_specs: list[MigrationSpec] = []
    for spec in specs:
        existing = repo.verify_checksum(
            version=spec.version,
            expected_checksum=spec.checksum_sha256,
        )
        if existing is not None and existing.get("status") == "APPLIED":
            continue
        if spec.is_destructive and not approve_destructive:
            raise MigrationError(
                f"Migration '{spec.filename}' contains destructive SQL operations. "
                "Re-run with --approve-destructive only after explicit approval and backup."
            )
        pending_specs.append(spec)

    applied: list[str] = []
    for spec in pending_specs:
        logger.info(
            "Applying migration %s (%s, %d statements, ddl=%s, destructive=%s)",
            spec.version,
            spec.filename,
            len(spec.statements),
            spec.contains_ddl,
            spec.is_destructive,
        )
        conn = pool.acquire()
        try:
            for stmt in spec.statements:
                with get_cursor(connection=conn) as cursor:
                    cursor.execute(stmt)
            conn.commit()
            repo.record_status(
                version=spec.version,
                filename=spec.filename,
                checksum_sha256=spec.checksum_sha256,
                status="APPLIED",
                connection=conn,
            )
            conn.commit()
            applied.append(spec.version)
            logger.info("Applied migration %s successfully.", spec.version)
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            safe_msg = f"{exc.__class__.__name__}: migration failed during execution."
            try:
                repo.record_status(
                    version=spec.version,
                    filename=spec.filename,
                    checksum_sha256=spec.checksum_sha256,
                    status="FAILED",
                    error_message=safe_msg,
                    connection=conn,
                )
                conn.commit()
            except Exception:
                logger.warning("Could not persist FAILED status for migration %s.", spec.version)
            logger.error("Migration %s FAILED (%s). Stopping safely.", spec.version, exc.__class__.__name__)
            raise MigrationError(
                f"Migration '{spec.filename}' failed ({exc.__class__.__name__}). "
                "Because MySQL DDL can implicitly commit, inspect the database and restore from backup if needed."
            ) from exc
        finally:
            conn.close()

    return {
        "applied_count": len(applied),
        "applied_versions": applied,
        "skipped_already_applied": len(specs) - len(pending_specs),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manual MySQL 8 migration runner (plan, status, upgrade)."
    )
    parser.add_argument(
        "command",
        choices=("plan", "status", "upgrade"),
        help="Migration command to run.",
    )
    parser.add_argument(
        "--confirm-backup",
        action="store_true",
        help="Confirm a verified MySQL backup exists before running upgrade.",
    )
    parser.add_argument(
        "--approve-destructive",
        action="store_true",
        help="Explicitly allow migrations containing destructive SQL operations.",
    )
    parser.add_argument(
        "--migrations-dir",
        type=Path,
        default=None,
        help="Optional override path for migration SQL files.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "plan":
            result = plan_migrations(migrations_dir=args.migrations_dir)
            print(json.dumps(result, indent=2))
            return 0

        # status and upgrade require real MySQL config (never falls back to SQLite)
        config = MySQLConfig.from_env(enforce_backend_mysql=True)
        pool = init_pool(config)
        try:
            if args.command == "status":
                result = get_migration_status(pool=pool, migrations_dir=args.migrations_dir)
                print(json.dumps(result, indent=2))
                return 0

            result = apply_migrations(
                pool=pool,
                migrations_dir=args.migrations_dir,
                confirm_backup=args.confirm_backup,
                approve_destructive=args.approve_destructive,
            )
            print(json.dumps(result, indent=2))
            return 0
        finally:
            close_pool()
    except (DatabaseError, MigrationError) as exc:
        logger.error("Migration runner aborted: %s", exc)
        print(json.dumps({"error": str(exc)}, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
