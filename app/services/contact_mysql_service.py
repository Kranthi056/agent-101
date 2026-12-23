"""Pure-PyMySQL authorised contact & channel verification service (Phase 4.8.1).

Zero SQLAlchemy imports. Mirrors the exact security guarantees and API response
contracts of the legacy SQLite contact endpoints and verification_service:
- Cryptographically secure tokens (`secrets.token_urlsafe`) and 6-digit OTPs (`secrets.randbelow`).
- Only keyed HMAC-SHA256 hashes (`hmac_v2:` prefix) bound to `(secret_key, salt, contact_id,
  channel, purpose, target_identity, raw_secret)` are written for new challenges (fails closed
  if no server secret is configured). Legacy unprefixed salted SHA-256 verification is gated
  behind `ALLOW_LEGACY_SHA256_VERIFY` for a smooth transition window.
- Constant-time hash comparison (`hmac.compare_digest`).
- Single-use atomic claim, expiry, attempt limit with lockout, resend cooldown, hourly cap.
- Independent email and phone verification channels.
- Safe replacement identity workflow (old verified channel remains active until replacement verifies).
- Strict 10-day retention cap aligned to parent contact expiry.
- Honest delivery status: reports NOT_CONFIGURED when no email/SMS provider is wired.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import os
import re
import secrets
from typing import Any, Mapping

from app.repositories.asset_access_repository import AssetAccessRepository
from app.repositories.asset_repository import AssetRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.contact_repository import (
    ContactRepository,
    is_email_verified_authoritative,
    is_phone_verified_authoritative,
    serialize_challenge_safe_dict,
    serialize_contact_dict,
)
from app.repositories.workbook_repository import WorkbookRepository
from app.services.audit_mysql_service import record_audit_event_mysql
from app.services.authorization_mysql_service import ALLOWED_CONTACT_ROLES
from app.utils.time_utils import compute_expiry, ensure_utc, is_expired, utc_now
from database.exceptions import DatabaseQueryError
from database.transaction import transaction


def _is_duplicate_key_error(exc: BaseException) -> bool:
    name = exc.__class__.__name__
    msg = str(exc).lower()
    return "integrity" in name.lower() or "1062" in msg or "duplicate entry" in msg

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^\+?[0-9\s\-()]{7,20}$")
OTP_RE = re.compile(r"^\d{6}$")

ALLOWED_ASSET_SCOPE_MODES: frozenset[str] = frozenset({"ASSIGNED_ONLY", "ALL"})
ALLOWED_ACCESS_LEVELS: frozenset[str] = frozenset({"READ", "SUBMIT", "MANAGE"})


class ContactMySQLError(ValueError):
    """Domain error carrying an HTTP status code for dashboard contact APIs."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def normalize_email(raw: str | None) -> str | None:
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        return None
    if not EMAIL_RE.match(cleaned) or len(cleaned) > 255:
        raise ContactMySQLError("Invalid email address format.", 400)
    return cleaned


def normalize_phone(raw: str | None) -> str | None:
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    if not PHONE_RE.match(cleaned) or len(cleaned) > 32:
        raise ContactMySQLError("Invalid phone number format.", 400)
    return cleaned


HMAC_V2_PREFIX = "hmac_v2:"


def resolve_contact_hmac_secret(config: Mapping[str, Any] | None = None) -> str:
    """Resolve the server-side HMAC secret strictly from config/env (fail closed if missing)."""
    cfg = config or {}
    secret = str(
        cfg.get("OTP_HMAC_SECRET")
        or os.getenv("OTP_HMAC_SECRET")
        or cfg.get("SECRET_KEY")
        or os.getenv("SECRET_KEY")
        or ""
    ).strip()
    if not secret:
        raise ContactMySQLError(
            "Server HMAC secret is not configured (set OTP_HMAC_SECRET or SECRET_KEY).",
            500,
        )
    return secret


