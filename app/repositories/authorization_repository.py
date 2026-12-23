"""PyMySQL repository for RBAC asset access assignments and authorised contact lookups."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.repositories.base_repository import BaseRepository

ASSET_ACCESS_TABLE = "asset_access_assignments"
AUTHORISED_CONTACTS_TABLE = "authorised_contacts"


def _to_naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


class AuthorizationRepository(BaseRepository):
    """Parameterized MySQL queries replacing ORM lookups in authorization_service."""

    TABLE_NAME = ASSET_ACCESS_TABLE
    ALLOWED_TABLES = frozenset({ASSET_ACCESS_TABLE, AUTHORISED_CONTACTS_TABLE})
    ALLOWED_COLUMNS = frozenset(
        {
            "id",
            "user_id",
            "contact_id",
            "asset_code",
            "access_level",
            "expires_at",
            "retention_status",
            "scheduled_deletion_status",
        }
    )

    def get_permitted_asset_codes_for_user(
        self,
        user_id: int,
        *,
        now: datetime | None = None,
        connection: Any | None = None,
    ) -> set[str]:
        ts = _to_naive_utc(now) or datetime.now(timezone.utc).replace(tzinfo=None)
        sql = (
            f"SELECT `asset_code` FROM `{ASSET_ACCESS_TABLE}` "
            "WHERE `user_id` = %s AND `expires_at` > %s "
            "AND `retention_status` = 'ACTIVE' AND `scheduled_deletion_status` <> 'DELETED'"
        )
        rows = self.fetch_all(sql, (int(user_id), ts), connection=connection)
        return {str(r["asset_code"]) for r in rows if r.get("asset_code")}

    def contact_has_asset_access(
        self,
        contact_id: int,
        asset_code: str,
        *,
        now: datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        ts = _to_naive_utc(now) or datetime.now(timezone.utc).replace(tzinfo=None)
        sql = (
            f"SELECT `id` FROM `{ASSET_ACCESS_TABLE}` "
            "WHERE `contact_id` = %s AND `asset_code` = %s AND `expires_at` > %s "
            "AND `retention_status` = 'ACTIVE' AND `scheduled_deletion_status` <> 'DELETED' "
            "LIMIT 1"
        )
        return (
            self.fetch_one(sql, (int(contact_id), asset_code, ts), connection=connection)
            is not None
        )

    def find_contact_by_email(
        self,
        email: str,
        *,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        clean_email = (email or "").strip().lower()
        if not clean_email:
            return None
        sql = (
            f"SELECT `id`, `contact_name`, `email_address`, `phone_number`, "
            "`email_verified`, `phone_verified`, `email_verified_at`, `phone_verified_at`, "
            "`pending_email`, `pending_phone`, `role`, `asset_scope_mode`, "
            "`email_notifications_enabled`, `is_active`, `expires_at`, "
            f"`retention_status`, `scheduled_deletion_status` FROM `{AUTHORISED_CONTACTS_TABLE}` "
            "WHERE LOWER(`email_address`) = %s LIMIT 1"
        )
        return self.fetch_one(sql, (clean_email,), connection=connection)

    def find_contact_by_phone(
        self,
        phone: str,
        *,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        raw_phone = (phone or "").strip()
        if not raw_phone:
            return None
        compact = raw_phone.replace(" ", "")
        sql = (
            f"SELECT `id`, `contact_name`, `email_address`, `phone_number`, "
            "`email_verified`, `phone_verified`, `email_verified_at`, `phone_verified_at`, "
            "`pending_email`, `pending_phone`, `role`, `asset_scope_mode`, "
            "`email_notifications_enabled`, `is_active`, `expires_at`, "
            f"`retention_status`, `scheduled_deletion_status` FROM `{AUTHORISED_CONTACTS_TABLE}` "
            "WHERE `phone_number` = %s OR REPLACE(`phone_number`, ' ', '') = %s LIMIT 1"
        )
        return self.fetch_one(sql, (raw_phone, compact), connection=connection)
