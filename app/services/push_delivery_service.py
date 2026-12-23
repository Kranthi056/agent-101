"""Web Push subscription, authorisation, queue, and delivery service (Prompt 12).

Key guarantees:
- VAPID private key and Fernet encryption key stay strictly server-side
- Fail-closed encryption for stored push endpoints and `p256dh`/`auth` keys
- Reuses existing `NotificationLog`, `User`, `AuthorisedContact`, RBAC, asset scope,
  and 10-day retention services (no second expiry engine)
- Independent from Gmail delivery (failure in one channel never blocks the other)
- Atomic claiming with unique claim tokens, bounded retries, exponential backoff,
  conservative uncertain-outcome recovery, and HTTP 404/410 subscription expiry
"""

from __future__ import annotations

import json
import logging
import secrets
from datetime import date, datetime, timedelta
from typing import Any, Callable

from flask import current_app
from sqlalchemy import desc, or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.asset import Asset
from app.models.contact import AuthorisedContact
from app.models.notification import NotificationLog
from app.models.push_notification import PushDeliveryRecord, PushSubscription
from app.models.user import ADMIN_ROLES, User
from app.models.workbook import Workbook, WorkbookState
from app.services.authorization_service import (
    contact_has_asset_access,
    user_can_access_asset,
)
from app.services.push_notification_core import (
    ALLOWED_PUSH_RETRY_STATES,
    PERM_GRANTED,
    PUSH_CONN_CONNECTED,
    PUSH_CONN_DISABLED,
    PUSH_CONN_EXPIRED,
    PUSH_CONN_FAILED,
    PUSH_CONN_NOT_CONFIGURED,
    PUSH_CONN_PERMISSION_DENIED,
    PUSH_STATUS_BLOCKED,
    PUSH_STATUS_CANCELLED,
    PUSH_STATUS_EXPIRED,
    PUSH_STATUS_FAILED,
    PUSH_STATUS_PENDING,
    PUSH_STATUS_PROCESSING,
    PUSH_STATUS_RETRY,
    PUSH_STATUS_SENT,
    SUB_STATUS_ACTIVE,
    SUB_STATUS_DISABLED,
    SUB_STATUS_EXPIRED,
    classify_push_error,
    compute_push_retry_backoff_seconds,
    does_push_cycle_match_asset,
    evaluate_push_recipient_eligibility,
    is_https_url,
    is_push_stage_eligible,
    redact_push_secrets,
    render_push_payload,
    resolve_and_validate_push_endpoint,
    validate_subscription_payload,
    validate_vapid_subject,
)
from app.services.retention_service import (
    is_record_accessible,
    prevent_expired_record_access,
    record_audit_event,
    stamp_retention_fields,
)
from app.utils.time_utils import ensure_utc, to_ist_display, to_ist_now, to_utc_iso, utc_now

logger = logging.getLogger(__name__)


class PushConfigError(RuntimeError):
    """Raised when Web Push encryption or VAPID configuration is missing or invalid."""

    def __init__(self, code: str, message: str, status_code: int = 503):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class PushAccessError(RuntimeError):
    """Raised on unauthorized, cross-user, or invalid subscription operations."""

    def __init__(self, code: str, message: str, status_code: int = 403):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _get_fernet():
    raw_key = str(current_app.config.get("PUSH_ENCRYPTION_KEY") or "").strip()
    if not raw_key:
        raise PushConfigError(
            "PUSH_ENCRYPTION_KEY_MISSING",
            "PUSH_ENCRYPTION_KEY is required to encrypt Web Push subscription secrets.",
        )
    try:
        from cryptography.fernet import Fernet

        return Fernet(raw_key.encode("ascii"))
    except Exception as exc:
        raise PushConfigError(
            "PUSH_ENCRYPTION_KEY_INVALID",
            f"PUSH_ENCRYPTION_KEY is invalid: {redact_push_secrets(str(exc), max_len=120)}",
        ) from exc


def encrypt_push_secret(plaintext: str) -> str:
    fernet = _get_fernet()
    return fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_push_secret(ciphertext: str) -> str:
    fernet = _get_fernet()
    try:
        return fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except Exception as exc:
        raise PushConfigError(
            "PUSH_DECRYPTION_FAILED",
            "Stored push subscription credentials could not be decrypted with the current key.",
        ) from exc


def get_push_worker_config() -> dict[str, Any]:
    return {
        "batch_size": int(current_app.config.get("PUSH_DELIVERY_BATCH_SIZE", 25)),
        "max_attempts": int(current_app.config.get("PUSH_DELIVERY_MAX_ATTEMPTS", 4)),
        "base_backoff_seconds": int(current_app.config.get("PUSH_DELIVERY_BASE_BACKOFF_SECONDS", 60)),
        "max_backoff_seconds": int(current_app.config.get("PUSH_DELIVERY_MAX_BACKOFF_SECONDS", 3600)),
        "stale_claim_seconds": int(current_app.config.get("PUSH_DELIVERY_STALE_CLAIM_SECONDS", 300)),
        "subscription_ttl_days": min(max(int(current_app.config.get("PUSH_SUBSCRIPTION_TTL_DAYS", 10)), 1), 10),
    }


def _check_pywebpush_installed() -> bool:
    try:
        import pywebpush  # noqa: F401

        return True
    except ImportError:
        return False


def get_vapid_config_readiness(request_url: str | None = None) -> dict[str, Any]:
    """Return safe Web Push readiness metadata — NEVER returns private keys or Fernet keys."""
    pub = str(current_app.config.get("VAPID_PUBLIC_KEY") or "").strip()
    priv = str(current_app.config.get("VAPID_PRIVATE_KEY") or "").strip()
    subj = str(current_app.config.get("VAPID_SUBJECT") or "").strip()
    enc_key = str(current_app.config.get("PUSH_ENCRYPTION_KEY") or "").strip()
    require_https = bool(current_app.config.get("PUSH_REQUIRE_HTTPS", True))

    missing: list[str] = []
    if not pub:
        missing.append("VAPID_PUBLIC_KEY")
    if not priv:
        missing.append("VAPID_PRIVATE_KEY")
    if not subj:
        missing.append("VAPID_SUBJECT")
    if not enc_key:
        missing.append("PUSH_ENCRYPTION_KEY")

    subject_ok, subject_err = validate_vapid_subject(subj) if subj else (False, "VAPID_SUBJECT is missing.")
    encryption_ok = False
    if enc_key:
        try:
            _get_fernet()
            encryption_ok = True
        except PushConfigError:
            encryption_ok = False

    https_ok = True
    if request_url and require_https:
        https_ok = is_https_url(request_url, allow_localhost_http=True)

    pywebpush_installed = _check_pywebpush_installed()
    configured = bool(pub and priv and subject_ok and encryption_ok)
    ready = configured and https_ok and pywebpush_installed

    reason = None
    if missing:
        reason = f"Missing required environment variable(s): {', '.join(missing)}."
    elif not subject_ok:
        reason = subject_err
    elif not encryption_ok:
        reason = "PUSH_ENCRYPTION_KEY must be a valid Fernet key."
    elif not https_ok:
        reason = "HTTPS is required for Web Push subscriptions outside localhost."
    elif not pywebpush_installed:
        reason = "pywebpush package is not installed on the server."

    return {
        "configured": configured,
        "ready": ready,
        "https_ok": https_ok,
        "require_https": require_https,
        "encryption_configured": encryption_ok,
        "pywebpush_installed": pywebpush_installed,
        "missing_env": missing,
        "reason": reason,
        "public_key": pub if (configured and https_ok) else None,
        "vapid_subject_configured": bool(subject_ok),
    }


