"""Prompt 12.4: Workbook metadata columns, dynamic custom fields, and durable AI chat jobs.

Revision ID: 0013_workbook_custom_fields_and_ai_chat
Revises: 0012_incoming_email_verification
Create Date: 2026-12-22 10:00:00.000000

SQLite-safe additive migration preserving all existing Prompt 1-12.3 tables,
constraints, foreign keys, and records.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013_workbook_custom_fields_and_ai_chat"
down_revision = "0012_incoming_email_verification"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Extend assets table with Prompt 12.4 metadata fields (nullable/safe defaults)
    with op.batch_alter_table("assets") as batch_op:
        batch_op.add_column(sa.Column("parent_registered_root_domain", sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column("record_owner", sa.String(length=200), nullable=True))
        batch_op.add_column(sa.Column("verification_status", sa.String(length=64), nullable=True, server_default="Unverified"))
        batch_op.add_column(sa.Column("verification_source", sa.String(length=160), nullable=True))
        batch_op.add_column(sa.Column("last_independently_verified_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.create_index("ix_assets_parent_registered_root_domain", ["parent_registered_root_domain"])

    # 2. Create dynamic custom_field_definitions table (no ALTER TABLE per Excel column)
    op.create_table(
        "custom_field_definitions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("field_key", sa.String(length=100), nullable=False),
        sa.Column("original_header", sa.String(length=200), nullable=False),
        sa.Column("display_name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("data_type", sa.String(length=24), nullable=False, server_default="text"),
        sa.Column("allowed_options_json", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="DETECTED_UNMAPPED"),
        sa.Column("source_sheet", sa.String(length=120), nullable=False, server_default="Current"),
        sa.Column("sample_values_json", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("is_monitoring_enabled", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("monitoring_purpose", sa.String(length=255), nullable=True),
        sa.Column("verification_method", sa.String(length=120), nullable=True),
        sa.Column("notification_rules_json", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("defined_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(length=32), nullable=False, server_default="ACTIVE"),
        sa.Column("scheduled_deletion_status", sa.String(length=32), nullable=False, server_default="SCHEDULED"),
        sa.UniqueConstraint("field_key", name="uq_custom_field_def_key"),
        sa.CheckConstraint(
            "data_type IN ('text','number','decimal','date','datetime','boolean','url','currency','select')",
            name="ck_custom_field_data_type",
        ),
        sa.CheckConstraint(
            "status IN ('DETECTED_UNMAPPED','APPROVED','ARCHIVED')",
            name="ck_custom_field_status",
        ),
    )
    op.create_index("ix_custom_field_definitions_field_key", "custom_field_definitions", ["field_key"])
    op.create_index("ix_custom_field_definitions_status", "custom_field_definitions", ["status"])
    op.create_index("ix_custom_field_defs_expires_retention", "custom_field_definitions", ["expires_at", "retention_status"])

    # 3. Create asset_custom_field_values table
    op.create_table(
        "asset_custom_field_values",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workbook_id", sa.String(length=36), sa.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("field_definition_id", sa.Integer(), sa.ForeignKey("custom_field_definitions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("value_text", sa.Text(), nullable=True),
        sa.Column("value_number", sa.Float(), nullable=True),
        sa.Column("value_date", sa.Date(), nullable=True),
        sa.Column("value_datetime_iso", sa.String(length=40), nullable=True),
        sa.Column("value_bool", sa.Boolean(), nullable=True),
        sa.Column("value_raw", sa.Text(), nullable=True),
        sa.Column("validation_error", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(length=32), nullable=False, server_default="ACTIVE"),
        sa.Column("scheduled_deletion_status", sa.String(length=32), nullable=False, server_default="SCHEDULED"),
        sa.UniqueConstraint("asset_id", "field_definition_id", name="uq_asset_custom_field_val"),
    )
    op.create_index("ix_asset_cf_values_workbook", "asset_custom_field_values", ["workbook_id"])
    op.create_index("ix_asset_custom_field_values_asset_id", "asset_custom_field_values", ["asset_id"])
    op.create_index("ix_asset_custom_field_values_field_definition_id", "asset_custom_field_values", ["field_definition_id"])
    op.create_index("ix_asset_cf_values_expires_retention", "asset_custom_field_values", ["expires_at", "retention_status"])

    # 4. Create message_processing_jobs table for durable multi-user AI chat queue
    op.create_table(
        "message_processing_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("job_uid", sa.String(length=36), nullable=False),
        sa.Column("conversation_id", sa.Integer(), sa.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("message_id", sa.Integer(), sa.ForeignKey("conversation_logs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("response_message_id", sa.Integer(), sa.ForeignKey("conversation_logs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("owner_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("contact_id", sa.Integer(), sa.ForeignKey("authorised_contacts.id", ondelete="CASCADE"), nullable=True),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="QUEUED"),
        sa.Column("model_name", sa.String(length=80), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("worker_id", sa.String(length=120), nullable=True),
        sa.Column("claim_token", sa.String(length=64), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("last_error_summary", sa.String(length=500), nullable=True),
        sa.Column("renewal_case_code", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(length=32), nullable=False, server_default="ACTIVE"),
        sa.Column("scheduled_deletion_status", sa.String(length=32), nullable=False, server_default="SCHEDULED"),
        sa.UniqueConstraint("job_uid", name="uq_msg_job_job_uid"),
        sa.UniqueConstraint("message_id", name="uq_msg_job_message_id"),
        sa.UniqueConstraint("idempotency_key", name="uq_msg_job_idempotency_key"),
        sa.CheckConstraint(
            "status IN ('QUEUED','CLAIMED','PROCESSING','COMPLETED','RETRY_PENDING','FAILED','AI_NOT_CONFIGURED')",
            name="ck_msg_job_status",
        ),
    )
    op.create_index("ix_msg_jobs_job_uid", "message_processing_jobs", ["job_uid"])
    op.create_index("ix_msg_jobs_conversation_id", "message_processing_jobs", ["conversation_id"])
    op.create_index("ix_msg_jobs_message_id", "message_processing_jobs", ["message_id"])
    op.create_index("ix_msg_jobs_owner_user_id", "message_processing_jobs", ["owner_user_id"])
    op.create_index("ix_msg_jobs_status_retry", "message_processing_jobs", ["status", "next_retry_at"])
    op.create_index("ix_msg_jobs_conv_created", "message_processing_jobs", ["conversation_id", "created_at"])
    op.create_index("ix_msg_jobs_expires_retention", "message_processing_jobs", ["expires_at", "retention_status"])


def downgrade() -> None:
    op.drop_table("message_processing_jobs")
    op.drop_table("asset_custom_field_values")
    op.drop_table("custom_field_definitions")
    with op.batch_alter_table("assets") as batch_op:
        batch_op.drop_index("ix_assets_parent_registered_root_domain")
        batch_op.drop_column("last_independently_verified_at")
        batch_op.drop_column("verification_source")
        batch_op.drop_column("verification_status")
        batch_op.drop_column("record_owner")
        batch_op.drop_column("parent_registered_root_domain")
