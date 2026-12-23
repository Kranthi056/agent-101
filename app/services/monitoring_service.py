"""Daily scheduler lease, monitoring run execution, and reminder preparation service (Prompts 10 & 10.1).

Strict invariants:
- Never auto-started inside Flask web workers; invoked explicitly by
  ``scheduler_worker.py``, CLI commands, or authorised manual API calls.
- SQLite-safe DB-backed lease with random ``ownership_token`` and monotonic
  ``lease_generation`` fencing prevents split-brain ownership, stale renewals,
  or releasing another worker's lease.
- Active ``RUNNING`` leases (``lease_expires_at > now_utc``) are exempt from
  10-day retention purge; all operational data (workbooks, assets, runs, logs,
  notifications, audits, conversations) remains strictly 10-day purged.
- DB-unique ``schedule_slot_key`` (``"{workbook_id}:{YYYY-MM-DD}"``) prevents
  duplicate scheduled runs per workbook and IST calendar day.
- Bounded retry policy (``SCHEDULER_MAX_SLOT_ATTEMPTS``, default 2 = initial +
  1 recovery attempt for ``FAILED``/stale interrupted runs). Never retries
  ``COMPLETED``/``PARTIAL`` slots or retries indefinitely.
- Reuses ``status_service.compute_asset_statuses`` for all expiry calculations
  and ``ssl_inspector.inspect_certificate_tls`` for restricted exact-hostname
  SSL inspection (port 443, non-public IPs blocked).
- Pure network SSL checks run in a bounded ``ThreadPoolExecutor`` with plain
  Python config primitives (zero ``current_app`` or SQLAlchemy access inside
  worker threads) and a strict batch deadline with ``shutdown(wait=False)``.
- Re-verifies active non-expired workbook before persisting Phase B results and
  before committing, preventing stale writes into expired or replaced workbooks.
- Never modifies verified domain or SSL expiry dates automatically.
- Never creates ``RenewalEvent`` rows from scheduled monitoring runs.
- Prepares internal deduplicated ``PENDING`` reminders in ``NotificationLog``
  (channel ``DASHBOARD``, ``sent_at=None``). Does NOT send external messages.
"""

from __future__ import annotations

import logging
import uuid
from concurrent.futures import ThreadPoolExecutor, wait as futures_wait
from datetime import date, datetime, timedelta
from typing import Any

from flask import current_app
from sqlalchemy import desc, or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.asset import Asset
from app.models.monitoring import MonitoringLog, MonitoringRun, SchedulerLease
from app.models.notification import NotificationLog
from app.models.setting import get_setting_value
from app.models.user import ADMIN_ROLES
from app.models.workbook import Workbook, WorkbookState
from app.services.authorization_service import (
    PERM_SUBMIT_UPDATE,
    PERM_VIEW_ASSETS,
    get_permitted_asset_codes_for_user,
    user_has_all_assets,
    user_has_permission,
)
from app.services.monitoring_core import (
    DEFAULT_LEASE_KEY,
    DEFAULT_MONITORING_TIME,
    DEFAULT_TIMEZONE,
    LAST_RUN_FAILED,
    LAST_RUN_NONE,
    LAST_RUN_SUCCESS,
    MAX_SCHEDULED_ATTEMPTS,
    REMINDER_CHANNEL_DASHBOARD,
    REMINDER_RECIPIENT_DASHBOARD,
    RUN_COMPLETED,
    RUN_FAILED,
    RUN_PARTIAL,
    RUN_RUNNING,
    SOURCE_MANUAL,
    SOURCE_SCHEDULED,
    TYPE_DOMAIN_CALC,
    TYPE_SSL_INSPECT,
    WORKER_FAILED,
    WORKER_RUNNING,
    WORKER_STOPPED,
    build_expiry_cycle,
    calculate_reminder_stage,
    can_retry_scheduled_run,
    compute_current_slot_utc,
    compute_next_scheduled_run_utc,
    derive_scheduler_status,
    ensure_utc,
    is_root_domain_eligible,
    make_schedule_slot_key,
    parse_monitoring_time,
    should_run_catchup,
)
from app.services.retention_service import (
    prevent_expired_record_access,
    record_audit_event,
    stamp_retention_fields,
)
from app.services.ssl_inspector import (
    FAILED_OUTCOMES,
    OUTCOME_BLOCKED_NETWORK,
    SslInspectionResult,
    inspect_certificate_tls,
)
from app.services.ssl_reader_service import _cap_expiry, _queue_observed_ssl_change
from app.services.status_service import (
    STATUS_EXPIRED,
    STATUS_RENEWAL_PROGRESS,
    STATUS_RENEWAL_UPCOMING,
    STATUS_UNKNOWN,
    compute_asset_statuses,
    get_configured_threshold_days,
)
from app.services.workbook_service import WorkbookError, get_active_workbook, require_active_workbook
from app.utils.time_utils import get_today_ist, to_utc_iso, utc_now

logger = logging.getLogger(__name__)


class MonitoringError(Exception):
    """Structured error carrying HTTP status code and machine-readable code."""

    def __init__(self, message: str, status_code: int = 400, code: str = "MONITORING_ERROR"):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def get_scheduler_config() -> dict[str, Any]:
    """Read scheduler configuration combining app config and technical SystemSettings."""
    raw_time = get_setting_value("daily_monitoring_time", DEFAULT_MONITORING_TIME)
    hour, minute = parse_monitoring_time(raw_time)
    tz_name = (get_setting_value("default_timezone", DEFAULT_TIMEZONE) or DEFAULT_TIMEZONE).strip()
    return {
        "scheduler_enabled": bool(current_app.config.get("SCHEDULER_ENABLED", True)),
        "lease_seconds": max(int(current_app.config.get("SCHEDULER_LEASE_SECONDS", 120)), 30),
        "heartbeat_seconds": max(int(current_app.config.get("SCHEDULER_HEARTBEAT_SECONDS", 30)), 10),
        "ssl_max_workers": min(max(int(current_app.config.get("SCHEDULER_SSL_MAX_WORKERS", 4)), 1), 6),
        "catchup_enabled": bool(current_app.config.get("SCHEDULER_CATCHUP_ENABLED", True)),
        "stale_run_seconds": max(int(current_app.config.get("SCHEDULER_STALE_RUN_SECONDS", 900)), 60),
        "max_slot_attempts": max(
            1, min(int(current_app.config.get("SCHEDULER_MAX_SLOT_ATTEMPTS", MAX_SCHEDULED_ATTEMPTS)), 3)
        ),
        "ssl_batch_timeout_seconds": max(
            15, min(int(current_app.config.get("SCHEDULER_SSL_BATCH_TIMEOUT_SECONDS", 120)), 600)
        ),
        "configured_time_ist": f"{hour:02d}:{minute:02d}",
        "configured_timezone": tz_name or DEFAULT_TIMEZONE,
    }


