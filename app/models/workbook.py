"""Workbook lifecycle, status history, and imported guidance (former Notes) models."""

from __future__ import annotations

import enum
import uuid

from sqlalchemy import Index, text

from app.extensions import db
from app.utils.time_utils import compute_expiry, to_ist_display, to_ist_iso, to_utc_iso, utc_now


class WorkbookState(enum.Enum):
    NO_ACTIVE_WORKBOOK = "NO_ACTIVE_WORKBOOK"
    UPLOADED = "UPLOADED"
    VALIDATING = "VALIDATING"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    READY_FOR_IMPORT = "READY_FOR_IMPORT"
    IMPORTED = "IMPORTED"
    ACTIVE = "ACTIVE"
    REPLACEMENT_PENDING = "REPLACEMENT_PENDING"
    REPLACED = "REPLACED"
    DELETION_PENDING = "DELETION_PENDING"
    DELETED = "DELETED"
    EXPIRED = "EXPIRED"


class Workbook(db.Model):
    __tablename__ = "workbooks"
    __table_args__ = (
        # Database-level guarantee: at most ONE active workbook can exist in SQLite
        Index(
            "uq_workbooks_single_active",
            "is_active",
            unique=True,
            sqlite_where=text("is_active = 1"),
        ),
        Index("ix_workbooks_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    original_filename = db.Column(db.String(255), nullable=False)
    stored_filename = db.Column(db.String(255), nullable=True)
    storage_scope = db.Column(db.String(32), nullable=False, default="staging")  # staging | active | deleted
    sha256_hash = db.Column(db.String(64), nullable=False, index=True)
    file_size_bytes = db.Column(db.Integer, nullable=False, default=0)

    state = db.Column(
        db.String(32), nullable=False, default=WorkbookState.UPLOADED.value, index=True
    )
    validation_status = db.Column(db.String(32), nullable=False, default="PENDING")
    import_status = db.Column(db.String(32), nullable=False, default="NOT_IMPORTED")
    is_active = db.Column(db.Boolean, nullable=False, default=False, index=True)

    # Workbook format tracking (three_sheet | legacy_two_sheet)
    source_format = db.Column(db.String(32), nullable=False, default="three_sheet")
    sheet_names_json = db.Column(db.JSON, nullable=False, default=list)
    current_row_count = db.Column(db.Integer, nullable=False, default=0)
    pending_row_count = db.Column(db.Integer, nullable=False, default=0)
    renewal_row_count = db.Column(db.Integer, nullable=False, default=0)

    validation_summary_json = db.Column(db.JSON, nullable=False, default=dict)
    parsed_payload_json = db.Column(db.JSON, nullable=True)
    last_import_summary_json = db.Column(db.JSON, nullable=False, default=dict)

    uploaded_by = db.Column(db.String(255), nullable=False)
    uploaded_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    imported_at = db.Column(db.DateTime(timezone=True), nullable=True)
    deleted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    deletion_status = db.Column(db.String(32), nullable=False, default="NOT_DELETED")

    # Strict 10-day retention metadata (Option B)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")

    # Relationships
    assets = db.relationship(
        "Asset", back_populates="workbook", cascade="all, delete-orphan", passive_deletes=True
    )
    pending_updates = db.relationship(
        "PendingUpdate", back_populates="workbook", cascade="all, delete-orphan", passive_deletes=True
    )
    renewal_events = db.relationship(
        "RenewalEvent", back_populates="workbook", cascade="all, delete-orphan", passive_deletes=True
    )
    guidance_entries = db.relationship(
        "WorkbookGuidance", back_populates="workbook", cascade="all, delete-orphan", passive_deletes=True
    )
    status_history = db.relationship(
        "WorkbookStatusHistory",
        back_populates="workbook",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="WorkbookStatusHistory.created_at.desc()",
    )

    # Canonical aliases matching Prompt 3 specification
    @property
    def file_hash(self) -> str:
        return self.sha256_hash

    @property
    def upload_timestamp(self):
        return self.uploaded_at

    @property
    def import_timestamp(self):
        return self.imported_at

    @property
    def workbook_status(self) -> str:
        return self.state

    @property
    def total_current_records(self) -> int:
        return self.current_row_count

    @property
    def total_pending_records(self) -> int:
        return self.pending_row_count

    @property
    def total_renewal_records(self) -> int:
        return self.renewal_row_count

    def to_summary_dict(self) -> dict:
        return {
            "id": self.id,
            "original_filename": self.original_filename,
            "file_hash": self.sha256_hash,
            "file_size_bytes": self.file_size_bytes,
            "source_format": self.source_format,
            "state": self.state,
            "workbook_status": self.state,
            "validation_status": self.validation_status,
            "import_status": self.import_status,
            "is_active": self.is_active,
            "sheet_names": self.sheet_names_json or [],
            "row_counts": {
                "current": self.current_row_count,
                "pending": self.pending_row_count,
                "renewals": self.renewal_row_count,
                "total": self.current_row_count + self.pending_row_count + self.renewal_row_count,
            },
            "validation_summary": self.validation_summary_json or {},
            "last_import_summary": self.last_import_summary_json or {},
            "uploaded_by": self.uploaded_by,
            "uploaded_at_utc": to_utc_iso(self.uploaded_at),
            "uploaded_at_ist": to_ist_iso(self.uploaded_at),
            "uploaded_at_display": to_ist_display(self.uploaded_at),
            "imported_at_utc": to_utc_iso(self.imported_at),
            "imported_at_ist": to_ist_iso(self.imported_at),
            "imported_at_display": to_ist_display(self.imported_at),
            "created_at_utc": to_utc_iso(self.created_at),
            "expires_at_utc": to_utc_iso(self.expires_at),
            "expires_at_ist": to_ist_iso(self.expires_at),
            "expires_at_display": to_ist_display(self.expires_at),
            "retention_status": self.retention_status,
            "scheduled_deletion_status": self.scheduled_deletion_status,
            "deletion_status": self.deletion_status,
        }


class WorkbookStatusHistory(db.Model):
    """Chronological lifecycle transitions for a workbook (subject to 10-day retention)."""

    __tablename__ = "workbook_status_history"

    id = db.Column(db.Integer, primary_key=True)
    workbook_id = db.Column(
        db.String(36), db.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    from_state = db.Column(db.String(32), nullable=True)
    to_state = db.Column(db.String(32), nullable=False)
    action = db.Column(db.String(64), nullable=False)
    actor_email = db.Column(db.String(255), nullable=False)
    message = db.Column(db.String(500), nullable=False, default="")

    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")

    workbook = db.relationship("Workbook", back_populates="status_history")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "workbook_id": self.workbook_id,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "action": self.action,
            "actor_email": self.actor_email,
            "message": self.message,
            "created_at_utc": to_utc_iso(self.created_at),
            "created_at_display": to_ist_display(self.created_at),
            "expires_at_display": to_ist_display(self.expires_at),
            "retention_status": self.retention_status,
        }


class WorkbookGuidance(db.Model):
    """Stores original workbook Notes content as application guidance metadata."""

    __tablename__ = "workbook_guidance"

    id = db.Column(db.Integer, primary_key=True)
    workbook_id = db.Column(
        db.String(36), db.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_sheet = db.Column(db.String(120), nullable=False, default="Notes")
    row_number = db.Column(db.Integer, nullable=False)
    content = db.Column(db.Text, nullable=False)

    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")

    workbook = db.relationship("Workbook", back_populates="guidance_entries")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "source_sheet": self.source_sheet,
            "row_number": self.row_number,
            "content": self.content,
            "expires_at_display": to_ist_display(self.expires_at),
        }
