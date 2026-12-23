"""Add monitoring_runs, scheduler_leases, and monitoring_logs run-tracking columns.

Revision ID: 0008_daily_scheduler_monitoring
Revises: 0007_ssl_certificate_reader
Create Date: 2026-12-21
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0008_daily_scheduler_monitoring"
down_revision = "0007_ssl_certificate_reader"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "monitoring_runs",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("schedule_slot_key", sa.String(length=120), nullable=True),
        sa.Column("workbook_id", sa.String(length=36), nullable=False),
        sa.Column("trigger_source", sa.String(length=16), nullable=False, server_default="SCHEDULED"),
        sa.Column("scheduled_for_date_ist", sa.Date(), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="RUNNING"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("worker_id", sa.String(length=120), nullable=True),
        sa.Column("triggered_by_user_id", sa.Integer(), nullable=True),
        sa.Column("summary_json", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(length=32), nullable=False, server_default="ACTIVE"),
        sa.Column("scheduled_deletion_status", sa.String(length=32), nullable=False, server_default="SCHEDULED"),
        sa.ForeignKeyConstraint(["workbook_id"], ["workbooks.id"], name="fk_monitoring_runs_workbook_id", ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["triggered_by_user_id"], ["users.id"], name="fk_monitoring_runs_user_id", ondelete="SET NULL"),
        sa.UniqueConstraint("run_id", name="uq_monitoring_runs_run_id"),
        sa.UniqueConstraint("schedule_slot_key", name="uq_monitoring_runs_schedule_slot_key"),
    )
    op.create_index("ix_monitoring_runs_run_id", "monitoring_runs", ["run_id"], unique=False)
    op.create_index("ix_monitoring_runs_schedule_slot_key", "monitoring_runs", ["schedule_slot_key"], unique=False)
    op.create_index("ix_monitoring_runs_workbook_id", "monitoring_runs", ["workbook_id"], unique=False)
    op.create_index("ix_monitoring_runs_scheduled_for_date_ist", "monitoring_runs", ["scheduled_for_date_ist"], unique=False)
    op.create_index("ix_monitoring_runs_status", "monitoring_runs", ["status"], unique=False)
    op.create_index("ix_monitoring_runs_started_at", "monitoring_runs", ["started_at"], unique=False)
    op.create_index("ix_monitoring_runs_triggered_by_user_id", "monitoring_runs", ["triggered_by_user_id"], unique=False)
    op.create_index("ix_monitoring_runs_created_at", "monitoring_runs", ["created_at"], unique=False)
    op.create_index("ix_monitoring_runs_expires_at", "monitoring_runs", ["expires_at"], unique=False)
    op.create_index("ix_monitoring_runs_retention_status", "monitoring_runs", ["retention_status"], unique=False)
    op.create_index("ix_monitoring_runs_wb_started", "monitoring_runs", ["workbook_id", "started_at"], unique=False)
    op.create_index("ix_monitoring_runs_expires_retention", "monitoring_runs", ["expires_at", "retention_status"], unique=False)

    op.create_table(
        "scheduler_leases",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("lease_key", sa.String(length=64), nullable=False, server_default="daily_monitoring"),
        sa.Column("worker_id", sa.String(length=120), nullable=True),
        sa.Column("ownership_token", sa.String(length=64), nullable=True),
        sa.Column("lease_generation", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("worker_state", sa.String(length=32), nullable=False, server_default="STOPPED"),
        sa.Column("last_run_status", sa.String(length=32), nullable=False, server_default="NONE"),
        sa.Column("lease_acquired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_run_id", sa.String(length=64), nullable=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_completed_slot_date_ist", sa.Date(), nullable=True),
        sa.Column("last_completed_workbook_id", sa.String(length=36), nullable=True),
        sa.Column("next_scheduled_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("configured_time_ist", sa.String(length=16), nullable=False, server_default="09:00"),
        sa.Column("configured_timezone", sa.String(length=64), nullable=False, server_default="Asia/Kolkata"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(length=32), nullable=False, server_default="ACTIVE"),
        sa.Column("scheduled_deletion_status", sa.String(length=32), nullable=False, server_default="SCHEDULED"),
        sa.UniqueConstraint("lease_key", name="uq_scheduler_leases_lease_key"),
    )
    op.create_index("ix_scheduler_leases_lease_key", "scheduler_leases", ["lease_key"], unique=False)
    op.create_index("ix_scheduler_leases_created_at", "scheduler_leases", ["created_at"], unique=False)
    op.create_index("ix_scheduler_leases_expires_at", "scheduler_leases", ["expires_at"], unique=False)
    op.create_index("ix_scheduler_leases_retention_status", "scheduler_leases", ["retention_status"], unique=False)
    op.create_index("ix_scheduler_leases_expires_retention", "scheduler_leases", ["expires_at", "retention_status"], unique=False)

    with op.batch_alter_table("monitoring_logs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("run_id", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("monitoring_type", sa.String(length=32), nullable=True, server_default="SSL_INSPECTION"))
        batch_op.add_column(sa.Column("trigger_source", sa.String(length=16), nullable=True, server_default="MANUAL"))
        batch_op.add_column(sa.Column("started_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("days_remaining", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("calculated_status", sa.String(length=32), nullable=True))
        batch_op.create_index("ix_monitoring_logs_run_id", ["run_id"], unique=False)
        batch_op.create_foreign_key(
            "fk_monitoring_logs_run_id",
            "monitoring_runs",
            ["run_id"],
            ["run_id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("monitoring_logs", schema=None) as batch_op:
        batch_op.drop_constraint("fk_monitoring_logs_run_id", type_="foreignkey")
        batch_op.drop_index("ix_monitoring_logs_run_id")
        batch_op.drop_column("calculated_status")
        batch_op.drop_column("days_remaining")
        batch_op.drop_column("completed_at")
        batch_op.drop_column("started_at")
        batch_op.drop_column("trigger_source")
        batch_op.drop_column("monitoring_type")
        batch_op.drop_column("run_id")

    op.drop_index("ix_scheduler_leases_expires_retention", table_name="scheduler_leases")
    op.drop_index("ix_scheduler_leases_retention_status", table_name="scheduler_leases")
    op.drop_index("ix_scheduler_leases_expires_at", table_name="scheduler_leases")
    op.drop_index("ix_scheduler_leases_created_at", table_name="scheduler_leases")
    op.drop_index("ix_scheduler_leases_lease_key", table_name="scheduler_leases")
    op.drop_table("scheduler_leases")

    op.drop_index("ix_monitoring_runs_expires_retention", table_name="monitoring_runs")
    op.drop_index("ix_monitoring_runs_wb_started", table_name="monitoring_runs")
    op.drop_index("ix_monitoring_runs_retention_status", table_name="monitoring_runs")
    op.drop_index("ix_monitoring_runs_expires_at", table_name="monitoring_runs")
    op.drop_index("ix_monitoring_runs_created_at", table_name="monitoring_runs")
    op.drop_index("ix_monitoring_runs_triggered_by_user_id", table_name="monitoring_runs")
    op.drop_index("ix_monitoring_runs_started_at", table_name="monitoring_runs")
    op.drop_index("ix_monitoring_runs_status", table_name="monitoring_runs")
    op.drop_index("ix_monitoring_runs_scheduled_for_date_ist", table_name="monitoring_runs")
    op.drop_index("ix_monitoring_runs_workbook_id", table_name="monitoring_runs")
    op.drop_index("ix_monitoring_runs_schedule_slot_key", table_name="monitoring_runs")
    op.drop_index("ix_monitoring_runs_run_id", table_name="monitoring_runs")
    op.drop_table("monitoring_runs")