def _lease_to_core_dict(lease: SchedulerLease | None) -> dict[str, Any] | None:
    if lease is None:
        return None
    return {
        "worker_id": lease.worker_id,
        "lease_generation": int(lease.lease_generation or 0),
        "worker_state": lease.worker_state,
        "last_run_status": lease.last_run_status,
        "lease_expires_at": lease.lease_expires_at,
        "heartbeat_at": lease.heartbeat_at,
        "last_run_id": lease.last_run_id,
        "last_run_at": lease.last_run_at,
        "last_success_at": lease.last_success_at,
        "last_completed_slot_date_ist": lease.last_completed_slot_date_ist,
        "last_completed_workbook_id": lease.last_completed_workbook_id,
        "last_error": lease.last_error,
    }


def _get_or_init_lease_row(lease_key: str = DEFAULT_LEASE_KEY) -> SchedulerLease | None:
    return SchedulerLease.query.filter_by(lease_key=lease_key).first()


def _verify_workbook_still_active(workbook_id: str, now_utc: datetime | None = None) -> bool:
    """Confirm the target workbook has not expired, been deleted, or been replaced."""
    ref = ensure_utc(now_utc) if now_utc is not None else utc_now()
    row = (
        db.session.query(Workbook.id)
        .filter(
            Workbook.id == workbook_id,
            Workbook.is_active.is_(True),
            Workbook.state == WorkbookState.ACTIVE.value,
            Workbook.retention_status == "ACTIVE",
            Workbook.scheduled_deletion_status != "DELETED",
            Workbook.expires_at > ref,
        )
        .first()
    )
    return row is not None


def _ownership_filters(
    worker_id: str,
    ownership_token: str | None = None,
    lease_generation: int | None = None,
    lease_key: str = DEFAULT_LEASE_KEY,
) -> list[Any]:
    conds: list[Any] = [
        SchedulerLease.lease_key == lease_key,
        SchedulerLease.worker_id == worker_id,
    ]
    if ownership_token is not None:
        conds.append(SchedulerLease.ownership_token == ownership_token)
    if lease_generation is not None:
        conds.append(SchedulerLease.lease_generation == int(lease_generation))
    return conds


def verify_lease_ownership(
    worker_id: str,
    *,
    ownership_token: str | None = None,
    lease_generation: int | None = None,
    lease_key: str = DEFAULT_LEASE_KEY,
) -> bool:
    """Return True strictly if this worker still holds a fresh RUNNING lease generation."""
    now = utc_now()
    conds = _ownership_filters(worker_id, ownership_token, lease_generation, lease_key)
    conds.extend(
        [
            SchedulerLease.worker_state == WORKER_RUNNING,
            SchedulerLease.lease_expires_at.is_not(None),
            SchedulerLease.lease_expires_at > now,
        ]
    )
    return db.session.query(SchedulerLease.id).filter(*conds).first() is not None


def acquire_scheduler_lease(
    worker_id: str,
    *,
    lease_seconds: int | None = None,
    lease_key: str = DEFAULT_LEASE_KEY,
) -> tuple[bool, SchedulerLease | None]:
    """Atomically acquire or recover an expired SQLite-backed worker lease.

    Assigns a fresh random ``ownership_token`` and increments ``lease_generation``
    on every successful acquisition so stale workers are fenced out.
    """
    cfg = get_scheduler_config()
    ttl = max(int(lease_seconds or cfg["lease_seconds"]), 30)
    now = utc_now()
    expires = now + timedelta(seconds=ttl)
    new_token = uuid.uuid4().hex
    next_run = compute_next_scheduled_run_utc(
        now, cfg["configured_time_ist"], cfg["configured_timezone"]
    )
    retention_meta = stamp_retention_fields(now)

    existing = _get_or_init_lease_row(lease_key)
    if existing is None:
        lease = SchedulerLease(
            lease_key=lease_key,
            worker_id=worker_id,
            ownership_token=new_token,
            lease_generation=1,
            worker_state=WORKER_RUNNING,
            last_run_status=LAST_RUN_NONE,
            lease_acquired_at=now,
            lease_expires_at=expires,
            heartbeat_at=now,
            next_scheduled_run_at=next_run,
            configured_time_ist=cfg["configured_time_ist"],
            configured_timezone=cfg["configured_timezone"],
            last_error=None,
            **retention_meta,
        )
        db.session.add(lease)
        try:
            db.session.commit()
            return True, lease
        except IntegrityError:
            db.session.rollback()
            existing = _get_or_init_lease_row(lease_key)

    if existing is None:
        return False, None

    expected_gen = int(existing.lease_generation or 0)
    next_gen = expected_gen + 1

    existing_wb_id = existing.last_completed_workbook_id
    clear_stale_wb_ref = bool(
        existing_wb_id is not None and not _verify_workbook_still_active(existing_wb_id, now)
    )
    update_values: dict[Any, Any] = {
        SchedulerLease.worker_id: worker_id,
        SchedulerLease.ownership_token: new_token,
        SchedulerLease.lease_generation: next_gen,
        SchedulerLease.worker_state: WORKER_RUNNING,
        SchedulerLease.lease_acquired_at: now,
        SchedulerLease.lease_expires_at: expires,
        SchedulerLease.heartbeat_at: now,
        SchedulerLease.configured_time_ist: cfg["configured_time_ist"],
        SchedulerLease.configured_timezone: cfg["configured_timezone"],
        SchedulerLease.next_scheduled_run_at: compute_next_scheduled_run_utc(
            now,
            cfg["configured_time_ist"],
            cfg["configured_timezone"],
            last_completed_slot_date=existing.last_completed_slot_date_ist,
        ),
        SchedulerLease.retention_status: "ACTIVE",
        SchedulerLease.scheduled_deletion_status: "SCHEDULED",
        SchedulerLease.expires_at: retention_meta["expires_at"],
    }
    if clear_stale_wb_ref:
        update_values[SchedulerLease.last_completed_workbook_id] = None

    # Conditional atomic update with generation check: only acquire if NOT actively
    # owned by another worker (or expired) AND generation has not raced forward.
    updated = (
        SchedulerLease.query.filter(
            SchedulerLease.id == existing.id,
            SchedulerLease.lease_generation == expected_gen,
            or_(
                SchedulerLease.worker_state != WORKER_RUNNING,
                SchedulerLease.lease_expires_at.is_(None),
                SchedulerLease.lease_expires_at <= now,
            ),
        ).update(
            update_values,
            synchronize_session=False,
        )
    )
    db.session.commit()
    db.session.expire_all()
    if not updated:
        return False, None
    refreshed = _get_or_init_lease_row(lease_key)
    return (
        refreshed is not None
        and refreshed.worker_id == worker_id
        and refreshed.ownership_token == new_token,
        refreshed,
    )