def _get_active_workbook() -> Workbook | None:
    now = utc_now()
    return Workbook.query.filter(
        Workbook.is_active.is_(True),
        Workbook.state == WorkbookState.ACTIVE.value,
        Workbook.retention_status == "ACTIVE",
        Workbook.scheduled_deletion_status != "DELETED",
        Workbook.expires_at > now,
    ).first()


def _parse_user_agent_summary(user_agent: str | None) -> str | None:
    if not user_agent:
        return None
    cleaned = " ".join(str(user_agent).split())
    return cleaned[:255] if cleaned else None


def _cap_subscription_expiry(
    requested_expiry: datetime | None,
    retention_expires_at: datetime,
) -> datetime:
    if requested_expiry is None:
        return retention_expires_at
    req_utc = ensure_utc(requested_expiry)
    if req_utc is None:
        return retention_expires_at
    return min(req_utc, retention_expires_at)


def create_or_update_subscription(
    user: User,
    payload: object,
    *,
    user_agent: str | None = None,
    request_url: str | None = None,
) -> tuple[PushSubscription, bool]:
    """Create or renew a Web Push subscription bound strictly to the authenticated user."""
    if user is None or not getattr(user, "is_active", False) or not is_record_accessible(user):
        raise PushAccessError("USER_INACTIVE", "An active, non-expired user account is required.", 403)

    readiness = get_vapid_config_readiness(request_url=request_url)
    if not readiness["configured"] or not readiness["https_ok"]:
        raise PushConfigError(
            "PUSH_NOT_CONFIGURED",
            readiness["reason"] or "Web Push is not configured on this server.",
            status_code=503,
        )

    validated, err = validate_subscription_payload(payload)
    if err or validated is None:
        raise PushAccessError("INVALID_SUBSCRIPTION", err or "Invalid push subscription payload.", 400)

    enc_endpoint = encrypt_push_secret(validated["endpoint"])
    enc_keys = encrypt_push_secret(
        json.dumps({"p256dh": validated["p256dh"], "auth": validated["auth"]}, separators=(",", ":"))
    )

    now = utc_now()
    meta = stamp_retention_fields(now)
    ttl_cap = min(
        now + timedelta(days=get_push_worker_config()["subscription_ttl_days"]),
        meta["expires_at"],
    )
    sub_exp = _cap_subscription_expiry(validated["expiration_dt"], ttl_cap)

    existing = PushSubscription.query.filter_by(endpoint_hash=validated["endpoint_hash"]).first()
    created = False
    if existing is not None:
        if existing.user_id is None or existing.contact_id is not None or existing.user_id != user.id:
            raise PushAccessError(
                "ENDPOINT_OWNED_BY_OTHER_OWNER",
                "This browser push subscription is already registered to another account or contact.",
                409,
            )
        existing.user_id = user.id
        existing.contact_id = None
        existing.encrypted_endpoint = enc_endpoint
        existing.encrypted_subscription_keys = enc_keys
        existing.device_label = validated["device_label"]
        existing.browser_name = validated["browser_name"]
        existing.platform_label = validated["platform_label"]
        existing.user_agent_summary = _parse_user_agent_summary(user_agent)
        existing.permission_state = validated["permission_state"]
        existing.is_enabled = validated["is_enabled"]
        existing.status = SUB_STATUS_ACTIVE if validated["is_enabled"] else SUB_STATUS_DISABLED
        existing.subscription_expires_at = sub_exp
        existing.last_error_code = None
        existing.last_error_summary = None
        existing.updated_at = now
        existing.expires_at = meta["expires_at"]
        existing.retention_status = "ACTIVE"
        existing.scheduled_deletion_status = "SCHEDULED"
        sub = existing
    else:
        sub = PushSubscription(
            user_id=user.id,
            contact_id=None,
            endpoint_hash=validated["endpoint_hash"],
            encrypted_endpoint=enc_endpoint,
            encrypted_subscription_keys=enc_keys,
            device_label=validated["device_label"],
            browser_name=validated["browser_name"],
            platform_label=validated["platform_label"],
            user_agent_summary=_parse_user_agent_summary(user_agent),
            permission_state=validated["permission_state"],
            status=SUB_STATUS_ACTIVE if validated["is_enabled"] else SUB_STATUS_DISABLED,
            is_enabled=validated["is_enabled"],
            subscription_expires_at=sub_exp,
            updated_at=now,
            **meta,
        )
        db.session.add(sub)
        created = True

    db.session.flush()
    record_audit_event(
        actor_email=user.email,
        action="PUSH_SUBSCRIPTION_CREATED" if created else "PUSH_SUBSCRIPTION_UPDATED",
        entity_type="push_subscription",
        entity_id=str(sub.id),
        status="SUCCESS",
        summary=f"device={sub.device_label} browser={sub.browser_name} enabled={sub.is_enabled}",
        actor_id=user.id,
    )
    db.session.commit()
    return sub, created


