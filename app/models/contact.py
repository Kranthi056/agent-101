"""AuthorisedContact and ContactVerificationChallenge models (Prompt 5).

Enforces:
- Unverified by default (entering email/phone never authorises an identity).
- Independent email and phone verification channels.
- Safe replacement identity workflow (pending_email / pending_phone).
- Hashed, expiring, single-use verification tokens and OTPs (plaintext never stored).
- Strict 10-day Option B retention across contacts and verification challenges.
"""

from __future__ import annotations

from sqlalchemy import Index

from app.extensions import db
from app.utils.time_utils import compute_expiry, is_expired, to_ist_display, utc_now


class AuthorisedContact(db.Model):
    __tablename__ = "authorised_contacts"
    __table_args__ = (
        Index("ix_contacts_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    contact_name = db.Column(db.String(200), nullable=False)
    email_address = db.Column(db.String(255), unique=True, nullable=True, index=True)
    phone_number = db.Column(db.String(32), unique=True, nullable=True, index=True)
    email_verified = db.Column(db.Boolean, nullable=False, default=False)
    phone_verified = db.Column(db.Boolean, nullable=False, default=False)
    email_verified_at = db.Column(db.DateTime(timezone=True), nullable=True)
    phone_verified_at = db.Column(db.DateTime(timezone=True), nullable=True)

    # Replacement identities held as Unverified until ownership verification succeeds
    pending_email = db.Column(db.String(255), nullable=True, index=True)
    pending_phone = db.Column(db.String(32), nullable=True, index=True)

    role = db.Column(db.String(64), nullable=False, default="NOTIFY_ONLY")
    # Least privilege default: contacts only access explicitly assigned assets unless set to ALL by admin
    asset_scope_mode = db.Column(db.String(32), nullable=False, default="ASSIGNED_ONLY")
    # Safe opt-in default: never send renewal emails without explicit administrator authorization
    email_notifications_enabled = db.Column(db.Boolean, nullable=False, default=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    verified_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")

    conversations = db.relationship(
        "ConversationLog",
        back_populates="contact",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    verification_challenges = db.relationship(
        "ContactVerificationChallenge",
        back_populates="contact",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    asset_assignments = db.relationship(
        "AssetAccessAssignment",
        back_populates="contact",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    @property
    def is_email_verified_authoritative(self) -> bool:
        """True only when email exists, flag is True, and an authoritative timestamp is recorded."""
        return bool(self.email_address and self.email_verified and self.email_verified_at is not None)

    @property
    def is_phone_verified_authoritative(self) -> bool:
        """True only when phone exists, flag is True, and an authoritative timestamp is recorded."""
        return bool(self.phone_number and self.phone_verified and self.phone_verified_at is not None)

    @property
    def verified_channels(self) -> list[str]:
        channels: list[str] = []
        if self.is_email_verified_authoritative:
            channels.append("EMAIL")
        if self.is_phone_verified_authoritative:
            channels.append("PHONE")
        return channels

    @property
    def overall_auth_status(self) -> str:
        if self.retention_status != "ACTIVE" or is_expired(self.expires_at):
            return "EXPIRED"
        if not self.is_active:
            return "DISABLED"
        has_email = bool(self.email_address)
        has_phone = bool(self.phone_number)
        e_ok = self.is_email_verified_authoritative
        p_ok = self.is_phone_verified_authoritative
        if (has_email and has_phone and e_ok and p_ok) or (has_email and not has_phone and e_ok) or (
            has_phone and not has_email and p_ok
        ):
            return "AUTHORIZED"
        if e_ok or p_ok:
            return "PARTIALLY_VERIFIED"
        return "PENDING_VERIFICATION"

    def to_dict(self, include_assignments: bool = True) -> dict:
        now = utc_now()
        assignments = []
        if include_assignments:
            assignments = [
                a.asset_code
                for a in self.asset_assignments
                if a.retention_status == "ACTIVE" and not is_expired(a.expires_at, reference=now)
            ]
        return {
            "id": self.id,
            "contact_name": self.contact_name,
            "email_address": self.email_address,
            "phone_number": self.phone_number,
            "email_verified": self.is_email_verified_authoritative,
            "phone_verified": self.is_phone_verified_authoritative,
            "email_verified_at": to_ist_display(self.email_verified_at),
            "phone_verified_at": to_ist_display(self.phone_verified_at),
            "pending_email": self.pending_email,
            "pending_phone": self.pending_phone,
            "verified_channels": self.verified_channels,
            "overall_auth_status": self.overall_auth_status,
            "role": self.role,
            "asset_scope_mode": self.asset_scope_mode,
            "assigned_assets": sorted(assignments),
            "email_notifications_enabled": bool(self.email_notifications_enabled),
            "is_active": self.is_active,
            "verified_at": to_ist_display(self.verified_at),
            "created_at_display": to_ist_display(self.created_at),
            "updated_at_display": to_ist_display(self.updated_at),
            "expires_at_display": to_ist_display(self.expires_at),
            "retention_status": self.retention_status,
        }


class ContactVerificationChallenge(db.Model):
    """Hashed, single-use, expiring verification challenge (email token or phone OTP)."""

    __tablename__ = "contact_verification_challenges"
    __table_args__ = (
        Index("ix_verify_contact_channel", "contact_id", "channel", "created_at"),
        Index("ix_verify_token_hash", "token_hash"),
        Index("ix_verify_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    contact_id = db.Column(
        db.Integer,
        db.ForeignKey("authorised_contacts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    channel = db.Column(db.String(16), nullable=False)  # EMAIL | PHONE
    purpose = db.Column(db.String(16), nullable=False, default="VERIFY")  # VERIFY | REPLACE
    target_identity = db.Column(db.String(255), nullable=False)

    # Only salted SHA-256 hash stored — plaintext token/OTP is NEVER persisted or exposed
    token_salt = db.Column(db.String(64), nullable=False)
    token_hash = db.Column(db.String(128), nullable=False)

    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    max_attempts = db.Column(db.Integer, nullable=False, default=5)
    is_used = db.Column(db.Boolean, nullable=False, default=False)
    is_invalidated = db.Column(db.Boolean, nullable=False, default=False)
    delivery_status = db.Column(db.String(32), nullable=False, default="NOT_CONFIGURED")
    challenge_expires_at = db.Column(db.DateTime(timezone=True), nullable=False, index=True)
    used_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    # Strict 10-day Option B retention metadata
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")

    contact = db.relationship("AuthorisedContact", back_populates="verification_challenges")

    def to_safe_dict(self) -> dict:
        """Return safe status summary (never exposes token_hash or token_salt)."""
        now = utc_now()
        status = "USED" if self.is_used else "INVALIDATED" if self.is_invalidated else (
            "EXPIRED" if is_expired(self.challenge_expires_at, reference=now) else "PENDING"
        )
        return {
            "id": self.id,
            "contact_id": self.contact_id,
            "channel": self.channel,
            "purpose": self.purpose,
            "target_identity": self.target_identity,
            "delivery_status": self.delivery_status,
            "status": status,
            "attempt_count": self.attempt_count,
            "max_attempts": self.max_attempts,
            "challenge_expires_at_display": to_ist_display(self.challenge_expires_at),
            "used_at_display": to_ist_display(self.used_at),
            "created_at_display": to_ist_display(self.created_at),
        }