def renew_scheduler_lease(
    worker_id: str,
    *,
    ownership_token: str | None = None,
    lease_generation: int | None = None,
    lease_seconds: int | None = None,
    last_error: str | None = None,
    lease_key: str = DEFAULT_LEASE_KEY,
) -> bool:
    """Renew heartbeat and lease TTL ONLY for the verified active owner generation."""
    cfg = get_scheduler_config()
    ttl = max(int(lease_seconds or cfg["lease_seconds"]), 30)
    now = utc_now()
    expires = now + timedelta(seconds=ttl)
    retention_meta = stamp_retention_fields(now)

    conds = _ownership_filters(worker_id, ownership_token, lease_generation, lease_key)
    conds.extend(
        [
            SchedulerLease.worker_state == WORKER_RUNNING,
            SchedulerLease.lease_expires_at.is_not(None),
            SchedulerLease.lease_expires_at > now,
        ]
    )

    update_values: dict[Any, Any] = {
        SchedulerLease.heartbeat_at: now,
        SchedulerLease.lease_expires_at: expires,
        SchedulerLease.configured_time_ist: cfg["configured_time_ist"],
        SchedulerLease.configured_timezone: cfg["configured_timezone"],
        SchedulerLease.expires_at: retention_meta["expires_at"],
    }
    if last_error is not None:
        update_values[SchedulerLease.last_error] = str(last_error)[:500]

    updated = SchedulerLease.query.filter(*conds).update(update_values, synchronize_session=False)
    db.session.commit()
    return bool(updated)


def release_scheduler_lease(
    worker_id: str,
    *,
    ownership_token: str | None = None,
    lease_generation: int | None = None,
    worker_state: str = WORKER_STOPPED,
    last_error: str | None = None,
    lease_key: str = DEFAULT_LEASE_KEY,
) -> bool:
    """Cleanly release ONLY this worker's owned lease generation."""
    now = utc_now()
    state = worker_state if worker_state in {WORKER_STOPPED, WORKER_FAILED} else WORKER_STOPPED
    conds = _ownership_filters(worker_id, ownership_token, lease_generation, lease_key)

    update_values: dict[Any, Any] = {
        SchedulerLease.worker_state: state,
        SchedulerLease.ownership_token: None,
        SchedulerLease.lease_expires_at: now,
        SchedulerLease.heartbeat_at: now,
    }
    if last_error is not None:
        update_values[SchedulerLease.last_error] = str(last_error)[:500]
    updated = SchedulerLease.query.filter(*conds).update(update_values, synchronize_session=False)
    db.session.commit()
    return bool(updated)


def check_catchup_due(now_utc: datetime | None = None) -> tuple[bool, date, str]:
    """Return whether a missed scheduled daily slot should run for the active workbook."""
    cfg = get_scheduler_config()
    now = ensure_utc(now_utc) if now_utc is not None else utc_now()
    active_wb = get_active_workbook()
    lease = _get_or_init_lease_row(DEFAULT_LEASE_KEY)
    last_slot = lease.last_completed_slot_date_ist if lease else None
    last_wb_id = lease.last_completed_workbook_id if lease else None
    return should_run_catchup(
        now,
        last_slot,
        time_str=cfg["configured_time_ist"],
        tz_name=cfg["configured_timezone"],
        catchup_enabled=cfg["catchup_enabled"],
        has_active_workbook=active_wb is not None,
        active_workbook_id=active_wb.id if active_wb is not None else None,
        last_completed_workbook_id=last_wb_id,
    )


def _record_run_outcome_on_lease(
    run_record: MonitoringRun,
    *,
    worker_id: str | None,
    ownership_token: str | None,
    lease_generation: int | None,
    succeeded: bool,
    error_message: str | None = None,
) -> None:
    cfg = get_scheduler_config()
    now = utc_now()
    retention_meta = stamp_retention_fields(now)
    lease = _get_or_init_lease_row(DEFAULT_LEASE_KEY)
    outcome = LAST_RUN_SUCCESS if succeeded else LAST_RUN_FAILED

    if lease is None:
        lease = SchedulerLease(
            lease_key=DEFAULT_LEASE_KEY,
            worker_id=worker_id,
            ownership_token=ownership_token if worker_id else None,
            lease_generation=int(lease_generation or 0),
            worker_state=WORKER_RUNNING if worker_id else WORKER_STOPPED,
            last_run_status=outcome,
            heartbeat_at=now if worker_id else None,
            last_run_id=run_record.run_id,
            last_run_at=run_record.completed_at or now,
            last_success_at=(run_record.completed_at or now) if succeeded else None,
            last_completed_slot_date_ist=(
                run_record.scheduled_for_date_ist
                if run_record.trigger_source == SOURCE_SCHEDULED and succeeded
                else None
            ),
            last_completed_workbook_id=(
                run_record.workbook_id
                if run_record.trigger_source == SOURCE_SCHEDULED and succeeded
                else None
            ),
            configured_time_ist=cfg["configured_time_ist"],
            configured_timezone=cfg["configured_timezone"],
            last_error=error_message[:500] if error_message else None,
            **retention_meta,
        )
        lease.next_scheduled_run_at = compute_next_scheduled_run_utc(
            now,
            cfg["configured_time_ist"],
            cfg["configured_timezone"],
            last_completed_slot_date=lease.last_completed_slot_date_ist,
        )
        db.session.add(lease)
        return

    # For worker-initiated scheduled runs, never let a fenced/stale worker overwrite a newer owner
    if worker_id is not None:
        if lease.worker_id != worker_id:
            logger.warning("Skipping lease update: worker %s no longer owns lease.", worker_id)
            return
        if ownership_token is not None and lease.ownership_token != ownership_token:
            logger.warning("Skipping lease update: ownership token mismatch for worker %s.", worker_id)
            return
        if lease_generation is not None and int(lease.lease_generation or 0) != int(lease_generation):
            logger.warning("Skipping lease update: lease generation mismatch for worker %s.", worker_id)
            return

    lease.last_run_id = run_record.run_id
    lease.last_run_at = run_record.completed_at or now
    lease.last_run_status = outcome
    lease.configured_time_ist = cfg["configured_time_ist"]
    lease.configured_timezone = cfg["configured_timezone"]
    lease.expires_at = retention_meta["expires_at"]
    lease.retention_status = "ACTIVE"
    lease.scheduled_deletion_status = "SCHEDULED"
    if succeeded:
        lease.last_success_at = run_record.completed_at or now
        lease.last_error = None
        if run_record.trigger_source == SOURCE_SCHEDULED and run_record.scheduled_for_date_ist:
            lease.last_completed_slot_date_ist = run_record.scheduled_for_date_ist
            lease.last_completed_workbook_id = run_record.workbook_id
    elif error_message:
        lease.last_error = error_message[:500]
    lease.next_scheduled_run_at = compute_next_scheduled_run_utc(
        now,
        cfg["configured_time_ist"],
        cfg["configured_timezone"],
        last_completed_slot_date=lease.last_completed_slot_date_ist,
    )


