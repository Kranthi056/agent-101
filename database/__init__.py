"""PyMySQL + DBUtils + MySQL 8 foundation package (Phase 1 — additive, non-breaking)."""

from database.config import MySQLConfig, SUPPORTED_BACKENDS, get_database_backend
from database.connection import create_connection
from database.exceptions import (
    DatabaseConfigurationError,
    DatabaseConnectionError,
    DatabaseError,
    DatabaseQueryError,
    DatabaseTransactionError,
    MigrationError,
)
from database.health import check_database_health
from database.pool import (
    MySQLConnectionPool,
    close_pool,
    get_pool,
    get_pool_if_initialized,
    init_pool,
)
from database.transaction import (
    commit,
    get_connection,
    get_cursor,
    has_active_transaction,
    rollback,
    transaction,
)

__all__ = [
    "DatabaseConfigurationError",
    "DatabaseConnectionError",
    "DatabaseError",
    "DatabaseQueryError",
    "DatabaseTransactionError",
    "MigrationError",
    "MySQLConfig",
    "MySQLConnectionPool",
    "SUPPORTED_BACKENDS",
    "check_database_health",
    "close_pool",
    "commit",
    "create_connection",
    "get_connection",
    "get_cursor",
    "get_database_backend",
    "get_pool",
    "get_pool_if_initialized",
    "has_active_transaction",
    "init_pool",
    "rollback",
    "transaction",
]