def create_or_update_contact_subscription(
    contact: AuthorisedContact,
    payload: object,
    *,
    user_agent: str | None = None,
    request_url: str | None = None,
) -> tuple[PushSubscription, bool]:
    """Create or renew a Web Push subscription bound strictly to an authorised contact (user_id=NULL)."""
    if (
        contact is None
        or not getattr(contact, "is_active", False)
        or not is_record_accessible(contact)
    ):
        raise PushAccessError("CONTACT_INACTIVE", "An active, non-expired authorised contact is required.", 403)
    if not (contact.is_email_verified_authoritative or contact.is_phone_verified_authoritative):
        raise PushAccessError("CONTACT_UNVERIFIED", "Contact must be verified before enabling push notifications.", 403)
    if not bool(getattr(contact, "email_notifications_enabled", False)):
        raise PushAccessError("CONTACT_OPTED_OUT", "Contact has not opted into notifications.", 403)

    readiness = get_vapid_config_readiness(request_url=request_url)
    if not readiness["configured"] or not readiness["https_ok"]:
        raise PushConfigError(
            "PUSH_NOT_CONFIGURED",
            readiness["reason"] or "Web Push is not configured on this server.",
            status_code=503,
        )

    validated, err = validate_subscription_payload(payload)
    if err or validated is None:
        raise PushAccessError("INVALID_SUBSCRIPTION", err or "Invalid push subscription payload.", 400)

    enc_endpoint = encrypt_push_secret(validated["endpoint"])
    enc_keys = encrypt_push_secret(
        json.dumps({"p256dh": validated["p256dh"], "auth": validated["auth"]}, separators=(",", ":"))
    )

    now = utc_now()
    meta = stamp_retention_fields(now)
    ttl_cap = min(
        now + timedelta(days=get_push_worker_config()["subscription_ttl_days"]),
        meta["expires_at"],
    )
    sub_exp = _cap_subscription_expiry(validated["expiration_dt"], ttl_cap)

    existing = PushSubscription.query.filter_by(endpoint_hash=validated["endpoint_hash"]).first()
    created = False
    if existing is not None:
        if existing.contact_id is None or existing.user_id is not None or existing.contact_id != contact.id:
            raise PushAccessError(
                "ENDPOINT_OWNED_BY_OTHER_OWNER",
                "This browser push subscription is already registered to another account or contact.",
                409,
            )
        existing.user_id = None
        existing.contact_id = contact.id
        existing.encrypted_endpoint = enc_endpoint
        existing.encrypted_subscription_keys = enc_keys
        existing.device_label = validated["device_label"]
        existing.browser_name = validated["browser_name"]
        existing.platform_label = validated["platform_label"]
        existing.user_agent_summary = _parse_user_agent_summary(user_agent)
        existing.permission_state = validated["permission_state"]
        existing.is_enabled = validated["is_enabled"]
        existing.status = SUB_STATUS_ACTIVE if validated["is_enabled"] else SUB_STATUS_DISABLED
        existing.subscription_expires_at = sub_exp
        existing.last_error_code = None
        existing.last_error_summary = None
        existing.updated_at = now
        existing.expires_at = meta["expires_at"]
        existing.retention_status = "ACTIVE"
        existing.scheduled_deletion_status = "SCHEDULED"
        sub = existing
    else:
        sub = PushSubscription(
            user_id=None,
            contact_id=contact.id,
            endpoint_hash=validated["endpoint_hash"],
            encrypted_endpoint=enc_endpoint,
            encrypted_subscription_keys=enc_keys,
            device_label=validated["device_label"],
            browser_name=validated["browser_name"],
            platform_label=validated["platform_label"],
            user_agent_summary=_parse_user_agent_summary(user_agent),
            permission_state=validated["permission_state"],
            status=SUB_STATUS_ACTIVE if validated["is_enabled"] else SUB_STATUS_DISABLED,
            is_enabled=validated["is_enabled"],
            subscription_expires_at=sub_exp,
            updated_at=now,
            **meta,
        )
        db.session.add(sub)
        created = True

    db.session.flush()
    record_audit_event(
        actor_email=contact.email_address or f"contact:{contact.id}",
        action="PUSH_CONTACT_SUBSCRIPTION_CREATED" if created else "PUSH_CONTACT_SUBSCRIPTION_UPDATED",
        entity_type="push_subscription",
        entity_id=str(sub.id),
        status="SUCCESS",
        summary=f"contact_id={contact.id} device={sub.device_label} enabled={sub.is_enabled}",
    )
    db.session.commit()
    return sub, created


def list_user_subscriptions(user: User, *, include_all_for_admin: bool = False) -> list[PushSubscription]:
    q = prevent_expired_record_access(PushSubscription.query, PushSubscription)
    if not (include_all_for_admin and user.role in ADMIN_ROLES):
        q = q.filter(PushSubscription.user_id == user.id)
    return q.order_by(desc(PushSubscription.updated_at)).all()


def _get_owned_subscription(user: User, sub_id: int) -> PushSubscription:
    sub = prevent_expired_record_access(PushSubscription.query, PushSubscription).filter(
        PushSubscription.id == sub_id
    ).first()
    if sub is None:
        raise PushAccessError("SUBSCRIPTION_NOT_FOUND", "Push subscription not found or expired.", 404)
    if sub.user_id is None or sub.contact_id is not None or sub.user_id != user.id:
        raise PushAccessError("FORBIDDEN", "Only the subscription owner can manage this device subscription.", 403)
    return sub


def set_subscription_enabled(user: User, sub_id: int, is_enabled: bool) -> PushSubscription:
    sub = _get_owned_subscription(user, sub_id)
    sub.is_enabled = bool(is_enabled)
    if sub.status != SUB_STATUS_EXPIRED:
        sub.status = SUB_STATUS_ACTIVE if sub.is_enabled else SUB_STATUS_DISABLED
    sub.updated_at = utc_now()
    record_audit_event(
        actor_email=user.email,
        action="PUSH_SUBSCRIPTION_ENABLED" if sub.is_enabled else "PUSH_SUBSCRIPTION_DISABLED",
        entity_type="push_subscription",
        entity_id=str(sub.id),
        status="SUCCESS",
        summary=f"device={sub.device_label} status={sub.status}",
        actor_id=user.id,
    )
    db.session.commit()
    return sub


def delete_subscription(user: User, sub_id: int) -> None:
    sub = _get_owned_subscription(user, sub_id)
    device_label = sub.device_label
    db.session.delete(sub)
    record_audit_event(
        actor_email=user.email,
        action="PUSH_SUBSCRIPTION_DELETED",
        entity_type="push_subscription",
        entity_id=str(sub_id),
        status="SUCCESS",
        summary=f"Removed push subscription for device={device_label}",
        actor_id=user.id,
    )
    db.session.commit()


