"""Pure-stdlib durable background job constants, retry backoff, and payload sanitization.

Zero Flask / SQLAlchemy / third-party imports so unit tests can verify every
state transition, retry classification, backoff calculation, and secret-scrubbing
invariant directly in Python 3.11+.
"""

from __future__ import annotations

import datetime as dt
import random
import re
from typing import Any, Mapping

# Canonical Phase 4.1 job statuses
JOB_PENDING = "PENDING"
JOB_QUEUED = "QUEUED"
JOB_RUNNING = "RUNNING"
JOB_RETRY_WAIT = "RETRY_WAIT"
JOB_COMPLETED = "COMPLETED"
JOB_FAILED = "FAILED"
JOB_CANCELLED = "CANCELLED"

ALL_JOB_STATUSES: frozenset[str] = frozenset(
    {
        JOB_PENDING,
        JOB_QUEUED,
        JOB_RUNNING,
        JOB_RETRY_WAIT,
        JOB_COMPLETED,
        JOB_FAILED,
        JOB_CANCELLED,
    }
)

CLAIMABLE_JOB_STATUSES: frozenset[str] = frozenset({JOB_PENDING, JOB_QUEUED, JOB_RETRY_WAIT})
ACTIVE_JOB_STATUSES: frozenset[str] = frozenset({JOB_PENDING, JOB_QUEUED, JOB_RUNNING, JOB_RETRY_WAIT})
TERMINAL_JOB_STATUSES: frozenset[str] = frozenset({JOB_COMPLETED, JOB_FAILED, JOB_CANCELLED})
REQUEUEABLE_JOB_STATUSES: frozenset[str] = frozenset({JOB_FAILED, JOB_CANCELLED})
CANCELLABLE_JOB_STATUSES: frozenset[str] = frozenset({JOB_PENDING, JOB_QUEUED, JOB_RETRY_WAIT})

# Registered Phase 4.1-4.3 job types (explicit allowlist — no arbitrary dispatch)
JOB_TYPE_DOMAIN_CHECK = "DOMAIN_CHECK"
JOB_TYPE_SSL_CHECK = "SSL_CHECK"
JOB_TYPE_WEBSITE_CHECK = "WEBSITE_CHECK"
JOB_TYPE_MONITORING_RUN = "MONITORING_RUN"

REGISTERED_JOB_TYPES: frozenset[str] = frozenset(
    {
        JOB_TYPE_DOMAIN_CHECK,
        JOB_TYPE_SSL_CHECK,
        JOB_TYPE_WEBSITE_CHECK,
        JOB_TYPE_MONITORING_RUN,
    }
)

# Error codes that are permanent (never retry indefinitely)
PERMANENT_ERROR_CODES: frozenset[str] = frozenset(
    {
        "INVALID_PAYLOAD",
        "UNREGISTERED_JOB_TYPE",
        "UNAUTHORIZED",
        "FORBIDDEN",
        "ASSET_ACCESS_DENIED",
        "ASSET_NOT_FOUND",
        "NO_ACTIVE_WORKBOOK",
        "INVALID_URL",
        "UNSAFE_DESTINATION",
        "BLOCKED_NETWORK",
        "INVALID_HOSTNAME",
        "VALIDATION_ERROR",
        "UNCONFIGURED_PROVIDER",
        "SKIPPED",
    }
)

# Error codes that are safe to retry with exponential backoff + jitter
RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "TIMEOUT",
        "DNS_FAILURE",
        "DNS_ERROR",
        "CONNECTION_RESET",
        "CONNECTION_REFUSED",
        "TEMP_NETWORK_ERROR",
        "TLS_TEMP_ERROR",
        "PROVIDER_UNAVAILABLE",
        "RATE_LIMITED",
        "DB_DEADLOCK",
        "DB_LOCK_TIMEOUT",
        "DB_CONNECTION_LOST",
    }
)

