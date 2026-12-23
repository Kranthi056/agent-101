"""Service layer for restricted SSL certificate inspection and SSL monitoring APIs (Prompt 8).

Strict rules preserved:
- Inspects ONLY exact hostnames recorded on active workbook Current Asset records.
- Never accepts arbitrary hostnames, URLs, or ports from user requests.
- Enforces active workbook (HTTP 423), canonical RBAC (PERM_SUBMIT_UPDATE for manual
  inspections), and least-privilege asset scope (user_can_access_asset).
- Prevents duplicate concurrent inspections per asset (HTTP 409 INSPECTION_IN_PROGRESS).
- Never auto-overwrites verified Asset.ssl_expiry_date and never creates RenewalEvent.
- Queues a PENDING SSL PendingUpdate (source_channel="SSL_READER") when a verified
  inspection observes a changed certificate expiry date or fingerprint (deduplicated).
- Preserves previously verified SSL expiry metadata on failed or blocked inspections.
- Keeps Domain status and fields completely untouched.
- Caps MonitoringLog and queued PendingUpdate expires_at to parent workbook/asset/user.
"""

from __future__ import annotations

import threading
import uuid
from typing import Any

from flask import current_app
from sqlalchemy import desc

from app.extensions import db
from app.models.asset import Asset
from app.models.monitoring import MonitoringLog
from app.models.pending import OPEN_PENDING_STATUSES, PendingStatus, PendingUpdate
from app.services.authorization_service import (
    PERM_SUBMIT_UPDATE,
    PERM_VIEW_ASSETS,
    filter_assets_for_user,
    get_permitted_asset_codes_for_user,
    user_can_access_asset,
    user_has_all_assets,
    user_has_permission,
)
from app.services.retention_service import (
    prevent_expired_record_access,
    record_audit_event,
    stamp_retention_fields,
)
from app.services.ssl_inspector import (
    FAILED_OUTCOMES,
    OUTCOME_BLOCKED_NETWORK,
    OUTCOME_NOT_INSPECTED,
    SslInspectionResult,
    inspect_certificate_tls,
)
from app.services.status_service import (
    STATUS_ACTIVE,
    STATUS_EXPIRED,
    STATUS_RENEWAL_PROGRESS,
    STATUS_RENEWAL_UPCOMING,
    STATUS_UNKNOWN,
    compute_asset_statuses,
    get_configured_threshold_days,
)
from app.services.workbook_service import WorkbookError, require_active_workbook
from app.utils.time_utils import ensure_utc, to_ist_display


class SslReaderError(Exception):
    """Structured error carrying HTTP status code and machine-readable code."""

    def __init__(self, message: str, status_code: int = 400, code: str = "SSL_READER_ERROR"):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


# Thread-safe in-process guard preventing duplicate simultaneous checks for the same asset
_IN_FLIGHT_LOCK = threading.Lock()
_IN_FLIGHT_KEYS: set[tuple[str, str]] = set()


def _empty_status_counts() -> dict[str, int]:
    return {
        STATUS_ACTIVE: 0,
        STATUS_RENEWAL_UPCOMING: 0,
        STATUS_RENEWAL_PROGRESS: 0,
        STATUS_EXPIRED: 0,
        STATUS_UNKNOWN: 0,
    }


def _cap_expiry(*candidates):
    valid = [ensure_utc(c) for c in candidates if c is not None]
    if not valid:
        return stamp_retention_fields()["expires_at"]
    return min(valid)


def _find_open_observed_ssl_pending(
    workbook_id: str,
    asset: Asset,
    observed_expiry,
    observed_fingerprint: str | None,
) -> PendingUpdate | None:
    """Return an existing open SSL_READER pending update for the same observed certificate."""
    open_rows = prevent_expired_record_access(
        PendingUpdate.query.filter(
            PendingUpdate.workbook_id == workbook_id,
            PendingUpdate.asset_id == asset.id,
            PendingUpdate.update_type == "SSL",
            PendingUpdate.source_channel == "SSL_READER",
            PendingUpdate.processing_status.in_(OPEN_PENDING_STATUSES),
        ),
        PendingUpdate,
    ).all()
    for row in open_rows:
        row_fp = (row.extra_fields_json or {}).get("observed_fingerprint")
        if row.parsed_expiry_date == observed_expiry and row_fp == observed_fingerprint:
            return row
    return None


