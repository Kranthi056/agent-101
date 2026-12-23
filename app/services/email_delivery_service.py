"""Authorised email delivery queueing, atomic claiming, retry, and Gmail dispatch service (Prompt 11).

Strict invariants:
- Reuses existing ``NotificationLog`` reminders and ``AuthorisedContact`` +
  ``authorization_service`` checks. Never creates a second reminder calculation engine.
- Never sends to unverified, pending-replacement, disabled, expired, opted-out,
  out-of-scope, or arbitrary API-supplied email addresses.
- Enforces atomic conditional claiming (``PENDING``/``RETRY`` -> ``PROCESSING``)
  with a unique ``claim_token`` so concurrent workers cannot double-claim a record.
- Marks ``SENT`` ONLY when Gmail API returns an actual provider message ID.
- Handles crashes after send started conservatively (``uncertain_outcome=True``,
  never blindly auto-resends; documents Gmail's lack of exactly-once delivery).
- Isolates ``DOMAIN_EXPIRY`` and ``SSL_EXPIRY`` expiry cycles on cancellation.
- Enforces strict 10-day Option B retention and blocks expired/deleted workbooks.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Callable

from flask import current_app
from sqlalchemy import desc, or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.asset import Asset
from app.models.contact import AuthorisedContact
from app.models.email_notification import EmailDeliveryRecord
from app.models.monitoring import SchedulerLease
from app.models.notification import NotificationLog
from app.models.workbook import Workbook, WorkbookState
from app.services.authorization_service import contact_has_asset_access
from app.services.email_notification_core import (
    CLASS_BLOCKED,
    CLASS_FAILED,
    CLASS_OAUTH_REVOKED,
    CLASS_RETRY,
    CLASS_UNCERTAIN,
    DEFAULT_EMAIL_LEASE_KEY,
    DELIVERY_BLOCKED,
    DELIVERY_CANCELLED,
    DELIVERY_FAILED,
    DELIVERY_PENDING,
    DELIVERY_PROCESSING,
    DELIVERY_RETRY,
    DELIVERY_SENT,
    build_rfc2822_message,
    compute_retry_backoff_seconds,
    does_cycle_match_asset_expiry,
    evaluate_recipient_eligibility,
    is_reminder_stage_eligible_for_email,
    redact_secrets,
    render_renewal_email,
)
from app.services.gmail_oauth_service import (
    GmailSendError,
    get_gmail_status_snapshot,
    is_gmail_connected_and_enabled,
    mark_gmail_revoked,
    send_gmail_message,
)
from app.services.monitoring_core import (
    LAST_RUN_NONE,
    WORKER_NOT_CONFIGURED,
    derive_scheduler_status,
)
from app.services.retention_service import (
    is_record_accessible,
    prevent_expired_record_access,
    record_audit_event,
    stamp_retention_fields,
)
from app.services.workbook_service import get_active_workbook
from app.utils.time_utils import ensure_utc, get_today_ist, is_expired, utc_now

logger = logging.getLogger(__name__)


class EmailDeliveryError(Exception):
    """Structured error for email delivery API endpoints."""

    def __init__(self, message: str, status_code: int = 400, code: str = "EMAIL_DELIVERY_ERROR"):
        super().__init__(redact_secrets(message))
        self.status_code = status_code
        self.code = code


def get_email_worker_config() -> dict[str, Any]:
    return {
        "batch_size": max(1, min(int(current_app.config.get("EMAIL_DELIVERY_BATCH_SIZE", 20)), 100)),
        "max_attempts": max(1, min(int(current_app.config.get("EMAIL_DELIVERY_MAX_ATTEMPTS", 4)), 10)),
        "base_backoff_seconds": max(
            10, min(int(current_app.config.get("EMAIL_DELIVERY_BASE_BACKOFF_SECONDS", 60)), 600)
        ),
        "max_backoff_seconds": max(
            60, min(int(current_app.config.get("EMAIL_DELIVERY_MAX_BACKOFF_SECONDS", 3600)), 86400)
        ),
        "poll_seconds": max(5, min(int(current_app.config.get("EMAIL_DELIVERY_POLL_SECONDS", 30)), 300)),
        "stale_claim_seconds": max(
            60, min(int(current_app.config.get("EMAIL_DELIVERY_STALE_CLAIM_SECONDS", 300)), 1800)
        ),
        "lease_seconds": max(30, min(int(current_app.config.get("EMAIL_DELIVERY_LEASE_SECONDS", 120)), 600)),
        "heartbeat_seconds": max(10, min(int(current_app.config.get("EMAIL_DELIVERY_HEARTBEAT_SECONDS", 30)), 120)),
        "display_timezone": str(current_app.config.get("DISPLAY_TIMEZONE", "Asia/Kolkata") or "Asia/Kolkata"),
        "app_base_url": str(current_app.config.get("GMAIL_APP_BASE_URL", "") or "").strip(),
    }


def _cap_expiry(*candidates: datetime | None) -> datetime:
    valid = [ensure_utc(c) for c in candidates if c is not None]
    if not valid:
        return utc_now() + timedelta(days=10)
    return min(valid)


def _is_workbook_live(workbook_id: str, now: datetime) -> bool:
    return (
        db.session.query(Workbook.id)
        .filter(
            Workbook.id == workbook_id,
            Workbook.is_active.is_(True),
            Workbook.state == WorkbookState.ACTIVE.value,
            Workbook.retention_status == "ACTIVE",
            Workbook.scheduled_deletion_status != "DELETED",
            Workbook.expires_at > now,
        )
        .first()
        is not None
    )


def resolve_eligible_email_contacts(asset: Asset, now: datetime | None = None) -> list[AuthorisedContact]:
    """Return active, non-expired, authoritatively email-verified, opted-in, in-scope contacts."""
    ref = ensure_utc(now) or utc_now()
    contacts = AuthorisedContact.query.filter(
        AuthorisedContact.is_active.is_(True),
        AuthorisedContact.email_verified.is_(True),
        AuthorisedContact.email_verified_at.is_not(None),
        AuthorisedContact.email_address.is_not(None),
        AuthorisedContact.email_notifications_enabled.is_(True),
        AuthorisedContact.retention_status == "ACTIVE",
        AuthorisedContact.scheduled_deletion_status != "DELETED",
        AuthorisedContact.expires_at > ref,
    ).all()

    eligible: list[AuthorisedContact] = []
    for contact in contacts:
        has_scope = contact_has_asset_access(contact, asset.asset_id)
        ok, _reason = evaluate_recipient_eligibility(
            email_address=contact.email_address,
            email_verified=bool(contact.email_verified),
            email_verified_at=contact.email_verified_at,
            is_active=bool(contact.is_active),
            retention_status=contact.retention_status,
            is_expired=is_expired(contact.expires_at, reference=ref),
            email_notifications_enabled=bool(contact.email_notifications_enabled),
            has_asset_access=has_scope,
        )
        if ok:
            eligible.append(contact)
    return eligible


def enqueue_email_deliveries_for_active_reminders(
    workbook: Workbook | None = None,
    *,
    reference_date_ist: date | None = None,
) -> int:
    """Create deduplicated PENDING EmailDeliveryRecord rows from active dashboard reminders.

    Does NOT alter existing ``NotificationLog`` dashboard records.
    """
    wb = workbook or get_active_workbook()
    if wb is None:
        return 0
    now = utc_now()
    if not _is_workbook_live(wb.id, now):
        return 0

    ref_date = reference_date_ist or get_today_ist()
    cfg = get_email_worker_config()
    reminders = (
        prevent_expired_record_access(
            NotificationLog.query.join(Asset, NotificationLog.asset_id == Asset.id).filter(
                Asset.workbook_id == wb.id,
                Asset.retention_status == "ACTIVE",
                Asset.scheduled_deletion_status != "DELETED",
                Asset.expires_at > now,
                NotificationLog.channel == "DASHBOARD",
                NotificationLog.delivery_status == "PENDING",
                NotificationLog.notification_type.in_(("DOMAIN_EXPIRY", "SSL_EXPIRY")),
            ),
            NotificationLog,
            reference=now,
        )
        .order_by(NotificationLog.created_at.asc())
        .all()
    )

    created = 0
    for notif in reminders:
        asset = notif.asset
        if asset is None:
            continue
        stage_ok, _stage_reason = is_reminder_stage_eligible_for_email(
            notif.notification_stage, ref_date
        )
        if not stage_ok:
            continue
        if not does_cycle_match_asset_expiry(
            notif.notification_type,
            notif.expiry_cycle,
            asset.domain_expiry_date,
            asset.ssl_expiry_date,
        ):
            continue
        eligible_contacts = resolve_eligible_email_contacts(asset, now=now)
        for contact in eligible_contacts:
            recipient = (contact.email_address or "").strip().lower()
            exists = (
                db.session.query(EmailDeliveryRecord.id)
                .filter(
                    or_(
                        (
                            (EmailDeliveryRecord.source_notification_id == notif.id)
                            & (EmailDeliveryRecord.contact_id == contact.id)
                            & (EmailDeliveryRecord.expiry_cycle == notif.expiry_cycle)
                            & (EmailDeliveryRecord.notification_stage == notif.notification_stage)
                        ),
                        (
                            (EmailDeliveryRecord.asset_id == asset.id)
                            & (EmailDeliveryRecord.recipient_email == recipient)
                            & (EmailDeliveryRecord.expiry_cycle == notif.expiry_cycle)
                            & (EmailDeliveryRecord.notification_stage == notif.notification_stage)
                        ),
                    )
                )
                .first()
            )
            if exists is not None:
                continue

            meta = stamp_retention_fields(now)
            meta["expires_at"] = _cap_expiry(
                meta["expires_at"],
                wb.expires_at,
                asset.expires_at,
                notif.expires_at,
                contact.expires_at,
            )
            record = EmailDeliveryRecord(
                source_notification_id=notif.id,
                workbook_id=wb.id,
                asset_id=asset.id,
                contact_id=contact.id,
                recipient_email=recipient,
                notification_type=notif.notification_type,
                expiry_cycle=notif.expiry_cycle,
                notification_stage=notif.notification_stage,
                delivery_status=DELIVERY_PENDING,
                attempt_count=0,
                max_attempts=cfg["max_attempts"],
                **meta,
            )
            try:
                with db.session.begin_nested():
                    db.session.add(record)
                    db.session.flush()
                created += 1
            except IntegrityError:
                continue
    if created:
        db.session.commit()
    return created


def cancel_old_cycle_email_deliveries(
    asset_id: int,
    renewal_type: str,
    new_expiry_date: date | None,
) -> int:
    """Cancel ONLY PENDING/RETRY email deliveries for the superseded expiry cycle.

    Strictly isolates ``DOMAIN_EXPIRY`` vs ``SSL_EXPIRY`` cycles.
    """
    if not asset_id or new_expiry_date is None:
        return 0
    kind = (renewal_type or "").strip().upper()
    if kind not in {"DOMAIN", "SSL"}:
        return 0

    notif_type = f"{kind}_EXPIRY"
    new_cycle = f"{kind}:{new_expiry_date.isoformat()}"
    outdated = EmailDeliveryRecord.query.filter(
        EmailDeliveryRecord.asset_id == asset_id,
        EmailDeliveryRecord.notification_type == notif_type,
        EmailDeliveryRecord.expiry_cycle != new_cycle,
        EmailDeliveryRecord.delivery_status.in_((DELIVERY_PENDING, DELIVERY_RETRY)),
    ).all()
    cancelled = 0
    now = utc_now()
    for row in outdated:
        row.delivery_status = DELIVERY_CANCELLED
        row.next_retry_at = None
        row.completed_at = now
        row.error_code = "SUPERSEDED_BY_VERIFIED_RENEWAL"
        row.error_summary = f"Cancelled after verified {kind} expiry updated to {new_expiry_date.isoformat()}."
        cancelled += 1
    return cancelled


def recover_stale_processing_deliveries(now_utc: datetime | None = None) -> int:
    """Conservatively flag stale PROCESSING deliveries as uncertain FAILED — never blindly resend.

    Note: Gmail API send does not provide a general exactly-once delivery guarantee.
    If a worker crashes after Gmail accepts a message but before the DB records SENT,
    marking the row ``uncertain_outcome=True`` prevents duplicate emails until an
    administrator explicitly reviews and retries if appropriate.
    """
    cfg = get_email_worker_config()
    now = ensure_utc(now_utc) or utc_now()
    cutoff = now - timedelta(seconds=cfg["stale_claim_seconds"])

    stale = EmailDeliveryRecord.query.filter(
        EmailDeliveryRecord.delivery_status == DELIVERY_PROCESSING,
        EmailDeliveryRecord.claimed_at.is_not(None),
        EmailDeliveryRecord.claimed_at <= cutoff,
    ).all()
    count = 0
    for row in stale:
        row.delivery_status = DELIVERY_FAILED
        row.uncertain_outcome = True
        row.completed_at = now
        row.next_retry_at = None
        row.claim_token = None
        row.error_code = "UNCERTAIN_OUTCOME_AFTER_CRASH"
        row.error_summary = (
            "Worker stopped while sending. Gmail acceptance could not be confirmed; "
            "automatic resend is blocked to avoid duplicates. Review before retrying."
        )
        count += 1
    if count:
        db.session.commit()
    return count


def _atomic_claim_delivery(record_id: int, worker_id: str, now: datetime) -> str | None:
    """Atomically claim one eligible PENDING/RETRY record so concurrent workers never collide."""
    claim_token = uuid.uuid4().hex
    updated = (
        EmailDeliveryRecord.query.filter(
            EmailDeliveryRecord.id == record_id,
            EmailDeliveryRecord.retention_status == "ACTIVE",
            EmailDeliveryRecord.scheduled_deletion_status != "DELETED",
            EmailDeliveryRecord.expires_at > now,
            or_(
                EmailDeliveryRecord.delivery_status == DELIVERY_PENDING,
                (
                    (EmailDeliveryRecord.delivery_status == DELIVERY_RETRY)
                    & or_(
                        EmailDeliveryRecord.next_retry_at.is_(None),
                        EmailDeliveryRecord.next_retry_at <= now,
                    )
                ),
            ),
        ).update(
            {
                EmailDeliveryRecord.delivery_status: DELIVERY_PROCESSING,
                EmailDeliveryRecord.worker_id: worker_id,
                EmailDeliveryRecord.claim_token: claim_token,
                EmailDeliveryRecord.claimed_at: now,
                EmailDeliveryRecord.attempted_at: now,
                EmailDeliveryRecord.attempt_count: EmailDeliveryRecord.attempt_count + 1,
            },
            synchronize_session=False,
        )
    )
    db.session.commit()
    return claim_token if updated else None


def _finalize_claimed_delivery(
    record_id: int,
    claim_token: str,
    updates: dict[Any, Any],
) -> bool:
    updated = (
        EmailDeliveryRecord.query.filter(
            EmailDeliveryRecord.id == record_id,
            EmailDeliveryRecord.delivery_status == DELIVERY_PROCESSING,
            EmailDeliveryRecord.claim_token == claim_token,
        ).update(updates, synchronize_session=False)
    )
    db.session.commit()
    return bool(updated)


def _extract_expiry_date_from_cycle(expiry_cycle: str | None) -> date | None:
    if not expiry_cycle or ":" not in expiry_cycle:
        return None
    _, date_part = expiry_cycle.split(":", 1)
    try:
        return date.fromisoformat(date_part.strip()[:10])
    except ValueError:
        return None


def process_email_delivery_cycle(
    *,
    worker_id: str | None = None,
    sender_fn: Callable[[str], str] | None = None,
    batch_size: int | None = None,
    reference_date_ist: date | None = None,
) -> dict[str, Any]:
    """Process one bounded batch of eligible outbound renewal email deliveries."""
    cfg = get_email_worker_config()
    now = utc_now()
    eff_worker = worker_id or f"manual:{uuid.uuid4().hex[:6]}"
    limit = min(max(int(batch_size or cfg["batch_size"]), 1), 100)

    summary: dict[str, Any] = {
        "enqueued": 0,
        "recovered_uncertain": 0,
        "claimed": 0,
        "sent": 0,
        "retried": 0,
        "failed": 0,
        "blocked": 0,
        "cancelled": 0,
        "skipped_reason": None,
        "oauth_revoked": False,
    }

    summary["recovered_uncertain"] = recover_stale_processing_deliveries(now)

    active_wb = get_active_workbook()
    if active_wb is None:
        summary["skipped_reason"] = "NO_ACTIVE_WORKBOOK"
        return summary

    ref_date = reference_date_ist or get_today_ist()
    summary["enqueued"] = enqueue_email_deliveries_for_active_reminders(
        active_wb, reference_date_ist=ref_date
    )

    # Check Gmail OAuth readiness when using the real Gmail API sender
    if sender_fn is None and not is_gmail_connected_and_enabled():
        summary["skipped_reason"] = "GMAIL_NOT_CONNECTED_OR_DISABLED"
        return summary

    dispatch_fn = sender_fn or send_gmail_message
    sender_email = get_gmail_status_snapshot(include_admin_details=True).get("connected_email")

    candidates = (
        EmailDeliveryRecord.query.filter(
            EmailDeliveryRecord.workbook_id == active_wb.id,
            EmailDeliveryRecord.retention_status == "ACTIVE",
            EmailDeliveryRecord.scheduled_deletion_status != "DELETED",
            EmailDeliveryRecord.expires_at > now,
            or_(
                EmailDeliveryRecord.delivery_status == DELIVERY_PENDING,
                (
                    (EmailDeliveryRecord.delivery_status == DELIVERY_RETRY)
                    & or_(
                        EmailDeliveryRecord.next_retry_at.is_(None),
                        EmailDeliveryRecord.next_retry_at <= now,
                    )
                ),
            ),
        )
        .order_by(EmailDeliveryRecord.created_at.asc(), EmailDeliveryRecord.id.asc())
        .limit(limit)
        .all()
    )

    for candidate in candidates:
        if sender_fn is None and not is_gmail_connected_and_enabled():
            summary["skipped_reason"] = "GMAIL_NOT_CONNECTED_OR_DISABLED"
            break
        claim_now = utc_now()
        claim_token = _atomic_claim_delivery(candidate.id, eff_worker, claim_now)
        if not claim_token:
            continue
        summary["claimed"] += 1

        record = db.session.get(EmailDeliveryRecord, candidate.id)
        if record is None:
            continue

        # Re-verify workbook and source reminder are still active & non-expired
        if not _is_workbook_live(record.workbook_id, claim_now):
            _finalize_claimed_delivery(
                record.id,
                claim_token,
                {
                    EmailDeliveryRecord.delivery_status: DELIVERY_CANCELLED,
                    EmailDeliveryRecord.claim_token: None,
                    EmailDeliveryRecord.completed_at: claim_now,
                    EmailDeliveryRecord.error_code: "WORKBOOK_NO_LONGER_ACTIVE",
                    EmailDeliveryRecord.error_summary: "Cancelled: workbook expired, deleted, or replaced.",
                },
            )
            summary["cancelled"] += 1
            continue

        source_notif = db.session.get(NotificationLog, record.source_notification_id)
        if source_notif is None or not is_record_accessible(source_notif, reference=claim_now) or source_notif.delivery_status == "CANCELLED":
            _finalize_claimed_delivery(
                record.id,
                claim_token,
                {
                    EmailDeliveryRecord.delivery_status: DELIVERY_CANCELLED,
                    EmailDeliveryRecord.claim_token: None,
                    EmailDeliveryRecord.completed_at: claim_now,
                    EmailDeliveryRecord.error_code: "SOURCE_REMINDER_CANCELLED",
                    EmailDeliveryRecord.error_summary: "Cancelled: source reminder was cancelled or expired.",
                },
            )
            summary["cancelled"] += 1
            continue

        asset = db.session.get(Asset, record.asset_id)
        contact = db.session.get(AuthorisedContact, record.contact_id)
        if asset is None or not is_record_accessible(asset, reference=claim_now):
            _finalize_claimed_delivery(
                record.id,
                claim_token,
                {
                    EmailDeliveryRecord.delivery_status: DELIVERY_BLOCKED,
                    EmailDeliveryRecord.claim_token: None,
                    EmailDeliveryRecord.completed_at: claim_now,
                    EmailDeliveryRecord.error_code: "ASSET_NOT_ACCESSIBLE",
                    EmailDeliveryRecord.error_summary: "Blocked: asset is missing or expired.",
                },
            )
            summary["blocked"] += 1
            continue

        if contact is None:
            _finalize_claimed_delivery(
                record.id,
                claim_token,
                {
                    EmailDeliveryRecord.delivery_status: DELIVERY_BLOCKED,
                    EmailDeliveryRecord.claim_token: None,
                    EmailDeliveryRecord.completed_at: claim_now,
                    EmailDeliveryRecord.error_code: "EXPIRED_OR_DELETED_CONTACT",
                    EmailDeliveryRecord.error_summary: "Blocked: authorised contact is no longer available.",
                },
            )
            summary["blocked"] += 1
            continue

        # Re-verify recipient eligibility right before invoking Gmail API
        ok_rec, rec_reason = evaluate_recipient_eligibility(
            email_address=contact.email_address,
            email_verified=bool(contact.email_verified),
            email_verified_at=contact.email_verified_at,
            is_active=bool(contact.is_active),
            retention_status=contact.retention_status,
            is_expired=is_expired(contact.expires_at, reference=claim_now),
            email_notifications_enabled=bool(contact.email_notifications_enabled),
            has_asset_access=contact_has_asset_access(contact, asset.asset_id),
            recipient_snapshot=record.recipient_email,
        )
        if not ok_rec:
            _finalize_claimed_delivery(
                record.id,
                claim_token,
                {
                    EmailDeliveryRecord.delivery_status: DELIVERY_BLOCKED,
                    EmailDeliveryRecord.claim_token: None,
                    EmailDeliveryRecord.completed_at: claim_now,
                    EmailDeliveryRecord.error_code: rec_reason,
                    EmailDeliveryRecord.error_summary: f"Recipient blocked before send ({rec_reason}).",
                },
            )
            summary["blocked"] += 1
            continue

        # Render verified content only & build header-safe RFC-2822 payload
        exp_date = _extract_expiry_date_from_cycle(record.expiry_cycle)
        rendered = render_renewal_email(
            notification_type=record.notification_type,
            notification_stage=record.notification_stage,
            organisation=asset.organisation,
            hostname=asset.domain_or_subdomain,
            asset_code=asset.asset_id,
            expiry_date=exp_date,
            reference_date_ist=ref_date,
            app_base_url=cfg["app_base_url"],
            tz_name=cfg["display_timezone"],
        )
        try:
            raw_b64 = build_rfc2822_message(
                recipient_email=record.recipient_email,
                subject=rendered["subject"],
                text_body=rendered["text_body"],
                html_body=rendered["html_body"],
                sender_email=sender_email,
            )
        except ValueError as exc:
            _finalize_claimed_delivery(
                record.id,
                claim_token,
                {
                    EmailDeliveryRecord.delivery_status: DELIVERY_BLOCKED,
                    EmailDeliveryRecord.claim_token: None,
                    EmailDeliveryRecord.completed_at: claim_now,
                    EmailDeliveryRecord.error_code: "INVALID_MESSAGE_PAYLOAD",
                    EmailDeliveryRecord.error_summary: redact_secrets(str(exc), 300),
                },
            )
            summary["blocked"] += 1
            continue

        try:
            provider_id = dispatch_fn(raw_b64)
            if not provider_id or not str(provider_id).strip():
                raise GmailSendError(
                    "Gmail API did not return a message acceptance ID.",
                    classification=CLASS_UNCERTAIN,
                    error_code="EMPTY_PROVIDER_RESPONSE",
                )
            _finalize_claimed_delivery(
                record.id,
                claim_token,
                {
                    EmailDeliveryRecord.delivery_status: DELIVERY_SENT,
                    EmailDeliveryRecord.provider_message_id: str(provider_id).strip()[:128],
                    EmailDeliveryRecord.claim_token: None,
                    EmailDeliveryRecord.next_retry_at: None,
                    EmailDeliveryRecord.completed_at: utc_now(),
                    EmailDeliveryRecord.uncertain_outcome: False,
                    EmailDeliveryRecord.error_code: None,
                    EmailDeliveryRecord.error_summary: None,
                },
            )
            summary["sent"] += 1
        except GmailSendError as exc:
            attempts = int(record.attempt_count or 1)
            max_att = max(int(record.max_attempts or cfg["max_attempts"]), 1)
            if exc.classification == CLASS_OAUTH_REVOKED:
                _finalize_claimed_delivery(
                    record.id,
                    claim_token,
                    {
                        EmailDeliveryRecord.delivery_status: DELIVERY_RETRY if attempts < max_att else DELIVERY_FAILED,
                        EmailDeliveryRecord.claim_token: None,
                        EmailDeliveryRecord.next_retry_at: None,
                        EmailDeliveryRecord.completed_at: utc_now() if attempts >= max_att else None,
                        EmailDeliveryRecord.error_code: exc.error_code[:64],
                        EmailDeliveryRecord.error_summary: redact_secrets(str(exc), 400),
                    },
                )
                mark_gmail_revoked(exc.error_code, str(exc))
                summary["oauth_revoked"] = True
                summary["skipped_reason"] = "OAUTH_REVOKED"
                break
            elif exc.classification == CLASS_UNCERTAIN:
                _finalize_claimed_delivery(
                    record.id,
                    claim_token,
                    {
                        EmailDeliveryRecord.delivery_status: DELIVERY_FAILED,
                        EmailDeliveryRecord.uncertain_outcome: True,
                        EmailDeliveryRecord.claim_token: None,
                        EmailDeliveryRecord.next_retry_at: None,
                        EmailDeliveryRecord.completed_at: utc_now(),
                        EmailDeliveryRecord.error_code: exc.error_code[:64],
                        EmailDeliveryRecord.error_summary: redact_secrets(str(exc), 400),
                    },
                )
                summary["failed"] += 1
            elif exc.classification == CLASS_RETRY and attempts < max_att:
                delay = compute_retry_backoff_seconds(
                    attempts, cfg["base_backoff_seconds"], cfg["max_backoff_seconds"]
                )
                _finalize_claimed_delivery(
                    record.id,
                    claim_token,
                    {
                        EmailDeliveryRecord.delivery_status: DELIVERY_RETRY,
                        EmailDeliveryRecord.claim_token: None,
                        EmailDeliveryRecord.next_retry_at: utc_now() + timedelta(seconds=delay),
                        EmailDeliveryRecord.error_code: exc.error_code[:64],
                        EmailDeliveryRecord.error_summary: redact_secrets(str(exc), 400),
                    },
                )
                summary["retried"] += 1
            elif exc.classification == CLASS_BLOCKED:
                _finalize_claimed_delivery(
                    record.id,
                    claim_token,
                    {
                        EmailDeliveryRecord.delivery_status: DELIVERY_BLOCKED,
                        EmailDeliveryRecord.claim_token: None,
                        EmailDeliveryRecord.completed_at: utc_now(),
                        EmailDeliveryRecord.error_code: exc.error_code[:64],
                        EmailDeliveryRecord.error_summary: redact_secrets(str(exc), 400),
                    },
                )
                summary["blocked"] += 1
            else:
                _finalize_claimed_delivery(
                    record.id,
                    claim_token,
                    {
                        EmailDeliveryRecord.delivery_status: DELIVERY_FAILED,
                        EmailDeliveryRecord.claim_token: None,
                        EmailDeliveryRecord.next_retry_at: None,
                        EmailDeliveryRecord.completed_at: utc_now(),
                        EmailDeliveryRecord.error_code: exc.error_code[:64],
                        EmailDeliveryRecord.error_summary: redact_secrets(str(exc), 400),
                    },
                )
                summary["failed"] += 1
        except Exception as exc:
            # Unexpected post-invocation failure is treated conservatively as uncertain outcome
            _finalize_claimed_delivery(
                record.id,
                claim_token,
                {
                    EmailDeliveryRecord.delivery_status: DELIVERY_FAILED,
                    EmailDeliveryRecord.uncertain_outcome: True,
                    EmailDeliveryRecord.claim_token: None,
                    EmailDeliveryRecord.next_retry_at: None,
                    EmailDeliveryRecord.completed_at: utc_now(),
                    EmailDeliveryRecord.error_code: "UNEXPECTED_SEND_EXCEPTION",
                    EmailDeliveryRecord.error_summary: redact_secrets(str(exc), 400),
                },
            )
            summary["failed"] += 1

    return summary


def get_email_delivery_counts(workbook_id: str | None = None) -> dict[str, int]:
    counts = {
        DELIVERY_PENDING: 0,
        DELIVERY_PROCESSING: 0,
        DELIVERY_SENT: 0,
        DELIVERY_RETRY: 0,
        DELIVERY_FAILED: 0,
        DELIVERY_CANCELLED: 0,
        DELIVERY_BLOCKED: 0,
    }
    now = utc_now()
    q = prevent_expired_record_access(EmailDeliveryRecord.query, EmailDeliveryRecord, reference=now)
    if workbook_id:
        q = q.filter(EmailDeliveryRecord.workbook_id == workbook_id)
    for row in q.all():
        st = (row.delivery_status or DELIVERY_PENDING).upper()
        counts[st] = counts.get(st, 0) + 1
    return counts


def get_email_worker_status_snapshot() -> dict[str, Any]:
    """Return honest live status of the dedicated notification_worker.py lease."""
    now = utc_now()
    cfg = get_email_worker_config()
    lease = None
    try:
        lease = SchedulerLease.query.filter(
            SchedulerLease.lease_key == DEFAULT_EMAIL_LEASE_KEY,
            SchedulerLease.retention_status == "ACTIVE",
            (SchedulerLease.expires_at > now)
            | (
                (SchedulerLease.worker_state == "RUNNING")
                & (SchedulerLease.lease_expires_at.is_not(None))
                & (SchedulerLease.lease_expires_at > now)
            ),
        ).first()
    except Exception:
        db.session.rollback()

    if lease is None:
        return {
            "worker_state": WORKER_NOT_CONFIGURED,
            "display_status": "Not started",
            "last_run_status": LAST_RUN_NONE,
            "heartbeat_stale": False,
            "heartbeat_at": None,
            "lease_expires_at": None,
            "batch_size": cfg["batch_size"],
            "max_attempts": cfg["max_attempts"],
        }

    derived = derive_scheduler_status(
        {
            "worker_id": lease.worker_id,
            "lease_generation": int(lease.lease_generation or 0),
            "worker_state": lease.worker_state,
            "last_run_status": lease.last_run_status,
            "lease_expires_at": lease.lease_expires_at,
            "heartbeat_at": lease.heartbeat_at,
            "last_run_id": lease.last_run_id,
            "last_run_at": lease.last_run_at,
            "last_success_at": lease.last_success_at,
            "last_error": lease.last_error,
        },
        now,
        scheduler_enabled=True,
    )
    return {
        "worker_state": derived["worker_state"],
        "display_status": derived["display_status"],
        "last_run_status": derived["last_run_status"],
        "heartbeat_stale": derived["heartbeat_stale"],
        "heartbeat_at": derived["heartbeat_at"],
        "lease_expires_at": derived["lease_expires_at"],
        "batch_size": cfg["batch_size"],
        "max_attempts": cfg["max_attempts"],
    }


def list_email_deliveries(
    *,
    status_filter: str = "",
    notification_type: str = "",
    limit: int = 100,
    include_admin_fields: bool = True,
) -> dict[str, Any]:
    wb = get_active_workbook()
    if wb is None:
        return {
            "has_active_workbook": False,
            "counts": get_email_delivery_counts(workbook_id="__none__"),
            "items": [],
        }

    now = utc_now()
    capped = min(max(int(limit), 1), 250)
    q = prevent_expired_record_access(
        EmailDeliveryRecord.query.filter_by(workbook_id=wb.id),
        EmailDeliveryRecord,
        reference=now,
    )
    if status_filter:
        q = q.filter(EmailDeliveryRecord.delivery_status == status_filter.upper().strip())
    if notification_type:
        q = q.filter(EmailDeliveryRecord.notification_type == notification_type.upper().strip())
    rows = q.order_by(desc(EmailDeliveryRecord.created_at), desc(EmailDeliveryRecord.id)).limit(capped).all()
    return {
        "has_active_workbook": True,
        "counts": get_email_delivery_counts(workbook_id=wb.id),
        "items": [r.to_safe_dict(include_admin_fields=include_admin_fields) for r in rows],
    }


def retry_email_delivery(
    admin_user,
    delivery_id: int,
    *,
    acknowledge_duplicate_risk: bool = False,
) -> dict[str, Any]:
    """Queue an eligible FAILED/RETRY email delivery for another bounded worker attempt."""
    wb = get_active_workbook()
    if wb is None:
        raise EmailDeliveryError("No active workbook is available.", 423, "NO_ACTIVE_WORKBOOK")

    now = utc_now()
    record = prevent_expired_record_access(
        EmailDeliveryRecord.query.filter_by(id=delivery_id, workbook_id=wb.id),
        EmailDeliveryRecord,
        reference=now,
    ).first()
    if record is None:
        raise EmailDeliveryError("Email delivery record not found or expired.", 404, "DELIVERY_NOT_FOUND")

    if record.delivery_status not in (DELIVERY_FAILED, DELIVERY_RETRY):
        raise EmailDeliveryError(
            f"Only FAILED or RETRY deliveries can be retried (current: {record.delivery_status}).",
            409,
            "NOT_RETRYABLE",
        )
    if record.uncertain_outcome and not acknowledge_duplicate_risk:
        raise EmailDeliveryError(
            "This delivery has an uncertain outcome after an interrupted send. "
            "Confirm acknowledge_duplicate_risk to retry manually.",
            409,
            "UNCERTAIN_OUTCOME_ACK_REQUIRED",
        )

    contact = db.session.get(AuthorisedContact, record.contact_id)
    asset = db.session.get(Asset, record.asset_id)
    if contact is None or asset is None or not is_record_accessible(asset, reference=now):
        raise EmailDeliveryError("Associated contact or asset is expired or missing.", 409, "RECIPIENT_UNAVAILABLE")

    ok_rec, rec_reason = evaluate_recipient_eligibility(
        email_address=contact.email_address,
        email_verified=bool(contact.email_verified),
        email_verified_at=contact.email_verified_at,
        is_active=bool(contact.is_active),
        retention_status=contact.retention_status,
        is_expired=is_expired(contact.expires_at, reference=now),
        email_notifications_enabled=bool(contact.email_notifications_enabled),
        has_asset_access=contact_has_asset_access(contact, asset.asset_id),
        recipient_snapshot=record.recipient_email,
    )
    if not ok_rec:
        raise EmailDeliveryError(f"Recipient is no longer eligible ({rec_reason}).", 409, rec_reason)

    record.delivery_status = DELIVERY_RETRY
    record.next_retry_at = now
    record.max_attempts = max(int(record.max_attempts or 4), int(record.attempt_count or 0) + 1)
    record.uncertain_outcome = False
    record.completed_at = None
    record.error_code = None
    record.error_summary = "Queued for manual retry by administrator."
    record_audit_event(
        actor_email=admin_user.email,
        actor_id=admin_user.id,
        action="EMAIL_DELIVERY_RETRY_QUEUED",
        entity_type="email_delivery",
        entity_id=str(record.id),
        status="SUCCESS",
        summary=f"Queued retry for {record.notification_type} {record.notification_stage} (dup_ack={acknowledge_duplicate_risk}).",
    )
    db.session.commit()
    return record.to_safe_dict(include_admin_fields=True)
