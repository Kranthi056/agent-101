"""SQLAlchemy models for Web Push subscriptions and push delivery tracking (Prompt 12).

Strictly honours:
- Option B 10-day retention (subscriptions, keys metadata, deliveries, snapshots, errors)
- Encrypted storage of subscription endpoint secrets (`p256dh` / `auth`) via Fernet
- Zero plaintext subscription secrets exposed via `to_dict()`
- Unique constraints preventing duplicate subscriptions and duplicate delivery rows
- Strict XOR ownership association: exactly one of User OR AuthorisedContact
"""

from __future__ import annotations

from sqlalchemy import CheckConstraint, Index, UniqueConstraint

from app.extensions import db
from app.utils.time_utils import to_ist_display, to_utc_iso, utc_now


class PushSubscription(db.Model):
    """Per-user OR per-contact browser or mobile Web Push subscription (strict XOR owner)."""

    __tablename__ = "push_subscriptions"
    __table_args__ = (
        UniqueConstraint("endpoint_hash", name="uq_push_sub_endpoint_hash"),
        CheckConstraint(
            "((user_id IS NOT NULL AND contact_id IS NULL) OR (user_id IS NULL AND contact_id IS NOT NULL))",
            name="ck_push_sub_owner_xor",
        ),
        Index("ix_push_sub_user_status", "user_id", "status"),
        Index("ix_push_sub_contact_status", "contact_id", "status"),
        Index("ix_push_sub_expires_at", "expires_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    contact_id = db.Column(
        db.Integer,
        db.ForeignKey("authorised_contacts.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    # SHA-256 hex digest of endpoint URL for safe unique indexing without exposing raw endpoint
    endpoint_hash = db.Column(db.String(64), nullable=False)
    # Full push service endpoint & subscription keys stored Fernet-encrypted at rest
    encrypted_endpoint = db.Column(db.Text, nullable=False)
    encrypted_subscription_keys = db.Column(db.Text, nullable=False)

    # Non-secret device / browser display metadata
    device_label = db.Column(db.String(120), nullable=False, default="Browser Device")
    browser_name = db.Column(db.String(64), nullable=False, default="Unknown Browser")
    platform_label = db.Column(db.String(64), nullable=False, default="Unknown Platform")
    user_agent_summary = db.Column(db.String(255), nullable=True)

    # Explicit consent & subscription lifecycle
    permission_state = db.Column(db.String(24), nullable=False, default="GRANTED")
    status = db.Column(db.String(24), nullable=False, default="ACTIVE", index=True)
    is_enabled = db.Column(db.Boolean, nullable=False, default=True)
    subscription_expires_at = db.Column(db.DateTime(timezone=True), nullable=True)

    last_used_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_success_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_error_code = db.Column(db.String(64), nullable=True)
    last_error_summary = db.Column(db.String(500), nullable=True)

    # Option B 10-day retention fields (UTC)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    retention_status = db.Column(db.String(24), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(24), nullable=False, default="SCHEDULED")

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    contact = db.relationship("AuthorisedContact", foreign_keys=[contact_id], lazy="joined")
    deliveries = db.relationship(
        "PushDeliveryRecord",
        back_populates="subscription",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    def to_dict(self, *, include_owner_meta: bool = False) -> dict:
        """Safe serialized view — NEVER exposes encrypted endpoint or p256dh/auth keys."""
        data = {
            "id": self.id,
            "device_label": self.device_label,
            "browser_name": self.browser_name,
            "platform_label": self.platform_label,
            "permission_state": self.permission_state,
            "status": self.status,
            "is_enabled": bool(self.is_enabled),
            "endpoint_fingerprint": self.endpoint_hash[:12] if self.endpoint_hash else None,
            "subscription_expires_at": to_utc_iso(self.subscription_expires_at),
            "subscription_expires_at_display": to_ist_display(self.subscription_expires_at),
            "last_used_at": to_utc_iso(self.last_used_at),
            "last_used_at_display": to_ist_display(self.last_used_at),
            "last_success_at": to_utc_iso(self.last_success_at),
            "last_success_at_display": to_ist_display(self.last_success_at),
            "last_error_code": self.last_error_code,
            "last_error_summary": self.last_error_summary,
            "created_at": to_utc_iso(self.created_at),
            "created_at_display": to_ist_display(self.created_at),
            "updated_at": to_utc_iso(self.updated_at),
            "updated_at_display": to_ist_display(self.updated_at),
            "expires_at": to_utc_iso(self.expires_at),
            "expires_at_display": to_ist_display(self.expires_at),
            "retention_status": self.retention_status,
        }
        if include_owner_meta:
            data["user_id"] = self.user_id
            data["contact_id"] = self.contact_id
            data["owner_label"] = (
                self.user.email
                if self.user is not None
                else (self.contact.email_address or self.contact.contact_name if self.contact is not None else "Unknown")
            )
        return data


class PushDeliveryRecord(db.Model):
    """Deduplicated outbound Web Push delivery record per reminder/event and subscription."""

    __tablename__ = "push_delivery_records"
    __table_args__ = (
        UniqueConstraint(
            "source_notification_id",
            "subscription_id",
            "expiry_cycle",
            "notification_stage",
            name="uq_push_delivery_reminder_dedup",
        ),
        UniqueConstraint(
            "event_key",
            "subscription_id",
            name="uq_push_delivery_event_dedup",
        ),
        CheckConstraint(
            "((source_notification_id IS NOT NULL AND event_key IS NULL) OR (source_notification_id IS NULL AND event_key IS NOT NULL))",
            name="ck_push_delivery_source_xor_event",
        ),
        Index("ix_push_deliv_status_next_retry", "delivery_status", "next_retry_at"),
        Index("ix_push_deliv_asset_type_status", "asset_id", "notification_type", "delivery_status"),
        Index("ix_push_deliv_expires_at", "expires_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    source_notification_id = db.Column(
        db.Integer,
        db.ForeignKey("notification_logs.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    event_key = db.Column(db.String(160), nullable=True)

    workbook_id = db.Column(
        db.String(36),
        db.ForeignKey("workbooks.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    asset_id = db.Column(
        db.Integer,
        db.ForeignKey("assets.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    subscription_id = db.Column(
        db.Integer,
        db.ForeignKey("push_subscriptions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    contact_id = db.Column(
        db.Integer,
        db.ForeignKey("authorised_contacts.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    notification_type = db.Column(db.String(64), nullable=False)
    expiry_cycle = db.Column(db.String(64), nullable=False, default="SYSTEM")
    notification_stage = db.Column(db.String(64), nullable=False, default="EVENT")
    title = db.Column(db.String(160), nullable=False)
    body_preview = db.Column(db.String(300), nullable=False)
    target_url = db.Column(db.String(255), nullable=False, default="/notifications")

    # Delivery state machine
    delivery_status = db.Column(db.String(24), nullable=False, default="PENDING", index=True)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    max_attempts = db.Column(db.Integer, nullable=False, default=4)
    next_retry_at = db.Column(db.DateTime(timezone=True), nullable=True)

    # Atomic claim coordination
    worker_id = db.Column(db.String(120), nullable=True)
    claim_token = db.Column(db.String(64), nullable=True)
    claimed_at = db.Column(db.DateTime(timezone=True), nullable=True)

    attempted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    completed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    provider_status_code = db.Column(db.Integer, nullable=True)
    uncertain_outcome = db.Column(db.Boolean, nullable=False, default=False)
    error_code = db.Column(db.String(64), nullable=True)
    error_summary = db.Column(db.String(500), nullable=True)

    # Option B 10-day retention fields (UTC)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    retention_status = db.Column(db.String(24), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(24), nullable=False, default="SCHEDULED")

    subscription = db.relationship("PushSubscription", back_populates="deliveries", lazy="joined")
    asset = db.relationship("Asset", foreign_keys=[asset_id], lazy="joined")
    source_notification = db.relationship("NotificationLog", foreign_keys=[source_notification_id])

    def to_dict(self) -> dict:
        """Safe serialized view — never exposes subscription secrets or raw endpoint URL."""
        sub = self.subscription
        asset = self.asset
        return {
            "id": self.id,
            "source_notification_id": self.source_notification_id,
            "workbook_id": self.workbook_id,
            "asset_id": self.asset_id,
            "asset_code": asset.asset_id if asset else None,
            "hostname": asset.domain_or_subdomain if asset else None,
            "subscription_id": self.subscription_id,
            "device_label": sub.device_label if sub else "Removed device",
            "browser_name": sub.browser_name if sub else "Unknown",
            "platform_label": sub.platform_label if sub else "Unknown",
            "notification_type": self.notification_type,
            "expiry_cycle": self.expiry_cycle,
            "notification_stage": self.notification_stage,
            "title": self.title,
            "body_preview": self.body_preview,
            "target_url": self.target_url,
            "delivery_status": self.delivery_status,
            "attempt_count": self.attempt_count,
            "max_attempts": self.max_attempts,
            "next_retry_at": to_utc_iso(self.next_retry_at),
            "next_retry_at_display": to_ist_display(self.next_retry_at),
            "attempted_at": to_utc_iso(self.attempted_at),
            "attempted_at_display": to_ist_display(self.attempted_at),
            "completed_at": to_utc_iso(self.completed_at),
            "completed_at_display": to_ist_display(self.completed_at),
            "provider_status_code": self.provider_status_code,
            "uncertain_outcome": bool(self.uncertain_outcome),
            "error_code": self.error_code,
            "error_summary": self.error_summary,
            "created_at": to_utc_iso(self.created_at),
            "created_at_display": to_ist_display(self.created_at),
            "updated_at": to_utc_iso(self.updated_at),
            "updated_at_display": to_ist_display(self.updated_at),
            "expires_at": to_utc_iso(self.expires_at),
            "expires_at_display": to_ist_display(self.expires_at),
            "retention_status": self.retention_status,
        }