def _queue_observed_ssl_change(
    workbook,
    asset: Asset,
    user,
    result: SslInspectionResult,
) -> PendingUpdate | None:
    """Queue a human-review PendingUpdate when a verified inspection sees a changed certificate.

    NEVER overwrites asset.ssl_expiry_date and NEVER creates a RenewalEvent.
    """
    if not result.is_trusted_inspection or result.certificate_expiry_date is None:
        return None

    expiry_changed = asset.ssl_expiry_date != result.certificate_expiry_date
    fingerprint_changed = bool(
        result.certificate_fingerprint
        and asset.ssl_fingerprint
        and asset.ssl_fingerprint.strip().upper() != result.certificate_fingerprint.strip().upper()
    )
    if not (expiry_changed or fingerprint_changed):
        return None

    existing = _find_open_observed_ssl_pending(
        workbook.id, asset, result.certificate_expiry_date, result.certificate_fingerprint
    )
    if existing is not None:
        return existing

    meta = stamp_retention_fields(result.checked_at_utc)
    meta["expires_at"] = _cap_expiry(
        meta["expires_at"],
        getattr(workbook, "expires_at", None),
        getattr(asset, "expires_at", None),
        getattr(user, "expires_at", None) if user is not None else None,
    )

    prev_expiry_str = asset.ssl_expiry_date.isoformat() if asset.ssl_expiry_date else "Not recorded"
    new_expiry_str = result.certificate_expiry_date.isoformat()
    sender_identity = user.email if user is not None else "system:scheduler"
    submitted_by_id = user.id if user is not None else None

    pending = PendingUpdate(
        update_id=f"UPD-SSL-{uuid.uuid4().hex[:6].upper()}",
        workbook_id=workbook.id,
        asset_id=asset.id,
        target_asset_code=asset.asset_id,
        organisation=asset.organisation,
        hostname_or_domain=result.hostname or asset.ssl_hostname or asset.domain_or_subdomain,
        received_at=result.checked_at_utc,
        source_channel="SSL_READER",
        sender_identity=sender_identity,
        submitted_by_user_id=submitted_by_id,
        update_type="SSL",
        asset_type=asset.asset_type,
        field_name="ssl_expiry_date",
        previous_value=prev_expiry_str,
        proposed_value=new_expiry_str,
        previous_expiry_date=asset.ssl_expiry_date,
        parsed_renewal_start_date=result.certificate_issue_date,
        parsed_expiry_date=result.certificate_expiry_date,
        processing_status=PendingStatus.PENDING.value,
        notes=(
            f"Observed via restricted SSL certificate reader ({result.verification_result}). "
            "Human review required before updating verified SSL expiry date."
        ),
        extra_fields_json={
            "observed_issuer": result.certificate_issuer,
            "observed_subject": result.certificate_subject,
            "observed_serial_number": result.certificate_serial_number,
            "observed_fingerprint": result.certificate_fingerprint,
            "observed_san_names": result.certificate_san_names[:50],
            "hostname_coverage_status": result.hostname_coverage_status,
            "verification_result": result.verification_result,
            "expiry_changed": expiry_changed,
            "fingerprint_changed": fingerprint_changed,
        },
        **meta,
    )
    db.session.add(pending)
    db.session.flush()
    return pending