def cancel_old_cycle_reminders(
    asset_id: int,
    renewal_type: str,
    new_expiry_date: date | None,
) -> int:
    """Cancel outdated PENDING reminders when a renewal is approved.

    Strictly isolates ``DOMAIN`` vs ``SSL`` reminder cycles so approving a
    domain renewal never cancels SSL reminders and vice versa.
    """
    if not asset_id or new_expiry_date is None:
        return 0
    kind = (renewal_type or "").strip().upper()
    if kind not in {"DOMAIN", "SSL"}:
        return 0

    new_cycle = build_expiry_cycle(kind, new_expiry_date)
    notif_type = f"{kind}_EXPIRY"

    outdated = NotificationLog.query.filter(
        NotificationLog.asset_id == asset_id,
        NotificationLog.notification_type == notif_type,
        NotificationLog.delivery_status == "PENDING",
        NotificationLog.expiry_cycle != new_cycle,
    ).all()

    cancelled = 0
    for row in outdated:
        row.delivery_status = "CANCELLED"
        row.error_message = f"Cancelled: verified {kind} expiry updated to {new_expiry_date.isoformat()}."
        row.sent_at = None
        cancelled += 1
    if cancelled:
        logger.info("Cancelled %d outdated %s reminders for asset_id=%s", cancelled, kind, asset_id)
    try:
        from app.services.email_delivery_service import cancel_old_cycle_email_deliveries

        cancelled += cancel_old_cycle_email_deliveries(asset_id, kind, new_expiry_date)
    except Exception:
        logger.exception("Failed to cancel outdated %s email deliveries for asset_id=%s", kind, asset_id)
    try:
        from app.services.push_delivery_service import cancel_old_cycle_push_deliveries

        cancelled += cancel_old_cycle_push_deliveries(asset_id, kind, new_expiry_date)
    except Exception:
        logger.exception("Failed to cancel outdated %s push deliveries for asset_id=%s", kind, asset_id)
    return cancelled


def prepare_expiry_reminders(
    workbook,
    asset: Asset,
    renewal_type: str,
    status_info: dict[str, Any],
    reference_date_ist: date,
) -> bool:
    """Prepare one deduplicated internal PENDING dashboard reminder if due.

    NO external messages are sent and ``sent_at`` stays ``None``.
    """
    kind = (renewal_type or "").strip().upper()
    if kind not in {"DOMAIN", "SSL"}:
        return False

    expiry_iso = status_info.get("expiry_date")
    if not expiry_iso:
        return False
    try:
        expiry_dt = date.fromisoformat(str(expiry_iso)[:10])
    except ValueError:
        return False

    days_rem = status_info.get("days_remaining")
    stage = calculate_reminder_stage(days_rem, reference_date_ist)
    if not stage:
        return False

    expiry_cycle = build_expiry_cycle(kind, expiry_dt)
    if not expiry_cycle:
        return False

    existing = NotificationLog.query.filter_by(
        asset_id=asset.id,
        expiry_cycle=expiry_cycle,
        notification_stage=stage,
        channel=REMINDER_CHANNEL_DASHBOARD,
        recipient=REMINDER_RECIPIENT_DASHBOARD,
    ).first()
    if existing is not None:
        return False

    now = utc_now()
    meta = stamp_retention_fields(now)
    meta["expires_at"] = _cap_expiry(
        meta["expires_at"],
        getattr(workbook, "expires_at", None),
        getattr(asset, "expires_at", None),
    )

    entry = NotificationLog(
        asset_id=asset.id,
        notification_type=f"{kind}_EXPIRY",
        expiry_cycle=expiry_cycle,
        notification_stage=stage,
        channel=REMINDER_CHANNEL_DASHBOARD,
        recipient=REMINDER_RECIPIENT_DASHBOARD,
        delivery_status="PENDING",
        sent_at=None,
        error_message=None,
        **meta,
    )
    try:
        with db.session.begin_nested():
            db.session.add(entry)
            db.session.flush()
        return True
    except IntegrityError:
        return False


def _mark_stale_runs_failed(workbook_id: str, stale_seconds: int, now: datetime) -> int:
    cutoff = now - timedelta(seconds=stale_seconds)
    stale = MonitoringRun.query.filter(
        MonitoringRun.workbook_id == workbook_id,
        MonitoringRun.status == RUN_RUNNING,
        MonitoringRun.started_at <= cutoff,
    ).all()
    for run in stale:
        run.status = RUN_FAILED
        run.completed_at = now
        run.error_message = (
            f"Marked failed automatically after exceeding stale run window ({stale_seconds}s)."
        )
    if stale:
        db.session.commit()
    return len(stale)


def _run_tls_check_safe(hostname: str, inspector_fn, tls_kwargs: dict[str, Any]) -> SslInspectionResult:
    """Execute a pure TLS network inspection inside a worker thread (no DB/Flask access)."""
    try:
        if tls_kwargs:
            return inspector_fn(hostname, **tls_kwargs)
        return inspector_fn(hostname)
    except TypeError:
        # Custom test stub inspector_fn accepting only (hostname,)
        try:
            return inspector_fn(hostname)
        except Exception as exc:
            logger.warning("SSL inspection raised unexpected error for %s: %s", hostname, exc)
            return SslInspectionResult(
                hostname=hostname,
                check_status="TLS_ERROR",
                verification_result="ERROR",
                checked_at_utc=utc_now(),
                hostname_verified=False,
                hostname_coverage_status="UNKNOWN",
                error_message=f"Inspection error: {str(exc)[:300]}",
            )
    except Exception as exc:
        logger.warning("SSL inspection raised unexpected error for %s: %s", hostname, exc)
        return SslInspectionResult(
            hostname=hostname,
            check_status="TLS_ERROR",
            verification_result="ERROR",
            checked_at_utc=utc_now(),
            hostname_verified=False,
            hostname_coverage_status="UNKNOWN",
            error_message=f"Inspection error: {str(exc)[:300]}",
        )


def _empty_summary(ref_date_ist: date, now: datetime) -> dict[str, Any]:
    return {
        "eligible_domains": 0,
        "skipped_subdomains": 0,
        "eligible_ssl_hostnames": 0,
        "ssl_inspected_success": 0,
        "ssl_inspected_failed": 0,
        "ssl_blocked": 0,
        "ssl_not_inspected": 0,
        "skipped_already_checked": 0,
        "pending_cert_changes": 0,
        "upcoming_domain_expiries": 0,
        "upcoming_ssl_expiries": 0,
        "expired_domain_count": 0,
        "expired_ssl_count": 0,
        "unknown_domain_count": 0,
        "unknown_ssl_count": 0,
        "reminders_prepared": 0,
        "started_at_utc": to_utc_iso(now),
        "completed_at_utc": None,
        "reference_date_ist": ref_date_ist.isoformat(),
    }


def _abort_run_for_expired_workbook(run_id: str, workbook_id: str, source: str, actor_user) -> dict[str, Any]:
    db.session.rollback()
    logger.warning(
        "Aborting %s monitoring run %s: workbook %s expired, deleted, or replaced mid-run.",
        source,
        run_id,
        workbook_id,
    )
    record_audit_event(
        actor_email=getattr(actor_user, "email", "system:scheduler"),
        actor_id=getattr(actor_user, "id", None),
        action="MONITORING_RUN_ABORTED_WORKBOOK_INVALID",
        entity_type="monitoring_run",
        entity_id=run_id,
        status="WARNING",
        summary=f"Aborted {source} monitoring run because workbook {workbook_id} was expired, deleted, or replaced.",
    )
    db.session.commit()
    return {
        "skipped": True,
        "reason": "WORKBOOK_NO_LONGER_ACTIVE",
        "run_id": run_id,
    }


