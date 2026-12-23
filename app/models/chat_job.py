"""Durable multi-user AI chat message processing job queue model (Prompt 12.4).

Guarantees:
- Accepted messages are persisted before processing starts.
- Unique message_id and idempotency_key prevent duplicate processing.
- Claim token + claimed_at allow safe stale-claim recovery after worker crashes.
- Strict 10-day Option B retention applies to jobs, retry state, and error summaries.
"""

from __future__ import annotations

import uuid

from sqlalchemy import CheckConstraint, Index

from app.extensions import db
from app.utils.time_utils import compute_expiry, to_ist_display, to_utc_iso, utc_now


class MessageProcessingJob(db.Model):
    __tablename__ = "message_processing_jobs"
    __table_args__ = (
        db.UniqueConstraint("message_id", name="uq_msg_job_message_id"),
        db.UniqueConstraint("idempotency_key", name="uq_msg_job_idempotency_key"),
        CheckConstraint(
            "status IN ('QUEUED','CLAIMED','PROCESSING','COMPLETED','RETRY_PENDING','FAILED','AI_NOT_CONFIGURED')",
            name="ck_msg_job_status",
        ),
        Index("ix_msg_jobs_status_retry", "status", "next_retry_at"),
        Index("ix_msg_jobs_conv_created", "conversation_id", "created_at"),
        Index("ix_msg_jobs_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    job_uid = db.Column(
        db.String(36),
        unique=True,
        nullable=False,
        default=lambda: str(uuid.uuid4()),
        index=True,
    )
    conversation_id = db.Column(
        db.Integer, db.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    message_id = db.Column(
        db.Integer, db.ForeignKey("conversation_logs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    response_message_id = db.Column(
        db.Integer, db.ForeignKey("conversation_logs.id", ondelete="SET NULL"), nullable=True
    )
    owner_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    contact_id = db.Column(
        db.Integer, db.ForeignKey("authorised_contacts.id", ondelete="CASCADE"), nullable=True, index=True
    )
    idempotency_key = db.Column(db.String(64), nullable=False)
    status = db.Column(db.String(32), nullable=False, default="QUEUED", index=True)
    model_name = db.Column(db.String(80), nullable=True)

    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    max_attempts = db.Column(db.Integer, nullable=False, default=3)
    next_retry_at = db.Column(db.DateTime(timezone=True), nullable=True, index=True)

    worker_id = db.Column(db.String(120), nullable=True)
    claim_token = db.Column(db.String(64), nullable=True)
    claimed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    started_at = db.Column(db.DateTime(timezone=True), nullable=True)
    completed_at = db.Column(db.DateTime(timezone=True), nullable=True)

    last_error_code = db.Column(db.String(64), nullable=True)
    last_error_summary = db.Column(db.String(500), nullable=True)
    renewal_case_code = db.Column(db.String(64), nullable=True)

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

    conversation = db.relationship("Conversation", foreign_keys=[conversation_id])
    message = db.relationship("ConversationLog", foreign_keys=[message_id])
    response_message = db.relationship("ConversationLog", foreign_keys=[response_message_id])

    def to_safe_dict(self) -> dict:
        return {
            "job_uid": self.job_uid,
            "conversation_uid": self.conversation.conversation_uid if self.conversation else None,
            "message_uid": self.message.message_uid if self.message else None,
            "status": self.status,
            "model_name": self.model_name,
            "attempt_count": int(self.attempt_count or 0),
            "max_attempts": int(self.max_attempts or 3),
            "worker_id": self.worker_id,
            "next_retry_at_display": to_ist_display(self.next_retry_at) if self.next_retry_at else None,
            "started_at_display": to_ist_display(self.started_at) if self.started_at else None,
            "completed_at_display": to_ist_display(self.completed_at) if self.completed_at else None,
            "last_error_code": self.last_error_code,
            "last_error_summary": self.last_error_summary,
            "renewal_case_code": self.renewal_case_code,
            "created_at_utc": to_utc_iso(self.created_at),
            "created_at_display": to_ist_display(self.created_at),
            "expires_at_display": to_ist_display(self.expires_at),
        }
