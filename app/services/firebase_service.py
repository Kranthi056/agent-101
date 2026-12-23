"""Server-side Firebase Admin SDK bridge for custom tokens & RTDB events (Phase 4.6).

Zero SQLAlchemy imports. Gracefully reports `NOT_CONFIGURED` when credentials are absent.
Never writes full chat message contents, credentials, or PII into Firebase RTDB.
"""

from __future__ import annotations

import logging
import threading
from datetime import timedelta
from typing import Any, Callable

from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.firebase_repository import FirebaseRepository
from app.repositories.user_repository import UserRepository
from app.services.firebase_core import (
    FIREBASE_STATUS_CONFIGURED,
    FIREBASE_STATUS_ERROR,
    FIREBASE_STATUS_NOT_CONFIGURED,
    build_minimal_realtime_event,
    build_public_web_config,
    compute_presence_expiry,
    derive_firebase_uid,
    get_firebase_config_readiness,
    validate_presence_state,
)
from app.utils.time_utils import ensure_utc, utc_now

logger = logging.getLogger(__name__)

_INIT_LOCK = threading.Lock()
_FIREBASE_APP: Any | None = None


class FirebaseServiceError(Exception):
    def __init__(self, message: str, status_code: int = 400, code: str = "FIREBASE_ERROR") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _get_or_init_firebase_app(config: dict[str, Any]):
    global _FIREBASE_APP
    readiness = get_firebase_config_readiness(config)
    if not readiness["configured"]:
        raise FirebaseServiceError(
            "Firebase Admin SDK is not configured. Missing: " + ", ".join(readiness["missing_keys"]),
            503,
            "FIREBASE_NOT_CONFIGURED",
        )
    try:
        import firebase_admin
        from firebase_admin import credentials
    except ImportError as exc:
        raise FirebaseServiceError(
            "The 'firebase-admin' package is not installed in this environment.",
            503,
            "FIREBASE_SDK_MISSING",
        ) from exc

    with _INIT_LOCK:
        if _FIREBASE_APP is not None:
            return _FIREBASE_APP
        try:
            _FIREBASE_APP = firebase_admin.get_app()
            return _FIREBASE_APP
        except ValueError:
            pass
        cred = credentials.Certificate(str(config["FIREBASE_SERVICE_ACCOUNT_PATH"]).strip())
        _FIREBASE_APP = firebase_admin.initialize_app(
            cred,
            {
                "projectId": str(config["FIREBASE_PROJECT_ID"]).strip(),
                "databaseURL": str(config["FIREBASE_DATABASE_URL"]).strip(),
            },
        )
        return _FIREBASE_APP


def get_firebase_status_snapshot(*, pool: Any | None, config: dict[str, Any], include_admin_details: bool = False) -> dict[str, Any]:
    readiness = get_firebase_config_readiness(config)
    online_count = 0
    if pool is not None:
        try:
            online_count = FirebaseRepository(pool=pool).count_active_presence()
        except Exception:
            online_count = 0
    snap: dict[str, Any] = {
        "status": readiness["status"],
        "configured": readiness["configured"],
        "web_sdk_configured": readiness["web_sdk_configured"],
        "fcm_configured": readiness["fcm_configured"],
        "online_users": online_count if include_admin_details else None,
        "authoritative_identity": "MYSQL",
    }
    if include_admin_details:
        snap["config_readiness"] = readiness
    return snap


def get_public_firebase_web_config(config: dict[str, Any]) -> dict[str, Any]:
    readiness = get_firebase_config_readiness(config)
    return {
        "configured": readiness["web_sdk_configured"],
        "status": FIREBASE_STATUS_CONFIGURED if readiness["web_sdk_configured"] else FIREBASE_STATUS_NOT_CONFIGURED,
        "config": build_public_web_config(config) if readiness["web_sdk_configured"] else None,
    }