def run_monitoring_cycle(
    trigger_source: str = SOURCE_SCHEDULED,
    *,
    actor_user=None,
    worker_id: str | None = None,
    ownership_token: str | None = None,
    lease_generation: int | None = None,
    schedule_slot_date_ist: date | None = None,
    inspector_fn=None,
    max_workers: int | None = None,
    reference_date_ist: date | None = None,
    allowed_asset_codes: set[str] | None = None,
) -> dict[str, Any]:
    """Execute one domain-calculation + restricted SSL inspection cycle.

    Enforces lease fencing (for worker runs), bounded retries on FAILED slots,
    active-workbook re-verification before committing, pure-thread TLS execution
    with plain config primitives, and strict batch timeout with safe shutdown.
    """
    source = (trigger_source or SOURCE_SCHEDULED).strip().upper()
    if source not in {SOURCE_SCHEDULED, SOURCE_MANUAL}:
        raise MonitoringError("Invalid trigger source.", 400, "INVALID_TRIGGER_SOURCE")

    if worker_id is not None and not verify_lease_ownership(
        worker_id, ownership_token=ownership_token, lease_generation=lease_generation
    ):
        logger.warning("Refusing to start %s run: worker %s lost lease ownership.", source, worker_id)
        return {"skipped": True, "reason": "LEASE_OWNERSHIP_LOST", "run": None}

    try:
        wb = require_active_workbook()
    except WorkbookError as exc:
        raise MonitoringError(str(exc), exc.status_code, "NO_ACTIVE_WORKBOOK") from exc

    cfg = get_scheduler_config()
    now = utc_now()
    ref_date_ist = reference_date_ist or get_today_ist()
    slot_date_ist = schedule_slot_date_ist
    if source == SOURCE_SCHEDULED and slot_date_ist is None:
        slot_date_ist, _slot_utc, _due = compute_current_slot_utc(
            now, cfg["configured_time_ist"], cfg["configured_timezone"]
        )

    slot_key = (
        make_schedule_slot_key(wb.id, slot_date_ist)
        if source == SOURCE_SCHEDULED and slot_date_ist
        else None
    )

    # 1. Recover stale RUNNING runs BEFORE checking slot occupancy so crashes never block recovery
    _mark_stale_runs_failed(wb.id, cfg["stale_run_seconds"], now)

    # 2. Check existing scheduled slot and enforce bounded retry policy
    retrying_run: MonitoringRun | None = None
    if slot_key:
        existing_slot = MonitoringRun.query.filter_by(schedule_slot_key=slot_key).first()
        if existing_slot is not None:
            can_retry, retry_reason = can_retry_scheduled_run(
                existing_slot.status,
                existing_slot.attempt_count,
                max_attempts=cfg["max_slot_attempts"],
            )
            if not can_retry:
                return {
                    "skipped": True,
                    "reason": retry_reason,
                    "run": existing_slot.to_dict(),
                }
            retrying_run = existing_slot

    # 3. Prevent concurrent active runs for the same workbook
    active_run = MonitoringRun.query.filter_by(workbook_id=wb.id, status=RUN_RUNNING).first()
    if active_run is not None:
        if source == SOURCE_MANUAL:
            raise MonitoringError(
                f"Monitoring run {active_run.run_id} is already in progress. Please wait for it to finish.",
                409,
                "MONITORING_RUN_IN_PROGRESS",
            )
        return {
            "skipped": True,
            "reason": "RUN_ALREADY_IN_PROGRESS",
            "run": active_run.to_dict(),
        }

    # 4. Create new run OR atomically claim a retryable FAILED scheduled slot
    completed_domain_asset_ids: set[int] = set()
    completed_ssl_asset_ids: set[int] = set()
    if retrying_run is not None:
        prev_attempts = int(retrying_run.attempt_count or 1)
        claimed = (
            MonitoringRun.query.filter(
                MonitoringRun.id == retrying_run.id,
                MonitoringRun.status == RUN_FAILED,
                MonitoringRun.attempt_count == prev_attempts,
            ).update(
                {
                    MonitoringRun.status: RUN_RUNNING,
                    MonitoringRun.attempt_count: prev_attempts + 1,
                    MonitoringRun.worker_id: worker_id,
                    MonitoringRun.started_at: now,
                    MonitoringRun.completed_at: None,
                    MonitoringRun.error_message: None,
                },
                synchronize_session=False,
            )
        )
        db.session.commit()
        if not claimed:
            return {"skipped": True, "reason": "RUN_ALREADY_IN_PROGRESS", "run": retrying_run.to_dict()}
        run_record = db.session.get(MonitoringRun, retrying_run.id)
        run_id = run_record.run_id
        # Avoid unnecessarily re-inspecting assets already logged for this run_id
        prior_logs = MonitoringLog.query.filter_by(run_id=run_id).all()
        for pl in prior_logs:
            if pl.monitoring_type == TYPE_DOMAIN_CALC:
                completed_domain_asset_ids.add(pl.asset_id)
            elif pl.monitoring_type == TYPE_SSL_INSPECT:
                completed_ssl_asset_ids.add(pl.asset_id)
        summary = dict(run_record.summary_json or _empty_summary(ref_date_ist, now))
        summary["retry_attempt"] = prev_attempts + 1
    else:
        run_id = f"MON-{now.strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
        run_meta = stamp_retention_fields(now)
        run_meta["expires_at"] = _cap_expiry(run_meta["expires_at"], getattr(wb, "expires_at", None))
        run_record = MonitoringRun(
            run_id=run_id,
            schedule_slot_key=slot_key,
            workbook_id=wb.id,
            trigger_source=source,
            scheduled_for_date_ist=slot_date_ist if source == SOURCE_SCHEDULED else None,
            status=RUN_RUNNING,
            started_at=now,
            worker_id=worker_id,
            triggered_by_user_id=getattr(actor_user, "id", None),
            summary_json={},
            attempt_count=1,
            **run_meta,
        )
        db.session.add(run_record)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            existing = MonitoringRun.query.filter_by(schedule_slot_key=slot_key).first() if slot_key else None
            if source == SOURCE_MANUAL:
                raise MonitoringError(
                    "A monitoring run is already active for this schedule slot.",
                    409,
                    "MONITORING_RUN_IN_PROGRESS",
                )
            return {
                "skipped": True,
                "reason": "ALREADY_COMPLETED_FOR_SLOT",
                "run": existing.to_dict() if existing else None,
            }
        summary = _empty_summary(ref_date_ist, now)

    threshold_days = get_configured_threshold_days()
    ssl_fn = inspector_fn or inspect_certificate_tls
    effective_workers = min(max(int(max_workers or cfg["ssl_max_workers"]), 1), 6)
    batch_timeout = float(cfg["ssl_batch_timeout_seconds"])

    # Read ALL Flask config values on the main thread before spawning worker threads
    tls_kwargs: dict[str, Any] = {}
    if inspector_fn is None:
        tls_kwargs = {
            "port": int(current_app.config.get("SSL_READER_PORT", 443)),
            "timeout": float(current_app.config.get("SSL_READER_CONNECT_TIMEOUT_SECONDS", 5.0)),
            "allow_internal_targets": bool(current_app.config.get("SSL_READER_ALLOW_INTERNAL_TARGETS", False)),
            "allowed_internal_hosts": frozenset(
                current_app.config.get("SSL_READER_ALLOWED_INTERNAL_HOSTS", frozenset())
            ),
            "threshold_days": threshold_days,
            "reference_date": ref_date_ist,
        }

    try:
        asset_q = prevent_expired_record_access(
            Asset.query.filter_by(workbook_id=wb.id),
            Asset,
        )
        if allowed_asset_codes is not None:
            assets = (
                asset_q.filter(Asset.asset_id.in_(allowed_asset_codes)).order_by(Asset.id).all()
                if allowed_asset_codes
                else []
            )
        else:
            assets = asset_q.order_by(Asset.id).all()

        ssl_targets: list[tuple[Asset, str]] = []

        # Phase A (main thread): domain expiry calculation & reminder preparation
        for asset in assets:
            step_now = utc_now()
            computed = compute_asset_statuses(asset, today=ref_date_ist, threshold_days=threshold_days)
            domain_info = computed["domain"]
            ssl_info = computed["ssl"]

            if asset.id not in completed_domain_asset_ids:
                eligible, elig_reason = is_root_domain_eligible(
                    asset.asset_type, asset.parent_domain_id, asset.extra_fields_json
                )
                log_meta = stamp_retention_fields(step_now)
                log_meta["expires_at"] = _cap_expiry(
                    log_meta["expires_at"], getattr(wb, "expires_at", None), getattr(asset, "expires_at", None)
                )

                if eligible:
                    summary["eligible_domains"] += 1
                    d_status = domain_info["status"]
                    if d_status in {STATUS_RENEWAL_UPCOMING, STATUS_RENEWAL_PROGRESS} and (
                        domain_info["days_remaining"] is not None
                        and 0 <= domain_info["days_remaining"] <= threshold_days
                    ):
                        summary["upcoming_domain_expiries"] += 1
                    elif d_status == STATUS_EXPIRED:
                        summary["expired_domain_count"] += 1
                    elif d_status == STATUS_UNKNOWN:
                        summary["unknown_domain_count"] += 1

                    if prepare_expiry_reminders(wb, asset, "DOMAIN", domain_info, ref_date_ist):
                        summary["reminders_prepared"] += 1

                    db.session.add(
                        MonitoringLog(
                            run_id=run_id,
                            monitoring_type=TYPE_DOMAIN_CALC,
                            trigger_source=source,
                            workbook_id=wb.id,
                            asset_id=asset.id,
                            hostname=asset.domain_or_subdomain,
                            started_at=step_now,
                            completed_at=utc_now(),
                            check_timestamp=step_now,
                            check_status=d_status,
                            calculated_status=d_status,
                            days_remaining=domain_info["days_remaining"],
                            verification_result=elig_reason,
                            requested_by_user_id=getattr(actor_user, "id", None),
                            **log_meta,
                        )
                    )
                else:
                    summary["skipped_subdomains"] += 1
                    db.session.add(
                        MonitoringLog(
                            run_id=run_id,
                            monitoring_type=TYPE_DOMAIN_CALC,
                            trigger_source=source,
                            workbook_id=wb.id,
                            asset_id=asset.id,
                            hostname=asset.domain_or_subdomain,
                            started_at=step_now,
                            completed_at=utc_now(),
                            check_timestamp=step_now,
                            check_status="SKIPPED_SUBDOMAIN",
                            calculated_status=domain_info["status"],
                            days_remaining=domain_info["days_remaining"],
                            verification_result="SUBDOMAIN_NOT_INDEPENDENT",
                            requested_by_user_id=getattr(actor_user, "id", None),
                            **log_meta,
                        )
                    )

                # Collect SSL expiry status & reminder counts independently of Domain
                s_status = ssl_info["status"]
                if s_status in {STATUS_RENEWAL_UPCOMING, STATUS_RENEWAL_PROGRESS} and (
                    ssl_info["days_remaining"] is not None
                    and 0 <= ssl_info["days_remaining"] <= threshold_days
                ):
                    summary["upcoming_ssl_expiries"] += 1
                elif s_status == STATUS_EXPIRED:
                    summary["expired_ssl_count"] += 1
                elif s_status == STATUS_UNKNOWN:
                    summary["unknown_ssl_count"] += 1

                if prepare_expiry_reminders(wb, asset, "SSL", ssl_info, ref_date_ist):
                    summary["reminders_prepared"] += 1
            else:
                summary["skipped_already_checked"] = summary.get("skipped_already_checked", 0) + 1

            # Determine SSL inspection eligibility (exact recorded hostname only, monitoring_enabled)
            target_host = (asset.ssl_hostname or asset.domain_or_subdomain or "").strip()
            if asset.id in completed_ssl_asset_ids:
                continue
            if asset.monitoring_enabled and target_host:
                summary["eligible_ssl_hostnames"] += 1
                ssl_targets.append((asset, target_host))
            else:
                summary["ssl_not_inspected"] += 1

        # Phase B (bounded threads for pure TLS network I/O ONLY with strict batch deadline)
        ssl_results: dict[int, tuple[Asset, str, SslInspectionResult]] = {}
        if ssl_targets:
            pool = ThreadPoolExecutor(max_workers=effective_workers, thread_name_prefix="ssl-mon")
            try:
                future_map = {
                    pool.submit(_run_tls_check_safe, host, ssl_fn, tls_kwargs): (asset, host)
                    for asset, host in ssl_targets
                }
                done, not_done = futures_wait(future_map.keys(), timeout=batch_timeout)
                for fut in done:
                    asset, host = future_map[fut]
                    try:
                        ssl_results[asset.id] = (asset, host, fut.result())
                    except Exception as exc:
                        ssl_results[asset.id] = (
                            asset,
                            host,
                            SslInspectionResult(
                                hostname=host,
                                check_status="TLS_ERROR",
                                verification_result="ERROR",
                                checked_at_utc=utc_now(),
                                hostname_verified=False,
                                hostname_coverage_status="UNKNOWN",
                                error_message=f"Inspection error: {str(exc)[:300]}",
                            ),
                        )
                for fut in not_done:
                    fut.cancel()
                    asset, host = future_map[fut]
                    ssl_results[asset.id] = (
                        asset,
                        host,
                        SslInspectionResult(
                            hostname=host,
                            check_status="TLS_ERROR",
                            verification_result="BATCH_TIMEOUT",
                            checked_at_utc=utc_now(),
                            hostname_verified=False,
                            hostname_coverage_status="UNKNOWN",
                            error_message="SSL inspection exceeded batch timeout deadline.",
                        ),
                    )
            finally:
                # Non-blocking shutdown prevents hung sockets from stalling finalization
                pool.shutdown(wait=False, cancel_futures=True)

        # Re-verify active workbook & lease ownership BEFORE persisting Phase B results
        if not _verify_workbook_still_active(wb.id, utc_now()):
            return _abort_run_for_expired_workbook(run_id, wb.id, source, actor_user)

        if worker_id is not None and not verify_lease_ownership(
            worker_id, ownership_token=ownership_token, lease_generation=lease_generation
        ):
            db.session.rollback()
            logger.warning("Aborting commit for run %s: worker %s lost lease ownership.", run_id, worker_id)
            return {"skipped": True, "reason": "LEASE_OWNERSHIP_LOST", "run_id": run_id}

        # Persist SSL inspection results strictly on the main thread
        for asset, host in ssl_targets:
            _a, _h, result = ssl_results[asset.id]
            checked_at = ensure_utc(result.checked_at_utc) if result.checked_at_utc else utc_now()
            log_meta = stamp_retention_fields(checked_at)
            log_meta["expires_at"] = _cap_expiry(
                log_meta["expires_at"], getattr(wb, "expires_at", None), getattr(asset, "expires_at", None)
            )

            # Never overwrite verified ssl_expiry_date automatically
            asset.last_ssl_check = checked_at
            asset.ssl_check_status = result.check_status

            observed_pending = _queue_observed_ssl_change(wb, asset, actor_user, result)
            observed_change = observed_pending is not None
            if observed_change:
                summary["pending_cert_changes"] += 1

            if result.check_status == OUTCOME_BLOCKED_NETWORK:
                summary["ssl_blocked"] += 1
            elif result.check_status in FAILED_OUTCOMES:
                summary["ssl_inspected_failed"] += 1
            else:
                summary["ssl_inspected_success"] += 1

            computed_after = compute_asset_statuses(asset, today=ref_date_ist, threshold_days=threshold_days)
            ssl_after = computed_after["ssl"]

            db.session.add(
                MonitoringLog(
                    run_id=run_id,
                    monitoring_type=TYPE_SSL_INSPECT,
                    trigger_source=source,
                    workbook_id=wb.id,
                    asset_id=asset.id,
                    hostname=result.hostname or host,
                    started_at=checked_at,
                    completed_at=utc_now(),
                    check_timestamp=checked_at,
                    check_status=result.check_status,
                    calculated_status=ssl_after["status"],
                    days_remaining=ssl_after["days_remaining"],
                    certificate_issuer=result.certificate_issuer,
                    certificate_subject=result.certificate_subject,
                    certificate_serial_number=result.certificate_serial_number,
                    certificate_fingerprint=result.certificate_fingerprint,
                    certificate_san_names=", ".join(result.certificate_san_names[:50])
                    if result.certificate_san_names
                    else None,
                    certificate_issue_date=result.certificate_issue_date,
                    certificate_expiry_date=result.certificate_expiry_date,
                    hostname_verified=result.hostname_verified,
                    hostname_coverage_status=result.hostname_coverage_status,
                    verification_result=result.verification_result,
                    observed_change_detected=observed_change,
                    pending_update_id=observed_pending.id if observed_pending else None,
                    requested_by_user_id=getattr(actor_user, "id", None),
                    error_message=result.error_message,
                    **log_meta,
                )
            )

        # Final guard before commit: workbook must still be active and non-expired
        if not _verify_workbook_still_active(wb.id, utc_now()):
            return _abort_run_for_expired_workbook(run_id, wb.id, source, actor_user)

        completed_at = utc_now()
        summary["completed_at_utc"] = to_utc_iso(completed_at)
        has_ssl_issues = (summary["ssl_inspected_failed"] + summary["ssl_blocked"]) > 0
        final_status = RUN_PARTIAL if has_ssl_issues else RUN_COMPLETED

        run_record.status = final_status
        run_record.completed_at = completed_at
        run_record.summary_json = summary
        run_record.error_message = None

        _record_run_outcome_on_lease(
            run_record,
            worker_id=worker_id,
            ownership_token=ownership_token,
            lease_generation=lease_generation,
            succeeded=True,
            error_message=None,
        )

        record_audit_event(
            actor_email=getattr(actor_user, "email", "system:scheduler"),
            actor_id=getattr(actor_user, "id", None),
            action=f"MONITORING_RUN_{final_status}",
            entity_type="monitoring_run",
            entity_id=run_id,
            status="SUCCESS" if final_status == RUN_COMPLETED else "WARNING",
            summary=(
                f"{source} monitoring run completed ({final_status}): "
                f"{summary['eligible_domains']} domains, {summary['eligible_ssl_hostnames']} SSL targets, "
                f"{summary['ssl_inspected_failed']} failed, {summary['ssl_blocked']} blocked, "
                f"{summary['pending_cert_changes']} cert changes queued, "
                f"{summary['reminders_prepared']} reminders prepared."
            ),
        )
        db.session.commit()
        return {
            "skipped": False,
            "run": run_record.to_dict(),
            "summary": summary,
        }

    except Exception as exc:
        db.session.rollback()
        err_text = str(exc)[:500]
        completed_at = utc_now()
        summary["completed_at_utc"] = to_utc_iso(completed_at)
        failed_run = MonitoringRun.query.filter_by(run_id=run_id).first()
        if failed_run is not None:
            failed_run.status = RUN_FAILED
            failed_run.completed_at = completed_at
            failed_run.summary_json = summary
            failed_run.error_message = err_text
            _record_run_outcome_on_lease(
                failed_run,
                worker_id=worker_id,
                ownership_token=ownership_token,
                lease_generation=lease_generation,
                succeeded=False,
                error_message=err_text,
            )
            record_audit_event(
                actor_email=getattr(actor_user, "email", "system:scheduler"),
                actor_id=getattr(actor_user, "id", None),
                action="MONITORING_RUN_FAILED",
                entity_type="monitoring_run",
                entity_id=run_id,
                status="FAILED",
                summary=f"{source} monitoring run failed: {err_text}",
            )
            db.session.commit()
        raise MonitoringError(f"Monitoring run failed: {err_text}", 500, "MONITORING_RUN_FAILED") from exc


