"""Pure-PyMySQL Gmail API OAuth 2.0, token encryption, delivery & polling service (Phase 4.5).

Zero SQLAlchemy imports. Reuses `email_notification_core.py` for strict scope enforcement:
- Minimum scope by default: `gmail.send`
- Explicit opt-in reconnect for `gmail.readonly`
- Fernet authenticated encryption for tokens at rest (fails closed if key missing)
- Single-use SHA-256-hashed OAuth CSRF state tokens
- Strict attachment size/extension filtering on incoming polling (never executes or downloads binaries)
- Honest statuses: NOT_CONFIGURED, CONFIGURED, CONNECTED, DISCONNECTED, REVOKED, ERROR, LAST_SYNC_FAILED
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
from datetime import datetime, timedelta
from typing import Any, Callable
from urllib import parse as urllib_parse, request as urllib_request

from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.gmail_repository import GmailRepository, serialize_email_delivery_safe
from app.repositories.monitoring_repository import MonitoringRepository
from app.services.email_notification_core import (
    CLASS_FAILED,
    CLASS_OAUTH_REVOKED,
    CLASS_RETRY,
    CLASS_UNCERTAIN,
    DEFAULT_EMAIL_LEASE_KEY,
    DEFAULT_GMAIL_CONNECTION_KEY,
    DEFAULT_GMAIL_SCOPES,
    DELIVERY_BLOCKED,
    DELIVERY_FAILED,
    DELIVERY_RETRY,
    DELIVERY_SENT,
    GMAIL_READONLY_SCOPE,
    GMAIL_STATUS_CONNECTED,
    GMAIL_STATUS_DISCONNECTED,
    GMAIL_STATUS_ERROR,
    GMAIL_STATUS_NOT_CONFIGURED,
    GMAIL_STATUS_REVOKED,
    INCOMING_GMAIL_SCOPES,
    classify_gmail_error,
    compute_retry_backoff_seconds,
    has_incoming_read_scope,
    hash_oauth_state,
    redact_secrets,
    validate_granted_scopes,
    validate_oauth_state_record,
    validate_redirect_uri,
)
from app.services.renewal_agent_core import (
    extract_sender_email,
    strip_quoted_reply_and_sanitize,
)
from app.utils.time_utils import ensure_utc, to_ist_display, utc_now

logger = logging.getLogger(__name__)

_GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
_GOOGLE_REVOKE_URI = "https://oauth2.googleapis.com/revoke"

ALLOWED_ATTACHMENT_EXTS: frozenset[str] = frozenset({".pdf", ".txt", ".csv", ".png", ".jpg", ".jpeg"})
ALLOWED_ATTACHMENT_MIMES: frozenset[str] = frozenset(
    {"application/pdf", "text/plain", "text/csv", "image/png", "image/jpeg"}
)
DANGEROUS_ATTACHMENT_EXTS: frozenset[str] = frozenset(
    {".exe", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".msi", ".scr", ".sh", ".jar", ".zip", ".html", ".htm", ".svg"}
)


class GmailMySQLError(Exception):
    def __init__(self, message: str, status_code: int = 400, code: str = "GMAIL_OAUTH_ERROR") -> None:
        super().__init__(redact_secrets(message))
        self.status_code = status_code
        self.code = code


def _get_fernet(config: dict[str, Any]):
    key = str(config.get("GMAIL_TOKEN_ENCRYPTION_KEY", "") or "").strip()
    if not key:
        raise GmailMySQLError(
            "GMAIL_TOKEN_ENCRYPTION_KEY is not configured. Refusing to store OAuth tokens in plaintext.",
            503,
            "ENCRYPTION_NOT_CONFIGURED",
        )
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise GmailMySQLError(
            "The 'cryptography' package is required for authenticated token encryption.",
            503,
            "ENCRYPTION_LIBRARY_MISSING",
        ) from exc
    try:
        return Fernet(key.encode("utf-8"))
    except Exception as exc:
        raise GmailMySQLError(
            "GMAIL_TOKEN_ENCRYPTION_KEY is invalid. Expected a valid Fernet key.",
            503,
            "ENCRYPTION_KEY_INVALID",
        ) from exc


def encrypt_credentials_mysql(payload: dict[str, Any], config: dict[str, Any]) -> str:
    fernet = _get_fernet(config)
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return fernet.encrypt(raw).decode("ascii")


def decrypt_credentials_mysql(ciphertext: str | None, config: dict[str, Any]) -> dict[str, Any]:
    if not ciphertext:
        raise GmailMySQLError("No encrypted Gmail credentials are stored.", 401, "NO_CREDENTIALS")
    fernet = _get_fernet(config)
    try:
        data = json.loads(fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Credentials payload must be a JSON object.")
        return data
    except GmailMySQLError:
        raise
    except Exception as exc:
        raise GmailMySQLError(
            "Stored Gmail credentials could not be decrypted. Please reconnect Gmail.",
            401,
            "CREDENTIALS_DECRYPT_FAILED",
        ) from exc


def get_gmail_config_readiness(config: dict[str, Any]) -> dict[str, Any]:
    client_id = bool(str(config.get("GMAIL_OAUTH_CLIENT_ID", "") or "").strip())
    client_secret = bool(str(config.get("GMAIL_OAUTH_CLIENT_SECRET", "") or "").strip())
    redirect_uri = str(config.get("GMAIL_OAUTH_REDIRECT_URI", "") or "").strip()
    redirect_ok, _ = validate_redirect_uri(redirect_uri) if redirect_uri else (False, "MISSING")

    encryption_ok = False
    try:
        _get_fernet(config)
        encryption_ok = True
    except GmailMySQLError:
        encryption_ok = False

    missing: list[str] = []
    if not client_id:
        missing.append("GMAIL_OAUTH_CLIENT_ID")
    if not client_secret:
        missing.append("GMAIL_OAUTH_CLIENT_SECRET")
    if not redirect_ok:
        missing.append("GMAIL_OAUTH_REDIRECT_URI")
    if not encryption_ok:
        missing.append("GMAIL_TOKEN_ENCRYPTION_KEY")

    return {
        "oauth_configured": bool(client_id and client_secret and redirect_ok and encryption_ok),
        "client_id_set": client_id,
        "client_secret_set": client_secret,
        "redirect_uri_valid": redirect_ok,
        "encryption_ready": encryption_ok,
        "missing_keys": missing,
        "scopes": list(DEFAULT_GMAIL_SCOPES),
        "polling_interval_seconds": int(config.get("GMAIL_POLL_INTERVAL_SECONDS", 300) or 300),
        "attachment_max_bytes": int(config.get("GMAIL_ATTACHMENT_MAX_BYTES", 5 * 1024 * 1024) or 5 * 1024 * 1024),
    }


def _is_row_active(row: dict[str, Any] | None, now: datetime | None = None) -> bool:
    if row is None:
        return False
    if row.get("retention_status") != "ACTIVE" or row.get("scheduled_deletion_status") == "DELETED":
        return False
    exp = ensure_utc(row.get("expires_at"))
    ref = ensure_utc(now) or utc_now()
    return exp is not None and exp > ref


def get_gmail_status_snapshot_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    include_admin_details: bool = False,
) -> dict[str, Any]:
    readiness = get_gmail_config_readiness(config)
    repo = GmailRepository(pool=pool)
    row = repo.get_integration(DEFAULT_GMAIL_CONNECTION_KEY)
    now = utc_now()
    active = row if _is_row_active(row, now) else None

    if active is None:
        status = GMAIL_STATUS_NOT_CONFIGURED if not readiness["oauth_configured"] else GMAIL_STATUS_DISCONNECTED
        snap: dict[str, Any] = {
            "status": status,
            "oauth_configured": readiness["oauth_configured"],
            "email_delivery_enabled": False,
            "incoming_reply_enabled": False,
            "incoming_read_scope_granted": False,
            "connected_email": None,
            "granted_scopes": list(DEFAULT_GMAIL_SCOPES),
            "connected_at_display": None,
            "last_checked_at_display": None,
            "last_sent_at_display": None,
            "last_incoming_poll_at_display": None,
            "last_sync_status": None,
            "sync_state": None,
            "last_error_code": None,
            "last_error_summary": None,
            "last_incoming_error_code": None,
            "last_incoming_error_summary": None,
        }
    else:
        raw_status = str(active.get("status") or GMAIL_STATUS_DISCONNECTED).upper()
        if raw_status == GMAIL_STATUS_CONNECTED and not active.get("encrypted_credentials"):
            raw_status = GMAIL_STATUS_DISCONNECTED
        scopes = [s for s in str(active.get("granted_scopes") or "").split() if s]
        read_granted = bool(active.get("incoming_read_scope_granted")) or has_incoming_read_scope(scopes)
        if active.get("last_sync_status") == "LAST_SYNC_FAILED" and raw_status == GMAIL_STATUS_CONNECTED:
            sync_status = "LAST_SYNC_FAILED"
        else:
            sync_status = active.get("last_sync_status") or "NONE"
        snap = {
            "status": raw_status,
            "oauth_configured": readiness["oauth_configured"],
            "email_delivery_enabled": bool(active.get("email_delivery_enabled")) and raw_status == GMAIL_STATUS_CONNECTED,
            "incoming_reply_enabled": (
                bool(active.get("incoming_reply_enabled"))
                and read_granted
                and raw_status == GMAIL_STATUS_CONNECTED
            ),
            "incoming_read_scope_granted": read_granted and raw_status == GMAIL_STATUS_CONNECTED,
            "connected_email": active.get("connected_email") if include_admin_details else None,
            "granted_scopes": scopes or list(DEFAULT_GMAIL_SCOPES),
            "connected_at_display": to_ist_display(active.get("connected_at")) if include_admin_details and active.get("connected_at") else None,
            "last_checked_at_display": to_ist_display(active.get("last_checked_at")) if include_admin_details and active.get("last_checked_at") else None,
            "last_sent_at_display": to_ist_display(active.get("last_sent_at")) if active.get("last_sent_at") else None,
            "last_incoming_poll_at_display": to_ist_display(active.get("last_incoming_poll_at")) if active.get("last_incoming_poll_at") else None,
            "last_sync_status": sync_status,
            "sync_state": active.get("sync_state") or "IDLE",
            "last_error_code": active.get("last_error_code") if include_admin_details else None,
            "last_error_summary": active.get("last_error_summary") if include_admin_details else None,
            "last_incoming_error_code": active.get("last_incoming_error_code") if include_admin_details else None,
            "last_incoming_error_summary": active.get("last_incoming_error_summary") if include_admin_details else None,
        }

    if include_admin_details:
        snap["config_readiness"] = readiness
    snap["inbox_delivery_guarantee_note"] = (
        "Gmail API acceptance (SENT) confirms Google accepted the message for relay; "
        "it does not guarantee recipient inbox placement."
    )
    return snap


def get_email_worker_status_snapshot_mysql(*, pool: Any) -> dict[str, Any]:
    now = utc_now()
    lease = MonitoringRepository(pool=pool).get_lease(DEFAULT_EMAIL_LEASE_KEY)
    if not lease:
        return {"state": "STOPPED", "worker_id": None, "lease_live": False, "last_error": None}
    exp = ensure_utc(lease.get("lease_expires_at"))
    state = str(lease.get("worker_state") or "STOPPED")
    live = bool(state == "RUNNING" and exp is not None and exp > now)
    return {
        "state": state if live else ("STALE" if state == "RUNNING" else state),
        "worker_id": lease.get("worker_id"),
        "lease_live": live,
        "last_heartbeat_display": to_ist_display(lease.get("heartbeat_at")) if lease.get("heartbeat_at") else None,
        "last_error": redact_secrets(lease.get("last_error"), 240) if lease.get("last_error") else None,
    }


def initiate_oauth_flow_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    admin_user: Any,
    include_incoming_read: bool = False,
    auth_url_builder: Callable[..., str] | None = None,
) -> dict[str, Any]:
    readiness = get_gmail_config_readiness(config)
    if not readiness["oauth_configured"]:
        missing = ", ".join(readiness["missing_keys"])
        raise GmailMySQLError(f"Gmail OAuth is not fully configured. Missing/invalid: {missing}.", 503, "OAUTH_NOT_CONFIGURED")

    redirect_uri = str(config.get("GMAIL_OAUTH_REDIRECT_URI", "")).strip()
    ok_uri, uri_err = validate_redirect_uri(redirect_uri)
    if not ok_uri:
        raise GmailMySQLError(uri_err, 503, "INVALID_REDIRECT_URI")

    requested_scopes = list(INCOMING_GMAIL_SCOPES) if include_incoming_read else list(DEFAULT_GMAIL_SCOPES)
    raw_state = secrets.token_urlsafe(32)
    now = utc_now()
    ttl = int(config.get("GMAIL_OAUTH_STATE_TTL_SECONDS", 600))
    state_exp = now + timedelta(seconds=ttl)
    retention_exp = now + timedelta(days=min(max(int(config.get("RETENTION_DAYS", 10)), 1), 10))
    owner_exp = ensure_utc(getattr(admin_user, "expires_at", None))
    if owner_exp is not None and owner_exp < retention_exp:
        retention_exp = owner_exp

    GmailRepository(pool=pool).create_oauth_state(
        state_hash=hash_oauth_state(raw_state),
        initiated_by_user_id=int(admin_user.id),
        redirect_uri=redirect_uri,
        requested_scopes=" ".join(requested_scopes),
        state_expires_at=state_exp,
        expires_at=retention_exp,
        now=now,
    )
    AuditLogRepository(pool=pool).record_event(
        actor_identity=str(admin_user.email),
        actor_id=int(admin_user.id),
        action="GMAIL_OAUTH_INITIATED",
        target_type="gmail_integration",
        target_id=DEFAULT_GMAIL_CONNECTION_KEY,
        status="SUCCESS",
        summary=f"Initiated OAuth flow ({'gmail.send+gmail.readonly' if include_incoming_read else 'gmail.send'}).",
    )

    if auth_url_builder is not None:
        auth_url = auth_url_builder(redirect_uri=redirect_uri, scopes=requested_scopes, state=raw_state)
    else:
        try:
            from google_auth_oauthlib.flow import Flow
        except ImportError as exc:
            raise GmailMySQLError("google-auth-oauthlib is not installed in this environment.", 503, "OAUTH_LIBRARY_MISSING") from exc
        flow = Flow.from_client_config(
            {
                "web": {
                    "client_id": str(config["GMAIL_OAUTH_CLIENT_ID"]).strip(),
                    "client_secret": str(config["GMAIL_OAUTH_CLIENT_SECRET"]).strip(),
                    "auth_uri": _GOOGLE_AUTH_URI,
                    "token_uri": _GOOGLE_TOKEN_URI,
                    "redirect_uris": [redirect_uri],
                }
            },
            scopes=requested_scopes,
            state=raw_state,
        )
        flow.redirect_uri = redirect_uri
        auth_url, _ = flow.authorization_url(access_type="offline", include_granted_scopes="false", prompt="consent")

    return {
        "authorization_url": auth_url,
        "requested_scopes": requested_scopes,
        "expires_at_display": to_ist_display(state_exp),
    }


def handle_oauth_callback_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    admin_user: Any,
    raw_state: str | None,
    code: str | None,
    error: str | None,
    granted_scopes: list[str] | None = None,
    callback_url: str | None = None,
    token_exchanger: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    now = utc_now()
    if not raw_state:
        raise GmailMySQLError("Missing OAuth state parameter.", 400, "INVALID_OAUTH_STATE")
    repo = GmailRepository(pool=pool)
    state_row = repo.get_oauth_state_by_hash(hash_oauth_state(raw_state))
    if state_row is None:
        AuditLogRepository(pool=pool).record_event(
            actor_identity=str(getattr(admin_user, "email", "unknown")),
            actor_id=getattr(admin_user, "id", None),
            action="GMAIL_OAUTH_CALLBACK_REJECTED",
            target_type="gmail_integration",
            target_id=DEFAULT_GMAIL_CONNECTION_KEY,
            status="DENIED",
            summary="Unknown OAuth state token rejected.",
        )
        raise GmailMySQLError("Invalid or expired OAuth state parameter.", 400, "INVALID_OAUTH_STATE")

    ok_state, state_err = validate_oauth_state_record(
        raw_state=raw_state,
        stored_hash=state_row.get("state_hash"),
        state_expires_at=state_row.get("state_expires_at"),
        used_at=state_row.get("used_at"),
        initiated_by_user_id=state_row.get("initiated_by_user_id"),
        current_user_id=getattr(admin_user, "id", None),
        now_utc=now,
    )
    if not ok_state:
        raise GmailMySQLError(f"OAuth state validation failed ({state_err}).", 400, state_err)
    if not repo.consume_oauth_state(int(state_row["id"]), now=now):
        raise GmailMySQLError("OAuth state has already been consumed.", 400, "OAUTH_STATE_ALREADY_USED")

    if error:
        safe_err = redact_secrets(error, 120)
        raise GmailMySQLError(f"Google OAuth authorization was not completed ({safe_err}).", 400, "OAUTH_ERROR")
    if not code or not str(code).strip():
        raise GmailMySQLError("Missing OAuth authorization code.", 400, "MISSING_AUTH_CODE")

    configured_redirect = str(config.get("GMAIL_OAUTH_REDIRECT_URI", "")).strip()
    ok_uri, uri_err = validate_redirect_uri(state_row.get("redirect_uri"), configured_redirect)
    if not ok_uri:
        raise GmailMySQLError(uri_err, 400, "INVALID_REDIRECT_URI")

    allow_read = GMAIL_READONLY_SCOPE in set(str(state_row.get("requested_scopes") or "").split())
    if granted_scopes:
        ok_sc, sc_err = validate_granted_scopes(granted_scopes, allow_incoming_read=allow_read)
        if not ok_sc:
            raise GmailMySQLError(f"OAuth granted scopes rejected ({sc_err}).", 400, sc_err)

    _get_fernet(config)  # Fail closed before exchanging auth code

    if token_exchanger is not None:
        cred_payload = dict(token_exchanger(code=str(code).strip(), redirect_uri=configured_redirect))
    else:
        try:
            from google_auth_oauthlib.flow import Flow
        except ImportError as exc:
            raise GmailMySQLError("google-auth-oauthlib is not installed.", 503, "OAUTH_LIBRARY_MISSING") from exc
        scopes = list(INCOMING_GMAIL_SCOPES if allow_read else DEFAULT_GMAIL_SCOPES)
        flow = Flow.from_client_config(
            {
                "web": {
                    "client_id": str(config["GMAIL_OAUTH_CLIENT_ID"]).strip(),
                    "client_secret": str(config["GMAIL_OAUTH_CLIENT_SECRET"]).strip(),
                    "auth_uri": _GOOGLE_AUTH_URI,
                    "token_uri": _GOOGLE_TOKEN_URI,
                    "redirect_uris": [configured_redirect],
                }
            },
            scopes=scopes,
            state=raw_state,
        )
        flow.redirect_uri = configured_redirect
        if callback_url:
            flow.fetch_token(authorization_response=callback_url)
        else:
            flow.fetch_token(code=str(code).strip())
        creds = flow.credentials
        cred_payload = {
            "token": creds.token,
            "refresh_token": creds.refresh_token,
            "token_uri": creds.token_uri or _GOOGLE_TOKEN_URI,
            "client_id": creds.client_id or str(config["GMAIL_OAUTH_CLIENT_ID"]).strip(),
            "client_secret": creds.client_secret or str(config["GMAIL_OAUTH_CLIENT_SECRET"]).strip(),
            "scopes": list(creds.scopes or scopes),
            "expiry": creds.expiry.isoformat() if getattr(creds, "expiry", None) else None,
        }

    scopes_list = list(cred_payload.get("scopes") or DEFAULT_GMAIL_SCOPES)
    ok_sc, sc_err = validate_granted_scopes(scopes_list, allow_incoming_read=allow_read)
    if not ok_sc:
        raise GmailMySQLError(f"Received disallowed or insufficient Gmail scopes ({sc_err}).", 400, sc_err)

    read_granted = has_incoming_read_scope(scopes_list)
    connected_email = str(cred_payload.pop("_id_token_email", "") or "").strip().lower() or None
    ciphertext = encrypt_credentials_mysql(cred_payload, config)

    ret_exp = now + timedelta(days=min(max(int(config.get("RETENTION_DAYS", 10)), 1), 10))
    owner_exp = ensure_utc(getattr(admin_user, "expires_at", None))
    if owner_exp is not None and owner_exp < ret_exp:
        ret_exp = owner_exp

    repo.upsert_integration(
        connection_key=DEFAULT_GMAIL_CONNECTION_KEY,
        status=GMAIL_STATUS_CONNECTED,
        connected_email=connected_email,
        encrypted_credentials=ciphertext,
        granted_scopes=" ".join(scopes_list),
        email_delivery_enabled=False,  # explicit admin opt-in
        incoming_reply_enabled=False,  # explicit admin opt-in
        incoming_read_scope_granted=read_granted,
        connected_by_user_id=int(admin_user.id),
        connected_at=now,
        expires_at=ret_exp,
        polling_interval_seconds=int(config.get("GMAIL_POLL_INTERVAL_SECONDS", 300) or 300),
        now=now,
    )
    AuditLogRepository(pool=pool).record_event(
        actor_identity=str(admin_user.email),
        actor_id=int(admin_user.id),
        action="GMAIL_OAUTH_CONNECTED",
        target_type="gmail_integration",
        target_id=DEFAULT_GMAIL_CONNECTION_KEY,
        status="SUCCESS",
        summary=f"Connected Gmail OAuth (read_scope={'GRANTED' if read_granted else 'NOT_GRANTED'}).",
    )
    return get_gmail_status_snapshot_mysql(pool=pool, config=config, include_admin_details=True)


def set_email_delivery_enabled_mysql(*, pool: Any, config: dict[str, Any], admin_user: Any, enabled: bool) -> dict[str, Any]:
    if not isinstance(enabled, bool):
        raise GmailMySQLError("email_delivery_enabled must be a boolean.", 400, "INVALID_BODY")
    repo = GmailRepository(pool=pool)
    row = repo.get_integration(DEFAULT_GMAIL_CONNECTION_KEY)
    if enabled:
        if not get_gmail_config_readiness(config)["oauth_configured"]:
            raise GmailMySQLError("Gmail OAuth is not configured in environment variables.", 409, "OAUTH_NOT_CONFIGURED")
        if not _is_row_active(row) or row.get("status") != GMAIL_STATUS_CONNECTED or not row.get("encrypted_credentials"):
            raise GmailMySQLError("Connect Gmail OAuth before enabling email delivery.", 409, "GMAIL_NOT_CONNECTED")
    if row is not None:
        repo.update_integration_fields(DEFAULT_GMAIL_CONNECTION_KEY, {"email_delivery_enabled": enabled})
    AuditLogRepository(pool=pool).record_event(
        actor_identity=str(admin_user.email),
        actor_id=int(admin_user.id),
        action="GMAIL_DELIVERY_TOGGLED",
        target_type="gmail_integration",
        target_id=DEFAULT_GMAIL_CONNECTION_KEY,
        status="SUCCESS",
        summary=f"email_delivery_enabled={enabled}",
    )
    return get_gmail_status_snapshot_mysql(pool=pool, config=config, include_admin_details=True)


def set_incoming_reply_enabled_mysql(*, pool: Any, config: dict[str, Any], admin_user: Any, enabled: bool) -> dict[str, Any]:
    if not isinstance(enabled, bool):
        raise GmailMySQLError("incoming_reply_enabled must be a boolean.", 400, "INVALID_BODY")
    repo = GmailRepository(pool=pool)
    row = repo.get_integration(DEFAULT_GMAIL_CONNECTION_KEY)
    if enabled:
        if not _is_row_active(row) or row.get("status") != GMAIL_STATUS_CONNECTED or not row.get("encrypted_credentials"):
            raise GmailMySQLError("Connect Gmail OAuth before enabling incoming reply polling.", 409, "GMAIL_NOT_CONNECTED")
        scopes = [s for s in str(row.get("granted_scopes") or "").split() if s]
        if not (row.get("incoming_read_scope_granted") or has_incoming_read_scope(scopes)):
            raise GmailMySQLError(
                "Reconnect Gmail with explicit read-only scope (gmail.readonly) before enabling incoming reply polling.",
                409,
                "INCOMING_SCOPE_REQUIRED",
            )
    if row is not None:
        repo.update_integration_fields(DEFAULT_GMAIL_CONNECTION_KEY, {"incoming_reply_enabled": enabled})
    AuditLogRepository(pool=pool).record_event(
        actor_identity=str(admin_user.email),
        actor_id=int(admin_user.id),
        action="GMAIL_INCOMING_TOGGLED",
        target_type="gmail_integration",
        target_id=DEFAULT_GMAIL_CONNECTION_KEY,
        status="SUCCESS",
        summary=f"incoming_reply_enabled={enabled}",
    )
    return get_gmail_status_snapshot_mysql(pool=pool, config=config, include_admin_details=True)


def disconnect_gmail_mysql(*, pool: Any, config: dict[str, Any], admin_user: Any, revoke_remote: bool = True) -> dict[str, Any]:
    repo = GmailRepository(pool=pool)
    row = repo.get_integration(DEFAULT_GMAIL_CONNECTION_KEY)
    now = utc_now()
    if row is not None:
        if revoke_remote and row.get("encrypted_credentials"):
            try:
                creds = decrypt_credentials_mysql(row["encrypted_credentials"], config)
                tok = creds.get("refresh_token") or creds.get("token")
                if tok:
                    data = urllib_parse.urlencode({"token": tok}).encode("utf-8")
                    req = urllib_request.Request(_GOOGLE_REVOKE_URI, data=data, method="POST")
                    with urllib_request.urlopen(req, timeout=8):
                        pass
            except Exception:
                logger.info("Best-effort Gmail token revoke did not confirm remotely; wiping locally.")
        repo.update_integration_fields(
            DEFAULT_GMAIL_CONNECTION_KEY,
            {
                "encrypted_credentials": None,
                "connected_email": None,
                "granted_scopes": None,
                "status": GMAIL_STATUS_DISCONNECTED,
                "email_delivery_enabled": False,
                "incoming_reply_enabled": False,
                "incoming_read_scope_granted": False,
                "incoming_history_cursor": None,
                "sync_state": "IDLE",
                "last_sync_status": "NONE",
                "last_checked_at": now,
                "last_error_code": None,
                "last_error_summary": None,
                "last_incoming_error_code": None,
                "last_incoming_error_summary": None,
            },
            now=now,
        )
    repo.purge_unused_oauth_states()
    AuditLogRepository(pool=pool).record_event(
        actor_identity=str(admin_user.email),
        actor_id=int(admin_user.id),
        action="GMAIL_OAUTH_DISCONNECTED",
        target_type="gmail_integration",
        target_id=DEFAULT_GMAIL_CONNECTION_KEY,
        status="SUCCESS",
        summary="Disconnected Gmail OAuth and wiped encrypted credentials.",
    )
    return get_gmail_status_snapshot_mysql(pool=pool, config=config, include_admin_details=True)


def list_email_deliveries_mysql(
    *,
    pool: Any,
    status_filter: str = "",
    notification_type: str = "",
    limit: int = 100,
    include_admin_fields: bool = True,
) -> dict[str, Any]:
    repo = GmailRepository(pool=pool)
    rows = repo.list_deliveries(status_filter=status_filter, notification_type=notification_type, limit=limit)
    counts = repo.count_deliveries_by_status()
    return {
        "counts": counts,
        "items": [serialize_email_delivery_safe(r, include_admin_fields=include_admin_fields) for r in rows],
    }


def retry_email_delivery_mysql(
    *,
    pool: Any,
    admin_user: Any,
    delivery_id: int,
    acknowledge_duplicate_risk: bool = False,
) -> dict[str, Any]:
    repo = GmailRepository(pool=pool)
    row = repo.get_delivery_by_id(delivery_id)
    if row is None:
        raise GmailMySQLError("Email delivery record not found or expired.", 404, "NOT_FOUND")
    if row.get("uncertain_outcome") and not acknowledge_duplicate_risk:
        raise GmailMySQLError(
            "Previous attempt had an uncertain outcome. Confirm duplicate risk acknowledgement before retrying.",
            409,
            "DUPLICATE_RISK_ACK_REQUIRED",
        )
    if str(row.get("delivery_status")) not in {DELIVERY_FAILED, DELIVERY_RETRY, DELIVERY_BLOCKED}:
        raise GmailMySQLError("Only FAILED, RETRY, or BLOCKED deliveries may be manually retried.", 409, "INVALID_STATE")
    repo.reset_delivery_for_retry(delivery_id)
    AuditLogRepository(pool=pool).record_event(
        actor_identity=str(admin_user.email),
        actor_id=int(admin_user.id),
        action="EMAIL_DELIVERY_MANUAL_RETRY",
        target_type="email_delivery",
        target_id=str(delivery_id),
        status="SUCCESS",
        summary=f"ack_dup={acknowledge_duplicate_risk}",
    )
    updated = repo.get_delivery_by_id(delivery_id) or row
    return serialize_email_delivery_safe(updated, include_admin_fields=True)


def inspect_message_attachments(payload: dict[str, Any] | None, *, max_bytes: int = 5 * 1024 * 1024) -> tuple[list[dict[str, Any]], int]:
    """Validate Gmail message attachment metadata strictly (never downloads binaries)."""
    summary: list[dict[str, Any]] = []
    rejected = 0

    def _walk(node: dict[str, Any]) -> None:
        nonlocal rejected
        filename = str(node.get("filename") or "").strip()
        if filename:
            mime = str(node.get("mimeType") or "").strip().lower()
            size = int(((node.get("body") or {}).get("size")) or 0)
            _, ext = os.path.splitext(filename.lower())
            safe_name = os.path.basename(filename)[:120]
            if ext in DANGEROUS_ATTACHMENT_EXTS:
                rejected += 1
                summary.append({"filename": safe_name, "mime": mime, "size": size, "status": "REJECTED_DANGEROUS_TYPE"})
            elif ext not in ALLOWED_ATTACHMENT_EXTS or (mime and mime not in ALLOWED_ATTACHMENT_MIMES):
                rejected += 1
                summary.append({"filename": safe_name, "mime": mime, "size": size, "status": "REJECTED_UNSUPPORTED_TYPE"})
            elif size > max_bytes:
                rejected += 1
                summary.append({"filename": safe_name, "mime": mime, "size": size, "status": "REJECTED_SIZE_LIMIT"})
            else:
                summary.append({"filename": safe_name, "mime": mime, "size": size, "status": "METADATA_ACCEPTED"})
        for child in node.get("parts") or []:
            if isinstance(child, dict):
                _walk(child)

    if isinstance(payload, dict):
        _walk(payload)
    return summary, rejected


def _decode_plain_body(payload: dict[str, Any] | None, max_bytes: int = 65536) -> str:
    if not isinstance(payload, dict):
        return ""
    if payload.get("filename"):
        return ""
    mime = str(payload.get("mimeType") or "").lower()
    data = (payload.get("body") or {}).get("data")
    if mime == "text/plain" and data:
        try:
            return base64.urlsafe_b64decode(str(data).encode("ascii"))[:max_bytes].decode("utf-8", errors="ignore")
        except Exception:
            return ""
    for child in payload.get("parts") or []:
        if isinstance(child, dict):
            found = _decode_plain_body(child, max_bytes=max_bytes)
            if found:
                return found
    return ""


def _header(headers: list[dict[str, Any]], name: str) -> str:
    target = name.lower()
    for item in headers:
        if isinstance(item, dict) and str(item.get("name") or "").lower() == target:
            return str(item.get("value") or "").strip()
    return ""


def poll_incoming_gmail_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    fetcher: Callable[..., list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Incremental read-only Gmail polling with deduplication and attachment screening."""
    summary = {"status": "OK", "polled": 0, "stored": 0, "duplicates": 0, "rejected_attachments": 0}
    repo = GmailRepository(pool=pool)
    row = repo.get_integration(DEFAULT_GMAIL_CONNECTION_KEY)
    if not _is_row_active(row) or row.get("status") != GMAIL_STATUS_CONNECTED or not row.get("encrypted_credentials"):
        summary["status"] = GMAIL_STATUS_NOT_CONFIGURED if not get_gmail_config_readiness(config)["oauth_configured"] else GMAIL_STATUS_DISCONNECTED
        return summary
    if not row.get("incoming_reply_enabled"):
        summary["status"] = "DISABLED"
        return summary
    scopes = [s for s in str(row.get("granted_scopes") or "").split() if s]
    if not (row.get("incoming_read_scope_granted") or has_incoming_read_scope(scopes)):
        summary["status"] = "INCOMING_SCOPE_REQUIRED"
        return summary

    interval = max(60, int(row.get("polling_interval_seconds") or config.get("GMAIL_POLL_INTERVAL_SECONDS", 300) or 300))
    last_poll = ensure_utc(row.get("last_incoming_poll_at"))
    now = utc_now()
    if fetcher is None and last_poll is not None and (now - last_poll).total_seconds() < interval:
        summary["status"] = "THROTTLED"
        return summary

    max_att_bytes = int(config.get("GMAIL_ATTACHMENT_MAX_BYTES", 5 * 1024 * 1024) or 5 * 1024 * 1024)
    repo.update_integration_fields(DEFAULT_GMAIL_CONNECTION_KEY, {"sync_state": "POLLING"}, now=now)
    try:
        if fetcher is not None:
            raw_msgs = fetcher()
        else:
            from googleapiclient.discovery import build
            from google.oauth2.credentials import Credentials

            creds_data = decrypt_credentials_mysql(row["encrypted_credentials"], config)
            creds = Credentials(
                token=creds_data.get("token"),
                refresh_token=creds_data.get("refresh_token"),
                token_uri=creds_data.get("token_uri") or _GOOGLE_TOKEN_URI,
                client_id=creds_data.get("client_id") or str(config.get("GMAIL_OAUTH_CLIENT_ID", "")),
                client_secret=creds_data.get("client_secret") or str(config.get("GMAIL_OAUTH_CLIENT_SECRET", "")),
                scopes=creds_data.get("scopes") or list(INCOMING_GMAIL_SCOPES),
            )
            svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
            listing = svc.users().messages().list(
                userId="me",
                q="in:inbox newer_than:10d",
                maxResults=max(1, min(int(config.get("GMAIL_INCOMING_POLL_BATCH_SIZE", 25)), 100)),
            ).execute()
            raw_msgs = []
            for ref in (listing or {}).get("messages") or []:
                mid = str((ref or {}).get("id") or "").strip()
                if mid:
                    raw_msgs.append(svc.users().messages().get(userId="me", id=mid, format="full").execute())
    except Exception as exc:
        safe_err = redact_secrets(str(exc), 260)
        repo.update_integration_fields(
            DEFAULT_GMAIL_CONNECTION_KEY,
            {
                "sync_state": "IDLE",
                "last_sync_status": "LAST_SYNC_FAILED",
                "last_sync_at": now,
                "last_incoming_poll_at": now,
                "last_incoming_error_code": "INCOMING_POLL_ERROR",
                "last_incoming_error_summary": safe_err,
            },
            now=now,
        )
        summary["status"] = "LAST_SYNC_FAILED"
        summary["error"] = safe_err
        return summary

    ret_exp = now + timedelta(days=min(max(int(config.get("RETENTION_DAYS", 10)), 1), 10))
    for msg in raw_msgs or []:
        if not isinstance(msg, dict):
            continue
        mid = str(msg.get("id") or "").strip()
        if not mid:
            continue
        summary["polled"] += 1
        payload = msg.get("payload") or {}
        headers = payload.get("headers") or []
        from_hdr = _header(headers, "From")
        subject = strip_quoted_reply_and_sanitize(_header(headers, "Subject"), max_chars=240)
        body = strip_quoted_reply_and_sanitize(_decode_plain_body(payload), max_chars=4000)
        sender_email, _ = extract_sender_email(from_hdr)
        att_summary, att_rejected = inspect_message_attachments(payload, max_bytes=max_att_bytes)
        summary["rejected_attachments"] += att_rejected

        _new_id, inserted = repo.insert_incoming_message(
            connection_key=DEFAULT_GMAIL_CONNECTION_KEY,
            source_channel="GMAIL_REPLY",
            gmail_message_id=mid,
            gmail_thread_id=msg.get("threadId"),
            in_reply_to=_header(headers, "In-Reply-To"),
            sender_email=sender_email,
            sender_auth_header_status="UNKNOWN",
            contact_id=None,
            auth_result="PENDING_VERIFICATION",
            rejection_reason=None,
            raw_subject=subject,
            sanitized_body_preview=body,
            extracted_payload={},
            response_category="AMBIGUOUS",
            injection_flags=[],
            matched_workbook_id=None,
            matched_asset_id=None,
            renewal_type=None,
            expiry_cycle=None,
            processing_status="QUEUED",
            attachment_rejected_count=att_rejected,
            attachment_summary=att_summary,
            received_at=now,
            expires_at=ret_exp,
            now=now,
        )
        if inserted:
            summary["stored"] += 1
        else:
            summary["duplicates"] += 1

    repo.update_integration_fields(
        DEFAULT_GMAIL_CONNECTION_KEY,
        {
            "sync_state": "IDLE",
            "last_sync_status": "OK",
            "last_sync_at": now,
            "last_incoming_poll_at": now,
            "last_incoming_error_code": None,
            "last_incoming_error_summary": None,
        },
        now=now,
    )
    return summary


