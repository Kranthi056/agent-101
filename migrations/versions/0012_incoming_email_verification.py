"""Add incoming Gmail reply tracking, renewal verification cases, and confirmation deliveries (Prompt 12.3).

Revision ID: 0012_incoming_email_verification
Revises: 0011_web_push_xor_constraints
Create Date: 2026-12-22 02:00:00

Extends ``gmail_integrations`` with opt-in incoming read-only polling metadata,
adds ``requested_scopes`` to ``gmail_oauth_states``, and creates:
- ``incoming_renewal_messages`` (unique per ``(connection_key, gmail_message_id)``)
- ``renewal_verification_cases`` (pending verification before any Current update)
- ``renewal_confirmation_deliveries`` (post-commit confirmation emails, separate
  from reminder ``email_delivery_records``)

All tables carry strict 10-day Option B retention columns and indexes.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0012_incoming_email_verification"
down_revision = "0011_web_push_xor_constraints"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Extend gmail_integrations with incoming read-only polling columns
    with op.batch_alter_table("gmail_integrations", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("incoming_reply_enabled", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch_op.add_column(
            sa.Column("incoming_read_scope_granted", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch_op.add_column(
            sa.Column("last_incoming_poll_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column("incoming_history_cursor", sa.String(length=128), nullable=True)
        )
        batch_op.add_column(
            sa.Column("last_incoming_error_code", sa.String(length=64), nullable=True)
        )
        batch_op.add_column(
            sa.Column("last_incoming_error_summary", sa.String(length=500), nullable=True)
        )

    # 2. Track explicitly requested OAuth scopes per state handshake
    with op.batch_alter_table("gmail_oauth_states", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("requested_scopes", sa.String(length=500), nullable=True)
        )

    # 3. Incoming renewal messages
    op.create_table(
        "incoming_renewal_messages",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("connection_key", sa.String(length=64), nullable=False, server_default="primary_gmail"),
        sa.Column("source_channel", sa.String(length=32), nullable=False, server_default="GMAIL_REPLY"),
        sa.Column("gmail_message_id", sa.String(length=128), nullable=False),
        sa.Column("gmail_thread_id", sa.String(length=128), nullable=True),
        sa.Column("in_reply_to", sa.String(length=255), nullable=True),
        sa.Column("sender_email", sa.String(length=255), nullable=True),
        sa.Column("sender_auth_header_status", sa.String(length=32), nullable=False, server_default="UNKNOWN"),
        sa.Column("contact_id", sa.Integer(), nullable=True),
        sa.Column("auth_result", sa.String(length=64), nullable=False, server_default="UNAUTHORISED_SENDER"),
        sa.Column("rejection_reason", sa.String(length=500), nullable=True),
        sa.Column("raw_subject", sa.String(length=255), nullable=True),
        sa.Column("sanitized_body_preview", sa.Text(), nullable=True),
        sa.Column("extracted_payload_json", sa.JSON(), nullable=False),
        sa.Column("response_category", sa.String(length=64), nullable=False, server_default="AMBIGUOUS"),
        sa.Column("injection_flags_json", sa.JSON(), nullable=False),
        sa.Column("matched_workbook_id", sa.String(length=36), nullable=True),
        sa.Column("matched_asset_id", sa.Integer(), nullable=True),
        sa.Column("matched_pending_update_id", sa.Integer(), nullable=True),
        sa.Column("renewal_type", sa.String(length=16), nullable=True),
        sa.Column("expiry_cycle", sa.String(length=64), nullable=True),
        sa.Column("processing_status", sa.String(length=32), nullable=False, server_default="PROCESSED"),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(length=32), nullable=False, server_default="ACTIVE"),
        sa.Column("scheduled_deletion_status", sa.String(length=32), nullable=False, server_default="SCHEDULED"),
        sa.ForeignKeyConstraint(["contact_id"], ["authorised_contacts.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["matched_workbook_id"], ["workbooks.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["matched_asset_id"], ["assets.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["matched_pending_update_id"], ["pending_updates.id"], ondelete="SET NULL"),
        sa.UniqueConstraint("connection_key", "gmail_message_id", name="uq_incoming_renewal_msg_gmail_id"),
    )
    op.create_index("ix_incoming_renewal_messages_connection_key", "incoming_renewal_messages", ["connection_key"])
    op.create_index("ix_incoming_renewal_messages_gmail_message_id", "incoming_renewal_messages", ["gmail_message_id"])
    op.create_index("ix_incoming_renewal_messages_gmail_thread_id", "incoming_renewal_messages", ["gmail_thread_id"])
    op.create_index("ix_incoming_renewal_messages_sender_email", "incoming_renewal_messages", ["sender_email"])
    op.create_index("ix_incoming_renewal_messages_auth_result", "incoming_renewal_messages", ["auth_result"])
    op.create_index("ix_incoming_renewal_messages_response_category", "incoming_renewal_messages", ["response_category"])
    op.create_index("ix_incoming_renewal_msg_thread", "incoming_renewal_messages", ["gmail_thread_id", "received_at"])
    op.create_index("ix_incoming_renewal_msg_expires", "incoming_renewal_messages", ["expires_at", "retention_status"])

    # 4. Pending verification cases
    op.create_table(
        "renewal_verification_cases",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("case_code", sa.String(length=64), nullable=False),
        sa.Column("workbook_id", sa.String(length=36), nullable=False),
        sa.Column("asset_id", sa.Integer(), nullable=False),
        sa.Column("pending_update_id", sa.Integer(), nullable=True),
        sa.Column("latest_message_id", sa.Integer(), nullable=True),
        sa.Column("contact_id", sa.Integer(), nullable=True),
        sa.Column("renewal_event_id", sa.Integer(), nullable=True),
        sa.Column("renewal_type", sa.String(length=16), nullable=False),
        sa.Column("original_expiry_date", sa.Date(), nullable=True),
        sa.Column("claimed_renewal_date", sa.Date(), nullable=True),
        sa.Column("claimed_new_expiry_date", sa.Date(), nullable=True),
        sa.Column("expected_completion_date", sa.Date(), nullable=True),
        sa.Column("extracted_status", sa.String(length=64), nullable=True),
        sa.Column("explanation", sa.Text(), nullable=True),
        sa.Column("evidence_references_json", sa.JSON(), nullable=False),
        sa.Column("verification_status", sa.String(length=64), nullable=False, server_default="AWAITING_VERIFICATION"),
        sa.Column("outcome_code", sa.String(length=64), nullable=True),
        sa.Column("outcome_reason", sa.String(length=500), nullable=True),
        sa.Column("verification_source", sa.String(length=120), nullable=True),
        sa.Column("observed_expiry_date", sa.Date(), nullable=True),
        sa.Column("observed_evidence_json", sa.JSON(), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("next_verification_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("auto_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmation_status", sa.String(length=32), nullable=False, server_default="NOT_QUEUED"),
        sa.Column("worker_id", sa.String(length=120), nullable=True),
        sa.Column("claim_token", sa.String(length=64), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(length=32), nullable=False, server_default="ACTIVE"),
        sa.Column("scheduled_deletion_status", sa.String(length=32), nullable=False, server_default="SCHEDULED"),
        sa.CheckConstraint("renewal_type IN ('DOMAIN', 'SSL')", name="ck_renewal_ver_case_type"),
        sa.ForeignKeyConstraint(["workbook_id"], ["workbooks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["asset_id"], ["assets.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["pending_update_id"], ["pending_updates.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["latest_message_id"], ["incoming_renewal_messages.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["contact_id"], ["authorised_contacts.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["renewal_event_id"], ["renewal_events.id"], ondelete="SET NULL"),
        sa.UniqueConstraint("case_code", name="uq_renewal_ver_case_code"),
    )
    op.create_index("ix_renewal_verification_cases_workbook_id", "renewal_verification_cases", ["workbook_id"])
    op.create_index("ix_renewal_verification_cases_verification_status", "renewal_verification_cases", ["verification_status"])
    op.create_index("ix_renewal_ver_case_status_next", "renewal_verification_cases", ["verification_status", "next_verification_at"])
    op.create_index("ix_renewal_ver_case_asset_type", "renewal_verification_cases", ["asset_id", "renewal_type"])
    op.create_index("ix_renewal_ver_case_expires", "renewal_verification_cases", ["expires_at", "retention_status"])

    # 5. Post-commit confirmation email deliveries
    op.create_table(
        "renewal_confirmation_deliveries",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("case_id", sa.Integer(), nullable=False),
        sa.Column("workbook_id", sa.String(length=36), nullable=False),
        sa.Column("asset_id", sa.Integer(), nullable=False),
        sa.Column("contact_id", sa.Integer(), nullable=False),
        sa.Column("recipient_email", sa.String(length=255), nullable=False),
        sa.Column("notification_kind", sa.String(length=48), nullable=False),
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
        sa.ForeignKeyConstraint(["case_id"], ["renewal_verification_cases.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["workbook_id"], ["workbooks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["asset_id"], ["assets.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["contact_id"], ["authorised_contacts.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("case_id", "contact_id", "notification_kind", name="uq_renewal_confirm_delivery_dedup"),
    )
    op.create_index("ix_renewal_confirmation_deliveries_case_id", "renewal_confirmation_deliveries", ["case_id"])
    op.create_index("ix_renewal_confirmation_deliveries_delivery_status", "renewal_confirmation_deliveries", ["delivery_status"])
    op.create_index("ix_renewal_confirm_status_retry", "renewal_confirmation_deliveries", ["delivery_status", "next_retry_at"])
    op.create_index("ix_renewal_confirm_expires", "renewal_confirmation_deliveries", ["expires_at", "retention_status"])


def downgrade() -> None:
    op.drop_index("ix_renewal_confirm_expires", table_name="renewal_confirmation_deliveries")
    op.drop_index("ix_renewal_confirm_status_retry", table_name="renewal_confirmation_deliveries")
    op.drop_index("ix_renewal_confirmation_deliveries_delivery_status", table_name="renewal_confirmation_deliveries")
    op.drop_index("ix_renewal_confirmation_deliveries_case_id", table_name="renewal_confirmation_deliveries")
    op.drop_table("renewal_confirmation_deliveries")

    op.drop_index("ix_renewal_ver_case_expires", table_name="renewal_verification_cases")
    op.drop_index("ix_renewal_ver_case_asset_type", table_name="renewal_verification_cases")
    op.drop_index("ix_renewal_ver_case_status_next", table_name="renewal_verification_cases")
    op.drop_index("ix_renewal_verification_cases_verification_status", table_name="renewal_verification_cases")
    op.drop_index("ix_renewal_verification_cases_workbook_id", table_name="renewal_verification_cases")
    op.drop_table("renewal_verification_cases")

    op.drop_index("ix_incoming_renewal_msg_expires", table_name="incoming_renewal_messages")
    op.drop_index("ix_incoming_renewal_msg_thread", table_name="incoming_renewal_messages")
    op.drop_index("ix_incoming_renewal_messages_response_category", table_name="incoming_renewal_messages")
    op.drop_index("ix_incoming_renewal_messages_auth_result", table_name="incoming_renewal_messages")
    op.drop_index("ix_incoming_renewal_messages_sender_email", table_name="incoming_renewal_messages")
    op.drop_index("ix_incoming_renewal_messages_gmail_thread_id", table_name="incoming_renewal_messages")
    op.drop_index("ix_incoming_renewal_messages_gmail_message_id", table_name="incoming_renewal_messages")
    op.drop_index("ix_incoming_renewal_messages_connection_key", table_name="incoming_renewal_messages")
    op.drop_table("incoming_renewal_messages")

    with op.batch_alter_table("gmail_oauth_states", schema=None) as batch_op:
        batch_op.drop_column("requested_scopes")

    with op.batch_alter_table("gmail_integrations", schema=None) as batch_op:
        batch_op.drop_column("last_incoming_error_summary")
        batch_op.drop_column("last_incoming_error_code")
        batch_op.drop_column("incoming_history_cursor")
        batch_op.drop_column("last_incoming_poll_at")
        batch_op.drop_column("incoming_read_scope_granted")
        batch_op.drop_column("incoming_reply_enabled")