def _redact_run_for_user(run_dict: dict[str, Any], user) -> dict[str, Any]:
    if user is None or getattr(user, "role", "") in ADMIN_ROLES:
        return run_dict
    redacted = dict(run_dict)
    redacted["triggered_by_email"] = None
    redacted["worker_id"] = None
    return redacted


def get_scheduler_status_snapshot(user=None) -> dict[str, Any]:
    """Return honest live scheduler state and latest monitoring run summary."""
    cfg = get_scheduler_config()
    now = utc_now()
    lease = None
    latest_run = None
    try:
        lease = SchedulerLease.query.filter(
            SchedulerLease.lease_key == DEFAULT_LEASE_KEY,
            SchedulerLease.retention_status == "ACTIVE",
            (SchedulerLease.expires_at > now)
            | (
                (SchedulerLease.worker_state == WORKER_RUNNING)
                & (SchedulerLease.lease_expires_at.is_not(None))
                & (SchedulerLease.lease_expires_at > now)
            ),
        ).first()
    except Exception:
        db.session.rollback()

    derived = derive_scheduler_status(
        _lease_to_core_dict(lease),
        now,
        configured_time_ist=cfg["configured_time_ist"],
        configured_tz=cfg["configured_timezone"],
        scheduler_enabled=cfg["scheduler_enabled"],
    )

    if user is not None and getattr(user, "role", "") not in ADMIN_ROLES:
        derived["worker_id"] = None

    try:
        active_wb = get_active_workbook()
        if active_wb is not None:
            latest_run = (
                prevent_expired_record_access(
                    MonitoringRun.query.filter_by(workbook_id=active_wb.id),
                    MonitoringRun,
                )
                .order_by(desc(MonitoringRun.started_at), desc(MonitoringRun.id))
                .first()
            )
    except Exception:
        active_wb = None
        db.session.rollback()

    # Never expose a deleted, expired, or replaced workbook ID in status snapshots.
    if derived.get("last_completed_workbook_id") is not None and (
        active_wb is None or str(derived["last_completed_workbook_id"]) != str(active_wb.id)
    ):
        derived["last_completed_workbook_id"] = None

    derived["latest_run"] = _redact_run_for_user(latest_run.to_dict(), user) if latest_run else None
    derived["catchup_enabled"] = cfg["catchup_enabled"]
    derived["ssl_max_workers"] = cfg["ssl_max_workers"]
    derived["max_slot_attempts"] = cfg["max_slot_attempts"]
    return derived


