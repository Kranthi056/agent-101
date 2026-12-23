"""Administrator and application user authentication model with strict 10-day retention."""

from __future__ import annotations

import enum

from flask_login import UserMixin
from sqlalchemy import Index
from werkzeug.security import check_password_hash, generate_password_hash

from app.extensions import db
from app.utils.time_utils import compute_expiry, to_ist_display, utc_now


class UserRole(enum.Enum):
    SUPER_ADMIN = "SUPER_ADMIN"
    ADMIN = "ADMIN"
    VERIFIER = "VERIFIER"
    VIEWER = "VIEWER"


ADMIN_ROLES = (UserRole.SUPER_ADMIN.value, UserRole.ADMIN.value)
VIEW_ROLES = (
    UserRole.SUPER_ADMIN.value,
    UserRole.ADMIN.value,
    UserRole.VERIFIER.value,
    UserRole.VIEWER.value,
)


class User(UserMixin, db.Model):
    __tablename__ = "users"
    __table_args__ = (
        Index("ix_users_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(100), unique=True, nullable=True, index=True)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    full_name = db.Column(db.String(160), nullable=False, default="Administrator")
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(32), nullable=False, default=UserRole.VIEWER.value)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    # Strict 10-day Option B retention metadata (non-nullable: no indefinite user PII or hashes)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")
    last_login_at = db.Column(db.DateTime(timezone=True), nullable=True)

    reviewed_updates = db.relationship(
        "PendingUpdate",
        back_populates="reviewer",
        foreign_keys="PendingUpdate.reviewer_id",
    )
    audit_logs = db.relationship(
        "AuditLog",
        back_populates="actor",
        foreign_keys="AuditLog.actor_id",
    )

    def set_password(self, raw_password: str) -> None:
        self.password_hash = generate_password_hash(raw_password, method="scrypt")

    def check_password(self, raw_password: str) -> bool:
        return check_password_hash(self.password_hash, raw_password)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "username": self.username,
            "email": self.email,
            "full_name": self.full_name,
            "role": self.role,
            "is_active": self.is_active,
            "expires_at_display": to_ist_display(self.expires_at),
            "retention_status": self.retention_status,
        }
