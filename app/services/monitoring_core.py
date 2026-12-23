"""Pure-stdlib scheduling, timezone, eligibility, and reminder-stage helpers.

Zero Flask / SQLAlchemy / third-party imports so unit tests can exercise all
Prompt 10 scheduling, catch-up, root-domain eligibility, reminder-stage, and
status-derivation invariants directly in any Python 3.11+ environment.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Worker / scheduler states
WORKER_RUNNING = "RUNNING"
WORKER_STOPPED = "STOPPED"
WORKER_FAILED = "FAILED"
WORKER_NOT_CONFIGURED = "NOT_CONFIGURED"

# Last-run outcome states (tracked independently of live worker state)
LAST_RUN_SUCCESS = "LAST_RUN_SUCCESS"
LAST_RUN_FAILED = "LAST_RUN_FAILED"
LAST_RUN_NONE = "NONE"

# Run execution statuses
RUN_RUNNING = "RUNNING"
RUN_COMPLETED = "COMPLETED"
RUN_PARTIAL = "PARTIAL"
RUN_FAILED = "FAILED"

# Monitoring log types and trigger sources
TYPE_DOMAIN_CALC = "DOMAIN_CALCULATION"
TYPE_SSL_INSPECT = "SSL_INSPECTION"
SOURCE_SCHEDULED = "SCHEDULED"
SOURCE_MANUAL = "MANUAL"

# Internal dashboard reminder defaults (NO external delivery in Prompt 10)
REMINDER_CHANNEL_DASHBOARD = "DASHBOARD"
REMINDER_RECIPIENT_DASHBOARD = "system:dashboard"

# Canonical scheduling defaults
DEFAULT_MONITORING_TIME = "09:00"
DEFAULT_TIMEZONE = "Asia/Kolkata"
DEFAULT_LEASE_KEY = "daily_monitoring"
MAX_SCHEDULED_ATTEMPTS = 2  # Initial attempt + 1 bounded recovery attempt (never unlimited)

# Exact reminder thresholds mandated by Prompt 10 §8
REMINDER_EXACT_STAGES: dict[int, str] = {
    15: "15D",
    10: "10D",
    5: "5D",
    2: "2D",
    0: "0D_EXPIRY",
}

_TIME_RE = re.compile(r"^(\d{2}):(\d{2})$")
_SUBDOMAIN_TYPE_TOKENS = frozenset({"SUBDOMAIN", "SUB_DOMAIN", "SUB-DOMAIN"})


def ensure_utc(dt: datetime) -> datetime:
    """Return a timezone-aware UTC datetime."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def resolve_timezone(tz_name: str | None) -> ZoneInfo:
    """Resolve an IANA timezone name, falling back to Asia/Kolkata."""
    candidate = (tz_name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(candidate)
    except ZoneInfoNotFoundError:
        return ZoneInfo(DEFAULT_TIMEZONE)


def parse_monitoring_time(raw: str | None) -> tuple[int, int]:
    """Validate strict HH:MM 24-hour monitoring time, defaulting to 09:00."""
    text = (raw or "").strip()
    match = _TIME_RE.match(text)
    if not match:
        return (9, 0)
    hour = int(match.group(1))
    minute = int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return (9, 0)
    return (hour, minute)


def format_ist_display(dt: datetime | None, tz_name: str = DEFAULT_TIMEZONE) -> str | None:
    """Format a UTC datetime for human display in the configured timezone."""
    if dt is None:
        return None
    tz = resolve_timezone(tz_name)
    local_dt = ensure_utc(dt).astimezone(tz)
    label = "IST" if tz.key == "Asia/Kolkata" else (local_dt.tzname() or tz.key)
    return f"{local_dt.strftime('%Y-%m-%d %H:%M')} {label}"


def compute_current_slot_utc(
    now_utc: datetime,
    time_str: str = DEFAULT_MONITORING_TIME,
    tz_name: str = DEFAULT_TIMEZONE,
) -> tuple[date, datetime, bool]:
    """Compute today's configured monitoring slot in local timezone and UTC.

    Returns ``(slot_date_local, slot_utc, is_due)`` where ``is_due`` is True
    when ``now_utc >= slot_utc``.
    """
    utc_now = ensure_utc(now_utc)
    tz = resolve_timezone(tz_name)
    hour, minute = parse_monitoring_time(time_str)
    local_now = utc_now.astimezone(tz)
    slot_date_local = local_now.date()
    slot_local = datetime.combine(slot_date_local, time(hour=hour, minute=minute), tzinfo=tz)
    slot_utc = slot_local.astimezone(timezone.utc)
    return slot_date_local, slot_utc, utc_now >= slot_utc


def compute_next_scheduled_run_utc(
    now_utc: datetime,
    time_str: str = DEFAULT_MONITORING_TIME,
    tz_name: str = DEFAULT_TIMEZONE,
    last_completed_slot_date: date | str | None = None,
) -> datetime:
    """Return the exact next UTC datetime for the daily monitoring schedule."""
    utc_now = ensure_utc(now_utc)
    tz = resolve_timezone(tz_name)
    hour, minute = parse_monitoring_time(time_str)
    slot_date_local, slot_utc, is_due = compute_current_slot_utc(utc_now, time_str, tz_name)

    completed_iso: str | None = None
    if isinstance(last_completed_slot_date, date):
        completed_iso = last_completed_slot_date.isoformat()
    elif isinstance(last_completed_slot_date, str) and last_completed_slot_date.strip():
        completed_iso = last_completed_slot_date.strip()[:10]

    # If today's slot is still ahead and not yet completed, next run is today.
    if not is_due and completed_iso != slot_date_local.isoformat():
        return slot_utc

    next_date = slot_date_local + timedelta(days=1)
    next_local = datetime.combine(next_date, time(hour=hour, minute=minute), tzinfo=tz)
    return next_local.astimezone(timezone.utc)


def should_run_catchup(
    now_utc: datetime,
    last_completed_slot_date_ist: date | str | None,
    time_str: str = DEFAULT_MONITORING_TIME,
    tz_name: str = DEFAULT_TIMEZONE,
    catchup_enabled: bool = True,
    *,
    has_active_workbook: bool = True,
    active_workbook_id: str | None = None,
    last_completed_workbook_id: str | None = None,
) -> tuple[bool, date, str]:
    """Decide whether a one-shot missed-run catch-up should fire for today.

    Guarantees at most one scheduled execution per workbook and IST calendar
    day even if the worker restarts multiple times after the configured time.
    A missing/expired workbook never triggers a stale catch-up run, and a
    replacement workbook is evaluated independently of a prior workbook's slot.
    """
    slot_date_local, _slot_utc, is_due = compute_current_slot_utc(now_utc, time_str, tz_name)

    if not has_active_workbook:
        return False, slot_date_local, "NO_ACTIVE_WORKBOOK"
    if not catchup_enabled:
        return False, slot_date_local, "CATCHUP_DISABLED"
    if not is_due:
        return False, slot_date_local, "SLOT_NOT_YET_DUE"

    completed_iso: str | None = None
    if isinstance(last_completed_slot_date_ist, date):
        completed_iso = last_completed_slot_date_ist.isoformat()
    elif isinstance(last_completed_slot_date_ist, str) and last_completed_slot_date_ist.strip():
        completed_iso = last_completed_slot_date_ist.strip()[:10]

    same_workbook = True
    if active_workbook_id is not None and last_completed_workbook_id is not None:
        same_workbook = str(active_workbook_id) == str(last_completed_workbook_id)
    elif active_workbook_id is not None and last_completed_workbook_id is None:
        same_workbook = False

    if completed_iso == slot_date_local.isoformat() and same_workbook:
        return False, slot_date_local, "ALREADY_COMPLETED_TODAY"

    return True, slot_date_local, "MISSED_SLOT_DUE"


def is_lease_actively_owned(
    worker_state: str | None,
    lease_expires_at: datetime | str | None,
    now_utc: datetime,
) -> bool:
    """Return True strictly when a lease is in RUNNING state with an unexpired TTL.

    Used by retention purge protection so active coordination locks are never
    deleted while a worker is actively running.
    """
    if str(worker_state or "").upper() != WORKER_RUNNING:
        return False
    exp_dt = _coerce_utc_datetime(lease_expires_at)
    if exp_dt is None:
        return False
    return exp_dt > ensure_utc(now_utc)


def can_retry_scheduled_run(
    existing_status: str | None,
    attempt_count: int | None,
    max_attempts: int = MAX_SCHEDULED_ATTEMPTS,
) -> tuple[bool, str]:
    """Bounded retry policy for a single (workbook_id, IST date) schedule slot.

    - COMPLETED / PARTIAL: never re-run for the same slot.
    - RUNNING: do not duplicate while active (stale runs transition to FAILED first).
    - FAILED: allow recovery strictly while attempt_count < max_attempts.
    """
    st = str(existing_status or "").upper()
    attempts = max(int(attempt_count or 1), 1)
    cap = max(int(max_attempts), 1)
    if st in {RUN_COMPLETED, RUN_PARTIAL}:
        return False, "ALREADY_COMPLETED_FOR_SLOT"
    if st == RUN_RUNNING:
        return False, "RUN_ALREADY_IN_PROGRESS"
    if st == RUN_FAILED:
        if attempts < cap:
            return True, "RETRY_FAILED_SLOT"
        return False, "FAILED_MAX_RETRIES_REACHED"
    return False, "SLOT_STATE_UNKNOWN"


def make_schedule_slot_key(workbook_id: str | int, slot_date_local: date | str) -> str:
    """Build the DB-unique key preventing duplicate scheduled daily runs."""
    date_iso = slot_date_local.isoformat() if isinstance(slot_date_local, date) else str(slot_date_local)[:10]
    return f"{str(workbook_id).strip()}:{date_iso}"


def _parse_extra_fields(extra_fields_json: str | Mapping[str, Any] | None) -> dict[str, Any]:
    if isinstance(extra_fields_json, Mapping):
        return dict(extra_fields_json)
    if not extra_fields_json or not isinstance(extra_fields_json, str):
        return {}
    try:
        parsed = json.loads(extra_fields_json)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _is_truthy(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() in {"1", "true", "yes", "y"}
    return False


def is_root_domain_eligible(
    asset_type: str | None,
    parent_domain_id: int | None,
    extra_fields_json: str | Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Check whether an asset is eligible for independent domain expiry calc.

    Only root domains (no ``parent_domain_id`` and not marked as a child
    subdomain) or subdomains explicitly flagged ``independent_registration``
    are eligible. Child subdomains are skipped so they are never treated as
    independently registered domains.
    """
    extra = _parse_extra_fields(extra_fields_json)
    independent_flag = _is_truthy(extra.get("independent_registration"))

    if parent_domain_id is not None:
        if independent_flag:
            return True, "INDEPENDENT_SUBDOMAIN"
        return False, "SKIPPED_SUBDOMAIN"

    normalized_type = (asset_type or "").strip().upper()
    if normalized_type in _SUBDOMAIN_TYPE_TOKENS:
        if independent_flag:
            return True, "INDEPENDENT_SUBDOMAIN"
        return False, "SKIPPED_SUBDOMAIN"

    return True, "ROOT_DOMAIN"


def build_expiry_cycle(renewal_type: str, expiry_date: date | None) -> str | None:
    """Return the canonical cycle key isolating Domain vs SSL reminders."""
    if expiry_date is None:
        return None
    kind = (renewal_type or "").strip().upper()
    if kind not in {"DOMAIN", "SSL"}:
        raise ValueError(f"Unsupported renewal_type: {renewal_type!r}")
    return f"{kind}:{expiry_date.isoformat()}"


def calculate_reminder_stage(
    days_remaining: int | None,
    reference_date_ist: date,
) -> str | None:
    """Return the exact Prompt 10 §8 reminder stage or None if no stage fires.

    Exact schedule:
    - 15 -> "15D"
    - 10 -> "10D"
    -  5 -> "5D"
    -  2 -> "2D"
    -  0 -> "0D_EXPIRY"
    - <0 -> "OVERDUE_DAILY:YYYY-MM-DD"
    - All other values (None, >15, non-threshold days) -> None.
    """
    if days_remaining is None or isinstance(days_remaining, bool):
        return None
    days_int = int(days_remaining)
    if days_int in REMINDER_EXACT_STAGES:
        return REMINDER_EXACT_STAGES[days_int]
    if days_int < 0:
        return f"OVERDUE_DAILY:{reference_date_ist.isoformat()}"
    return None


def derive_scheduler_status(
    lease: Mapping[str, Any] | None,
    now_utc: datetime,
    configured_time_ist: str = DEFAULT_MONITORING_TIME,
    configured_tz: str = DEFAULT_TIMEZONE,
    scheduler_enabled: bool = True,
) -> dict[str, Any]:
    """Derive an honest scheduler status snapshot from a DB lease record.

    Never reports ``RUNNING`` unless a live lease row exists with a fresh
    ``lease_expires_at > now_utc``.
    """
    utc_now = ensure_utc(now_utc)
    hour, minute = parse_monitoring_time(configured_time_ist)
    norm_time = f"{hour:02d}:{minute:02d}"
    norm_tz = resolve_timezone(configured_tz).key

    if not scheduler_enabled:
        next_utc = compute_next_scheduled_run_utc(utc_now, norm_time, norm_tz)
        return {
            "scheduler_enabled": False,
            "worker_state": WORKER_NOT_CONFIGURED,
            "last_run_status": LAST_RUN_NONE,
            "display_status": "Not configured",
            "heartbeat_stale": False,
            "worker_id": None,
            "heartbeat_at": None,
            "lease_expires_at": None,
            "last_run_id": None,
            "last_run_at": None,
            "last_run_display": None,
            "last_success_at": None,
            "last_completed_slot_date_ist": None,
            "next_scheduled_run_utc": next_utc.isoformat(),
            "next_scheduled_run_display": format_ist_display(next_utc, norm_tz),
            "configured_time_ist": norm_time,
            "configured_timezone": norm_tz,
            "last_error": None,
        }

    if not lease:
        next_utc = compute_next_scheduled_run_utc(utc_now, norm_time, norm_tz)
        return {
            "scheduler_enabled": True,
            "worker_state": WORKER_NOT_CONFIGURED,
            "last_run_status": LAST_RUN_NONE,
            "display_status": "Not started",
            "heartbeat_stale": False,
            "worker_id": None,
            "heartbeat_at": None,
            "lease_expires_at": None,
            "last_run_id": None,
            "last_run_at": None,
            "last_run_display": None,
            "last_success_at": None,
            "last_completed_slot_date_ist": None,
            "next_scheduled_run_utc": next_utc.isoformat(),
            "next_scheduled_run_display": format_ist_display(next_utc, norm_tz),
            "configured_time_ist": norm_time,
            "configured_timezone": norm_tz,
            "last_error": None,
        }

    raw_state = str(lease.get("worker_state") or WORKER_STOPPED).upper()
    last_run_status = str(lease.get("last_run_status") or LAST_RUN_NONE).upper()
    if last_run_status not in {LAST_RUN_SUCCESS, LAST_RUN_FAILED, LAST_RUN_NONE}:
        last_run_status = LAST_RUN_NONE

    lease_expires_at = lease.get("lease_expires_at")
    heartbeat_at = lease.get("heartbeat_at")
    last_run_at = lease.get("last_run_at")
    last_success_at = lease.get("last_success_at")
    last_slot = lease.get("last_completed_slot_date_ist")

    lease_exp_dt = _coerce_utc_datetime(lease_expires_at)
    heartbeat_dt = _coerce_utc_datetime(heartbeat_at)
    last_run_dt = _coerce_utc_datetime(last_run_at)
    last_success_dt = _coerce_utc_datetime(last_success_at)

    heartbeat_stale = False
    if raw_state == WORKER_RUNNING:
        if lease_exp_dt is None or lease_exp_dt <= utc_now:
            worker_state = WORKER_STOPPED
            heartbeat_stale = True
        else:
            worker_state = WORKER_RUNNING
    elif raw_state in {WORKER_STOPPED, WORKER_FAILED, WORKER_NOT_CONFIGURED}:
        worker_state = raw_state
    else:
        worker_state = WORKER_STOPPED

    next_utc = compute_next_scheduled_run_utc(
        utc_now, norm_time, norm_tz, last_completed_slot_date=last_slot
    )

    if worker_state == WORKER_RUNNING:
        display_status = "Running"
    elif worker_state == WORKER_FAILED:
        display_status = "Failed"
    elif heartbeat_stale:
        display_status = "Stopped (stale heartbeat)"
    elif worker_state == WORKER_STOPPED:
        display_status = "Stopped"
    else:
        display_status = "Not configured"

    return {
        "scheduler_enabled": True,
        "worker_state": worker_state,
        "last_run_status": last_run_status,
        "display_status": display_status,
        "heartbeat_stale": heartbeat_stale,
        "worker_id": lease.get("worker_id"),
        "lease_generation": int(lease.get("lease_generation") or 0),
        "heartbeat_at": heartbeat_dt.isoformat() if heartbeat_dt else None,
        "lease_expires_at": lease_exp_dt.isoformat() if lease_exp_dt else None,
        "last_run_id": lease.get("last_run_id"),
        "last_run_at": last_run_dt.isoformat() if last_run_dt else None,
        "last_run_display": format_ist_display(last_run_dt, norm_tz),
        "last_success_at": last_success_dt.isoformat() if last_success_dt else None,
        "last_completed_slot_date_ist": str(last_slot)[:10] if last_slot else None,
        "last_completed_workbook_id": lease.get("last_completed_workbook_id"),
        "next_scheduled_run_utc": next_utc.isoformat(),
        "next_scheduled_run_display": format_ist_display(next_utc, norm_tz),
        "configured_time_ist": norm_time,
        "configured_timezone": norm_tz,
        "last_error": lease.get("last_error"),
    }


def _coerce_utc_datetime(val: Any) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return ensure_utc(val)
    if isinstance(val, str) and val.strip():
        try:
            text = val.strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            return ensure_utc(datetime.fromisoformat(text))
        except ValueError:
            return None
    return None
