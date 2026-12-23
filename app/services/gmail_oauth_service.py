"""Google OAuth 2.0 & Gmail API service with authenticated encryption at rest (Prompt 11).

Strict security guarantees:
- Minimum Gmail scope only: ``https://www.googleapis.com/auth/gmail.send``.
  Never requests inbox-reading scopes.
- OAuth credentials and refresh tokens are stored ONLY encrypted with
  authenticated Fernet encryption using ``GMAIL_TOKEN_ENCRYPTION_KEY``.
  Fails closed if encryption key or ``cryptography`` is missing.
- CSRF state tokens are CSPRNG-generated, single-use, short-lived, bound to the
  initiating admin user, and stored ONLY as SHA-256 hashes.
- Secrets, tokens, and raw Google error payloads are never exposed in API
  responses, HTML, logs, audit records, or error messages.
"""

from __future__ import annotations

import json
import logging
import secrets
from datetime import datetime, timedelta
from typing import Any
from urllib import parse as urllib_parse, request as urllib_request

from flask import current_app

from app.extensions import db
from app.models.email_notification import GmailIntegration, GmailOAuthState
from app.services.email_notification_core import (
    CLASS_FAILED,
    CLASS_OAUTH_REVOKED,
    CLASS_RETRY,
    CLASS_UNCERTAIN,
    DEFAULT_GMAIL_CONNECTION_KEY,
    DEFAULT_GMAIL_SCOPES,
    GMAIL_READONLY_SCOPE,
    GMAIL_SEND_SCOPE,
    GMAIL_STATUS_CONNECTED,
    GMAIL_STATUS_DISCONNECTED,
    GMAIL_STATUS_ERROR,
    GMAIL_STATUS_NOT_CONFIGURED,
    GMAIL_STATUS_REVOKED,
    INCOMING_GMAIL_SCOPES,
    classify_gmail_error,
    has_incoming_read_scope,
    hash_oauth_state,
    redact_secrets,
    validate_granted_scopes,
    validate_oauth_state_record,
    validate_redirect_uri,
)
from app.services.retention_service import record_audit_event, stamp_retention_fields
from app.utils.time_utils import compute_expiry, ensure_utc, to_ist_display, utc_now

logger = logging.getLogger(__name__)

_GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
_GOOGLE_REVOKE_URI = "https://oauth2.googleapis.com/revoke"


class GmailOAuthError(Exception):
    """Structured OAuth/configuration error safe for API responses."""

    def __init__(self, message: str, status_code: int = 400, code: str = "GMAIL_OAUTH_ERROR"):
        super().__init__(redact_secrets(message))
        self.status_code = status_code
        self.code = code


class GmailSendError(Exception):
    """Structured Gmail send error with explicit classification."""

    def __init__(
        self,
        message: str,
        *,
        classification: str = CLASS_FAILED,
        status_code: int | None = None,
        error_code: str = "GMAIL_SEND_ERROR",
    ):
        super().__init__(redact_secrets(message))
        self.classification = classification
        self.status_code = status_code
        self.error_code = error_code


def _get_fernet(encryption_key: str | None = None):
    """Build a Fernet instance strictly requiring cryptography and a valid key."""
    key = (
        encryption_key
        if encryption_key is not None
        else str(current_app.config.get("GMAIL_TOKEN_ENCRYPTION_KEY", "") or "")
    ).strip()
    if not key:
        raise GmailOAuthError(
            "GMAIL_TOKEN_ENCRYPTION_KEY is not configured. Refusing to store OAuth tokens in plaintext.",
            503,
            "ENCRYPTION_NOT_CONFIGURED",
        )
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise GmailOAuthError(
            "The 'cryptography' package is required for authenticated token encryption.",
            503,
            "ENCRYPTION_LIBRARY_MISSING",
        ) from exc
    try:
        return Fernet(key.encode("utf-8"))
    except Exception as exc:
        raise GmailOAuthError(
            "GMAIL_TOKEN_ENCRYPTION_KEY is invalid. Expected a valid Fernet key.",
            503,
            "ENCRYPTION_KEY_INVALID",
        ) from exc


def encrypt_credentials_payload(payload: dict[str, Any], encryption_key: str | None = None) -> str:
    """Encrypt an OAuth credential dictionary using authenticated Fernet encryption."""
    fernet = _get_fernet(encryption_key)
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return fernet.encrypt(raw).decode("ascii")


