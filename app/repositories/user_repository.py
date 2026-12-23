"""PyMySQL repository for the `users` authentication table (Phase 1 foundation).

Schema alignment note:
- Columns matching existing `app/models/user.py` (12 columns):
  id, username, email, full_name, password_hash, role, is_active,
  created_at, expires_at, retention_status, scheduled_deletion_status, last_login_at
- Column added in the NEW MySQL migration `database/migrations/002_authentication_schema.sql`:
  session_version INT UNSIGNED NOT NULL DEFAULT 1
- This repository is NOT wired into active SQLite routes in Phase 1. It prepares
  Phase 2 (authentication & authorization migration) cleanly without altering SQLite.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.repositories.base_repository import BaseRepository
from database.exceptions import DatabaseQueryError

USERS_TABLE = "users"

ALLOWED_USER_ROLES = frozenset({"SUPER_ADMIN", "ADMIN", "VERIFIER", "VIEWER"})
ALLOWED_RETENTION_STATUSES = frozenset({"ACTIVE", "EXPIRED", "DELETED"})
ALLOWED_DELETION_STATUSES = frozenset({"SCHEDULED", "PENDING", "DELETED"})

CORE_USER_COLUMNS: tuple[str, ...] = (
    "id",
    "username",
    "email",
    "full_name",
    "password_hash",
    "role",
    "is_active",
    "created_at",
    "expires_at",
    "retention_status",
    "scheduled_deletion_status",
    "last_login_at",
)

AUTH_EXTENSION_COLUMNS: tuple[str, ...] = (
    "email_verified",
    "email_verified_at",
    "pending_email",
    "approval_status",
)

MYSQL_USER_COLUMNS: tuple[str, ...] = CORE_USER_COLUMNS + ("session_version",)
FULL_MYSQL_USER_COLUMNS: tuple[str, ...] = MYSQL_USER_COLUMNS + AUTH_EXTENSION_COLUMNS

ALLOWED_APPROVAL_STATUSES = frozenset({"PENDING_APPROVAL", "APPROVED", "REJECTED"})

APPROVED_AUTH_UPDATE_FIELDS = frozenset(
    {
        "username",
        "full_name",
        "role",
        "is_active",
        "last_login_at",
        "retention_status",
        "scheduled_deletion_status",
        "expires_at",
        "email_verified",
        "email_verified_at",
        "pending_email",
        "approval_status",
    }
)


def _to_naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


class UserRepository(BaseRepository):
    """Parameterized MySQL repository for user authentication records."""

    TABLE_NAME = USERS_TABLE
    ALLOWED_TABLES = frozenset({USERS_TABLE})
    ALLOWED_COLUMNS = frozenset(FULL_MYSQL_USER_COLUMNS)

    def __init__(
        self,
        pool=None,
        *,
        include_session_version: bool = True,
        include_auth_extensions: bool = False,
    ) -> None:
        super().__init__(pool=pool)
        cols = list(CORE_USER_COLUMNS)
        if include_session_version:
            cols.append("session_version")
        if include_auth_extensions:
            cols.extend(AUTH_EXTENSION_COLUMNS)
        self._columns: tuple[str, ...] = tuple(cols)
        self._include_session_version = include_session_version
        self._include_auth_extensions = include_auth_extensions

    def _select_clause(self) -> str:
        return self.build_select_columns(self._columns, allowlist=self.ALLOWED_COLUMNS)

    def find_by_id(
        self,
        user_id: int,
        *,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        sql = f"SELECT {self._select_clause()} FROM `{USERS_TABLE}` WHERE `id` = %s LIMIT 1"
        return self.fetch_one(sql, (int(user_id),), connection=connection)

    def find_by_email(
        self,
        email: str,
        *,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        clean_email = (email or "").strip().lower()
        if not clean_email:
            return None
        sql = (
            f"SELECT {self._select_clause()} FROM `{USERS_TABLE}` "
            f"WHERE LOWER(`email`) = %s LIMIT 1"
        )
        return self.fetch_one(sql, (clean_email,), connection=connection)

    def has_valid_admin(
        self,
        *,
        now: datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        ts = _to_naive_utc(now) or datetime.now(timezone.utc).replace(tzinfo=None)
        sql = (
            f"SELECT `id` FROM `{USERS_TABLE}` "
            "WHERE `role` IN (%s, %s) AND `is_active` = 1 "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "LIMIT 1"
        )
        return self.fetch_one(sql, ("SUPER_ADMIN", "ADMIN", ts), connection=connection) is not None

    def has_any_user(
        self,
        *,
        now: datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        ts = _to_naive_utc(now) or datetime.now(timezone.utc).replace(tzinfo=None)
        sql = (
            f"SELECT `id` FROM `{USERS_TABLE}` "
            "WHERE `expires_at` > %s AND `retention_status` = 'ACTIVE' LIMIT 1"
        )
        return self.fetch_one(sql, (ts,), connection=connection) is not None

    def list_users(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        safe_limit = min(max(int(limit), 1), 500)
        safe_offset = max(int(offset), 0)
        sql = (
            f"SELECT {self._select_clause()} FROM `{USERS_TABLE}` "
            "ORDER BY `created_at` DESC LIMIT %s OFFSET %s"
        )
        return self.fetch_all(sql, (safe_limit, safe_offset), connection=connection)

    def create_user(
        self,
        *,
        email: str,
        password_hash: str,
        full_name: str = "Administrator",
        role: str = "VIEWER",
        username: str | None = None,
        is_active: bool = True,
        retention_days: int = 10,
        created_at: datetime | None = None,
        expires_at: datetime | None = None,
        session_version: int = 1,
        email_verified: bool = False,
        approval_status: str = "APPROVED",
        connection: Any | None = None,
    ) -> int:
        clean_email = (email or "").strip().lower()
        if not clean_email or "@" not in clean_email:
            raise DatabaseQueryError("A valid email address is required.")
        if not password_hash:
            raise DatabaseQueryError("password_hash is required.")
        if role not in ALLOWED_USER_ROLES:
            raise DatabaseQueryError(f"Invalid user role: {role!r}.")
        if approval_status not in ALLOWED_APPROVAL_STATUSES:
            raise DatabaseQueryError(f"Invalid approval_status: {approval_status!r}.")

        capped_days = min(max(int(retention_days), 1), 10)
        now_utc = _to_naive_utc(created_at) or datetime.now(timezone.utc).replace(tzinfo=None)
        exp_utc = _to_naive_utc(expires_at) or (now_utc + timedelta(days=capped_days))

        clean_username = username.strip() if isinstance(username, str) and username.strip() else None
        clean_name = (full_name or "Administrator").strip()[:160]

        insert_cols = [
            "username",
            "email",
            "full_name",
            "password_hash",
            "role",
            "is_active",
        ]
        params: list[Any] = [
            clean_username,
            clean_email,
            clean_name,
            password_hash,
            role,
            1 if is_active else 0,
        ]
        if self._include_session_version:
            insert_cols.append("session_version")
            params.append(max(1, int(session_version)))
        insert_cols.extend(
            ["created_at", "expires_at", "retention_status", "scheduled_deletion_status"]
        )
        params.extend([now_utc, exp_utc, "ACTIVE", "SCHEDULED"])
        if self._include_auth_extensions:
            insert_cols.extend(["email_verified", "approval_status"])
            params.extend([1 if email_verified else 0, approval_status])

        cols_sql = ", ".join(self.quote_column(c, allowlist=self.ALLOWED_COLUMNS) for c in insert_cols)
        placeholders = ", ".join(["%s"] * len(insert_cols))
        sql = f"INSERT INTO `{USERS_TABLE}` ({cols_sql}, `last_login_at`) VALUES ({placeholders}, NULL)"
        return self.execute_insert(sql, tuple(params), connection=connection)

    def update_auth_fields(
        self,
        user_id: int,
        updates: dict[str, Any],
        *,
        connection: Any | None = None,
    ) -> int:
        """Update only explicitly approved authentication columns via allowlist."""
        if not updates:
            raise DatabaseQueryError("Update mapping cannot be empty.")
        disallowed = set(updates.keys()) - APPROVED_AUTH_UPDATE_FIELDS
        if disallowed:
            raise DatabaseQueryError(
                f"Disallowed user auth update field(s): {', '.join(sorted(disallowed))}."
            )
        if not self._include_auth_extensions and (set(updates.keys()) & set(AUTH_EXTENSION_COLUMNS)):
            raise DatabaseQueryError(
                "Auth extension columns require include_auth_extensions=True (migration 004)."
            )
        if "role" in updates and updates["role"] not in ALLOWED_USER_ROLES:
            raise DatabaseQueryError(f"Invalid user role: {updates['role']!r}.")
        if "approval_status" in updates and updates["approval_status"] not in ALLOWED_APPROVAL_STATUSES:
            raise DatabaseQueryError(f"Invalid approval_status: {updates['approval_status']!r}.")
        if "retention_status" in updates and updates["retention_status"] not in ALLOWED_RETENTION_STATUSES:
            raise DatabaseQueryError(f"Invalid retention_status: {updates['retention_status']!r}.")
        if (
            "scheduled_deletion_status" in updates
            and updates["scheduled_deletion_status"] not in ALLOWED_DELETION_STATUSES
        ):
            raise DatabaseQueryError(
                f"Invalid scheduled_deletion_status: {updates['scheduled_deletion_status']!r}."
            )

        assignments: list[str] = []
        params: list[Any] = []
        for field_name, raw_value in updates.items():
            qcol = self.quote_column(field_name, allowlist=APPROVED_AUTH_UPDATE_FIELDS)
            if field_name in ("is_active", "email_verified"):
                value: Any = 1 if bool(raw_value) else 0
            elif field_name in ("last_login_at", "expires_at", "email_verified_at"):
                value = _to_naive_utc(raw_value)
            elif field_name == "pending_email" and isinstance(raw_value, str):
                value = raw_value.strip().lower() or None
            else:
                value = raw_value
            assignments.append(f"{qcol} = %s")
            params.append(value)
        params.append(int(user_id))
        sql = f"UPDATE `{USERS_TABLE}` SET {', '.join(assignments)} WHERE `id` = %s"
        return self.execute(sql, tuple(params), connection=connection)

    def update_profile(
        self,
        user_id: int,
        *,
        full_name: str | None = None,
        username: str | None = None,
        connection: Any | None = None,
    ) -> int:
        updates: dict[str, Any] = {}
        if full_name is not None:
            updates["full_name"] = full_name.strip()[:160]
        if username is not None:
            updates["username"] = username.strip()[:100] or None
        return self.update_auth_fields(user_id, updates, connection=connection)

    def set_approval_status(
        self,
        user_id: int,
        approval_status: str,
        *,
        is_active: bool | None = None,
        connection: Any | None = None,
    ) -> int:
        updates: dict[str, Any] = {"approval_status": approval_status}
        if is_active is not None:
            updates["is_active"] = is_active
        return self.update_auth_fields(user_id, updates, connection=connection)

    def set_pending_email(
        self,
        user_id: int,
        pending_email: str | None,
        *,
        connection: Any | None = None,
    ) -> int:
        clean = (pending_email or "").strip().lower() or None
        return self.update_auth_fields(user_id, {"pending_email": clean}, connection=connection)

    def apply_verified_email(
        self,
        user_id: int,
        verified_email: str,
        *,
        verified_at: datetime | None = None,
        clear_pending: bool = True,
        replace_primary_email: bool = False,
        connection: Any | None = None,
    ) -> int:
        """Persist verified email status only after OTP verification succeeds."""
        if not self._include_auth_extensions:
            raise DatabaseQueryError(
                "Auth extension columns require include_auth_extensions=True (migration 004)."
            )
        clean_email = (verified_email or "").strip().lower()
        if not clean_email or "@" not in clean_email:
            raise DatabaseQueryError("A valid verified email address is required.")
        ts = _to_naive_utc(verified_at) or datetime.now(timezone.utc).replace(tzinfo=None)
        if replace_primary_email:
            sql = (
                f"UPDATE `{USERS_TABLE}` "
                "SET `email` = %s, `email_verified` = 1, `email_verified_at` = %s, "
                "`pending_email` = NULL "
                "WHERE `id` = %s"
            )
            return self.execute(sql, (clean_email, ts, int(user_id)), connection=connection)
        if clear_pending:
            sql = (
                f"UPDATE `{USERS_TABLE}` "
                "SET `email_verified` = 1, `email_verified_at` = %s, `pending_email` = NULL "
                "WHERE `id` = %s"
            )
        else:
            sql = (
                f"UPDATE `{USERS_TABLE}` "
                "SET `email_verified` = 1, `email_verified_at` = %s "
                "WHERE `id` = %s"
            )
        return self.execute(sql, (ts, int(user_id)), connection=connection)

    def update_password_hash(
        self,
        user_id: int,
        password_hash: str,
        *,
        increment_session_version: bool = True,
        connection: Any | None = None,
    ) -> int:
        if not password_hash:
            raise DatabaseQueryError("password_hash is required.")
        if self._include_session_version and increment_session_version:
            sql = (
                f"UPDATE `{USERS_TABLE}` "
                "SET `password_hash` = %s, `session_version` = `session_version` + 1 "
                "WHERE `id` = %s"
            )
        else:
            sql = f"UPDATE `{USERS_TABLE}` SET `password_hash` = %s WHERE `id` = %s"
        return self.execute(sql, (password_hash, int(user_id)), connection=connection)

    def increment_session_version(
        self,
        user_id: int,
        *,
        connection: Any | None = None,
    ) -> int:
        if not self._include_session_version:
            raise DatabaseQueryError(
                "session_version column is not enabled on this UserRepository instance."
            )
        sql = (
            f"UPDATE `{USERS_TABLE}` "
            "SET `session_version` = `session_version` + 1 "
            "WHERE `id` = %s"
        )
        return self.execute(sql, (int(user_id),), connection=connection)

    def deactivate_user(
        self,
        user_id: int,
        *,
        connection: Any | None = None,
    ) -> int:
        if self._include_session_version:
            sql = (
                f"UPDATE `{USERS_TABLE}` "
                "SET `is_active` = 0, `session_version` = `session_version` + 1 "
                "WHERE `id` = %s"
            )
        else:
            sql = f"UPDATE `{USERS_TABLE}` SET `is_active` = 0 WHERE `id` = %s"
        return self.execute(sql, (int(user_id),), connection=connection)

    def get_account_status(
        self,
        user_id: int,
        *,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        cols = [
            "id",
            "role",
            "is_active",
            "expires_at",
            "retention_status",
            "scheduled_deletion_status",
            "last_login_at",
        ]
        if self._include_session_version:
            cols.append("session_version")
        if self._include_auth_extensions:
            cols.extend(AUTH_EXTENSION_COLUMNS)
        select_cols = self.build_select_columns(cols, allowlist=self.ALLOWED_COLUMNS)
        sql = f"SELECT {select_cols} FROM `{USERS_TABLE}` WHERE `id` = %s LIMIT 1"
        return self.fetch_one(sql, (int(user_id),), connection=connection)

    def find_emails_by_ids(
        self,
        user_ids: list[int] | set[int] | tuple[int, ...],
        *,
        connection: Any | None = None,
    ) -> dict[int, str]:
        """Return `{user_id: email}` mapping without selecting credentials."""
        clean_ids = sorted({int(uid) for uid in user_ids if uid is not None})
        if not clean_ids:
            return {}
        placeholders = ", ".join(["%s"] * len(clean_ids))
        sql = f"SELECT `id`, `email` FROM `{USERS_TABLE}` WHERE `id` IN ({placeholders})"
        rows = self.fetch_all(sql, tuple(clean_ids), connection=connection)
        return {
            int(r["id"]): str(r.get("email") or "")
            for r in rows
            if r and r.get("id") is not None
        }

    def list_users_safe(
        self,
        *,
        limit: int = 200,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        """List users excluding password_hash for admin review screens."""
        safe_cols = [c for c in self._columns if c != "password_hash"]
        select_cols = self.build_select_columns(safe_cols, allowlist=self.ALLOWED_COLUMNS)
        safe_limit = max(1, min(int(limit), 1000))
        sql = (
            f"SELECT {select_cols} FROM `{USERS_TABLE}` "
            "ORDER BY `created_at` DESC LIMIT %s"
        )
        return self.fetch_all(sql, (safe_limit,), connection=connection)
