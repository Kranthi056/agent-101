"""Pure-stdlib Firebase Auth bridge & RTDB real-time helpers (Phase 4.6).

Zero Flask, SQLAlchemy, or firebase-admin imports so unit tests run standalone.
MySQL remains authoritative for user identity, roles, approval, and revocation.
"""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

FIREBASE_STATUS_NOT_CONFIGURED = "NOT_CONFIGURED"
FIREBASE_STATUS_CONFIGURED = "CONFIGURED"
FIREBASE_STATUS_CONNECTED = "CONNECTED"
FIREBASE_STATUS_ERROR = "ERROR"

VALID_PRESENCE_STATES: frozenset[str] = frozenset({"ONLINE", "AWAY", "OFFLINE"})
ALLOWED_RTDB_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "AI_RESPONSE_READY",
        "CHAT_STATUS_CHANGED",
        "PENDING_UPDATE_CHANGED",
        "NOTIFICATION_CREATED",
        "MONITORING_STATUS_CHANGED",
        "SESSION_REVOKED",
    }
)
ALLOWED_EVENT_META_KEYS: frozenset[str] = frozenset(
    {"conversation_uid", "job_uid", "asset_code", "notification_id", "update_id", "status", "channel"}
)

_UID_SAFE_RE = re.compile(r"^[A-Za-z0-9:_-]{4,128}$")
_CONTROL_RE = re.compile(r"[\r\n\x00-\x1f\x7f]")


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def derive_firebase_uid(mysql_user_id: int, *, namespace: str = "agent5") -> str:
    """Derive a deterministic, non-PII Firebase Auth UID from a MySQL user ID."""
    uid_int = int(mysql_user_id)
    if uid_int <= 0:
        raise ValueError("mysql_user_id must be a positive integer.")
    ns = re.sub(r"[^a-z0-9_-]", "", (namespace or "agent5").lower())[:24] or "agent5"
    digest = hashlib.sha256(f"{ns}:user:{uid_int}".encode("utf-8")).hexdigest()[:20]
    candidate = f"{ns}_u{uid_int}_{digest}"
    if not _UID_SAFE_RE.match(candidate):
        raise ValueError("Derived Firebase UID failed validation.")
    return candidate


def validate_database_url(url: str | None) -> tuple[bool, str | None]:
    raw = (url or "").strip()
    if not raw or _CONTROL_RE.search(raw):
        return False, "FIREBASE_DATABASE_URL is missing or invalid."
    parsed = urlparse(raw)
    if parsed.scheme != "https" or not parsed.netloc:
        return False, "FIREBASE_DATABASE_URL must be a valid HTTPS URL."
    host = (parsed.hostname or "").lower()
    if not (host.endswith(".firebaseio.com") or host.endswith(".firebasedatabase.app")):
        return False, "FIREBASE_DATABASE_URL must point to a Firebase Realtime Database host."
    return True, None


def get_firebase_config_readiness(config: dict[str, Any]) -> dict[str, Any]:
    """Return non-secret readiness flags for Firebase Admin SDK, RTDB, and Web SDK."""
    project_id = str(config.get("FIREBASE_PROJECT_ID", "") or "").strip()
    sa_path = str(config.get("FIREBASE_SERVICE_ACCOUNT_PATH", "") or "").strip()
    db_url = str(config.get("FIREBASE_DATABASE_URL", "") or "").strip()
    db_ok, _ = validate_database_url(db_url) if db_url else (False, "MISSING")
    sa_exists = bool(sa_path and os.path.isfile(sa_path))

    web_api_key = bool(str(config.get("FIREBASE_WEB_API_KEY", "") or "").strip())
    web_auth_domain = bool(str(config.get("FIREBASE_WEB_AUTH_DOMAIN", "") or "").strip())
    web_app_id = bool(str(config.get("FIREBASE_WEB_APP_ID", "") or "").strip())
    web_sender_id = bool(str(config.get("FIREBASE_WEB_MESSAGING_SENDER_ID", "") or "").strip())
    web_sdk_ready = bool(web_api_key and web_auth_domain and web_app_id and project_id)
    fcm_flag = bool(config.get("FCM_ENABLED", False))

    missing: list[str] = []
    if not project_id:
        missing.append("FIREBASE_PROJECT_ID")
    if not sa_exists:
        missing.append("FIREBASE_SERVICE_ACCOUNT_PATH")
    if not db_ok:
        missing.append("FIREBASE_DATABASE_URL")

    admin_ready = bool(project_id and sa_exists and db_ok)
    return {
        "configured": admin_ready,
        "status": FIREBASE_STATUS_CONFIGURED if admin_ready else FIREBASE_STATUS_NOT_CONFIGURED,
        "project_id_set": bool(project_id),
        "service_account_file_present": sa_exists,
        "database_url_valid": db_ok,
        "web_sdk_configured": web_sdk_ready,
        "fcm_configured": bool(admin_ready and fcm_flag and web_sender_id),
        "missing_keys": missing,
    }


