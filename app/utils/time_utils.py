"""Timezone helpers: store in UTC, display and report in Asia/Kolkata."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def ensure_utc(dt: datetime | None) -> datetime | None:
    """Normalize naive or aware datetimes to timezone-aware UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def compute_expiry(created_at: datetime | None = None, retention_days: int = 10) -> datetime:
    """Calculate the strict retention expiry timestamp in UTC (capped at 10 days)."""
    effective_days = min(max(int(retention_days), 1), 10)
    base = ensure_utc(created_at) or utc_now()
    return base + timedelta(days=effective_days)


def is_expired(expires_at: datetime | None, reference: datetime | None = None) -> bool:
    """Return True if expires_at is missing or at/before the reference UTC time."""
    if expires_at is None:
        return True
    ref = ensure_utc(reference) or utc_now()
    return ensure_utc(expires_at) <= ref


def to_ist_iso(dt: datetime | None) -> str | None:
    """Format a timestamp as an ISO-8601 string in Asia/Kolkata."""
    if dt is None:
        return None
    return ensure_utc(dt).astimezone(IST).isoformat()


def to_ist_display(dt: datetime | None) -> str | None:
    """Format a timestamp for human-readable display in Asia/Kolkata."""
    if dt is None:
        return None
    return ensure_utc(dt).astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")


def to_utc_iso(dt: datetime | None) -> str | None:
    """Format a timestamp as an ISO-8601 string in UTC."""
    if dt is None:
        return None
    return ensure_utc(dt).isoformat()
