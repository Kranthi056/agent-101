"""Pure-PyMySQL repository for conversations, messages, and message_processing_jobs (Phase 4.4).

Zero SQLAlchemy imports. Reuses existing tables from `003_operational_schema.sql`
(plus additive columns on `message_processing_jobs` from `007_phase4_4_to_4_8_schema.sql`).
Enforces:
- Atomic job claiming via `SELECT ... FOR UPDATE SKIP LOCKED`.
- Strict FIFO ordering per conversation (at most 1 active job per conversation).
- Strict ownership & 10-day retention filtering on every query.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from app.repositories.base_repository import BaseRepository
from app.services.chat_processing_core import (
    JOB_CLAIMED,
    JOB_COMPLETED,
    JOB_FAILED,
    JOB_PROCESSING,
    JOB_QUEUED,
    JOB_RETRY_PENDING,
)
from app.utils.time_utils import ensure_utc, to_ist_display, utc_now


def _to_naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def _serialize_dt(value: Any) -> str | None:
    if isinstance(value, dt.datetime):
        return to_ist_display(ensure_utc(value))
    return str(value) if value else None


def serialize_conversation(row: dict[str, Any], *, message_count: int = 0, last_preview: str = "") -> dict[str, Any]:
    return {
        "id": row["id"],
        "conversation_uid": row["conversation_uid"],
        "owner_user_id": row.get("owner_user_id"),
        "contact_id": row.get("contact_id"),
        "sender_identity": row.get("sender_identity"),
        "recipient_identity": row.get("recipient_identity") or "agent",
        "channel": row.get("channel") or "WEB_DASHBOARD",
        "subject": row.get("subject"),
        "status": row.get("status") or "AWAITING_PROCESSING",
        "asset_id": row.get("asset_id"),
        "asset_code": row.get("asset_code"),
        "message_count": int(message_count),
        "last_message_preview": (last_preview or "")[:140],
        "created_at": _serialize_dt(row.get("created_at")),
        "updated_at": _serialize_dt(row.get("updated_at")),
        "expires_at_display": _serialize_dt(row.get("expires_at")),
    }


def serialize_message(row: dict[str, Any], *, job: dict[str, Any] | None = None) -> dict[str, Any]:
    data = {
        "id": row["id"],
        "message_uid": row.get("message_uid"),
        "conversation_id": row.get("conversation_id"),
        "user_id": row.get("user_id"),
        "contact_id": row.get("contact_id"),
        "sender_identity": row.get("sender_identity"),
        "recipient_identity": row.get("recipient_identity") or "agent",
        "channel": row.get("channel") or "WEB_DASHBOARD",
        "asset_code": row.get("asset_code"),
        "message_direction": row.get("message_direction") or "INBOUND",
        "message_content": row.get("message_content") or "",
        "message_timestamp": _serialize_dt(row.get("message_timestamp")),
        "processing_status": row.get("processing_status") or "AWAITING_PROCESSING",
        "expires_at_display": _serialize_dt(row.get("expires_at")),
    }
    if job is not None:
        data["job"] = job
    return data


def serialize_chat_job_safe(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_uid": row["job_uid"],
        "conversation_id": row.get("conversation_id"),
        "message_id": row.get("message_id"),
        "response_message_id": row.get("response_message_id"),
        "correlation_id": row.get("correlation_id"),
        "status": row.get("status"),
        "model_name": row.get("model_name"),
        "attempt_count": int(row.get("attempt_count") or 0),
        "max_attempts": int(row.get("max_attempts") or 3),
        "last_error_code": row.get("last_error_code"),
        "last_error_summary": row.get("last_error_summary"),
        "last_error_retryable": bool(row.get("last_error_retryable")) if row.get("last_error_retryable") is not None else None,
        "renewal_case_code": row.get("renewal_case_code"),
        "created_at": _serialize_dt(row.get("created_at")),
        "updated_at": _serialize_dt(row.get("updated_at")),
        "completed_at": _serialize_dt(row.get("completed_at")),
        "next_retry_at": _serialize_dt(row.get("next_retry_at")),
    }


class ConversationRepository(BaseRepository):
    """Data access for conversations, conversation_logs, and message_processing_jobs."""

    def __init__(self, *, pool: Any) -> None:
        super().__init__(pool=pool)

    def create_conversation(
        self,
        *,
        owner_user_id: int | None,
        contact_id: int | None,
        sender_identity: str,
        channel: str,
        subject: str,
        status: str,
        asset_id: int | None,
        asset_code: str | None,
        created_at: dt.datetime,
        expires_at: dt.datetime,
        conversation_uid: str | None = None,
    ) -> dict[str, Any]:
        uid = conversation_uid or str(uuid.uuid4())
        now_naive = _to_naive_utc(created_at)
        exp_naive = _to_naive_utc(expires_at)
        with self._transaction() as conn:
            cur = conn.cursor()
            try:
                cur.execute(
                    "INSERT INTO `conversations` ("
                    "  `conversation_uid`, `owner_user_id`, `contact_id`, `sender_identity`, "
                    "  `recipient_identity`, `channel`, `subject`, `status`, `asset_id`, `asset_code`, "
                    "  `created_at`, `updated_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`"
                    ") VALUES (%s, %s, %s, %s, 'agent', %s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED')",
                    (
                        uid,
                        owner_user_id,
                        contact_id,
                        sender_identity[:255],
                        channel[:32],
                        subject[:160],
                        status[:32],
                        asset_id,
                        asset_code,
                        now_naive,
                        now_naive,
                        exp_naive,
                    ),
                )
                row_id = int(cur.lastrowid)
            finally:
                cur.close()
        return self.get_conversation_by_id(row_id) or {"id": row_id, "conversation_uid": uid}

    def get_conversation_by_id(self, conv_id: int, *, now: dt.datetime | None = None) -> dict[str, Any] | None:
        ref = _to_naive_utc(now or utc_now())
        return self.fetch_one(
            "SELECT * FROM `conversations` "
            "WHERE `id` = %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' AND `expires_at` > %s",
            (int(conv_id), ref),
        )

    def get_conversation_by_uid(self, conv_uid: str, *, now: dt.datetime | None = None) -> dict[str, Any] | None:
        ref = _to_naive_utc(now or utc_now())
        return self.fetch_one(
            "SELECT * FROM `conversations` "
            "WHERE `conversation_uid` = %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' AND `expires_at` > %s",
            (str(conv_uid).strip().lower(), ref),
        )

    def list_conversations_for_owner(
        self,
        *,
        owner_user_id: int | None,
        permitted_asset_codes: set[str] | None,
        is_admin: bool,
        q: str | None = None,
        asset_code: str | None = None,
        limit: int = 100,
        now: dt.datetime | None = None,
    ) -> list[dict[str, Any]]:
        ref = _to_naive_utc(now or utc_now())
        where = [
            "`retention_status` = 'ACTIVE'",
            "`scheduled_deletion_status` <> 'DELETED'",
            "`expires_at` > %s",
        ]
        params: list[Any] = [ref]
        if not is_admin:
            where.append("`owner_user_id` = %s")
            params.append(int(owner_user_id or -1))
            if permitted_asset_codes is not None:
                if permitted_asset_codes:
                    placeholders = ", ".join(["%s"] * len(permitted_asset_codes))
                    where.append(f"(`asset_code` IS NULL OR `asset_code` IN ({placeholders}))")
                    params.extend(sorted(permitted_asset_codes))
                else:
                    where.append("`asset_code` IS NULL")
        if asset_code:
            where.append("`asset_code` = %s")
            params.append(asset_code)
        if q and q.strip():
            like = f"%{q.strip()[:120].replace(chr(92), chr(92)*2).replace('%', chr(92)+'%').replace('_', chr(92)+'_')}%"
            where.append("(`subject` LIKE %s OR `asset_code` LIKE %s OR `conversation_uid` LIKE %s)")
            params.extend([like, like, like])
        safe_limit = max(1, min(int(limit), 200))
        params.append(safe_limit)
        sql = (
            "SELECT * FROM `conversations` WHERE "
            + " AND ".join(where)
            + " ORDER BY `updated_at` DESC, `id` DESC LIMIT %s"
        )
        return self.fetch_all(sql, tuple(params))

    def update_conversation_status(self, conv_id: int, status: str, *, updated_at: dt.datetime | None = None) -> None:
        ref = _to_naive_utc(updated_at or utc_now())
        self.execute(
            "UPDATE `conversations` SET `status` = %s, `updated_at` = %s WHERE `id` = %s",
            (status[:32], ref, int(conv_id)),
        )

    def delete_conversation(self, conv_id: int) -> int:
        return self.execute("DELETE FROM `conversations` WHERE `id` = %s", (int(conv_id),))

    def create_message(
        self,
        *,
        conversation_id: int,
        user_id: int | None,
        contact_id: int | None,
        sender_identity: str,
        recipient_identity: str,
        channel: str,
        asset_id: int | None,
        asset_code: str | None,
        direction: str,
        content: str,
        processing_status: str,
        created_at: dt.datetime,
        expires_at: dt.datetime,
        message_uid: str | None = None,
    ) -> dict[str, Any]:
        uid = message_uid or str(uuid.uuid4())
        now_naive = _to_naive_utc(created_at)
        exp_naive = _to_naive_utc(expires_at)
        with self._transaction() as conn:
            cur = conn.cursor()
            try:
                cur.execute(
                    "INSERT INTO `conversation_logs` ("
                    "  `message_uid`, `conversation_id`, `user_id`, `contact_id`, "
                    "  `sender_identity`, `recipient_identity`, `channel`, `asset_id`, `asset_code`, "
                    "  `message_direction`, `message_content`, `message_timestamp`, `processing_status`, "
                    "  `created_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`"
                    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED')",
                    (
                        uid,
                        int(conversation_id),
                        user_id,
                        contact_id,
                        sender_identity[:255],
                        recipient_identity[:120],
                        channel[:32],
                        asset_id,
                        asset_code,
                        direction[:16],
                        content,
                        now_naive,
                        processing_status[:32],
                        now_naive,
                        exp_naive,
                    ),
                )
                row_id = int(cur.lastrowid)
            finally:
                cur.close()
        return self.get_message_by_id(row_id) or {"id": row_id, "message_uid": uid}

    def get_message_by_id(self, msg_id: int, *, now: dt.datetime | None = None) -> dict[str, Any] | None:
        ref = _to_naive_utc(now or utc_now())
        return self.fetch_one(
            "SELECT * FROM `conversation_logs` "
            "WHERE `id` = %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' AND `expires_at` > %s",
            (int(msg_id), ref),
        )

    def list_messages_for_conversation(
        self,
        conversation_id: int,
        *,
        up_to_message_id: int | None = None,
        now: dt.datetime | None = None,
    ) -> list[dict[str, Any]]:
        ref = _to_naive_utc(now or utc_now())
        if up_to_message_id is not None:
            return self.fetch_all(
                "SELECT * FROM `conversation_logs` "
                "WHERE `conversation_id` = %s AND `id` <= %s "
                "AND `retention_status` = 'ACTIVE' AND `scheduled_deletion_status` <> 'DELETED' "
                "AND `expires_at` > %s "
                "ORDER BY `message_timestamp` ASC, `id` ASC",
                (int(conversation_id), int(up_to_message_id), ref),
            )
        return self.fetch_all(
            "SELECT * FROM `conversation_logs` "
            "WHERE `conversation_id` = %s "
            "AND `retention_status` = 'ACTIVE' AND `scheduled_deletion_status` <> 'DELETED' "
            "AND `expires_at` > %s "
            "ORDER BY `message_timestamp` ASC, `id` ASC",
            (int(conversation_id), ref),
        )

    def count_messages(self, conversation_id: int, *, now: dt.datetime | None = None) -> int:
        ref = _to_naive_utc(now or utc_now())
        row = self.fetch_one(
            "SELECT COUNT(*) AS `cnt` FROM `conversation_logs` "
            "WHERE `conversation_id` = %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' AND `expires_at` > %s",
            (int(conversation_id), ref),
        )
        return int((row or {}).get("cnt") or 0)

    def update_message_status(self, message_id: int, status: str) -> None:
        self.execute(
            "UPDATE `conversation_logs` SET `processing_status` = %s WHERE `id` = %s",
            (status[:32], int(message_id)),
        )

    def find_job_by_idempotency(
        self,
        *,
        idempotency_key: str,
        owner_user_id: int | None = None,
        conversation_id: int | None = None,
    ) -> dict[str, Any] | None:
        where = ["`idempotency_key` = %s"]
        params: list[Any] = [idempotency_key]
        if owner_user_id is not None:
            where.append("`owner_user_id` = %s")
            params.append(int(owner_user_id))
        if conversation_id is not None:
            where.append("`conversation_id` = %s")
            params.append(int(conversation_id))
        return self.fetch_one(
            "SELECT * FROM `message_processing_jobs` WHERE " + " AND ".join(where) + " LIMIT 1",
            tuple(params),
        )

    def get_job_by_uid(self, job_uid: str, *, now: dt.datetime | None = None) -> dict[str, Any] | None:
        ref = _to_naive_utc(now or utc_now())
        return self.fetch_one(
            "SELECT * FROM `message_processing_jobs` "
            "WHERE `job_uid` = %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' AND `expires_at` > %s",
            (str(job_uid).strip(), ref),
        )

    def get_job_by_id(self, job_id: int) -> dict[str, Any] | None:
        return self.fetch_one("SELECT * FROM `message_processing_jobs` WHERE `id` = %s", (int(job_id),))

    def list_jobs_for_conversation(self, conversation_id: int, *, now: dt.datetime | None = None) -> list[dict[str, Any]]:
        ref = _to_naive_utc(now or utc_now())
        return self.fetch_all(
            "SELECT * FROM `message_processing_jobs` "
            "WHERE `conversation_id` = %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' AND `expires_at` > %s "
            "ORDER BY `created_at` ASC, `id` ASC",
            (int(conversation_id), ref),
        )

    def enqueue_job(
        self,
        *,
        conversation_id: int,
        message_id: int,
        owner_user_id: int | None,
        contact_id: int | None,
        idempotency_key: str,
        status: str,
        model_name: str,
        max_attempts: int,
        correlation_id: str | None,
        created_at: dt.datetime,
        expires_at: dt.datetime,
    ) -> tuple[dict[str, Any], bool]:
        existing = self.fetch_one(
            "SELECT * FROM `message_processing_jobs` "
            "WHERE `message_id` = %s OR `idempotency_key` = %s LIMIT 1",
            (int(message_id), idempotency_key),
        )
        if existing is not None:
            return existing, False

        job_uid = str(uuid.uuid4())
        corr = (correlation_id or str(uuid.uuid4()))[:64]
        now_naive = _to_naive_utc(created_at)
        exp_naive = _to_naive_utc(expires_at)
        next_retry = now_naive if status == JOB_QUEUED else None

        with self._transaction() as conn:
            cur = conn.cursor()
            try:
                cur.execute(
                    "INSERT INTO `message_processing_jobs` ("
                    "  `job_uid`, `conversation_id`, `message_id`, `owner_user_id`, `contact_id`, "
                    "  `idempotency_key`, `correlation_id`, `status`, `model_name`, "
                    "  `attempt_count`, `max_attempts`, `next_retry_at`, "
                    "  `created_at`, `updated_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`"
                    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 0, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED')",
                    (
                        job_uid,
                        int(conversation_id),
                        int(message_id),
                        owner_user_id,
                        contact_id,
                        idempotency_key[:64],
                        corr,
                        status[:32],
                        model_name[:80],
                        int(max_attempts),
                        next_retry,
                        now_naive,
                        now_naive,
                        exp_naive,
                    ),
                )
                row_id = int(cur.lastrowid)
            except Exception:
                # Race-safe idempotency fallback
                found = self.fetch_one(
                    "SELECT * FROM `message_processing_jobs` "
                    "WHERE `message_id` = %s OR `idempotency_key` = %s LIMIT 1",
                    (int(message_id), idempotency_key),
                )
                if found is not None:
                    return found, False
                raise
            finally:
                cur.close()
        return self.get_job_by_id(row_id) or {"id": row_id, "job_uid": job_uid, "status": status}, True

    def recover_expired_leases(self, *, now: dt.datetime | None = None, stale_seconds: int = 180) -> int:
        ref = _to_naive_utc(now or utc_now())
        cutoff = ref - dt.timedelta(seconds=max(30, int(stale_seconds)))
        with self._transaction() as conn:
            cur = conn.cursor()
            try:
                cur.execute(
                    "SELECT `id`, `attempt_count`, `max_attempts`, `message_id` "
                    "FROM `message_processing_jobs` "
                    "WHERE `retention_status` = 'ACTIVE' "
                    "AND `status` IN (%s, %s) "
                    "AND ((`lease_expires_at` IS NOT NULL AND `lease_expires_at` <= %s) "
                    "     OR (`lease_expires_at` IS NULL AND `claimed_at` IS NOT NULL AND `claimed_at` <= %s)) "
                    "FOR UPDATE SKIP LOCKED",
                    (JOB_CLAIMED, JOB_PROCESSING, ref, cutoff),
                )
                rows = list(cur.fetchall() or [])
                for row in rows:
                    attempts = int(row.get("attempt_count") or 0)
                    max_att = int(row.get("max_attempts") or 3)
                    if attempts >= max_att:
                        cur.execute(
                            "UPDATE `message_processing_jobs` "
                            "SET `status` = %s, `claim_token` = NULL, `lease_expires_at` = NULL, "
                            "`last_error_code` = 'STALE_CLAIM_EXHAUSTED', "
                            "`last_error_summary` = 'Worker stopped unexpectedly and retry limit was reached.', "
                            "`last_error_retryable` = 0, `updated_at` = %s "
                            "WHERE `id` = %s",
                            (JOB_FAILED, ref, int(row["id"])),
                        )
                        cur.execute(
                            "UPDATE `conversation_logs` SET `processing_status` = %s WHERE `id` = %s",
                            (JOB_FAILED, int(row["message_id"])),
                        )
                    else:
                        cur.execute(
                            "UPDATE `message_processing_jobs` "
                            "SET `status` = %s, `next_retry_at` = %s, `claim_token` = NULL, `lease_expires_at` = NULL, "
                            "`last_error_code` = 'WORKER_INTERRUPTED', "
                            "`last_error_summary` = 'Recovered from interrupted worker; queued for safe retry.', "
                            "`last_error_retryable` = 1, `updated_at` = %s "
                            "WHERE `id` = %s",
                            (JOB_RETRY_PENDING, ref, ref, int(row["id"])),
                        )
                        cur.execute(
                            "UPDATE `conversation_logs` SET `processing_status` = %s WHERE `id` = %s",
                            (JOB_RETRY_PENDING, int(row["message_id"])),
                        )
                return len(rows)
            finally:
                cur.close()

    def claim_next_job(
        self,
        *,
        worker_id: str,
        lease_seconds: int = 120,
        now: dt.datetime | None = None,
    ) -> dict[str, Any] | None:
        """Atomically claim one ready chat job using FOR UPDATE SKIP LOCKED.

        Respects per-conversation FIFO: skips conversations that already have an active job.
        """
        ref = _to_naive_utc(now or utc_now())
        lease_until = ref + dt.timedelta(seconds=max(30, int(lease_seconds)))
        claim_token = uuid.uuid4().hex
        with self._transaction() as conn:
            cur = conn.cursor()
            try:
                cur.execute(
                    "SELECT j.* FROM `message_processing_jobs` j "
                    "WHERE j.`retention_status` = 'ACTIVE' "
                    "AND j.`expires_at` > %s "
                    "AND j.`status` IN (%s, %s) "
                    "AND (j.`next_retry_at` IS NULL OR j.`next_retry_at` <= %s) "
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM `message_processing_jobs` busy "
                    "  WHERE busy.`conversation_id` = j.`conversation_id` "
                    "  AND busy.`status` IN (%s, %s) "
                    "  AND busy.`id` <> j.`id`"
                    ") "
                    "ORDER BY j.`created_at` ASC, j.`id` ASC "
                    "LIMIT 1 "
                    "FOR UPDATE SKIP LOCKED",
                    (ref, JOB_QUEUED, JOB_RETRY_PENDING, ref, JOB_CLAIMED, JOB_PROCESSING),
                )
                row = cur.fetchone()
                if not row:
                    return None
                new_attempts = int(row.get("attempt_count") or 0) + 1
                cur.execute(
                    "UPDATE `message_processing_jobs` "
                    "SET `status` = %s, `worker_id` = %s, `claim_token` = %s, "
                    "`claimed_at` = %s, `started_at` = %s, `lease_expires_at` = %s, "
                    "`attempt_count` = %s, `updated_at` = %s "
                    "WHERE `id` = %s AND `status` IN (%s, %s)",
                    (
                        JOB_PROCESSING,
                        worker_id[:120],
                        claim_token,
                        ref,
                        ref,
                        lease_until,
                        new_attempts,
                        ref,
                        int(row["id"]),
                        JOB_QUEUED,
                        JOB_RETRY_PENDING,
                    ),
                )
                if cur.rowcount == 0:
                    return None
                cur.execute(
                    "UPDATE `conversation_logs` SET `processing_status` = %s WHERE `id` = %s",
                    (JOB_PROCESSING, int(row["message_id"])),
                )
                row["status"] = JOB_PROCESSING
                row["worker_id"] = worker_id[:120]
                row["claim_token"] = claim_token
                row["lease_expires_at"] = lease_until
                row["attempt_count"] = new_attempts
                return row
            finally:
                cur.close()

    def mark_job_retry_or_failed(
        self,
        *,
        job_id: int,
        claim_token: str,
        message_id: int,
        status: str,
        error_code: str,
        error_summary: str,
        retryable: bool,
        next_retry_at: dt.datetime | None = None,
        now: dt.datetime | None = None,
    ) -> bool:
        ref = _to_naive_utc(now or utc_now())
        nr = _to_naive_utc(next_retry_at) if next_retry_at else None
        with self._transaction() as conn:
            cur = conn.cursor()
            try:
                cur.execute(
                    "UPDATE `message_processing_jobs` "
                    "SET `status` = %s, `claim_token` = NULL, `lease_expires_at` = NULL, "
                    "`next_retry_at` = %s, `last_error_code` = %s, `last_error_summary` = %s, "
                    "`last_error_retryable` = %s, `updated_at` = %s "
                    "WHERE `id` = %s AND `claim_token` = %s",
                    (
                        status[:32],
                        nr,
                        error_code[:64],
                        error_summary[:500],
                        1 if retryable else 0,
                        ref,
                        int(job_id),
                        claim_token,
                    ),
                )
                if cur.rowcount == 0:
                    return False
                cur.execute(
                    "UPDATE `conversation_logs` SET `processing_status` = %s WHERE `id` = %s",
                    (status[:32], int(message_id)),
                )
                return True
            finally:
                cur.close()

    def complete_job_with_reply(
        self,
        *,
        job_id: int,
        claim_token: str,
        conversation_id: int,
        message_id: int,
        contact_id: int | None,
        recipient_identity: str,
        channel: str,
        asset_id: int | None,
        asset_code: str | None,
        reply_text: str,
        model_name: str,
        renewal_case_code: str | None,
        expires_at: dt.datetime,
        now: dt.datetime | None = None,
    ) -> dict[str, Any] | None:
        """Atomically persist outbound AI reply and complete job (idempotent on claim_token)."""
        ref = _to_naive_utc(now or utc_now())
        exp_naive = _to_naive_utc(expires_at)
        reply_uid = str(uuid.uuid4())
        with self._transaction() as conn:
            cur = conn.cursor()
            try:
                cur.execute(
                    "SELECT `id`, `response_message_id`, `status` FROM `message_processing_jobs` "
                    "WHERE `id` = %s AND `claim_token` = %s FOR UPDATE",
                    (int(job_id), claim_token),
                )
                locked = cur.fetchone()
                if not locked:
                    return None
                if locked.get("status") == JOB_COMPLETED and locked.get("response_message_id"):
                    return {"response_message_id": locked["response_message_id"], "deduplicated": True}

                cur.execute(
                    "INSERT INTO `conversation_logs` ("
                    "  `message_uid`, `conversation_id`, `user_id`, `contact_id`, "
                    "  `sender_identity`, `recipient_identity`, `channel`, `asset_id`, `asset_code`, "
                    "  `message_direction`, `message_content`, `message_timestamp`, `processing_status`, "
                    "  `created_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`"
                    ") VALUES (%s, %s, NULL, %s, 'agent', %s, %s, %s, %s, 'OUTBOUND', %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED')",
                    (
                        reply_uid,
                        int(conversation_id),
                        contact_id,
                        recipient_identity[:120],
                        channel[:32],
                        asset_id,
                        asset_code,
                        reply_text,
                        ref,
                        JOB_COMPLETED,
                        ref,
                        exp_naive,
                    ),
                )
                reply_id = int(cur.lastrowid)

                cur.execute(
                    "UPDATE `message_processing_jobs` "
                    "SET `status` = %s, `response_message_id` = %s, `model_name` = %s, "
                    "`renewal_case_code` = %s, `completed_at` = %s, `claim_token` = NULL, "
                    "`lease_expires_at` = NULL, `last_error_code` = NULL, `last_error_summary` = NULL, "
                    "`last_error_retryable` = NULL, `updated_at` = %s "
                    "WHERE `id` = %s AND `claim_token` = %s",
                    (
                        JOB_COMPLETED,
                        reply_id,
                        model_name[:80],
                        renewal_case_code[:64] if renewal_case_code else None,
                        ref,
                        ref,
                        int(job_id),
                        claim_token,
                    ),
                )
                cur.execute(
                    "UPDATE `conversation_logs` SET `processing_status` = %s WHERE `id` = %s",
                    (JOB_COMPLETED, int(message_id)),
                )
                cur.execute(
                    "UPDATE `conversations` SET `status` = 'OPEN', `updated_at` = %s WHERE `id` = %s",
                    (ref, int(conversation_id)),
                )
                return {"response_message_id": reply_id, "reply_message_uid": reply_uid, "deduplicated": False}
            finally:
                cur.close()

    def mark_queued_unconfigured(self, *, now: dt.datetime | None = None) -> int:
        ref = _to_naive_utc(now or utc_now())
        return self.execute(
            "UPDATE `message_processing_jobs` "
            "SET `status` = 'AI_NOT_CONFIGURED', `last_error_code` = 'AI_NOT_CONFIGURED', "
            "`last_error_summary` = 'GEMINI_API_KEY is not configured on the server.', `updated_at` = %s "
            "WHERE `retention_status` = 'ACTIVE' AND `status` = 'QUEUED'",
            (ref,),
        )

    def manual_retry_job(self, *, job_uid: str, target_status: str, now: dt.datetime | None = None) -> dict[str, Any] | None:
        ref = _to_naive_utc(now or utc_now())
        job = self.get_job_by_uid(job_uid, now=ref)
        if job is None:
            return None
        next_retry = ref if target_status == JOB_QUEUED else None
        self.execute(
            "UPDATE `message_processing_jobs` "
            "SET `status` = %s, `next_retry_at` = %s, `claim_token` = NULL, `lease_expires_at` = NULL, "
            "`last_error_code` = NULL, `last_error_summary` = NULL, `last_error_retryable` = NULL, `updated_at` = %s "
            "WHERE `id` = %s",
            (target_status[:32], next_retry, ref, int(job["id"])),
        )
        self.update_message_status(int(job["message_id"]), target_status)
        return self.get_job_by_id(int(job["id"]))

    def summarize_queue(self, *, now: dt.datetime | None = None, limit: int = 50) -> dict[str, Any]:
        ref = _to_naive_utc(now or utc_now())
        conv_row = self.fetch_one(
            "SELECT COUNT(*) AS `cnt` FROM `conversations` "
            "WHERE `retention_status` = 'ACTIVE' AND `scheduled_deletion_status` <> 'DELETED' AND `expires_at` > %s",
            (ref,),
        )
        count_rows = self.fetch_all(
            "SELECT `status`, COUNT(*) AS `cnt` FROM `message_processing_jobs` "
            "WHERE `retention_status` = 'ACTIVE' AND `scheduled_deletion_status` <> 'DELETED' AND `expires_at` > %s "
            "GROUP BY `status`",
            (ref,),
        )
        counts = {
            "QUEUED": 0,
            "CLAIMED": 0,
            "PROCESSING": 0,
            "COMPLETED": 0,
            "RETRY_PENDING": 0,
            "FAILED": 0,
            "AI_NOT_CONFIGURED": 0,
        }
        for r in count_rows:
            st = str(r.get("status") or "")
            counts[st] = int(r.get("cnt") or 0)
        recent = self.fetch_all(
            "SELECT * FROM `message_processing_jobs` "
            "WHERE `retention_status` = 'ACTIVE' AND `scheduled_deletion_status` <> 'DELETED' AND `expires_at` > %s "
            "ORDER BY `updated_at` DESC, `id` DESC LIMIT %s",
            (ref, max(1, min(int(limit), 100))),
        )
        return {
            "active_conversations": int((conv_row or {}).get("cnt") or 0),
            "counts": counts,
            "recent_jobs": [serialize_chat_job_safe(j) for j in recent],
        }