_SENSITIVE_KEY_RE = re.compile(
    r"(password|passwd|secret|token|otp|api_?key|authorization|cookie|private_?key|credential)",
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(
    r"(?i)(bearer\s+[A-Za-z0-9._\-]+|password\s*[:=]\s*\S+|otp\s*[:=]\s*\d{4,8}|api[_-]?key\s*[:=]\s*\S+)"
)


def is_error_retryable(error_code: str | None) -> bool:
    """Classify whether an error code is safe for bounded automatic retry."""
    code = str(error_code or "").strip().upper()
    if not code:
        return False
    if code in PERMANENT_ERROR_CODES:
        return False
    return code in RETRYABLE_ERROR_CODES


def compute_backoff_seconds(
    attempt_count: int,
    *,
    base_seconds: float = 30.0,
    max_seconds: float = 1800.0,
    jitter_ratio: float = 0.2,
    rng: random.Random | None = None,
) -> float:
    """Compute bounded exponential backoff with deterministic/injectable jitter."""
    attempt = max(int(attempt_count or 1), 1)
    base = max(1.0, float(base_seconds))
    cap = max(base, float(max_seconds))
    raw = min(base * (2 ** (attempt - 1)), cap)
    ratio = max(0.0, min(float(jitter_ratio), 0.5))
    rand_fn = rng.uniform if rng is not None else random.uniform
    jitter = rand_fn(-raw * ratio, raw * ratio) if ratio > 0 else 0.0
    return round(min(max(raw + jitter, 1.0), cap), 3)


def compute_next_retry_at(
    now_utc: dt.datetime,
    attempt_count: int,
    *,
    base_seconds: float = 30.0,
    max_seconds: float = 1800.0,
    jitter_ratio: float = 0.2,
    rng: random.Random | None = None,
) -> dt.datetime:
    """Return the UTC timestamp when a retryable job becomes eligible again."""
    base_dt = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=dt.timezone.utc)
    delay = compute_backoff_seconds(
        attempt_count,
        base_seconds=base_seconds,
        max_seconds=max_seconds,
        jitter_ratio=jitter_ratio,
        rng=rng,
    )
    return base_dt.astimezone(dt.timezone.utc) + dt.timedelta(seconds=delay)


def should_retry_job(
    attempt_count: int,
    max_attempts: int,
    error_code: str | None,
    *,
    retryable_override: bool | None = None,
) -> bool:
    """Return True strictly when attempts remain and the failure is retryable."""
    if int(attempt_count or 0) >= max(int(max_attempts or 1), 1):
        return False
    if retryable_override is not None:
        return bool(retryable_override) and str(error_code or "").upper() not in PERMANENT_ERROR_CODES
    return is_error_retryable(error_code)


def sanitize_job_error(message: str | None, max_len: int = 480) -> str | None:
    """Redact credentials/tokens/OTPs and strip multiline tracebacks from stored error summaries."""
    if not message:
        return None
    first_line = str(message).strip().splitlines()[0]
    cleaned = _SECRET_VALUE_RE.sub("[REDACTED]", first_line)
    return cleaned[:max_len]


def sanitize_job_payload(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Strip sensitive keys so passwords, tokens, and OTPs are never stored in job payloads."""
    if not payload or not isinstance(payload, Mapping):
        return {}
    cleaned: dict[str, Any] = {}
    for key, value in payload.items():
        k = str(key)
        if _SENSITIVE_KEY_RE.search(k):
            continue
        if isinstance(value, Mapping):
            cleaned[k] = sanitize_job_payload(value)
        elif isinstance(value, list):
            cleaned[k] = [
                sanitize_job_payload(item) if isinstance(item, Mapping) else item
                for item in value[:50]
            ]
        elif isinstance(value, str):
            cleaned[k] = _SECRET_VALUE_RE.sub("[REDACTED]", value)[:500]
        elif value is None or isinstance(value, (bool, int, float)):
            cleaned[k] = value
        else:
            cleaned[k] = str(value)[:200]
    return cleaned
