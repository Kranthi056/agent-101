"""Updated / Pending Verification (Sheet 2) model."""

from __future__ import annotations

import enum
import uuid

from sqlalchemy import Index

from app.extensions import db
from app.utils.time_utils import compute_expiry, to_ist_display, utc_now


class PendingStatus(enum.Enum):
    RECEIVED = "RECEIVED"
    PARSED = "PARSED"
    NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
    PENDING_CONFIRMATION = "PENDING_CONFIRMATION"
    PENDING = "PENDING"
    VERIFIED = "VERIFIED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    APPLIED = "APPLIED"
    CANCELLED = "CANCELLED"


ALLOWED_PENDING_STATUSES = {s.value for s in PendingStatus}
TERMINAL_PENDING_STATUSES = frozenset(
    {
        PendingStatus.APPLIED.value,
        PendingStatus.APPROVED.value,
        PendingStatus.REJECTED.value,
        PendingStatus.VERIFIED.value,
        PendingStatus.CANCELLED.value,
    }
)
OPEN_PENDING_STATUSES = frozenset(
    {
        PendingStatus.RECEIVED.value,
        PendingStatus.PARSED.value,
        PendingStatus.NEEDS_CLARIFICATION.value,
        PendingStatus.PENDING_CONFIRMATION.value,
        PendingStatus.PENDING.value,
    }
)