def decrypt_credentials_payload(ciphertext: str | None, encryption_key: str | None = None) -> dict[str, Any]:
    """Decrypt a stored Fernet ciphertext back into an OAuth credential dictionary."""
    if not ciphertext:
        raise GmailOAuthError("No encrypted Gmail credentials are stored.", 401, "NO_CREDENTIALS")
    fernet = _get_fernet(encryption_key)
    try:
        plaintext = fernet.decrypt(ciphertext.encode("ascii"))
        parsed = json.loads(plaintext.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Decrypted credentials payload is not a JSON object.")
        return parsed
    except GmailOAuthError:
        raise
    except Exception as exc:
        raise GmailOAuthError(
            "Stored Gmail credentials could not be decrypted. Please reconnect Gmail.",
            401,
            "CREDENTIALS_DECRYPT_FAILED",
        ) from exc


def get_oauth_config_readiness() -> dict[str, Any]:
    """Return non-secret readiness flags for Gmail OAuth environment configuration."""
    client_id = bool(str(current_app.config.get("GMAIL_OAUTH_CLIENT_ID", "")).strip())
    client_secret = bool(str(current_app.config.get("GMAIL_OAUTH_CLIENT_SECRET", "")).strip())
    redirect_uri = str(current_app.config.get("GMAIL_OAUTH_REDIRECT_URI", "")).strip()
    redirect_ok, _ = validate_redirect_uri(redirect_uri) if redirect_uri else (False, "MISSING")

    encryption_ok = False
    try:
        _get_fernet()
        encryption_ok = True
    except GmailOAuthError:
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
    }


def _get_integration_row() -> GmailIntegration | None:
    return GmailIntegration.query.filter_by(connection_key=DEFAULT_GMAIL_CONNECTION_KEY).first()


def _is_integration_active(row: GmailIntegration | None, now: datetime | None = None) -> bool:
    if row is None:
        return False
    ref = ensure_utc(now) or utc_now()
    if row.retention_status != "ACTIVE" or row.scheduled_deletion_status == "DELETED":
        return False
    exp = ensure_utc(row.expires_at)
    if exp is None or exp <= ref:
        return False
    return True


def is_gmail_connected_and_enabled() -> bool:
    """Return True strictly when OAuth is configured, connected with ciphertext creds, and enabled."""
    readiness = get_oauth_config_readiness()
    if not readiness["oauth_configured"]:
        return False
    row = _get_integration_row()
    if not _is_integration_active(row):
        return False
    return bool(
        row.status == GMAIL_STATUS_CONNECTED
        and row.encrypted_credentials
        and row.email_delivery_enabled
    )


def get_gmail_status_snapshot(user=None, *, include_admin_details: bool = False) -> dict[str, Any]:
    """Return honest, secret-free Gmail integration status."""
    readiness = get_oauth_config_readiness()
    row = _get_integration_row()
    now = utc_now()
    active_row = row if _is_integration_active(row, now) else None

    if active_row is None:
        status = GMAIL_STATUS_NOT_CONFIGURED if not readiness["oauth_configured"] else GMAIL_STATUS_DISCONNECTED
        base = {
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
            "last_error_code": None,
            "last_error_summary": None,
            "last_incoming_error_code": None,
            "last_incoming_error_summary": None,
        }
    else:
        safe = active_row.to_safe_dict()
        status = safe["status"]
        if status == GMAIL_STATUS_CONNECTED and not active_row.encrypted_credentials:
            status = GMAIL_STATUS_DISCONNECTED
        read_granted = bool(safe.get("incoming_read_scope_granted")) or has_incoming_read_scope(
            safe.get("granted_scopes")
        )
        base = {
            "status": status,
            "oauth_configured": readiness["oauth_configured"],
            "email_delivery_enabled": bool(safe["email_delivery_enabled"]) and status == GMAIL_STATUS_CONNECTED,
            "incoming_reply_enabled": (
                bool(safe.get("incoming_reply_enabled"))
                and read_granted
                and status == GMAIL_STATUS_CONNECTED
            ),
            "incoming_read_scope_granted": read_granted and status == GMAIL_STATUS_CONNECTED,
            "connected_email": safe["connected_email"] if include_admin_details else None,
            "granted_scopes": safe["granted_scopes"] or list(DEFAULT_GMAIL_SCOPES),
            "connected_at_display": safe["connected_at_display"] if include_admin_details else None,
            "last_checked_at_display": safe["last_checked_at_display"] if include_admin_details else None,
            "last_sent_at_display": safe["last_sent_at_display"],
            "last_incoming_poll_at_display": safe.get("last_incoming_poll_at_display"),
            "last_error_code": safe["last_error_code"] if include_admin_details else None,
            "last_error_summary": safe["last_error_summary"] if include_admin_details else None,
            "last_incoming_error_code": safe.get("last_incoming_error_code") if include_admin_details else None,
            "last_incoming_error_summary": safe.get("last_incoming_error_summary") if include_admin_details else None,
        }

    if include_admin_details:
        base["config_readiness"] = readiness
    base["inbox_delivery_guarantee_note"] = (
        "Gmail API acceptance (SENT) confirms Google accepted the message for relay; "
        "it does not guarantee recipient inbox placement."
    )
    return base