def inspect_asset_ssl(
    user,
    asset_code: str,
    *,
    inspector_fn=None,
) -> dict[str, Any]:
    """Run a restricted exact-hostname SSL inspection for one authorised active asset."""
    if not user_has_permission(user, PERM_SUBMIT_UPDATE):
        raise SslReaderError(
            "You do not have permission to initiate SSL certificate inspections.",
            403,
            "FORBIDDEN",
        )

    try:
        wb = require_active_workbook()
    except WorkbookError as exc:
        raise SslReaderError(str(exc), exc.status_code, "NO_ACTIVE_WORKBOOK") from exc

    cleaned_code = (asset_code or "").strip()
    if not cleaned_code:
        raise SslReaderError("Asset ID is required.", 400, "INVALID_ASSET_ID")

    if not user_can_access_asset(user, cleaned_code):
        record_audit_event(
            actor_email=user.email,
            actor_id=user.id,
            action="SSL_INSPECTION_DENIED",
            entity_type="asset",
            entity_id=cleaned_code,
            status="DENIED",
            summary=f"Asset access denied for SSL inspection of {cleaned_code}.",
        )
        db.session.commit()
        raise SslReaderError("You do not have access to inspect this asset.", 403, "ASSET_ACCESS_DENIED")

    asset = prevent_expired_record_access(
        Asset.query.filter_by(workbook_id=wb.id, asset_id=cleaned_code),
        Asset,
    ).first()
    if asset is None:
        raise SslReaderError(
            f"Asset '{cleaned_code}' was not found in the active workbook.",
            404,
            "ASSET_NOT_FOUND",
        )

    inflight_key = (str(wb.id), asset.asset_id)
    with _IN_FLIGHT_LOCK:
        if inflight_key in _IN_FLIGHT_KEYS:
            raise SslReaderError(
                f"An SSL inspection is already in progress for '{asset.asset_id}'. Please wait for it to finish.",
                409,
                "INSPECTION_IN_PROGRESS",
            )
        _IN_FLIGHT_KEYS.add(inflight_key)

    try:
        # Use ONLY the exact hostname stored on the Current asset record
        exact_target = (asset.ssl_hostname or asset.domain_or_subdomain or "").strip()
        threshold_days = get_configured_threshold_days()
        run_inspect = inspector_fn or inspect_certificate_tls
        result: SslInspectionResult = run_inspect(
            exact_target,
            port=int(current_app.config.get("SSL_READER_PORT", 443)),
            timeout=float(current_app.config.get("SSL_READER_CONNECT_TIMEOUT_SECONDS", 5.0)),
            allow_internal_targets=bool(current_app.config.get("SSL_READER_ALLOW_INTERNAL_TARGETS", False)),
            allowed_internal_hosts=frozenset(
                current_app.config.get("SSL_READER_ALLOWED_INTERNAL_HOSTS", frozenset())
            ),
            threshold_days=threshold_days,
        )

        # Queue human-review PendingUpdate ONLY when trusted cert metadata differs
        pending_record = None
        if result.is_trusted_inspection:
            pending_record = _queue_observed_ssl_change(wb, asset, user, result)

        observed_change = pending_record is not None

        # Stamp retention strictly capped to parent workbook and asset expiry
        log_meta = stamp_retention_fields(result.checked_at_utc)
        log_meta["expires_at"] = _cap_expiry(
            log_meta["expires_at"],
            getattr(wb, "expires_at", None),
            getattr(asset, "expires_at", None),
        )

        mon_log = MonitoringLog(
            workbook_id=wb.id,
            asset_id=asset.id,
            hostname=(result.hostname or exact_target or "not-recorded")[:255],
            check_timestamp=result.checked_at_utc,
            check_status=result.check_status,
            certificate_issuer=result.certificate_issuer,
            certificate_subject=result.certificate_subject,
            certificate_serial_number=result.certificate_serial_number,
            certificate_fingerprint=result.certificate_fingerprint,
            certificate_san_names=result.san_names_text,
            certificate_issue_date=result.certificate_issue_date,
            certificate_expiry_date=result.certificate_expiry_date,
            hostname_verified=result.hostname_verified,
            hostname_coverage_status=result.hostname_coverage_status,
            verification_result=result.verification_result,
            observed_change_detected=observed_change,
            pending_update_id=pending_record.id if pending_record else None,
            requested_by_user_id=user.id,
            error_message=result.error_message,
            **log_meta,
        )
        db.session.add(mon_log)

        # Update ONLY inspection tracking fields — NEVER auto-overwrite verified ssl_expiry_date
        # and NEVER touch any domain_* field.
        asset.last_ssl_check = result.checked_at_utc
        asset.ssl_check_status = result.check_status

        if result.check_status == OUTCOME_BLOCKED_NETWORK:
            audit_action = "SSL_INSPECTION_BLOCKED"
            audit_status = "DENIED"
        elif result.check_status in FAILED_OUTCOMES:
            audit_action = "SSL_INSPECTION_FAILED"
            audit_status = "WARNING"
        elif result.check_status == OUTCOME_NOT_INSPECTED:
            audit_action = "SSL_INSPECTION_SKIPPED"
            audit_status = "WARNING"
        else:
            audit_action = "SSL_INSPECTION_COMPLETED"
            audit_status = "SUCCESS"

        summary_bits = [f"asset={asset.asset_id}", f"status={result.check_status}"]
        if result.certificate_expiry_date:
            summary_bits.append(f"observed_expiry={result.certificate_expiry_date.isoformat()}")
        if pending_record is not None:
            summary_bits.append(f"pending={pending_record.update_id}")
        if result.error_message:
            summary_bits.append(f"reason={result.error_message[:140]}")

        record_audit_event(
            actor_email=user.email,
            actor_id=user.id,
            action=audit_action,
            entity_type="asset",
            entity_id=asset.asset_id,
            status=audit_status,
            summary=" | ".join(summary_bits),
        )
        db.session.commit()

        computed = compute_asset_statuses(asset, threshold_days=threshold_days)
        return {
            "asset_id": asset.asset_id,
            "hostname": mon_log.hostname,
            "check_status": result.check_status,
            "verification_result": result.verification_result,
            "hostname_verified": result.hostname_verified,
            "hostname_coverage_status": result.hostname_coverage_status,
            "certificate_issuer": result.certificate_issuer,
            "certificate_subject": result.certificate_subject,
            "certificate_serial_number": result.certificate_serial_number,
            "certificate_fingerprint": result.certificate_fingerprint,
            "certificate_san_names": result.certificate_san_names[:50],
            "certificate_issue_date": result.certificate_issue_date.isoformat()
            if result.certificate_issue_date
            else None,
            "observed_expiry_date": result.certificate_expiry_date.isoformat()
            if result.certificate_expiry_date
            else None,
            "observed_days_remaining": result.days_remaining,
            "verified_ssl_expiry_date": computed["ssl"]["expiry_date"],
            "verified_ssl_status": computed["ssl"]["status"],
            "error_message": result.error_message,
            "last_ssl_check": to_ist_display(asset.last_ssl_check),
            "observed_change_detected": observed_change,
            "pending_review_queued": pending_record is not None,
            "pending_update_code": pending_record.update_id if pending_record else None,
            "log": mon_log.to_dict(),
        }
    except Exception:
        db.session.rollback()
        raise
    finally:
        with _IN_FLIGHT_LOCK:
            _IN_FLIGHT_KEYS.discard(inflight_key)