def compute_contact_secret_hmac(
    *,
    secret_key: str,
    salt: str,
    contact_id: int,
    channel: str,
    purpose: str,
    target_identity: str,
    raw_secret: str,
) -> str:
    """Compute context-bound HMAC-SHA256 digest (`hmac_v2:<hex>`) for a contact verification secret."""
    if not secret_key:
        raise ContactMySQLError("Server HMAC secret is required.", 500)
    chan = str(channel or "").strip().upper()
    purp = str(purpose or "").strip().upper()
    target = str(target_identity or "").strip().lower() if chan == "EMAIL" else str(target_identity or "").strip()
    message = f"{salt}|{int(contact_id)}|{chan}|{purp}|{target}|{raw_secret}".encode("utf-8")
    digest = hmac.new(secret_key.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return f"{HMAC_V2_PREFIX}{digest}"


def hash_contact_secret(
    *,
    raw_secret: str,
    contact_id: int,
    channel: str,
    purpose: str,
    target_identity: str,
    config: Mapping[str, Any] | None = None,
    salt: str | None = None,
) -> tuple[str, str]:
    """Generate a random salt (if omitted) and return `(salt, hmac_v2:<hex>)`."""
    secret_key = resolve_contact_hmac_secret(config)
    effective_salt = salt or secrets.token_hex(16)
    digest = compute_contact_secret_hmac(
        secret_key=secret_key,
        salt=effective_salt,
        contact_id=contact_id,
        channel=channel,
        purpose=purpose,
        target_identity=target_identity,
        raw_secret=raw_secret,
    )
    return effective_salt, digest


def verify_contact_secret_hash(
    *,
    raw_secret: str,
    salt: str,
    expected_hash: str,
    contact_id: int,
    channel: str,
    purpose: str,
    target_identity: str,
    config: Mapping[str, Any] | None = None,
    allow_legacy_sha256: bool | None = None,
) -> bool:
    """Verify `hmac_v2:` hashes with context binding, or legacy salted SHA-256 during transition."""
    stored = str(expected_hash or "")
    if stored.startswith(HMAC_V2_PREFIX):
        secret_key = resolve_contact_hmac_secret(config)
        computed = compute_contact_secret_hmac(
            secret_key=secret_key,
            salt=salt,
            contact_id=contact_id,
            channel=channel,
            purpose=purpose,
            target_identity=target_identity,
            raw_secret=raw_secret,
        )
        return hmac.compare_digest(computed, stored)

    cfg = config or {}
    if allow_legacy_sha256 is None:
        raw_flag = cfg.get("ALLOW_LEGACY_SHA256_VERIFY", True)
        allow_legacy_sha256 = bool(raw_flag) if isinstance(raw_flag, bool) else str(raw_flag).strip().lower() not in ("0", "false", "no", "off")
    if not allow_legacy_sha256:
        return False
    return verify_secret_hash(raw_secret, salt, stored)


def hash_secret_with_salt(raw_secret: str, salt: str | None = None) -> tuple[str, str]:
    """Legacy transition helper for unprefixed salted SHA-256 hashes (do not use for new challenges)."""
    effective_salt = salt or secrets.token_hex(16)
    digest = hashlib.sha256(f"{effective_salt}:{raw_secret}".encode("utf-8")).hexdigest()
    return effective_salt, digest


def verify_secret_hash(raw_secret: str, salt: str, expected_hash: str) -> bool:
    """Legacy constant-time verifier for pre-Phase-4.8.2 unprefixed salted SHA-256 hashes."""
    _, computed = hash_secret_with_salt(raw_secret, salt=salt)
    return hmac.compare_digest(computed, expected_hash)


def _generate_email_token() -> str:
    return secrets.token_urlsafe(32)


def _generate_phone_otp() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _cap_expiry(base_expiry: dt.datetime, parent_expiry: Any | None) -> dt.datetime:
    base_utc = ensure_utc(base_expiry) or compute_expiry(utc_now(), 10)
    parent_utc = ensure_utc(parent_expiry) if isinstance(parent_expiry, dt.datetime) else None
    if parent_utc is not None:
        return min(base_utc, parent_utc)
    return base_utc


def _iso(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, (dt.datetime, dt.date)):
        return val.isoformat()
    return str(val)


def _serialize_audit_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]) if row.get("id") is not None else None,
        "timestamp": _iso(row.get("timestamp")),
        "actor_identity": row.get("actor_identity"),
        "actor_id": row.get("actor_id"),
        "action": row.get("action"),
        "target_type": row.get("target_type"),
        "target_id": row.get("target_id"),
        "status": row.get("status"),
        "action_summary": row.get("action_summary"),
        "expires_at": _iso(row.get("expires_at")),
    }


def _assigned_codes_map(
    access_repo: AssetAccessRepository,
    contact_ids: list[int],
    *,
    now: dt.datetime,
    connection: Any | None = None,
) -> dict[int, list[str]]:
    result: dict[int, list[str]] = {int(cid): [] for cid in contact_ids}
    for cid in contact_ids:
        codes = access_repo.get_permitted_asset_codes_for_contact(int(cid), now=now, connection=connection)
        result[int(cid)] = sorted(codes)
    return result


def get_delivery_status_flags_mysql(config: Mapping[str, Any] | None = None) -> dict[str, bool]:
    cfg = config or {}
    return {
        "email_provider_configured": bool(cfg.get("EMAIL_PROVIDER_CONFIGURED", False)),
        "sms_provider_configured": bool(cfg.get("SMS_PROVIDER_CONFIGURED", False)),
    }


def _replace_contact_assets_in_tx(
    *,
    pool: Any,
    contact_row: Mapping[str, Any],
    asset_codes: list[str],
    access_level: str,
    actor_user_id: int | None,
    now: dt.datetime,
    connection: Any,
) -> list[str]:
    cleaned_codes = sorted({str(c).strip() for c in asset_codes if str(c).strip()})
    level = access_level if access_level in ALLOWED_ACCESS_LEVELS else "READ"

    access_repo = AssetAccessRepository(pool=pool)
    access_repo.revoke_all_for_contact(int(contact_row["id"]), connection=connection)

    asset_id_map: dict[str, int] = {}
    if cleaned_codes:
        active_wb = WorkbookRepository(pool=pool).get_active_workbook(now=now, connection=connection)
        if active_wb is not None:
            matched = AssetRepository(pool=pool).list_by_codes(
                str(active_wb["id"]), set(cleaned_codes), now=now, connection=connection
            )
            asset_id_map = {str(a["asset_id"]): int(a["id"]) for a in matched}

    exp = _cap_expiry(compute_expiry(now, 10), contact_row.get("expires_at"))
    for code in cleaned_codes:
        access_repo.grant_contact_access(
            contact_id=int(contact_row["id"]),
            asset_code=code[:100],
            expires_at=exp,
            access_level=level,
            asset_id=asset_id_map.get(code),
            granted_by_user_id=actor_user_id,
            now=now,
            connection=connection,
        )
    return cleaned_codes