class PendingUpdate(db.Model):
    __tablename__ = "pending_updates"
    __table_args__ = (
        db.UniqueConstraint("workbook_id", "update_id", name="uq_pending_workbook_update_id"),
        Index("ix_pending_status", "processing_status"),
        Index("ix_pending_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    update_id = db.Column(
        db.String(100), nullable=False, default=lambda: f"UPD-{uuid.uuid4().hex[:8].upper()}", index=True
    )
    workbook_id = db.Column(
        db.String(36), db.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    asset_id = db.Column(
        db.Integer, db.ForeignKey("assets.id", ondelete="CASCADE"), nullable=True, index=True
    )
    # Preserves incoming business asset code (e.g., AST-001) even before linking
    target_asset_code = db.Column(db.String(100), nullable=False, index=True)
    organisation = db.Column(db.String(255), nullable=True)
    hostname_or_domain = db.Column(db.String(255), nullable=True)

    received_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    source_channel = db.Column(db.String(64), nullable=False, default="WORKBOOK_UPLOAD")
    sender_identity = db.Column(db.String(255), nullable=True)
    update_type = db.Column(db.String(64), nullable=False)  # DOMAIN | SSL | WEBSITE | IDENTITY | OTHER
    asset_type = db.Column(db.String(100), nullable=True)
    field_name = db.Column(db.String(120), nullable=True)
    previous_value = db.Column(db.Text, nullable=True)
    proposed_value = db.Column(db.Text, nullable=True)
    previous_expiry_date = db.Column(db.Date, nullable=True)
    parsed_renewal_start_date = db.Column(db.Date, nullable=True)
    parsed_expiry_date = db.Column(db.Date, nullable=True)
    proposed_registrar = db.Column(db.String(200), nullable=True)
    proposed_renewal_cost = db.Column(db.Numeric(12, 2), nullable=True)
    proposed_currency = db.Column(db.String(10), nullable=True)
    proposed_auto_renew = db.Column(db.String(32), nullable=True)
    transaction_reference = db.Column(db.String(120), nullable=True)
    evidence_reference = db.Column(db.String(500), nullable=True)

    processing_status = db.Column(
        db.String(32), nullable=False, default=PendingStatus.PENDING_CONFIRMATION.value
    )
    submitted_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    reviewer_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    confirmation_timestamp = db.Column(db.DateTime(timezone=True), nullable=True)
    rejection_reason = db.Column(db.Text, nullable=True)
    cancelled_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    cancelled_at = db.Column(db.DateTime(timezone=True), nullable=True)
    cancellation_reason = db.Column(db.Text, nullable=True)
    notes = db.Column(db.Text, nullable=True)
    extra_fields_json = db.Column(db.JSON, nullable=False, default=dict)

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

    workbook = db.relationship("Workbook", back_populates="pending_updates")
    asset = db.relationship("Asset", back_populates="pending_updates", foreign_keys=[asset_id])
    reviewer = db.relationship("User", back_populates="reviewed_updates", foreign_keys=[reviewer_id])
    submitted_by = db.relationship("User", foreign_keys=[submitted_by_user_id])
    cancelled_by = db.relationship("User", foreign_keys=[cancelled_by_user_id])

    def to_export_dict(self) -> dict:
        """Canonical ordered row values matching Sheet 2 (Updated / Pending Verification)."""
        return {
            "Update ID": self.update_id,
            "Received Date/Time": to_ist_display(self.received_at) or "",
            "Source Channel": self.source_channel or "",
            "Sender Identity": self.sender_identity or "",
            "Asset ID": self.target_asset_code or (self.asset.asset_id if self.asset else ""),
            "Organisation": self.organisation or (self.asset.organisation if self.asset else ""),
            "Domain / Hostname": self.hostname_or_domain
            or (self.asset.domain_or_subdomain if self.asset else ""),
            "Asset Type": self.asset_type or "",
            "Update Type": self.update_type or "",
            "Field Name": self.field_name or "",
            "Previous Value": self.previous_value or "",
            "Proposed Value": self.proposed_value or "",
            "Renewal Start Date": self.parsed_renewal_start_date.isoformat()
            if self.parsed_renewal_start_date
            else "",
            "Proposed Expiry Date": self.parsed_expiry_date.isoformat() if self.parsed_expiry_date else "",
            "Evidence": self.evidence_reference or "",
            "Processing Status": self.processing_status,
            "Reviewer": self.reviewer.email if self.reviewer else "",
            "Confirmation Date": to_ist_display(self.confirmation_timestamp) or "",
            "Rejection Reason": self.rejection_reason or "",
        }

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "update_id": self.update_id,
            "workbook_id": self.workbook_id,
            "asset_id": self.asset_id,
            "target_asset_code": self.target_asset_code,
            "organisation": self.organisation,
            "hostname_or_domain": self.hostname_or_domain,
            "source_channel": self.source_channel,
            "sender_identity": self.sender_identity,
            "submitted_by_user_id": self.submitted_by_user_id,
            "submitted_by_email": self.submitted_by.email if self.submitted_by else None,
            "update_type": self.update_type,
            "field_name": self.field_name,
            "previous_value": self.previous_value,
            "proposed_value": self.proposed_value,
            "previous_expiry_date": self.previous_expiry_date.isoformat()
            if self.previous_expiry_date
            else None,
            "parsed_renewal_start_date": self.parsed_renewal_start_date.isoformat()
            if self.parsed_renewal_start_date
            else None,
            "parsed_expiry_date": self.parsed_expiry_date.isoformat() if self.parsed_expiry_date else None,
            "proposed_registrar": self.proposed_registrar,
            "proposed_renewal_cost": float(self.proposed_renewal_cost)
            if self.proposed_renewal_cost is not None
            else None,
            "proposed_currency": self.proposed_currency,
            "proposed_auto_renew": self.proposed_auto_renew,
            "transaction_reference": self.transaction_reference,
            "evidence_reference": self.evidence_reference,
            "processing_status": self.processing_status,
            "reviewer_id": self.reviewer_id,
            "reviewer_email": self.reviewer.email if self.reviewer else None,
            "confirmation_timestamp": to_ist_display(self.confirmation_timestamp),
            "rejection_reason": self.rejection_reason,
            "cancelled_by_user_id": self.cancelled_by_user_id,
            "cancelled_by_email": self.cancelled_by.email if self.cancelled_by else None,
            "cancelled_at": to_ist_display(self.cancelled_at),
            "cancellation_reason": self.cancellation_reason,
            "notes": self.notes,
            "received_at_display": to_ist_display(self.received_at),
            "expires_at_display": to_ist_display(self.expires_at),
            "retention_status": self.retention_status,
        }
