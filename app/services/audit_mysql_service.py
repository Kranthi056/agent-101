"""Pure-PyMySQL audit logging service helper (Phase 3.1 — zero SQLAlchemy imports)."""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any, Callable

from app.repositories.audit_log_repository import AuditLogRepository

_LOGGER = logging.getLogger(__name__)


def record_audit_event_mysql(
    *,
    pool: Any,
    actor_email: str,
    action: str,
    entity_type: str,
    entity_id: str | None = None,
    status: str = "SUCCESS",
    summary: str = "",
    actor_id: int | None = None,
    retention_days: int = 10,
    now: dt.datetime | None = None,
    connection: Any | None = None,
    repo: AuditLogRepository | None = None,
) -> int | None:
    """Persist a sanitized audit event into MySQL `audit_logs` (best-effort when unmigrated)."""
    target_repo = repo if repo is not None else AuditLogRepository(pool=pool)
    try:
        return target_repo.create_log(
            actor_identity=actor_email or "system",
            action=action,
            target_type=entity_type,
            target_id=entity_id,
            status=status,
            action_summary=summary,
            actor_id=actor_id,
            retention_days=retention_days,
            now=now,
            connection=connection,
        )
    except Exception:
        _LOGGER.debug(
            "Unable to write MySQL audit log entry for action=%s target_type=%s.",
            action,
            entity_type,
            exc_info=True,
        )
        return None


def build_audit_callback(
    pool: Any,
    *,
    repo: AuditLogRepository | None = None,
) -> Callable[..., None]:
    """Return a callback matching the legacy `audit_callback(actor_email, action, ...)` signature."""
    target_repo = repo if repo is not None else AuditLogRepository(pool=pool)

    def _callback(
        actor_email: str,
        action: str,
        entity_type: str,
        entity_id: str | None = None,
        status: str = "SUCCESS",
        summary: str = "",
        actor_id: int | None = None,
    ) -> None:
        record_audit_event_mysql(
            pool=pool,
            actor_email=actor_email,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            status=status,
            summary=summary,
            actor_id=actor_id,
            repo=target_repo,
        )

    return _callback