def build_public_web_config(config: dict[str, Any]) -> dict[str, Any]:
    """Return ONLY browser-safe public Firebase Web SDK configuration (never service account)."""
    return {
        "apiKey": str(config.get("FIREBASE_WEB_API_KEY", "") or "").strip() or None,
        "authDomain": str(config.get("FIREBASE_WEB_AUTH_DOMAIN", "") or "").strip() or None,
        "databaseURL": str(config.get("FIREBASE_DATABASE_URL", "") or "").strip() or None,
        "projectId": str(config.get("FIREBASE_PROJECT_ID", "") or "").strip() or None,
        "storageBucket": str(config.get("FIREBASE_WEB_STORAGE_BUCKET", "") or "").strip() or None,
        "messagingSenderId": str(config.get("FIREBASE_WEB_MESSAGING_SENDER_ID", "") or "").strip() or None,
        "appId": str(config.get("FIREBASE_WEB_APP_ID", "") or "").strip() or None,
    }


def build_minimal_realtime_event(
    *,
    event_type: str,
    payload: dict[str, Any] | None = None,
    event_id: str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Build a privacy-minimized RTDB notification envelope containing IDs only (never message bodies)."""
    etype = str(event_type or "").strip().upper()
    if etype not in ALLOWED_RTDB_EVENT_TYPES:
        raise ValueError(f"Disallowed realtime event type: {etype}")
    ref = _ensure_utc(now_utc) or datetime.now(timezone.utc)
    meta: dict[str, str] = {}
    if isinstance(payload, dict):
        for k, v in payload.items():
            if k not in ALLOWED_EVENT_META_KEYS or v is None:
                continue
            cleaned = _CONTROL_RE.sub("", str(v)).strip()[:120]
            if cleaned:
                meta[k] = cleaned
    return {
        "event_id": event_id or str(uuid.uuid4()),
        "event_type": etype,
        "meta": meta,
        "created_at": ref.isoformat(),
        "ttl_seconds": 600,
    }


def validate_presence_state(raw_state: Any) -> str:
    cleaned = str(raw_state or "").strip().upper()
    if cleaned not in VALID_PRESENCE_STATES:
        raise ValueError("presence_state must be one of: ONLINE, AWAY, OFFLINE.")
    return cleaned


def is_presence_active(presence_state: str | None, presence_expires_at: datetime | None, *, now_utc: datetime | None = None) -> bool:
    if str(presence_state or "").upper() not in {"ONLINE", "AWAY"}:
        return False
    exp = _ensure_utc(presence_expires_at)
    ref = _ensure_utc(now_utc) or datetime.now(timezone.utc)
    return exp is not None and exp > ref


def compute_presence_expiry(*, ttl_seconds: int = 180, now_utc: datetime | None = None) -> datetime:
    ref = _ensure_utc(now_utc) or datetime.now(timezone.utc)
    safe_ttl = max(30, min(int(ttl_seconds or 180), 900))
    return ref + timedelta(seconds=safe_ttl)