def list_monitoring_runs(user, limit: int = 25) -> dict[str, Any]:
    """Return 10-day retention-filtered monitoring run history for the active workbook."""
    if not user_has_permission(user, PERM_VIEW_ASSETS):
        raise MonitoringError("You do not have permission to view monitoring runs.", 403, "FORBIDDEN")

    try:
        wb = require_active_workbook()
    except WorkbookError as exc:
        raise MonitoringError(str(exc), exc.status_code, "NO_ACTIVE_WORKBOOK") from exc

    capped_limit = min(max(int(limit), 1), 100)
    rows = (
        prevent_expired_record_access(
            MonitoringRun.query.filter_by(workbook_id=wb.id),
            MonitoringRun,
        )
        .order_by(desc(MonitoringRun.started_at), desc(MonitoringRun.id))
        .limit(capped_limit)
        .all()
    )
    return {
        "has_active_workbook": True,
        "scheduler": get_scheduler_status_snapshot(user),
        "runs": [_redact_run_for_user(r.to_dict(), user) for r in rows],
    }


def get_monitoring_run_detail(user, run_id: str) -> dict[str, Any]:
    """Return one monitoring run summary and its asset-scoped non-expired MonitoringLog rows."""
    if not user_has_permission(user, PERM_VIEW_ASSETS):
        raise MonitoringError("You do not have permission to view monitoring runs.", 403, "FORBIDDEN")

    try:
        wb = require_active_workbook()
    except WorkbookError as exc:
        raise MonitoringError(str(exc), exc.status_code, "NO_ACTIVE_WORKBOOK") from exc

    cleaned_id = (run_id or "").strip()
    run = prevent_expired_record_access(
        MonitoringRun.query.filter_by(workbook_id=wb.id, run_id=cleaned_id),
        MonitoringRun,
    ).first()
    if run is None:
        raise MonitoringError(f"Monitoring run '{cleaned_id}' not found.", 404, "RUN_NOT_FOUND")

    now = utc_now()
    log_q = prevent_expired_record_access(
        MonitoringLog.query.join(Asset, MonitoringLog.asset_id == Asset.id).filter(
            MonitoringLog.workbook_id == wb.id,
            MonitoringLog.run_id == run.run_id,
            Asset.expires_at > now,
            Asset.retention_status == "ACTIVE",
            Asset.scheduled_deletion_status != "DELETED",
        ),
        MonitoringLog,
    )
    if not user_has_all_assets(user):
        permitted_codes = get_permitted_asset_codes_for_user(user)
        log_q = (
            log_q.filter(Asset.asset_id.in_(permitted_codes))
            if permitted_codes
            else log_q.filter(Asset.id == -1)
        )
    logs = log_q.order_by(MonitoringLog.monitoring_type, MonitoringLog.id).limit(500).all()

    return {
        "run": _redact_run_for_user(run.to_dict(), user),
        "logs": [row.to_dict() for row in logs],
    }