def process_email_delivery_cycle_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    worker_id: str = "notification-worker",
    batch_size: int = 10,
    sender_fn: Callable[[dict[str, Any]], str] | None = None,
) -> dict[str, Any]:
    """Process queued outbound Gmail deliveries without holding DB locks during HTTP calls."""
    summary = {"claimed": 0, "sent": 0, "retried": 0, "failed": 0, "status": "OK"}
    repo = GmailRepository(pool=pool)
    row = repo.get_integration(DEFAULT_GMAIL_CONNECTION_KEY)
    if not _is_row_active(row) or row.get("status") != GMAIL_STATUS_CONNECTED or not row.get("email_delivery_enabled"):
        summary["status"] = GMAIL_STATUS_NOT_CONFIGURED if not get_gmail_config_readiness(config)["oauth_configured"] else "DISABLED"
        return summary

    for _ in range(max(1, min(int(batch_size), 50))):
        item = repo.claim_next_delivery(worker_id=worker_id)
        if item is None:
            break
        summary["claimed"] += 1
        claim_token = str(item.get("claim_token") or "")
        attempt = int(item.get("attempt_count") or 1)
        max_att = int(item.get("max_attempts") or 4)
        try:
            if sender_fn is None:
                raise GmailMySQLError("Live Gmail sender requires configured google-api-python-client.", 503, "GMAIL_CLIENT_MISSING")
            provider_id = sender_fn(item)
            repo.mark_delivery_outcome(
                delivery_id=int(item["id"]),
                claim_token=claim_token,
                status=DELIVERY_SENT,
                provider_message_id=provider_id,
            )
            summary["sent"] += 1
        except Exception as exc:
            err_msg = redact_secrets(str(exc), 400)
            cls = classify_gmail_error(getattr(exc, "status_code", None), getattr(exc, "code", ""), err_msg)
            if cls == CLASS_OAUTH_REVOKED:
                repo.update_integration_fields(
                    DEFAULT_GMAIL_CONNECTION_KEY,
                    {
                        "status": GMAIL_STATUS_REVOKED,
                        "email_delivery_enabled": False,
                        "last_error_code": "OAUTH_REVOKED",
                        "last_error_summary": err_msg,
                    },
                )
                repo.mark_delivery_outcome(
                    delivery_id=int(item["id"]),
                    claim_token=claim_token,
                    status=DELIVERY_BLOCKED,
                    error_code="OAUTH_REVOKED",
                    error_summary=err_msg,
                )
                summary["failed"] += 1
                break
            elif cls == CLASS_RETRY and attempt < max_att:
                delay = compute_retry_backoff_seconds(attempt)
                repo.mark_delivery_outcome(
                    delivery_id=int(item["id"]),
                    claim_token=claim_token,
                    status=DELIVERY_RETRY,
                    error_code="TRANSIENT_ERROR",
                    error_summary=err_msg,
                    next_retry_at=utc_now() + timedelta(seconds=delay),
                )
                summary["retried"] += 1
            else:
                repo.mark_delivery_outcome(
                    delivery_id=int(item["id"]),
                    claim_token=claim_token,
                    status=DELIVERY_FAILED,
                    uncertain_outcome=(cls == CLASS_UNCERTAIN),
                    error_code=str(getattr(exc, "code", None) or "SEND_FAILED")[:64],
                    error_summary=err_msg,
                )
                summary["failed"] += 1
    return summary
