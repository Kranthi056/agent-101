"""Pure-PyMySQL repository for `firebase_user_mappings` (Phase 4.6).

Zero SQLAlchemy imports. MySQL remains authoritative for identity, roles, and revocation.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from app.repositories.base_repository import BaseRepository
from app.utils.time_utils import ensure_utc, utc_now

FIREBASE_MAPPINGS_TABLE = "firebase_user_mappings"


def _naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def _now_naive(now: dt.datetime | None = None) -> dt.datetime:
    return _naive_utc(ensure_utc(now) or utc_now())  # type: ignore[return-value]


class FirebaseRepository(BaseRepository):
    """Parameterized MySQL operations for `firebase_user_mappings`."""

    TABLE_NAME = FIREBASE_MAPPINGS_TABLE
    ALLOWED_TABLES = frozenset({FIREBASE_MAPPINGS_TABLE})

    def get_by_user_id(self, user_id: int, *, connection: Any | None = None) -> dict[str, Any] | None:
        sql = f"SELECT * FROM `{FIREBASE_MAPPINGS_TABLE}` WHERE `user_id` = %s LIMIT 1"
        return self.fetch_one(sql, (int(user_id),), connection=connection)

    def get_by_firebase_uid(self, firebase_uid: str, *, connection: Any | None = None) -> dict[str, Any] | None:
        sql = f"SELECT * FROM `{FIREBASE_MAPPINGS_TABLE}` WHERE `firebase_uid` = %s LIMIT 1"
        return self.fetch_one(sql, (firebase_uid,), connection=connection)

    def upsert_mapping(
        self,
        *,
        user_id: int,
        firebase_uid: str,
        expires_at: dt.datetime,
        last_token_issued_at: dt.datetime | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive(now)
        issued = _naive_utc(last_token_issued_at) or ts
        exp = _naive_utc(expires_at)
        sql = (
            f"INSERT INTO `{FIREBASE_MAPPINGS_TABLE}` "
            "(`user_id`, `firebase_uid`, `revoked_at`, `last_token_issued_at`, `presence_state`, "
            "`last_seen_at`, `presence_expires_at`, `created_at`, `updated_at`, `expires_at`, "
            "`retention_status`, `scheduled_deletion_status`) "
            "VALUES (%s, %s, NULL, %s, 'OFFLINE', NULL, NULL, %s, %s, %s, 'ACTIVE', 'SCHEDULED') "
            "ON DUPLICATE KEY UPDATE "
            "`firebase_uid` = VALUES(`firebase_uid`), "
            "`revoked_at` = NULL, "
            "`last_token_issued_at` = VALUES(`last_token_issued_at`), "
            "`updated_at` = VALUES(`updated_at`), "
            "`expires_at` = VALUES(`expires_at`), "
            "`retention_status` = 'ACTIVE', "
            "`scheduled_deletion_status` = 'SCHEDULED'"
        )
        return self.execute_insert(sql, (int(user_id), firebase_uid, issued, ts, ts, exp), connection=connection)

    def mark_revoked(self, user_id: int, *, now: dt.datetime | None = None, connection: Any | None = None) -> int:
        ts = _now_naive(now)
        sql = (
            f"UPDATE `{FIREBASE_MAPPINGS_TABLE}` SET "
            "`revoked_at` = %s, `presence_state` = 'OFFLINE', `presence_expires_at` = NULL, `updated_at` = %s "
            "WHERE `user_id` = %s"
        )
        return self.execute(sql, (ts, ts, int(user_id)), connection=connection)

    def update_presence(
        self,
        *,
        user_id: int,
        presence_state: str,
        presence_expires_at: dt.datetime | None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive(now)
        exp = _naive_utc(presence_expires_at) if presence_state != "OFFLINE" else None
        sql = (
            f"UPDATE `{FIREBASE_MAPPINGS_TABLE}` SET "
            "`presence_state` = %s, `last_seen_at` = %s, `presence_expires_at` = %s, `updated_at` = %s "
            "WHERE `user_id` = %s"
        )
        return self.execute(sql, (presence_state, ts, exp, ts, int(user_id)), connection=connection)

    def expire_stale_presence(self, *, now: dt.datetime | None = None, connection: Any | None = None) -> int:
        ts = _now_naive(now)
        sql = (
            f"UPDATE `{FIREBASE_MAPPINGS_TABLE}` SET "
            "`presence_state` = 'OFFLINE', `presence_expires_at` = NULL, `updated_at` = %s "
            "WHERE `presence_state` IN ('ONLINE', 'AWAY') "
            "AND (`presence_expires_at` IS NULL OR `presence_expires_at` <= %s)"
        )
        return self.execute(sql, (ts, ts), connection=connection)

    def count_active_presence(self, *, now: dt.datetime | None = None, connection: Any | None = None) -> int:
        ts = _now_naive(now)
        sql = (
            f"SELECT COUNT(*) AS `cnt` FROM `{FIREBASE_MAPPINGS_TABLE}` "
            "WHERE `presence_state` IN ('ONLINE', 'AWAY') "
            "AND `presence_expires_at` > %s AND `revoked_at` IS NULL "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE'"
        )
        row = self.fetch_one(sql, (ts, ts), connection=connection)
        return int((row or {}).get("cnt") or 0)
