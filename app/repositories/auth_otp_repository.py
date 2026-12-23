"""PyMySQL repository for user-level 6-digit email OTP challenges (`auth_email_otps`).

Supports strictly scoped purposes:
- INITIAL_VERIFY
- REPLACE_IDENTITY
- PASSWORD_RESET

Never stores plaintext OTP values; stores only HMAC-SHA256 digest + random salt.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.repositories.base_repository import BaseRepository
from database.exceptions import DatabaseQueryError

AUTH_EMAIL_OTPS_TABLE = "auth_email_otps"

ALLOWED_OTP_PURPOSES = frozenset({"INITIAL_VERIFY", "REPLACE_IDENTITY", "PASSWORD_RESET"})
ALLOWED_DELIVERY_STATUSES = frozenset({"PENDING", "SENT", "DELIVERY_UNAVAILABLE", "FAILED"})


def _to_naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


class AuthOtpRepository(BaseRepository):
    """Parameterized repository for `auth_email_otps` rows."""

    TABLE_NAME = AUTH_EMAIL_OTPS_TABLE
    ALLOWED_TABLES = frozenset({AUTH_EMAIL_OTPS_TABLE})
    ALLOWED_COLUMNS = frozenset(
        {
            "id",
            "user_id",
            "target_email",
            "purpose",
            "otp_salt",
            "otp_hmac",
            "attempt_count",
            "max_attempts",
            "is_used",
            "is_invalidated",
            "delivery_status",
            "otp_expires_at",
            "used_at",
            "created_at",
            "expires_at",
            "retention_status",
            "scheduled_deletion_status",
        }
    )

    def _validate_purpose(self, purpose: str) -> str:
        norm = (purpose or "").strip().upper()
        if norm not in ALLOWED_OTP_PURPOSES:
            raise DatabaseQueryError(f"Unsupported OTP purpose: {purpose!r}.")
        return norm

    def invalidate_active_otps(
        self,
        *,
        user_id: int,
        purpose: str,
        target_email: str | None = None,
        connection: Any | None = None,
    ) -> int:
        norm_purpose = self._validate_purpose(purpose)
        if target_email:
            sql = (
                f"UPDATE `{AUTH_EMAIL_OTPS_TABLE}` "
                "SET `is_invalidated` = 1 "
                "WHERE `user_id` = %s AND `purpose` = %s AND LOWER(`target_email`) = %s "
                "AND `is_used` = 0 AND `is_invalidated` = 0"
            )
            return self.execute(
                sql,
                (int(user_id), norm_purpose, target_email.strip().lower()),
                connection=connection,
            )
        sql = (
            f"UPDATE `{AUTH_EMAIL_OTPS_TABLE}` "
            "SET `is_invalidated` = 1 "
            "WHERE `user_id` = %s AND `purpose` = %s "
            "AND `is_used` = 0 AND `is_invalidated` = 0"
        )
        return self.execute(sql, (int(user_id), norm_purpose), connection=connection)

    def get_latest_otp(
        self,
        *,
        user_id: int,
        purpose: str,
        target_email: str | None = None,
        for_update: bool = False,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        norm_purpose = self._validate_purpose(purpose)
        lock_sql = " FOR UPDATE" if for_update else ""
        if target_email:
            sql = (
                f"SELECT `id`, `user_id`, `target_email`, `purpose`, `otp_salt`, `otp_hmac`, "
                "`attempt_count`, `max_attempts`, `is_used`, `is_invalidated`, `delivery_status`, "
                "`otp_expires_at`, `used_at`, `created_at`, `expires_at`, `retention_status`, "
                f"`scheduled_deletion_status` FROM `{AUTH_EMAIL_OTPS_TABLE}` "
                "WHERE `user_id` = %s AND `purpose` = %s AND LOWER(`target_email`) = %s "
                f"ORDER BY `created_at` DESC, `id` DESC LIMIT 1{lock_sql}"
            )
            return self.fetch_one(
                sql,
                (int(user_id), norm_purpose, target_email.strip().lower()),
                connection=connection,
            )
        sql = (
            f"SELECT `id`, `user_id`, `target_email`, `purpose`, `otp_salt`, `otp_hmac`, "
            "`attempt_count`, `max_attempts`, `is_used`, `is_invalidated`, `delivery_status`, "
            "`otp_expires_at`, `used_at`, `created_at`, `expires_at`, `retention_status`, "
            f"`scheduled_deletion_status` FROM `{AUTH_EMAIL_OTPS_TABLE}` "
            "WHERE `user_id` = %s AND `purpose` = %s "
            f"ORDER BY `created_at` DESC, `id` DESC LIMIT 1{lock_sql}"
        )
        return self.fetch_one(sql, (int(user_id), norm_purpose), connection=connection)

    def count_recent_requests(
        self,
        *,
        user_id: int,
        purpose: str,
        since: datetime,
        connection: Any | None = None,
    ) -> int:
        norm_purpose = self._validate_purpose(purpose)
        sql = (
            f"SELECT COUNT(*) AS cnt FROM `{AUTH_EMAIL_OTPS_TABLE}` "
            "WHERE `user_id` = %s AND `purpose` = %s AND `created_at` >= %s"
        )
        row = self.fetch_one(
            sql,
            (int(user_id), norm_purpose, _to_naive_utc(since)),
            connection=connection,
        )
        return int((row or {}).get("cnt") or 0)

    def create_otp(
        self,
        *,
        user_id: int,
        target_email: str,
        purpose: str,
        otp_salt: str,
        otp_hmac: str,
        otp_expires_at: datetime,
        max_attempts: int = 5,
        delivery_status: str = "PENDING",
        retention_days: int = 10,
        created_at: datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        norm_purpose = self._validate_purpose(purpose)
        clean_email = (target_email or "").strip().lower()
        if not clean_email or "@" not in clean_email:
            raise DatabaseQueryError("A valid target_email is required.")
        if not otp_salt or not otp_hmac:
            raise DatabaseQueryError("Protected OTP salt and HMAC are required.")
        if delivery_status not in ALLOWED_DELIVERY_STATUSES:
            raise DatabaseQueryError(f"Invalid delivery_status: {delivery_status!r}.")

        now_utc = _to_naive_utc(created_at) or datetime.now(timezone.utc).replace(tzinfo=None)
        capped_days = min(max(int(retention_days), 1), 10)
        retention_exp = now_utc + timedelta(days=capped_days)
        sql = (
            f"INSERT INTO `{AUTH_EMAIL_OTPS_TABLE}` "
            "(`user_id`, `target_email`, `purpose`, `otp_salt`, `otp_hmac`, "
            "`attempt_count`, `max_attempts`, `is_used`, `is_invalidated`, `delivery_status`, "
            "`otp_expires_at`, `used_at`, `created_at`, `expires_at`, `retention_status`, "
            "`scheduled_deletion_status`) "
            "VALUES (%s, %s, %s, %s, %s, 0, %s, 0, 0, %s, %s, NULL, %s, %s, 'ACTIVE', 'SCHEDULED')"
        )
        return self.execute_insert(
            sql,
            (
                int(user_id),
                clean_email,
                norm_purpose,
                otp_salt,
                otp_hmac,
                min(max(int(max_attempts), 1), 5),
                delivery_status,
                _to_naive_utc(otp_expires_at),
                now_utc,
                retention_exp,
            ),
            connection=connection,
        )

    def update_delivery_status(
        self,
        otp_id: int,
        delivery_status: str,
        *,
        invalidate_on_failure: bool = False,
        connection: Any | None = None,
    ) -> int:
        if delivery_status not in ALLOWED_DELIVERY_STATUSES:
            raise DatabaseQueryError(f"Invalid delivery_status: {delivery_status!r}.")
        if invalidate_on_failure:
            sql = (
                f"UPDATE `{AUTH_EMAIL_OTPS_TABLE}` "
                "SET `delivery_status` = %s, `is_invalidated` = 1 WHERE `id` = %s"
            )
        else:
            sql = (
                f"UPDATE `{AUTH_EMAIL_OTPS_TABLE}` "
                "SET `delivery_status` = %s WHERE `id` = %s"
            )
        return self.execute(sql, (delivery_status, int(otp_id)), connection=connection)

    def record_failed_attempt(
        self,
        otp_id: int,
        *,
        invalidate: bool = False,
        connection: Any | None = None,
    ) -> int:
        if invalidate:
            sql = (
                f"UPDATE `{AUTH_EMAIL_OTPS_TABLE}` "
                "SET `attempt_count` = `attempt_count` + 1, `is_invalidated` = 1 "
                "WHERE `id` = %s"
            )
        else:
            sql = (
                f"UPDATE `{AUTH_EMAIL_OTPS_TABLE}` "
                "SET `attempt_count` = `attempt_count` + 1 WHERE `id` = %s"
            )
        return self.execute(sql, (int(otp_id),), connection=connection)

    def mark_used(
        self,
        otp_id: int,
        *,
        used_at: datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _to_naive_utc(used_at) or datetime.now(timezone.utc).replace(tzinfo=None)
        sql = (
            f"UPDATE `{AUTH_EMAIL_OTPS_TABLE}` "
            "SET `is_used` = 1, `used_at` = %s, `attempt_count` = `attempt_count` + 1 "
            "WHERE `id` = %s AND `is_used` = 0 AND `is_invalidated` = 0"
        )
        return self.execute(sql, (ts, int(otp_id)), connection=connection)
