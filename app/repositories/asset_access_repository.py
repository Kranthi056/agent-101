"""PyMySQL repository for `asset_access_assignments` (Phase 3 — zero SQLAlchemy imports).

Enforces the XOR ownership constraint `(user_id IS NOT NULL) ^ (contact_id IS NOT NULL)`
in Python before issuing SQL, mirroring `ck_asset_access_exactly_one_subject` in MySQL 8.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from app.repositories.base_repository import BaseRepository
from database.exceptions import DatabaseQueryError

ASSET_ACCESS_TABLE = "asset_access_assignments"
ALLOWED_ACCESS_LEVELS = frozenset({"READ", "SUBMIT", "UPDATE", "APPROVE", "MANAGE"})


def _to_naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def _now_naive_utc(now: dt.datetime | None = None) -> dt.datetime:
    return _to_naive_utc(now) or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def _validate_xor_subject(user_id: int | None, contact_id: int | None) -> None:
    has_user = user_id is not None
    has_contact = contact_id is not None
    if has_user == has_contact:
        raise DatabaseQueryError(
            "Exactly one of user_id or contact_id must be provided (XOR ownership constraint)."
        )


def _validate_access_level(level: str) -> str:
    norm = (level or "READ").strip().upper()
    if norm not in ALLOWED_ACCESS_LEVELS:
        raise DatabaseQueryError(f"Unsupported access_level: {norm}")
    return norm


class AssetAccessRepository(BaseRepository):
    """CRUD and permission lookups for `asset_access_assignments`."""

    TABLE_NAME = ASSET_ACCESS_TABLE
    ALLOWED_TABLES = frozenset({ASSET_ACCESS_TABLE})
    ALLOWED_COLUMNS = frozenset(
        {
            "id",
            "user_id",
            "contact_id",
            "asset_id",
            "asset_code",
            "access_level",
            "granted_by_user_id",
            "created_at",
            "expires_at",
            "retention_status",
            "scheduled_deletion_status",
        }
    )

    def grant_user_access(
        self,
        *,
        user_id: int,
        asset_code: str,
        expires_at: dt.datetime,
        access_level: str = "READ",
        asset_id: int | None = None,
        granted_by_user_id: int | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        _validate_xor_subject(user_id, None)
        code = (asset_code or "").strip()
        if not code:
            raise DatabaseQueryError("asset_code is required.")
        level = _validate_access_level(access_level)
        ts = _now_naive_utc(now)
        exp = _to_naive_utc(expires_at)
        if exp is None:
            raise DatabaseQueryError("expires_at is required.")

        sql = (
            f"INSERT INTO `{ASSET_ACCESS_TABLE}` "
            "(`user_id`, `contact_id`, `asset_id`, `asset_code`, `access_level`, "
            "`granted_by_user_id`, `created_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`) "
            "VALUES (%s, NULL, %s, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED') "
            "ON DUPLICATE KEY UPDATE "
            "`asset_id` = VALUES(`asset_id`), `access_level` = VALUES(`access_level`), "
            "`granted_by_user_id` = VALUES(`granted_by_user_id`), `expires_at` = VALUES(`expires_at`), "
            "`retention_status` = 'ACTIVE', `scheduled_deletion_status` = 'SCHEDULED'"
        )
        return self.execute_insert(
            sql,
            (
                int(user_id),
                int(asset_id) if asset_id is not None else None,
                code,
                level,
                int(granted_by_user_id) if granted_by_user_id is not None else None,
                ts,
                exp,
            ),
            connection=connection,
        )

    def grant_contact_access(
        self,
        *,
        contact_id: int,
        asset_code: str,
        expires_at: dt.datetime,
        access_level: str = "READ",
        asset_id: int | None = None,
        granted_by_user_id: int | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        _validate_xor_subject(None, contact_id)
        code = (asset_code or "").strip()
        if not code:
            raise DatabaseQueryError("asset_code is required.")
        level = _validate_access_level(access_level)
        ts = _now_naive_utc(now)
        exp = _to_naive_utc(expires_at)
        if exp is None:
            raise DatabaseQueryError("expires_at is required.")

        sql = (
            f"INSERT INTO `{ASSET_ACCESS_TABLE}` "
            "(`user_id`, `contact_id`, `asset_id`, `asset_code`, `access_level`, "
            "`granted_by_user_id`, `created_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`) "
            "VALUES (NULL, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED') "
            "ON DUPLICATE KEY UPDATE "
            "`asset_id` = VALUES(`asset_id`), `access_level` = VALUES(`access_level`), "
            "`granted_by_user_id` = VALUES(`granted_by_user_id`), `expires_at` = VALUES(`expires_at`), "
            "`retention_status` = 'ACTIVE', `scheduled_deletion_status` = 'SCHEDULED'"
        )
        return self.execute_insert(
            sql,
            (
                int(contact_id),
                int(asset_id) if asset_id is not None else None,
                code,
                level,
                int(granted_by_user_id) if granted_by_user_id is not None else None,
                ts,
                exp,
            ),
            connection=connection,
        )

    def revoke_user_access(
        self,
        user_id: int,
        asset_code: str,
        *,
        connection: Any | None = None,
    ) -> int:
        sql = f"DELETE FROM `{ASSET_ACCESS_TABLE}` WHERE `user_id` = %s AND `asset_code` = %s"
        return self.execute(sql, (int(user_id), (asset_code or "").strip()), connection=connection)

    def revoke_contact_access(
        self,
        contact_id: int,
        asset_code: str,
        *,
        connection: Any | None = None,
    ) -> int:
        sql = f"DELETE FROM `{ASSET_ACCESS_TABLE}` WHERE `contact_id` = %s AND `asset_code` = %s"
        return self.execute(sql, (int(contact_id), (asset_code or "").strip()), connection=connection)

    def list_user_assignments(
        self,
        user_id: int,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT * FROM `{ASSET_ACCESS_TABLE}` "
            "WHERE `user_id` = %s AND `expires_at` > %s "
            "AND `retention_status` = 'ACTIVE' AND `scheduled_deletion_status` <> 'DELETED' "
            "ORDER BY `asset_code` ASC"
        )
        return self.fetch_all(sql, (int(user_id), ts), connection=connection)

    def list_contact_assignments(
        self,
        contact_id: int,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT * FROM `{ASSET_ACCESS_TABLE}` "
            "WHERE `contact_id` = %s AND `expires_at` > %s "
            "AND `retention_status` = 'ACTIVE' AND `scheduled_deletion_status` <> 'DELETED' "
            "ORDER BY `asset_code` ASC"
        )
        return self.fetch_all(sql, (int(contact_id), ts), connection=connection)

    def user_has_asset_access(
        self,
        user_id: int,
        asset_code: str,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT `id` FROM `{ASSET_ACCESS_TABLE}` "
            "WHERE `user_id` = %s AND `asset_code` = %s AND `expires_at` > %s "
            "AND `retention_status` = 'ACTIVE' AND `scheduled_deletion_status` <> 'DELETED' "
            "LIMIT 1"
        )
        return self.fetch_one(sql, (int(user_id), (asset_code or "").strip(), ts), connection=connection) is not None

    def contact_has_asset_access(
        self,
        contact_id: int,
        asset_code: str,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT `id` FROM `{ASSET_ACCESS_TABLE}` "
            "WHERE `contact_id` = %s AND `asset_code` = %s AND `expires_at` > %s "
            "AND `retention_status` = 'ACTIVE' AND `scheduled_deletion_status` <> 'DELETED' "
            "LIMIT 1"
        )
        return self.fetch_one(sql, (int(contact_id), (asset_code or "").strip(), ts), connection=connection) is not None

    def get_permitted_asset_codes_for_user(
        self,
        user_id: int,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> set[str]:
        rows = self.list_user_assignments(user_id, now=now, connection=connection)
        return {str(r["asset_code"]) for r in rows if r.get("asset_code")}

    def get_permitted_asset_codes_for_contact(
        self,
        contact_id: int,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> set[str]:
        rows = self.list_contact_assignments(contact_id, now=now, connection=connection)
        return {str(r["asset_code"]) for r in rows if r.get("asset_code")}

    def revoke_all_for_user(
        self,
        user_id: int,
        *,
        connection: Any | None = None,
    ) -> int:
        sql = f"DELETE FROM `{ASSET_ACCESS_TABLE}` WHERE `user_id` = %s"
        return self.execute(sql, (int(user_id),), connection=connection)

    def revoke_all_for_contact(
        self,
        contact_id: int,
        *,
        connection: Any | None = None,
    ) -> int:
        sql = f"DELETE FROM `{ASSET_ACCESS_TABLE}` WHERE `contact_id` = %s"
        return self.execute(sql, (int(contact_id),), connection=connection)

    def delete_by_asset(
        self,
        asset_id: int,
        *,
        connection: Any | None = None,
    ) -> int:
        sql = f"DELETE FROM `{ASSET_ACCESS_TABLE}` WHERE `asset_id` = %s"
        return self.execute(sql, (int(asset_id),), connection=connection)
