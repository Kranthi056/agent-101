"""Initial schema for all 11 operational models, workbook history, guidance, and constraints.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    # 1. users
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("username", sa.String(100), nullable=True),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("full_name", sa.String(160), nullable=False),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("email", name="uq_users_email"),
        sa.UniqueConstraint("username", name="uq_users_username"),
    )
    op.create_index("ix_users_expires_at", "users", ["expires_at"])

    # 2. workbooks (with single-active partial unique index for SQLite)
    op.create_table(
        "workbooks",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("original_filename", sa.String(255), nullable=False),
        sa.Column("stored_filename", sa.String(255), nullable=True),
        sa.Column("storage_scope", sa.String(32), nullable=False),
        sa.Column("sha256_hash", sa.String(64), nullable=False),
        sa.Column("file_size_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("validation_status", sa.String(32), nullable=False),
        sa.Column("import_status", sa.String(32), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("source_format", sa.String(32), nullable=False, server_default="three_sheet"),
        sa.Column("sheet_names_json", sa.JSON(), nullable=False),
        sa.Column("current_row_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pending_row_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("renewal_row_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("validation_summary_json", sa.JSON(), nullable=False),
        sa.Column("parsed_payload_json", sa.JSON(), nullable=True),
        sa.Column("last_import_summary_json", sa.JSON(), nullable=False),
        sa.Column("uploaded_by", sa.String(255), nullable=False),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deletion_status", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(32), nullable=False),
        sa.Column("scheduled_deletion_status", sa.String(32), nullable=False),
    )
    op.create_index("ix_workbooks_sha256_hash", "workbooks", ["sha256_hash"])
    op.create_index("ix_workbooks_expires_retention", "workbooks", ["expires_at", "retention_status"])
    op.create_index(
        "uq_workbooks_single_active",
        "workbooks",
        ["is_active"],
        unique=True,
        sqlite_where=sa.text("is_active = 1"),
    )

    # 3. workbook_status_history & workbook_guidance
    op.create_table(
        "workbook_status_history",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workbook_id", sa.String(36), sa.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("from_state", sa.String(32), nullable=True),
        sa.Column("to_state", sa.String(32), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("actor_email", sa.String(255), nullable=False),
        sa.Column("message", sa.String(500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(32), nullable=False),
        sa.Column("scheduled_deletion_status", sa.String(32), nullable=False),
    )
    op.create_table(
        "workbook_guidance",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workbook_id", sa.String(36), sa.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_sheet", sa.String(120), nullable=False),
        sa.Column("row_number", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(32), nullable=False),
        sa.Column("scheduled_deletion_status", sa.String(32), nullable=False),
    )

    # 4. assets (Sheet 1: Current)
    op.create_table(
        "assets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("asset_id", sa.String(100), nullable=False),
        sa.Column("workbook_id", sa.String(36), sa.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("serial_number", sa.String(50), nullable=True),
        sa.Column("organisation", sa.String(255), nullable=True),
        sa.Column("domain_or_subdomain", sa.String(255), nullable=False),
        sa.Column("asset_type", sa.String(100), nullable=True),
        sa.Column("parent_domain_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="SET NULL"), nullable=True),
        sa.Column("domain_registrar", sa.String(200), nullable=True),
        sa.Column("domain_purchase_date", sa.Date(), nullable=True),
        sa.Column("domain_purchase_cost", sa.Numeric(12, 2), nullable=True),
        sa.Column("domain_renewal_cost", sa.Numeric(12, 2), nullable=True),
        sa.Column("original_domain_purchase_date", sa.Date(), nullable=True),
        sa.Column("latest_domain_renewal_start_date", sa.Date(), nullable=True),
        sa.Column("domain_expiry_date", sa.Date(), nullable=True),
        sa.Column("domain_auto_renew", sa.String(32), nullable=True),
        sa.Column("domain_renewal_status", sa.String(32), nullable=True),
        sa.Column("domain_expiry_notification", sa.String(100), nullable=True),
        sa.Column("domain_currency", sa.String(10), nullable=True),
        sa.Column("dns_provider", sa.String(200), nullable=True),
        sa.Column("domain_renewal_in_progress", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("ssl_provider", sa.String(200), nullable=True),
        sa.Column("ssl_issue_date", sa.Date(), nullable=True),
        sa.Column("ssl_cost", sa.Numeric(12, 2), nullable=True),
        sa.Column("ssl_expiry_date", sa.Date(), nullable=True),
        sa.Column("ssl_renewal_status", sa.String(32), nullable=True),
        sa.Column("ssl_issuer", sa.String(255), nullable=True),
        sa.Column("ssl_subject", sa.String(255), nullable=True),
        sa.Column("ssl_serial_number", sa.String(200), nullable=True),
        sa.Column("ssl_fingerprint", sa.String(255), nullable=True),
        sa.Column("ssl_san_names", sa.Text(), nullable=True),
        sa.Column("ssl_hostname", sa.String(255), nullable=True),
        sa.Column("ssl_type", sa.String(100), nullable=True),
        sa.Column("ssl_currency", sa.String(10), nullable=True),
        sa.Column("ssl_auto_renew", sa.String(32), nullable=True),
        sa.Column("ssl_renewal_in_progress", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("website_system", sa.String(255), nullable=True),
        sa.Column("website_url", sa.String(500), nullable=True),
        sa.Column("environment", sa.String(64), nullable=True),
        sa.Column("hosting_provider", sa.String(200), nullable=True),
        sa.Column("server_ip", sa.String(64), nullable=True),
        sa.Column("website_status", sa.String(64), nullable=True),
        sa.Column("primary_contact_email", sa.String(255), nullable=True),
        sa.Column("secondary_contact_email", sa.String(255), nullable=True),
        sa.Column("contact_phone", sa.String(64), nullable=True),
        sa.Column("domain_verification_status", sa.String(64), nullable=True),
        sa.Column("ssl_verification_status", sa.String(64), nullable=True),
        sa.Column("last_ssl_check", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ssl_check_status", sa.String(64), nullable=True),
        sa.Column("monitoring_enabled", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("missing_fields", sa.Text(), nullable=True),
        sa.Column("remarks", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("extra_fields_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(32), nullable=False),
        sa.Column("scheduled_deletion_status", sa.String(32), nullable=False),
        sa.UniqueConstraint("workbook_id", "asset_id", name="uq_asset_workbook_asset_id"),
    )
    op.create_index("ix_assets_domain_expiry", "assets", ["domain_expiry_date"])
    op.create_index("ix_assets_ssl_expiry", "assets", ["ssl_expiry_date"])
    op.create_index("ix_assets_expires_retention", "assets", ["expires_at", "retention_status"])
    op.create_index("ix_assets_parent_domain_id", "assets", ["parent_domain_id"])

    # 5. pending_updates (Sheet 2)
    op.create_table(
        "pending_updates",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("update_id", sa.String(100), nullable=False),
        sa.Column("workbook_id", sa.String(36), sa.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=True),
        sa.Column("target_asset_code", sa.String(100), nullable=False),
        sa.Column("organisation", sa.String(255), nullable=True),
        sa.Column("hostname_or_domain", sa.String(255), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_channel", sa.String(64), nullable=False),
        sa.Column("sender_identity", sa.String(255), nullable=True),
        sa.Column("update_type", sa.String(64), nullable=False),
        sa.Column("asset_type", sa.String(100), nullable=True),
        sa.Column("field_name", sa.String(120), nullable=True),
        sa.Column("previous_value", sa.Text(), nullable=True),
        sa.Column("proposed_value", sa.Text(), nullable=True),
        sa.Column("parsed_renewal_start_date", sa.Date(), nullable=True),
        sa.Column("parsed_expiry_date", sa.Date(), nullable=True),
        sa.Column("evidence_reference", sa.String(500), nullable=True),
        sa.Column("processing_status", sa.String(32), nullable=False),
        sa.Column("reviewer_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("confirmation_timestamp", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("extra_fields_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(32), nullable=False),
        sa.Column("scheduled_deletion_status", sa.String(32), nullable=False),
        sa.UniqueConstraint("workbook_id", "update_id", name="uq_pending_workbook_update_id"),
    )
    op.create_index("ix_pending_status", "pending_updates", ["processing_status"])
    op.create_index("ix_pending_expires_retention", "pending_updates", ["expires_at", "retention_status"])

    # 6. renewal_events (Sheet 3)
    op.create_table(
        "renewal_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_id", sa.String(100), nullable=False),
        sa.Column("workbook_id", sa.String(36), sa.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=True),
        sa.Column("asset_code", sa.String(100), nullable=False),
        sa.Column("organisation", sa.String(255), nullable=True),
        sa.Column("hostname_or_root_domain", sa.String(255), nullable=True),
        sa.Column("asset_type", sa.String(100), nullable=True),
        sa.Column("renewal_type", sa.String(32), nullable=False),
        sa.Column("previous_issue_or_start_date", sa.Date(), nullable=True),
        sa.Column("previous_expiry_date", sa.Date(), nullable=True),
        sa.Column("new_issue_or_start_date", sa.Date(), nullable=True),
        sa.Column("new_expiry_date", sa.Date(), nullable=True),
        sa.Column("effective_renewal_date", sa.Date(), nullable=False),
        sa.Column("source_channel", sa.String(64), nullable=True),
        sa.Column("authorised_sender", sa.String(255), nullable=True),
        sa.Column("verification_method", sa.String(100), nullable=True),
        sa.Column("confirmation_status", sa.String(32), nullable=False),
        sa.Column("provider", sa.String(200), nullable=True),
        sa.Column("renewal_cost", sa.Numeric(12, 2), nullable=True),
        sa.Column("currency", sa.String(10), nullable=True),
        sa.Column("invoice_reference", sa.String(120), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("extra_fields_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(32), nullable=False),
        sa.Column("scheduled_deletion_status", sa.String(32), nullable=False),
        sa.UniqueConstraint("workbook_id", "event_id", name="uq_renewal_workbook_event_id"),
        sa.UniqueConstraint(
            "workbook_id",
            "asset_code",
            "renewal_type",
            "effective_renewal_date",
            "new_expiry_date",
            name="uq_renewal_no_duplicate_event",
        ),
    )
    op.create_index("ix_renewals_chronological", "renewal_events", ["effective_renewal_date", "created_at"])
    op.create_index("ix_renewals_expires_retention", "renewal_events", ["expires_at", "retention_status"])

    # 7. authorised_contacts
    op.create_table(
        "authorised_contacts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("contact_name", sa.String(200), nullable=False),
        sa.Column("email_address", sa.String(255), nullable=True),
        sa.Column("phone_number", sa.String(32), nullable=True),
        sa.Column("email_verified", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("phone_verified", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("role", sa.String(64), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(32), nullable=False),
        sa.Column("scheduled_deletion_status", sa.String(32), nullable=False),
        sa.UniqueConstraint("email_address", name="uq_contacts_email"),
        sa.UniqueConstraint("phone_number", name="uq_contacts_phone"),
    )
    op.create_index("ix_contacts_expires_retention", "authorised_contacts", ["expires_at", "retention_status"])

    # 8. notification_logs
    op.create_table(
        "notification_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("notification_type", sa.String(64), nullable=False),
        sa.Column("expiry_cycle", sa.String(64), nullable=False),
        sa.Column("notification_stage", sa.String(64), nullable=False),
        sa.Column("recipient", sa.String(255), nullable=False),
        sa.Column("channel", sa.String(32), nullable=False),
        sa.Column("delivery_status", sa.String(32), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(32), nullable=False),
        sa.Column("scheduled_deletion_status", sa.String(32), nullable=False),
        sa.UniqueConstraint(
            "asset_id",
            "expiry_cycle",
            "notification_stage",
            "channel",
            "recipient",
            name="uq_notification_no_duplicate",
        ),
    )
    op.create_index("ix_notifications_expires_retention", "notification_logs", ["expires_at", "retention_status"])

    # 9. monitoring_logs
    op.create_table(
        "monitoring_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("hostname", sa.String(255), nullable=False),
        sa.Column("check_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("check_status", sa.String(32), nullable=False),
        sa.Column("certificate_fingerprint", sa.String(255), nullable=True),
        sa.Column("certificate_issue_date", sa.Date(), nullable=True),
        sa.Column("certificate_expiry_date", sa.Date(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(32), nullable=False),
        sa.Column("scheduled_deletion_status", sa.String(32), nullable=False),
    )
    op.create_index("ix_monitoring_expires_retention", "monitoring_logs", ["expires_at", "retention_status"])

    # 10. conversation_logs
    op.create_table(
        "conversation_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("contact_id", sa.Integer(), sa.ForeignKey("authorised_contacts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("message_direction", sa.String(16), nullable=False),
        sa.Column("message_content", sa.Text(), nullable=False),
        sa.Column("message_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processing_status", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(32), nullable=False),
        sa.Column("scheduled_deletion_status", sa.String(32), nullable=False),
    )
    op.create_index("ix_conversations_expires_retention", "conversation_logs", ["expires_at", "retention_status"])

    # 11. audit_logs
    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("actor_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("actor_identity", sa.String(255), nullable=False),
        sa.Column("action", sa.String(100), nullable=False),
        sa.Column("target_type", sa.String(64), nullable=False),
        sa.Column("target_id", sa.String(100), nullable=True),
        sa.Column("action_summary", sa.String(500), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(32), nullable=False),
        sa.Column("scheduled_deletion_status", sa.String(32), nullable=False),
    )
    op.create_index("ix_audit_expires_retention", "audit_logs", ["expires_at", "retention_status"])

    # 12. system_settings
    op.create_table(
        "system_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("setting_key", sa.String(120), nullable=False),
        sa.Column("setting_value", sa.Text(), nullable=False),
        sa.Column("is_protected", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("setting_key", name="uq_system_settings_key"),
    )


def downgrade():
    op.drop_table("system_settings")
    op.drop_table("audit_logs")
    op.drop_table("conversation_logs")
    op.drop_table("monitoring_logs")
    op.drop_table("notification_logs")
    op.drop_table("authorised_contacts")
    op.drop_table("renewal_events")
    op.drop_table("pending_updates")
    op.drop_table("assets")
    op.drop_table("workbook_guidance")
    op.drop_table("workbook_status_history")
    op.drop_table("workbooks")
    op.drop_table("users")
