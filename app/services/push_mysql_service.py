"""Pure-PyMySQL Web Push (VAPID) + Firebase Cloud Messaging (FCM) service (Phase 4.7).

Zero SQLAlchemy imports. Reuses `push_notification_core.py` SSRF & privacy protections:
- Supports both browser VAPID Web Push and FCM registration tokens.
- Privacy-minimized payloads (event IDs & safe relative URLs only; zero secrets).
- Invalid-token / 404 / 410 / UNREGISTERED cleanup.
- Distinguishes provider acceptance (SENT) from device display.
- User-initiated browser permission only; zero auto-prompts.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import timedelta
from typing import Any, Callable

from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.notification_repository import (
    NotificationRepository,
    serialize_push_delivery_safe,
    serialize_subscription_safe,
    serialize_user_preferences,
)
from app.services.firebase_core import get_firebase_config_readiness
from app.services.push_notification_core import (
    ALLOWED_PUSH_RETRY_STATES,
    PUSH_STATUS_EXPIRED,
    PUSH_STATUS_FAILED,
    PUSH_STATUS_RETRY,
    PUSH_STATUS_SENT,
    classify_push_error,
    compute_push_retry_backoff_seconds,
    is_https_url,
    redact_push_secrets,
    sanitize_display_label,
    validate_safe_relative_url,
    validate_subscription_payload,
    validate_vapid_subject,
)
from app.utils.time_utils import ensure_utc, utc_now

logger = logging.getLogger(__name__)


class PushMySQLError(Exception):
    def __init__(self, message: str, status_code: int = 400, code: str = "PUSH_ERROR") -> None:
        super().__init__(redact_push_secrets(message))
        self.status_code = status_code
        self.code = code


def _encrypt_text(plaintext: str, config: dict[str, Any]) -> str:
    key = str(config.get("PUSH_SUBSCRIPTION_ENCRYPTION_KEY", "") or "").strip()
    if not key:
        raise PushMySQLError(
            "PUSH_SUBSCRIPTION_ENCRYPTION_KEY is not configured. Refusing to store push credentials in plaintext.",
            503,
            "ENCRYPTION_NOT_CONFIGURED",
        )
    try:
        from cryptography.fernet import Fernet

        return Fernet(key.encode("utf-8")).encrypt(plaintext.encode("utf-8")).decode("ascii")
    except ImportError as exc:
        raise PushMySQLError("The 'cryptography' package is required.", 503, "ENCRYPTION_LIBRARY_MISSING") from exc
    except Exception as exc:
        raise PushMySQLError("Invalid PUSH_SUBSCRIPTION_ENCRYPTION_KEY.", 503, "ENCRYPTION_KEY_INVALID") from exc


def get_vapid_config_readiness_mysql(config: dict[str, Any], *, request_url: str | None = None) -> dict[str, Any]:
    pub = str(config.get("VAPID_PUBLIC_KEY", "") or "").strip()
    priv = bool(str(config.get("VAPID_PRIVATE_KEY", "") or "").strip())
    subj = str(config.get("VAPID_SUBJECT", "") or "").strip()
    subj_ok, subj_err = validate_vapid_subject(subj) if subj else (False, "VAPID_SUBJECT missing.")
    enc_ok = bool(str(config.get("PUSH_SUBSCRIPTION_ENCRYPTION_KEY", "") or "").strip())
    try:
        import pywebpush  # noqa: F401

        pywebpush_installed = True
    except ImportError:
        pywebpush_installed = False

    https_ok = True if not request_url else is_https_url(request_url, allow_localhost_http=True)
    configured = bool(pub and priv and subj_ok and enc_ok)
    ready = bool(configured and https_ok and pywebpush_installed)
    reason = None
    if not configured:
        reason = subj_err or "VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY, VAPID_SUBJECT, or PUSH_SUBSCRIPTION_ENCRYPTION_KEY is missing."
    elif not https_ok:
        reason = "Web Push requires HTTPS (or localhost during local development)."
    elif not pywebpush_installed:
        reason = "pywebpush package is not installed in this environment."

    fb = get_firebase_config_readiness(config)
    return {
        "configured": configured,
        "ready": ready,
        "https_ok": https_ok,
        "pywebpush_installed": pywebpush_installed,
        "public_key": pub if configured else None,
        "reason": reason,
        "fcm_configured": fb["fcm_configured"],
        "status": "CONFIGURED" if configured else "NOT_CONFIGURED",
    }


def get_push_status_snapshot_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    user: Any | None = None,
    include_admin_details: bool = False,
    request_url: str | None = None,
) -> dict[str, Any]:
    readiness = get_vapid_config_readiness_mysql(config, request_url=request_url)
    repo = NotificationRepository(pool=pool)
    uid = int(user.id) if user is not None else None
    subs = repo.list_subscriptions(user_id=uid, include_all=include_admin_details)
    counts = repo.count_deliveries_by_status(user_id=uid, include_all=include_admin_details)
    return {
        "status": "CONNECTED" if readiness["ready"] else ("CONFIGURED" if readiness["configured"] else "NOT_CONFIGURED"),
        "configured": readiness["configured"],
        "ready": readiness["ready"],
        "fcm_configured": readiness["fcm_configured"],
        "reason": readiness["reason"],
        "active_subscriptions": sum(1 for s in subs if s.get("status") == "ACTIVE" and s.get("is_enabled")),
        "web_push_subscriptions": sum(1 for s in subs if (s.get("channel") or "WEB_PUSH") == "WEB_PUSH"),
        "fcm_subscriptions": sum(1 for s in subs if s.get("channel") == "FCM"),
        "counts": counts,
        "delivery_guarantee_note": "Provider acceptance confirms dispatch; it does not guarantee device display.",
    }


def register_web_push_subscription_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    user: Any,
    payload: Any,
    user_agent: str | None = None,
) -> tuple[dict[str, Any], bool]:
    validated, err = validate_subscription_payload(payload)
    if err or validated is None:
        raise PushMySQLError(err or "Invalid push subscription payload.", 400, "INVALID_SUBSCRIPTION")
    enc_endpoint = _encrypt_text(validated["endpoint"], config)
    enc_keys = _encrypt_text(json.dumps({"p256dh": validated["p256dh"], "auth": validated["auth"]}), config)
    now = utc_now()
    ret_exp = now + timedelta(days=min(max(int(config.get("RETENTION_DAYS", 10)), 1), 10))
    owner_exp = ensure_utc(getattr(user, "expires_at", None))
    if owner_exp is not None and owner_exp < ret_exp:
        ret_exp = owner_exp

    try:
        row, created = NotificationRepository(pool=pool).upsert_web_push_subscription(
            user_id=int(user.id),
            endpoint_hash=validated["endpoint_hash"],
            encrypted_endpoint=enc_endpoint,
            encrypted_subscription_keys=enc_keys,
            device_label=validated["device_label"],
            browser_name=validated["browser_name"],
            platform_label=validated["platform_label"],
            user_agent_summary=(user_agent or "")[:255] or None,
            permission_state=validated["permission_state"],
            is_enabled=validated["is_enabled"],
            subscription_expires_at=validated["expiration_dt"],
            expires_at=ret_exp,
            now=now,
        )
    except PermissionError as exc:
        raise PushMySQLError(str(exc), 403, "OWNERSHIP_CONFLICT") from exc
    return serialize_subscription_safe(row), created


def register_fcm_token_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    user: Any,
    payload: Any,
) -> tuple[dict[str, Any], bool]:
    if not isinstance(payload, dict):
        raise PushMySQLError("Request body must be a JSON object.", 400, "INVALID_BODY")
    extra = sorted(set(payload.keys()) - {"fcm_token", "device_label", "browser_name", "platform_label"})
    if extra:
        raise PushMySQLError(f"Unexpected field(s) rejected: {', '.join(extra)}.", 400, "UNEXPECTED_FIELD")
    raw_token = str(payload.get("fcm_token") or "").strip()
    if len(raw_token) < 32 or len(raw_token) > 4096:
        raise PushMySQLError("Invalid FCM registration token.", 400, "INVALID_FCM_TOKEN")
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    enc_token = _encrypt_text(raw_token, config)
    now = utc_now()
    ret_exp = now + timedelta(days=min(max(int(config.get("RETENTION_DAYS", 10)), 1), 10))
    owner_exp = ensure_utc(getattr(user, "expires_at", None))
    if owner_exp is not None and owner_exp < ret_exp:
        ret_exp = owner_exp

    try:
        row, created = NotificationRepository(pool=pool).upsert_fcm_token_subscription(
            user_id=int(user.id),
            token_hash=token_hash,
            encrypted_fcm_token=enc_token,
            device_label=sanitize_display_label(payload.get("device_label"), default="FCM Device", max_len=120),
            browser_name=sanitize_display_label(payload.get("browser_name"), default="Web/Mobile", max_len=64),
            platform_label=sanitize_display_label(payload.get("platform_label"), default="Unknown Platform", max_len=64),
            expires_at=ret_exp,
            now=now,
        )
    except PermissionError as exc:
        raise PushMySQLError(str(exc), 403, "OWNERSHIP_CONFLICT") from exc
    return serialize_subscription_safe(row), created


def update_user_preferences_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    user: Any,
    payload: Any,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise PushMySQLError("Request body must be a JSON object.", 400, "INVALID_BODY")
    allowed = {"email_enabled", "web_push_enabled", "fcm_enabled", "in_app_enabled", "event_preferences"}
    extra = sorted(set(payload.keys()) - allowed)
    if extra:
        raise PushMySQLError(f"Unexpected field(s) rejected: {', '.join(extra)}.", 400, "UNEXPECTED_FIELD")

    repo = NotificationRepository(pool=pool)
    current = serialize_user_preferences(repo.get_user_preferences(int(user.id)), user_id=int(user.id))
    for k in ("email_enabled", "web_push_enabled", "fcm_enabled", "in_app_enabled"):
        if k in payload:
            if not isinstance(payload[k], bool):
                raise PushMySQLError(f"{k} must be a boolean.", 400, "INVALID_FIELD")
            current[k] = payload[k]
    if "event_preferences" in payload:
        if not isinstance(payload["event_preferences"], dict):
            raise PushMySQLError("event_preferences must be a JSON object.", 400, "INVALID_FIELD")
        current["event_preferences"] = {
            str(k)[:64]: bool(v) for k, v in payload["event_preferences"].items()
        }

    now = utc_now()
    ret_exp = now + timedelta(days=min(max(int(config.get("RETENTION_DAYS", 10)), 1), 10))
    row = repo.upsert_user_preferences(
        user_id=int(user.id),
        email_enabled=current["email_enabled"],
        web_push_enabled=current["web_push_enabled"],
        fcm_enabled=current["fcm_enabled"],
        in_app_enabled=current["in_app_enabled"],
        event_preferences=current["event_preferences"],
        expires_at=ret_exp,
        now=now,
    )
    return serialize_user_preferences(row, user_id=int(user.id))


def build_privacy_minimized_push_payload(
    *,
    event_id: str,
    notification_type: str,
    target_url: str = "/notifications",
) -> dict[str, str]:
    """Never place confidential renewal details, messages, or secrets in push payloads."""
    ntype = str(notification_type or "MONITORING_STATUS").strip().upper()
    return {
        "title": "Renewal Intelligence Update",
        "body": "Open your authorized dashboard to view this update.",
        "event_id": str(event_id)[:80],
        "notification_type": ntype[:64],
        "url": validate_safe_relative_url(target_url),
    }


def process_push_delivery_cycle_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    worker_id: str = "notification-worker",
    batch_size: int = 12,
    web_push_sender: Callable[[dict[str, Any], dict[str, Any]], int] | None = None,
    fcm_sender: Callable[[dict[str, Any], dict[str, Any]], str] | None = None,
) -> dict[str, Any]:
    """Dispatch queued Web Push & FCM deliveries with retry/backoff and invalid-token cleanup."""
    summary = {"claimed": 0, "sent": 0, "retried": 0, "expired": 0, "failed": 0, "status": "OK"}
    repo = NotificationRepository(pool=pool)

    for _ in range(max(1, min(int(batch_size), 50))):
        rec = repo.claim_next_delivery(worker_id=worker_id)
        if rec is None:
            break
        summary["claimed"] += 1
        claim_token = str(rec.get("claim_token") or "")
        sub_id = int(rec["subscription_id"])
        sub = repo.get_subscription_by_id(sub_id)
        if sub is None or sub.get("status") != "ACTIVE" or not sub.get("is_enabled"):
            repo.mark_delivery_outcome(
                delivery_id=int(rec["id"]),
                claim_token=claim_token,
                status=PUSH_STATUS_EXPIRED,
                error_code="SUBSCRIPTION_INACTIVE",
                error_summary="Subscription expired or disabled before dispatch.",
            )
            summary["expired"] += 1
            continue

        channel = str(rec.get("channel") or sub.get("channel") or "WEB_PUSH").upper()
        attempt = int(rec.get("attempt_count") or 1)
        max_att = int(rec.get("max_attempts") or 4)
        min_payload = build_privacy_minimized_push_payload(
            event_id=str(rec.get("event_key") or rec.get("id")),
            notification_type=str(rec.get("notification_type") or "SYSTEM"),
            target_url=str(rec.get("target_url") or "/notifications"),
        )
        try:
            if channel == "FCM":
                if fcm_sender is None:
                    raise PushMySQLError("FCM sender is not configured in this environment.", 503, "FCM_NOT_CONFIGURED")
                msg_id = fcm_sender(sub, min_payload)
                repo.mark_delivery_outcome(
                    delivery_id=int(rec["id"]),
                    claim_token=claim_token,
                    status=PUSH_STATUS_SENT,
                    provider_status_code=200,
                    provider_message_id=str(msg_id),
                )
            else:
                if web_push_sender is None:
                    raise PushMySQLError("Web Push sender is not configured in this environment.", 503, "VAPID_NOT_CONFIGURED")
                status_code = int(web_push_sender(sub, min_payload))
                if status_code not in (200, 201, 202, 204):
                    raise PushMySQLError(f"Web Push provider returned HTTP {status_code}.", status_code, f"HTTP_{status_code}")
                repo.mark_delivery_outcome(
                    delivery_id=int(rec["id"]),
                    claim_token=claim_token,
                    status=PUSH_STATUS_SENT,
                    provider_status_code=status_code,
                )
            summary["sent"] += 1
        except Exception as exc:
            err_msg = redact_push_secrets(str(exc), max_len=400)
            status_code = getattr(exc, "status_code", None)
            if "UNREGISTERED" in err_msg.upper() or status_code in (404, 410):
                repo.mark_subscription_expired(sub_id, error_code="TOKEN_INVALID", error_summary=err_msg)
                repo.mark_delivery_outcome(
                    delivery_id=int(rec["id"]),
                    claim_token=claim_token,
                    status=PUSH_STATUS_EXPIRED,
                    provider_status_code=status_code,
                    error_code="TOKEN_INVALID",
                    error_summary=err_msg,
                )
                summary["expired"] += 1
            else:
                outcome = classify_push_error(status_code, err_msg, attempt_count=attempt, max_attempts=max_att)
                if outcome["retryable"]:
                    delay = compute_push_retry_backoff_seconds(attempt)
                    repo.mark_delivery_outcome(
                        delivery_id=int(rec["id"]),
                        claim_token=claim_token,
                        status=PUSH_STATUS_RETRY,
                        provider_status_code=status_code,
                        error_code=outcome["error_code"],
                        error_summary=outcome["error_summary"],
                        next_retry_at=utc_now() + timedelta(seconds=delay),
                    )
                    summary["retried"] += 1
                else:
                    repo.mark_delivery_outcome(
                        delivery_id=int(rec["id"]),
                        claim_token=claim_token,
                        status=PUSH_STATUS_FAILED,
                        provider_status_code=status_code,
                        error_code=outcome["error_code"],
                        error_summary=outcome["error_summary"],
                    )
                    summary["failed"] += 1
    return summary


def retry_push_delivery_mysql(
    *,
    pool: Any,
    admin_user: Any,
    delivery_id: int,
    acknowledge_duplicate_risk: bool = False,
) -> dict[str, Any]:
    repo = NotificationRepository(pool=pool)
    row = repo.get_delivery_by_id(delivery_id)
    if row is None:
        raise PushMySQLError("Push delivery record not found or expired.", 404, "NOT_FOUND")
    if row.get("uncertain_outcome") and not acknowledge_duplicate_risk:
        raise PushMySQLError("Confirm duplicate risk acknowledgement before retrying.", 409, "DUPLICATE_RISK_ACK_REQUIRED")
    if str(row.get("delivery_status")) not in ALLOWED_PUSH_RETRY_STATES:
        raise PushMySQLError("Only FAILED or RETRY push deliveries may be manually retried.", 409, "INVALID_STATE")
    repo.reset_delivery_for_retry(delivery_id)
    AuditLogRepository(pool=pool).record_event(
        actor_identity=str(admin_user.email),
        actor_id=int(admin_user.id),
        action="PUSH_DELIVERY_MANUAL_RETRY",
        target_type="push_delivery",
        target_id=str(delivery_id),
        status="SUCCESS",
        summary=f"ack_dup={acknowledge_duplicate_risk}",
    )
    return serialize_push_delivery_safe(repo.get_delivery_by_id(delivery_id) or row)
