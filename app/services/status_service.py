"""Deterministic domain & SSL status calculation service.

Uses Asia/Kolkata calendar date for boundary calculations and a configurable
inclusive warning threshold (default: 15 days).

Status rules:
1. Missing or unverified expiry date -> "Unknown"
2. Renewal started but not completed & verified -> "Renewal Progress"
   (expiry urgency remains separately visible via urgency_warning / days_remaining)
3. Expiry date before today and no verified completed renewal -> "Expired"
4. Today <= expiry date <= today + threshold_days (inclusive) -> "Renewal Upcoming"
5. Expiry date > today + threshold_days -> "Active"
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from app.utils.time_utils import IST, utc_now

DEFAULT_WARNING_THRESHOLD_DAYS = 15

STATUS_ACTIVE = "Active"
STATUS_RENEWAL_PROGRESS = "Renewal Progress"
STATUS_RENEWAL_UPCOMING = "Renewal Upcoming"
STATUS_EXPIRED = "Expired"
STATUS_UNKNOWN = "Unknown"


def get_today_ist(reference_date: dt.date | None = None) -> dt.date:
    """Return today's date in Asia/Kolkata (or explicit fixed test date)."""
    if reference_date is not None:
        return reference_date
    return utc_now().astimezone(IST).date()


def get_configured_threshold_days(explicit_threshold: int | None = None) -> int:
    """Read configurable warning threshold from SystemSetting (default 15 days)."""
    if explicit_threshold is not None:
        return max(0, int(explicit_threshold))
    try:
        from app.models.setting import get_setting_value

        raw = get_setting_value("expiry_warning_threshold_days", str(DEFAULT_WARNING_THRESHOLD_DAYS))
        return max(0, int(raw))
    except Exception:
        return DEFAULT_WARNING_THRESHOLD_DAYS


def calculate_expiry_status(
    expiry_date: dt.date | None,
    renewal_in_progress: bool = False,
    renewal_verified_completed: bool = False,
    new_verified_expiry_date: dt.date | None = None,
    threshold_days: int | None = None,
    reference_date: dt.date | None = None,
) -> dict[str, Any]:
    """Deterministically evaluate workflow status, days remaining, and urgency warning.

    Domain and SSL statuses MUST be evaluated independently via separate calls.
    """
    today = get_today_ist(reference_date)
    threshold = get_configured_threshold_days(threshold_days)

    # A completed and verified renewal recalculates strictly from the new expiry date
    effective_expiry = expiry_date
    effective_in_progress = bool(renewal_in_progress)
    if renewal_verified_completed:
        effective_in_progress = False
        if new_verified_expiry_date is not None:
            effective_expiry = new_verified_expiry_date

    days_remaining: int | None = None
    if effective_expiry is not None:
        days_remaining = (effective_expiry - today).days

    # Rule 1: Renewal Progress takes workflow precedence (never treated as completed)
    # while preserving expiry urgency separately.
    if effective_in_progress:
        urgency_warning = False
        urgency_label = None
        if days_remaining is not None:
            if days_remaining < 0:
                urgency_warning = True
                urgency_label = "OVERDUE_IN_PROGRESS"
            elif days_remaining <= threshold:
                urgency_warning = True
                urgency_label = "URGENT_WITHIN_THRESHOLD"
        return {
            "status": STATUS_RENEWAL_PROGRESS,
            "days_remaining": days_remaining,
            "expiry_date": effective_expiry.isoformat() if effective_expiry else None,
            "threshold_days": threshold,
            "reference_date_ist": today.isoformat(),
            "urgency_warning": urgency_warning,
            "urgency_label": urgency_label,
        }

    # Rule 2: Missing / unverified expiry date -> Unknown (never guessed)
    if effective_expiry is None:
        return {
            "status": STATUS_UNKNOWN,
            "days_remaining": None,
            "expiry_date": None,
            "threshold_days": threshold,
            "reference_date_ist": today.isoformat(),
            "urgency_warning": False,
            "urgency_label": None,
        }

    # Rule 3: Expiry before today -> Expired
    if days_remaining < 0:
        return {
            "status": STATUS_EXPIRED,
            "days_remaining": days_remaining,
            "expiry_date": effective_expiry.isoformat(),
            "threshold_days": threshold,
            "reference_date_ist": today.isoformat(),
            "urgency_warning": True,
            "urgency_label": "EXPIRED",
        }

    # Rule 4: Inclusive 0..threshold_days -> Renewal Upcoming
    if 0 <= days_remaining <= threshold:
        return {
            "status": STATUS_RENEWAL_UPCOMING,
            "days_remaining": days_remaining,
            "expiry_date": effective_expiry.isoformat(),
            "threshold_days": threshold,
            "reference_date_ist": today.isoformat(),
            "urgency_warning": True,
            "urgency_label": "UPCOMING",
        }

    # Rule 5: More than threshold_days remaining -> Active
    return {
        "status": STATUS_ACTIVE,
        "days_remaining": days_remaining,
        "expiry_date": effective_expiry.isoformat(),
        "threshold_days": threshold,
        "reference_date_ist": today.isoformat(),
        "urgency_warning": False,
        "urgency_label": None,
    }


def compute_asset_statuses(
    asset,
    threshold_days: int | None = None,
    reference_date: dt.date | None = None,
) -> dict[str, Any]:
    """Calculate domain and SSL statuses independently for an Asset instance."""
    domain_status = calculate_expiry_status(
        expiry_date=getattr(asset, "domain_expiry_date", None),
        renewal_in_progress=bool(getattr(asset, "domain_renewal_in_progress", False)),
        threshold_days=threshold_days,
        reference_date=reference_date,
    )
    ssl_status = calculate_expiry_status(
        expiry_date=getattr(asset, "ssl_expiry_date", None),
        renewal_in_progress=bool(getattr(asset, "ssl_renewal_in_progress", False)),
        threshold_days=threshold_days,
        reference_date=reference_date,
    )
    return {
        "domain": domain_status,
        "ssl": ssl_status,
    }


def refresh_asset_status_fields(
    asset,
    threshold_days: int | None = None,
    reference_date: dt.date | None = None,
) -> dict[str, Any]:
    """Refresh derived display status fields on an Asset from authoritative logic."""
    computed = compute_asset_statuses(asset, threshold_days=threshold_days, reference_date=reference_date)
    asset.domain_renewal_status = computed["domain"]["status"]
    asset.ssl_renewal_status = computed["ssl"]["status"]
    return computed
