"""All Renewals / History (Sheet 3) model — subject to strict 10-day retention (Option B)."""

from __future__ import annotations

import enum

from sqlalchemy import Index

from app.extensions import db
from app.utils.time_utils import compute_expiry, to_ist_display, utc_now


class RenewalType(enum.Enum):
    DOMAIN = "DOMAIN"
    SSL = "SSL"


class RenewalEvent(db.Model):
    __tablename__ = "renewal_events"
    __table_args__ = (
        db.UniqueConstraint("workbook_id", "event_id", name="uq_renewal_workbook_event_id"),
        # Duplicate renewal prevention for identical asset, type, effective date, and new expiry
        db.UniqueConstraint(
            "workbook_id",
            "asset_code",
            "renewal_type",
            "effective_renewal_date",
            "new_expiry_date",
            name="uq_renewal_no_duplicate_event",
        ),
        Index("ix_renewals_chronological", "effective_renewal_date", "created_at"),
        Index("ix_renewals_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.String(100), nullable=False, index=True)
    workbook_id = db.Column(
        db.String(36), db.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    asset_id = db.Column(
        db.Integer, db.ForeignKey("assets.id", ondelete="CASCADE"), nullable=True, index=True
    )
    asset_code = db.Column(db.String(100), nullable=False, index=True)
    organisation = db.Column(db.String(255), nullable=True)
    hostname_or_root_domain = db.Column(db.String(255), nullable=True)
    asset_type = db.Column(db.String(100), nullable=True)

    # Strictly DOMAIN or SSL (never merged into a single ambiguous event)
    renewal_type = db.Column(db.String(32), nullable=False)
    previous_issue_or_start_date = db.Column(db.Date, nullable=True)
    previous_expiry_date = db.Column(db.Date, nullable=True)
    new_issue_or_start_date = db.Column(db.Date, nullable=True)
    new_expiry_date = db.Column(db.Date, nullable=True)
    effective_renewal_date = db.Column(db.Date, nullable=False)

    source_channel = db.Column(db.String(64), nullable=True)
    authorised_sender = db.Column(db.String(255), nullable=True)
    verification_method = db.Column(db.String(100), nullable=True)
    confirmation_status = db.Column(db.String(32), nullable=False, default="CONFIRMED")
    provider = db.Column(db.String(200), nullable=True)
    renewal_cost = db.Column(db.Numeric(12, 2), nullable=True)
    currency = db.Column(db.String(10), nullable=True)
    invoice_reference = db.Column(db.String(120), nullable=True)
    pending_update_id = db.Column(
        db.Integer,
        db.ForeignKey("pending_updates.id", ondelete="SET NULL"),
        nullable=True,
        unique=True,
        index=True,
    )
    related_update_code = db.Column(db.String(100), nullable=True, index=True)
    approved_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approved_by_email = db.Column(db.String(255), nullable=True)
    approval_timestamp = db.Column(db.DateTime(timezone=True), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    extra_fields_json = db.Column(db.JSON, nullable=False, default=dict)

    # Strict 10-day retention metadata (no permanent renewal history under Option B)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")

    workbook = db.relationship("Workbook", back_populates="renewal_events")
    asset = db.relationship("Asset", back_populates="renewal_events", foreign_keys=[asset_id])
    pending_update = db.relationship("PendingUpdate", foreign_keys=[pending_update_id])
    approved_by = db.relationship("User", foreign_keys=[approved_by_user_id])

    def to_export_dict(self) -> dict:
        """Canonical ordered row values matching Sheet 3 (All Renewals / History)."""
        return {
            "Event ID": self.event_id,
            "Asset ID": self.asset_code,
            "Organisation": self.organisation or (self.asset.organisation if self.asset else ""),
            "Domain / Hostname": self.hostname_or_root_domain
            or (self.asset.domain_or_subdomain if self.asset else ""),
            "Asset Type": self.asset_type or "",
            "Renewal Type": self.renewal_type,
            "Previous Issue / Start Date": self.previous_issue_or_start_date.isoformat()
            if self.previous_issue_or_start_date
            else "",
            "Previous Expiry Date": self.previous_expiry_date.isoformat() if self.previous_expiry_date else "",
            "New Issue / Start Date": self.new_issue_or_start_date.isoformat()
            if self.new_issue_or_start_date
            else "",
            "New Expiry Date": self.new_expiry_date.isoformat() if self.new_expiry_date else "",
            "Effective Renewal Date": self.effective_renewal_date.isoformat()
            if self.effective_renewal_date
            else "",
            "Source Channel": self.source_channel or "",
            "Authorised Sender": self.authorised_sender or "",
            "Verification Method": self.verification_method or "",
            "Confirmation Status": self.confirmation_status or "",
            "Renewal Cost": float(self.renewal_cost) if self.renewal_cost is not None else "",
            "Notes": self.notes or "",
        }

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "event_id": self.event_id,
            "workbook_id": self.workbook_id,
            "asset_id": self.asset_id,
            "asset_code": self.asset_code,
            "renewal_type": self.renewal_type,
            "effective_renewal_date": self.effective_renewal_date.isoformat()
            if self.effective_renewal_date
            else None,
            "previous_expiry_date": self.previous_expiry_date.isoformat()
            if self.previous_expiry_date
            else None,
            "new_expiry_date": self.new_expiry_date.isoformat() if self.new_expiry_date else None,
            "renewal_cost": float(self.renewal_cost) if self.renewal_cost is not None else None,
            "currency": self.currency,
            "provider": self.provider,
            "invoice_reference": self.invoice_reference,
            "pending_update_id": self.pending_update_id,
            "related_update_code": self.related_update_code,
            "approved_by_user_id": self.approved_by_user_id,
            "approved_by_email": self.approved_by_email,
            "approval_timestamp_display": to_ist_display(self.approval_timestamp),
            "confirmation_status": self.confirmation_status,
            "expires_at_display": to_ist_display(self.expires_at),
            "retention_status": self.retention_status,
        }
