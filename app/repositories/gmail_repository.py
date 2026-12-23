"""Pure-PyMySQL repository for Gmail OAuth, deliveries, and incoming messages (Phase 4.5).

Zero SQLAlchemy imports. Covers existing tables without duplication:
- `gmail_integrations`
- `gmail_oauth_states`
- `email_delivery_records`
- `incoming_renewal_messages`
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import Any

from app.repositories.base_repository import BaseRepository
from app.utils.time_utils import ensure_utc, to_ist_display, utc_now

GMAIL_INTEGRATIONS_TABLE = "gmail_integrations"
GMAIL_OAUTH_STATES_TABLE = "gmail_oauth_states"
EMAIL_DELIVERIES_TABLE = "email_delivery_records"
INCOMING_MESSAGES_TABLE = "incoming_renewal_messages"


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


def serialize_email_delivery_safe(row: dict[str, Any], *, include_admin_fields: bool = False) -> dict[str, Any]:
    """Serialize an email delivery record with zero secrets or raw tokens."""
    data = {
        "id": row.get("id"),
        "source_notification_id": row.get("source_notification_id"),
        "workbook_id": row.get("workbook_id"),
        "asset_id": row.get("asset_id"),
        "contact_id": row.get("contact_id"),
        "recipient_email": row.get("recipient_email") if include_admin_fields else None,
        "notification_type": row.get("notification_type"),
        "expiry_cycle": row.get("expiry_cycle"),
        "notification_stage": row.get("notification_stage"),
        "delivery_status": row.get("delivery_status"),
        "attempt_count": int(row.get("attempt_count") or 0),
        "max_attempts": int(row.get("max_attempts") or 4),
        "uncertain_outcome": bool(row.get("uncertain_outcome")),
        "provider_message_id": row.get("provider_message_id") if include_admin_fields else None,
        "error_code": row.get("error_code"),
        "error_summary": row.get("error_summary"),
        "next_retry_at_display": to_ist_display(row.get("next_retry_at")) if row.get("next_retry_at") else None,
        "attempted_at_display": to_ist_display(row.get("attempted_at")) if row.get("attempted_at") else None,
        "completed_at_display": to_ist_display(row.get("completed_at")) if row.get("completed_at") else None,
        "created_at_display": to_ist_display(row.get("created_at")) if row.get("created_at") else None,
    }
    return data


class GmailRepository(BaseRepository):
    """Parameterized raw-SQL repository for Gmail OAuth state, tokens, and delivery logs."""

    TABLE_NAME = GMAIL_INTEGRATIONS_TABLE
    ALLOWED_TABLES = frozenset(
        {
            GMAIL_INTEGRATIONS_TABLE,
            GMAIL_OAUTH_STATES_TABLE,
            EMAIL_DELIVERIES_TABLE,
            INCOMING_MESSAGES_TABLE,
        }
    )

    # ------------------------------------------------------------------
    # Integration record
    # ------------------------------------------------------------------
    def get_integration(self, connection_key: str = "primary_gmail", *, connection: Any | None = None) -> dict[str, Any] | None:
        sql = f"SELECT * FROM `{GMAIL_INTEGRATIONS_TABLE}` WHERE `connection_key` = %s LIMIT 1"
        return self.fetch_one(sql, (connection_key,), connection=connection)

    def upsert_integration(
        self,
        *,
        connection_key: str,
        status: str,
        connected_email: str | None,
        encrypted_credentials: str | None,
        granted_scopes: str | None,
        email_delivery_enabled: bool,
        incoming_reply_enabled: bool,
        incoming_read_scope_granted: bool,
        connected_by_user_id: int | None,
        connected_at: dt.datetime | None,
        expires_at: dt.datetime,
        polling_interval_seconds: int | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive(now)
        exp = _naive_utc(expires_at)
        conn_ts = _naive_utc(connected_at) or ts
        sql = (
            f"INSERT INTO `{GMAIL_INTEGRATIONS_TABLE}` "
            "(`connection_key`, `status`, `connected_email`, `encrypted_credentials`, `granted_scopes`, "
            "`email_delivery_enabled`, `incoming_reply_enabled`, `incoming_read_scope_granted`, "
            "`connected_by_user_id`, `connected_at`, `last_checked_at`, `sync_state`, `last_sync_status`, "
            "`polling_interval_seconds`, `last_error_code`, `last_error_summary`, "
            "`last_incoming_error_code`, `last_incoming_error_summary`, "
            "`created_at`, `updated_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'IDLE', 'NONE', %s, NULL, NULL, NULL, NULL, %s, %s, %s, 'ACTIVE', 'SCHEDULED') "
            "ON DUPLICATE KEY UPDATE "
            "`status` = VALUES(`status`), "
            "`connected_email` = VALUES(`connected_email`), "
            "`encrypted_credentials` = VALUES(`encrypted_credentials`), "
            "`granted_scopes` = VALUES(`granted_scopes`), "
            "`email_delivery_enabled` = VALUES(`email_delivery_enabled`), "
            "`incoming_reply_enabled` = VALUES(`incoming_reply_enabled`), "
            "`incoming_read_scope_granted` = VALUES(`incoming_read_scope_granted`), "
            "`connected_by_user_id` = VALUES(`connected_by_user_id`), "
            "`connected_at` = VALUES(`connected_at`), "
            "`last_checked_at` = VALUES(`last_checked_at`), "
            "`sync_state` = 'IDLE', "
            "`last_sync_status` = 'NONE', "
            "`polling_interval_seconds` = VALUES(`polling_interval_seconds`), "
            "`last_error_code` = NULL, "
            "`last_error_summary` = NULL, "
            "`last_incoming_error_code` = NULL, "
            "`last_incoming_error_summary` = NULL, "
            "`created_at` = VALUES(`created_at`), "
            "`updated_at` = VALUES(`updated_at`), "
            "`expires_at` = VALUES(`expires_at`), "
            "`retention_status` = 'ACTIVE', "
            "`scheduled_deletion_status` = 'SCHEDULED'"
        )
        return self.execute_insert(
            sql,
            (
                connection_key,
                status,
                connected_email,
                encrypted_credentials,
                granted_scopes,
                1 if email_delivery_enabled else 0,
                1 if incoming_reply_enabled else 0,
                1 if incoming_read_scope_granted else 0,
                connected_by_user_id,
                conn_ts,
                ts,
                polling_interval_seconds,
                ts,
                ts,
                exp,
            ),
            connection=connection,
        )

    def update_integration_fields(
        self,
        connection_key: str,
        fields: dict[str, Any],
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        allowed = {
            "status",
            "connected_email",
            "encrypted_credentials",
            "granted_scopes",
            "email_delivery_enabled",
            "incoming_reply_enabled",
            "incoming_read_scope_granted",
            "last_checked_at",
            "last_sent_at",
            "last_incoming_poll_at",
            "incoming_history_cursor",
            "last_error_code",
            "last_error_summary",
            "last_incoming_error_code",
            "last_incoming_error_summary",
            "sync_state",
            "last_sync_status",
            "last_sync_at",
            "polling_interval_seconds",
            "updated_at",
        }
        clean: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k in {"email_delivery_enabled", "incoming_reply_enabled", "incoming_read_scope_granted"}:
                clean[k] = 1 if v else 0
            elif isinstance(v, dt.datetime):
                clean[k] = _naive_utc(v)
            else:
                clean[k] = v
        clean.setdefault("updated_at", _now_naive(now))
        set_sql = ", ".join(f"`{k}` = %s" for k in clean)
        sql = f"UPDATE `{GMAIL_INTEGRATIONS_TABLE}` SET {set_sql} WHERE `connection_key` = %s"
        return self.execute(sql, (*clean.values(), connection_key), connection=connection)

    # ------------------------------------------------------------------
    # OAuth CSRF state tokens
    # ------------------------------------------------------------------
    def create_oauth_state(
        self,
        *,
        state_hash: str,
        initiated_by_user_id: int,
        redirect_uri: str,
        requested_scopes: str,
        state_expires_at: dt.datetime,
        expires_at: dt.datetime,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive(now)
        sql = (
            f"INSERT INTO `{GMAIL_OAUTH_STATES_TABLE}` "
            "(`state_hash`, `initiated_by_user_id`, `redirect_uri`, `requested_scopes`, "
            "`state_expires_at`, `used_at`, `created_at`, `expires_at`, "
            "`retention_status`, `scheduled_deletion_status`) "
            "VALUES (%s, %s, %s, %s, %s, NULL, %s, %s, 'ACTIVE', 'SCHEDULED')"
        )
        return self.execute_insert(
            sql,
            (
                state_hash,
                int(initiated_by_user_id),
                redirect_uri,
                requested_scopes,
                _naive_utc(state_expires_at),
                ts,
                _naive_utc(expires_at),
            ),
            connection=connection,
        )

    def get_oauth_state_by_hash(self, state_hash: str, *, connection: Any | None = None) -> dict[str, Any] | None:
        sql = f"SELECT * FROM `{GMAIL_OAUTH_STATES_TABLE}` WHERE `state_hash` = %s LIMIT 1"
        return self.fetch_one(sql, (state_hash,), connection=connection)

    def consume_oauth_state(self, state_id: int, *, now: dt.datetime | None = None, connection: Any | None = None) -> bool:
        ts = _now_naive(now)
        sql = (
            f"UPDATE `{GMAIL_OAUTH_STATES_TABLE}` SET `used_at` = %s "
            "WHERE `id` = %s AND `used_at` IS NULL"
        )
        return self.execute(sql, (ts, int(state_id)), connection=connection) > 0

    def purge_unused_oauth_states(self, *, connection: Any | None = None) -> int:
        sql = f"DELETE FROM `{GMAIL_OAUTH_STATES_TABLE}` WHERE `used_at` IS NULL"
        return self.execute(sql, (), connection=connection)

    # ------------------------------------------------------------------
    # Outbound email delivery ledger
    # ------------------------------------------------------------------
    def count_deliveries_by_status(
        self,
        *,
        workbook_id: str | None = None,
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
        if workbook_id is not None:
            clauses.append("`workbook_id` = %s")
            params.append(workbook_id)
        sql = (
            f"SELECT `delivery_status`, COUNT(*) AS `cnt` FROM `{EMAIL_DELIVERIES_TABLE}` "
            f"WHERE {' AND '.join(clauses)} GROUP BY `delivery_status`"
        )
        rows = self.fetch_all(sql, tuple(params), connection=connection)
        counts = {
            "PENDING": 0,
            "PROCESSING": 0,
            "SENT": 0,
            "RETRY": 0,
            "FAILED": 0,
            "CANCELLED": 0,
            "BLOCKED": 0,
            "total": 0,
        }
        for r in rows:
            st = str(r.get("delivery_status") or "").upper()
            cnt = int(r.get("cnt") or 0)
            if st in counts:
                counts[st] = cnt
            counts["total"] += cnt
        return counts

    def list_deliveries(
        self,
        *,
        status_filter: str = "",
        notification_type: str = "",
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
        if status_filter:
            clauses.append("`delivery_status` = %s")
            params.append(status_filter.upper())
        if notification_type:
            clauses.append("`notification_type` = %s")
            params.append(notification_type.upper())
        safe_limit = max(1, min(int(limit or 100), 250))
        params.append(safe_limit)
        sql = (
            f"SELECT * FROM `{EMAIL_DELIVERIES_TABLE}` "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY `created_at` DESC, `id` DESC LIMIT %s"
        )
        return self.fetch_all(sql, tuple(params), connection=connection)

    def get_delivery_by_id(self, delivery_id: int, *, now: dt.datetime | None = None, connection: Any | None = None) -> dict[str, Any] | None:
        ts = _now_naive(now)
        sql = (
            f"SELECT * FROM `{EMAIL_DELIVERIES_TABLE}` "
            "WHERE `id` = %s AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' LIMIT 1"
        )
        return self.fetch_one(sql, (int(delivery_id), ts), connection=connection)

    def claim_next_delivery(
        self,
        *,
        worker_id: str,
        now: dt.datetime | None = None,
    ) -> dict[str, Any] | None:
        ts = _now_naive(now)
        claim_token = uuid.uuid4().hex
        with self.transaction() as conn:
            row = self.fetch_one(
                f"SELECT * FROM `{EMAIL_DELIVERIES_TABLE}` "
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
                f"UPDATE `{EMAIL_DELIVERIES_TABLE}` SET "
                "`delivery_status` = 'PROCESSING', `worker_id` = %s, `claim_token` = %s, "
                "`claimed_at` = %s, `attempted_at` = %s, `attempt_count` = `attempt_count` + 1 "
                "WHERE `id` = %s",
                (worker_id[:120], claim_token, ts, ts, int(row["id"])),
                connection=conn,
            )
            return self.fetch_one(
                f"SELECT * FROM `{EMAIL_DELIVERIES_TABLE}` WHERE `id` = %s LIMIT 1",
                (int(row["id"]),),
                connection=conn,
            )

    def mark_delivery_outcome(
        self,
        *,
        delivery_id: int,
        claim_token: str,
        status: str,
        provider_message_id: str | None = None,
        uncertain_outcome: bool = False,
        error_code: str | None = None,
        error_summary: str | None = None,
        next_retry_at: dt.datetime | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        ts = _now_naive(now)
        completed = ts if status in {"SENT", "FAILED", "CANCELLED", "BLOCKED"} else None
        sql = (
            f"UPDATE `{EMAIL_DELIVERIES_TABLE}` SET "
            "`delivery_status` = %s, `provider_message_id` = COALESCE(%s, `provider_message_id`), "
            "`uncertain_outcome` = %s, `error_code` = %s, `error_summary` = %s, "
            "`next_retry_at` = %s, `completed_at` = COALESCE(%s, `completed_at`), "
            "`claim_token` = NULL, `worker_id` = NULL "
            "WHERE `id` = %s AND `claim_token` = %s"
        )
        return (
            self.execute(
                sql,
                (
                    status,
                    provider_message_id[:128] if provider_message_id else None,
                    1 if uncertain_outcome else 0,
                    error_code[:64] if error_code else None,
                    error_summary[:500] if error_summary else None,
                    _naive_utc(next_retry_at),
                    completed,
                    int(delivery_id),
                    claim_token,
                ),
                connection=connection,
            )
            > 0
        )

    def reset_delivery_for_retry(self, delivery_id: int, *, connection: Any | None = None) -> int:
        sql = (
            f"UPDATE `{EMAIL_DELIVERIES_TABLE}` SET "
            "`delivery_status` = 'PENDING', `next_retry_at` = NULL, `claim_token` = NULL, "
            "`worker_id` = NULL, `uncertain_outcome` = 0, `error_code` = NULL, `error_summary` = NULL "
            "WHERE `id` = %s"
        )
        return self.execute(sql, (int(delivery_id),), connection=connection)

    # ------------------------------------------------------------------
    # Incoming renewal messages (deduplicated on connection_key + gmail_message_id)
    # ------------------------------------------------------------------
    def find_incoming_by_gmail_id(
        self,
        *,
        connection_key: str,
        gmail_message_id: str,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        sql = (
            f"SELECT * FROM `{INCOMING_MESSAGES_TABLE}` "
            "WHERE `connection_key` = %s AND `gmail_message_id` = %s LIMIT 1"
        )
        row = self.fetch_one(sql, (connection_key, gmail_message_id[:128]), connection=connection)
        if row:
            row["attachment_summary_json"] = _decode_json(row.get("attachment_summary_json"), [])
        return row

    def insert_incoming_message(
        self,
        *,
        connection_key: str,
        source_channel: str,
        gmail_message_id: str,
        gmail_thread_id: str | None,
        in_reply_to: str | None,
        sender_email: str | None,
        sender_auth_header_status: str,
        contact_id: int | None,
        auth_result: str,
        rejection_reason: str | None,
        raw_subject: str | None,
        sanitized_body_preview: str | None,
        extracted_payload: dict[str, Any],
        response_category: str,
        injection_flags: list[str],
        matched_workbook_id: str | None,
        matched_asset_id: int | None,
        renewal_type: str | None,
        expiry_cycle: str | None,
        processing_status: str,
        attachment_rejected_count: int,
        attachment_summary: list[dict[str, Any]],
        received_at: dt.datetime,
        expires_at: dt.datetime,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> tuple[int | None, bool]:
        ts = _now_naive(now)
        existing = self.find_incoming_by_gmail_id(
            connection_key=connection_key,
            gmail_message_id=gmail_message_id,
            connection=connection,
        )
        if existing is not None:
            return int(existing["id"]), False
        sql = (
            f"INSERT INTO `{INCOMING_MESSAGES_TABLE}` "
            "(`connection_key`, `source_channel`, `gmail_message_id`, `gmail_thread_id`, `in_reply_to`, "
            "`sender_email`, `sender_auth_header_status`, `contact_id`, `auth_result`, `rejection_reason`, "
            "`raw_subject`, `sanitized_body_preview`, `extracted_payload_json`, `response_category`, "
            "`injection_flags_json`, `matched_workbook_id`, `matched_asset_id`, `renewal_type`, `expiry_cycle`, "
            "`processing_status`, `attachment_rejected_count`, `attachment_summary_json`, "
            "`received_at`, `processed_at`, `created_at`, `expires_at`, "
            "`retention_status`, `scheduled_deletion_status`) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED')"
        )
        try:
            new_id = self.execute_insert(
                sql,
                (
                    connection_key,
                    source_channel,
                    gmail_message_id[:128],
                    gmail_thread_id[:128] if gmail_thread_id else None,
                    in_reply_to[:255] if in_reply_to else None,
                    sender_email,
                    sender_auth_header_status,
                    contact_id,
                    auth_result,
                    rejection_reason[:500] if rejection_reason else None,
                    raw_subject[:255] if raw_subject else None,
                    sanitized_body_preview[:2000] if sanitized_body_preview else None,
                    json.dumps(extracted_payload or {}),
                    response_category,
                    json.dumps(list(injection_flags or [])),
                    matched_workbook_id,
                    matched_asset_id,
                    renewal_type,
                    expiry_cycle,
                    processing_status,
                    max(0, int(attachment_rejected_count)),
                    json.dumps(list(attachment_summary or [])),
                    _naive_utc(received_at),
                    ts,
                    ts,
                    _naive_utc(expires_at),
                ),
                connection=connection,
            )
            return new_id, True
        except Exception as exc:
            if "1062" in str(exc) or "duplicate" in str(exc).lower():
                dup = self.find_incoming_by_gmail_id(
                    connection_key=connection_key,
                    gmail_message_id=gmail_message_id,
                    connection=connection,
                )
                return (int(dup["id"]) if dup else None), False
            raise
