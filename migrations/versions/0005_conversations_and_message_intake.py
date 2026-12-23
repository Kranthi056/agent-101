"""Add conversations, message_attachments, and extend conversation_logs for Prompt 6.

Revision ID: 0005_conversations_and_message_intake
Revises: 0004_reset_unverified_legacy_contacts
Create Date: 2026-12-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_conversations_and_message_intake"
down_revision = "0004_reset_unverified_legacy_contacts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "conversations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("conversation_uid", sa.String(36), nullable=False),
        sa.Column("owner_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "contact_id",
            sa.Integer(),
            sa.ForeignKey("authorised_contacts.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("sender_identity", sa.String(255), nullable=True),
        sa.Column("recipient_identity", sa.String(120), nullable=False, server_default="agent"),
        sa.Column("channel", sa.String(32), nullable=False, server_default="WEB_DASHBOARD"),
        sa.Column("subject", sa.String(160), nullable=True),
        sa.Column("status", sa.String(32), nullable=False, server_default="AWAITING_PROCESSING"),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="SET NULL"), nullable=True),
        sa.Column("asset_code", sa.String(100), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(32), nullable=False, server_default="ACTIVE"),
        sa.Column("scheduled_deletion_status", sa.String(32), nullable=False, server_default="SCHEDULED"),
        sa.UniqueConstraint("conversation_uid", name="uq_conversations_uid"),
    )
    op.create_index("ix_conversations_uid", "conversations", ["conversation_uid"])
    op.create_index("ix_conversations_owner_user_id", "conversations", ["owner_user_id"])
    op.create_index("ix_conversations_contact_id", "conversations", ["contact_id"])
    op.create_index("ix_conversations_channel", "conversations", ["channel"])
    op.create_index("ix_conversations_status", "conversations", ["status"])
    op.create_index("ix_conversations_asset_id", "conversations", ["asset_id"])
    op.create_index("ix_conversations_asset_code", "conversations", ["asset_code"])
    op.create_index(
        "ix_conversations_thread_expires_retention", "conversations", ["expires_at", "retention_status"]
    )
    op.create_index("ix_conversations_owner_updated", "conversations", ["owner_user_id", "updated_at"])
    op.create_index("ix_conversations_contact_updated", "conversations", ["contact_id", "updated_at"])

    # Extend existing conversation_logs table using SQLite-safe batch mode
    with op.batch_alter_table("conversation_logs") as batch_op:
        batch_op.alter_column("contact_id", existing_type=sa.Integer(), nullable=True)
        batch_op.add_column(sa.Column("message_uid", sa.String(36), nullable=True))
        batch_op.add_column(sa.Column("conversation_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("user_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("sender_identity", sa.String(255), nullable=True))
        batch_op.add_column(
            sa.Column("recipient_identity", sa.String(120), nullable=True, server_default="agent")
        )
        batch_op.add_column(
            sa.Column("channel", sa.String(32), nullable=False, server_default="WEB_DASHBOARD")
        )
        batch_op.add_column(sa.Column("asset_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("asset_code", sa.String(100), nullable=True))
        batch_op.create_unique_constraint("uq_conversation_logs_message_uid", ["message_uid"])
        batch_op.create_foreign_key(
            "fk_conversation_logs_conversation_id",
            "conversations",
            ["conversation_id"],
            ["id"],
            ondelete="CASCADE",
        )
        batch_op.create_foreign_key(
            "fk_conversation_logs_user_id", "users", ["user_id"], ["id"], ondelete="SET NULL"
        )
        batch_op.create_foreign_key(
            "fk_conversation_logs_asset_id", "assets", ["asset_id"], ["id"], ondelete="SET NULL"
        )
        batch_op.create_index("ix_conversation_logs_message_uid", ["message_uid"])
        batch_op.create_index("ix_conversation_logs_conversation_id", ["conversation_id"])
        batch_op.create_index("ix_conversation_logs_user_id", ["user_id"])
        batch_op.create_index("ix_conversation_logs_asset_id", ["asset_id"])
        batch_op.create_index("ix_conversation_logs_asset_code", ["asset_code"])

    op.create_table(
        "message_attachments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("attachment_uid", sa.String(36), nullable=False),
        sa.Column(
            "conversation_id",
            sa.Integer(),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "message_id",
            sa.Integer(),
            sa.ForeignKey("conversation_logs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("original_filename", sa.String(255), nullable=False),
        sa.Column("stored_filename", sa.String(255), nullable=False),
        sa.Column("content_type", sa.String(120), nullable=True),
        sa.Column("file_size_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retention_status", sa.String(32), nullable=False, server_default="ACTIVE"),
        sa.Column("scheduled_deletion_status", sa.String(32), nullable=False, server_default="SCHEDULED"),
        sa.UniqueConstraint("attachment_uid", name="uq_message_attachments_uid"),
    )
    op.create_index("ix_message_attachments_uid", "message_attachments", ["attachment_uid"])
    op.create_index("ix_message_attachments_conversation_id", "message_attachments", ["conversation_id"])
    op.create_index("ix_message_attachments_message_id", "message_attachments", ["message_id"])
    op.create_index(
        "ix_attachments_expires_retention", "message_attachments", ["expires_at", "retention_status"]
    )


def downgrade():
    op.drop_table("message_attachments")

    with op.batch_alter_table("conversation_logs") as batch_op:
        batch_op.drop_index("ix_conversation_logs_asset_code")
        batch_op.drop_index("ix_conversation_logs_asset_id")
        batch_op.drop_index("ix_conversation_logs_user_id")
        batch_op.drop_index("ix_conversation_logs_conversation_id")
        batch_op.drop_index("ix_conversation_logs_message_uid")
        batch_op.drop_constraint("fk_conversation_logs_asset_id", type_="foreignkey")
        batch_op.drop_constraint("fk_conversation_logs_user_id", type_="foreignkey")
        batch_op.drop_constraint("fk_conversation_logs_conversation_id", type_="foreignkey")
        batch_op.drop_constraint("uq_conversation_logs_message_uid", type_="unique")
        batch_op.drop_column("asset_code")
        batch_op.drop_column("asset_id")
        batch_op.drop_column("channel")
        batch_op.drop_column("recipient_identity")
        batch_op.drop_column("sender_identity")
        batch_op.drop_column("user_id")
        batch_op.drop_column("conversation_id")
        batch_op.drop_column("message_uid")
        # Leave contact_id nullable if non-contact rows exist, or restore carefully
        batch_op.alter_column("contact_id", existing_type=sa.Integer(), nullable=True)

    op.drop_table("conversations")
