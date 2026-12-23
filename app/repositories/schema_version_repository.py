"""Repository for tracking applied manual MySQL migrations and SHA-256 checksums."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.repositories.base_repository import BaseRepository
from database.exceptions import MigrationError

SCHEMA_MIGRATIONS_TABLE = "schema_migrations"

CREATE_SCHEMA_MIGRATIONS_SQL = f"""
CREATE TABLE IF NOT EXISTS `{SCHEMA_MIGRATIONS_TABLE}` (
    `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `version` VARCHAR(64) NOT NULL,
    `filename` VARCHAR(255) NOT NULL,
    `checksum_sha256` CHAR(64) NOT NULL,
    `status` VARCHAR(32) NOT NULL,
    `error_message` VARCHAR(500) NULL,
    `executed_at` DATETIME(6) NOT NULL,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uq_schema_migrations_version` (`version`),
    KEY `ix_schema_migrations_status` (`status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
""".strip()


class SchemaVersionRepository(BaseRepository):
    """Stores and verifies applied MySQL migration versions and checksums."""

    TABLE_NAME = SCHEMA_MIGRATIONS_TABLE
    ALLOWED_TABLES = frozenset({SCHEMA_MIGRATIONS_TABLE})
    ALLOWED_COLUMNS = frozenset(
        {"id", "version", "filename", "checksum_sha256", "status", "error_message", "executed_at"}
    )

    def ensure_tracking_table(self, *, connection: Any | None = None) -> None:
        self.execute(CREATE_SCHEMA_MIGRATIONS_SQL, connection=connection)

    def get_by_version(
        self,
        version: str,
        *,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        sql = (
            f"SELECT `id`, `version`, `filename`, `checksum_sha256`, `status`, "
            f"`error_message`, `executed_at` FROM `{SCHEMA_MIGRATIONS_TABLE}` "
            f"WHERE `version` = %s LIMIT 1"
        )
        return self.fetch_one(sql, (version,), connection=connection)

    def list_all(self, *, connection: Any | None = None) -> list[dict[str, Any]]:
        sql = (
            f"SELECT `id`, `version`, `filename`, `checksum_sha256`, `status`, "
            f"`error_message`, `executed_at` FROM `{SCHEMA_MIGRATIONS_TABLE}` "
            f"ORDER BY `version` ASC"
        )
        return self.fetch_all(sql, connection=connection)

    def verify_checksum(
        self,
        *,
        version: str,
        expected_checksum: str,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        """Return applied record if matching, None if unapplied, or raise on checksum drift."""
        existing = self.get_by_version(version, connection=connection)
        if existing is None:
            return None
        recorded = str(existing.get("checksum_sha256") or "")
        if existing.get("status") == "APPLIED" and recorded != expected_checksum:
            raise MigrationError(
                f"Checksum mismatch for already-applied migration '{version}': "
                f"recorded={recorded[:12]}... current={expected_checksum[:12]}... "
                "Refusing to silently treat a modified migration as applied."
            )
        return existing

    def record_status(
        self,
        *,
        version: str,
        filename: str,
        checksum_sha256: str,
        status: str,
        error_message: str | None = None,
        executed_at: datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        if status not in ("APPLIED", "FAILED"):
            raise MigrationError(f"Invalid migration tracking status: {status!r}.")
        ts = executed_at or datetime.now(timezone.utc)
        if ts.tzinfo is not None:
            ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
        safe_error = (error_message or None)
        if safe_error is not None:
            safe_error = safe_error[:500]

        existing = self.get_by_version(version, connection=connection)
        if existing is not None:
            if existing.get("status") == "APPLIED" and existing.get("checksum_sha256") != checksum_sha256:
                raise MigrationError(
                    f"Cannot overwrite already-applied migration '{version}' with a different checksum."
                )
            sql = (
                f"UPDATE `{SCHEMA_MIGRATIONS_TABLE}` "
                f"SET `filename` = %s, `checksum_sha256` = %s, `status` = %s, "
                f"`error_message` = %s, `executed_at` = %s "
                f"WHERE `version` = %s"
            )
            self.execute(
                sql,
                (filename, checksum_sha256, status, safe_error, ts, version),
                connection=connection,
            )
            return int(existing["id"])

        sql = (
            f"INSERT INTO `{SCHEMA_MIGRATIONS_TABLE}` "
            f"(`version`, `filename`, `checksum_sha256`, `status`, `error_message`, `executed_at`) "
            f"VALUES (%s, %s, %s, %s, %s, %s)"
        )
        return self.execute_insert(
            sql,
            (version, filename, checksum_sha256, status, safe_error, ts),
            connection=connection,
        )
