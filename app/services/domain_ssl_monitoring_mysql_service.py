"""Phase 4.2 — Pure-PyMySQL Domain & SSL monitoring service (zero SQLAlchemy).

Reuses:
- `app.services.monitoring_core.is_root_domain_eligible`
- `app.services.status_service.calculate_expiry_status` (Asia/Kolkata, explicit threshold)
- `app.services.domain_verification_service.get_configured_domain_adapter`
- `app.services.ssl_inspector.inspect_certificate_tls` (exact hostname, SNI, CERT_REQUIRED)

Guarantees:
- Never auto-overwrites approved Current workbook `domain_expiry_date` or `ssl_expiry_date`.
- Never treats subdomains as independent registered domains.
- Never merges Domain status with SSL status.
- Queues deduplicated `PENDING` `PendingUpdate` rows when trusted observations differ.
- Stores idempotent observations in `monitoring_logs` capped to 10-day retention.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from typing import Any, Mapping

from app.repositories.asset_repository import AssetRepository
from app.repositories.monitoring_repository import MonitoringRepository
from app.repositories.pending_update_repository import PendingUpdateRepository
from app.repositories.workbook_repository import WorkbookRepository
from app.services.domain_verification_service import (
    DomainVerificationAdapter,
    DomainVerificationResult,
    get_configured_domain_adapter,
)
from app.services.monitoring_core import (
    SOURCE_MANUAL,
    TYPE_DOMAIN_CALC,
    TYPE_SSL_INSPECT,
    build_expiry_cycle,
    calculate_reminder_stage,
    is_root_domain_eligible,
)
from app.services.ssl_inspector import (
    DEFAULT_TLS_PORT,
    OUTCOME_NOT_INSPECTED,
    SslInspectionResult,
    inspect_certificate_tls,
)
from app.services.status_service import (
    DEFAULT_WARNING_THRESHOLD_DAYS,
    STATUS_ACTIVE,
    STATUS_EXPIRED,
    STATUS_RENEWAL_PROGRESS,
    STATUS_RENEWAL_UPCOMING,
    STATUS_UNKNOWN,
    calculate_expiry_status,
)
from app.utils.time_utils import IST, ensure_utc, utc_now
from database.transaction import transaction


def _cap_expiry(*candidates: dt.datetime | None) -> dt.datetime:
    base = utc_now() + dt.timedelta(days=10)
    valid = [ensure_utc(c) for c in candidates if c is not None]
    return min(valid) if valid else base


def _get_threshold_days(pool: Any, workbook_repo: WorkbookRepository | None = None) -> int:
    repo = workbook_repo or WorkbookRepository(pool)
    try:
        raw = repo.get_system_setting("expiry_warning_threshold_days")
        if raw is not None and str(raw).strip():
            return max(0, int(raw))
    except Exception:
        pass
    return DEFAULT_WARNING_THRESHOLD_DAYS


def _make_obs_idem_key(
    *,
    monitoring_type: str,
    workbook_id: str,
    asset_pk: int,
    run_id: str | None,
    day_bucket: str,
) -> str:
    scope = run_id or day_bucket
    raw = f"{monitoring_type}:{workbook_id}:{asset_pk}:{scope}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:64]


def _coerce_date(val: Any) -> dt.date | None:
    if val is None:
        return None
    if isinstance(val, dt.datetime):
        return val.date()
    if isinstance(val, dt.date):
        return val
    if isinstance(val, str) and len(val.strip()) >= 10:
        try:
            return dt.date.fromisoformat(val.strip()[:10])
        except ValueError:
            return None
    return None


def _queue_domain_pending_if_changed(
    pending_repo: PendingUpdateRepository,
    *,
    workbook: Mapping[str, Any],
    asset: Mapping[str, Any],
    result: DomainVerificationResult,
    connection: Any,
) -> dict[str, Any] | None:
    if result.status != "VERIFIED" or result.observed_expiry_date is None:
        return None
    current_expiry = _coerce_date(asset.get("domain_expiry_date"))
    if current_expiry == result.observed_expiry_date:
        return None

    open_rows = pending_repo.list_by_asset_code(
        str(workbook["id"]),
        str(asset["asset_id"]),
        connection=connection,
    )
    for row in open_rows:
        if (
            str(row.get("update_type") or "").upper() == "DOMAIN"
            and str(row.get("source_channel") or "").upper() == "DOMAIN_MONITOR"
            and str(row.get("processing_status") or "").upper() in {"PENDING", "IN_REVIEW"}
            and _coerce_date(row.get("parsed_expiry_date")) == result.observed_expiry_date
        ):
            return row

    now = utc_now()
    exp = _cap_expiry(now + dt.timedelta(days=10), workbook.get("expires_at"), asset.get("expires_at"))
    payload = {
        "update_id": f"UPD-DOM-{uuid.uuid4().hex[:6].upper()}",
        "workbook_id": str(workbook["id"]),
        "asset_id": int(asset["id"]),
        "target_asset_code": str(asset["asset_id"]),
        "organisation": asset.get("organisation"),
        "hostname_or_domain": result.verified_root_domain or asset.get("domain_or_subdomain"),
        "received_at": result.checked_at,
        "source_channel": "DOMAIN_MONITOR",
        "sender_identity": "system:monitor",
        "update_type": "DOMAIN",
        "asset_type": asset.get("asset_type"),
        "field_name": "domain_expiry_date",
        "previous_value": current_expiry.isoformat() if current_expiry else "Not recorded",
        "proposed_value": result.observed_expiry_date.isoformat(),
        "previous_expiry_date": current_expiry,
        "parsed_expiry_date": result.observed_expiry_date,
        "proposed_registrar": result.registrar,
        "processing_status": "PENDING",
        "notes": (
            f"Observed via {result.source_name} (status={result.status}). "
            "Human review required before updating approved domain expiry date."
        ),
        "extra_fields_json": {
            "observation_source": result.source_name,
            "confidence_status": "CONFIRMED" if result.status == "VERIFIED" else "UNAVAILABLE",
            "evidence": result.evidence,
        },
        "created_at": now,
        "expires_at": exp,
        "retention_status": "ACTIVE",
        "scheduled_deletion_status": "SCHEDULED",
    }
    return pending_repo.create_pending_update(payload, connection=connection)


def _queue_ssl_pending_if_changed(
    pending_repo: PendingUpdateRepository,
    *,
    workbook: Mapping[str, Any],
    asset: Mapping[str, Any],
    result: SslInspectionResult,
    requested_by_user_id: int | None,
    connection: Any,
) -> dict[str, Any] | None:
    if not result.is_trusted_inspection or result.certificate_expiry_date is None:
        return None
    current_expiry = _coerce_date(asset.get("ssl_expiry_date"))
    current_fp = (asset.get("ssl_fingerprint") or "").strip().upper()
    observed_fp = (result.certificate_fingerprint or "").strip().upper()
    expiry_changed = current_expiry != result.certificate_expiry_date
    fingerprint_changed = bool(current_fp and observed_fp and current_fp != observed_fp)
    if not (expiry_changed or fingerprint_changed):
        return None

    open_rows = pending_repo.list_by_asset_code(
        str(workbook["id"]),
        str(asset["asset_id"]),
        connection=connection,
    )
    for row in open_rows:
        if (
            str(row.get("update_type") or "").upper() == "SSL"
            and str(row.get("source_channel") or "").upper() == "SSL_READER"
            and str(row.get("processing_status") or "").upper() in {"PENDING", "IN_REVIEW"}
        ):
            extra = row.get("extra_fields_json") or {}
            if (
                _coerce_date(row.get("parsed_expiry_date")) == result.certificate_expiry_date
                and (extra.get("observed_fingerprint") or "").upper() == observed_fp
            ):
                return row

    now = utc_now()
    exp = _cap_expiry(now + dt.timedelta(days=10), workbook.get("expires_at"), asset.get("expires_at"))
    payload = {
        "update_id": f"UPD-SSL-{uuid.uuid4().hex[:6].upper()}",
        "workbook_id": str(workbook["id"]),
        "asset_id": int(asset["id"]),
        "target_asset_code": str(asset["asset_id"]),
        "organisation": asset.get("organisation"),
        "hostname_or_domain": result.hostname or asset.get("ssl_hostname") or asset.get("domain_or_subdomain"),
        "received_at": result.checked_at_utc,
        "source_channel": "SSL_READER",
        "sender_identity": "system:monitor",
        "submitted_by_user_id": requested_by_user_id,
        "update_type": "SSL",
        "asset_type": asset.get("asset_type"),
        "field_name": "ssl_expiry_date",
        "previous_value": current_expiry.isoformat() if current_expiry else "Not recorded",
        "proposed_value": result.certificate_expiry_date.isoformat(),
        "previous_expiry_date": current_expiry,
        "parsed_renewal_start_date": result.certificate_issue_date,
        "parsed_expiry_date": result.certificate_expiry_date,
        "processing_status": "PENDING",
        "notes": (
            f"Observed via exact-hostname SSL inspection ({result.verification_result}). "
            "Human review required before updating approved SSL expiry date."
        ),
        "extra_fields_json": {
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
        "created_at": now,
        "expires_at": exp,
        "retention_status": "ACTIVE",
        "scheduled_deletion_status": "SCHEDULED",
    }
    return pending_repo.create_pending_update(payload, connection=connection)


def check_domain_for_asset_mysql(
    pool: Any,
    *,
    workbook_id: str,
    asset_pk: int,
    run_id: str | None = None,
    trigger_source: str = SOURCE_MANUAL,
    requested_by_user_id: int | None = None,
    adapter: DomainVerificationAdapter | None = None,
    app_config: Mapping[str, Any] | None = None,
    threshold_days: int | None = None,
    include_phase4_columns: bool = True,
) -> dict[str, Any]:
    """Evaluate domain status (and optional RDAP observation) for one authorised asset."""
    wb_repo = WorkbookRepository(pool)
    asset_repo = AssetRepository(pool)
    mon_repo = MonitoringRepository(pool)
    pending_repo = PendingUpdateRepository(pool)

    wb = wb_repo.find_by_id(workbook_id)
    if not wb or not wb.get("is_active") or str(wb.get("state") or "").upper() != "ACTIVE":
        return {"skipped": True, "error_code": "NO_ACTIVE_WORKBOOK", "error_message": "No active workbook."}

    asset = asset_repo.find_by_id(asset_pk, workbook_id=workbook_id)
    if not asset:
        return {"skipped": True, "error_code": "ASSET_NOT_FOUND", "error_message": "Asset not found or expired."}

    now = utc_now()
    today_ist = now.astimezone(IST).date()
    eff_threshold = threshold_days if threshold_days is not None else _get_threshold_days(pool, wb_repo)

    eligible, eligibility_reason = is_root_domain_eligible(
        asset.get("asset_type"),
        asset.get("parent_domain_id"),
        asset.get("extra_fields_json"),
    )

    domain_status = calculate_expiry_status(
        expiry_date=_coerce_date(asset.get("domain_expiry_date")),
        renewal_in_progress=bool(asset.get("domain_renewal_in_progress")),
        threshold_days=eff_threshold,
        reference_date=today_ist,
    )

    hostname = str(asset.get("domain_or_subdomain") or "").strip()
    if not eligible:
        obs_source = "ELIGIBILITY_GUARD"
        confidence = "SKIPPED"
        check_status = "SKIPPED_SUBDOMAIN"
        ver_result = eligibility_reason
        err_msg = "Subdomain skipped from independent domain registration check."
        pending_row = None
        verify_res = None
    else:
        dom_adapter = adapter or get_configured_domain_adapter(dict(app_config or {}))
        verify_res = dom_adapter.verify_domain_expiry(hostname)
        obs_source = verify_res.source_name
        if verify_res.status == "VERIFIED":
            confidence = "CONFIRMED"
            check_status = "VERIFIED"
        elif verify_res.status == "UNAVAILABLE":
            confidence = "UNAVAILABLE"
            check_status = "UNAVAILABLE"
        elif verify_res.status == "INCONCLUSIVE":
            confidence = "ESTIMATED" if verify_res.observed_expiry_date else "UNAVAILABLE"
            check_status = "INCONCLUSIVE"
        else:
            confidence = "UNAVAILABLE"
            check_status = "FAILED"
        ver_result = verify_res.status
        err_msg = verify_res.error_summary
        pending_row = None

    idem_key = _make_obs_idem_key(
        monitoring_type=TYPE_DOMAIN_CALC,
        workbook_id=workbook_id,
        asset_pk=int(asset["id"]),
        run_id=run_id,
        day_bucket=today_ist.isoformat(),
    )

    exp_ts = _cap_expiry(now + dt.timedelta(days=10), wb.get("expires_at"), asset.get("expires_at"))

    with transaction(pool) as conn:
        if verify_res is not None and verify_res.status == "VERIFIED":
            pending_row = _queue_domain_pending_if_changed(
                pending_repo, workbook=wb, asset=asset, result=verify_res, connection=conn
            )

        log_id, inserted = mon_repo.insert_observation_log(
            {
                "run_id": run_id,
                "monitoring_type": TYPE_DOMAIN_CALC,
                "trigger_source": trigger_source,
                "workbook_id": workbook_id,
                "asset_id": int(asset["id"]),
                "hostname": hostname or "not-recorded",
                "started_at": now,
                "completed_at": utc_now(),
                "check_timestamp": now,
                "check_status": check_status,
                "calculated_status": domain_status["status"],
                "days_remaining": domain_status["days_remaining"],
                "certificate_expiry_date": verify_res.observed_expiry_date if verify_res else None,
                "verification_result": ver_result,
                "observed_change_detected": pending_row is not None,
                "pending_update_id": int(pending_row["id"]) if pending_row else None,
                "requested_by_user_id": requested_by_user_id,
                "error_message": err_msg,
                "expires_at": exp_ts,
                "idempotency_key": idem_key,
                "observation_source": obs_source,
                "confidence_status": confidence,
                "error_classification": None if check_status in {"VERIFIED", "SKIPPED_SUBDOMAIN"} else check_status,
            },
            include_phase4_columns=include_phase4_columns,
            now=now,
            connection=conn,
        )

        # Update derived workflow status ONLY — NEVER overwrite approved domain_expiry_date
        asset_repo.update_statuses(
            int(asset["id"]),
            workbook_id,
            domain_renewal_status=domain_status["status"],
            connection=conn,
        )

        # Prepare internal deduplicated dashboard reminder if threshold matches
        if eligible and domain_status["status"] in {STATUS_RENEWAL_UPCOMING, STATUS_EXPIRED, STATUS_RENEWAL_PROGRESS}:
            cycle = build_expiry_cycle("DOMAIN", _coerce_date(asset.get("domain_expiry_date")))
            stage = calculate_reminder_stage(domain_status["days_remaining"], today_ist)
            if cycle and stage:
                mon_repo.insert_dashboard_reminder(
                    asset_pk=int(asset["id"]),
                    notification_type="DOMAIN_EXPIRY",
                    expiry_cycle=cycle,
                    notification_stage=stage,
                    expires_at=exp_ts,
                    now=now,
                    connection=conn,
                )

    return {
        "asset_id": str(asset["asset_id"]),
        "hostname": hostname,
        "eligible": eligible,
        "eligibility_reason": eligibility_reason,
        "check_status": check_status,
        "confidence_status": confidence,
        "observation_source": obs_source,
        "calculated_domain_status": domain_status["status"],
        "days_remaining": domain_status["days_remaining"],
        "approved_domain_expiry_date": domain_status["expiry_date"],
        "observed_expiry_date": verify_res.observed_expiry_date.isoformat() if (verify_res and verify_res.observed_expiry_date) else None,
        "pending_update_code": pending_row["update_id"] if pending_row else None,
        "log_id": log_id,
        "inserted": inserted,
    }


def check_ssl_for_asset_mysql(
    pool: Any,
    *,
    workbook_id: str,
    asset_pk: int,
    run_id: str | None = None,
    trigger_source: str = SOURCE_MANUAL,
    requested_by_user_id: int | None = None,
    inspector_fn: Any | None = None,
    app_config: Mapping[str, Any] | None = None,
    threshold_days: int | None = None,
    include_phase4_columns: bool = True,
) -> dict[str, Any]:
    """Run exact-hostname SSL inspection for one authorised asset without touching domain fields."""
    wb_repo = WorkbookRepository(pool)
    asset_repo = AssetRepository(pool)
    mon_repo = MonitoringRepository(pool)
    pending_repo = PendingUpdateRepository(pool)

    wb = wb_repo.find_by_id(workbook_id)
    if not wb or not wb.get("is_active") or str(wb.get("state") or "").upper() != "ACTIVE":
        return {"skipped": True, "error_code": "NO_ACTIVE_WORKBOOK", "error_message": "No active workbook."}

    asset = asset_repo.find_by_id(asset_pk, workbook_id=workbook_id)
    if not asset:
        return {"skipped": True, "error_code": "ASSET_NOT_FOUND", "error_message": "Asset not found or expired."}

    cfg = dict(app_config or {})
    eff_threshold = threshold_days if threshold_days is not None else _get_threshold_days(pool, wb_repo)
    exact_target = str(asset.get("ssl_hostname") or asset.get("domain_or_subdomain") or "").strip()
    now = utc_now()
    today_ist = now.astimezone(IST).date()

    run_inspect = inspector_fn or inspect_certificate_tls
    result: SslInspectionResult = run_inspect(
        exact_target,
        port=int(cfg.get("SSL_READER_PORT", DEFAULT_TLS_PORT)),
        timeout=float(cfg.get("SSL_READER_CONNECT_TIMEOUT_SECONDS", 5.0)),
        allow_internal_targets=bool(cfg.get("SSL_READER_ALLOW_INTERNAL_TARGETS", False)),
        allowed_internal_hosts=frozenset(cfg.get("SSL_READER_ALLOWED_INTERNAL_HOSTS", frozenset())),
        threshold_days=eff_threshold,
        reference_date=today_ist,
    )

    ssl_status = calculate_expiry_status(
        expiry_date=_coerce_date(asset.get("ssl_expiry_date")),
        renewal_in_progress=bool(asset.get("ssl_renewal_in_progress")),
        threshold_days=eff_threshold,
        reference_date=today_ist,
    )

    idem_key = _make_obs_idem_key(
        monitoring_type=TYPE_SSL_INSPECT,
        workbook_id=workbook_id,
        asset_pk=int(asset["id"]),
        run_id=run_id,
        day_bucket=today_ist.isoformat(),
    )
    exp_ts = _cap_expiry(now + dt.timedelta(days=10), wb.get("expires_at"), asset.get("expires_at"))
    pending_row = None

    with transaction(pool) as conn:
        if result.is_trusted_inspection:
            pending_row = _queue_ssl_pending_if_changed(
                pending_repo,
                workbook=wb,
                asset=asset,
                result=result,
                requested_by_user_id=requested_by_user_id,
                connection=conn,
            )

        log_id, inserted = mon_repo.insert_observation_log(
            {
                "run_id": run_id,
                "monitoring_type": TYPE_SSL_INSPECT,
                "trigger_source": trigger_source,
                "workbook_id": workbook_id,
                "asset_id": int(asset["id"]),
                "hostname": result.hostname or exact_target or "not-recorded",
                "started_at": now,
                "completed_at": utc_now(),
                "check_timestamp": result.checked_at_utc,
                "check_status": result.check_status,
                "calculated_status": ssl_status["status"],
                "days_remaining": result.days_remaining,
                "certificate_issuer": result.certificate_issuer,
                "certificate_subject": result.certificate_subject,
                "certificate_serial_number": result.certificate_serial_number,
                "certificate_fingerprint": result.certificate_fingerprint,
                "certificate_san_names": result.san_names_text,
                "certificate_issue_date": result.certificate_issue_date,
                "certificate_expiry_date": result.certificate_expiry_date,
                "hostname_verified": result.hostname_verified,
                "hostname_coverage_status": result.hostname_coverage_status,
                "verification_result": result.verification_result,
                "observed_change_detected": pending_row is not None,
                "pending_update_id": int(pending_row["id"]) if pending_row else None,
                "requested_by_user_id": requested_by_user_id,
                "error_message": result.error_message,
                "expires_at": exp_ts,
                "idempotency_key": idem_key,
                "observation_source": "TLS_EXACT_HOST",
                "confidence_status": "CONFIRMED" if result.is_trusted_inspection else "UNAVAILABLE",
                "error_classification": None if result.is_trusted_inspection else result.check_status,
            },
            include_phase4_columns=include_phase4_columns,
            now=result.checked_at_utc,
            connection=conn,
        )

        # Update ONLY SSL tracking metadata — NEVER overwrite approved ssl_expiry_date or domain_*
        asset_repo.update_approved_fields(
            int(asset["id"]),
            workbook_id,
            {
                "last_ssl_check": result.checked_at_utc,
                "ssl_check_status": result.check_status,
                "ssl_renewal_status": ssl_status["status"],
            },
            connection=conn,
        )

        if ssl_status["status"] in {STATUS_RENEWAL_UPCOMING, STATUS_EXPIRED, STATUS_RENEWAL_PROGRESS}:
            cycle = build_expiry_cycle("SSL", _coerce_date(asset.get("ssl_expiry_date")))
            stage = calculate_reminder_stage(ssl_status["days_remaining"], today_ist)
            if cycle and stage:
                mon_repo.insert_dashboard_reminder(
                    asset_pk=int(asset["id"]),
                    notification_type="SSL_EXPIRY",
                    expiry_cycle=cycle,
                    notification_stage=stage,
                    expires_at=exp_ts,
                    now=now,
                    connection=conn,
                )

    return {
        "asset_id": str(asset["asset_id"]),
        "hostname": result.hostname or exact_target or "not-recorded",
        "check_status": result.check_status or OUTCOME_NOT_INSPECTED,
        "verification_result": result.verification_result,
        "hostname_verified": result.hostname_verified,
        "hostname_coverage_status": result.hostname_coverage_status,
        "certificate_issuer": result.certificate_issuer,
        "observed_expiry_date": result.certificate_expiry_date.isoformat() if result.certificate_expiry_date else None,
        "observed_days_remaining": result.days_remaining,
        "verified_ssl_expiry_date": ssl_status["expiry_date"],
        "verified_ssl_status": ssl_status["status"],
        "observed_change_detected": pending_row is not None,
        "pending_update_code": pending_row["update_id"] if pending_row else None,
        "error_message": result.error_message,
        "log_id": log_id,
        "inserted": inserted,
    }
