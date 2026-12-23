"""Add Gmail OAuth integration, OAuth state, email deliveries, and contact email opt-in.

Revision ID: 0009_gmail_oauth_email_notifications
Revises: 0008_daily_scheduler_monitoring
Create Date: 2026-12-21
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0009_gmail_oauth_email_notifications"
down_revision = "0008_daily_scheduler_monitoring"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("authorised_contacts", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "email_notifications_enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )

    op.create_table(
        "gmail_integrations",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("connection_key", sa.String(length=64), nullable=False, server_default="primary_gmail"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="NOT_CONFIGURED"),
        sa.Column("connected_email", sa.String(length=255), nullable=True),
        sa.Column("encrypted_credentials", sa.Text(), nullable=True),
        sa.Column("granted_scopes", sa.Text(), nullable=True),
        sa.Column("email_delivery_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("connected_by_user_id", sa.Integer(), nullable=True),
        sa.Column("connected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("last_error_summary", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(length=32), nullable=False, server_default="ACTIVE"),
        sa.Column("scheduled_deletion_status", sa.String(length=32), nullable=False, server_default="SCHEDULED"),
        sa.ForeignKeyConstraint(
            ["connected_by_user_id"],
            ["users.id"],
            name="fk_gmail_integrations_user_id",
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint("connection_key", name="uq_gmail_integrations_connection_key"),
    )
    op.create_index("ix_gmail_integrations_connection_key", "gmail_integrations", ["connection_key"], unique=False)
    op.create_index("ix_gmail_integrations_status", "gmail_integrations", ["status"], unique=False)
    op.create_index("ix_gmail_integrations_connected_by_user_id", "gmail_integrations", ["connected_by_user_id"], unique=False)
    op.create_index("ix_gmail_integrations_created_at", "gmail_integrations", ["created_at"], unique=False)
    op.create_index("ix_gmail_integrations_expires_at", "gmail_integrations", ["expires_at"], unique=False)
    op.create_index("ix_gmail_integrations_retention_status", "gmail_integrations", ["retention_status"], unique=False)
    op.create_index("ix_gmail_integrations_expires_retention", "gmail_integrations", ["expires_at", "retention_status"], unique=False)

    op.create_table(
        "gmail_oauth_states",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("state_hash", sa.String(length=64), nullable=False),
        sa.Column("initiated_by_user_id", sa.Integer(), nullable=False),
        sa.Column("redirect_uri", sa.String(length=500), nullable=False),
        sa.Column("state_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(length=32), nullable=False, server_default="ACTIVE"),
        sa.Column("scheduled_deletion_status", sa.String(length=32), nullable=False, server_default="SCHEDULED"),
        sa.ForeignKeyConstraint(
            ["initiated_by_user_id"],
            ["users.id"],
            name="fk_gmail_oauth_states_user_id",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("state_hash", name="uq_gmail_oauth_states_state_hash"),
    )
    op.create_index("ix_gmail_oauth_states_state_hash", "gmail_oauth_states", ["state_hash"], unique=False)
    op.create_index("ix_gmail_oauth_states_initiated_by_user_id", "gmail_oauth_states", ["initiated_by_user_id"], unique=False)
    op.create_index("ix_gmail_oauth_states_state_expires_at", "gmail_oauth_states", ["state_expires_at"], unique=False)
    op.create_index("ix_gmail_oauth_states_created_at", "gmail_oauth_states", ["created_at"], unique=False)
    op.create_index("ix_gmail_oauth_states_expires_at", "gmail_oauth_states", ["expires_at"], unique=False)
    op.create_index("ix_gmail_oauth_states_retention_status", "gmail_oauth_states", ["retention_status"], unique=False)
    op.create_index("ix_gmail_oauth_states_expires_retention", "gmail_oauth_states", ["expires_at", "retention_status"], unique=False)

    op.create_table(
        "email_delivery_records",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("source_notification_id", sa.Integer(), nullable=False),
        sa.Column("workbook_id", sa.String(length=36), nullable=False),
        sa.Column("asset_id", sa.Integer(), nullable=False),
        sa.Column("contact_id", sa.Integer(), nullable=False),
        sa.Column("recipient_email", sa.String(length=255), nullable=False),
        sa.Column("notification_type", sa.String(length=64), nullable=False),
        sa.Column("expiry_cycle", sa.String(length=64), nullable=False),
        sa.Column("notification_stage", sa.String(length=64), nullable=False),
        sa.Column("delivery_status", sa.String(length=32), nullable=False, server_default="PENDING"),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="4"),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("worker_id", sa.String(length=120), nullable=True),
        sa.Column("claim_token", sa.String(length=64), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_message_id", sa.String(length=128), nullable=True),
        sa.Column("uncertain_outcome", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_summary", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(length=32), nullable=False, server_default="ACTIVE"),
        sa.Column("scheduled_deletion_status", sa.String(length=32), nullable=False, server_default="SCHEDULED"),
        sa.ForeignKeyConstraint(
            ["source_notification_id"],
            ["notification_logs.id"],
            name="fk_email_delivery_source_notification_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workbook_id"],
            ["workbooks.id"],
            name="fk_email_delivery_workbook_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["asset_id"],
            ["assets.id"],
            name="fk_email_delivery_asset_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["contact_id"],
            ["authorised_contacts.id"],
            name="fk_email_delivery_contact_id",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "source_notification_id",
            "contact_id",
            "expiry_cycle",
            "notification_stage",
            name="uq_email_delivery_no_duplicate",
        ),
        sa.UniqueConstraint(
            "asset_id",
            "recipient_email",
            "expiry_cycle",
            "notification_stage",
            name="uq_email_delivery_asset_recipient",
        ),
    )
    op.create_index("ix_email_delivery_records_source_notification_id", "email_delivery_records", ["source_notification_id"], unique=False)
    op.create_index("ix_email_delivery_records_workbook_id", "email_delivery_records", ["workbook_id"], unique=False)
    op.create_index("ix_email_delivery_records_asset_id", "email_delivery_records", ["asset_id"], unique=False)
    op.create_index("ix_email_delivery_records_contact_id", "email_delivery_records", ["contact_id"], unique=False)
    op.create_index("ix_email_delivery_records_recipient_email", "email_delivery_records", ["recipient_email"], unique=False)
    op.create_index("ix_email_delivery_records_delivery_status", "email_delivery_records", ["delivery_status"], unique=False)
    op.create_index("ix_email_delivery_records_next_retry_at", "email_delivery_records", ["next_retry_at"], unique=False)
    op.create_index("ix_email_delivery_records_created_at", "email_delivery_records", ["created_at"], unique=False)
    op.create_index("ix_email_delivery_records_expires_at", "email_delivery_records", ["expires_at"], unique=False)
    op.create_index("ix_email_delivery_records_retention_status", "email_delivery_records", ["retention_status"], unique=False)
    op.create_index("ix_email_delivery_status_retry", "email_delivery_records", ["delivery_status", "next_retry_at"], unique=False)
    op.create_index("ix_email_delivery_expires_retention", "email_delivery_records", ["expires_at", "retention_status"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_email_delivery_expires_retention", table_name="email_delivery_records")
    op.drop_index("ix_email_delivery_status_retry", table_name="email_delivery_records")
    op.drop_index("ix_email_delivery_records_retention_status", table_name="email_delivery_records")
    op.drop_index("ix_email_delivery_records_expires_at", table_name="email_delivery_records")
    op.drop_index("ix_email_delivery_records_created_at", table_name="email_delivery_records")
    op.drop_index("ix_email_delivery_records_next_retry_at", table_name="email_delivery_records")
    op.drop_index("ix_email_delivery_records_delivery_status", table_name="email_delivery_records")
    op.drop_index("ix_email_delivery_records_recipient_email", table_name="email_delivery_records")
    op.drop_index("ix_email_delivery_records_contact_id", table_name="email_delivery_records")
    op.drop_index("ix_email_delivery_records_asset_id", table_name="email_delivery_records")
    op.drop_index("ix_email_delivery_records_workbook_id", table_name="email_delivery_records")
    op.drop_index("ix_email_delivery_records_source_notification_id", table_name="email_delivery_records")
    op.drop_table("email_delivery_records")

    op.drop_index("ix_gmail_oauth_states_expires_retention", table_name="gmail_oauth_states")
    op.drop_index("ix_gmail_oauth_states_retention_status", table_name="gmail_oauth_states")
    op.drop_index("ix_gmail_oauth_states_expires_at", table_name="gmail_oauth_states")
    op.drop_index("ix_gmail_oauth_states_created_at", table_name="gmail_oauth_states")
    op.drop_index("ix_gmail_oauth_states_state_expires_at", table_name="gmail_oauth_states")
    op.drop_index("ix_gmail_oauth_states_initiated_by_user_id", table_name="gmail_oauth_states")
    op.drop_index("ix_gmail_oauth_states_state_hash", table_name="gmail_oauth_states")
    op.drop_table("gmail_oauth_states")

    op.drop_index("ix_gmail_integrations_expires_retention", table_name="gmail_integrations")
    op.drop_index("ix_gmail_integrations_retention_status", table_name="gmail_integrations")
    op.drop_index("ix_gmail_integrations_expires_at", table_name="gmail_integrations")
    op.drop_index("ix_gmail_integrations_created_at", table_name="gmail_integrations")
    op.drop_index("ix_gmail_integrations_connected_by_user_id", table_name="gmail_integrations")
    op.drop_index("ix_gmail_integrations_status", table_name="gmail_integrations")
    op.drop_index("ix_gmail_integrations_connection_key", table_name="gmail_integrations")
    op.drop_table("gmail_integrations")

    with op.batch_alter_table("authorised_contacts", schema=None) as batch_op:
        batch_op.drop_column("email_notifications_enabled")