def issue_custom_token_for_mysql_user(
    *,
    pool: Any,
    config: dict[str, Any],
    user: Any,
    token_creator: Callable[[str, dict[str, Any]], bytes | str] | None = None,
) -> dict[str, Any]:
    """Mint a Firebase custom token strictly bound to an active, approved MySQL user."""
    if user is None or not getattr(user, "is_active", False):
        raise FirebaseServiceError("Inactive or unauthenticated user cannot obtain a Firebase token.", 403, "USER_INACTIVE")
    mysql_user_id = int(user.id)
    now = utc_now()
    firebase_uid = derive_firebase_uid(mysql_user_id)
    ret_exp = now + timedelta(days=min(max(int(config.get("RETENTION_DAYS", 10)), 1), 10))
    owner_exp = ensure_utc(getattr(user, "expires_at", None))
    if owner_exp is not None and owner_exp < ret_exp:
        ret_exp = owner_exp

    claims = {
        "mysql_uid": mysql_user_id,
        "role": str(getattr(user, "role", "USER")),
        "revoked": False,
        "sv": int(getattr(user, "session_version", 1) or 1),
    }

    if token_creator is not None:
        raw_token = token_creator(firebase_uid, claims)
    else:
        app = _get_or_init_firebase_app(config)
        from firebase_admin import auth

        raw_token = auth.create_custom_token(firebase_uid, developer_claims=claims, app=app)

    token_str = raw_token.decode("utf-8") if isinstance(raw_token, (bytes, bytearray)) else str(raw_token)
    repo = FirebaseRepository(pool=pool)
    repo.upsert_mapping(
        user_id=mysql_user_id,
        firebase_uid=firebase_uid,
        expires_at=ret_exp,
        last_token_issued_at=now,
        now=now,
    )
    AuditLogRepository(pool=pool).record_event(
        actor_identity=str(getattr(user, "email", mysql_user_id)),
        actor_id=mysql_user_id,
        action="FIREBASE_CUSTOM_TOKEN_ISSUED",
        target_type="firebase_user_mapping",
        target_id=firebase_uid,
        status="SUCCESS",
        summary="Issued short-lived custom token bound to authoritative MySQL user.",
    )
    return {
        "custom_token": token_str,
        "firebase_uid": firebase_uid,
        "authoritative_identity": "MYSQL",
        "expires_in_seconds": 3600,
    }


def verify_firebase_id_token_and_check_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    id_token: str,
    token_verifier: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Verify a Firebase ID token and confirm MySQL user is still active and unrevoked."""
    if not id_token or not isinstance(id_token, str):
        raise FirebaseServiceError("Missing Firebase ID token.", 401, "MISSING_TOKEN")
    if token_verifier is not None:
        decoded = token_verifier(id_token)
    else:
        app = _get_or_init_firebase_app(config)
        from firebase_admin import auth

        decoded = auth.verify_id_token(id_token, check_revoked=True, app=app)

    fb_uid = str((decoded or {}).get("uid") or "").strip()
    if not fb_uid:
        raise FirebaseServiceError("Invalid Firebase token payload.", 401, "INVALID_TOKEN")
    mapping = FirebaseRepository(pool=pool).get_by_firebase_uid(fb_uid)
    if mapping is None or mapping.get("revoked_at") is not None:
        raise FirebaseServiceError("Firebase mapping revoked or missing.", 403, "FIREBASE_REVOKED")
    user_row = UserRepository(pool=pool).find_by_id(int(mapping["user_id"]))
    if not user_row or not user_row.get("is_active") or user_row.get("retention_status") != "ACTIVE":
        raise FirebaseServiceError("Authoritative MySQL user is inactive or expired.", 403, "MYSQL_USER_INACTIVE")
    return {"user_id": int(user_row["id"]), "firebase_uid": fb_uid, "role": user_row.get("role")}


def revoke_firebase_user(
    *,
    pool: Any,
    config: dict[str, Any],
    target_user_id: int,
    actor_user: Any | None = None,
    revoker: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Mark mapping revoked in MySQL and revoke Firebase refresh tokens when configured."""
    repo = FirebaseRepository(pool=pool)
    mapping = repo.get_by_user_id(int(target_user_id))
    now = utc_now()
    repo.mark_revoked(int(target_user_id), now=now)
    remote_revoked = False
    fb_uid = mapping.get("firebase_uid") if mapping else derive_firebase_uid(int(target_user_id))

    if revoker is not None:
        revoker(str(fb_uid))
        remote_revoked = True
    elif get_firebase_config_readiness(config)["configured"]:
        try:
            app = _get_or_init_firebase_app(config)
            from firebase_admin import auth, db

            auth.revoke_refresh_tokens(str(fb_uid), app=app)
            db.reference(f"users/{fb_uid}/presence", app=app).set({"state": "OFFLINE", "updated_at": now.isoformat()})
            remote_revoked = True
        except Exception as exc:
            logger.warning("Best-effort Firebase remote revocation failed for %s: %s", fb_uid, exc)

    AuditLogRepository(pool=pool).record_event(
        actor_identity=str(getattr(actor_user, "email", "system")),
        actor_id=getattr(actor_user, "id", None),
        action="FIREBASE_USER_REVOKED",
        target_type="firebase_user_mapping",
        target_id=str(fb_uid),
        status="SUCCESS",
        summary=f"remote_revoked={remote_revoked}",
    )
    return {"revoked": True, "firebase_uid": fb_uid, "remote_revoked": remote_revoked}


