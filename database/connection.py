"""Direct PyMySQL connection creation helpers (explicit transactions, DictCursor, utf8mb4)."""

from __future__ import annotations

from typing import Any

from database.config import MySQLConfig
from database.exceptions import DatabaseConnectionError


def _import_pymysql():
    try:
        import pymysql
        from pymysql.cursors import DictCursor
    except ImportError as exc:
        raise DatabaseConnectionError(
            "PyMySQL is not installed. Install dependencies with 'pip install -r requirements.txt'."
        ) from exc
    return pymysql, DictCursor


def build_connect_kwargs(config: MySQLConfig) -> dict[str, Any]:
    """Build PyMySQL keyword arguments enforcing utf8mb4, DictCursor, and explicit transactions."""
    _, DictCursor = _import_pymysql()
    return {
        "host": config.host,
        "port": config.port,
        "user": config.user,
        "password": config.password,
        "database": config.database,
        "charset": config.charset,
        "cursorclass": DictCursor,
        "autocommit": False,
        "connect_timeout": config.connect_timeout,
        "read_timeout": config.read_timeout,
        "write_timeout": config.write_timeout,
        "init_command": "SET time_zone = '+00:00', sql_mode = 'STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION'",
    }


def create_connection(config: MySQLConfig) -> Any:
    """Open a single PyMySQL connection with explicit transaction control."""
    pymysql, _ = _import_pymysql()
    kwargs = build_connect_kwargs(config)
    try:
        conn = pymysql.connect(**kwargs)
        conn.autocommit(False)
        return conn
    except Exception as exc:
        # Never leak raw password/DSN details in public error messages
        raise DatabaseConnectionError(
            f"Failed to connect to MySQL database '{config.database}' on {config.host}:{config.port} "
            f"({exc.__class__.__name__})."
        ) from exc


def safe_close_cursor(cursor: Any) -> None:
    """Close a cursor without masking an in-flight exception."""
    if cursor is None:
        return
    try:
        cursor.close()
    except Exception:
        pass


def safe_close_connection(connection: Any) -> None:
    """Close or return a connection to its pool without masking an in-flight exception."""
    if connection is None:
        return
    try:
        connection.close()
    except Exception:
        pass