def _check_subscription_eligibility(
    sub: PushSubscription,
    *,
    asset_code: str | None = None,
    reference_utc: datetime | None = None,
) -> tuple[bool, str | None]:
    ref = ensure_utc(reference_utc) or utc_now()
    sub_exp = ensure_utc(sub.subscription_expires_at)
    subscription_expired = bool(sub_exp is not None and sub_exp <= ref) or not is_record_accessible(sub, ref)

    has_user = sub.user_id is not None
    has_contact = sub.contact_id is not None
    if has_user and has_contact:
        return False, "OWNER_AMBIGUOUS"
    if not has_user and not has_contact:
        return False, "OWNER_MISSING"

    if has_user:
        user = sub.user
        if user is None:
            return False, "OWNER_MISSING"
        owner_active = bool(user.is_active)
        owner_not_expired = is_record_accessible(user, ref)
        asset_allowed = True if asset_code is None else user_can_access_asset(user, asset_code)
        contact_verified: bool | None = None
        contact_opted_in: bool | None = None
    else:
        contact = sub.contact
        if contact is None:
            return False, "OWNER_MISSING"
        owner_active = bool(contact.is_active)
        owner_not_expired = is_record_accessible(contact, ref)
        contact_verified = bool(contact.is_email_verified_authoritative or contact.is_phone_verified_authoritative)
        contact_opted_in = bool(getattr(contact, "email_notifications_enabled", False))
        asset_allowed = True if asset_code is None else contact_has_asset_access(contact, asset_code)

    return evaluate_push_recipient_eligibility(
        subscription_status=sub.status,
        subscription_enabled=bool(sub.is_enabled),
        permission_state=sub.permission_state,
        subscription_expired=subscription_expired,
        owner_active=owner_active,
        owner_not_expired=owner_not_expired,
        contact_verified=contact_verified,
        contact_opted_in=contact_opted_in,
        asset_allowed=asset_allowed,
    )


def resolve_eligible_push_subscriptions(
    asset_code: str | None = None,
    *,
    reference_utc: datetime | None = None,
) -> list[PushSubscription]:
    ref = ensure_utc(reference_utc) or utc_now()
    subs = (
        prevent_expired_record_access(PushSubscription.query, PushSubscription, reference=ref)
        .filter(
            PushSubscription.status == SUB_STATUS_ACTIVE,
            PushSubscription.is_enabled.is_(True),
            PushSubscription.permission_state == PERM_GRANTED,
        )
        .all()
    )
    eligible: list[PushSubscription] = []
    for sub in subs:
        ok, _reason = _check_subscription_eligibility(sub, asset_code=asset_code, reference_utc=ref)
        if ok:
            eligible.append(sub)
    return eligible


def _extract_expiry_iso_from_cycle(expiry_cycle: str | None) -> str | None:
    if not expiry_cycle or ":" not in expiry_cycle:
        return None
    return expiry_cycle.split(":", 1)[1][:10]


def enqueue_push_deliveries_for_active_reminders(
    reference_date_ist: date | None = None,
) -> dict[str, int]:
    """Queue deduplicated PushDeliveryRecord entries from active PENDING NotificationLog rows."""
    stats = {"enqueued": 0, "skipped_duplicate": 0, "skipped_stale": 0, "skipped_cycle_mismatch": 0}
    active_wb = _get_active_workbook()
    if active_wb is None:
        return stats

    now = utc_now()
    today_ist = reference_date_ist or to_ist_now().date()
    max_attempts = get_push_worker_config()["max_attempts"]

    reminders = (
        prevent_expired_record_access(NotificationLog.query, NotificationLog, reference=now)
        .join(Asset, NotificationLog.asset_id == Asset.id)
        .filter(
            Asset.workbook_id == active_wb.id,
            Asset.retention_status == "ACTIVE",
            Asset.expires_at > now,
            NotificationLog.delivery_status == "PENDING",
            NotificationLog.notification_type.in_(("DOMAIN_EXPIRY", "SSL_EXPIRY")),
        )
        .all()
    )
    if not reminders:
        return stats

    all_active_subs = resolve_eligible_push_subscriptions(asset_code=None, reference_utc=now)
    if not all_active_subs:
        return stats

    for rem in reminders:
        if not is_push_stage_eligible(rem.notification_stage, today_ist):
            stats["skipped_stale"] += 1
            continue
        asset = rem.asset
        if asset is None:
            continue
        if not does_push_cycle_match_asset(
            rem.expiry_cycle,
            rem.notification_type,
            asset.domain_expiry_date,
            asset.ssl_expiry_date,
        ):
            stats["skipped_cycle_mismatch"] += 1
            continue

        expiry_iso = _extract_expiry_iso_from_cycle(rem.expiry_cycle)
        payload = render_push_payload(
            notification_type=rem.notification_type,
            notification_stage=rem.notification_stage,
            hostname=asset.domain_or_subdomain,
            asset_code=asset.asset_id,
            expiry_date_iso=expiry_iso,
        )

        for sub in all_active_subs:
            ok, _reason = _check_subscription_eligibility(sub, asset_code=asset.asset_id, reference_utc=now)
            if not ok:
                continue
            exists = PushDeliveryRecord.query.filter_by(
                source_notification_id=rem.id,
                subscription_id=sub.id,
                expiry_cycle=rem.expiry_cycle,
                notification_stage=rem.notification_stage,
            ).first()
            if exists is not None:
                stats["skipped_duplicate"] += 1
                continue

            meta = stamp_retention_fields(now)
            rec = PushDeliveryRecord(
                source_notification_id=rem.id,
                event_key=None,
                workbook_id=active_wb.id,
                asset_id=asset.id,
                subscription_id=sub.id,
                user_id=sub.user_id,
                contact_id=sub.contact_id,
                notification_type=rem.notification_type,
                expiry_cycle=rem.expiry_cycle,
                notification_stage=rem.notification_stage,
                title=payload["title"],
                body_preview=payload["body"],
                target_url=payload["url"],
                delivery_status=PUSH_STATUS_PENDING,
                attempt_count=0,
                max_attempts=max_attempts,
                updated_at=now,
                **meta,
            )
            try:
                with db.session.begin_nested():
                    db.session.add(rec)
                    db.session.flush()
                stats["enqueued"] += 1
            except IntegrityError:
                stats["skipped_duplicate"] += 1

    if stats["enqueued"]:
        db.session.commit()
    return stats


def enqueue_push_event_for_authorised_users(
    *,
    notification_type: str,
    event_key: str,
    title: str,
    body: str,
    target_url: str,
    workbook_id: str | None = None,
    asset: Asset | None = None,
    notification_stage: str = "EVENT",
    expiry_cycle: str = "SYSTEM",
) -> int:
    """Queue a deduplicated push event (approved renewal, workbook/monitoring status)."""
    cleaned_event_key = str(event_key or "").strip()[:160]
    if not cleaned_event_key:
        logger.warning("Refused to enqueue push event with empty event_key.")
        return 0
    now = utc_now()
    asset_code = asset.asset_id if asset is not None else None
    subs = resolve_eligible_push_subscriptions(asset_code=asset_code, reference_utc=now)
    if not subs:
        return 0
    payload = render_push_payload(
        notification_type=notification_type,
        notification_stage=notification_stage,
        hostname=asset.domain_or_subdomain if asset else None,
        asset_code=asset_code,
        custom_title=title,
        custom_body=body,
        target_url=target_url,
        tag_seed=cleaned_event_key,
    )
    max_attempts = get_push_worker_config()["max_attempts"]
    enqueued = 0
    for sub in subs:
        exists = PushDeliveryRecord.query.filter_by(
            event_key=cleaned_event_key,
            subscription_id=sub.id,
        ).first()
        if exists is not None:
            continue
        meta = stamp_retention_fields(now)
        rec = PushDeliveryRecord(
            source_notification_id=None,
            event_key=cleaned_event_key,
            workbook_id=workbook_id or (asset.workbook_id if asset else None),
            asset_id=asset.id if asset else None,
            subscription_id=sub.id,
            user_id=sub.user_id,
            contact_id=sub.contact_id,
            notification_type=notification_type,
            expiry_cycle=expiry_cycle,
            notification_stage=notification_stage,
            title=payload["title"],
            body_preview=payload["body"],
            target_url=payload["url"],
            delivery_status=PUSH_STATUS_PENDING,
            attempt_count=0,
            max_attempts=max_attempts,
            updated_at=now,
            **meta,
        )
        try:
            with db.session.begin_nested():
                db.session.add(rec)
                db.session.flush()
            enqueued += 1
        except IntegrityError:
            continue
    if enqueued:
        db.session.commit()
    return enqueued


