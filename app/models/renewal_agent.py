"""Incoming email reply, pending verification case, and post-commit confirmation models (Prompt 12.3).

Strict invariants:
- Unique ``(connection_key, gmail_message_id)`` prevents duplicate processing of
  the same Gmail message across worker restarts or repeated polls.
- Every recognised renewal reply creates/updates a Pending Verification case
  first — Current records are NEVER modified directly from an incoming email.
- Confirmation deliveries are tracked separately from reminder ``EmailDeliveryRecord``
  rows so post-commit confirmation emails retry independently without altering
  reminder deduplication.
- All three tables enforce strict 10-day Option B retention metadata.
"""

from __future__ import annotations

from sqlalchemy import Index

from app.extensions import db
from app.utils.time_utils import compute_expiry, to_ist_display, utc_now


class IncomingRenewalMessage(db.Model):
    __tablename__ = "incoming_renewal_messages"
    __table_args__ = (
        db.UniqueConstraint(
            "connection_key",
            "gmail_message_id",
            name="uq_incoming_renewal_msg_gmail_id",
        ),
        Index("ix_incoming_renewal_msg_thread", "gmail_thread_id", "received_at"),
        Index("ix_incoming_renewal_msg_expires", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    connection_key = db.Column(db.String(64), nullable=False, default="primary_gmail", index=True)
    source_channel = db.Column(db.String(32), nullable=False, default="GMAIL_REPLY", index=True)
    gmail_message_id = db.Column(db.String(128), nullable=False, index=True)
    gmail_thread_id = db.Column(db.String(128), nullable=True, index=True)
    in_reply_to = db.Column(db.String(255), nullable=True)

    sender_email = db.Column(db.String(255), nullable=True, index=True)
    sender_auth_header_status = db.Column(db.String(32), nullable=False, default="UNKNOWN")
    contact_id = db.Column(
        db.Integer, db.ForeignKey("authorised_contacts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    auth_result = db.Column(db.String(64), nullable=False, default="UNAUTHORISED_SENDER", index=True)
    rejection_reason = db.Column(db.String(500), nullable=True)

    raw_subject = db.Column(db.String(255), nullable=True)
    sanitized_body_preview = db.Column(db.Text, nullable=True)
    extracted_payload_json = db.Column(db.JSON, nullable=False, default=dict)
    response_category = db.Column(db.String(64), nullable=False, default="AMBIGUOUS", index=True)
    injection_flags_json = db.Column(db.JSON, nullable=False, default=list)

    matched_workbook_id = db.Column(
        db.String(36), db.ForeignKey("workbooks.id", ondelete="SET NULL"), nullable=True, index=True
    )
    matched_asset_id = db.Column(
        db.Integer, db.ForeignKey("assets.id", ondelete="SET NULL"), nullable=True, index=True
    )
    matched_pending_update_id = db.Column(
        db.Integer, db.ForeignKey("pending_updates.id", ondelete="SET NULL"), nullable=True, index=True
    )
    renewal_type = db.Column(db.String(16), nullable=True)
    expiry_cycle = db.Column(db.String(64), nullable=True)
    processing_status = db.Column(db.String(32), nullable=False, default="PROCESSED", index=True)

    received_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    processed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")

    contact = db.relationship("AuthorisedContact", foreign_keys=[contact_id])
    asset = db.relationship("Asset", foreign_keys=[matched_asset_id])

    def to_safe_dict(self, *, include_body: bool = False) -> dict:
        data = {
            "id": self.id,
            "source_channel": self.source_channel,
            "gmail_message_id": self.gmail_message_id,
            "gmail_thread_id": self.gmail_thread_id,
            "sender_email": self.sender_email,
            "sender_auth_header_status": self.sender_auth_header_status,
            "contact_id": self.contact_id,
            "contact_name": self.contact.contact_name if self.contact else None,
            "auth_result": self.auth_result,
            "rejection_reason": self.rejection_reason,
            "subject": self.raw_subject,
            "response_category": self.response_category,
            "renewal_type": self.renewal_type,
            "matched_asset_id": self.matched_asset_id,
            "matched_asset_code": self.asset.asset_id if self.asset else None,
            "matched_hostname": self.asset.domain_or_subdomain if self.asset else None,
            "processing_status": self.processing_status,
            "received_at_display": to_ist_display(self.received_at),
            "processed_at_display": to_ist_display(self.processed_at),
            "expires_at_display": to_ist_display(self.expires_at),
        }
        if include_body:
            data["sanitized_body_preview"] = self.sanitized_body_preview
            data["extracted_payload"] = self.extracted_payload_json or {}
            data["injection_flags"] = self.injection_flags_json or []
        return data


class RenewalVerificationCase(db.Model):
    __tablename__ = "renewal_verification_cases"
    __table_args__ = (
        db.CheckConstraint(
            "renewal_type IN ('DOMAIN', 'SSL')",
            name="ck_renewal_ver_case_type",
        ),
        Index("ix_renewal_ver_case_status_next", "verification_status", "next_verification_at"),
        Index("ix_renewal_ver_case_asset_type", "asset_id", "renewal_type"),
        Index("ix_renewal_ver_case_expires", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    case_code = db.Column(db.String(64), nullable=False, unique=True, index=True)
    workbook_id = db.Column(
        db.String(36), db.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    asset_id = db.Column(
        db.Integer, db.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    pending_update_id = db.Column(
        db.Integer, db.ForeignKey("pending_updates.id", ondelete="SET NULL"), nullable=True, index=True
    )
    latest_message_id = db.Column(
        db.Integer, db.ForeignKey("incoming_renewal_messages.id", ondelete="SET NULL"), nullable=True, index=True
    )
    contact_id = db.Column(
        db.Integer, db.ForeignKey("authorised_contacts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    renewal_event_id = db.Column(
        db.Integer, db.ForeignKey("renewal_events.id", ondelete="SET NULL"), nullable=True, index=True
    )

    renewal_type = db.Column(db.String(16), nullable=False)  # DOMAIN | SSL
    original_expiry_date = db.Column(db.Date, nullable=True)
    claimed_renewal_date = db.Column(db.Date, nullable=True)
    claimed_new_expiry_date = db.Column(db.Date, nullable=True)
    expected_completion_date = db.Column(db.Date, nullable=True)

    extracted_status = db.Column(db.String(64), nullable=True)
    explanation = db.Column(db.Text, nullable=True)
    evidence_references_json = db.Column(db.JSON, nullable=False, default=list)

    verification_status = db.Column(db.String(64), nullable=False, default="AWAITING_VERIFICATION", index=True)
    outcome_code = db.Column(db.String(64), nullable=True, index=True)
    outcome_reason = db.Column(db.String(500), nullable=True)

    verification_source = db.Column(db.String(120), nullable=True)
    observed_expiry_date = db.Column(db.Date, nullable=True)
    observed_evidence_json = db.Column(db.JSON, nullable=False, default=dict)

    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    max_attempts = db.Column(db.Integer, nullable=False, default=5)
    next_verification_at = db.Column(db.DateTime(timezone=True), nullable=True, index=True)
    last_verified_at = db.Column(db.DateTime(timezone=True), nullable=True)
    auto_updated_at = db.Column(db.DateTime(timezone=True), nullable=True)
    confirmation_status = db.Column(db.String(32), nullable=False, default="NOT_QUEUED")

    worker_id = db.Column(db.String(120), nullable=True)
    claim_token = db.Column(db.String(64), nullable=True)
    claimed_at = db.Column(db.DateTime(timezone=True), nullable=True)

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

    asset = db.relationship("Asset", foreign_keys=[asset_id])
    contact = db.relationship("AuthorisedContact", foreign_keys=[contact_id])
    latest_message = db.relationship("IncomingRenewalMessage", foreign_keys=[latest_message_id])
    pending_update = db.relationship("PendingUpdate", foreign_keys=[pending_update_id])
    renewal_event = db.relationship("RenewalEvent", foreign_keys=[renewal_event_id])

    def to_safe_dict(self, *, include_sensitive: bool = False) -> dict:
        data = {
            "id": self.id,
            "case_code": self.case_code,
            "workbook_id": self.workbook_id,
            "asset_id": self.asset_id,
            "asset_code": self.asset.asset_id if self.asset else None,
            "hostname": self.asset.domain_or_subdomain if self.asset else None,
            "organisation": self.asset.organisation if self.asset else None,
            "pending_update_id": self.pending_update_id,
            "renewal_event_id": self.renewal_event_id,
            "contact_id": self.contact_id,
            "contact_name": self.contact.contact_name if self.contact else None,
            "renewal_type": self.renewal_type,
            "original_expiry_date": self.original_expiry_date.isoformat() if self.original_expiry_date else None,
            "claimed_renewal_date": self.claimed_renewal_date.isoformat() if self.claimed_renewal_date else None,
            "claimed_new_expiry_date": self.claimed_new_expiry_date.isoformat() if self.claimed_new_expiry_date else None,
            "expected_completion_date": self.expected_completion_date.isoformat() if self.expected_completion_date else None,
            "extracted_status": self.extracted_status,
            "verification_status": self.verification_status,
            "outcome_code": self.outcome_code,
            "outcome_reason": self.outcome_reason,
            "verification_source": self.verification_source,
            "observed_expiry_date": self.observed_expiry_date.isoformat() if self.observed_expiry_date else None,
            "attempt_count": int(self.attempt_count or 0),
            "max_attempts": int(self.max_attempts or 5),
            "next_verification_at_display": to_ist_display(self.next_verification_at),
            "last_verified_at_display": to_ist_display(self.last_verified_at),
            "auto_updated_at_display": to_ist_display(self.auto_updated_at),
            "confirmation_status": self.confirmation_status,
            "created_at_display": to_ist_display(self.created_at),
            "updated_at_display": to_ist_display(self.updated_at),
            "expires_at_display": to_ist_display(self.expires_at),
        }
        if include_sensitive:
            data["sender_email"] = self.latest_message.sender_email if self.latest_message else None
            data["sender_auth_result"] = self.latest_message.auth_result if self.latest_message else None
            data["sender_auth_header_status"] = (
                self.latest_message.sender_auth_header_status if self.latest_message else None
            )
            data["explanation"] = self.explanation
            data["evidence_references"] = self.evidence_references_json or []
            data["observed_evidence"] = self.observed_evidence_json or {}
        return data


class RenewalConfirmationDelivery(db.Model):
    __tablename__ = "renewal_confirmation_deliveries"
    __table_args__ = (
        db.UniqueConstraint(
            "case_id",
            "contact_id",
            "notification_kind",
            name="uq_renewal_confirm_delivery_dedup",
        ),
        Index("ix_renewal_confirm_status_retry", "delivery_status", "next_retry_at"),
        Index("ix_renewal_confirm_expires", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    case_id = db.Column(
        db.Integer, db.ForeignKey("renewal_verification_cases.id", ondelete="CASCADE"), nullable=False, index=True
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
    notification_kind = db.Column(db.String(48), nullable=False)  # VERIFIED_UPDATE | NOT_COMPLETED_ACK | ...
    delivery_status = db.Column(db.String(32), nullable=False, default="PENDING", index=True)

    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    max_attempts = db.Column(db.Integer, nullable=False, default=4)
    next_retry_at = db.Column(db.DateTime(timezone=True), nullable=True, index=True)

    worker_id = db.Column(db.String(120), nullable=True)
    claim_token = db.Column(db.String(64), nullable=True)
    claimed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    attempted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    completed_at = db.Column(db.DateTime(timezone=True), nullable=True)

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

    case = db.relationship("RenewalVerificationCase", foreign_keys=[case_id])
    contact = db.relationship("AuthorisedContact", foreign_keys=[contact_id])

    def to_safe_dict(self) -> dict:
        return {
            "id": self.id,
            "case_id": self.case_id,
            "recipient_email": self.recipient_email,
            "contact_name": self.contact.contact_name if self.contact else None,
            "notification_kind": self.notification_kind,
            "delivery_status": self.delivery_status,
            "attempt_count": int(self.attempt_count or 0),
            "max_attempts": int(self.max_attempts or 4),
            "provider_message_id": self.provider_message_id,
            "uncertain_outcome": bool(self.uncertain_outcome),
            "error_code": self.error_code,
            "error_summary": self.error_summary,
            "completed_at_display": to_ist_display(self.completed_at),
            "next_retry_at_display": to_ist_display(self.next_retry_at),
            "expires_at_display": to_ist_display(self.expires_at),
        }
