"""Independent verification, atomic Current auto-update, and post-commit confirmation service (Prompt 12.3).

Strict invariants:
- ``Current`` (``Asset``) is modified ONLY when independent Domain or SSL verification
  conclusively succeeds inside a single atomic DB transaction with rollback on error.
- Immutable original purchase dates and cross-type fields (DOMAIN vs SSL) are never touched.
- Old-cycle reminders are cancelled strictly for the matching renewal type ONLY.
- Confirmation emails are queued post-commit and dispatched independently with retries
  and deduplication — an email failure NEVER rolls back a verified renewal update.
- Existing reminders continue firing whenever verification is pending, inconclusive,
  unavailable, or failed.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from typing import Any

from flask import current_app
from sqlalchemy import desc, or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.asset import Asset
from app.models.contact import AuthorisedContact
from app.models.pending import PendingStatus, PendingUpdate
from app.models.renewal import RenewalEvent
from app.models.renewal_agent import (
    IncomingRenewalMessage,
    RenewalConfirmationDelivery,
    RenewalVerificationCase,
)
from app.models.user import ADMIN_ROLES
from app.services.authorization_service import contact_has_asset_access, user_can_access_asset
from app.services.domain_verification_service import (
    DomainVerificationAdapter,
    get_configured_domain_adapter,
)
from app.services.email_notification_core import (
    CLASS_OAUTH_REVOKED,
    CLASS_RETRY,
    CLASS_UNCERTAIN,
    DELIVERY_BLOCKED,
    DELIVERY_FAILED,
    DELIVERY_PENDING,
    DELIVERY_PROCESSING,
    DELIVERY_RETRY,
    DELIVERY_SENT,
    build_rfc2822_message,
    compute_retry_backoff_seconds,
    evaluate_recipient_eligibility,
    redact_secrets,
)
from app.services.gmail_oauth_service import (
    GmailSendError,
    is_gmail_connected_and_enabled,
    send_gmail_message,
)
from app.services.monitoring_service import cancel_old_cycle_reminders
from app.services.renewal_agent_core import (
    CONFIRM_NOT_COMPLETED_ACK,
    CONFIRM_PENDING_VERIFICATION_ACK,
    CONFIRM_VERIFIED_UPDATE,
    OUTCOME_DUPLICATE_CLAIM,
    OUTCOME_VERIFIED_AUTO_UPDATED,
    VS_AWAITING_VERIFICATION,
    VS_CLAIM_CORRECTED,
    VS_CLAIM_REJECTED,
    VS_RENEWAL_NOT_COMPLETED,
    VS_VERIFICATION_INCONCLUSIVE,
    VS_VERIFICATION_PENDING,
    VS_VERIFICATION_UNAVAILABLE,
    VS_VERIFIED_AUTO_UPDATED,
    check_auto_update_preconditions,
    evaluate_domain_verification_decision,
    evaluate_ssl_verification_decision,
    render_agent_reply_text,
    render_confirmation_email,
)
from app.services.retention_service import is_record_accessible, record_audit_event
from app.services.ssl_inspector import inspect_certificate_tls
from app.services.status_service import get_today_ist, refresh_asset_status_fields
from app.services.workbook_service import get_active_workbook
from app.utils.time_utils import ensure_utc, utc_now

logger = logging.getLogger(__name__)

_ACTIVE_VERIFY_STATUSES = (
    VS_AWAITING_VERIFICATION,
    VS_VERIFICATION_PENDING,
    VS_VERIFICATION_INCONCLUSIVE,
    VS_VERIFICATION_UNAVAILABLE,
    VS_CLAIM_CORRECTED,
)


def _eligible_contacts_for_asset(asset: Asset, responding_contact_id: int | None) -> list[AuthorisedContact]:
    """Return active, verified, email-opted-in contacts with permission for this asset."""
    contacts = AuthorisedContact.query.filter(
        AuthorisedContact.is_active.is_(True),
        AuthorisedContact.retention_status == "ACTIVE",
        AuthorisedContact.email_verified.is_(True),
        AuthorisedContact.email_notifications_enabled.is_(True),
    ).all()
    eligible: list[AuthorisedContact] = []
    now = utc_now()
    for c in contacts:
        cexp = ensure_utc(getattr(c, "expires_at", None))
        is_exp = bool(cexp is None or cexp <= now)
        has_access = bool(contact_has_asset_access(c, asset.asset_id))
        ok, _reason = evaluate_recipient_eligibility(
            email_address=c.email_address,
            email_verified=bool(c.email_verified),
            email_verified_at=c.email_verified_at,
            is_active=bool(c.is_active),
            retention_status=c.retention_status,
            is_expired=is_exp,
            email_notifications_enabled=bool(c.email_notifications_enabled),
            has_asset_access=has_access,
        )
        if ok:
            eligible.append(c)
    # Keep responding contact first when eligible
    if responding_contact_id is not None:
        eligible.sort(key=lambda c: 0 if c.id == responding_contact_id else 1)
    return eligible


def queue_confirmation_deliveries_for_case(
    case_id: int,
    *,
    notification_kind: str = CONFIRM_VERIFIED_UPDATE,
) -> int:
    """Create deduplicated post-commit confirmation email rows for eligible contacts."""
    case = RenewalVerificationCase.query.get(case_id)
    if case is None:
        return 0
    asset = Asset.query.get(case.asset_id)
    if asset is None or not is_record_accessible(asset):
        return 0
    contacts = _eligible_contacts_for_asset(asset, case.contact_id)
    now = utc_now()
    queued = 0
    for c in contacts:
        exists = RenewalConfirmationDelivery.query.filter_by(
            case_id=case.id,
            contact_id=c.id,
            notification_kind=notification_kind,
        ).first()
        if exists is not None:
            continue
        cexp = ensure_utc(getattr(c, "expires_at", None))
        row_exp = min([d for d in (ensure_utc(case.expires_at), cexp) if d is not None] or [now + timedelta(days=10)])
        row = RenewalConfirmationDelivery(
            case_id=case.id,
            workbook_id=case.workbook_id,
            asset_id=case.asset_id,
            contact_id=c.id,
            recipient_email=c.email_address.strip().lower(),
            notification_kind=notification_kind,
            delivery_status=DELIVERY_PENDING,
            attempt_count=0,
            max_attempts=int(current_app.config.get("EMAIL_DELIVERY_MAX_ATTEMPTS", 4)),
            next_retry_at=now,
            created_at=now,
            expires_at=row_exp,
            retention_status="ACTIVE",
            scheduled_deletion_status="SCHEDULED",
        )
        db.session.add(row)
        try:
            db.session.flush()
            queued += 1
        except IntegrityError:
            db.session.rollback()
    if queued:
        case.confirmation_status = "QUEUED"
    elif case.confirmation_status == "NOT_QUEUED":
        case.confirmation_status = "NO_ELIGIBLE_RECIPIENTS"
    db.session.commit()
    return queued


def _verify_single_case_internal(
    case: RenewalVerificationCase,
    *,
    domain_adapter: DomainVerificationAdapter | None = None,
    ssl_inspector=None,
) -> dict[str, Any]:
    """Run independent verification for one case and atomically update Current ONLY if conclusive."""
    now = utc_now()
    today_ist = get_today_ist()
    active_wb = get_active_workbook()
    asset = Asset.query.get(case.asset_id)

    if active_wb is None or active_wb.id != case.workbook_id or asset is None or not is_record_accessible(asset):
        case.verification_status = VS_CLAIM_REJECTED
        case.outcome_code = "STALE_WORKBOOK_OR_ASSET"
        case.outcome_reason = "Active workbook or target asset changed or expired before verification completed."
        case.next_verification_at = None
        case.last_verified_at = now
        db.session.commit()
        return {"case_code": case.case_code, "status": case.verification_status, "auto_updated": False}

    case.attempt_count = int(case.attempt_count or 0) + 1
    case.last_verified_at = now
    retry_delay = timedelta(seconds=int(current_app.config.get("VERIFICATION_RETRY_SECONDS", 1800)))

    if case.renewal_type == "DOMAIN":
        adapter = domain_adapter or get_configured_domain_adapter(dict(current_app.config))
        dres = adapter.verify_domain_expiry(asset.domain_or_subdomain or "")
        case.verification_source = dres.source_name
        case.observed_expiry_date = dres.observed_expiry_date
        case.observed_evidence_json = dict(dres.evidence or {})
        decision = evaluate_domain_verification_decision(
            asset_hostname=asset.domain_or_subdomain or "",
            original_expiry_date=case.original_expiry_date,
            claimed_new_expiry_date=case.claimed_new_expiry_date,
            adapter_status=dres.status,
            verified_root_domain=dres.verified_root_domain,
            observed_expiry_date=dres.observed_expiry_date,
            today_date=today_ist,
        )
        observed_expiry = dres.observed_expiry_date
        source_label = f"DOMAIN_ADAPTER:{dres.source_name}"
    else:
        # Strictly inspect the exact hostname stored on Current Asset — NEVER from email body
        inspector = ssl_inspector or inspect_certificate_tls
        sres = inspector(
            asset.domain_or_subdomain or "",
            port=int(current_app.config.get("SSL_READER_PORT", 443)),
            timeout=float(current_app.config.get("SSL_READER_CONNECT_TIMEOUT_SECONDS", 5.0)),
            allow_internal_targets=bool(current_app.config.get("SSL_READER_ALLOW_INTERNAL_TARGETS", False)),
            allowed_internal_hosts=current_app.config.get("SSL_READER_ALLOWED_INTERNAL_HOSTS", frozenset()),
        )
        check_status = str(getattr(sres, "check_status", "NOT_INSPECTED"))
        issue_date = getattr(sres, "certificate_issue_date", None)
        expiry_date = getattr(sres, "certificate_expiry_date", None)
        case.verification_source = "RESTRICTED_SSL_READER"
        case.observed_expiry_date = expiry_date
        case.observed_evidence_json = {
            "source": "RESTRICTED_SSL_READER",
            "check_status": check_status,
            "verification_result": getattr(sres, "verification_result", None),
            "issuer": getattr(sres, "certificate_issuer", None),
            "serial_number": getattr(sres, "certificate_serial_number", None),
            "fingerprint": getattr(sres, "certificate_fingerprint", None),
            "observed_expiry_date": expiry_date.isoformat() if expiry_date else None,
        }
        not_before_utc = (
            datetime(issue_date.year, issue_date.month, issue_date.day, tzinfo=now.tzinfo)
            if issue_date is not None
            else None
        )
        not_after_utc = (
            datetime(expiry_date.year, expiry_date.month, expiry_date.day, 23, 59, 59, tzinfo=now.tzinfo)
            if expiry_date is not None
            else None
        )
        decision = evaluate_ssl_verification_decision(
            asset_hostname=asset.domain_or_subdomain or "",
            original_expiry_date=case.original_expiry_date,
            claimed_new_expiry_date=case.claimed_new_expiry_date,
            is_trusted_inspection=bool(getattr(sres, "is_trusted_inspection", False)),
            inspection_outcome=check_status,
            observed_hostname=getattr(sres, "hostname", asset.domain_or_subdomain),
            hostname_covered=bool(getattr(sres, "hostname_verified", getattr(sres, "is_trusted_inspection", False))),
            not_before_utc=not_before_utc,
            not_after_utc=not_after_utc,
            observed_expiry_date=expiry_date,
            now_utc=now,
        )
        observed_expiry = expiry_date
        source_label = "RESTRICTED_SSL_READER"

    case.verification_status = decision["verification_status"]
    case.outcome_code = decision["outcome_code"]
    case.outcome_reason = decision["reason"]

    if not decision["conclusive_success"]:
        if (
            decision["verification_status"] in {VS_VERIFICATION_PENDING, VS_VERIFICATION_INCONCLUSIVE}
            and case.attempt_count < int(case.max_attempts or 5)
        ):
            case.next_verification_at = now + retry_delay
        else:
            case.next_verification_at = None
        db.session.commit()
        if case.attempt_count == 1:
            try:
                queue_confirmation_deliveries_for_case(case.id, notification_kind=CONFIRM_PENDING_VERIFICATION_ACK)
            except Exception:
                logger.exception("Failed to queue pending verification ack for %s", case.case_code)
        return {
            "case_code": case.case_code,
            "status": case.verification_status,
            "outcome_code": case.outcome_code,
            "auto_updated": False,
            "agent_reply": render_agent_reply_text(
                outcome_code=case.outcome_code or "",
                hostname=asset.domain_or_subdomain,
                renewal_type=case.renewal_type,
                reason=case.outcome_reason,
            ),
        }

    # Conclusive independent verification -> atomic single-transaction update of Current
    current_expiry = asset.ssl_expiry_date if case.renewal_type == "SSL" else asset.domain_expiry_date
    eff_date = case.claimed_renewal_date or today_ist
    dup_event = RenewalEvent.query.filter_by(
        workbook_id=case.workbook_id,
        asset_code=asset.asset_id,
        renewal_type=case.renewal_type,
        effective_renewal_date=eff_date,
        new_expiry_date=observed_expiry,
    ).first()

    ok_gate, gate_err = check_auto_update_preconditions(
        active_workbook_id=active_wb.id,
        case_workbook_id=case.workbook_id,
        asset_exists=True,
        asset_current_expiry=current_expiry,
        case_original_expiry=case.original_expiry_date,
        verification_conclusive=True,
        renewal_type=case.renewal_type,
        observed_new_expiry=observed_expiry,
        duplicate_event_exists=dup_event is not None,
        today_date=today_ist,
    )
    if not ok_gate:
        case.verification_status = (
            VS_CLAIM_REJECTED if gate_err != "DUPLICATE_RENEWAL_EVENT" else "DUPLICATE_CLAIM"
        )
        case.outcome_code = OUTCOME_DUPLICATE_CLAIM if gate_err == "DUPLICATE_RENEWAL_EVENT" else gate_err
        case.outcome_reason = f"Automatic update aborted safely ({gate_err})."
        case.next_verification_at = None
        db.session.commit()
        return {"case_code": case.case_code, "status": case.verification_status, "auto_updated": False}

    try:
        prev_expiry = current_expiry
        # Strictly update ONLY the verified expiry field (never purchase dates or cross-type fields)
        if case.renewal_type == "SSL":
            asset.ssl_expiry_date = observed_expiry
            fp = (case.observed_evidence_json or {}).get("fingerprint")
            if fp:
                asset.ssl_fingerprint = str(fp)[:128]
        else:
            asset.domain_expiry_date = observed_expiry
        refresh_asset_status_fields(asset)

        event_code = f"REN-{uuid.uuid4().hex[:10].upper()}"
        sender_email = case.contact.email_address if case.contact else None
        event = RenewalEvent(
            event_id=event_code,
            workbook_id=case.workbook_id,
            asset_id=asset.id,
            asset_code=asset.asset_id,
            organisation=asset.organisation,
            hostname_or_root_domain=asset.domain_or_subdomain,
            asset_type=asset.asset_type,
            renewal_type=case.renewal_type,
            previous_expiry_date=prev_expiry,
            new_expiry_date=observed_expiry,
            effective_renewal_date=eff_date,
            source_channel="INCOMING_EMAIL_AUTO_VERIFIED",
            authorised_sender=sender_email,
            verification_method=source_label,
            confirmation_status="CONFIRMED",
            pending_update_id=case.pending_update_id,
            approval_timestamp=now,
            notes=f"Auto-verified via {source_label} from case {case.case_code}.",
            expires_at=case.expires_at,
            retention_status="ACTIVE",
            scheduled_deletion_status="SCHEDULED",
        )
        db.session.add(event)
        db.session.flush()

        if case.pending_update_id:
            pending = PendingUpdate.query.get(case.pending_update_id)
            if pending is not None:
                pending.processing_status = PendingStatus.APPROVED.value
                pending.confirmation_timestamp = now
                pending.parsed_expiry_date = observed_expiry
                pending.extra_fields_json = {
                    **(pending.extra_fields_json or {}),
                    "verification_state": "VERIFIED",
                    "verification_source": source_label,
                }

        case.renewal_event_id = event.id
        case.verification_status = VS_VERIFIED_AUTO_UPDATED
        case.outcome_code = OUTCOME_VERIFIED_AUTO_UPDATED
        case.auto_updated_at = now
        case.next_verification_at = None

        cancel_old_cycle_reminders(asset.id, case.renewal_type, observed_expiry)

        record_audit_event(
            actor_email=sender_email or "renewal_agent",
            actor_id=None,
            action="RENEWAL_AUTO_VERIFIED_AND_UPDATED",
            entity_type="renewal_verification_case",
            entity_id=case.case_code,
            status="SUCCESS",
            summary=(
                f"Auto-updated {case.renewal_type} expiry for {asset.domain_or_subdomain} "
                f"from {prev_expiry} to {observed_expiry} ({source_label})."
            ),
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Atomic auto-update rolled back for case %s", case.case_code)
        raise

    # Post-commit ONLY: queue confirmation emails (failure never rolls back verified DB update!)
    try:
        queue_confirmation_deliveries_for_case(case.id, notification_kind=CONFIRM_VERIFIED_UPDATE)
    except Exception:
        logger.exception("Post-commit confirmation queueing failed for case %s", case.case_code)

    return {
        "case_code": case.case_code,
        "status": VS_VERIFIED_AUTO_UPDATED,
        "outcome_code": OUTCOME_VERIFIED_AUTO_UPDATED,
        "auto_updated": True,
        "observed_expiry_date": observed_expiry.isoformat(),
        "agent_reply": render_agent_reply_text(
            outcome_code=OUTCOME_VERIFIED_AUTO_UPDATED,
            hostname=asset.domain_or_subdomain,
            renewal_type=case.renewal_type,
            verified_new_expiry=observed_expiry,
        ),
    }


def verify_case_by_id(
    case_id: int,
    *,
    domain_adapter: DomainVerificationAdapter | None = None,
    ssl_inspector=None,
) -> dict[str, Any]:
    case = RenewalVerificationCase.query.get(case_id)
    if case is None:
        raise ValueError("Verification case not found.")
    return _verify_single_case_internal(case, domain_adapter=domain_adapter, ssl_inspector=ssl_inspector)


def process_verification_jobs_cycle(*, worker_id: str = "worker") -> dict[str, Any]:
    """Process due pending verification cases independently of outgoing reminders."""
    now = utc_now()
    batch = int(current_app.config.get("VERIFICATION_JOB_BATCH_SIZE", 20))
    summary = {"checked": 0, "auto_updated": 0, "pending": 0, "unavailable": 0, "errors": 0}
    cases = (
        RenewalVerificationCase.query.filter(
            RenewalVerificationCase.retention_status == "ACTIVE",
            RenewalVerificationCase.verification_status.in_(_ACTIVE_VERIFY_STATUSES),
            or_(
                RenewalVerificationCase.next_verification_at.is_(None),
                RenewalVerificationCase.next_verification_at <= now,
            ),
        )
        .order_by(RenewalVerificationCase.created_at.asc())
        .limit(batch)
        .all()
    )
    for case in cases:
        # Skip cases that exhausted attempts
        if int(case.attempt_count or 0) >= int(case.max_attempts or 5):
            continue
        case.worker_id = worker_id[:120]
        case.claimed_at = now
        try:
            res = _verify_single_case_internal(case)
            summary["checked"] += 1
            if res.get("auto_updated"):
                summary["auto_updated"] += 1
            elif res.get("status") == VS_VERIFICATION_UNAVAILABLE:
                summary["unavailable"] += 1
            else:
                summary["pending"] += 1
        except Exception:
            db.session.rollback()
            summary["errors"] += 1
            logger.exception("Verification job failed for case %s", case.case_code)
    return summary


def process_confirmation_delivery_cycle(*, worker_id: str = "worker") -> dict[str, Any]:
    """Dispatch queued post-commit confirmation emails independently with atomic claims."""
    summary = {"claimed": 0, "sent": 0, "retried": 0, "failed": 0, "blocked": 0}
    if not is_gmail_connected_and_enabled():
        return summary

    now = utc_now()
    batch = int(current_app.config.get("EMAIL_DELIVERY_BATCH_SIZE", 20))
    base_backoff = int(current_app.config.get("EMAIL_DELIVERY_BASE_BACKOFF_SECONDS", 60))
    max_backoff = int(current_app.config.get("EMAIL_DELIVERY_MAX_BACKOFF_SECONDS", 3600))
    app_url = str(current_app.config.get("GMAIL_APP_BASE_URL", "") or "").strip()

    rows = (
        RenewalConfirmationDelivery.query.filter(
            RenewalConfirmationDelivery.retention_status == "ACTIVE",
            RenewalConfirmationDelivery.delivery_status.in_([DELIVERY_PENDING, DELIVERY_RETRY]),
            or_(
                RenewalConfirmationDelivery.next_retry_at.is_(None),
                RenewalConfirmationDelivery.next_retry_at <= now,
            ),
        )
        .order_by(RenewalConfirmationDelivery.created_at.asc())
        .limit(batch)
        .all()
    )

    for row in rows:
        claim_tok = uuid.uuid4().hex
        claimed = RenewalConfirmationDelivery.query.filter(
            RenewalConfirmationDelivery.id == row.id,
            RenewalConfirmationDelivery.delivery_status.in_([DELIVERY_PENDING, DELIVERY_RETRY]),
        ).update(
            {
                RenewalConfirmationDelivery.delivery_status: DELIVERY_PROCESSING,
                RenewalConfirmationDelivery.worker_id: worker_id[:120],
                RenewalConfirmationDelivery.claim_token: claim_tok,
                RenewalConfirmationDelivery.claimed_at: now,
                RenewalConfirmationDelivery.attempted_at: now,
                RenewalConfirmationDelivery.attempt_count: int(row.attempt_count or 0) + 1,
            },
            synchronize_session=False,
        )
        db.session.commit()
        if not claimed:
            continue
        summary["claimed"] += 1

        row = RenewalConfirmationDelivery.query.get(row.id)
        case = RenewalVerificationCase.query.get(row.case_id) if row else None
        asset = Asset.query.get(row.asset_id) if row else None
        contact = AuthorisedContact.query.get(row.contact_id) if row else None
        if not row or not case or not asset or not contact:
            if row:
                row.delivery_status = DELIVERY_BLOCKED
                row.error_code = "MISSING_PARENT_RECORD"
                db.session.commit()
                summary["blocked"] += 1
            continue

        cexp = ensure_utc(getattr(contact, "expires_at", None))
        ok_rec, rec_err = evaluate_recipient_eligibility(
            email_address=contact.email_address,
            email_verified=bool(contact.email_verified),
            email_verified_at=contact.email_verified_at,
            is_active=bool(contact.is_active),
            retention_status=contact.retention_status,
            is_expired=bool(cexp is None or cexp <= now),
            email_notifications_enabled=bool(contact.email_notifications_enabled),
            has_asset_access=bool(contact_has_asset_access(contact, asset.asset_id)),
            recipient_snapshot=row.recipient_email,
        )
        if not ok_rec:
            row.delivery_status = DELIVERY_BLOCKED
            row.error_code = rec_err
            db.session.commit()
            summary["blocked"] += 1
            continue

        rendered = render_confirmation_email(
            notification_kind=row.notification_kind,
            organisation=asset.organisation,
            hostname=asset.domain_or_subdomain,
            renewal_type=case.renewal_type,
            previous_expiry_date=case.original_expiry_date,
            verified_new_expiry_date=case.observed_expiry_date or case.claimed_new_expiry_date,
            verification_date=case.last_verified_at,
            verification_source=case.verification_source,
            explanation=case.outcome_reason,
            app_base_url=app_url,
        )
        try:
            raw_b64 = build_rfc2822_message(
                recipient_email=row.recipient_email,
                subject=rendered["subject"],
                text_body=rendered["text_body"],
                html_body=rendered["html_body"],
            )
            provider_id = send_gmail_message(raw_b64)
            row.delivery_status = DELIVERY_SENT
            row.provider_message_id = provider_id
            row.completed_at = utc_now()
            row.error_code = None
            row.error_summary = None
            case.confirmation_status = "SENT"
            db.session.commit()
            summary["sent"] += 1
        except GmailSendError as exc:
            row.error_code = exc.error_code[:64]
            row.error_summary = redact_secrets(str(exc), 400)
            if exc.classification == CLASS_UNCERTAIN:
                row.delivery_status = DELIVERY_FAILED
                row.uncertain_outcome = True
                summary["failed"] += 1
            elif exc.classification in {CLASS_RETRY} and int(row.attempt_count or 0) < int(row.max_attempts or 4):
                row.delivery_status = DELIVERY_RETRY
                delay = compute_retry_backoff_seconds(int(row.attempt_count or 1), base_backoff, max_backoff)
                row.next_retry_at = utc_now() + timedelta(seconds=delay)
                summary["retried"] += 1
            else:
                row.delivery_status = DELIVERY_FAILED
                if exc.classification == CLASS_OAUTH_REVOKED:
                    case.confirmation_status = "OAUTH_REVOKED"
                summary["failed"] += 1
            db.session.commit()
    return summary


# ---------------------------------------------------------------------------
# Read helpers for Dashboard UI (RBAC & asset-scope safe)
# ---------------------------------------------------------------------------

def list_verification_cases_for_user(
    user,
    *,
    status_filter: str = "",
    renewal_type: str = "",
    limit: int = 100,
) -> dict[str, Any]:
    active_wb = get_active_workbook()
    if active_wb is None:
        return {"items": [], "counts": {}, "total": 0}
    q = RenewalVerificationCase.query.filter(
        RenewalVerificationCase.workbook_id == active_wb.id,
        RenewalVerificationCase.retention_status == "ACTIVE",
    )
    if renewal_type in {"DOMAIN", "SSL"}:
        q = q.filter(RenewalVerificationCase.renewal_type == renewal_type)
    sf = (status_filter or "").strip().upper()
    if sf == "REJECTED_OR_CORRECTED":
        q = q.filter(
            RenewalVerificationCase.verification_status.in_(
                [VS_CLAIM_REJECTED, "CLAIM_REJECTED", VS_CLAIM_CORRECTED, "DUPLICATE_CLAIM"]
            )
        )
    elif sf:
        q = q.filter(RenewalVerificationCase.verification_status == sf)

    rows = q.order_by(desc(RenewalVerificationCase.updated_at)).limit(max(1, min(limit, 250))).all()
    is_admin = getattr(user, "role", None) in ADMIN_ROLES
    if not is_admin:
        rows = [r for r in rows if r.asset is not None and user_can_access_asset(user, r.asset.asset_id)]
    items = [r.to_safe_dict(include_sensitive=is_admin) for r in rows]

    all_rows = RenewalVerificationCase.query.filter(
        RenewalVerificationCase.workbook_id == active_wb.id,
        RenewalVerificationCase.retention_status == "ACTIVE",
    ).all()
    if not is_admin:
        all_rows = [r for r in all_rows if r.asset is not None and user_can_access_asset(user, r.asset.asset_id)]
    counts: dict[str, int] = {}
    for r in all_rows:
        counts[r.verification_status] = counts.get(r.verification_status, 0) + 1
    return {"items": items, "counts": counts, "total": len(items)}


def get_verification_case_detail_for_user(user, case_id: int) -> dict[str, Any] | None:
    case = RenewalVerificationCase.query.get(case_id)
    if case is None or not is_record_accessible(case):
        return None
    is_admin = getattr(user, "role", None) in ADMIN_ROLES
    if not is_admin and (case.asset is None or not user_can_access_asset(user, case.asset.asset_id)):
        return None
    data = case.to_safe_dict(include_sensitive=is_admin)
    deliveries = (
        RenewalConfirmationDelivery.query.filter_by(case_id=case.id)
        .order_by(RenewalConfirmationDelivery.created_at.desc())
        .all()
    )
    data["confirmation_deliveries"] = [d.to_safe_dict() for d in deliveries] if is_admin else [
        {"notification_kind": d.notification_kind, "delivery_status": d.delivery_status} for d in deliveries
    ]
    if is_admin and case.latest_message_id:
        msg = IncomingRenewalMessage.query.get(case.latest_message_id)
        data["latest_message"] = msg.to_safe_dict(include_body=True) if msg else None
    return data


def list_incoming_messages_for_admin(*, limit: int = 100) -> dict[str, Any]:
    rows = (
        IncomingRenewalMessage.query.filter(IncomingRenewalMessage.retention_status == "ACTIVE")
        .order_by(desc(IncomingRenewalMessage.received_at))
        .limit(max(1, min(limit, 200)))
        .all()
    )
    return {"items": [r.to_safe_dict(include_body=True) for r in rows], "total": len(rows)}
