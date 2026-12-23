"""Asset-level access assignment model for Users and AuthorisedContacts (10-day retention)."""

from __future__ import annotations

from sqlalchemy import CheckConstraint, Index, UniqueConstraint

from app.extensions import db
from app.utils.time_utils import compute_expiry, to_ist_display, utc_now


class AssetAccessAssignment(db.Model):
    """Maps a User or AuthorisedContact to permitted asset business codes (least privilege)."""

    __tablename__ = "asset_access_assignments"
    __table_args__ = (
        CheckConstraint(
            "(user_id IS NOT NULL AND contact_id IS NULL) OR (user_id IS NULL AND contact_id IS NOT NULL)",
            name="ck_asset_access_exactly_one_subject",
        ),
        UniqueConstraint("user_id", "asset_code", name="uq_asset_access_user_code"),
        UniqueConstraint("contact_id", "asset_code", name="uq_asset_access_contact_code"),
        Index("ix_asset_access_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    contact_id = db.Column(
        db.Integer,
        db.ForeignKey("authorised_contacts.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    asset_id = db.Column(
        db.Integer, db.ForeignKey("assets.id", ondelete="CASCADE"), nullable=True, index=True
    )
    asset_code = db.Column(db.String(100), nullable=False, index=True)
    access_level = db.Column(db.String(32), nullable=False, default="READ")  # READ | SUBMIT | MANAGE
    granted_by_user_id = db.Column(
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

    contact = db.relationship("AuthorisedContact", back_populates="asset_assignments")
    user = db.relationship("User", foreign_keys=[user_id])
    granted_by = db.relationship("User", foreign_keys=[granted_by_user_id])

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "contact_id": self.contact_id,
            "asset_code": self.asset_code,
            "access_level": self.access_level,
            "created_at_display": to_ist_display(self.created_at),
            "expires_at_display": to_ist_display(self.expires_at),
        }