def cancel_old_cycle_push_deliveries(
    asset_id: int,
    renewal_type: str,
    new_expiry_date: date | None,
) -> int:
    """Cancel queued outdated push deliveries for a renewed cycle (DOMAIN and SSL isolated)."""
    if not asset_id or new_expiry_date is None:
        return 0
    kind = (renewal_type or "").strip().upper()
    if kind not in {"DOMAIN", "SSL"}:
        return 0
    new_cycle = f"{kind}:{new_expiry_date.isoformat()}"
    notif_type = f"{kind}_EXPIRY"
    now = utc_now()
    rows = PushDeliveryRecord.query.filter(
        PushDeliveryRecord.asset_id == asset_id,
        PushDeliveryRecord.notification_type == notif_type,
        PushDeliveryRecord.delivery_status.in_((PUSH_STATUS_PENDING, PUSH_STATUS_RETRY)),
        PushDeliveryRecord.expiry_cycle != new_cycle,
    ).all()
    cancelled = 0
    for row in rows:
        row.delivery_status = PUSH_STATUS_CANCELLED
        row.error_code = "CYCLE_RENEWED"
        row.error_summary = f"Cancelled: verified {kind} expiry updated to {new_expiry_date.isoformat()}."
        row.completed_at = now
        row.updated_at = now
        cancelled += 1
    if cancelled:
        logger.info("Cancelled %d outdated %s push deliveries for asset_id=%s", cancelled, kind, asset_id)
    return cancelled


def purge_workbook_push_deliveries(workbook_id: str) -> int:
    """Explicitly remove PushDeliveryRecord rows tied to a replaced/deleted workbook."""
    if not workbook_id:
        return 0
    return PushDeliveryRecord.query.filter_by(workbook_id=workbook_id).delete(synchronize_session=False)


def recover_stale_push_deliveries(stale_seconds: int | None = None) -> int:
    """Mark interrupted PROCESSING push claims conservatively as FAILED (uncertain_outcome=True)."""
    now = utc_now()
    threshold = now - timedelta(seconds=stale_seconds or get_push_worker_config()["stale_claim_seconds"])
    stale_rows = PushDeliveryRecord.query.filter(
        PushDeliveryRecord.delivery_status == PUSH_STATUS_PROCESSING,
        PushDeliveryRecord.claimed_at.is_not(None),
        PushDeliveryRecord.claimed_at <= threshold,
    ).all()
    recovered = 0
    for row in stale_rows:
        row.delivery_status = PUSH_STATUS_FAILED
        row.uncertain_outcome = True
        row.error_code = "WORKER_CLAIM_EXPIRED_UNCERTAIN"
        row.error_summary = (
            "Worker claim expired before push outcome was recorded. "
            "Review and explicitly acknowledge duplicate risk before retrying."
        )
        row.claim_token = None
        row.completed_at = now
        row.updated_at = now
        recovered += 1
    if recovered:
        db.session.commit()
    return recovered


def _atomic_claim_push_delivery(delivery_id: int, worker_id: str, now: datetime) -> str | None:
    claim_token = secrets.token_hex(16)
    updated = PushDeliveryRecord.query.filter(
        PushDeliveryRecord.id == delivery_id,
        PushDeliveryRecord.delivery_status.in_((PUSH_STATUS_PENDING, PUSH_STATUS_RETRY)),
        or_(
            PushDeliveryRecord.next_retry_at.is_(None),
            PushDeliveryRecord.next_retry_at <= now,
        ),
    ).update(
        {
            PushDeliveryRecord.delivery_status: PUSH_STATUS_PROCESSING,
            PushDeliveryRecord.worker_id: worker_id[:120],
            PushDeliveryRecord.claim_token: claim_token,
            PushDeliveryRecord.claimed_at: now,
            PushDeliveryRecord.attempted_at: now,
            PushDeliveryRecord.attempt_count: PushDeliveryRecord.attempt_count + 1,
            PushDeliveryRecord.updated_at: now,
        },
        synchronize_session=False,
    )
    db.session.commit()
    return claim_token if updated == 1 else None


def _finalize_claimed_push_delivery(
    delivery_id: int,
    claim_token: str,
    updates: dict[str, Any],
) -> bool:
    updates = {**updates, "claim_token": None, "updated_at": utc_now()}
    updated = PushDeliveryRecord.query.filter(
        PushDeliveryRecord.id == delivery_id,
        PushDeliveryRecord.delivery_status == PUSH_STATUS_PROCESSING,
        PushDeliveryRecord.claim_token == claim_token,
    ).update(updates, synchronize_session=False)
    db.session.commit()
    return updated == 1


def _create_no_redirect_session():
    """Return a requests.Session subclass that forbids HTTP redirects for push delivery."""
    import requests

    class _NoRedirectSession(requests.Session):
        def send(self, request, **kwargs):
            kwargs["allow_redirects"] = False
            return super().send(request, **kwargs)

    return _NoRedirectSession()