def get_ssl_inventory(user, filters: dict[str, str] | None = None) -> dict[str, Any]:
    """Return active workbook SSL inventory, org facets, status counts, and 10-day logs."""
    if not user_has_permission(user, PERM_VIEW_ASSETS):
        raise SslReaderError("You do not have permission to view SSL records.", 403, "FORBIDDEN")

    try:
        wb = require_active_workbook()
    except WorkbookError as exc:
        raise SslReaderError(str(exc), exc.status_code, "NO_ACTIVE_WORKBOOK") from exc

    opts = filters or {}
    q = (opts.get("q") or "").strip()[:200]
    organisation = (opts.get("organisation") or "").strip()
    status_filter = (opts.get("status") or "").strip()
    inspection_filter = (opts.get("inspection_result") or "").strip().upper()
    expiring_only = opts.get("expiring") in ("1", "true", "yes")
    failed_only = opts.get("failed") in ("1", "true", "yes")

    threshold_days = get_configured_threshold_days()

    base_query = filter_assets_for_user(
        prevent_expired_record_access(Asset.query.filter_by(workbook_id=wb.id), Asset),
        user,
    )
    all_assets = base_query.all()
    organisations = sorted({a.organisation for a in all_assets if a.organisation})

    # Preload latest non-expired MonitoringLog per asset
    asset_ids = [a.id for a in all_assets]
    latest_logs: dict[int, MonitoringLog] = {}
    open_ssl_pending_asset_ids: set[int] = set()
    if asset_ids:
        logs_rows = (
            prevent_expired_record_access(
                MonitoringLog.query.filter(
                    MonitoringLog.asset_id.in_(asset_ids),
                ),
                MonitoringLog,
            )
            .order_by(desc(MonitoringLog.check_timestamp), desc(MonitoringLog.id))
            .all()
        )
        for row in logs_rows:
            if row.asset_id not in latest_logs:
                latest_logs[row.asset_id] = row

        pending_rows = prevent_expired_record_access(
            PendingUpdate.query.filter(
                PendingUpdate.workbook_id == wb.id,
                PendingUpdate.asset_id.in_(asset_ids),
                PendingUpdate.update_type == "SSL",
                PendingUpdate.source_channel == "SSL_READER",
                PendingUpdate.processing_status.in_(OPEN_PENDING_STATUSES),
            ),
            PendingUpdate,
        ).all()
        open_ssl_pending_asset_ids = {r.asset_id for r in pending_rows if r.asset_id is not None}

    q_lower = q.lower()
    counts = _empty_status_counts()
    inspection_counts: dict[str, int] = {}
    items: list[dict[str, Any]] = []

    for asset in all_assets:
        computed = compute_asset_statuses(asset, threshold_days=threshold_days)
        ssl_info = computed["ssl"]
        counts[ssl_info["status"]] = counts.get(ssl_info["status"], 0) + 1

        latest = latest_logs.get(asset.id)
        last_outcome = (latest.check_status if latest else asset.ssl_check_status) or OUTCOME_NOT_INSPECTED
        inspection_counts[last_outcome] = inspection_counts.get(last_outcome, 0) + 1

        if organisation and (asset.organisation or "") != organisation:
            continue
        if status_filter and ssl_info["status"] != status_filter:
            continue
        if inspection_filter and last_outcome.upper() != inspection_filter:
            continue
        if expiring_only and ssl_info["status"] != STATUS_RENEWAL_UPCOMING:
            continue
        if failed_only and last_outcome not in FAILED_OUTCOMES:
            continue
        if q_lower:
            hay = " ".join(
                str(x or "")
                for x in (
                    asset.asset_id,
                    asset.organisation,
                    asset.ssl_hostname,
                    asset.domain_or_subdomain,
                    asset.ssl_provider,
                    asset.ssl_issuer,
                    latest.certificate_issuer if latest else "",
                    latest.certificate_subject if latest else "",
                )
            ).lower()
            if q_lower not in hay:
                continue

        items.append(
            {
                "asset_id": asset.asset_id,
                "organisation": asset.organisation,
                "domain_or_subdomain": asset.domain_or_subdomain,
                "ssl_hostname": asset.ssl_hostname or asset.domain_or_subdomain,
                "ssl_provider": asset.ssl_provider,
                "ssl_issuer": asset.ssl_issuer,
                "ssl_subject": asset.ssl_subject,
                "ssl_serial_number": asset.ssl_serial_number,
                "ssl_fingerprint": asset.ssl_fingerprint,
                "ssl_san_names": asset.ssl_san_names,
                "ssl_type": asset.ssl_type,
                "ssl_issue_date": asset.ssl_issue_date.isoformat() if asset.ssl_issue_date else None,
                "ssl_expiry_date": ssl_info["expiry_date"],
                "days_remaining": ssl_info["days_remaining"],
                "status": ssl_info["status"],
                "urgency_warning": ssl_info["urgency_warning"],
                "ssl_auto_renew": asset.ssl_auto_renew,
                "ssl_verification_status": asset.ssl_verification_status or "Unverified",
                "last_ssl_check": to_ist_display(asset.last_ssl_check),
                "ssl_check_status": asset.ssl_check_status or OUTCOME_NOT_INSPECTED,
                "last_inspection_result": last_outcome,
                "verification_result": latest.verification_result if latest else None,
                "hostname_verified": latest.hostname_verified if latest else None,
                "hostname_coverage_status": latest.hostname_coverage_status if latest else None,
                "observed_issuer": latest.certificate_issuer if latest else None,
                "observed_subject": latest.certificate_subject if latest else None,
                "observed_expiry_date": latest.certificate_expiry_date.isoformat()
                if latest and latest.certificate_expiry_date
                else None,
                "observed_fingerprint": latest.certificate_fingerprint if latest else None,
                "observed_serial_number": latest.certificate_serial_number if latest else None,
                "observed_san_names": latest.certificate_san_names if latest else None,
                "last_error_message": latest.error_message if latest else None,
                "observed_change_pending": asset.id in open_ssl_pending_asset_ids,
                "monitoring_enabled": bool(asset.monitoring_enabled),
            }
        )

    items.sort(
        key=lambda r: (
            r["days_remaining"] is None,
            r["days_remaining"] if r["days_remaining"] is not None else 0,
        )
    )

    mon_q = prevent_expired_record_access(
        MonitoringLog.query.join(Asset, MonitoringLog.asset_id == Asset.id).filter(
            Asset.workbook_id == wb.id
        ),
        MonitoringLog,
    )
    if not user_has_all_assets(user):
        permitted_codes = get_permitted_asset_codes_for_user(user)
        mon_q = (
            mon_q.filter(Asset.asset_id.in_(permitted_codes))
            if permitted_codes
            else mon_q.filter(Asset.id == -1)
        )
    logs = [
        log.to_dict()
        for log in mon_q.order_by(desc(MonitoringLog.check_timestamp), desc(MonitoringLog.id)).limit(50).all()
    ]

    from app.models.monitoring import MonitoringRun
    from app.services.monitoring_service import (
        _redact_run_for_user,
        get_scheduler_badge_text,
        get_scheduler_status_snapshot,
    )

    scheduler_snapshot = get_scheduler_status_snapshot(user)
    recent_runs = [
        _redact_run_for_user(r.to_dict(), user)
        for r in prevent_expired_record_access(
            MonitoringRun.query.filter_by(workbook_id=wb.id),
            MonitoringRun,
        )
        .order_by(desc(MonitoringRun.started_at), desc(MonitoringRun.id))
        .limit(10)
        .all()
    ]
    can_run = user_has_permission(user, PERM_SUBMIT_UPDATE)

    return {
        "has_active_workbook": True,
        "items": items,
        "counts": counts,
        "inspection_counts": inspection_counts,
        "facets": {
            "organisations": organisations,
            "inspection_results": sorted(
                {
                    "VALID",
                    "EXPIRING",
                    "EXPIRED",
                    "HOSTNAME_MISMATCH",
                    "UNTRUSTED_CERT",
                    "INVALID_CERT",
                    "TLS_ERROR",
                    "DNS_ERROR",
                    "BLOCKED_NETWORK",
                    "NOT_INSPECTED",
                }
            ),
        },
        "monitoring_logs": logs,
        "monitoring_runs": recent_runs,
        "can_inspect": can_run,
        "can_run_monitoring": can_run,
        "monitoring_configured": True,
        "reader_mode": "RESTRICTED_EXACT_HOST",
        "scheduler_status": get_scheduler_badge_text(scheduler_snapshot),
        "scheduler": scheduler_snapshot,
        "threshold_days": threshold_days,
    }