def _build_client_config(redirect_uri: str) -> dict[str, Any]:
    return {
        "web": {
            "client_id": str(current_app.config["GMAIL_OAUTH_CLIENT_ID"]).strip(),
            "client_secret": str(current_app.config["GMAIL_OAUTH_CLIENT_SECRET"]).strip(),
            "auth_uri": _GOOGLE_AUTH_URI,
            "token_uri": _GOOGLE_TOKEN_URI,
            "redirect_uris": [redirect_uri],
        }
    }


def _create_google_oauth_flow(
    redirect_uri: str,
    state: str | None = None,
    *,
    include_incoming_read: bool = False,
):
    try:
        from google_auth_oauthlib.flow import Flow
    except ImportError as exc:
        raise GmailOAuthError(
            "google-auth-oauthlib is not installed in this environment.",
            503,
            "OAUTH_LIBRARY_MISSING",
        ) from exc
    scopes = (
        list(INCOMING_GMAIL_SCOPES)
        if include_incoming_read
        else list(current_app.config.get("GMAIL_OAUTH_SCOPES", DEFAULT_GMAIL_SCOPES))
    )
    scopes_ok, scope_err = validate_granted_scopes(scopes, allow_incoming_read=include_incoming_read)
    if not scopes_ok:
        raise GmailOAuthError(f"Invalid configured Gmail OAuth scope ({scope_err}).", 500, scope_err)
    flow = Flow.from_client_config(
        _build_client_config(redirect_uri),
        scopes=scopes,
        state=state,
    )
    flow.redirect_uri = redirect_uri
    return flow


def initiate_oauth_flow(admin_user, *, include_incoming_read: bool = False) -> dict[str, Any]:
    """Generate a short-lived single-use CSRF state and return Google's OAuth consent URL.

    Defaults strictly to ``gmail.send`` only. Pass ``include_incoming_read=True``
    only from the explicit administrator opt-in reconnect endpoint.
    """
    readiness = get_oauth_config_readiness()
    if not readiness["oauth_configured"]:
        missing = ", ".join(readiness["missing_keys"])
        raise GmailOAuthError(
            f"Gmail OAuth is not fully configured. Missing/invalid: {missing}.",
            503,
            "OAUTH_NOT_CONFIGURED",
        )

    redirect_uri = str(current_app.config["GMAIL_OAUTH_REDIRECT_URI"]).strip()
    ok_uri, uri_err = validate_redirect_uri(redirect_uri)
    if not ok_uri:
        raise GmailOAuthError(uri_err, 503, "INVALID_REDIRECT_URI")

    requested_scopes = list(INCOMING_GMAIL_SCOPES) if include_incoming_read else list(DEFAULT_GMAIL_SCOPES)
    raw_state = secrets.token_urlsafe(32)
    now = utc_now()
    ttl = int(current_app.config.get("GMAIL_OAUTH_STATE_TTL_SECONDS", 600))
    state_expires = now + timedelta(seconds=ttl)
    owner_exp = ensure_utc(getattr(admin_user, "expires_at", None))
    retention_exp = compute_expiry(now, int(current_app.config.get("RETENTION_DAYS", 10)))
    if owner_exp is not None and owner_exp < retention_exp:
        retention_exp = owner_exp

    state_row = GmailOAuthState(
        state_hash=hash_oauth_state(raw_state),
        initiated_by_user_id=admin_user.id,
        redirect_uri=redirect_uri,
        requested_scopes=" ".join(requested_scopes),
        state_expires_at=state_expires,
        used_at=None,
        created_at=now,
        expires_at=retention_exp,
        retention_status="ACTIVE",
        scheduled_deletion_status="SCHEDULED",
    )
    db.session.add(state_row)
    scope_desc = "gmail.send + gmail.readonly (explicit opt-in)" if include_incoming_read else "minimum gmail.send"
    record_audit_event(
        actor_email=admin_user.email,
        actor_id=admin_user.id,
        action="GMAIL_OAUTH_INITIATED",
        entity_type="gmail_integration",
        entity_id=DEFAULT_GMAIL_CONNECTION_KEY,
        status="SUCCESS",
        summary=f"Initiated Google OAuth 2.0 flow with {scope_desc} scope.",
    )
    db.session.commit()

    flow = _create_google_oauth_flow(
        redirect_uri,
        state=raw_state,
        include_incoming_read=include_incoming_read,
    )
    auth_url, _ = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="false",
        prompt="consent",
    )
    return {
        "authorization_url": auth_url,
        "requested_scopes": requested_scopes,
        "expires_at_display": to_ist_display(state_expires),
    }