def list_contacts_mysql(
    *,
    pool: Any,
    config: Mapping[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    ts = ensure_utc(now) or utc_now()
    contact_repo = ContactRepository(pool=pool)
    access_repo = AssetAccessRepository(pool=pool)
    rows = contact_repo.list_active(now=ts)
    codes_map = _assigned_codes_map(access_repo, [int(r["id"]) for r in rows], now=ts)
    items = [serialize_contact_dict(r, assigned_assets=codes_map.get(int(r["id"]), [])) for r in rows]
    return {
        "items": items,
        "total": len(items),
        "delivery_status": get_delivery_status_flags_mysql(config),
    }


def get_contact_detail_mysql(
    *,
    pool: Any,
    contact_id: int,
    config: Mapping[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    ts = ensure_utc(now) or utc_now()
    contact_repo = ContactRepository(pool=pool)
    contact = contact_repo.find_by_id(contact_id, now=ts)
    if contact is None:
        raise ContactMySQLError("Contact not found or expired.", 404)
    assigned = sorted(
        AssetAccessRepository(pool=pool).get_permitted_asset_codes_for_contact(int(contact["id"]), now=ts)
    )
    challenges = [
        serialize_challenge_safe_dict(ch)
        for ch in contact_repo.list_challenges_for_contact(int(contact["id"]), limit=10, now=ts)
    ]
    return {
        "contact": serialize_contact_dict(contact, assigned_assets=assigned),
        "challenges": challenges,
        "delivery_status": get_delivery_status_flags_mysql(config),
    }


def create_contact_mysql(
    *,
    pool: Any,
    payload: Mapping[str, Any],
    actor: Any,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    ts = ensure_utc(now) or utc_now()
    name = str(payload.get("contact_name", "")).strip()
    role = str(payload.get("role", "NOTIFY_ONLY")).upper().strip()
    scope_mode = str(payload.get("asset_scope_mode", "ASSIGNED_ONLY")).upper().strip()
    raw_assets = payload.get("assigned_assets", [])

    if not name:
        raise ContactMySQLError("Contact name is required.", 400)
    if role not in ALLOWED_CONTACT_ROLES:
        raise ContactMySQLError("Invalid contact role.", 400)
    if scope_mode not in ALLOWED_ASSET_SCOPE_MODES:
        raise ContactMySQLError("Invalid asset scope mode.", 400)
    if not isinstance(raw_assets, list):
        raise ContactMySQLError("assigned_assets must be a list of asset IDs.", 400)

    email = normalize_email(payload.get("email_address"))
    phone = normalize_phone(payload.get("phone_number"))
    if not email and not phone:
        raise ContactMySQLError("Provide at least an email address or phone number.", 400)

    email_opt_in = payload.get("email_notifications_enabled", False)
    if not isinstance(email_opt_in, bool):
        raise ContactMySQLError("email_notifications_enabled must be a boolean.", 400)

    contact_repo = ContactRepository(pool=pool)
    actor_id = getattr(actor, "id", None)
    actor_email = getattr(actor, "email", "") or ""
    exp = compute_expiry(ts, 10)

    try:
        with transaction(pool=pool) as conn:
            if email and contact_repo.find_by_email(email, connection=conn) is not None:
                raise ContactMySQLError("A contact with this email address already exists.", 409)
            if phone and contact_repo.find_by_phone(phone, connection=conn) is not None:
                raise ContactMySQLError("A contact with this phone number already exists.", 409)

            new_id = contact_repo.create_contact(
                {
                    "contact_name": name[:200],
                    "email_address": email,
                    "phone_number": phone,
                    "email_verified": False,
                    "phone_verified": False,
                    "role": role,
                    "asset_scope_mode": scope_mode,
                    "email_notifications_enabled": email_opt_in,
                    "is_active": True,
                    "verified_at": None,
                    "created_at": ts,
                    "updated_at": ts,
                    "expires_at": exp,
                },
                now=ts,
                connection=conn,
            )
            contact = contact_repo.find_by_id(new_id, now=ts, connection=conn)
            assert contact is not None
            assigned: list[str] = []
            if raw_assets:
                assigned = _replace_contact_assets_in_tx(
                    pool=pool,
                    contact_row=contact,
                    asset_codes=raw_assets,
                    access_level="READ",
                    actor_user_id=actor_id,
                    now=ts,
                    connection=conn,
                )
            record_audit_event_mysql(
                pool=pool,
                actor_email=actor_email,
                action="CONTACT_CREATED",
                entity_type="authorised_contact",
                entity_id=str(new_id),
                status="SUCCESS",
                summary=f"Added contact '{name[:200]}' role={role} scope={scope_mode} (unverified)",
                actor_id=actor_id,
                now=ts,
                connection=conn,
            )
            return {"contact": serialize_contact_dict(contact, assigned_assets=assigned)}
    except ContactMySQLError:
        raise
    except DatabaseQueryError as exc:
        if _is_duplicate_key_error(exc):
            raise ContactMySQLError(
                "A contact with this email address or phone number already exists.", 409
            ) from exc
        raise


def update_contact_mysql(
    *,
    pool: Any,
    contact_id: int,
    payload: Mapping[str, Any],
    actor: Any,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    ts = ensure_utc(now) or utc_now()
    contact_repo = ContactRepository(pool=pool)
    actor_id = getattr(actor, "id", None)
    actor_email = getattr(actor, "email", "") or ""

    try:
        with transaction(pool=pool) as conn:
            contact = contact_repo.find_by_id(contact_id, now=ts, connection=conn)
            if contact is None:
                raise ContactMySQLError("Contact not found or expired.", 404)

            updates: dict[str, Any] = {}
            audit_actions: list[tuple[str, str]] = []

            if "contact_name" in payload:
                name = str(payload.get("contact_name", "")).strip()
                if not name:
                    raise ContactMySQLError("Contact name cannot be empty.", 400)
                updates["contact_name"] = name[:200]

            if "role" in payload:
                role = str(payload.get("role", "")).upper().strip()
                if role not in ALLOWED_CONTACT_ROLES:
                    raise ContactMySQLError("Invalid contact role.", 400)
                if role != contact.get("role"):
                    audit_actions.append(("ROLE_CHANGED", f"Role changed {contact.get('role')} -> {role}"))
                    updates["role"] = role

            if "asset_scope_mode" in payload:
                scope_mode = str(payload.get("asset_scope_mode", "")).upper().strip()
                if scope_mode not in ALLOWED_ASSET_SCOPE_MODES:
                    raise ContactMySQLError("Invalid asset scope mode.", 400)
                if scope_mode != contact.get("asset_scope_mode"):
                    audit_actions.append(
                        (
                            "ASSET_ACCESS_UPDATED",
                            f"Asset scope changed {contact.get('asset_scope_mode')} -> {scope_mode}",
                        )
                    )
                    updates["asset_scope_mode"] = scope_mode

            if "email_notifications_enabled" in payload:
                opt_in = payload.get("email_notifications_enabled")
                if not isinstance(opt_in, bool):
                    raise ContactMySQLError("email_notifications_enabled must be a boolean.", 400)
                if opt_in != bool(contact.get("email_notifications_enabled", False)):
                    updates["email_notifications_enabled"] = opt_in
                    audit_actions.append(
                        (
                            "EMAIL_NOTIFICATIONS_PREFERENCE",
                            f"Email notifications set to {'ENABLED' if opt_in else 'DISABLED'}",
                        )
                    )

            effective_email = contact.get("email_address")
            effective_phone = contact.get("phone_number")

            if "email_address" in payload:
                new_email = normalize_email(payload.get("email_address"))
                if new_email != contact.get("email_address"):
                    if is_email_verified_authoritative(contact):
                        raise ContactMySQLError(
                            "Verified email cannot be overwritten directly. "
                            "Use the Replacement Identity workflow to verify the new email first.",
                            409,
                        )
                    if new_email and contact_repo.find_by_email(new_email, exclude_id=contact_id, connection=conn):
                        raise ContactMySQLError("Another contact already uses this email address.", 409)
                    updates["email_address"] = new_email
                    updates["email_verified"] = False
                    updates["email_verified_at"] = None
                    updates["pending_email"] = None
                    effective_email = new_email
                    contact_repo.invalidate_open_challenges(contact_id, channel="EMAIL", connection=conn)
                    audit_actions.append(("CONTACT_UPDATED", "Updated unverified email address"))

            if "phone_number" in payload:
                new_phone = normalize_phone(payload.get("phone_number"))
                if new_phone != contact.get("phone_number"):
                    if is_phone_verified_authoritative(contact):
                        raise ContactMySQLError(
                            "Verified phone number cannot be overwritten directly. "
                            "Use the Replacement Identity workflow to verify the new number first.",
                            409,
                        )
                    if new_phone and contact_repo.find_by_phone(new_phone, exclude_id=contact_id, connection=conn):
                        raise ContactMySQLError("Another contact already uses this phone number.", 409)
                    updates["phone_number"] = new_phone
                    updates["phone_verified"] = False
                    updates["phone_verified_at"] = None
                    updates["pending_phone"] = None
                    effective_phone = new_phone
                    contact_repo.invalidate_open_challenges(contact_id, channel="PHONE", connection=conn)
                    audit_actions.append(("CONTACT_UPDATED", "Updated unverified phone number"))

            if not effective_email and not effective_phone:
                raise ContactMySQLError("Contact must keep at least an email address or phone number.", 400)

            if "is_active" in payload:
                is_active_val = payload.get("is_active")
                if not isinstance(is_active_val, bool):
                    raise ContactMySQLError("is_active must be a boolean.", 400)
                verified_any = is_email_verified_authoritative(contact) or is_phone_verified_authoritative(contact)
                if bool(contact.get("is_active", True)) and not is_active_val:
                    if verified_any:
                        reason = str(payload.get("reason", "")).strip()
                        if payload.get("confirmed") is not True or not reason:
                            raise ContactMySQLError(
                                "Disabling a verified contact requires explicit confirmation and a reason.",
                                400,
                            )
                        audit_actions.append(("EMERGENCY_CONTACT_DISABLED", reason[:300]))
                    contact_repo.invalidate_open_challenges(contact_id, connection=conn)
                updates["is_active"] = is_active_val

            updates["updated_at"] = ts
            contact_repo.update_contact(contact_id, updates, now=ts, connection=conn)
            reloaded = contact_repo.find_by_id(contact_id, now=ts, connection=conn) or {**contact, **updates}

            if not audit_actions:
                audit_actions.append(("CONTACT_UPDATED", f"Updated contact '{reloaded.get('contact_name')}'"))
            for action, summary in audit_actions:
                record_audit_event_mysql(
                    pool=pool,
                    actor_email=actor_email,
                    action=action,
                    entity_type="authorised_contact",
                    entity_id=str(contact_id),
                    status="SUCCESS",
                    summary=summary,
                    actor_id=actor_id,
                    now=ts,
                    connection=conn,
                )

            assigned = sorted(
                AssetAccessRepository(pool=pool).get_permitted_asset_codes_for_contact(
                    contact_id, now=ts, connection=conn
                )
            )
            return {"contact": serialize_contact_dict(reloaded, assigned_assets=assigned)}
    except ContactMySQLError:
        raise
    except DatabaseQueryError as exc:
        if _is_duplicate_key_error(exc):
            raise ContactMySQLError(
                "A contact with this email address or phone number already exists.", 409
            ) from exc
        raise


def enable_contact_mysql(
    *,
    pool: Any,
    contact_id: int,
    actor: Any,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    ts = ensure_utc(now) or utc_now()
    contact_repo = ContactRepository(pool=pool)
    actor_id = getattr(actor, "id", None)
    actor_email = getattr(actor, "email", "") or ""
    with transaction(pool=pool) as conn:
        contact = contact_repo.find_by_id(contact_id, now=ts, connection=conn)
        if contact is None:
            raise ContactMySQLError("Contact not found or expired.", 404)
        contact_repo.update_contact(contact_id, {"is_active": True, "updated_at": ts}, now=ts, connection=conn)
        record_audit_event_mysql(
            pool=pool,
            actor_email=actor_email,
            action="CONTACT_ENABLED",
            entity_type="authorised_contact",
            entity_id=str(contact_id),
            status="SUCCESS",
            summary=f"Enabled contact '{contact.get('contact_name')}'",
            actor_id=actor_id,
            now=ts,
            connection=conn,
        )
        reloaded = contact_repo.find_by_id(contact_id, now=ts, connection=conn) or {**contact, "is_active": True}
        assigned = sorted(
            AssetAccessRepository(pool=pool).get_permitted_asset_codes_for_contact(
                contact_id, now=ts, connection=conn
            )
        )
        return {"contact": serialize_contact_dict(reloaded, assigned_assets=assigned), "message": "Contact enabled."}


def disable_contact_mysql(
    *,
    pool: Any,
    contact_id: int,
    payload: Mapping[str, Any],
    actor: Any,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    ts = ensure_utc(now) or utc_now()
    contact_repo = ContactRepository(pool=pool)
    actor_id = getattr(actor, "id", None)
    actor_email = getattr(actor, "email", "") or ""
    with transaction(pool=pool) as conn:
        contact = contact_repo.find_by_id(contact_id, now=ts, connection=conn)
        if contact is None:
            raise ContactMySQLError("Contact not found or expired.", 404)
        reason = str(payload.get("reason", "")).strip()
        verified_any = is_email_verified_authoritative(contact) or is_phone_verified_authoritative(contact)
        is_verified_active = bool(contact.get("is_active", True)) and verified_any
        if is_verified_active and (payload.get("confirmed") is not True or not reason):
            raise ContactMySQLError(
                "Emergency disable of a verified contact requires explicit confirmation and a reason.",
                400,
            )
        contact_repo.update_contact(contact_id, {"is_active": False, "updated_at": ts}, now=ts, connection=conn)
        contact_repo.invalidate_open_challenges(contact_id, connection=conn)
        action = "EMERGENCY_CONTACT_DISABLED" if is_verified_active else "CONTACT_DISABLED"
        summary = (
            f"Emergency disabled verified contact '{contact.get('contact_name')}': {reason[:240]}"
            if is_verified_active
            else f"Disabled contact '{contact.get('contact_name')}'"
        )
        record_audit_event_mysql(
            pool=pool,
            actor_email=actor_email,
            action=action,
            entity_type="authorised_contact",
            entity_id=str(contact_id),
            status="SUCCESS",
            summary=summary,
            actor_id=actor_id,
            now=ts,
            connection=conn,
        )
        reloaded = contact_repo.find_by_id(contact_id, now=ts, connection=conn) or {**contact, "is_active": False}
        assigned = sorted(
            AssetAccessRepository(pool=pool).get_permitted_asset_codes_for_contact(
                contact_id, now=ts, connection=conn
            )
        )
        return {"contact": serialize_contact_dict(reloaded, assigned_assets=assigned), "message": "Contact disabled."}


def assign_contact_assets_mysql(
    *,
    pool: Any,
    contact_id: int,
    payload: Mapping[str, Any],
    actor: Any,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    ts = ensure_utc(now) or utc_now()
    contact_repo = ContactRepository(pool=pool)
    actor_id = getattr(actor, "id", None)
    actor_email = getattr(actor, "email", "") or ""
    with transaction(pool=pool) as conn:
        contact = contact_repo.find_by_id(contact_id, now=ts, connection=conn)
        if contact is None:
            raise ContactMySQLError("Contact not found or expired.", 404)

        scope_mode = str(payload.get("asset_scope_mode", contact.get("asset_scope_mode") or "ASSIGNED_ONLY")).upper().strip()
        if scope_mode not in ALLOWED_ASSET_SCOPE_MODES:
            raise ContactMySQLError("Invalid asset scope mode. Expected ASSIGNED_ONLY or ALL.", 400)
        raw_assets = payload.get("assigned_assets", [])
        if not isinstance(raw_assets, list):
            raise ContactMySQLError("assigned_assets must be a list of asset codes.", 400)
        access_level = str(payload.get("access_level", "READ")).upper().strip()
        if access_level not in ALLOWED_ACCESS_LEVELS:
            raise ContactMySQLError("Invalid access level. Expected READ, SUBMIT, or MANAGE.", 400)

        contact_repo.update_contact(
            contact_id, {"asset_scope_mode": scope_mode, "updated_at": ts}, now=ts, connection=conn
        )
        assigned = _replace_contact_assets_in_tx(
            pool=pool,
            contact_row=contact,
            asset_codes=raw_assets,
            access_level=access_level,
            actor_user_id=actor_id,
            now=ts,
            connection=conn,
        )
        record_audit_event_mysql(
            pool=pool,
            actor_email=actor_email,
            action="ASSET_ACCESS_UPDATED",
            entity_type="authorised_contact",
            entity_id=str(contact_id),
            status="SUCCESS",
            summary=f"Updated scope={scope_mode}, assigned={len(assigned)} asset(s)",
            actor_id=actor_id,
            now=ts,
            connection=conn,
        )
        reloaded = contact_repo.find_by_id(contact_id, now=ts, connection=conn) or {
            **contact,
            "asset_scope_mode": scope_mode,
        }
        return {"contact": serialize_contact_dict(reloaded, assigned_assets=assigned), "assigned_assets": assigned}


def request_channel_verification_mysql(
    *,
    pool: Any,
    contact_id: int,
    channel: str,
    actor: Any,
    config: Mapping[str, Any] | None = None,
    replacement_value: str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    cfg = config or {}
    ts = ensure_utc(now) or utc_now()
    chan = (channel or "").upper().strip()
    if chan not in ("EMAIL", "PHONE"):
        raise ContactMySQLError("Verification channel must be EMAIL or PHONE.", 400)

    cooldown_s = int(cfg.get("VERIFICATION_RESEND_COOLDOWN_SECONDS", 60) or 60)
    hourly_max = int(cfg.get("VERIFICATION_MAX_REQUESTS_PER_HOUR", 5) or 5)
    max_attempts = int(cfg.get("VERIFICATION_MAX_OTP_ATTEMPTS", 5) or 5)
    ttl_minutes = int(
        cfg.get("EMAIL_VERIFICATION_TTL_MINUTES", 30)
        if chan == "EMAIL"
        else cfg.get("PHONE_OTP_TTL_MINUTES", 10)
    )

    actor_id = getattr(actor, "id", None)
    actor_email = getattr(actor, "email", "") or ""
    contact_repo = ContactRepository(pool=pool)

    with transaction(pool=pool) as conn:
        contact = contact_repo.find_by_id(contact_id, now=ts, connection=conn)
        if contact is None:
            raise ContactMySQLError("Contact not found or expired.", 404)
        locked = contact_repo.atomic_lock_active_contact(contact_id, now=ts, connection=conn)
        if locked != 1:
            raise ContactMySQLError(
                "Contact is disabled or expired. Enable it before requesting verification.", 409
            )

        # Rate limits (resend cooldown + hourly cap)
        latest = contact_repo.find_latest_challenge(contact_id, chan, connection=conn)
        if latest is not None and latest.get("created_at") is not None:
            elapsed = (ts - (ensure_utc(latest["created_at"]) or ts)).total_seconds()
            if elapsed < cooldown_s:
                wait = max(1, int(cooldown_s - elapsed))
                raise ContactMySQLError(
                    f"Please wait {wait} seconds before requesting another {chan.lower()} verification.",
                    429,
                )
        recent_count = contact_repo.count_recent_challenges(
            contact_id, chan, since=ts - dt.timedelta(hours=1), connection=conn
        )
        if recent_count >= hourly_max:
            raise ContactMySQLError(
                f"Hourly {chan.lower()} verification request limit reached ({hourly_max}/hour).",
                429,
            )

        purpose = "VERIFY"
        updates: dict[str, Any] = {}
        if replacement_value is not None and str(replacement_value).strip():
            if chan == "EMAIL":
                target = normalize_email(replacement_value)
                assert target is not None
                if target == contact.get("email_address") and is_email_verified_authoritative(contact):
                    raise ContactMySQLError("Replacement email matches the already verified email.", 400)
                if contact_repo.find_by_email(target, exclude_id=contact_id, connection=conn):
                    raise ContactMySQLError("Another contact already uses this email address.", 409)
                updates["pending_email"] = target
            else:
                target = normalize_phone(replacement_value)
                assert target is not None
                if target == contact.get("phone_number") and is_phone_verified_authoritative(contact):
                    raise ContactMySQLError("Replacement phone matches the already verified phone.", 400)
                if contact_repo.find_by_phone(target, exclude_id=contact_id, connection=conn):
                    raise ContactMySQLError("Another contact already uses this phone number.", 409)
                updates["pending_phone"] = target
            purpose = "REPLACE"
        else:
            if chan == "EMAIL":
                if not contact.get("email_address"):
                    raise ContactMySQLError("Contact does not have an email address to verify.", 400)
                if is_email_verified_authoritative(contact):
                    raise ContactMySQLError("Email address is already verified.", 400)
                target = str(contact["email_address"])
            else:
                if not contact.get("phone_number"):
                    raise ContactMySQLError("Contact does not have a phone number to verify.", 400)
                if is_phone_verified_authoritative(contact):
                    raise ContactMySQLError("Phone number is already verified.", 400)
                target = str(contact["phone_number"])

        contact_repo.invalidate_open_challenges(contact_id, channel=chan, connection=conn)
        raw_secret = _generate_email_token() if chan == "EMAIL" else _generate_phone_otp()
        salt, digest = hash_contact_secret(
            raw_secret=raw_secret,
            contact_id=contact_id,
            channel=chan,
            purpose=purpose,
            target_identity=target,
            config=cfg,
        )
        # Never simulate delivery — report NOT_CONFIGURED honestly when no external provider is wired.
        delivery_status = "NOT_CONFIGURED"
        challenge_exp = ts + dt.timedelta(minutes=ttl_minutes)
        ret_exp = _cap_expiry(compute_expiry(ts, 10), contact.get("expires_at"))

        if updates:
            contact_repo.update_contact(contact_id, updates, now=ts, connection=conn)

        challenge_id = contact_repo.create_challenge(
            contact_id=contact_id,
            channel=chan,
            purpose=purpose,
            target_identity=target,
            token_salt=salt,
            token_hash=digest,
            max_attempts=max_attempts,
            delivery_status=delivery_status,
            challenge_expires_at=challenge_exp,
            expires_at=ret_exp,
            created_by_user_id=actor_id,
            now=ts,
            connection=conn,
        )
        challenge = contact_repo.find_challenge_by_id(challenge_id, connection=conn)
        audit_action = (
            f"{chan}_REPLACEMENT_REQUESTED" if purpose == "REPLACE" else f"{chan}_VERIFICATION_REQUESTED"
        )
        record_audit_event_mysql(
            pool=pool,
            actor_email=actor_email,
            action=audit_action,
            entity_type="authorised_contact",
            entity_id=str(contact_id),
            status=delivery_status,
            summary=f"{purpose} {chan} challenge created (delivery={delivery_status}, ttl={ttl_minutes}m)",
            actor_id=actor_id,
            now=ts,
            connection=conn,
        )
        reloaded = contact_repo.find_by_id(contact_id, now=ts, connection=conn) or {**contact, **updates}
        assigned = sorted(
            AssetAccessRepository(pool=pool).get_permitted_asset_codes_for_contact(
                contact_id, now=ts, connection=conn
            )
        )
        # Never include plaintext raw_secret in API response!
        return {
            "challenge": serialize_challenge_safe_dict(challenge) if challenge else {"id": challenge_id, "channel": chan, "purpose": purpose, "delivery_status": delivery_status},
            "delivery_status": delivery_status,
            "channel": chan,
            "purpose": purpose,
            "expires_in_minutes": ttl_minutes,
            "message": (
                f"{chan.title()} verification provider is not configured. Challenge created securely (hashed) "
                "with status NOT_CONFIGURED; no message was sent."
            ),
            "contact": serialize_contact_dict(reloaded, assigned_assets=assigned),
        }


def verify_phone_otp_mysql(
    *,
    pool: Any,
    contact_id: int,
    raw_otp: str,
    actor: Any,
    config: Mapping[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    otp = (raw_otp or "").strip()
    if not OTP_RE.match(otp):
        raise ContactMySQLError("OTP must be a 6-digit numeric code.", 400)

    ts = ensure_utc(now) or utc_now()
    actor_id = getattr(actor, "id", None)
    actor_email = getattr(actor, "email", "") or ""
    contact_repo = ContactRepository(pool=pool)

    # Track failure outside transaction rollback so attempt count persists honestly.
    failure_error: ContactMySQLError | None = None
    with transaction(pool=pool) as conn:
        contact = contact_repo.find_by_id(contact_id, now=ts, connection=conn)
        if contact is None:
            raise ContactMySQLError("Contact not found or expired.", 404)
        if not bool(contact.get("is_active", True)):
            raise ContactMySQLError("Contact is disabled and cannot complete verification.", 403)

        challenge = contact_repo.find_latest_challenge(
            contact_id, "PHONE", active_only=True, now=ts, connection=conn
        )
        if challenge is None:
            raise ContactMySQLError("No active phone verification challenge found.", 400)

        ch_id = int(challenge["id"])
        if challenge.get("challenge_expires_at") and is_expired(challenge["challenge_expires_at"], ts):
            contact_repo.invalidate_challenge(ch_id, connection=conn)
            failure_error = ContactMySQLError(
                "Phone verification OTP has expired. Please request a new one.", 400
            )
        elif int(challenge.get("attempt_count") or 0) >= int(challenge.get("max_attempts") or 5):
            contact_repo.invalidate_challenge(ch_id, connection=conn)
            failure_error = ContactMySQLError(
                "Maximum OTP verification attempts exceeded. Challenge invalidated.", 429
            )
        elif not verify_contact_secret_hash(
            raw_secret=otp,
            salt=str(challenge["token_salt"]),
            expected_hash=str(challenge["token_hash"]),
            contact_id=int(challenge.get("contact_id", contact_id)),
            channel="PHONE",
            purpose=str(challenge.get("purpose") or "VERIFY"),
            target_identity=str(challenge.get("target_identity") or ""),
            config=config,
        ):
            inc = contact_repo.atomic_increment_challenge_attempts(ch_id, now=ts, connection=conn)
            if inc != 1:
                contact_repo.invalidate_challenge(ch_id, connection=conn)
                failure_error = ContactMySQLError(
                    "Phone verification challenge is no longer active or has expired.", 409
                )
            else:
                refreshed = contact_repo.find_challenge_by_id(ch_id, connection=conn) or challenge
                attempts = int(refreshed.get("attempt_count") or 0)
                max_att = int(refreshed.get("max_attempts") or 5)
                if attempts >= max_att:
                    contact_repo.invalidate_challenge(ch_id, connection=conn)
                    record_audit_event_mysql(
                        pool=pool,
                        actor_email=actor_email,
                        action="PHONE_VERIFICATION_LOCKED",
                        entity_type="authorised_contact",
                        entity_id=str(contact_id),
                        status="DENIED",
                        summary=f"OTP challenge locked after {attempts} failed attempts.",
                        actor_id=actor_id,
                        now=ts,
                        connection=conn,
                    )
                    failure_error = ContactMySQLError(
                        "Maximum OTP verification attempts exceeded. Challenge invalidated.", 429
                    )
                else:
                    remaining = max_att - attempts
                    record_audit_event_mysql(
                        pool=pool,
                        actor_email=actor_email,
                        action="PHONE_VERIFICATION_FAILED",
                        entity_type="authorised_contact",
                        entity_id=str(contact_id),
                        status="DENIED",
                        summary=f"Invalid OTP attempt ({attempts}/{max_att}).",
                        actor_id=actor_id,
                        now=ts,
                        connection=conn,
                    )
                    failure_error = ContactMySQLError(
                        f"Invalid OTP code. {remaining} attempt(s) remaining.", 400
                    )
        else:
            # Valid OTP: atomic single-use claim + promote verified identity
            claimed = contact_repo.atomic_claim_challenge_used(
                ch_id, check_attempts=True, now=ts, connection=conn
            )
            if claimed != 1:
                raise ContactMySQLError("OTP has already been used, expired, or invalidated.", 409)

            target_phone = str(challenge["target_identity"])
            purpose = str(challenge.get("purpose") or "VERIFY").upper()
            if purpose == "REPLACE":
                existing_owner = contact_repo.find_by_phone(
                    target_phone, exclude_id=contact_id, connection=conn
                )
                if existing_owner is not None:
                    raise ContactMySQLError("Phone number is now in use by another contact.", 409)
                updates = {
                    "phone_number": target_phone,
                    "pending_phone": None,
                    "phone_verified": True,
                    "phone_verified_at": ts,
                    "verified_at": ts,
                }
            else:
                if target_phone != contact.get("phone_number"):
                    raise ContactMySQLError("Phone verification target no longer matches contact.", 409)
                updates = {
                    "phone_verified": True,
                    "phone_verified_at": ts,
                    "verified_at": ts,
                }

            contact_repo.update_contact(contact_id, updates, now=ts, connection=conn)
            record_audit_event_mysql(
                pool=pool,
                actor_email=actor_email,
                action="PHONE_REPLACED_VERIFIED" if purpose == "REPLACE" else "PHONE_VERIFIED",
                entity_type="authorised_contact",
                entity_id=str(contact_id),
                status="SUCCESS",
                summary=f"Phone channel verified ({purpose}).",
                actor_id=actor_id,
                now=ts,
                connection=conn,
            )
            reloaded = contact_repo.find_by_id(contact_id, now=ts, connection=conn) or {**contact, **updates}
            assigned = sorted(
                AssetAccessRepository(pool=pool).get_permitted_asset_codes_for_contact(
                    contact_id, now=ts, connection=conn
                )
            )
            return {
                "contact": serialize_contact_dict(reloaded, assigned_assets=assigned),
                "message": "Phone channel verified.",
            }

    if failure_error is not None:
        raise failure_error
    raise ContactMySQLError("Could not verify phone OTP.", 400)


def verify_email_token_mysql(
    *,
    pool: Any,
    raw_token: str,
    actor_email: str = "email_token_holder",
    config: Mapping[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    token = (raw_token or "").strip()
    if not token or len(token) < 16 or len(token) > 256:
        raise ContactMySQLError("Invalid or malformed verification token.", 400)

    ts = ensure_utc(now) or utc_now()
    contact_repo = ContactRepository(pool=pool)

    with transaction(pool=pool) as conn:
        candidates = contact_repo.list_open_email_challenges(now=ts, connection=conn)
        matched: dict[str, Any] | None = None
        for cand in candidates:
            if verify_contact_secret_hash(
                raw_secret=token,
                salt=str(cand["token_salt"]),
                expected_hash=str(cand["token_hash"]),
                contact_id=int(cand["contact_id"]),
                channel="EMAIL",
                purpose=str(cand.get("purpose") or "VERIFY"),
                target_identity=str(cand.get("target_identity") or ""),
                config=config,
            ):
                matched = cand
                break
        if matched is None:
            raise ContactMySQLError("Verification link is invalid, expired, or already used.", 400)

        ch_id = int(matched["id"])
        contact_id = int(matched["contact_id"])
        if matched.get("challenge_expires_at") and is_expired(matched["challenge_expires_at"], ts):
            contact_repo.invalidate_challenge(ch_id, connection=conn)
            raise ContactMySQLError(
                "Verification link has expired. Please request a new link.", 400
            )

        contact = contact_repo.find_by_id(contact_id, now=ts, connection=conn)
        if contact is None or not bool(contact.get("is_active", True)):
            contact_repo.invalidate_challenge(ch_id, connection=conn)
            raise ContactMySQLError("Associated contact is inactive or expired.", 403)

        claimed = contact_repo.atomic_claim_challenge_used(ch_id, now=ts, connection=conn)
        if claimed != 1:
            raise ContactMySQLError("Verification link has already been used or invalidated.", 409)

        target_email = str(matched["target_identity"])
        purpose = str(matched.get("purpose") or "VERIFY").upper()
        if purpose == "REPLACE":
            if contact_repo.find_by_email(target_email, exclude_id=contact_id, connection=conn):
                raise ContactMySQLError("Email address is now in use by another contact.", 409)
            updates = {
                "email_address": target_email,
                "pending_email": None,
                "email_verified": True,
                "email_verified_at": ts,
                "verified_at": ts,
            }
        else:
            if target_email != contact.get("email_address"):
                raise ContactMySQLError("Email verification target no longer matches contact.", 409)
            updates = {
                "email_verified": True,
                "email_verified_at": ts,
                "verified_at": ts,
            }

        contact_repo.update_contact(contact_id, updates, now=ts, connection=conn)
        record_audit_event_mysql(
            pool=pool,
            actor_email=actor_email,
            action="EMAIL_REPLACED_VERIFIED" if purpose == "REPLACE" else "EMAIL_VERIFIED",
            entity_type="authorised_contact",
            entity_id=str(contact_id),
            status="SUCCESS",
            summary=f"Email channel verified via single-use token ({purpose}).",
            actor_id=None,
            now=ts,
            connection=conn,
        )
        reloaded = contact_repo.find_by_id(contact_id, now=ts, connection=conn) or {**contact, **updates}
        assigned = sorted(
            AssetAccessRepository(pool=pool).get_permitted_asset_codes_for_contact(
                contact_id, now=ts, connection=conn
            )
        )
        return serialize_contact_dict(reloaded, assigned_assets=assigned)


def get_contact_activity_mysql(
    *,
    pool: Any,
    contact_id: int,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    ts = ensure_utc(now) or utc_now()
    contact = ContactRepository(pool=pool).find_by_id(contact_id, now=ts)
    if contact is None:
        raise ContactMySQLError("Contact not found or expired.", 404)
    logs = AuditLogRepository(pool=pool).list_recent(
        limit=100,
        target_type="authorised_contact",
        target_id=str(contact_id),
        now=ts,
    )
    items = [_serialize_audit_row(log) for log in logs]
    return {
        "contact_id": int(contact["id"]),
        "contact_name": contact.get("contact_name"),
        "items": items,
        "total": len(items),
    }
