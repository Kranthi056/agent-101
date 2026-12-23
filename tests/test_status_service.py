"""Deterministic Asia/Kolkata status calculation tests with fixed dates and 15-day boundary."""

from __future__ import annotations

import datetime as dt

from app.services.status_service import (
    STATUS_ACTIVE,
    STATUS_EXPIRED,
    STATUS_RENEWAL_PROGRESS,
    STATUS_RENEWAL_UPCOMING,
    STATUS_UNKNOWN,
    calculate_expiry_status,
)

FIXED_TODAY = dt.date(2026, 12, 21)


def test_active_more_than_15_days():
    res = calculate_expiry_status(dt.date(2027, 1, 6), threshold_days=15, reference_date=FIXED_TODAY)
    assert res["status"] == STATUS_ACTIVE
    assert res["days_remaining"] == 16
    assert res["urgency_warning"] is False


def test_exact_15_day_inclusive_boundary_is_renewal_upcoming():
    res = calculate_expiry_status(dt.date(2027, 1, 5), threshold_days=15, reference_date=FIXED_TODAY)
    assert res["status"] == STATUS_RENEWAL_UPCOMING
    assert res["days_remaining"] == 15
    assert res["urgency_warning"] is True


def test_same_day_expiry_is_renewal_upcoming():
    res = calculate_expiry_status(FIXED_TODAY, threshold_days=15, reference_date=FIXED_TODAY)
    assert res["status"] == STATUS_RENEWAL_UPCOMING
    assert res["days_remaining"] == 0
    assert res["urgency_warning"] is True


def test_expired_before_today():
    res = calculate_expiry_status(dt.date(2026, 12, 20), threshold_days=15, reference_date=FIXED_TODAY)
    assert res["status"] == STATUS_EXPIRED
    assert res["days_remaining"] == -1
    assert res["urgency_warning"] is True


def test_unknown_missing_expiry():
    res = calculate_expiry_status(None, threshold_days=15, reference_date=FIXED_TODAY)
    assert res["status"] == STATUS_UNKNOWN
    assert res["days_remaining"] is None


def test_renewal_progress_takes_precedence_with_separate_urgency():
    res = calculate_expiry_status(
        dt.date(2026, 12, 28),
        renewal_in_progress=True,
        threshold_days=15,
        reference_date=FIXED_TODAY,
    )
    assert res["status"] == STATUS_RENEWAL_PROGRESS
    assert res["days_remaining"] == 7
    assert res["urgency_warning"] is True
    assert res["urgency_label"] == "URGENT_WITHIN_THRESHOLD"


def test_verified_renewal_recalculates_from_new_expiry():
    res = calculate_expiry_status(
        dt.date(2026, 12, 20),
        renewal_in_progress=True,
        renewal_verified_completed=True,
        new_verified_expiry_date=dt.date(2027, 12, 20),
        threshold_days=15,
        reference_date=FIXED_TODAY,
    )
    assert res["status"] == STATUS_ACTIVE
    assert res["days_remaining"] == 364
    assert res["urgency_warning"] is False
