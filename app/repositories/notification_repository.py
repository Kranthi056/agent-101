"""Pure-PyMySQL repository for Web Push, FCM tokens, deliveries, notification logs & preferences (Phase 4.7).

Zero SQLAlchemy imports. Covers:
- `push_subscriptions` (both WEB_PUSH and FCM channels)
- `push_delivery_records`
- `notification_logs`
- `user_notification_preferences`
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import Any

from app.repositories.base_repository import BaseRepository
from app.utils.time_utils import ensure_utc, to_ist_display, utc_now

PUSH_SUBS_TABLE = "push_subscriptions"
PUSH_DELIVERIES_TABLE = "push_delivery_records"
NOTIFICATION_LOGS_TABLE = "notification_logs"
USER_PREFS_TABLE = "user_notification_preferences"


def _naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def _now_naive(now: dt.datetime | None = None) -> dt.datetime:
    return _naive_utc(ensure_utc(now) or utc_now())  # type: ignore[return-value]


def _decode_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value) if value else default
        except ValueError:
            return default
    return default


def serialize_subscription_safe(row: dict[str, Any], *, include_owner_meta: bool = False) -> dict[str, Any]:
    data = {
        "id": row.get("id"),
        "channel": row.get("channel") or "WEB_PUSH",
        "device_label": row.get("device_label") or "Browser Device",
        "browser_name": row.get("browser_name") or "Unknown Browser",
        "platform_label": row.get("platform_label") or "Unknown Platform",
        "permission_state": row.get("permission_state") or "GRANTED",
        "status": row.get("status") or "ACTIVE",
        "is_enabled": bool(row.get("is_enabled")),
        "last_success_at_display": to_ist_display(row.get("last_success_at")) if row.get("last_success_at") else None,
        "last_error_code": row.get("last_error_code"),
        "created_at_display": to_ist_display(row.get("created_at")) if row.get("created_at") else None,
    }
    if include_owner_meta:
        data["user_id"] = row.get("user_id")
        data["contact_id"] = row.get("contact_id")
    return data


def serialize_push_delivery_safe(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "channel": row.get("channel") or "WEB_PUSH",
        "subscription_id": row.get("subscription_id"),
        "asset_id": row.get("asset_id"),
        "notification_type": row.get("notification_type"),
        "event_type": row.get("event_type"),
        "notification_stage": row.get("notification_stage"),
        "title": row.get("title"),
        "body_preview": row.get("body_preview"),
        "target_url": row.get("target_url") or "/notifications",
        "delivery_status": row.get("delivery_status"),
        "provider_status_code": row.get("provider_status_code"),
        "provider_message_id": row.get("provider_message_id"),
        "attempt_count": int(row.get("attempt_count") or 0),
        "max_attempts": int(row.get("max_attempts") or 4),
        "uncertain_outcome": bool(row.get("uncertain_outcome")),
        "error_code": row.get("error_code"),
        "error_summary": row.get("error_summary"),
        "completed_at_display": to_ist_display(row.get("completed_at")) if row.get("completed_at") else None,
        "created_at_display": to_ist_display(row.get("created_at")) if row.get("created_at") else None,
        "delivery_guarantee_note": "Provider acceptance confirms dispatch; it does not guarantee device display.",
    }


def serialize_user_preferences(row: dict[str, Any] | None, *, user_id: int) -> dict[str, Any]:
    if row is None:
        return {
            "user_id": user_id,
            "email_enabled": False,
            "web_push_enabled": True,
            "fcm_enabled": True,
            "in_app_enabled": True,
            "event_preferences": {},
        }
    return {
        "user_id": int(row.get("user_id") or user_id),
        "email_enabled": bool(row.get("email_enabled")),
        "web_push_enabled": bool(row.get("web_push_enabled")),
        "fcm_enabled": bool(row.get("fcm_enabled")),
        "in_app_enabled": bool(row.get("in_app_enabled")),
        "event_preferences": _decode_json(row.get("event_preferences_json"), {}),
    }


class NotificationRepository(BaseRepository):
    """Parameterized MySQL operations for Web Push, FCM, delivery ledger, and user preferences."""

    TABLE_NAME = PUSH_SUBS_TABLE
    ALLOWED_TABLES = frozenset(
        {
            PUSH_SUBS_TABLE,
            PUSH_DELIVERIES_TABLE,
            NOTIFICATION_LOGS_TABLE,
            USER_PREFS_TABLE,
        }
    )

    # ------------------------------------------------------------------
    # Subscriptions (WEB_PUSH + FCM)
    # ------------------------------------------------------------------
    def list_subscriptions(
        self,
        *,
        user_id: int | None = None,
        include_all: bool = False,
        channel: str | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive(now)
        clauses = [
            "`expires_at` > %s",
            "`retention_status` = 'ACTIVE'",
            "`scheduled_deletion_status` <> 'DELETED'",
        ]
        params: list[Any] = [ts]
        if not include_all and user_id is not None:
            clauses.append("`user_id` = %s")
            params.append(int(user_id))
        if channel:
            clauses.append("`channel` = %s")
            params.append(channel.upper())
        sql = (
            f"SELECT * FROM `{PUSH_SUBS_TABLE}` WHERE {' AND '.join(clauses)} "
            "ORDER BY `created_at` DESC, `id` DESC"
        )
        return self.fetch_all(sql, tuple(params), connection=connection)

    def get_subscription_by_id(self, sub_id: int, *, now: dt.datetime | None = None, connection: Any | None = None) -> dict[str, Any] | None:
        ts = _now_naive(now)
        sql = (
            f"SELECT * FROM `{PUSH_SUBS_TABLE}` WHERE `id` = %s "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' LIMIT 1"
        )
        return self.fetch_one(sql, (int(sub_id), ts), connection=connection)

    def upsert_web_push_subscription(
        self,
        *,
        user_id: int,
        endpoint_hash: str,
        encrypted_endpoint: str,
        encrypted_subscription_keys: str,
        device_label: str,
        browser_name: str,
        platform_label: str,
        user_agent_summary: str | None,
        permission_state: str,
        is_enabled: bool,
        subscription_expires_at: dt.datetime | None,
        expires_at: dt.datetime,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> tuple[dict[str, Any], bool]:
        ts = _now_naive(now)
        existing = self.fetch_one(
            f"SELECT * FROM `{PUSH_SUBS_TABLE}` WHERE `endpoint_hash` = %s LIMIT 1",
            (endpoint_hash,),
            connection=connection,
        )
        if existing is not None:
            if existing.get("user_id") != int(user_id):
                raise PermissionError("Subscription endpoint belongs to another account.")
            self.execute(
                f"UPDATE `{PUSH_SUBS_TABLE}` SET "
                "`encrypted_endpoint` = %s, `encrypted_subscription_keys` = %s, "
                "`device_label` = %s, `browser_name` = %s, `platform_label` = %s, "
                "`user_agent_summary` = %s, `permission_state` = %s, `status` = 'ACTIVE', "
                "`is_enabled` = %s, `subscription_expires_at` = %s, `last_error_code` = NULL, "
                "`last_error_summary` = NULL, `updated_at` = %s, `expires_at` = %s, "
                "`retention_status` = 'ACTIVE', `scheduled_deletion_status` = 'SCHEDULED' "
                "WHERE `id` = %s",
                (
                    encrypted_endpoint,
                    encrypted_subscription_keys,
                    device_label,
                    browser_name,
                    platform_label,
                    user_agent_summary,
                    permission_state,
                    1 if is_enabled else 0,
                    _naive_utc(subscription_expires_at),
                    ts,
                    _naive_utc(expires_at),
                    int(existing["id"]),
                ),
                connection=connection,
            )
            return self.get_subscription_by_id(int(existing["id"]), now=ts, connection=connection) or existing, False

        sub_id = self.execute_insert(
            f"INSERT INTO `{PUSH_SUBS_TABLE}` "
            "(`user_id`, `contact_id`, `channel`, `endpoint_hash`, `encrypted_endpoint`, `encrypted_subscription_keys`, "
            "`device_label`, `browser_name`, `platform_label`, `user_agent_summary`, `permission_state`, "
            "`status`, `is_enabled`, `subscription_expires_at`, `created_at`, `updated_at`, `expires_at`, "
            "`retention_status`, `scheduled_deletion_status`) "
            "VALUES (%s, NULL, 'WEB_PUSH', %s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED')",
            (
                int(user_id),
                endpoint_hash,
                encrypted_endpoint,
                encrypted_subscription_keys,
                device_label,
                browser_name,
                platform_label,
                user_agent_summary,
                permission_state,
                1 if is_enabled else 0,
                _naive_utc(subscription_expires_at),
                ts,
                ts,
                _naive_utc(expires_at),
            ),
            connection=connection,
        )
        return self.get_subscription_by_id(sub_id, now=ts, connection=connection) or {"id": sub_id}, True

    def upsert_fcm_token_subscription(
        self,
        *,
        user_id: int,
        token_hash: str,
        encrypted_fcm_token: str,
        device_label: str,
        browser_name: str,
        platform_label: str,
        expires_at: dt.datetime,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> tuple[dict[str, Any], bool]:
        ts = _now_naive(now)
        existing = self.fetch_one(
            f"SELECT * FROM `{PUSH_SUBS_TABLE}` WHERE `fcm_token_hash` = %s LIMIT 1",
            (token_hash,),
            connection=connection,
        )
        if existing is not None:
            if existing.get("user_id") != int(user_id):
                raise PermissionError("FCM token belongs to another account.")
            self.execute(
                f"UPDATE `{PUSH_SUBS_TABLE}` SET "
                "`encrypted_fcm_token` = %s, `device_label` = %s, `browser_name` = %s, `platform_label` = %s, "
                "`status` = 'ACTIVE', `is_enabled` = 1, `last_error_code` = NULL, `last_error_summary` = NULL, "
                "`updated_at` = %s, `expires_at` = %s, `retention_status` = 'ACTIVE', `scheduled_deletion_status` = 'SCHEDULED' "
                "WHERE `id` = %s",
                (encrypted_fcm_token, device_label, browser_name, platform_label, ts, _naive_utc(expires_at), int(existing["id"])),
                connection=connection,
            )
            return self.get_subscription_by_id(int(existing["id"]), now=ts, connection=connection) or existing, False

        sub_id = self.execute_insert(
            f"INSERT INTO `{PUSH_SUBS_TABLE}` "
            "(`user_id`, `contact_id`, `channel`, `endpoint_hash`, `encrypted_endpoint`, `encrypted_subscription_keys`, "
            "`fcm_token_hash`, `encrypted_fcm_token`, `device_label`, `browser_name`, `platform_label`, "
            "`permission_state`, `status`, `is_enabled`, `created_at`, `updated_at`, `expires_at`, "
            "`retention_status`, `scheduled_deletion_status`) "
            "VALUES (%s, NULL, 'FCM', %s, %s, %s, %s, %s, %s, %s, %s, 'GRANTED', 'ACTIVE', 1, %s, %s, %s, 'ACTIVE', 'SCHEDULED')",
            (
                int(user_id),
                f"fcm:{token_hash[:60]}",
                "fcm://registered",
                "{}",
                token_hash,
                encrypted_fcm_token,
                device_label,
                browser_name,
                platform_label,
                ts,
                ts,
                _naive_utc(expires_at),
            ),
            connection=connection,
        )
        return self.get_subscription_by_id(sub_id, now=ts, connection=connection) or {"id": sub_id}, True

    def set_subscription_enabled(self, sub_id: int, enabled: bool, *, now: dt.datetime | None = None, connection: Any | None = None) -> int:
        ts = _now_naive(now)
        return self.execute(
            f"UPDATE `{PUSH_SUBS_TABLE}` SET `is_enabled` = %s, `updated_at` = %s WHERE `id` = %s",
            (1 if enabled else 0, ts, int(sub_id)),
            connection=connection,
        )

    def mark_subscription_expired(
        self,
        sub_id: int,
        *,
        error_code: str,
        error_summary: str,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive(now)
        return self.execute(
            f"UPDATE `{PUSH_SUBS_TABLE}` SET `status` = 'EXPIRED', `is_enabled` = 0, "
            "`last_error_code` = %s, `last_error_summary` = %s, `updated_at` = %s WHERE `id` = %s",
            (error_code[:64], error_summary[:500], ts, int(sub_id)),
            connection=connection,
        )

    def delete_subscription(self, sub_id: int, *, connection: Any | None = None) -> int:
        return self.execute(f"DELETE FROM `{PUSH_SUBS_TABLE}` WHERE `id` = %s", (int(sub_id),), connection=connection)

    # ------------------------------------------------------------------
    # Deliveries
    # ------------------------------------------------------------------
    def list_deliveries(
        self,
        *,
        user_id: int | None = None,
        include_all: bool = False,
        status_filter: str = "",
        channel_filter: str = "",
        limit: int = 100,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive(now)
        clauses = [
            "`expires_at` > %s",
            "`retention_status` = 'ACTIVE'",
            "`scheduled_deletion_status` <> 'DELETED'",
        ]
        params: list[Any] = [ts]
        if not include_all and user_id is not None:
            clauses.append("`user_id` = %s")
            params.append(int(user_id))
        if status_filter:
            clauses.append("`delivery_status` = %s")
            params.append(status_filter.upper())
        if channel_filter:
            clauses.append("`channel` = %s")
            params.append(channel_filter.upper())
        params.append(max(1, min(int(limit or 100), 250)))
        sql = (
            f"SELECT * FROM `{PUSH_DELIVERIES_TABLE}` WHERE {' AND '.join(clauses)} "
            "ORDER BY `created_at` DESC, `id` DESC LIMIT %s"
        )
        return self.fetch_all(sql, tuple(params), connection=connection)

    def count_deliveries_by_status(
        self,
        *,
        user_id: int | None = None,
        include_all: bool = True,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[str, int]:
        ts = _now_naive(now)
        clauses = [
            "`expires_at` > %s",
            "`retention_status` = 'ACTIVE'",
            "`scheduled_deletion_status` <> 'DELETED'",
        ]
        params: list[Any] = [ts]
        if not include_all and user_id is not None:
            clauses.append("`user_id` = %s")
            params.append(int(user_id))
        sql = (
            f"SELECT `delivery_status`, COUNT(*) AS `cnt` FROM `{PUSH_DELIVERIES_TABLE}` "
            f"WHERE {' AND '.join(clauses)} GROUP BY `delivery_status`"
        )
        counts = {
            "PENDING": 0,
            "PROCESSING": 0,
            "SENT": 0,
            "RETRY": 0,
            "FAILED": 0,
            "EXPIRED": 0,
            "BLOCKED": 0,
            "CANCELLED": 0,
            "total": 0,
        }
        for r in self.fetch_all(sql, tuple(params), connection=connection):
            st = str(r.get("delivery_status") or "").upper()
            cnt = int(r.get("cnt") or 0)
            if st in counts:
                counts[st] = cnt
            counts["total"] += cnt
        return counts

    def get_delivery_by_id(self, delivery_id: int, *, now: dt.datetime | None = None, connection: Any | None = None) -> dict[str, Any] | None:
        ts = _now_naive(now)
        sql = (
            f"SELECT * FROM `{PUSH_DELIVERIES_TABLE}` WHERE `id` = %s "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' LIMIT 1"
        )
        return self.fetch_one(sql, (int(delivery_id), ts), connection=connection)

    def claim_next_delivery(self, *, worker_id: str, now: dt.datetime | None = None) -> dict[str, Any] | None:
        ts = _now_naive(now)
        claim_token = uuid.uuid4().hex
        with self.transaction() as conn:
            row = self.fetch_one(
                f"SELECT * FROM `{PUSH_DELIVERIES_TABLE}` "
                "WHERE `delivery_status` IN ('PENDING', 'RETRY') "
                "AND (`next_retry_at` IS NULL OR `next_retry_at` <= %s) "
                "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED' "
                "ORDER BY `created_at` ASC, `id` ASC LIMIT 1 FOR UPDATE SKIP LOCKED",
                (ts, ts),
                connection=conn,
            )
            if row is None:
                return None
            self.execute(
                f"UPDATE `{PUSH_DELIVERIES_TABLE}` SET "
                "`delivery_status` = 'PROCESSING', `worker_id` = %s, `claim_token` = %s, "
                "`claimed_at` = %s, `attempted_at` = %s, `attempt_count` = `attempt_count` + 1, `updated_at` = %s "
                "WHERE `id` = %s",
                (worker_id[:120], claim_token, ts, ts, ts, int(row["id"])),
                connection=conn,
            )
            return self.fetch_one(
                f"SELECT * FROM `{PUSH_DELIVERIES_TABLE}` WHERE `id` = %s LIMIT 1",
                (int(row["id"]),),
                connection=conn,
            )

    def mark_delivery_outcome(
        self,
        *,
        delivery_id: int,
        claim_token: str,
        status: str,
        provider_status_code: int | None = None,
        provider_message_id: str | None = None,
        uncertain_outcome: bool = False,
        error_code: str | None = None,
        error_summary: str | None = None,
        next_retry_at: dt.datetime | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        ts = _now_naive(now)
        completed = ts if status in {"SENT", "FAILED", "EXPIRED", "BLOCKED", "CANCELLED"} else None
        sql = (
            f"UPDATE `{PUSH_DELIVERIES_TABLE}` SET "
            "`delivery_status` = %s, `provider_status_code` = %s, `provider_message_id` = %s, "
            "`uncertain_outcome` = %s, `error_code` = %s, `error_summary` = %s, "
            "`next_retry_at` = %s, `completed_at` = COALESCE(%s, `completed_at`), "
            "`claim_token` = NULL, `worker_id` = NULL, `updated_at` = %s "
            "WHERE `id` = %s AND `claim_token` = %s"
        )
        return (
            self.execute(
                sql,
                (
                    status,
                    provider_status_code,
                    provider_message_id[:160] if provider_message_id else None,
                    1 if uncertain_outcome else 0,
                    error_code[:64] if error_code else None,
                    error_summary[:500] if error_summary else None,
                    _naive_utc(next_retry_at),
                    completed,
                    ts,
                    int(delivery_id),
                    claim_token,
                ),
                connection=connection,
            )
            > 0
        )

    def reset_delivery_for_retry(self, delivery_id: int, *, now: dt.datetime | None = None, connection: Any | None = None) -> int:
        ts = _now_naive(now)
        return self.execute(
            f"UPDATE `{PUSH_DELIVERIES_TABLE}` SET "
            "`delivery_status` = 'PENDING', `next_retry_at` = NULL, `claim_token` = NULL, "
            "`worker_id` = NULL, `uncertain_outcome` = 0, `error_code` = NULL, `error_summary` = NULL, `updated_at` = %s "
            "WHERE `id` = %s",
            (ts, int(delivery_id)),
            connection=connection,
        )

    def enqueue_event_delivery(
        self,
        *,
        event_key: str,
        subscription_id: int,
        channel: str,
        user_id: int | None,
        notification_type: str,
        event_type: str,
        title: str,
        body_preview: str,
        target_url: str,
        expires_at: dt.datetime,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> tuple[int | None, bool]:
        ts = _now_naive(now)
        existing = self.fetch_one(
            f"SELECT `id` FROM `{PUSH_DELIVERIES_TABLE}` WHERE `event_key` = %s AND `subscription_id` = %s LIMIT 1",
            (event_key[:160], int(subscription_id)),
            connection=connection,
        )
        if existing is not None:
            return int(existing["id"]), False
        did = self.execute_insert(
            f"INSERT INTO `{PUSH_DELIVERIES_TABLE}` "
            "(`source_notification_id`, `event_key`, `subscription_id`, `channel`, `user_id`, "
            "`notification_type`, `event_type`, `expiry_cycle`, `notification_stage`, "
            "`title`, `body_preview`, `target_url`, `delivery_status`, `created_at`, `updated_at`, "
            "`expires_at`, `retention_status`, `scheduled_deletion_status`) "
            "VALUES (NULL, %s, %s, %s, %s, %s, %s, 'SYSTEM', 'EVENT', %s, %s, %s, 'PENDING', %s, %s, %s, 'ACTIVE', 'SCHEDULED')",
            (
                event_key[:160],
                int(subscription_id),
                channel.upper(),
                user_id,
                notification_type[:64],
                event_type[:64],
                title[:160],
                body_preview[:300],
                target_url[:255],
                ts,
                ts,
                _naive_utc(expires_at),
            ),
            connection=connection,
        )
        return did, True

    # ------------------------------------------------------------------
    # Per-user notification preferences
    # ------------------------------------------------------------------
    def get_user_preferences(self, user_id: int, *, connection: Any | None = None) -> dict[str, Any] | None:
        sql = f"SELECT * FROM `{USER_PREFS_TABLE}` WHERE `user_id` = %s LIMIT 1"
        return self.fetch_one(sql, (int(user_id),), connection=connection)

    def upsert_user_preferences(
        self,
        *,
        user_id: int,
        email_enabled: bool,
        web_push_enabled: bool,
        fcm_enabled: bool,
        in_app_enabled: bool,
        event_preferences: dict[str, Any],
        expires_at: dt.datetime,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[str, Any]:
        ts = _now_naive(now)
        self.execute_insert(
            f"INSERT INTO `{USER_PREFS_TABLE}` "
            "(`user_id`, `email_enabled`, `web_push_enabled`, `fcm_enabled`, `in_app_enabled`, "
            "`event_preferences_json`, `created_at`, `updated_at`, `expires_at`, "
            "`retention_status`, `scheduled_deletion_status`) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED') "
            "ON DUPLICATE KEY UPDATE "
            "`email_enabled` = VALUES(`email_enabled`), "
            "`web_push_enabled` = VALUES(`web_push_enabled`), "
            "`fcm_enabled` = VALUES(`fcm_enabled`), "
            "`in_app_enabled` = VALUES(`in_app_enabled`), "
            "`event_preferences_json` = VALUES(`event_preferences_json`), "
            "`updated_at` = VALUES(`updated_at`), "
            "`expires_at` = VALUES(`expires_at`), "
            "`retention_status` = 'ACTIVE', "
            "`scheduled_deletion_status` = 'SCHEDULED'",
            (
                int(user_id),
                1 if email_enabled else 0,
                1 if web_push_enabled else 0,
                1 if fcm_enabled else 0,
                1 if in_app_enabled else 0,
                json.dumps(event_preferences or {}),
                ts,
                ts,
                _naive_utc(expires_at),
            ),
            connection=connection,
        )
        return self.get_user_preferences(int(user_id), connection=connection) or {"user_id": int(user_id)}