def trigger_manual_monitoring_run(user) -> dict[str, Any]:
    """Authorised manual trigger for a monitoring cycle scoped to the user's assets."""
    if not user_has_permission(user, PERM_SUBMIT_UPDATE):
        record_audit_event(
            actor_email=getattr(user, "email", "unknown"),
            actor_id=getattr(user, "id", None),
            action="MONITORING_RUN_DENIED",
            entity_type="monitoring_run",
            entity_id=None,
            status="DENIED",
            summary="User lacks PERM_SUBMIT_UPDATE permission for manual monitoring run.",
        )
        db.session.commit()
        raise MonitoringError(
            "You do not have permission to run monitoring checks.",
            403,
            "FORBIDDEN",
        )

    allowed_codes: set[str] | None = None
    if not user_has_all_assets(user):
        allowed_codes = set(get_permitted_asset_codes_for_user(user))
        if not allowed_codes:
            record_audit_event(
                actor_email=getattr(user, "email", "unknown"),
                actor_id=getattr(user, "id", None),
                action="MONITORING_RUN_DENIED",
                entity_type="monitoring_run",
                entity_id=None,
                status="DENIED",
                summary="Non-admin user has no assigned assets for manual monitoring run.",
            )
            db.session.commit()
            raise MonitoringError(
                "You have no assigned assets permitted for manual monitoring.",
                403,
                "NO_ASSIGNED_ASSETS",
            )

    return run_monitoring_cycle(
        SOURCE_MANUAL,
        actor_user=user,
        worker_id=None,
        allowed_asset_codes=allowed_codes,
    )


def get_scheduler_badge_text(snapshot: dict[str, Any]) -> str:
    """Return a concise human-readable scheduler status label for Overview/Settings."""
    state = (snapshot or {}).get("worker_state") or "NOT_CONFIGURED"
    last_outcome = (snapshot or {}).get("last_run_status") or LAST_RUN_NONE
    if state == WORKER_RUNNING:
        if last_outcome == LAST_RUN_FAILED:
            return "Running (last run failed)"
        return "Running"
    if state == WORKER_FAILED:
        return "Failed"
    if state == WORKER_STOPPED:
        if last_outcome == LAST_RUN_SUCCESS:
            return "Stopped (last run succeeded)"
        if last_outcome == LAST_RUN_FAILED:
            return "Stopped (last run failed)"
        return "Stopped"
    return "Not configured"
