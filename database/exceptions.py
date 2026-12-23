"""Custom exceptions for the PyMySQL + DBUtils + MySQL 8 foundation layer."""

from __future__ import annotations


class DatabaseError(Exception):
    """Base exception for database foundation errors (never includes credentials)."""


class DatabaseConfigurationError(DatabaseError):
    """Raised when database backend or MySQL environment settings are invalid."""


class DatabaseConnectionError(DatabaseError):
    """Raised when acquiring or opening a PyMySQL connection fails."""


class DatabaseQueryError(DatabaseError):
    """Raised when SQL validation or parameterized query execution fails."""


class DatabaseTransactionError(DatabaseError):
    """Raised when commit, rollback, or savepoint management fails."""


class MigrationError(DatabaseError):
    """Raised when manual MySQL migration planning, validation, or execution fails."""
