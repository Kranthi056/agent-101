"""Monitoring models for daily scheduler leases, run summaries, and per-asset checks (Prompts 8 & 10)."""

from __future__ import annotations

from sqlalchemy import Index

from app.extensions import db
from app.utils.time_utils import compute_expiry, to_ist_display, to_utc_iso, utc_now


class MonitoringRun(db.Model):
    """One scheduled or manual monitoring execution summary for an active workbook."""

    __tablename__ = "monitoring_runs"
    __table_args__ = (
        db.UniqueConstraint("run_id", name="uq_monitoring_runs_run_id"),
        db.UniqueConstraint("schedule_slot_key", name="uq_monitoring_runs_schedule_slot_key"),
        Index("ix_monitoring_runs_wb_started", "workbook_id", "started_at"),
        Index("ix_monitoring_runs_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    run_id = db.Column(db.String(64), nullable=False, index=True)
    # Non-null ONLY for SCHEDULED runs: "{workbook_id}:{YYYY-MM-DD}" prevents duplicate daily runs
    schedule_slot_key = db.Column(db.String(120), nullable=True, index=True)
    workbook_id = db.Column(
        db.String(36), db.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    trigger_source = db.Column(db.String(16), nullable=False, default="SCHEDULED")  # SCHEDULED | MANUAL
    scheduled_for_date_ist = db.Column(db.Date, nullable=True, index=True)
    # RUNNING | COMPLETED | PARTIAL | FAILED
    status = db.Column(db.String(24), nullable=False, default="RUNNING", index=True)
    started_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    completed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    worker_id = db.Column(db.String(120), nullable=True)
    triggered_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    summary_json = db.Column(db.JSON, nullable=False, default=dict)
    attempt_count = db.Column(db.Integer, nullable=False, default=1)
    error_message = db.Column(db.Text, nullable=True)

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

    workbook = db.relationship("Workbook")
    triggered_by = db.relationship("User", foreign_keys=[triggered_by_user_id])

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "run_id": self.run_id,
            "schedule_slot_key": self.schedule_slot_key,
            "workbook_id": self.workbook_id,
            "trigger_source": self.trigger_source,
            "scheduled_for_date_ist": self.scheduled_for_date_ist.isoformat()
            if self.scheduled_for_date_ist
            else None,
            "status": self.status,
            "started_at_utc": to_utc_iso(self.started_at),
            "started_at_display": to_ist_display(self.started_at),
            "completed_at_utc": to_utc_iso(self.completed_at),
            "completed_at_display": to_ist_display(self.completed_at),
            "worker_id": self.worker_id,
            "triggered_by_email": self.triggered_by.email if self.triggered_by else None,
            "summary": self.summary_json or {},
            "attempt_count": int(self.attempt_count or 1),
            "error_message": self.error_message,
            "expires_at_display": to_ist_display(self.expires_at),
        }


class SchedulerLease(db.Model):
    """Database-backed worker lease and heartbeat state suitable for SQLite deployment."""

    __tablename__ = "scheduler_leases"
    __table_args__ = (
        db.UniqueConstraint("lease_key", name="uq_scheduler_leases_lease_key"),
        Index("ix_scheduler_leases_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    lease_key = db.Column(db.String(64), nullable=False, default="daily_monitoring", index=True)
    worker_id = db.Column(db.String(120), nullable=True)
    # Fencing token & monotonic generation incremented on every lease acquisition (never exposed publicly)
    ownership_token = db.Column(db.String(64), nullable=True)
    lease_generation = db.Column(db.Integer, nullable=False, default=0)
    # RUNNING | STOPPED | FAILED | NOT_CONFIGURED
    worker_state = db.Column(db.String(32), nullable=False, default="STOPPED")
    # LAST_RUN_SUCCESS | LAST_RUN_FAILED | NONE
    last_run_status = db.Column(db.String(32), nullable=False, default="NONE")
    lease_acquired_at = db.Column(db.DateTime(timezone=True), nullable=True)
    lease_expires_at = db.Column(db.DateTime(timezone=True), nullable=True)
    heartbeat_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_run_id = db.Column(db.String(64), nullable=True)
    last_run_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_success_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_completed_slot_date_ist = db.Column(db.Date, nullable=True)
    last_completed_workbook_id = db.Column(db.String(36), nullable=True)
    next_scheduled_run_at = db.Column(db.DateTime(timezone=True), nullable=True)
    configured_time_ist = db.Column(db.String(16), nullable=False, default="09:00")
    configured_timezone = db.Column(db.String(64), nullable=False, default="Asia/Kolkata")
    last_error = db.Column(db.Text, nullable=True)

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

    def to_dict(self) -> dict:
        return {
            "lease_key": self.lease_key,
            "worker_id": self.worker_id,
            "lease_generation": int(self.lease_generation or 0),
            "worker_state": self.worker_state,
            "last_run_status": self.last_run_status,
            "heartbeat_at_utc": to_utc_iso(self.heartbeat_at),
            "heartbeat_at_display": to_ist_display(self.heartbeat_at),
            "lease_expires_at_utc": to_utc_iso(self.lease_expires_at),
            "last_run_id": self.last_run_id,
            "last_run_at_utc": to_utc_iso(self.last_run_at),
            "last_run_at_display": to_ist_display(self.last_run_at),
            "last_success_at_utc": to_utc_iso(self.last_success_at),
            "last_success_at_display": to_ist_display(self.last_success_at),
            "last_completed_slot_date_ist": self.last_completed_slot_date_ist.isoformat()
            if self.last_completed_slot_date_ist
            else None,
            "last_completed_workbook_id": self.last_completed_workbook_id,
            "next_scheduled_run_utc": to_utc_iso(self.next_scheduled_run_at),
            "next_scheduled_run_display": to_ist_display(self.next_scheduled_run_at),
            "configured_time_ist": self.configured_time_ist,
            "configured_timezone": self.configured_timezone,
            "last_error": self.last_error,
            "expires_at_display": to_ist_display(self.expires_at),
        }


class MonitoringLog(db.Model):
    __tablename__ = "monitoring_logs"
    __table_args__ = (
        Index("ix_monitoring_expires_retention", "expires_at", "retention_status"),
        Index("ix_monitoring_workbook_asset_ts", "workbook_id", "asset_id", "check_timestamp"),
        Index("ix_monitoring_logs_run_id", "run_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    run_id = db.Column(
        db.String(64), db.ForeignKey("monitoring_runs.run_id", ondelete="SET NULL"), nullable=True
    )
    monitoring_type = db.Column(db.String(32), nullable=True, default="SSL_INSPECTION")  # DOMAIN_CALCULATION | SSL_INSPECTION
    trigger_source = db.Column(db.String(16), nullable=True, default="MANUAL")  # SCHEDULED | MANUAL
    workbook_id = db.Column(
        db.String(36), db.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=True, index=True
    )
    asset_id = db.Column(
        db.Integer, db.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    hostname = db.Column(db.String(255), nullable=False, index=True)
    started_at = db.Column(db.DateTime(timezone=True), nullable=True)
    completed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    check_timestamp = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    # SSL: VALID | EXPIRING | EXPIRED | HOSTNAME_MISMATCH | UNTRUSTED_CERT | INVALID_CERT | TLS_ERROR | DNS_ERROR | BLOCKED_NETWORK | NOT_INSPECTED
    # DOMAIN: Active | Renewal Progress | Renewal Upcoming | Expired | Unknown | SKIPPED_SUBDOMAIN
    check_status = db.Column(db.String(32), nullable=False)
    calculated_status = db.Column(db.String(32), nullable=True)
    days_remaining = db.Column(db.Integer, nullable=True)
    certificate_issuer = db.Column(db.String(255), nullable=True)
    certificate_subject = db.Column(db.String(255), nullable=True)
    certificate_serial_number = db.Column(db.String(200), nullable=True)
    certificate_fingerprint = db.Column(db.String(255), nullable=True)
    certificate_san_names = db.Column(db.Text, nullable=True)
    certificate_issue_date = db.Column(db.Date, nullable=True)
    certificate_expiry_date = db.Column(db.Date, nullable=True)
    hostname_verified = db.Column(db.Boolean, nullable=True)
    hostname_coverage_status = db.Column(db.String(64), nullable=True)
    verification_result = db.Column(db.String(64), nullable=True)
    observed_change_detected = db.Column(db.Boolean, nullable=False, default=False)
    pending_update_id = db.Column(
        db.Integer, db.ForeignKey("pending_updates.id", ondelete="SET NULL"), nullable=True, index=True
    )
    requested_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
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

    asset = db.relationship("Asset", back_populates="monitoring_logs")
    workbook = db.relationship("Workbook")
    pending_update = db.relationship("PendingUpdate", foreign_keys=[pending_update_id])
    requested_by = db.relationship("User", foreign_keys=[requested_by_user_id])

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "run_id": self.run_id,
            "monitoring_type": self.monitoring_type or "SSL_INSPECTION",
            "trigger_source": self.trigger_source or "MANUAL",
            "workbook_id": self.workbook_id,
            "asset_id": self.asset_id,
            "asset_code": self.asset.asset_id if self.asset else None,
            "hostname": self.hostname,
            "started_at": to_ist_display(self.started_at),
            "completed_at": to_ist_display(self.completed_at),
            "check_timestamp": to_ist_display(self.check_timestamp),
            "check_status": self.check_status,
            "calculated_status": self.calculated_status,
            "days_remaining": self.days_remaining,
            "certificate_issuer": self.certificate_issuer,
            "certificate_subject": self.certificate_subject,
            "certificate_serial_number": self.certificate_serial_number,
            "certificate_fingerprint": self.certificate_fingerprint,
            "certificate_san_names": self.certificate_san_names,
            "certificate_issue_date": self.certificate_issue_date.isoformat()
            if self.certificate_issue_date
            else None,
            "certificate_expiry_date": self.certificate_expiry_date.isoformat()
            if self.certificate_expiry_date
            else None,
            "hostname_verified": self.hostname_verified,
            "hostname_coverage_status": self.hostname_coverage_status,
            "verification_result": self.verification_result,
            "observed_change_detected": bool(self.observed_change_detected),
            "pending_update_id": self.pending_update_id,
            "requested_by_email": self.requested_by.email if self.requested_by else None,
            "error_message": self.error_message,
            "expires_at_display": to_ist_display(self.expires_at),
        }