def send_web_push_message(
    subscription_info: dict[str, Any],
    payload: dict[str, Any],
    *,
    vapid_private_key: str,
    vapid_subject: str,
    dns_resolver: Callable[[str], list[str]] | None = None,
) -> tuple[int, str]:
    """Send a standards-based VAPID Web Push message using `pywebpush`.

    Validates HTTPS + DNS-resolved IPs immediately before calling `pywebpush`
    and forces `allow_redirects=False` on the underlying `requests.Session`.

    Limitation: `pywebpush` delegates socket dialing to `requests`/`urllib3`,
    so strict kernel/socket-level IP pinning across the DNS-check-to-connect
    window requires OS/egress firewalling or an egress proxy in production.
    """
    endpoint = str((subscription_info or {}).get("endpoint") or "").strip()
    ok, _resolved_ips, dns_err = resolve_and_validate_push_endpoint(endpoint, resolver=dns_resolver)
    if not ok:
        raise PushAccessError(
            "ENDPOINT_SSRF_BLOCKED",
            dns_err or "Push endpoint blocked by SSRF/DNS validation.",
            status_code=400,
        )

    try:
        from pywebpush import WebPushException, webpush
    except ImportError as exc:
        raise PushConfigError(
            "PYWEBPUSH_MISSING",
            "pywebpush library is not installed; background Web Push delivery cannot execute.",
        ) from exc

    session = None
    try:
        session = _create_no_redirect_session()
    except ImportError:
        session = None

    try:
        kwargs: dict[str, Any] = {
            "subscription_info": subscription_info,
            "data": json.dumps(payload, separators=(",", ":")),
            "vapid_private_key": vapid_private_key,
            "vapid_claims": {"sub": vapid_subject},
            "ttl": 3600,
            "timeout": 10,
        }
        if session is not None:
            kwargs["requests_session"] = session
        resp = webpush(**kwargs)
        status_code = int(getattr(resp, "status_code", 201))
        if 300 <= status_code < 400:
            return status_code, "Push service redirect blocked"
        return status_code, "Accepted by push service"
    except WebPushException as exc:
        resp = getattr(exc, "response", None)
        status_code = int(resp.status_code) if resp is not None and getattr(resp, "status_code", None) else 0
        msg = redact_push_secrets(str(exc), max_len=300)
        return status_code or 502, msg
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def process_push_delivery_cycle(
    *,
    worker_id: str = "push-worker",
    sender_fn: Callable[..., tuple[int, str]] | None = None,
    reference_date_ist: date | None = None,
    stop_event: Any = None,
    dns_resolver: Callable[[str], list[str]] | None = None,
) -> dict[str, Any]:
    """Execute one bounded, crash-safe Web Push delivery cycle independent of Gmail."""
    summary: dict[str, Any] = {
        "status": "OK",
        "recovered_uncertain": 0,
        "enqueued": 0,
        "claimed": 0,
        "sent": 0,
        "retried": 0,
        "failed": 0,
        "expired": 0,
        "blocked": 0,
    }
    readiness = get_vapid_config_readiness()
    if sender_fn is None and not readiness["ready"]:
        summary["status"] = PUSH_CONN_NOT_CONFIGURED
        summary["reason"] = readiness["reason"]
        return summary
    if not readiness["encryption_configured"]:
        summary["status"] = PUSH_CONN_NOT_CONFIGURED
        summary["reason"] = "PUSH_ENCRYPTION_KEY is missing or invalid."
        return summary

    cfg = get_push_worker_config()
    summary["recovered_uncertain"] = recover_stale_push_deliveries(cfg["stale_claim_seconds"])

    today_ist = reference_date_ist or to_ist_now().date()
    enqueue_stats = enqueue_push_deliveries_for_active_reminders(reference_date_ist=today_ist)
    summary["enqueued"] = enqueue_stats["enqueued"]

    now = utc_now()
    candidates = (
        prevent_expired_record_access(PushDeliveryRecord.query, PushDeliveryRecord, reference=now)
        .filter(
            PushDeliveryRecord.delivery_status.in_((PUSH_STATUS_PENDING, PUSH_STATUS_RETRY)),
            or_(
                PushDeliveryRecord.next_retry_at.is_(None),
                PushDeliveryRecord.next_retry_at <= now,
            ),
        )
        .order_by(PushDeliveryRecord.created_at.asc())
        .limit(cfg["batch_size"])
        .all()
    )

    vapid_private = str(current_app.config.get("VAPID_PRIVATE_KEY") or "").strip()
    vapid_subject = str(current_app.config.get("VAPID_SUBJECT") or "").strip()
    dispatch_fn = sender_fn or send_web_push_message

    for rec in candidates:
        if stop_event is not None and stop_event.is_set():
            break
        claim_token = _atomic_claim_push_delivery(rec.id, worker_id, utc_now())
        if claim_token is None:
            continue
        summary["claimed"] += 1
        dispatch_started = False
        try:
            fresh = db.session.get(PushDeliveryRecord, rec.id)
            if fresh is None:
                continue

            # Re-validate workbook, asset, live expiry cycle, and owner eligibility right before send
            if fresh.workbook_id:
                wb = db.session.get(Workbook, fresh.workbook_id)
                if wb is None or not wb.is_active or wb.state != WorkbookState.ACTIVE.value or not is_record_accessible(wb):
                    _finalize_claimed_push_delivery(
                        fresh.id,
                        claim_token,
                        {
                            "delivery_status": PUSH_STATUS_BLOCKED,
                            "error_code": "WORKBOOK_INACTIVE_OR_EXPIRED",
                            "error_summary": "Workbook is no longer active or has expired.",
                            "completed_at": utc_now(),
                        },
                    )
                    summary["blocked"] += 1
                    continue

            if fresh.notification_type in ("DOMAIN_EXPIRY", "SSL_EXPIRY"):
                if not is_push_stage_eligible(fresh.notification_stage, today_ist):
                    _finalize_claimed_push_delivery(
                        fresh.id,
                        claim_token,
                        {
                            "delivery_status": PUSH_STATUS_BLOCKED,
                            "error_code": "STALE_STAGE_BLOCKED",
                            "error_summary": "Historical overdue reminder stage blocked from replay.",
                            "completed_at": utc_now(),
                        },
                    )
                    summary["blocked"] += 1
                    continue
                asset = db.session.get(Asset, fresh.asset_id) if fresh.asset_id else None
                if asset is None or not is_record_accessible(asset):
                    _finalize_claimed_push_delivery(
                        fresh.id,
                        claim_token,
                        {
                            "delivery_status": PUSH_STATUS_BLOCKED,
                            "error_code": "ASSET_UNAVAILABLE",
                            "error_summary": "Target asset is no longer accessible.",
                            "completed_at": utc_now(),
                        },
                    )
                    summary["blocked"] += 1
                    continue
                if not does_push_cycle_match_asset(
                    fresh.expiry_cycle,
                    fresh.notification_type,
                    asset.domain_expiry_date,
                    asset.ssl_expiry_date,
                ):
                    _finalize_claimed_push_delivery(
                        fresh.id,
                        claim_token,
                        {
                            "delivery_status": PUSH_STATUS_CANCELLED,
                            "error_code": "EXPIRY_CYCLE_CHANGED",
                            "error_summary": "Verified expiry cycle changed before push send.",
                            "completed_at": utc_now(),
                        },
                    )
                    summary["blocked"] += 1
                    continue
                asset_code = asset.asset_id
            else:
                asset_code = fresh.asset.asset_id if fresh.asset else None

            sub = db.session.get(PushSubscription, fresh.subscription_id)
            if sub is None:
                _finalize_claimed_push_delivery(
                    fresh.id,
                    claim_token,
                    {
                        "delivery_status": PUSH_STATUS_EXPIRED,
                        "error_code": "SUBSCRIPTION_REMOVED",
                        "error_summary": "Push subscription was removed before send.",
                        "completed_at": utc_now(),
                    },
                )
                summary["expired"] += 1
                continue

            eligible, block_reason = _check_subscription_eligibility(sub, asset_code=asset_code, reference_utc=utc_now())
            if not eligible:
                _finalize_claimed_push_delivery(
                    fresh.id,
                    claim_token,
                    {
                        "delivery_status": PUSH_STATUS_EXPIRED if block_reason == "SUBSCRIPTION_EXPIRED" else PUSH_STATUS_BLOCKED,
                        "error_code": block_reason or "RECIPIENT_INELIGIBLE",
                        "error_summary": f"Push blocked before send ({block_reason}).",
                        "completed_at": utc_now(),
                    },
                )
                if block_reason == "SUBSCRIPTION_EXPIRED":
                    sub.status = SUB_STATUS_EXPIRED
                    db.session.commit()
                    summary["expired"] += 1
                else:
                    summary["blocked"] += 1
                continue

            try:
                raw_endpoint = decrypt_push_secret(sub.encrypted_endpoint)
                raw_keys = json.loads(decrypt_push_secret(sub.encrypted_subscription_keys))
                subscription_info = {"endpoint": raw_endpoint, "keys": raw_keys}
            except PushConfigError as exc:
                _finalize_claimed_push_delivery(
                    fresh.id,
                    claim_token,
                    {
                        "delivery_status": PUSH_STATUS_FAILED,
                        "error_code": exc.code,
                        "error_summary": redact_push_secrets(str(exc)),
                        "completed_at": utc_now(),
                    },
                )
                summary["failed"] += 1
                continue

            # Pre-send SSRF & DNS resolution validation (also protects mocked senders)
            ep_ok, _resolved_ips, ep_err = resolve_and_validate_push_endpoint(
                raw_endpoint,
                resolver=dns_resolver,
            )
            if not ep_ok:
                _finalize_claimed_push_delivery(
                    fresh.id,
                    claim_token,
                    {
                        "delivery_status": PUSH_STATUS_BLOCKED,
                        "error_code": "ENDPOINT_SSRF_BLOCKED",
                        "error_summary": redact_push_secrets(ep_err or "Endpoint blocked by SSRF/DNS policy."),
                        "completed_at": utc_now(),
                    },
                )
                sub.last_error_code = "ENDPOINT_SSRF_BLOCKED"
                sub.last_error_summary = redact_push_secrets(ep_err or "Endpoint blocked by SSRF/DNS policy.")
                db.session.commit()
                summary["blocked"] += 1
                continue

            payload_dict = {
                "title": fresh.title,
                "body": fresh.body_preview,
                "url": fresh.target_url,
                "tag": f"{fresh.notification_type}:{fresh.asset_id or 'sys'}:{fresh.notification_stage}",
                "notification_type": fresh.notification_type,
                "notification_stage": fresh.notification_stage,
            }

            send_now = utc_now()
            dispatch_started = True
            try:
                status_code, detail = dispatch_fn(
                    subscription_info,
                    payload_dict,
                    vapid_private_key=vapid_private,
                    vapid_subject=vapid_subject,
                )
            except TimeoutError as exc:
                status_code, detail = None, f"Push request timed out: {redact_push_secrets(str(exc))}"
            except PushAccessError as exc:
                _finalize_claimed_push_delivery(
                    fresh.id,
                    claim_token,
                    {
                        "delivery_status": PUSH_STATUS_BLOCKED,
                        "error_code": exc.code,
                        "error_summary": redact_push_secrets(str(exc)),
                        "completed_at": utc_now(),
                    },
                )
                summary["blocked"] += 1
                continue
            except PushConfigError as exc:
                _finalize_claimed_push_delivery(
                    fresh.id,
                    claim_token,
                    {
                        "delivery_status": PUSH_STATUS_FAILED,
                        "error_code": exc.code,
                        "error_summary": redact_push_secrets(str(exc)),
                        "completed_at": utc_now(),
                    },
                )
                summary["failed"] += 1
                continue
            except Exception as exc:
                status_code, detail = None, redact_push_secrets(str(exc))

            sub.last_used_at = send_now
            if status_code is not None and 200 <= int(status_code) < 300:
                sub.last_success_at = send_now
                sub.last_error_code = None
                sub.last_error_summary = None
                db.session.commit()
                _finalize_claimed_push_delivery(
                    fresh.id,
                    claim_token,
                    {
                        "delivery_status": PUSH_STATUS_SENT,
                        "provider_status_code": int(status_code),
                        "uncertain_outcome": False,
                        "error_code": None,
                        "error_summary": None,
                        "next_retry_at": None,
                        "completed_at": utc_now(),
                    },
                )
                summary["sent"] += 1
                continue

            classification = classify_push_error(
                status_code,
                detail,
                attempt_count=fresh.attempt_count,
                max_attempts=fresh.max_attempts,
            )
            sub.last_error_code = classification["error_code"]
            sub.last_error_summary = classification["error_summary"]
            if classification["expire_subscription"]:
                sub.status = SUB_STATUS_EXPIRED
            db.session.commit()

            final_updates: dict[str, Any] = {
                "delivery_status": classification["delivery_status"],
                "provider_status_code": int(status_code) if status_code is not None else None,
                "error_code": classification["error_code"],
                "error_summary": classification["error_summary"],
            }
            if classification["retryable"]:
                delay_sec = compute_push_retry_backoff_seconds(
                    fresh.attempt_count,
                    base_seconds=cfg["base_backoff_seconds"],
                    max_seconds=cfg["max_backoff_seconds"],
                )
                final_updates["next_retry_at"] = utc_now() + timedelta(seconds=delay_sec)
                summary["retried"] += 1
            else:
                final_updates["next_retry_at"] = None
                final_updates["completed_at"] = utc_now()
                if classification["delivery_status"] == PUSH_STATUS_EXPIRED:
                    summary["expired"] += 1
                else:
                    summary["failed"] += 1
            _finalize_claimed_push_delivery(fresh.id, claim_token, final_updates)
        except BaseException:
            db.session.rollback()
            now_err = utc_now()
            if dispatch_started:
                _finalize_claimed_push_delivery(
                    rec.id,
                    claim_token,
                    {
                        "delivery_status": PUSH_STATUS_FAILED,
                        "uncertain_outcome": True,
                        "error_code": "WORKER_INTERRUPTED_UNCERTAIN",
                        "error_summary": (
                            "Worker interrupted after dispatch started. "
                            "Outcome is uncertain; acknowledge duplicate risk before retrying."
                        ),
                        "completed_at": now_err,
                    },
                )
            else:
                _finalize_claimed_push_delivery(
                    rec.id,
                    claim_token,
                    {
                        "delivery_status": PUSH_STATUS_RETRY,
                        "error_code": "WORKER_INTERRUPTED_BEFORE_SEND",
                        "error_summary": "Worker interrupted before push dispatch; safely returned to queue.",
                        "next_retry_at": now_err,
                    },
                )
            raise

    return summary


