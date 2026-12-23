"""NotificationLog model preventing duplicate alerts per asset, cycle, stage, and channel."""

from __future__ import annotations

from sqlalchemy import Index

from app.extensions import db
from app.utils.time_utils import compute_expiry, to_ist_display, utc_now


class NotificationLog(db.Model):
    __tablename__ = "notification_logs"
    __table_args__ = (
        db.UniqueConstraint(
            "asset_id",
            "expiry_cycle",
            "notification_stage",
            "channel",
            "recipient",
            name="uq_notification_no_duplicate",
        ),
        Index("ix_notifications_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    asset_id = db.Column(
        db.Integer, db.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    notification_type = db.Column(db.String(64), nullable=False)  # DOMAIN_EXPIRY | SSL_EXPIRY | PENDING_REVIEW
    expiry_cycle = db.Column(db.String(64), nullable=False)  # e.g. "DOMAIN:2027-06-30"
    notification_stage = db.Column(db.String(64), nullable=False)  # e.g. "15D" | "7D" | "1D" | "EXPIRED"
    recipient = db.Column(db.String(255), nullable=False)
    channel = db.Column(db.String(32), nullable=False)  # EMAIL | SMS | DASHBOARD
    delivery_status = db.Column(db.String(32), nullable=False, default="PENDING")  # PENDING | SENT | FAILED | CANCELLED
    sent_at = db.Column(db.DateTime(timezone=True), nullable=True)
    error_message = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")

    asset = db.relationship("Asset", back_populates="notification_logs")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "asset_id": self.asset_id,
            "notification_type": self.notification_type,
            "expiry_cycle": self.expiry_cycle,
            "notification_stage": self.notification_stage,
            "recipient": self.recipient,
            "channel": self.channel,
            "delivery_status": self.delivery_status,
            "sent_at": to_ist_display(self.sent_at),
            "error_message": self.error_message,
            "expires_at_display": to_ist_display(self.expires_at),
        }
