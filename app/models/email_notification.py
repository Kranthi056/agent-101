"""Gmail OAuth connection, short-lived CSRF state, and outbound email delivery models (Prompt 11).

Strict invariants:
- OAuth credentials/tokens are stored ONLY encrypted at rest via authenticated Fernet
  encryption — never in plaintext, and never serialized by ``to_safe_dict()``.
- Short-lived ``GmailOAuthState`` stores only SHA-256 hashes of CSPRNG state values.
- ``EmailDeliveryRecord`` tracks outbound Gmail delivery independently from internal
  dashboard ``NotificationLog`` reminders, with DB-level duplicate protection per
  ``(source_notification_id, contact_id, expiry_cycle, notification_stage)`` and
  ``(asset_id, recipient_email, expiry_cycle, notification_stage)``.
- All tables enforce strict 10-day Option B retention metadata.
"""

from __future__ import annotations

from sqlalchemy import Index

from app.extensions import db
from app.utils.time_utils import compute_expiry, to_ist_display, utc_now


class GmailIntegration(db.Model):
    __tablename__ = "gmail_integrations"
    __table_args__ = (
        db.UniqueConstraint("connection_key", name="uq_gmail_integrations_connection_key"),
        Index("ix_gmail_integrations_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    connection_key = db.Column(db.String(64), nullable=False, default="primary_gmail", index=True)
    status = db.Column(db.String(32), nullable=False, default="NOT_CONFIGURED", index=True)
    connected_email = db.Column(db.String(255), nullable=True)
    # Authenticated ciphertext JSON (Fernet) — NEVER plaintext and NEVER exposed in API/UI/logs
    encrypted_credentials = db.Column(db.Text, nullable=True)
    granted_scopes = db.Column(db.Text, nullable=True)
    email_delivery_enabled = db.Column(db.Boolean, nullable=False, default=False)
    incoming_reply_enabled = db.Column(db.Boolean, nullable=False, default=False)
    incoming_read_scope_granted = db.Column(db.Boolean, nullable=False, default=False)
    connected_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    connected_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_checked_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_sent_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_incoming_poll_at = db.Column(db.DateTime(timezone=True), nullable=True)
    incoming_history_cursor = db.Column(db.String(128), nullable=True)
    last_error_code = db.Column(db.String(64), nullable=True)
    last_error_summary = db.Column(db.String(500), nullable=True)
    last_incoming_error_code = db.Column(db.String(64), nullable=True)
    last_incoming_error_summary = db.Column(db.String(500), nullable=True)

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

    def to_safe_dict(self) -> dict:
        """Return safe non-secret status metadata (NEVER exposes credentials or tokens)."""
        scopes = [s for s in (self.granted_scopes or "").split() if s]
        return {
            "status": self.status,
            "connected_email": self.connected_email,
            "has_encrypted_credentials": bool(self.encrypted_credentials),
            "granted_scopes": scopes,
            "email_delivery_enabled": bool(self.email_delivery_enabled),
            "incoming_reply_enabled": bool(self.incoming_reply_enabled),
            "incoming_read_scope_granted": bool(self.incoming_read_scope_granted),
            "connected_at_display": to_ist_display(self.connected_at),
            "last_checked_at_display": to_ist_display(self.last_checked_at),
            "last_sent_at_display": to_ist_display(self.last_sent_at),
            "last_incoming_poll_at_display": to_ist_display(self.last_incoming_poll_at),
            "last_error_code": self.last_error_code,
            "last_error_summary": self.last_error_summary,
            "last_incoming_error_code": self.last_incoming_error_code,
            "last_incoming_error_summary": self.last_incoming_error_summary,
            "expires_at_display": to_ist_display(self.expires_at),
        }


class GmailOAuthState(db.Model):
    __tablename__ = "gmail_oauth_states"
    __table_args__ = (
        db.UniqueConstraint("state_hash", name="uq_gmail_oauth_states_state_hash"),
        Index("ix_gmail_oauth_states_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    state_hash = db.Column(db.String(64), nullable=False, index=True)
    initiated_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    redirect_uri = db.Column(db.String(500), nullable=False)
    requested_scopes = db.Column(db.String(500), nullable=True)
    state_expires_at = db.Column(db.DateTime(timezone=True), nullable=False, index=True)
    used_at = db.Column(db.DateTime(timezone=True), nullable=True)

    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")


class EmailDeliveryRecord(db.Model):
    __tablename__ = "email_delivery_records"
    __table_args__ = (
        db.UniqueConstraint(
            "source_notification_id",
            "contact_id",
            "expiry_cycle",
            "notification_stage",
            name="uq_email_delivery_no_duplicate",
        ),
        db.UniqueConstraint(
            "asset_id",
            "recipient_email",
            "expiry_cycle",
            "notification_stage",
            name="uq_email_delivery_asset_recipient",
        ),
        Index("ix_email_delivery_status_retry", "delivery_status", "next_retry_at"),
        Index("ix_email_delivery_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    source_notification_id = db.Column(
        db.Integer, db.ForeignKey("notification_logs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    workbook_id = db.Column(
        db.String(36), db.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    asset_id = db.Column(
        db.Integer, db.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    contact_id = db.Column(
        db.Integer, db.ForeignKey("authorised_contacts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    recipient_email = db.Column(db.String(255), nullable=False, index=True)
    notification_type = db.Column(db.String(64), nullable=False)  # DOMAIN_EXPIRY | SSL_EXPIRY
    expiry_cycle = db.Column(db.String(64), nullable=False)
    notification_stage = db.Column(db.String(64), nullable=False)

    delivery_status = db.Column(db.String(32), nullable=False, default="PENDING", index=True)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    max_attempts = db.Column(db.Integer, nullable=False, default=4)
    next_retry_at = db.Column(db.DateTime(timezone=True), nullable=True, index=True)

    worker_id = db.Column(db.String(120), nullable=True)
    claim_token = db.Column(db.String(64), nullable=True)
    claimed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    attempted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    completed_at = db.Column(db.DateTime(timezone=True), nullable=True)

    # Populated ONLY after Gmail API returns an actual accepted message ID
    provider_message_id = db.Column(db.String(128), nullable=True)
    uncertain_outcome = db.Column(db.Boolean, nullable=False, default=False)
    error_code = db.Column(db.String(64), nullable=True)
    error_summary = db.Column(db.String(500), nullable=True)

    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")

    source_notification = db.relationship("NotificationLog")
    asset = db.relationship("Asset")
    contact = db.relationship("AuthorisedContact")

    def to_safe_dict(self, include_admin_fields: bool = True) -> dict:
        data = {
            "id": self.id,
            "source_notification_id": self.source_notification_id,
            "asset_id": self.asset_id,
            "asset_code": self.asset.asset_id if self.asset else None,
            "hostname": self.asset.domain_or_subdomain if self.asset else None,
            "contact_id": self.contact_id,
            "contact_name": self.contact.contact_name if self.contact else None,
            "recipient_email": self.recipient_email,
            "notification_type": self.notification_type,
            "expiry_cycle": self.expiry_cycle,
            "notification_stage": self.notification_stage,
            "delivery_status": self.delivery_status,
            "attempt_count": int(self.attempt_count or 0),
            "max_attempts": int(self.max_attempts or 4),
            "next_retry_at_display": to_ist_display(self.next_retry_at),
            "attempted_at_display": to_ist_display(self.attempted_at),
            "completed_at_display": to_ist_display(self.completed_at),
            "created_at_display": to_ist_display(self.created_at),
            "provider_message_id": self.provider_message_id,
            "uncertain_outcome": bool(self.uncertain_outcome),
            "error_code": self.error_code,
            "error_summary": self.error_summary,
            "expires_at_display": to_ist_display(self.expires_at),
        }
        if include_admin_fields:
            data["worker_id"] = self.worker_id
        return data
