"""Conversation threads, messages (ConversationLog), and attachment metadata (strict 10-day retention)."""

from __future__ import annotations

import uuid

from sqlalchemy import Index

from app.extensions import db
from app.utils.time_utils import compute_expiry, to_ist_display, to_utc_iso, utc_now

CONVERSATION_STATUS_OPEN = "OPEN"
CONVERSATION_STATUS_AWAITING = "AWAITING_PROCESSING"
CONVERSATION_STATUS_CLOSED = "CLOSED"


class Conversation(db.Model):
    """Unique conversation thread owned by an authenticated User or AuthorisedContact."""

    __tablename__ = "conversations"
    __table_args__ = (
        Index("ix_conversations_thread_expires_retention", "expires_at", "retention_status"),
        Index("ix_conversations_owner_updated", "owner_user_id", "updated_at"),
        Index("ix_conversations_contact_updated", "contact_id", "updated_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    conversation_uid = db.Column(
        db.String(36),
        unique=True,
        nullable=False,
        default=lambda: str(uuid.uuid4()),
        index=True,
    )
    owner_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    contact_id = db.Column(
        db.Integer,
        db.ForeignKey("authorised_contacts.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    sender_identity = db.Column(db.String(255), nullable=True)
    recipient_identity = db.Column(db.String(120), nullable=False, default="agent")
    channel = db.Column(db.String(32), nullable=False, default="WEB_DASHBOARD", index=True)
    subject = db.Column(db.String(160), nullable=True)
    status = db.Column(
        db.String(32), nullable=False, default=CONVERSATION_STATUS_AWAITING, index=True
    )
    asset_id = db.Column(
        db.Integer,
        db.ForeignKey("assets.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    asset_code = db.Column(db.String(100), nullable=True, index=True)

    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    updated_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")

    owner_user = db.relationship("User", foreign_keys=[owner_user_id])
    contact = db.relationship("AuthorisedContact", foreign_keys=[contact_id])
    asset = db.relationship("Asset", foreign_keys=[asset_id])
    messages = db.relationship(
        "ConversationLog",
        back_populates="conversation",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="ConversationLog.message_timestamp.asc(), ConversationLog.id.asc()",
    )
    attachments = db.relationship(
        "MessageAttachment",
        back_populates="conversation",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    def to_dict(self, message_count: int | None = None, last_preview: str | None = None) -> dict:
        payload = {
            "conversation_uid": self.conversation_uid,
            "channel": self.channel,
            "subject": self.subject or "Renewal Inquiry",
            "status": self.status,
            "sender_identity": self.sender_identity,
            "recipient_identity": self.recipient_identity,
            "asset_code": self.asset_code,
            "created_at_utc": to_utc_iso(self.created_at),
            "created_at_display": to_ist_display(self.created_at),
            "updated_at_utc": to_utc_iso(self.updated_at),
            "updated_at_display": to_ist_display(self.updated_at),
            "expires_at_utc": to_utc_iso(self.expires_at),
            "expires_at_display": to_ist_display(self.expires_at),
            "retention_status": self.retention_status,
            "ai_configured": False,
        }
        if message_count is not None:
            payload["message_count"] = message_count
        if last_preview is not None:
            payload["last_message_preview"] = last_preview
        return payload


class ConversationLog(db.Model):
    """Individual inbound/outbound message within a Conversation (strict 10-day retention)."""

    __tablename__ = "conversation_logs"
    __table_args__ = (
        Index("ix_conversations_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    message_uid = db.Column(
        db.String(36),
        unique=True,
        nullable=True,
        default=lambda: str(uuid.uuid4()),
        index=True,
    )
    conversation_id = db.Column(
        db.Integer,
        db.ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Nullable so authenticated dashboard Users without an AuthorisedContact row can store messages
    contact_id = db.Column(
        db.Integer,
        db.ForeignKey("authorised_contacts.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    sender_identity = db.Column(db.String(255), nullable=True)
    recipient_identity = db.Column(db.String(120), nullable=True, default="agent")
    channel = db.Column(db.String(32), nullable=False, default="WEB_DASHBOARD")
    asset_id = db.Column(
        db.Integer,
        db.ForeignKey("assets.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    asset_code = db.Column(db.String(100), nullable=True, index=True)
    message_direction = db.Column(db.String(16), nullable=False)  # INBOUND | OUTBOUND
    message_content = db.Column(db.Text, nullable=False)
    message_timestamp = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    processing_status = db.Column(db.String(32), nullable=False, default="AWAITING_PROCESSING")

    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")

    conversation = db.relationship("Conversation", back_populates="messages")
    user = db.relationship("User", foreign_keys=[user_id])
    contact = db.relationship("AuthorisedContact", back_populates="conversations")
    asset = db.relationship("Asset", foreign_keys=[asset_id])
    attachments = db.relationship(
        "MessageAttachment",
        back_populates="message",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "message_uid": self.message_uid,
            "conversation_uid": self.conversation.conversation_uid if self.conversation else None,
            "contact_id": self.contact_id,
            "sender_identity": self.sender_identity,
            "recipient_identity": self.recipient_identity or "agent",
            "channel": self.channel,
            "asset_code": self.asset_code,
            "message_direction": self.message_direction,
            "message_content": self.message_content,
            "message_timestamp": to_ist_display(self.message_timestamp),
            "message_timestamp_utc": to_utc_iso(self.message_timestamp),
            "processing_status": self.processing_status,
            "expires_at_utc": to_utc_iso(self.expires_at),
            "expires_at_display": to_ist_display(self.expires_at),
            "attachments": [a.to_safe_dict() for a in (self.attachments or [])],
        }


class MessageAttachment(db.Model):
    """Metadata for retention-bound message attachments stored in the confined ATTACHMENTS_DIR."""

    __tablename__ = "message_attachments"
    __table_args__ = (
        Index("ix_attachments_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    attachment_uid = db.Column(
        db.String(36),
        unique=True,
        nullable=False,
        default=lambda: str(uuid.uuid4()),
        index=True,
    )
    conversation_id = db.Column(
        db.Integer,
        db.ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    message_id = db.Column(
        db.Integer,
        db.ForeignKey("conversation_logs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    original_filename = db.Column(db.String(255), nullable=False)
    stored_filename = db.Column(db.String(255), nullable=False)
    content_type = db.Column(db.String(120), nullable=True)
    file_size_bytes = db.Column(db.Integer, nullable=False, default=0)

    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")

    conversation = db.relationship("Conversation", back_populates="attachments")
    message = db.relationship("ConversationLog", back_populates="attachments")

    def to_safe_dict(self) -> dict:
        """Never expose internal filesystem paths or stored_filename."""
        return {
            "attachment_uid": self.attachment_uid,
            "original_filename": self.original_filename,
            "content_type": self.content_type,
            "file_size_bytes": self.file_size_bytes,
            "expires_at_display": to_ist_display(self.expires_at),
        }