def _extract_email_from_id_token(id_token_jwt: str | None) -> str | None:
    """Best-effort extract verified email claim if present (never requests gmail.readonly)."""
    if not id_token_jwt:
        return None
    try:
        from google.auth.transport import requests as google_requests
        from google.oauth2 import id_token

        client_id = str(current_app.config.get("GMAIL_OAUTH_CLIENT_ID", "")).strip()
        info = id_token.verify_oauth2_token(id_token_jwt, google_requests.Request(), client_id)
        email = str(info.get("email") or "").strip().lower()
        return email if email and info.get("email_verified") else None
    except Exception:
        return None


def handle_oauth_callback(
    admin_user,
    *,
    raw_state: str | None,
    code: str | None,
    error: str | None,
    granted_scopes: list[str] | None = None,
    callback_url: str | None = None,
    token_exchanger=None,
) -> dict[str, Any]:
    """Validate CSRF state, exchange code for tokens, encrypt credentials, and persist safely."""
    now = utc_now()
    if not raw_state:
        raise GmailOAuthError("Missing OAuth state parameter.", 400, "INVALID_OAUTH_STATE")

    state_hash = hash_oauth_state(raw_state)
    state_row = GmailOAuthState.query.filter_by(state_hash=state_hash).first()
    if state_row is None:
        record_audit_event(
            actor_email=getattr(admin_user, "email", "unknown"),
            actor_id=getattr(admin_user, "id", None),
            action="GMAIL_OAUTH_CALLBACK_REJECTED",
            entity_type="gmail_integration",
            entity_id=DEFAULT_GMAIL_CONNECTION_KEY,
            status="DENIED",
            summary="Rejected OAuth callback with unknown state token.",
        )
        db.session.commit()
        raise GmailOAuthError("Invalid or expired OAuth state parameter.", 400, "INVALID_OAUTH_STATE")

    ok_state, state_err = validate_oauth_state_record(
        raw_state=raw_state,
        stored_hash=state_row.state_hash,
        state_expires_at=state_row.state_expires_at,
        used_at=state_row.used_at,
        initiated_by_user_id=state_row.initiated_by_user_id,
        current_user_id=getattr(admin_user, "id", None),
        now_utc=now,
    )
    if not ok_state:
        record_audit_event(
            actor_email=getattr(admin_user, "email", "unknown"),
            actor_id=getattr(admin_user, "id", None),
            action="GMAIL_OAUTH_CALLBACK_REJECTED",
            entity_type="gmail_integration",
            entity_id=DEFAULT_GMAIL_CONNECTION_KEY,
            status="DENIED",
            summary=f"Rejected OAuth callback ({state_err}).",
        )
        db.session.commit()
        raise GmailOAuthError(f"OAuth state validation failed ({state_err}).", 400, state_err)

    # Atomically consume single-use state BEFORE contacting Google token endpoint
    consumed = GmailOAuthState.query.filter(
        GmailOAuthState.id == state_row.id,
        GmailOAuthState.used_at.is_(None),
    ).update({GmailOAuthState.used_at: now}, synchronize_session=False)
    db.session.commit()
    if not consumed:
        raise GmailOAuthError("OAuth state has already been consumed.", 400, "OAUTH_STATE_ALREADY_USED")

    if error:
        safe_err = redact_secrets(error, 120)
        record_audit_event(
            actor_email=admin_user.email,
            actor_id=admin_user.id,
            action="GMAIL_OAUTH_DENIED",
            entity_type="gmail_integration",
            entity_id=DEFAULT_GMAIL_CONNECTION_KEY,
            status="DENIED",
            summary=f"Google OAuth authorization denied or failed: {safe_err}",
        )
        db.session.commit()
        raise GmailOAuthError(f"Google OAuth authorization was not completed ({safe_err}).", 400, "OAUTH_ERROR")

    if not code or not str(code).strip():
        raise GmailOAuthError("Missing OAuth authorization code.", 400, "MISSING_AUTH_CODE")

    configured_redirect = str(current_app.config.get("GMAIL_OAUTH_REDIRECT_URI", "")).strip()
    ok_uri, uri_err = validate_redirect_uri(state_row.redirect_uri, configured_redirect)
    if not ok_uri:
        raise GmailOAuthError(uri_err, 400, "INVALID_REDIRECT_URI")

    allow_incoming_read = GMAIL_READONLY_SCOPE in set((state_row.requested_scopes or "").split())

    if granted_scopes:
        scopes_ok, scope_err = validate_granted_scopes(
            granted_scopes, allow_incoming_read=allow_incoming_read
        )
        if not scopes_ok:
            raise GmailOAuthError(
                f"OAuth granted scopes rejected ({scope_err}).",
                400,
                scope_err,
            )

    # Verify encryption is ready BEFORE exchanging code so tokens are never persisted in plaintext
    _get_fernet()

    try:
        if token_exchanger is not None:
            cred_payload = dict(token_exchanger(code=str(code).strip(), redirect_uri=configured_redirect))
        else:
            flow = _create_google_oauth_flow(
                configured_redirect,
                state=raw_state,
                include_incoming_read=allow_incoming_read,
            )
            if callback_url:
                flow.fetch_token(authorization_response=callback_url)
            else:
                flow.fetch_token(code=str(code).strip())
            creds = flow.credentials
            cred_payload = {
                "token": creds.token,
                "refresh_token": creds.refresh_token,
                "token_uri": creds.token_uri or _GOOGLE_TOKEN_URI,
                "client_id": creds.client_id or str(current_app.config["GMAIL_OAUTH_CLIENT_ID"]).strip(),
                "client_secret": creds.client_secret or str(current_app.config["GMAIL_OAUTH_CLIENT_SECRET"]).strip(),
                "scopes": list(creds.scopes or (INCOMING_GMAIL_SCOPES if allow_incoming_read else DEFAULT_GMAIL_SCOPES)),
                "expiry": creds.expiry.isoformat() if getattr(creds, "expiry", None) else None,
            }
            if getattr(creds, "id_token", None):
                cred_payload["_id_token_email"] = _extract_email_from_id_token(creds.id_token)
    except GmailOAuthError:
        raise
    except Exception as exc:
        safe_msg = redact_secrets(str(exc), 200)
        raise GmailOAuthError(
            f"OAuth token exchange failed: {safe_msg}",
            502,
            "TOKEN_EXCHANGE_FAILED",
        ) from exc

    scopes_list = list(cred_payload.get("scopes") or DEFAULT_GMAIL_SCOPES)
    scopes_ok, scope_err = validate_granted_scopes(scopes_list, allow_incoming_read=allow_incoming_read)
    if not scopes_ok:
        raise GmailOAuthError(
            f"Received disallowed or insufficient Gmail scopes ({scope_err}).",
            400,
            scope_err,
        )
    read_granted = has_incoming_read_scope(scopes_list)

    connected_email = str(cred_payload.pop("_id_token_email", "") or "").strip().lower() or None
    ciphertext = encrypt_credentials_payload(cred_payload)

    meta = stamp_retention_fields(now)
    owner_exp = ensure_utc(getattr(admin_user, "expires_at", None))
    if owner_exp is not None and owner_exp < meta["expires_at"]:
        meta["expires_at"] = owner_exp

    row = _get_integration_row()
    if row is None:
        row = GmailIntegration(
            connection_key=DEFAULT_GMAIL_CONNECTION_KEY,
            status=GMAIL_STATUS_CONNECTED,
            connected_email=connected_email,
            encrypted_credentials=ciphertext,
            granted_scopes=" ".join(scopes_list),
            email_delivery_enabled=False,  # Admin must explicitly enable outbound delivery
            incoming_reply_enabled=False,  # Admin must explicitly enable incoming polling
            incoming_read_scope_granted=read_granted,
            connected_by_user_id=admin_user.id,
            connected_at=now,
            last_checked_at=now,
            last_error_code=None,
            last_error_summary=None,
            last_incoming_error_code=None,
            last_incoming_error_summary=None,
            **meta,
        )
        db.session.add(row)
    else:
        row.status = GMAIL_STATUS_CONNECTED
        row.connected_email = connected_email
        row.encrypted_credentials = ciphertext
        row.granted_scopes = " ".join(scopes_list)
        row.email_delivery_enabled = False  # Admin must explicitly re-enable outbound delivery
        row.incoming_reply_enabled = False  # Admin must explicitly re-enable incoming polling
        row.incoming_read_scope_granted = read_granted
        row.connected_by_user_id = admin_user.id
        row.connected_at = now
        row.last_checked_at = now
        row.last_error_code = None
        row.last_error_summary = None
        row.last_incoming_error_code = None
        row.last_incoming_error_summary = None
        row.created_at = meta["created_at"]
        row.expires_at = meta["expires_at"]
        row.retention_status = "ACTIVE"
        row.scheduled_deletion_status = "SCHEDULED"

    record_audit_event(
        actor_email=admin_user.email,
        actor_id=admin_user.id,
        action="GMAIL_OAUTH_CONNECTED",
        entity_type="gmail_integration",
        entity_id=DEFAULT_GMAIL_CONNECTION_KEY,
        status="SUCCESS",
        summary=(
            "Connected Gmail API OAuth integration "
            f"(read-only incoming scope: {'GRANTED' if read_granted else 'NOT_GRANTED'}; delivery remains opt-in)."
        ),
    )
    db.session.commit()
    return get_gmail_status_snapshot(admin_user, include_admin_details=True)


