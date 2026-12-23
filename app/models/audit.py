"""Retention-bound AuditLog model (strict 10-day expiry under Option B)."""

from __future__ import annotations

from sqlalchemy import Index

from app.extensions import db
from app.utils.time_utils import compute_expiry, to_ist_display, to_utc_iso, utc_now


class AuditLog(db.Model):
    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    actor_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    actor_identity = db.Column(db.String(255), nullable=False)
    action = db.Column(db.String(100), nullable=False, index=True)
    target_type = db.Column(db.String(64), nullable=False)
    target_id = db.Column(db.String(100), nullable=True)
    action_summary = db.Column(db.String(500), nullable=False, default="")
    status = db.Column(db.String(32), nullable=False, default="SUCCESS")
    timestamp = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)

    # Strict 10-day retention metadata
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")

    actor = db.relationship("User", back_populates="audit_logs", foreign_keys=[actor_id])

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "actor_id": self.actor_id,
            "actor_identity": self.actor_identity,
            "action": self.action,
            "target_type": self.target_type,
            "target_id": self.target_id,
            "action_summary": self.action_summary,
            "status": self.status,
            "timestamp_utc": to_utc_iso(self.timestamp),
            "timestamp_display": to_ist_display(self.timestamp),
            "expires_at_display": to_ist_display(self.expires_at),
            "retention_status": self.retention_status,
        }


# Backwards-compatible alias for Prompt 2 imports
AuditRecord = AuditLog
