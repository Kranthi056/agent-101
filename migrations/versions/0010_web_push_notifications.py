"""Add Web Push subscriptions and push delivery records (Prompt 12).

Revision ID: 0010_web_push_notifications
Revises: 0009_gmail_oauth_email_notifications
Create Date: 2026-12-22 01:10:00
"""

from alembic import op
import sqlalchemy as sa

revision = "0010_web_push_notifications"
down_revision = "0009_gmail_oauth_email_notifications"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "push_subscriptions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column(
            "contact_id",
            sa.Integer(),
            sa.ForeignKey("authorised_contacts.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("endpoint_hash", sa.String(length=64), nullable=False),
        sa.Column("encrypted_endpoint", sa.Text(), nullable=False),
        sa.Column("encrypted_subscription_keys", sa.Text(), nullable=False),
        sa.Column("device_label", sa.String(length=120), nullable=False, server_default="Browser Device"),
        sa.Column("browser_name", sa.String(length=64), nullable=False, server_default="Unknown Browser"),
        sa.Column("platform_label", sa.String(length=64), nullable=False, server_default="Unknown Platform"),
        sa.Column("user_agent_summary", sa.String(length=255), nullable=True),
        sa.Column("permission_state", sa.String(length=24), nullable=False, server_default="GRANTED"),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="ACTIVE"),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("subscription_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("last_error_summary", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(length=24), nullable=False, server_default="ACTIVE"),
        sa.Column("scheduled_deletion_status", sa.String(length=24), nullable=False, server_default="SCHEDULED"),
        sa.UniqueConstraint("endpoint_hash", name="uq_push_sub_endpoint_hash"),
        sa.CheckConstraint(
            "(user_id IS NOT NULL OR contact_id IS NOT NULL)",
            name="ck_push_sub_owner_required",
        ),
    )
    op.create_index("ix_push_subscriptions_user_id", "push_subscriptions", ["user_id"])
    op.create_index("ix_push_subscriptions_contact_id", "push_subscriptions", ["contact_id"])
    op.create_index("ix_push_subscriptions_status", "push_subscriptions", ["status"])
    op.create_index("ix_push_subscriptions_retention_status", "push_subscriptions", ["retention_status"])
    op.create_index("ix_push_sub_user_status", "push_subscriptions", ["user_id", "status"])
    op.create_index("ix_push_sub_contact_status", "push_subscriptions", ["contact_id", "status"])
    op.create_index("ix_push_sub_expires_at", "push_subscriptions", ["expires_at"])

    op.create_table(
        "push_delivery_records",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "source_notification_id",
            sa.Integer(),
            sa.ForeignKey("notification_logs.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("event_key", sa.String(length=160), nullable=True),
        sa.Column(
            "workbook_id",
            sa.String(length=36),
            sa.ForeignKey("workbooks.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=True),
        sa.Column(
            "subscription_id",
            sa.Integer(),
            sa.ForeignKey("push_subscriptions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "contact_id",
            sa.Integer(),
            sa.ForeignKey("authorised_contacts.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("notification_type", sa.String(length=64), nullable=False),
        sa.Column("expiry_cycle", sa.String(length=64), nullable=False, server_default="SYSTEM"),
        sa.Column("notification_stage", sa.String(length=64), nullable=False, server_default="EVENT"),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("body_preview", sa.String(length=300), nullable=False),
        sa.Column("target_url", sa.String(length=255), nullable=False, server_default="/notifications"),
        sa.Column("delivery_status", sa.String(length=24), nullable=False, server_default="PENDING"),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="4"),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("worker_id", sa.String(length=120), nullable=True),
        sa.Column("claim_token", sa.String(length=64), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_status_code", sa.Integer(), nullable=True),
        sa.Column("uncertain_outcome", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_summary", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(length=24), nullable=False, server_default="ACTIVE"),
        sa.Column("scheduled_deletion_status", sa.String(length=24), nullable=False, server_default="SCHEDULED"),
        sa.UniqueConstraint(
            "source_notification_id",
            "subscription_id",
            "expiry_cycle",
            "notification_stage",
            name="uq_push_delivery_reminder_dedup",
        ),
        sa.UniqueConstraint(
            "event_key",
            "subscription_id",
            name="uq_push_delivery_event_dedup",
        ),
    )
    op.create_index("ix_push_delivery_records_source_notification_id", "push_delivery_records", ["source_notification_id"])
    op.create_index("ix_push_delivery_records_workbook_id", "push_delivery_records", ["workbook_id"])
    op.create_index("ix_push_delivery_records_asset_id", "push_delivery_records", ["asset_id"])
    op.create_index("ix_push_delivery_records_subscription_id", "push_delivery_records", ["subscription_id"])
    op.create_index("ix_push_delivery_records_user_id", "push_delivery_records", ["user_id"])
    op.create_index("ix_push_delivery_records_contact_id", "push_delivery_records", ["contact_id"])
    op.create_index("ix_push_delivery_records_delivery_status", "push_delivery_records", ["delivery_status"])
    op.create_index("ix_push_delivery_records_retention_status", "push_delivery_records", ["retention_status"])
    op.create_index("ix_push_deliv_status_next_retry", "push_delivery_records", ["delivery_status", "next_retry_at"])
    op.create_index(
        "ix_push_deliv_asset_type_status",
        "push_delivery_records",
        ["asset_id", "notification_type", "delivery_status"],
    )
    op.create_index("ix_push_deliv_expires_at", "push_delivery_records", ["expires_at"])


def downgrade():
    op.drop_table("push_delivery_records")
    op.drop_table("push_subscriptions")