def mark_gmail_revoked(reason_code: str, error_summary: str) -> None:
    """Stop further email sending until an administrator reconnects Gmail OAuth."""
    row = _get_integration_row()
    if row is None:
        return
    row.status = GMAIL_STATUS_REVOKED
    row.email_delivery_enabled = False
    row.last_checked_at = utc_now()
    row.last_error_code = str(reason_code or "OAUTH_REVOKED")[:64]
    row.last_error_summary = redact_secrets(error_summary, 400)
    db.session.commit()


def set_email_delivery_enabled(admin_user, enabled: bool) -> dict[str, Any]:
    """Explicitly enable or disable outbound Gmail delivery (requires active CONNECTED state to enable)."""
    if not isinstance(enabled, bool):
        raise GmailOAuthError("email_delivery_enabled must be a boolean.", 400, "INVALID_BODY")
    row = _get_integration_row()
    if enabled:
        if not get_oauth_config_readiness()["oauth_configured"]:
            raise GmailOAuthError("Gmail OAuth is not configured in environment variables.", 409, "OAUTH_NOT_CONFIGURED")
        if not _is_integration_active(row) or row.status != GMAIL_STATUS_CONNECTED or not row.encrypted_credentials:
            raise GmailOAuthError("Connect Gmail OAuth before enabling email delivery.", 409, "GMAIL_NOT_CONNECTED")
    if row is not None:
        row.email_delivery_enabled = enabled
        row.updated_at = utc_now()
    record_audit_event(
        actor_email=admin_user.email,
        actor_id=admin_user.id,
        action="GMAIL_DELIVERY_TOGGLED",
        entity_type="gmail_integration",
        entity_id=DEFAULT_GMAIL_CONNECTION_KEY,
        status="SUCCESS",
        summary=f"Outbound Gmail delivery set to {'ENABLED' if enabled else 'DISABLED'}.",
    )
    db.session.commit()
    return get_gmail_status_snapshot(admin_user, include_admin_details=True)