def get_push_delivery_counts(user: User | None = None, *, include_all: bool = False) -> dict[str, int]:
    counts = {
        PUSH_STATUS_PENDING: 0,
        PUSH_STATUS_PROCESSING: 0,
        PUSH_STATUS_RETRY: 0,
        PUSH_STATUS_SENT: 0,
        PUSH_STATUS_FAILED: 0,
        PUSH_STATUS_EXPIRED: 0,
        PUSH_STATUS_BLOCKED: 0,
        PUSH_STATUS_CANCELLED: 0,
    }
    q = prevent_expired_record_access(PushDeliveryRecord.query, PushDeliveryRecord)
    if user is not None and not (include_all and user.role in ADMIN_ROLES):
        q = q.filter(PushDeliveryRecord.user_id == user.id)
    for row in q.all():
        st = (row.delivery_status or PUSH_STATUS_PENDING).upper()
        counts[st] = counts.get(st, 0) + 1
    return counts


def list_push_deliveries(
    user: User,
    *,
    status_filter: str = "",
    limit: int = 100,
) -> list[PushDeliveryRecord]:
    q = prevent_expired_record_access(PushDeliveryRecord.query, PushDeliveryRecord)
    if user.role not in ADMIN_ROLES:
        q = q.filter(PushDeliveryRecord.user_id == user.id)
    if status_filter:
        q = q.filter(PushDeliveryRecord.delivery_status == status_filter.strip().upper())
    return q.order_by(desc(PushDeliveryRecord.updated_at)).limit(min(max(limit, 1), 250)).all()