def get_asset_ssl_logs(user, asset_code: str, limit: int = 25) -> dict[str, Any]:
    """Return 10-day retention-filtered monitoring logs for one authorised asset."""
    if not user_has_permission(user, PERM_VIEW_ASSETS):
        raise SslReaderError("You do not have permission to view SSL monitoring logs.", 403, "FORBIDDEN")

    try:
        wb = require_active_workbook()
    except WorkbookError as exc:
        raise SslReaderError(str(exc), exc.status_code, "NO_ACTIVE_WORKBOOK") from exc

    cleaned_code = (asset_code or "").strip()
    if not user_can_access_asset(user, cleaned_code):
        raise SslReaderError("You do not have access to this asset.", 403, "ASSET_ACCESS_DENIED")

    asset = prevent_expired_record_access(
        Asset.query.filter_by(workbook_id=wb.id, asset_id=cleaned_code),
        Asset,
    ).first()
    if asset is None:
        raise SslReaderError(f"Asset '{cleaned_code}' not found in the active workbook.", 404, "ASSET_NOT_FOUND")

    capped_limit = min(max(int(limit), 1), 100)
    rows = (
        prevent_expired_record_access(
            MonitoringLog.query.filter(
                MonitoringLog.asset_id == asset.id,
                (MonitoringLog.workbook_id == wb.id) | (MonitoringLog.workbook_id.is_(None)),
            ),
            MonitoringLog,
        )
        .order_by(desc(MonitoringLog.check_timestamp), desc(MonitoringLog.id))
        .limit(capped_limit)
        .all()
    )
    return {
        "asset_id": asset.asset_id,
        "hostname": asset.ssl_hostname or asset.domain_or_subdomain,
        "logs": [r.to_dict() for r in rows],
    }