def update_user_presence_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    user: Any,
    raw_state: str,
    rtdb_writer: Callable[[str, dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    state = validate_presence_state(raw_state)
    now = utc_now()
    ttl = int(config.get("FIREBASE_PRESENCE_TTL_SECONDS", 180) or 180)
    pres_exp = compute_presence_expiry(ttl_seconds=ttl, now_utc=now) if state != "OFFLINE" else None
    repo = FirebaseRepository(pool=pool)
    repo.expire_stale_presence(now=now)

    mapping = repo.get_by_user_id(int(user.id))
    fb_uid = str(mapping["firebase_uid"]) if mapping else derive_firebase_uid(int(user.id))
    if mapping is None:
        ret_exp = now + timedelta(days=min(max(int(config.get("RETENTION_DAYS", 10)), 1), 10))
        repo.upsert_mapping(user_id=int(user.id), firebase_uid=fb_uid, expires_at=ret_exp, now=now)
    repo.update_presence(user_id=int(user.id), presence_state=state, presence_expires_at=pres_exp, now=now)

    payload = {
        "state": state,
        "updated_at": now.isoformat(),
        "expires_at": pres_exp.isoformat() if pres_exp else None,
    }
    if rtdb_writer is not None:
        rtdb_writer(f"users/{fb_uid}/presence", payload)
    elif get_firebase_config_readiness(config)["configured"]:
        try:
            app = _get_or_init_firebase_app(config)
            from firebase_admin import db

            db.reference(f"users/{fb_uid}/presence", app=app).set(payload)
        except Exception:
            logger.debug("Best-effort RTDB presence write failed.", exc_info=True)
    return {"firebase_uid": fb_uid, **payload}


def publish_realtime_event_from_config(
    *,
    pool: Any,
    config: dict[str, Any],
    user_id: int,
    event_type: str,
    payload: dict[str, Any] | None = None,
    rtdb_writer: Callable[[str, dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Emit a privacy-minimized notification event to Firebase RTDB (best-effort)."""
    envelope = build_minimal_realtime_event(event_type=event_type, payload=payload)
    mapping = FirebaseRepository(pool=pool).get_by_user_id(int(user_id))
    if mapping is not None and mapping.get("revoked_at") is not None:
        return {"published": False, "reason": "USER_REVOKED"}
    fb_uid = str(mapping["firebase_uid"]) if mapping else derive_firebase_uid(int(user_id))
    path = f"users/{fb_uid}/events/{envelope['event_id']}"

    if rtdb_writer is not None:
        rtdb_writer(path, envelope)
        return {"published": True, "path": path, "event": envelope}

    readiness = get_firebase_config_readiness(config)
    if not readiness["configured"]:
        return {"published": False, "reason": FIREBASE_STATUS_NOT_CONFIGURED, "event": envelope}
    try:
        app = _get_or_init_firebase_app(config)
        from firebase_admin import db

        db.reference(path, app=app).set(envelope)
        return {"published": True, "path": path, "event": envelope}
    except Exception as exc:
        logger.warning("RTDB event publish failed for %s: %s", fb_uid, exc)
        return {"published": False, "reason": FIREBASE_STATUS_ERROR, "error": str(exc)[:180]}
