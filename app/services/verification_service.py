"""Secure email token & phone OTP verification service with replacement identity workflow.

Security guarantees:
- Cryptographically secure tokens (`secrets.token_urlsafe`) and OTPs (`secrets.randbelow`).
- Only salted SHA-256 hashes stored in DB (plaintext token/OTP NEVER persisted or logged).
- Constant-time hash verification (`hmac.compare_digest`).
- Single-use enforcement, short configurable expiry, attempt limits, resend cooldown, hourly cap.
- Independent email and phone verification channels.
- Safe replacement identity workflow (old verified channel remains active until replacement verifies).
- Honest delivery provider interface: reports NOT_CONFIGURED until Phase 6+ connects real providers.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from flask import current_app
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.contact import AuthorisedContact, ContactVerificationChallenge
from app.services.retention_service import (
    is_record_accessible,
    record_audit_event,
    stamp_retention_fields,
)
from app.utils.time_utils import ensure_utc, is_expired, utc_now

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^\+?[0-9\s\-()]{7,20}$")


class VerificationError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class DeliveryProvider(Protocol):
    is_configured: bool

    def send_email_token(self, recipient_email: str, raw_token: str, expires_minutes: int) -> str:
        ...

    def send_phone_otp(self, recipient_phone: str, raw_otp: str, expires_minutes: int) -> str:
        ...


@dataclass(frozen=True)
class UnconfiguredEmailProvider:
    is_configured: bool = False

    def send_email_token(self, recipient_email: str, raw_token: str, expires_minutes: int) -> str:
        # Never simulate email delivery or log/expose raw_token.
        return "NOT_CONFIGURED"


@dataclass(frozen=True)
class UnconfiguredPhoneProvider:
    is_configured: bool = False

    def send_phone_otp(self, recipient_phone: str, raw_otp: str, expires_minutes: int) -> str:
        # Never simulate SMS/WhatsApp delivery or log/expose raw_otp.
        return "NOT_CONFIGURED"


_EMAIL_PROVIDER: DeliveryProvider = UnconfiguredEmailProvider()
_PHONE_PROVIDER: DeliveryProvider = UnconfiguredPhoneProvider()


def set_email_provider(provider: DeliveryProvider) -> None:
    """Extension hook for Phase 6+ Gmail OAuth integration (or isolated unit tests)."""
    global _EMAIL_PROVIDER
    _EMAIL_PROVIDER = provider


def set_phone_provider(provider: DeliveryProvider) -> None:
    """Extension hook for future compliant SMS/WhatsApp provider (or isolated unit tests)."""
    global _PHONE_PROVIDER
    _PHONE_PROVIDER = provider


def get_delivery_status_flags() -> dict[str, bool]:
    return {
        "email_provider_configured": bool(
            getattr(_EMAIL_PROVIDER, "is_configured", False)
            and current_app.config.get("EMAIL_PROVIDER_CONFIGURED", True)
        )
        if getattr(_EMAIL_PROVIDER, "is_configured", False)
        else False,
        "sms_provider_configured": bool(
            getattr(_PHONE_PROVIDER, "is_configured", False)
            and current_app.config.get("SMS_PROVIDER_CONFIGURED", True)
        )
        if getattr(_PHONE_PROVIDER, "is_configured", False)
        else False,
    }


def normalize_email(raw: str | None) -> str | None:
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        return None
    if not EMAIL_RE.match(cleaned) or len(cleaned) > 255:
        raise VerificationError("Invalid email address format.", 400)
    return cleaned


def normalize_phone(raw: str | None) -> str | None:
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    if not PHONE_RE.match(cleaned) or len(cleaned) > 32:
        raise VerificationError("Invalid phone number format.", 400)
    return cleaned


def hash_secret_with_salt(raw_secret: str, salt: str | None = None) -> tuple[str, str]:
    effective_salt = salt or secrets.token_hex(16)
    digest = hashlib.sha256(f"{effective_salt}:{raw_secret}".encode("utf-8")).hexdigest()
    return effective_salt, digest


def verify_secret_hash(raw_secret: str, salt: str, expected_hash: str) -> bool:
    _, computed = hash_secret_with_salt(raw_secret, salt=salt)
    return hmac.compare_digest(computed, expected_hash)


def _generate_email_token() -> str:
    return secrets.token_urlsafe(32)


def _generate_phone_otp() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _enforce_rate_limits(contact_id: int, channel: str) -> None:
    now = utc_now()
    cooldown_s = int(current_app.config.get("VERIFICATION_RESEND_COOLDOWN_SECONDS", 60))
    hourly_max = int(current_app.config.get("VERIFICATION_MAX_REQUESTS_PER_HOUR", 5))

    latest = (
        ContactVerificationChallenge.query.filter_by(contact_id=contact_id, channel=channel)
        .order_by(ContactVerificationChallenge.created_at.desc())
        .first()
    )
    if latest is not None:
        elapsed = (now - ensure_utc(latest.created_at)).total_seconds()
        if elapsed < cooldown_s:
            wait = max(1, int(cooldown_s - elapsed))
            raise VerificationError(
                f"Please wait {wait} seconds before requesting another {channel.lower()} verification.",
                429,
            )

    hour_ago = now - timedelta(hours=1)
    recent_count = ContactVerificationChallenge.query.filter(
        ContactVerificationChallenge.contact_id == contact_id,
        ContactVerificationChallenge.channel == channel,
        ContactVerificationChallenge.created_at >= hour_ago,
    ).count()
    if recent_count >= hourly_max:
        raise VerificationError(
            f"Hourly {channel.lower()} verification request limit reached ({hourly_max}/hour).",
            429,
        )


def _invalidate_open_challenges(contact_id: int, channel: str) -> None:
    ContactVerificationChallenge.query.filter(
        ContactVerificationChallenge.contact_id == contact_id,
        ContactVerificationChallenge.channel == channel,
        ContactVerificationChallenge.is_used.is_(False),
        ContactVerificationChallenge.is_invalidated.is_(False),
    ).update({"is_invalidated": True}, synchronize_session=False)


def request_channel_verification(
    contact: AuthorisedContact,
    channel: str,
    actor_email: str,
    actor_id: int | None = None,
    replacement_value: str | None = None,
    bypass_rate_limit: bool = False,
) -> dict:
    """Create a hashed single-use challenge for EMAIL token or PHONE OTP (or safe replacement)."""
    if not is_record_accessible(contact):
        raise VerificationError("Contact has expired or is no longer available.", 404)
    if not contact.is_active:
        raise VerificationError("Cannot verify a disabled contact. Enable the contact first.", 400)

    chan = (channel or "").upper().strip()
    if chan not in ("EMAIL", "PHONE"):
        raise VerificationError("Invalid channel. Expected EMAIL or PHONE.", 400)

    now = utc_now()
    # Acquire an atomic write lock on the contact row before checking rate limits so
    # concurrent resend requests (or resend vs disable) strictly serialize on SQLite/PostgreSQL.
    lock_acquired = (
        AuthorisedContact.query.filter(
            AuthorisedContact.id == contact.id,
            AuthorisedContact.is_active.is_(True),
            AuthorisedContact.retention_status == "ACTIVE",
            AuthorisedContact.scheduled_deletion_status != "DELETED",
            AuthorisedContact.expires_at > now,
        ).update({"updated_at": now}, synchronize_session=False)
    )
    if lock_acquired != 1:
        db.session.rollback()
        raise VerificationError("Contact is disabled, expired, or no longer available.", 409)
    db.session.expire(contact)
    contact = db.session.get(AuthorisedContact, contact.id)

    if not bypass_rate_limit:
        try:
            _enforce_rate_limits(contact.id, chan)
        except VerificationError:
            db.session.rollback()
            raise

    purpose = "VERIFY"
    if chan == "EMAIL":
        if replacement_value is not None and replacement_value.strip():
            target = normalize_email(replacement_value)
            if target == contact.email_address and contact.is_email_verified_authoritative:
                db.session.rollback()
                raise VerificationError("Replacement email matches the already verified email.", 400)
            conflict = AuthorisedContact.query.filter(
                func.lower(AuthorisedContact.email_address) == target.lower(),
                AuthorisedContact.id != contact.id,
            ).first()
            if conflict is not None:
                db.session.rollback()
                raise VerificationError("Another contact already uses this email address.", 409)
            contact.pending_email = target
            purpose = "REPLACE"
        else:
            target = contact.email_address
            if not target:
                db.session.rollback()
                raise VerificationError("Contact does not have an email address to verify.", 400)
            if contact.is_email_verified_authoritative:
                db.session.rollback()
                raise VerificationError("Email channel is already verified.", 409)
        raw_secret = _generate_email_token()
        expiry_minutes = int(current_app.config.get("EMAIL_VERIFICATION_EXPIRY_MINUTES", 30))
        delivery_status = _EMAIL_PROVIDER.send_email_token(target, raw_secret, expiry_minutes)
    else:
        if replacement_value is not None and replacement_value.strip():
            target = normalize_phone(replacement_value)
            if target == contact.phone_number and contact.is_phone_verified_authoritative:
                db.session.rollback()
                raise VerificationError("Replacement phone matches the already verified phone.", 400)
            compact_target = target.replace(" ", "")
            conflict = AuthorisedContact.query.filter(
                or_(
                    AuthorisedContact.phone_number == target,
                    func.replace(AuthorisedContact.phone_number, " ", "") == compact_target,
                ),
                AuthorisedContact.id != contact.id,
            ).first()
            if conflict is not None:
                db.session.rollback()
                raise VerificationError("Another contact already uses this phone number.", 409)
            contact.pending_phone = target
            purpose = "REPLACE"
        else:
            target = contact.phone_number
            if not target:
                db.session.rollback()
                raise VerificationError("Contact does not have a phone number to verify.", 400)
            if contact.is_phone_verified_authoritative:
                db.session.rollback()
                raise VerificationError("Phone channel is already verified.", 409)
        raw_secret = _generate_phone_otp()
        expiry_minutes = int(current_app.config.get("PHONE_OTP_EXPIRY_MINUTES", 10))
        delivery_status = _PHONE_PROVIDER.send_phone_otp(target, raw_secret, expiry_minutes)

    salt, token_hash = hash_secret_with_salt(raw_secret)
    max_attempts = int(current_app.config.get("VERIFICATION_MAX_ATTEMPTS", 5))
    ret_meta = stamp_retention_fields(now)
    # Never allow a challenge record to outlive its parent contact's 10-day retention window
    parent_expiry = ensure_utc(contact.expires_at)
    if parent_expiry is not None:
        ret_meta["expires_at"] = min(ret_meta["expires_at"], parent_expiry)

    # Cap challenge expiry strictly inside short window, 10-day retention, AND parent contact expiry
    short_expiry = now + timedelta(minutes=expiry_minutes)
    challenge_expiry = min(short_expiry, ret_meta["expires_at"])

    try:
        _invalidate_open_challenges(contact.id, chan)
        challenge = ContactVerificationChallenge(
            contact_id=contact.id,
            channel=chan,
            purpose=purpose,
            target_identity=target,
            token_salt=salt,
            token_hash=token_hash,
            attempt_count=0,
            max_attempts=max_attempts,
            is_used=False,
            is_invalidated=False,
            delivery_status=delivery_status,
            challenge_expires_at=challenge_expiry,
            created_by_user_id=actor_id,
            **ret_meta,
        )
        db.session.add(challenge)
        action_name = "IDENTITY_REPLACEMENT_REQUESTED" if purpose == "REPLACE" else "VERIFICATION_REQUESTED"
        record_audit_event(
            actor_email,
            action_name,
            "authorised_contact",
            str(contact.id),
            "SUCCESS",
            f"{chan} verification requested (delivery={delivery_status})",
            actor_id=actor_id,
        )
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        raise VerificationError(f"Could not record verification challenge: {exc}", 500) from exc

    # Never return plaintext token or OTP in API responses
    return {
        "challenge": challenge.to_safe_dict(),
        "delivery_status": delivery_status,
        "delivery_configured": delivery_status != "NOT_CONFIGURED",
        "message": (
            f"{chan.title()} verification delivery is Not Configured. "
            "A secure hashed challenge was created without simulating delivery."
            if delivery_status == "NOT_CONFIGURED"
            else f"{chan.title()} verification challenge dispatched. Channel remains Unverified until confirmed."
        ),
    }


def _apply_verified_channel(
    contact: AuthorisedContact, challenge: ContactVerificationChallenge, actor_email: str, actor_id: int | None
) -> None:
    now = utc_now()
    is_replacement = challenge.purpose == "REPLACE"
    if challenge.channel == "EMAIL":
        old_val = contact.email_address
        if is_replacement:
            if contact.pending_email != challenge.target_identity:
                raise VerificationError("Replacement email no longer matches the pending request.", 409)
            contact.email_address = challenge.target_identity
            contact.pending_email = None
        contact.email_verified = True
        contact.email_verified_at = now
        contact.verified_at = contact.verified_at or now
        audit_summary = (
            "EMAIL replacement verified (previous identity retired)"
            if is_replacement and old_val
            else "EMAIL ownership verified"
        )
    else:
        old_val = contact.phone_number
        if is_replacement:
            if contact.pending_phone != challenge.target_identity:
                raise VerificationError("Replacement phone no longer matches the pending request.", 409)
            contact.phone_number = challenge.target_identity
            contact.pending_phone = None
        contact.phone_verified = True
        contact.phone_verified_at = now
        contact.verified_at = contact.verified_at or now
        audit_summary = (
            "PHONE replacement verified (previous identity retired)"
            if is_replacement and old_val
            else "PHONE ownership verified"
        )

    challenge.is_used = True
    challenge.used_at = now
    contact.updated_at = now

    record_audit_event(
        actor_email,
        "IDENTITY_REPLACEMENT_VERIFIED" if is_replacement else "VERIFICATION_SUCCEEDED",
        "authorised_contact",
        str(contact.id),
        "SUCCESS",
        audit_summary,
        actor_id=actor_id,
    )


def verify_email_token(raw_token: str, actor_email: str = "email_token_holder", actor_id: int | None = None) -> AuthorisedContact:
    """Validate a single-use email token against active, unexpired, unused challenges."""
    cleaned = (raw_token or "").strip()
    if not cleaned or len(cleaned) < 16 or len(cleaned) > 256:
        raise VerificationError("Invalid verification token.", 400)

    now = utc_now()
    candidates = (
        ContactVerificationChallenge.query.filter(
            ContactVerificationChallenge.channel == "EMAIL",
            ContactVerificationChallenge.is_used.is_(False),
            ContactVerificationChallenge.is_invalidated.is_(False),
            ContactVerificationChallenge.expires_at > now,
            ContactVerificationChallenge.retention_status == "ACTIVE",
        )
        .order_by(ContactVerificationChallenge.created_at.desc())
        .all()
    )

    matched: ContactVerificationChallenge | None = None
    for cand in candidates:
        if verify_secret_hash(cleaned, cand.token_salt, cand.token_hash):
            matched = cand
            break

    if matched is None:
        record_audit_event(
            actor_email,
            "VERIFICATION_FAILED",
            "authorised_contact",
            None,
            "FAILURE",
            "Invalid, reused, or unknown email verification token",
            actor_id=actor_id,
        )
        db.session.commit()
        raise VerificationError("Invalid, expired, or already used verification token.", 400)

    if is_expired(matched.challenge_expires_at, reference=now):
        matched.is_invalidated = True
        record_audit_event(
            actor_email,
            "VERIFICATION_FAILED",
            "authorised_contact",
            str(matched.contact_id),
            "FAILURE",
            "Email verification token expired",
            actor_id=actor_id,
        )
        db.session.commit()
        raise VerificationError("Verification token has expired. Please request a new one.", 400)

    contact = db.session.get(AuthorisedContact, matched.contact_id)
    if not is_record_accessible(contact) or not contact.is_active:
        raise VerificationError("Associated contact is disabled or expired.", 400)

    try:
        # Atomic single-use claim enforces expiry, retention, and non-replay concurrently
        claimed = (
            ContactVerificationChallenge.query.filter(
                ContactVerificationChallenge.id == matched.id,
                ContactVerificationChallenge.is_used.is_(False),
                ContactVerificationChallenge.is_invalidated.is_(False),
                ContactVerificationChallenge.challenge_expires_at > now,
                ContactVerificationChallenge.expires_at > now,
                ContactVerificationChallenge.retention_status == "ACTIVE",
            ).update({"is_used": True, "used_at": now}, synchronize_session=False)
        )
        if claimed != 1:
            db.session.rollback()
            raise VerificationError("Verification token has expired or already been used.", 409)
        db.session.expire(matched)
        matched = db.session.get(ContactVerificationChallenge, matched.id)
        db.session.expire(contact)
        contact = db.session.get(AuthorisedContact, matched.contact_id)
        if not is_record_accessible(contact) or not contact.is_active:
            db.session.rollback()
            raise VerificationError("Associated contact is disabled or expired.", 400)
        _apply_verified_channel(contact, matched, actor_email=actor_email, actor_id=actor_id)
        db.session.commit()
        return contact
    except IntegrityError:
        db.session.rollback()
        raise VerificationError("Replacement email conflicts with an existing contact.", 409)


def verify_phone_otp(
    contact: AuthorisedContact,
    raw_otp: str,
    actor_email: str,
    actor_id: int | None = None,
) -> AuthorisedContact:
    """Validate a 6-digit phone OTP with expiry, single-use, and attempt-limit enforcement."""
    if not is_record_accessible(contact) or not contact.is_active:
        raise VerificationError("Contact is disabled or expired.", 400)

    cleaned = (raw_otp or "").strip()
    if not re.fullmatch(r"\d{6}", cleaned):
        raise VerificationError("OTP must be a 6-digit numeric code.", 400)

    now = utc_now()
    challenge = (
        ContactVerificationChallenge.query.filter(
            ContactVerificationChallenge.contact_id == contact.id,
            ContactVerificationChallenge.channel == "PHONE",
            ContactVerificationChallenge.is_used.is_(False),
            ContactVerificationChallenge.is_invalidated.is_(False),
            ContactVerificationChallenge.expires_at > now,
            ContactVerificationChallenge.retention_status == "ACTIVE",
        )
        .order_by(ContactVerificationChallenge.created_at.desc())
        .first()
    )
    if challenge is None:
        raise VerificationError("No active phone OTP challenge found. Request a new code.", 400)

    if is_expired(challenge.challenge_expires_at, reference=now):
        challenge.is_invalidated = True
        record_audit_event(
            actor_email,
            "VERIFICATION_FAILED",
            "authorised_contact",
            str(contact.id),
            "FAILURE",
            "Phone OTP expired",
            actor_id=actor_id,
        )
        db.session.commit()
        raise VerificationError("OTP has expired. Please request a new code.", 400)

    if challenge.attempt_count >= challenge.max_attempts:
        challenge.is_invalidated = True
        db.session.commit()
        raise VerificationError("Maximum OTP verification attempts exceeded. Request a new code.", 429)

    if not verify_secret_hash(cleaned, challenge.token_salt, challenge.token_hash):
        # Atomic conditional increment prevents concurrent wrong OTPs from bypassing max_attempts
        inc_rows = (
            ContactVerificationChallenge.query.filter(
                ContactVerificationChallenge.id == challenge.id,
                ContactVerificationChallenge.is_used.is_(False),
                ContactVerificationChallenge.is_invalidated.is_(False),
                ContactVerificationChallenge.attempt_count < ContactVerificationChallenge.max_attempts,
                ContactVerificationChallenge.challenge_expires_at > now,
                ContactVerificationChallenge.expires_at > now,
                ContactVerificationChallenge.retention_status == "ACTIVE",
            ).update(
                {"attempt_count": ContactVerificationChallenge.attempt_count + 1},
                synchronize_session=False,
            )
        )
        if inc_rows != 1:
            db.session.rollback()
            raise VerificationError(
                "Maximum OTP verification attempts exceeded or challenge no longer active.", 429
            )
        db.session.expire(challenge)
        challenge = db.session.get(ContactVerificationChallenge, challenge.id)
        locked = challenge.attempt_count >= challenge.max_attempts
        if locked:
            ContactVerificationChallenge.query.filter(
                ContactVerificationChallenge.id == challenge.id,
                ContactVerificationChallenge.is_used.is_(False),
            ).update({"is_invalidated": True}, synchronize_session=False)
        record_audit_event(
            actor_email,
            "VERIFICATION_FAILED",
            "authorised_contact",
            str(contact.id),
            "FAILURE",
            f"Invalid phone OTP attempt ({challenge.attempt_count}/{challenge.max_attempts})"
            + (" — challenge invalidated" if locked else ""),
            actor_id=actor_id,
        )
        db.session.commit()
        raise VerificationError(
            "Maximum OTP verification attempts exceeded. Request a new code."
            if locked
            else "Invalid OTP code.",
            429 if locked else 400,
        )

    try:
        claimed = (
            ContactVerificationChallenge.query.filter(
                ContactVerificationChallenge.id == challenge.id,
                ContactVerificationChallenge.is_used.is_(False),
                ContactVerificationChallenge.is_invalidated.is_(False),
                ContactVerificationChallenge.attempt_count < ContactVerificationChallenge.max_attempts,
                ContactVerificationChallenge.challenge_expires_at > now,
                ContactVerificationChallenge.expires_at > now,
                ContactVerificationChallenge.retention_status == "ACTIVE",
            ).update({"is_used": True, "used_at": now}, synchronize_session=False)
        )
        if claimed != 1:
            db.session.rollback()
            raise VerificationError("OTP has expired, been invalidated, or already been used.", 409)
        db.session.expire(challenge)
        challenge = db.session.get(ContactVerificationChallenge, challenge.id)
        db.session.expire(contact)
        contact = db.session.get(AuthorisedContact, contact.id)
        if not is_record_accessible(contact) or not contact.is_active:
            db.session.rollback()
            raise VerificationError("Contact is disabled or expired.", 400)
        _apply_verified_channel(contact, challenge, actor_email=actor_email, actor_id=actor_id)
        db.session.commit()
        return contact
    except IntegrityError:
        db.session.rollback()
        raise VerificationError("Replacement phone number conflicts with an existing contact.", 409)
