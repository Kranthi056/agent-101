"""Pure-PyMySQL repository for `authorised_contacts` and `contact_verification_challenges`.

Phase 4.8.1 — zero SQLAlchemy imports.
Enforces strict 10-day retention filtering, parameterized `%s` SQL, column allowlists,
and atomic conditional locks/claims for contact verification and replacement workflows.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Mapping

from app.repositories.base_repository import BaseRepository
from database.exceptions import DatabaseQueryError

CONTACTS_TABLE = "authorised_contacts"
CHALLENGES_TABLE = "contact_verification_challenges"

CONTACT_INSERTABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "contact_name",
        "email_address",
        "phone_number",
        "email_verified",
        "phone_verified",
        "email_verified_at",
        "phone_verified_at",
        "pending_email",
        "pending_phone",
        "role",
        "asset_scope_mode",
        "email_notifications_enabled",
        "is_active",
        "verified_at",
        "created_at",
        "updated_at",
        "expires_at",
        "retention_status",
        "scheduled_deletion_status",
    }
)

CONTACT_UPDATABLE_COLUMNS: frozenset[str] = CONTACT_INSERTABLE_COLUMNS - {"created_at"}


def _to_naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def _now_naive_utc(now: dt.datetime | None = None) -> dt.datetime:
    return _to_naive_utc(now) or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def is_email_verified_authoritative(contact: Mapping[str, Any]) -> bool:
    return bool(
        contact.get("email_address")
        and bool(contact.get("email_verified", False))
        and contact.get("email_verified_at") is not None
    )


def is_phone_verified_authoritative(contact: Mapping[str, Any]) -> bool:
    return bool(
        contact.get("phone_number")
        and bool(contact.get("phone_verified", False))
        and contact.get("phone_verified_at") is not None
    )


def serialize_contact_dict(
    row: Mapping[str, Any],
    *,
    assigned_assets: list[str] | None = None,
) -> dict[str, Any]:
    """Serialize an `authorised_contacts` row matching the legacy `AuthorisedContact.to_dict()` contract."""
    email_verified = is_email_verified_authoritative(row)
    phone_verified = is_phone_verified_authoritative(row)
    verified_channels: list[str] = []
    if email_verified:
        verified_channels.append("EMAIL")
    if phone_verified:
        verified_channels.append("PHONE")

    def _iso(val: Any) -> str | None:
        if val is None:
            return None
        if isinstance(val, (dt.datetime, dt.date)):
            return val.isoformat()
        return str(val)

    return {
        "id": int(row["id"]),
        "contact_name": row.get("contact_name"),
        "email_address": row.get("email_address"),
        "phone_number": row.get("phone_number"),
        "email_verified": email_verified,
        "phone_verified": phone_verified,
        "email_verified_at": _iso(row.get("email_verified_at")),
        "phone_verified_at": _iso(row.get("phone_verified_at")),
        "pending_email": row.get("pending_email"),
        "pending_phone": row.get("pending_phone"),
        "verified_channels": verified_channels,
        "is_verified": bool(verified_channels),
        "role": row.get("role"),
        "asset_scope_mode": row.get("asset_scope_mode") or "ASSIGNED_ONLY",
        "email_notifications_enabled": bool(row.get("email_notifications_enabled", False)),
        "is_active": bool(row.get("is_active", True)),
        "assigned_assets": list(assigned_assets or []),
        "verified_at": _iso(row.get("verified_at")),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
        "expires_at": _iso(row.get("expires_at")),
    }


def serialize_challenge_safe_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    """Serialize a challenge row without exposing salt or token hash."""

    def _iso(val: Any) -> str | None:
        if val is None:
            return None
        if isinstance(val, (dt.datetime, dt.date)):
            return val.isoformat()
        return str(val)

    return {
        "id": int(row["id"]),
        "contact_id": int(row["contact_id"]),
        "channel": row.get("channel"),
        "purpose": row.get("purpose") or "VERIFY",
        "target_identity": row.get("target_identity"),
        "attempt_count": int(row.get("attempt_count") or 0),
        "max_attempts": int(row.get("max_attempts") or 5),
        "is_used": bool(row.get("is_used", False)),
        "is_invalidated": bool(row.get("is_invalidated", False)),
        "delivery_status": row.get("delivery_status") or "NOT_CONFIGURED",
        "challenge_expires_at": _iso(row.get("challenge_expires_at")),
        "used_at": _iso(row.get("used_at")),
        "created_at": _iso(row.get("created_at")),
    }


class ContactRepository(BaseRepository):
    """Parameterized MySQL queries for authorised contacts and verification challenges."""

    TABLE_NAME = CONTACTS_TABLE
    ALLOWED_TABLES = frozenset({CONTACTS_TABLE, CHALLENGES_TABLE})
    ALLOWED_COLUMNS = CONTACT_INSERTABLE_COLUMNS | {"id"}

    # ------------------------------------------------------------------
    # Authorised Contacts
    # ------------------------------------------------------------------
    def list_active(
        self,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT * FROM `{CONTACTS_TABLE}` "
            "WHERE `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' "
            "ORDER BY `created_at` DESC, `id` DESC"
        )
        return self.fetch_all(sql, (ts,), connection=connection)

    def find_by_id(
        self,
        contact_id: int,
        *,
        include_expired: bool = False,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        clauses = ["`id` = %s"]
        params: list[Any] = [int(contact_id)]
        if not include_expired:
            clauses.append(
                "`expires_at` > %s AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED'"
            )
            params.append(_now_naive_utc(now))
        sql = f"SELECT * FROM `{CONTACTS_TABLE}` WHERE {' AND '.join(clauses)} LIMIT 1"
        return self.fetch_one(sql, tuple(params), connection=connection)

    def find_by_email(
        self,
        email: str,
        *,
        exclude_id: int | None = None,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        clean = (email or "").strip().lower()
        if not clean:
            return None
        clauses = ["LOWER(`email_address`) = %s"]
        params: list[Any] = [clean]
        if exclude_id is not None:
            clauses.append("`id` <> %s")
            params.append(int(exclude_id))
        sql = f"SELECT * FROM `{CONTACTS_TABLE}` WHERE {' AND '.join(clauses)} LIMIT 1"
        return self.fetch_one(sql, tuple(params), connection=connection)

    def find_by_phone(
        self,
        phone: str,
        *,
        exclude_id: int | None = None,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        raw = (phone or "").strip()
        if not raw:
            return None
        compact = raw.replace(" ", "")
        clauses = ["(`phone_number` = %s OR REPLACE(`phone_number`, ' ', '') = %s)"]
        params: list[Any] = [raw, compact]
        if exclude_id is not None:
            clauses.append("`id` <> %s")
            params.append(int(exclude_id))
        sql = f"SELECT * FROM `{CONTACTS_TABLE}` WHERE {' AND '.join(clauses)} LIMIT 1"
        return self.fetch_one(sql, tuple(params), connection=connection)

    def create_contact(
        self,
        data: Mapping[str, Any],
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        payload: dict[str, Any] = {}
        for col, val in data.items():
            if col not in CONTACT_INSERTABLE_COLUMNS:
                raise DatabaseQueryError(f"Unsupported authorised_contacts column: {col}")
            if col in {"email_verified_at", "phone_verified_at", "verified_at", "created_at", "updated_at", "expires_at"}:
                payload[col] = _to_naive_utc(val) if isinstance(val, dt.datetime) else val
            elif col in {"email_verified", "phone_verified", "email_notifications_enabled", "is_active"}:
                payload[col] = 1 if val else 0
            else:
                payload[col] = val

        if not payload.get("contact_name"):
            raise DatabaseQueryError("contact_name is required.")
        if not payload.get("expires_at"):
            raise DatabaseQueryError("expires_at is required.")

        payload.setdefault("role", "NOTIFY_ONLY")
        payload.setdefault("asset_scope_mode", "ASSIGNED_ONLY")
        payload.setdefault("email_verified", 0)
        payload.setdefault("phone_verified", 0)
        payload.setdefault("email_notifications_enabled", 0)
        payload.setdefault("is_active", 1)
        payload.setdefault("created_at", ts)
        payload.setdefault("updated_at", ts)
        payload.setdefault("retention_status", "ACTIVE")
        payload.setdefault("scheduled_deletion_status", "SCHEDULED")

        cols = list(payload.keys())
        col_sql = ", ".join(self.quote_column(c) for c in cols)
        ph_sql = ", ".join(["%s"] * len(cols))
        sql = f"INSERT INTO `{CONTACTS_TABLE}` ({col_sql}) VALUES ({ph_sql})"
        return self.execute_insert(sql, tuple(payload[c] for c in cols), connection=connection)

    def update_contact(
        self,
        contact_id: int,
        updates: Mapping[str, Any],
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        if not updates:
            return 0
        ts = _now_naive_utc(now)
        set_parts: list[str] = []
        params: list[Any] = []
        for col, val in updates.items():
            if col not in CONTACT_UPDATABLE_COLUMNS:
                raise DatabaseQueryError(f"Unsupported authorised_contacts update column: {col}")
            set_parts.append(f"{self.quote_column(col)} = %s")
            if col in {"email_verified_at", "phone_verified_at", "verified_at", "updated_at", "expires_at"}:
                params.append(_to_naive_utc(val) if isinstance(val, dt.datetime) else val)
            elif col in {"email_verified", "phone_verified", "email_notifications_enabled", "is_active"}:
                params.append(1 if val else 0)
            else:
                params.append(val)
        if "updated_at" not in updates:
            set_parts.append("`updated_at` = %s")
            params.append(ts)
        params.append(int(contact_id))
        sql = f"UPDATE `{CONTACTS_TABLE}` SET {', '.join(set_parts)} WHERE `id` = %s"
        return self.execute(sql, tuple(params), connection=connection)

    def atomic_lock_active_contact(
        self,
        contact_id: int,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        sql = (
            f"UPDATE `{CONTACTS_TABLE}` SET `updated_at` = %s "
            "WHERE `id` = %s AND `is_active` = 1 AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' AND `expires_at` > %s"
        )
        return self.execute(sql, (ts, int(contact_id), ts), connection=connection)

    # ------------------------------------------------------------------
    # Verification Challenges
    # ------------------------------------------------------------------
    def list_challenges_for_contact(
        self,
        contact_id: int,
        *,
        limit: int = 10,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        cap = max(1, min(int(limit), 100))
        sql = (
            f"SELECT * FROM `{CHALLENGES_TABLE}` "
            "WHERE `contact_id` = %s AND `expires_at` > %s "
            "AND `retention_status` = 'ACTIVE' AND `scheduled_deletion_status` <> 'DELETED' "
            "ORDER BY `created_at` DESC, `id` DESC LIMIT %s"
        )
        return self.fetch_all(sql, (int(contact_id), ts, cap), connection=connection)

    def find_latest_challenge(
        self,
        contact_id: int,
        channel: str,
        *,
        active_only: bool = False,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        clauses = ["`contact_id` = %s", "`channel` = %s"]
        params: list[Any] = [int(contact_id), str(channel).upper()]
        if active_only:
            clauses.append("`is_used` = 0 AND `is_invalidated` = 0 AND `expires_at` > %s AND `retention_status` = 'ACTIVE'")
            params.append(_now_naive_utc(now))
        sql = (
            f"SELECT * FROM `{CHALLENGES_TABLE}` WHERE {' AND '.join(clauses)} "
            "ORDER BY `created_at` DESC, `id` DESC LIMIT 1"
        )
        return self.fetch_one(sql, tuple(params), connection=connection)

    def count_recent_challenges(
        self,
        contact_id: int,
        channel: str,
        *,
        since: dt.datetime,
        connection: Any | None = None,
    ) -> int:
        sql = (
            f"SELECT COUNT(*) AS `cnt` FROM `{CHALLENGES_TABLE}` "
            "WHERE `contact_id` = %s AND `channel` = %s AND `created_at` >= %s"
        )
        row = self.fetch_one(sql, (int(contact_id), str(channel).upper(), _to_naive_utc(since)), connection=connection)
        return int(row["cnt"]) if row and row.get("cnt") is not None else 0

    def list_open_email_challenges(
        self,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT * FROM `{CHALLENGES_TABLE}` "
            "WHERE `channel` = 'EMAIL' AND `is_used` = 0 AND `is_invalidated` = 0 "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' "
            "ORDER BY `created_at` DESC, `id` DESC"
        )
        return self.fetch_all(sql, (ts,), connection=connection)

    def create_challenge(
        self,
        *,
        contact_id: int,
        channel: str,
        purpose: str,
        target_identity: str,
        token_salt: str,
        token_hash: str,
        max_attempts: int,
        delivery_status: str,
        challenge_expires_at: dt.datetime,
        expires_at: dt.datetime,
        created_by_user_id: int | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        sql = (
            f"INSERT INTO `{CHALLENGES_TABLE}` "
            "(`contact_id`, `channel`, `purpose`, `target_identity`, `token_salt`, `token_hash`, "
            "`attempt_count`, `max_attempts`, `is_used`, `is_invalidated`, `delivery_status`, "
            "`challenge_expires_at`, `created_by_user_id`, `created_at`, `expires_at`, "
            "`retention_status`, `scheduled_deletion_status`) "
            "VALUES (%s, %s, %s, %s, %s, %s, 0, %s, 0, 0, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED')"
        )
        return self.execute_insert(
            sql,
            (
                int(contact_id),
                str(channel).upper()[:16],
                str(purpose or "VERIFY").upper()[:16],
                str(target_identity)[:255],
                str(token_salt)[:64],
                str(token_hash)[:128],
                int(max_attempts),
                str(delivery_status or "NOT_CONFIGURED")[:32],
                _to_naive_utc(challenge_expires_at),
                int(created_by_user_id) if created_by_user_id is not None else None,
                ts,
                _to_naive_utc(expires_at),
            ),
            connection=connection,
        )

    def find_challenge_by_id(
        self,
        challenge_id: int,
        *,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        return self.fetch_one(
            f"SELECT * FROM `{CHALLENGES_TABLE}` WHERE `id` = %s LIMIT 1",
            (int(challenge_id),),
            connection=connection,
        )

    def invalidate_open_challenges(
        self,
        contact_id: int,
        *,
        channel: str | None = None,
        connection: Any | None = None,
    ) -> int:
        clauses = ["`contact_id` = %s", "`is_used` = 0", "`is_invalidated` = 0"]
        params: list[Any] = [int(contact_id)]
        if channel:
            clauses.append("`channel` = %s")
            params.append(str(channel).upper())
        sql = f"UPDATE `{CHALLENGES_TABLE}` SET `is_invalidated` = 1 WHERE {' AND '.join(clauses)}"
        return self.execute(sql, tuple(params), connection=connection)

    def invalidate_challenge(
        self,
        challenge_id: int,
        *,
        connection: Any | None = None,
    ) -> int:
        sql = f"UPDATE `{CHALLENGES_TABLE}` SET `is_invalidated` = 1 WHERE `id` = %s AND `is_used` = 0"
        return self.execute(sql, (int(challenge_id),), connection=connection)

    def atomic_claim_challenge_used(
        self,
        challenge_id: int,
        *,
        check_attempts: bool = False,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        clauses = [
            "`id` = %s",
            "`is_used` = 0",
            "`is_invalidated` = 0",
            "`challenge_expires_at` > %s",
            "`expires_at` > %s",
            "`retention_status` = 'ACTIVE'",
        ]
        if check_attempts:
            clauses.append("`attempt_count` < `max_attempts`")
        sql = f"UPDATE `{CHALLENGES_TABLE}` SET `is_used` = 1, `used_at` = %s WHERE {' AND '.join(clauses)}"
        return self.execute(sql, (ts, int(challenge_id), ts, ts), connection=connection)

    def atomic_increment_challenge_attempts(
        self,
        challenge_id: int,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        sql = (
            f"UPDATE `{CHALLENGES_TABLE}` SET `attempt_count` = `attempt_count` + 1 "
            "WHERE `id` = %s AND `is_used` = 0 AND `is_invalidated` = 0 "
            "AND `attempt_count` < `max_attempts` AND `challenge_expires_at` > %s "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE'"
        )
        return self.execute(sql, (int(challenge_id), ts, ts), connection=connection)
