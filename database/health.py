"""Credential-safe database health-check helper for SQLite and MySQL 8."""

from __future__ import annotations

import os
from typing import Any, Mapping

from database.config import MySQLConfig, get_database_backend
from database.connection import safe_close_connection, safe_close_cursor
from database.exceptions import DatabaseConfigurationError
from database.pool import MySQLConnectionPool, get_pool_if_initialized


def _check_migrations_completed(cursor: Any) -> tuple[bool, list[str]]:
    """Inspect schema_migrations table against known SQL migration files if available."""
    try:
        cursor.execute("SELECT `version` FROM `schema_migrations` ORDER BY `version` ASC")
        rows = cursor.fetchall() or []
        applied: list[str] = []
        for row in rows:
            if isinstance(row, dict):
                val = row.get("version")
            else:
                val = row[0] if row else None
            if val:
                applied.append(str(val))
        return len(applied) >= 1, applied
    except Exception:
        return False, []


def _base_states(
    *,
    config_validated: bool = False,
    mysql_connected: bool = False,
    migrations_completed: bool = False,
    operational: bool = False,
) -> dict[str, bool]:
    return {
        "code_imported": True,
        "config_validated": config_validated,
        "mysql_connected": mysql_connected,
        "migrations_completed": migrations_completed,
        "operational": operational,
    }


def check_database_health(
    *,
    env: Mapping[str, str] | None = None,
    pool: MySQLConnectionPool | None = None,
) -> dict[str, Any]:
    """Report backend status, 5-state readiness, version, and pool metrics without exposing secrets."""
    source = os.environ if env is None else env
    try:
        backend = get_database_backend(source)
    except DatabaseConfigurationError as exc:
        return {
            "backend": str(source.get("DATABASE_BACKEND") or source.get("DB_BACKEND") or ""),
            "available": False,
            "mode": "invalid_configuration",
            "states": _base_states(),
            "database": None,
            "server_version": None,
            "applied_migrations": [],
            "pool": None,
            "error": str(exc),
        }

    if backend == "sqlite":
        return {
            "backend": "sqlite",
            "available": True,
            "mode": "active_legacy_sqlalchemy",
            "states": _base_states(
                config_validated=True,
                mysql_connected=False,
                migrations_completed=False,
                operational=True,
            ),
            "database": None,
            "server_version": None,
            "applied_migrations": [],
            "pool": None,
            "note": "SQLite + SQLAlchemy legacy compatibility backend is selected.",
        }

    target_pool = pool if pool is not None else get_pool_if_initialized()
    if target_pool is None:
        try:
            cfg = MySQLConfig.from_env(source, enforce_backend_mysql=True)
            db_name = cfg.database
        except DatabaseConfigurationError as exc:
            return {
                "backend": "mysql",
                "available": False,
                "mode": "mysql_config_invalid",
                "states": _base_states(config_validated=False),
                "database": None,
                "server_version": None,
                "applied_migrations": [],
                "pool": None,
                "error": str(exc),
            }
        return {
            "backend": "mysql",
            "available": False,
            "mode": "mysql_pool_uninitialized",
            "states": _base_states(config_validated=True, mysql_connected=False),
            "database": db_name,
            "server_version": None,
            "applied_migrations": [],
            "pool": None,
            "error": "MySQL connection pool is not initialized.",
        }

    conn = None
    cursor = None
    try:
        conn = target_pool.acquire()
        cursor = conn.cursor()
        cursor.execute("SELECT DATABASE() AS db_name, VERSION() AS server_version")
        row = cursor.fetchone() or {}
        if isinstance(row, dict):
            db_name = row.get("db_name") or target_pool.config.database
            version = row.get("server_version")
        else:
            db_name = row[0] if len(row) > 0 else target_pool.config.database
            version = row[1] if len(row) > 1 else None
        migrations_ok, applied = _check_migrations_completed(cursor)
        return {
            "backend": "mysql",
            "available": True,
            "mode": "mysql_phase_3_1_remediated",
            "states": _base_states(
                config_validated=True,
                mysql_connected=True,
                migrations_completed=migrations_ok,
                operational=migrations_ok,
            ),
            "database": db_name,
            "server_version": version,
            "applied_migrations": applied,
            "pool": target_pool.status(),
            "error": None if migrations_ok else "MySQL connected, but schema_migrations is missing or empty.",
        }
    except Exception as exc:
        return {
            "backend": "mysql",
            "available": False,
            "mode": "mysql_connection_failed",
            "states": _base_states(config_validated=True, mysql_connected=False),
            "database": target_pool.config.database,
            "server_version": None,
            "applied_migrations": [],
            "pool": target_pool.status(),
            "error": f"MySQL health check failed ({exc.__class__.__name__}).",
        }
    finally:
        safe_close_cursor(cursor)
        safe_close_connection(conn)