def set_incoming_reply_enabled(admin_user, enabled: bool) -> dict[str, Any]:
    """Explicitly enable/disable incoming Gmail reply polling (requires gmail.readonly grant)."""
    if not isinstance(enabled, bool):
        raise GmailOAuthError("incoming_reply_enabled must be a boolean.", 400, "INVALID_BODY")
    row = _get_integration_row()
    if enabled:
        if not _is_integration_active(row) or row.status != GMAIL_STATUS_CONNECTED or not row.encrypted_credentials:
            raise GmailOAuthError("Connect Gmail OAuth before enabling incoming reply polling.", 409, "GMAIL_NOT_CONNECTED")
        scopes = [s for s in (row.granted_scopes or "").split() if s]
        if not (row.incoming_read_scope_granted or has_incoming_read_scope(scopes)):
            raise GmailOAuthError(
                "Reconnect Gmail with explicit read-only scope (gmail.readonly) before enabling incoming reply polling.",
                409,
                "INCOMING_SCOPE_REQUIRED",
            )
    if row is not None:
        row.incoming_reply_enabled = enabled
        row.updated_at = utc_now()
    record_audit_event(
        actor_email=admin_user.email,
        actor_id=admin_user.id,
        action="GMAIL_INCOMING_TOGGLED",
        entity_type="gmail_integration",
        entity_id=DEFAULT_GMAIL_CONNECTION_KEY,
        status="SUCCESS",
        summary=f"Incoming Gmail reply polling set to {'ENABLED' if enabled else 'DISABLED'}.",
    )
    db.session.commit()
    return get_gmail_status_snapshot(admin_user, include_admin_details=True)


