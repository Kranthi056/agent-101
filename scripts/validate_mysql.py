#!/usr/bin/env python3
"""Phase 5.1 non-destructive MySQL 8 validation script.

Performs read-only checks only (no DDL, no writes, no migrations, no SQLite fallback).
Reports PASS (exit 0), FAIL (exit 1), or BLOCKED (exit 2) cleanly as JSON.
Never prints MYSQL_PASSWORD or other secrets.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

EXPECTED_OPERATIONAL_TABLES: tuple[str, ...] = (
    "renewal_confirmation_deliveries",
    "renewal_verification_cases",
    "incoming_renewal_messages",
    "push_delivery_records",
    "push_subscriptions",
    "user_notification_preferences",
    "firebase_user_mappings",
    "email_delivery_records",
    "gmail_oauth_states",
    "gmail_integrations",
    "monitoring_logs",
    "background_jobs",
    "monitoring_runs",
    "scheduler_leases",
    "message_processing_jobs",
    "message_attachments",
    "conversation_logs",
    "conversations",
    "notification_logs",
    "asset_custom_field_values",
    "custom_field_definitions",
    "renewal_events",
    "pending_updates",
    "asset_access_assignments",
    "contact_verification_challenges",
    "authorised_contacts",
    "assets",
    "workbook_guidance",
    "workbook_status_history",
    "workbooks",
    "auth_email_otps",
    "audit_logs",
    "users",
    "system_settings",
)

EXPECTED_EXEMPT_TABLES: tuple[str, ...] = ("schema_migrations",)
EXPECTED_ALL_TABLES: frozenset[str] = frozenset(EXPECTED_OPERATIONAL_TABLES + EXPECTED_EXEMPT_TABLES)

KEY_FOREIGN_KEYS: tuple[tuple[str, str, str], ...] = (
    ("assets", "workbook_id", "workbooks"),
    ("asset_access_assignments", "user_id", "users"),
    ("asset_access_assignments", "asset_id", "assets"),
    ("conversations", "user_id", "users"),
    ("conversation_logs", "conversation_id", "conversations"),
    ("background_jobs", "run_id", "monitoring_runs"),
    ("monitoring_logs", "asset_id", "assets"),
    ("auth_email_otps", "user_id", "users"),
)

EXPECTED_AUTH_EXT_COLUMNS: tuple[str, ...] = (
    "email_verified",
    "account_status",
    "failed_login_attempts",
    "locked_until",
    "session_version",
)

EXPECTED_TECH_SETTING_KEYS: tuple[str, ...] = (
    "workbook_system_state",
    "expiry_warning_threshold_days",
    "retention_days",
    "display_timezone",
    "scheduler_enabled",
    "monitoring_daily_hour_ist",
)


def _load_dotenv_if_available() -> bool:
    try:
        from dotenv import load_dotenv  # type: ignore

        env_file = REPO_ROOT / ".env"
        if env_file.is_file():
            load_dotenv(env_file, override=False)
            return True
    except ImportError:
        pass
    return False


def _disk_migration_checksums(migrations_dir: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not migrations_dir.is_dir():
        return out
    for p in sorted(migrations_dir.glob("*.sql")):
        out[p.name] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def validate_mysql() -> tuple[dict[str, Any], int]:
    dotenv_loaded = _load_dotenv_if_available()
    checks: dict[str, Any] = {
        "dotenv_loaded": dotenv_loaded,
        "secrets_redacted": True,
    }

    backend = (os.environ.get("DATABASE_BACKEND") or os.environ.get("DB_BACKEND") or "").strip().lower()
    if backend != "mysql":
        return (
            {
                "check": "phase_5_1_mysql_validation",
                "status": "BLOCKED",
                "reason": (
                    f"DATABASE_BACKEND is {backend or 'UNSET'!r}. "
                    "Set DATABASE_BACKEND=mysql in .env or environment to validate live MySQL 8."
                ),
                "checks": checks,
            },
            2,
        )

    try:
        import pymysql  # noqa: F401
        from dbutils.pooled_db import PooledDB  # noqa: F401
    except ImportError as exc:
        return (
            {
                "check": "phase_5_1_mysql_validation",
                "status": "BLOCKED",
                "reason": f"Required MySQL driver package missing: {exc}. Run: pip install -r requirements.txt",
                "checks": checks,
            },
            2,
        )

    try:
        from database.config import load_mysql_config
        from database.exceptions import DatabaseConfigurationError
        from database.pool import MySQLConnectionPool
    except Exception as exc:
        return (
            {
                "check": "phase_5_1_mysql_validation",
                "status": "FAIL",
                "reason": f"Failed to import database foundation: {exc}",
                "checks": checks,
            },
            1,
        )

    try:
        cfg = load_mysql_config()
    except DatabaseConfigurationError as exc:
        return (
            {
                "check": "phase_5_1_mysql_validation",
                "status": "BLOCKED",
                "reason": f"MySQL configuration incomplete: {exc}",
                "checks": checks,
            },
            2,
        )

    checks["target"] = {
        "host": cfg.host,
        "port": cfg.port,
        "database": cfg.database,
        "user": cfg.user,
        "charset": cfg.charset,
        "pool_size": cfg.pool_size,
        "pool_max_overflow": cfg.pool_max_overflow,
    }

    pool = None
    failures: list[str] = []
    try:
        pool = MySQLConnectionPool(cfg)
        pool.initialize()
        with pool.connection() as conn:
            with conn.cursor() as cur:
                # 1. Basic connectivity & server version
                cur.execute("SELECT VERSION() AS version, @@character_set_database AS charset, @@collation_database AS collation")
                row = cur.fetchone()
                version_str = str(row["version"])
                db_charset = str(row["charset"])
                db_collation = str(row["collation"])
                major_part = version_str.split(".", 1)[0]
                is_mysql_8_plus = major_part.isdigit() and int(major_part) >= 8
                checks["server"] = {
                    "version": version_str,
                    "is_version_8_plus": is_mysql_8_plus,
                    "database_charset": db_charset,
                    "database_collation": db_collation,
                }
                if not is_mysql_8_plus:
                    failures.append(f"Expected MySQL 8+, found {version_str}")
                if db_charset.lower() != "utf8mb4":
                    failures.append(f"Expected database charset utf8mb4, found {db_charset}")

                # 2. Tables present (34 operational + schema_migrations)
                cur.execute(
                    "SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s",
                    (cfg.database,),
                )
                present_tables = {str(r["TABLE_NAME"]) for r in cur.fetchall()}
                missing_tables = sorted(EXPECTED_ALL_TABLES - present_tables)
                checks["tables"] = {
                    "expected_count": len(EXPECTED_ALL_TABLES),
                    "present_count": len(present_tables),
                    "missing_tables": missing_tables,
                }
                if missing_tables:
                    failures.append(f"Missing {len(missing_tables)} expected table(s)")

                # 3. Migration checksums
                disk_sums = _disk_migration_checksums(REPO_ROOT / "database" / "migrations")
                mig_status: list[dict[str, Any]] = []
                if "schema_migrations" in present_tables:
                    cur.execute("SELECT filename, checksum, applied_at FROM schema_migrations ORDER BY filename")
                    applied_rows = {str(r["filename"]): str(r["checksum"]) for r in cur.fetchall()}
                    for fname, expected_sum in disk_sums.items():
                        applied_sum = applied_rows.get(fname)
                        if applied_sum is None:
                            mig_status.append({"file": fname, "status": "NOT_APPLIED"})
                            failures.append(f"Migration not applied: {fname}")
                        elif applied_sum != expected_sum:
                            mig_status.append({"file": fname, "status": "CHECKSUM_MISMATCH"})
                            failures.append(f"Migration checksum mismatch: {fname}")
                        else:
                            mig_status.append({"file": fname, "status": "PASS"})
                else:
                    failures.append("schema_migrations table missing")
                checks["migrations"] = {"disk_count": len(disk_sums), "files": mig_status}

                # 4. Key foreign keys
                cur.execute(
                    """
                    SELECT TABLE_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME
                    FROM information_schema.KEY_COLUMN_USAGE
                    WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_NAME IS NOT NULL
                    """,
                    (cfg.database,),
                )
                fk_set = {
                    (str(r["TABLE_NAME"]), str(r["COLUMN_NAME"]), str(r["REFERENCED_TABLE_NAME"]))
                    for r in cur.fetchall()
                }
                missing_fks = [list(fk) for fk in KEY_FOREIGN_KEYS if fk not in fk_set]
                checks["foreign_keys"] = {
                    "total_found": len(fk_set),
                    "checked_key_fks": len(KEY_FOREIGN_KEYS),
                    "missing_key_fks": missing_fks,
                }
                if missing_fks:
                    failures.append(f"Missing {len(missing_fks)} key foreign key constraint(s)")

                # 5. Auth extension columns on users (when enabled)
                cur.execute(
                    "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = 'users'",
                    (cfg.database,),
                )
                user_cols = {str(r["COLUMN_NAME"]) for r in cur.fetchall()}
                missing_auth_cols = [c for c in EXPECTED_AUTH_EXT_COLUMNS if c not in user_cols]
                auth_ext_flag = os.environ.get("MYSQL_AUTH_EXTENSIONS_ENABLED", "false").strip().lower() == "true"
                checks["auth_extensions"] = {
                    "env_flag_enabled": auth_ext_flag,
                    "missing_columns": missing_auth_cols,
                }
                if auth_ext_flag and missing_auth_cols:
                    failures.append(f"MYSQL_AUTH_EXTENSIONS_ENABLED=true but missing users columns: {missing_auth_cols}")

                # 6. Index count sanity
                cur.execute(
                    "SELECT COUNT(DISTINCT TABLE_NAME, INDEX_NAME) AS idx_count FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = %s",
                    (cfg.database,),
                )
                idx_count = int(cur.fetchone()["idx_count"])
                checks["indexes"] = {"total_indexes": idx_count}

                # 7. Technical system_settings keys present (names only, no secret values)
                if "system_settings" in present_tables:
                    cur.execute("SELECT setting_key FROM system_settings")
                    found_keys = {str(r["setting_key"]) for r in cur.fetchall()}
                    present_tech = sorted(k for k in EXPECTED_TECH_SETTING_KEYS if k in found_keys)
                    checks["system_settings"] = {
                        "total_rows": len(found_keys),
                        "technical_keys_present": present_tech,
                    }

        checks["pool_status"] = pool.get_status() if hasattr(pool, "get_status") else {"initialized": True}
        status = "PASS" if not failures else "FAIL"
        return (
            {
                "check": "phase_5_1_mysql_validation",
                "status": status,
                "failures": failures,
                "checks": checks,
            },
            0 if not failures else 1,
        )
    except Exception as exc:
        return (
            {
                "check": "phase_5_1_mysql_validation",
                "status": "BLOCKED",
                "reason": f"Could not connect or query live MySQL 8 instance: {exc}",
                "checks": checks,
            },
            2,
        )
    finally:
        if pool is not None:
            try:
                pool.close()
            except Exception:
                pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Non-destructive Phase 5.1 MySQL 8 validation script.")
    parser.parse_args()
    report, code = validate_mysql()
    print(json.dumps(report, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