def retry_push_delivery(
    user: User,
    delivery_id: int,
    *,
    acknowledge_duplicate_risk: bool = False,
) -> PushDeliveryRecord:
    if user.role not in ADMIN_ROLES:
        raise PushAccessError("FORBIDDEN", "Administrator privileges are required to retry push deliveries.", 403)
    rec = prevent_expired_record_access(PushDeliveryRecord.query, PushDeliveryRecord).filter(
        PushDeliveryRecord.id == delivery_id
    ).first()
    if rec is None:
        raise PushAccessError("DELIVERY_NOT_FOUND", f"Push delivery #{delivery_id} not found or expired.", 404)
    if rec.delivery_status not in ALLOWED_PUSH_RETRY_STATES:
        raise PushAccessError(
            "INVALID_STATE",
            f"Push delivery #{delivery_id} in state {rec.delivery_status} cannot be retried.",
            409,
        )
    if rec.uncertain_outcome and not acknowledge_duplicate_risk:
        raise PushAccessError(
            "UNCERTAIN_OUTCOME_ACK_REQUIRED",
            "Previous send attempt had an uncertain outcome. Confirm acknowledge_duplicate_risk=true to queue a manual retry.",
            409,
        )
    rec.delivery_status = PUSH_STATUS_RETRY
    rec.uncertain_outcome = False
    rec.next_retry_at = utc_now()
    rec.completed_at = None
    rec.error_code = None
    rec.error_summary = "Queued for manual retry by administrator."
    rec.updated_at = utc_now()
    record_audit_event(
        actor_email=user.email,
        action="PUSH_DELIVERY_MANUAL_RETRY",
        entity_type="push_delivery",
        entity_id=str(rec.id),
        status="SUCCESS",
        summary=f"Manual retry queued (ack_dup={acknowledge_duplicate_risk})",
        actor_id=user.id,
    )
    db.session.commit()
    return rec


def get_push_status_snapshot(
    user: User | None = None,
    *,
    include_admin_details: bool = False,
    request_url: str | None = None,
) -> dict[str, Any]:
    readiness = get_vapid_config_readiness(request_url=request_url)
    user_subs = list_user_subscriptions(user, include_all_for_admin=False) if user is not None else []
    active_user_subs = [s for s in user_subs if s.status == SUB_STATUS_ACTIVE and s.is_enabled]
    expired_user_subs = [s for s in user_subs if s.status == SUB_STATUS_EXPIRED]
    disabled_user_subs = [s for s in user_subs if s.status == SUB_STATUS_DISABLED or not s.is_enabled]
    denied_user_subs = [s for s in user_subs if s.permission_state == "DENIED"]

    last_success_dt = max(
        (s.last_success_at for s in user_subs if s.last_success_at is not None),
        default=None,
    )

    if not readiness["configured"] or not readiness["https_ok"]:
        overall_status = PUSH_CONN_NOT_CONFIGURED
    elif active_user_subs:
        overall_status = PUSH_CONN_CONNECTED
    elif denied_user_subs:
        overall_status = PUSH_CONN_PERMISSION_DENIED
    elif expired_user_subs:
        overall_status = PUSH_CONN_EXPIRED
    elif disabled_user_subs:
        overall_status = PUSH_CONN_DISABLED
    elif not readiness["pywebpush_installed"]:
        overall_status = PUSH_CONN_FAILED
    else:
        overall_status = PUSH_CONN_DISABLED

    counts = get_push_delivery_counts(user, include_all=include_admin_details)
    snap: dict[str, Any] = {
        "status": overall_status,
        "configured": readiness["configured"],
        "ready": readiness["ready"],
        "https_ok": readiness["https_ok"],
        "pywebpush_installed": readiness["pywebpush_installed"],
        "reason": readiness["reason"],
        "public_key": readiness["public_key"],
        "active_subscription_count": len(active_user_subs),
        "total_subscription_count": len(user_subs),
        "last_success_at": to_utc_iso(last_success_dt),
        "last_success_at_display": to_ist_display(last_success_dt),
        "counts": counts,
    }
    if include_admin_details:
        all_subs = prevent_expired_record_access(PushSubscription.query, PushSubscription).filter(
            PushSubscription.status == SUB_STATUS_ACTIVE,
            PushSubscription.is_enabled.is_(True),
        ).count()
        snap["total_active_subscriptions_all_users"] = all_subs
        snap["missing_env"] = readiness["missing_env"]
    return snap
