"""PyMySQL repository for `audit_logs` (Phase 3.1 — zero SQLAlchemy imports).

Enforces:
- Strict 10-day Option B retention on all audit records (no permanent archive).
- Parameterized `%s` queries and column allowlisting.
- Redaction of secrets, OTP codes, passwords, OAuth tokens, and API keys from summaries.
- Caller-owned transactions via `connection=`.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from app.repositories.base_repository import BaseRepository

AUDIT_LOGS_TABLE = "audit_logs"

AUDIT_LOG_COLUMNS: frozenset[str] = frozenset(
    {
        "id",
        "actor_id",
        "actor_identity",
        "action",
        "target_type",
        "target_id",
        "action_summary",
        "status",
        "timestamp",
        "created_at",
        "expires_at",
        "retention_status",
        "scheduled_deletion_status",
    }
)

_SENSITIVE_KV_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|otp|code|api[_-]?key|access[_-]?token|refresh[_-]?token)\s*[:=]\s*[^\s,;]+"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")


def sanitize_audit_text(text: str | None, *, max_length: int = 500) -> str:
    """Strip secret/OTP/token values before persisting audit summaries."""
    if not text:
        return ""
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", str(text))
    cleaned = _SENSITIVE_KV_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", cleaned)
    return cleaned[:max_length]


def _to_naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def _now_naive_utc(now: dt.datetime | None = None) -> dt.datetime:
    return _to_naive_utc(now) or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


class AuditLogRepository(BaseRepository):
    """Parameterized MySQL repository for `audit_logs`."""

    TABLE_NAME = AUDIT_LOGS_TABLE
    ALLOWED_TABLES = frozenset({AUDIT_LOGS_TABLE})
    ALLOWED_COLUMNS = AUDIT_LOG_COLUMNS

    def create_log(
        self,
        *,
        actor_identity: str,
        action: str,
        target_type: str,
        target_id: str | None = None,
        status: str = "SUCCESS",
        action_summary: str = "",
        actor_id: int | None = None,
        retention_days: int = 10,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        capped_days = min(max(int(retention_days), 1), 10)
        expires = ts + dt.timedelta(days=capped_days)

        sql = (
            f"INSERT INTO `{AUDIT_LOGS_TABLE}` "
            "(`actor_id`, `actor_identity`, `action`, `target_type`, `target_id`, "
            "`action_summary`, `status`, `timestamp`, `created_at`, `expires_at`, "
            "`retention_status`, `scheduled_deletion_status`) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED')"
        )
        return self.execute_insert(
            sql,
            (
                int(actor_id) if actor_id is not None else None,
                str(actor_identity or "system")[:255],
                str(action or "UNKNOWN")[:100],
                str(target_type or "system")[:64],
                str(target_id)[:100] if target_id is not None else None,
                sanitize_audit_text(action_summary, max_length=500),
                str(status or "SUCCESS")[:32],
                ts,
                ts,
                expires,
            ),
            connection=connection,
        )

    def record_event(
        self,
        *,
        actor_identity: str,
        action: str,
        target_type: str,
        target_id: str | None = None,
        status: str = "SUCCESS",
        summary: str = "",
        actor_id: int | None = None,
        retention_days: int = 10,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        """Convenience wrapper around `create_log` using `summary=`."""
        return self.create_log(
            actor_identity=actor_identity,
            action=action,
            target_type=target_type,
            target_id=target_id,
            status=status,
            action_summary=summary,
            actor_id=actor_id,
            retention_days=retention_days,
            now=now,
            connection=connection,
        )

    def list_recent(
        self,
        *,
        limit: int = 100,
        action: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
        include_expired: bool = False,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_expired:
            clauses.append(
                "`expires_at` > %s AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED'"
            )
            params.append(_now_naive_utc(now))
        if action:
            clauses.append("`action` = %s")
            params.append(str(action)[:100])
        if target_type:
            clauses.append("`target_type` = %s")
            params.append(str(target_type)[:64])
        if target_id is not None:
            clauses.append("`target_id` = %s")
            params.append(str(target_id)[:100])

        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(int(limit), 1000))
        params.append(safe_limit)
        sql = (
            f"SELECT * FROM `{AUDIT_LOGS_TABLE}`{where_sql} "
            "ORDER BY `timestamp` DESC, `id` DESC LIMIT %s"
        )
        return self.fetch_all(sql, tuple(params), connection=connection)

    def count_active(
        self,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT COUNT(*) AS `cnt` FROM `{AUDIT_LOGS_TABLE}` "
            "WHERE `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED'"
        )
        row = self.fetch_one(sql, (ts,), connection=connection)
        return int(row["cnt"]) if row and row.get("cnt") is not None else 0

    def delete_expired(
        self,
        *,
        reference: dt.datetime | None = None,
        batch_size: int = 1000,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(reference)
        safe_batch = max(1, min(int(batch_size), 5000))
        total = 0
        while True:
            sql = (
                f"DELETE FROM `{AUDIT_LOGS_TABLE}` "
                "WHERE `expires_at` <= %s OR `retention_status` <> 'ACTIVE' "
                "LIMIT %s"
            )
            deleted = self.execute(sql, (ts, safe_batch), connection=connection)
            total += max(0, int(deleted or 0))
            if deleted < safe_batch:
                break
        return total