def _best_effort_revoke_google_token(token: str | None) -> None:
    if not token:
        return
    try:
        data = urllib_parse.urlencode({"token": token}).encode("utf-8")
        req = urllib_request.Request(
            _GOOGLE_REVOKE_URI,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib_request.urlopen(req, timeout=8):
            pass
    except Exception:
        logger.info("Best-effort Google token revocation did not confirm remotely; local credentials wiped.")


def disconnect_gmail(admin_user, *, revoke_remote: bool = True) -> dict[str, Any]:
    """Revoke (best-effort) and permanently wipe stored encrypted Gmail OAuth credentials."""
    row = _get_integration_row()
    now = utc_now()
    if row is not None:
        if revoke_remote and row.encrypted_credentials:
            try:
                creds_data = decrypt_credentials_payload(row.encrypted_credentials)
                _best_effort_revoke_google_token(creds_data.get("refresh_token") or creds_data.get("token"))
            except GmailOAuthError:
                pass
        row.encrypted_credentials = None
        row.connected_email = None
        row.granted_scopes = None
        row.status = GMAIL_STATUS_DISCONNECTED
        row.email_delivery_enabled = False
        row.incoming_reply_enabled = False
        row.incoming_read_scope_granted = False
        row.incoming_history_cursor = None
        row.last_checked_at = now
        row.last_error_code = None
        row.last_error_summary = None
        row.last_incoming_error_code = None
        row.last_incoming_error_summary = None

    # Invalidate any unconsumed OAuth states
    GmailOAuthState.query.filter(GmailOAuthState.used_at.is_(None)).delete(synchronize_session=False)

    record_audit_event(
        actor_email=admin_user.email,
        actor_id=admin_user.id,
        action="GMAIL_OAUTH_DISCONNECTED",
        entity_type="gmail_integration",
        entity_id=DEFAULT_GMAIL_CONNECTION_KEY,
        status="SUCCESS",
        summary="Disconnected Gmail OAuth and wiped encrypted credentials.",
    )
    db.session.commit()
    return get_gmail_status_snapshot(admin_user, include_admin_details=True)


def get_valid_google_credentials():
    """Decrypt and refresh stored Google OAuth credentials, marking REVOKED on invalid grant."""
    row = _get_integration_row()
    if not _is_integration_active(row) or row.status != GMAIL_STATUS_CONNECTED or not row.encrypted_credentials:
        raise GmailOAuthError("Gmail integration is not connected.", 409, "GMAIL_NOT_CONNECTED")

    creds_data = decrypt_credentials_payload(row.encrypted_credentials)
    try:
        from google.auth.exceptions import RefreshError
        from google.auth.transport.requests import Request as GoogleAuthRequest
        from google.oauth2.credentials import Credentials
    except ImportError as exc:
        raise GmailOAuthError(
            "google-auth library is not installed in this environment.",
            503,
            "OAUTH_LIBRARY_MISSING",
        ) from exc

    expiry_dt = None
    if creds_data.get("expiry"):
        try:
            expiry_dt = datetime.fromisoformat(str(creds_data["expiry"]).replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            expiry_dt = None

    creds = Credentials(
        token=creds_data.get("token"),
        refresh_token=creds_data.get("refresh_token"),
        token_uri=creds_data.get("token_uri") or _GOOGLE_TOKEN_URI,
        client_id=creds_data.get("client_id") or str(current_app.config.get("GMAIL_OAUTH_CLIENT_ID", "")).strip(),
        client_secret=creds_data.get("client_secret") or str(current_app.config.get("GMAIL_OAUTH_CLIENT_SECRET", "")).strip(),
        scopes=creds_data.get("scopes") or list(DEFAULT_GMAIL_SCOPES),
        expiry=expiry_dt,
    )

    if creds.expired or not creds.token:
        if not creds.refresh_token:
            mark_gmail_revoked("OAUTH_TOKEN_EXPIRED", "Access token expired and no refresh token is available.")
            raise GmailOAuthError("Gmail refresh token missing; please reconnect.", 401, "OAUTH_TOKEN_EXPIRED")
        try:
            creds.refresh(GoogleAuthRequest())
            updated_payload = {
                "token": creds.token,
                "refresh_token": creds.refresh_token,
                "token_uri": creds.token_uri or _GOOGLE_TOKEN_URI,
                "client_id": creds.client_id,
                "client_secret": creds.client_secret,
                "scopes": list(creds.scopes or DEFAULT_GMAIL_SCOPES),
                "expiry": creds.expiry.isoformat() if getattr(creds, "expiry", None) else None,
            }
            row.encrypted_credentials = encrypt_credentials_payload(updated_payload)
            row.last_checked_at = utc_now()
            row.last_error_code = None
            row.last_error_summary = None
            db.session.commit()
        except RefreshError as exc:
            msg = redact_secrets(str(exc), 200)
            mark_gmail_revoked("OAUTH_REVOKED", f"Gmail OAuth token revoked or expired: {msg}")
            raise GmailOAuthError(f"Gmail OAuth credentials were revoked or expired ({msg}).", 401, "OAUTH_REVOKED") from exc
        except Exception as exc:
            msg = redact_secrets(str(exc), 200)
            row.status = GMAIL_STATUS_ERROR
            row.last_checked_at = utc_now()
            row.last_error_code = "TOKEN_REFRESH_ERROR"
            row.last_error_summary = msg
            db.session.commit()
            raise GmailSendError(msg, classification=CLASS_RETRY, error_code="TOKEN_REFRESH_ERROR") from exc

    return creds, row.connected_email


def send_gmail_message(raw_rfc2822_b64: str) -> str:
    """Send a base64url-encoded RFC-2822 message via the official Gmail API (gmail.send).

    Returns the actual Gmail provider message ``id`` ONLY after Gmail confirms acceptance.
    """
    try:
        creds, _sender = get_valid_google_credentials()
    except GmailOAuthError as exc:
        cls = CLASS_OAUTH_REVOKED if exc.code in {"OAUTH_REVOKED", "OAUTH_TOKEN_EXPIRED", "CREDENTIALS_DECRYPT_FAILED"} else CLASS_FAILED
        raise GmailSendError(str(exc), classification=cls, status_code=exc.status_code, error_code=exc.code) from exc

    try:
        from googleapiclient.discovery import build
        from googleapiclient.errors import HttpError
    except ImportError as exc:
        raise GmailSendError(
            "google-api-python-client is not installed in this environment.",
            classification=CLASS_FAILED,
            error_code="GMAIL_CLIENT_MISSING",
        ) from exc

    try:
        service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        response = service.users().messages().send(userId="me", body={"raw": raw_rfc2822_b64}).execute()
        msg_id = str((response or {}).get("id") or "").strip()
        if not msg_id:
            raise GmailSendError(
                "Gmail API returned an unexpected empty message acceptance response.",
                classification=CLASS_UNCERTAIN,
                error_code="EMPTY_PROVIDER_RESPONSE",
            )
        row = _get_integration_row()
        if row is not None:
            now = utc_now()
            row.last_sent_at = now
            row.last_checked_at = now
            row.last_error_code = None
            row.last_error_summary = None
            db.session.commit()
        return msg_id
    except GmailSendError:
        raise
    except HttpError as exc:
        status = getattr(getattr(exc, "resp", None), "status", None)
        reason = ""
        try:
            content = json.loads((exc.content or b"{}").decode("utf-8", errors="ignore"))
            errors = (content.get("error") or {}).get("errors") or []
            if errors and isinstance(errors[0], dict):
                reason = str(errors[0].get("reason") or "")
        except Exception:
            reason = ""
        safe_msg = redact_secrets(str(exc), 260)
        classification = classify_gmail_error(status, reason, safe_msg)
        if classification == CLASS_OAUTH_REVOKED:
            mark_gmail_revoked(reason or "OAUTH_REVOKED", safe_msg)
        raise GmailSendError(
            safe_msg or f"Gmail API returned HTTP {status}.",
            classification=classification,
            status_code=status,
            error_code=reason or f"HTTP_{status or 'ERROR'}",
        ) from exc
    except Exception as exc:
        safe_msg = redact_secrets(str(exc), 260)
        classification = classify_gmail_error(None, "", safe_msg)
        raise GmailSendError(safe_msg, classification=classification, error_code="NETWORK_OR_SEND_ERROR") from exc


def fetch_incoming_gmail_messages(*, max_results: int = 25, query: str = "in:inbox newer_than:10d") -> list[dict[str, Any]]:
    """Read recent messages via official Gmail API (gmail.readonly ONLY).

    Never modifies, marks read, deletes, or labels messages in the user's mailbox.
    Never downloads attachments. Records incoming polling errors separately so
    outgoing Gmail reminders and Web Push remain completely unaffected.
    """
    row = _get_integration_row()
    if not _is_integration_active(row) or row.status != GMAIL_STATUS_CONNECTED or not row.encrypted_credentials:
        raise GmailOAuthError("Gmail integration is not connected.", 409, "GMAIL_NOT_CONNECTED")
    scopes = [s for s in (row.granted_scopes or "").split() if s]
    if not (row.incoming_read_scope_granted or has_incoming_read_scope(scopes)):
        raise GmailOAuthError(
            "Read-only Gmail scope (gmail.readonly) has not been granted.",
            403,
            "INCOMING_SCOPE_REQUIRED",
        )
    if not row.incoming_reply_enabled:
        return []

    creds, connected_email = get_valid_google_credentials()
    try:
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise GmailOAuthError(
            "google-api-python-client is not installed in this environment.",
            503,
            "GMAIL_CLIENT_MISSING",
        ) from exc

    now = utc_now()
    try:
        service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        listing = service.users().messages().list(
            userId="me",
            q=query,
            maxResults=max(1, min(int(max_results or 25), 100)),
        ).execute()
        refs = (listing or {}).get("messages") or []
        results: list[dict[str, Any]] = []
        for ref in refs:
            msg_id = str((ref or {}).get("id") or "").strip()
            if not msg_id:
                continue
            detail = service.users().messages().get(
                userId="me",
                id=msg_id,
                format="full",
            ).execute()
            if isinstance(detail, dict):
                detail["_configured_mailbox_email"] = connected_email
                results.append(detail)
        row.last_incoming_poll_at = now
        row.last_incoming_error_code = None
        row.last_incoming_error_summary = None
        db.session.commit()
        return results
    except Exception as exc:
        safe_msg = redact_secrets(str(exc), 260)
        row.last_incoming_poll_at = now
        row.last_incoming_error_code = "INCOMING_POLL_ERROR"
        row.last_incoming_error_summary = safe_msg
        db.session.commit()
        raise GmailOAuthError(f"Incoming Gmail poll failed: {safe_msg}", 502, "INCOMING_POLL_ERROR") from exc
