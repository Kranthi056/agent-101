"""Validated environment-based MySQL 8 configuration (zero credential exposure)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Mapping

from database.exceptions import DatabaseConfigurationError

SUPPORTED_BACKENDS = frozenset({"sqlite", "mysql"})
ALLOWED_CHARSETS = frozenset({"utf8mb4"})
_SAFE_DB_IDENTIFIER = re.compile(r"^[A-Za-z0-9_$-]{1,64}$")
_SAFE_HOSTNAME = re.compile(r"^[A-Za-z0-9._:-]{1,255}$")


def _parse_int(
    env: Mapping[str, str],
    key: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    raw = str(env.get(key, "")).strip()
    if raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise DatabaseConfigurationError(
            f"Configuration '{key}' must be an integer between {minimum} and {maximum}."
        ) from exc
    if value < minimum or value > maximum:
        raise DatabaseConfigurationError(
            f"Configuration '{key}' ({value}) must be between {minimum} and {maximum}."
        )
    return value


REQUIRED_MYSQL_ENV_VARS: tuple[str, ...] = (
    "MYSQL_HOST",
    "MYSQL_DATABASE",
    "MYSQL_USER",
)


def _raw_backend_value(source: Mapping[str, str]) -> str:
    """Read DATABASE_BACKEND (primary) or DB_BACKEND (compatibility alias)."""
    primary = str(source.get("DATABASE_BACKEND", "")).strip()
    if primary:
        return primary.lower()
    alias = str(source.get("DB_BACKEND", "")).strip()
    if alias:
        return alias.lower()
    return "sqlite"


def get_database_backend(env: Mapping[str, str] | None = None) -> str:
    """Return validated DATABASE_BACKEND (accepting DB_BACKEND alias; default 'sqlite')."""
    source = os.environ if env is None else env
    backend = _raw_backend_value(source)
    if backend not in SUPPORTED_BACKENDS:
        raise DatabaseConfigurationError(
            f"Unsupported database backend '{backend}'. Expected one of: sqlite, mysql "
            "(set via DATABASE_BACKEND or DB_BACKEND)."
        )
    return backend


def get_missing_mysql_env_vars(
    env: Mapping[str, str] | None = None,
    *,
    require_password: bool = False,
) -> list[str]:
    """Return missing required MySQL environment variable names without revealing values."""
    source = os.environ if env is None else env
    missing = [key for key in REQUIRED_MYSQL_ENV_VARS if not str(source.get(key, "")).strip()]
    if require_password and not str(source.get("MYSQL_PASSWORD", "")):
        missing.append("MYSQL_PASSWORD")
    return missing


@dataclass(frozen=True)
class MySQLConfig:
    """Immutable validated MySQL 8 connection and pool configuration."""

    host: str
    port: int
    database: str
    user: str
    password: str = field(repr=False)
    charset: str = "utf8mb4"
    connect_timeout: int = 10
    read_timeout: int = 30
    write_timeout: int = 30
    pool_size: int = 5
    pool_max_overflow: int = 5
    pool_timeout: int = 30
    pool_recycle: int = 1800
    backend: str = "mysql"

    @property
    def max_connections(self) -> int:
        """Hard upper bound enforced across the DBUtils pool + semaphore gate."""
        return self.pool_size + self.pool_max_overflow

    def sanitized_summary(self) -> dict[str, str | int]:
        """Return diagnostic configuration summary without credentials."""
        return {
            "backend": self.backend,
            "host": self.host,
            "port": self.port,
            "database": self.database,
            "user": self.user,
            "password": "***" if self.password else "(empty)",
            "charset": self.charset,
            "connect_timeout": self.connect_timeout,
            "read_timeout": self.read_timeout,
            "write_timeout": self.write_timeout,
            "pool_size": self.pool_size,
            "pool_max_overflow": self.pool_max_overflow,
            "max_connections": self.max_connections,
            "pool_timeout": self.pool_timeout,
            "pool_recycle": self.pool_recycle,
        }

    def __repr__(self) -> str:
        return (
            f"MySQLConfig(backend={self.backend!r}, host={self.host!r}, port={self.port!r}, "
            f"database={self.database!r}, user={self.user!r}, password='***', "
            f"charset={self.charset!r}, pool_size={self.pool_size!r}, "
            f"pool_max_overflow={self.pool_max_overflow!r})"
        )

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        require_password: bool = False,
        enforce_backend_mysql: bool = True,
    ) -> MySQLConfig:
        """Load and validate MySQL configuration from environment mapping.

        Never falls back to SQLite when MySQL is requested and variables are missing.
        """
        source = os.environ if env is None else env
        backend = get_database_backend(source)

        if enforce_backend_mysql and backend != "mysql":
            raise DatabaseConfigurationError(
                f"MySQL connection layer requires DATABASE_BACKEND=mysql (got '{backend}')."
            )

        # Explicitly reject SQLite URLs when MySQL backend is requested
        raw_db_url = str(source.get("DATABASE_URL", "")).strip().lower()
        raw_sa_url = str(source.get("SQLALCHEMY_DATABASE_URI", "")).strip().lower()
        if enforce_backend_mysql and backend == "mysql":
            if raw_db_url.startswith("sqlite:"):
                raise DatabaseConfigurationError(
                    "DATABASE_URL points to SQLite, which is rejected when DATABASE_BACKEND=mysql. "
                    "Remove DATABASE_URL or configure a MySQL backend explicitly."
                )
            if raw_sa_url.startswith("sqlite:"):
                raise DatabaseConfigurationError(
                    "SQLALCHEMY_DATABASE_URI points to SQLite, which is rejected when "
                    "DATABASE_BACKEND=mysql."
                )

        missing = get_missing_mysql_env_vars(source, require_password=require_password)
        if missing:
            raise DatabaseConfigurationError(
                "Missing required MySQL environment variable(s): "
                f"{', '.join(missing)}. Automatic fallback to SQLite is disabled when "
                "DATABASE_BACKEND=mysql."
            )

        host = str(source.get("MYSQL_HOST", "")).strip()
        if not _SAFE_HOSTNAME.match(host):
            raise DatabaseConfigurationError(
                "Configuration 'MYSQL_HOST' must be a valid hostname or IP address."
            )

        port = _parse_int(source, "MYSQL_PORT", 3306, minimum=1, maximum=65535)

        database = str(source.get("MYSQL_DATABASE", "")).strip()
        if not _SAFE_DB_IDENTIFIER.match(database):
            raise DatabaseConfigurationError(
                "Configuration 'MYSQL_DATABASE' must be a valid MySQL database name."
            )

        user = str(source.get("MYSQL_USER", "")).strip()
        password = str(source.get("MYSQL_PASSWORD", ""))

        charset = str(source.get("MYSQL_CHARSET", "utf8mb4")).strip().lower() or "utf8mb4"
        if charset not in ALLOWED_CHARSETS:
            raise DatabaseConfigurationError(
                f"Unsupported MYSQL_CHARSET '{charset}'. Only 'utf8mb4' is supported."
            )

        connect_timeout = _parse_int(source, "MYSQL_CONNECT_TIMEOUT", 10, minimum=1, maximum=120)
        read_timeout = _parse_int(source, "MYSQL_READ_TIMEOUT", 30, minimum=1, maximum=300)
        write_timeout = _parse_int(source, "MYSQL_WRITE_TIMEOUT", 30, minimum=1, maximum=300)
        pool_size = _parse_int(source, "MYSQL_POOL_SIZE", 5, minimum=1, maximum=100)
        pool_max_overflow = _parse_int(source, "MYSQL_POOL_MAX_OVERFLOW", 5, minimum=0, maximum=100)
        pool_timeout = _parse_int(source, "MYSQL_POOL_TIMEOUT", 30, minimum=1, maximum=300)
        pool_recycle = _parse_int(source, "MYSQL_POOL_RECYCLE", 1800, minimum=30, maximum=86400)

        return cls(
            host=host,
            port=port,
            database=database,
            user=user,
            password=password,
            charset=charset,
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            write_timeout=write_timeout,
            pool_size=pool_size,
            pool_max_overflow=pool_max_overflow,
            pool_timeout=pool_timeout,
            pool_recycle=pool_recycle,
            backend="mysql",
        )


def is_mysql_auth_extensions_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True when migration 004 auth/OTP columns are enabled in the runtime."""
    source = os.environ if env is None else env
    raw = str(source.get("MYSQL_AUTH_EXTENSIONS_ENABLED", "false")).strip().lower()
    return raw in {"1", "true", "yes", "on"}
