"""Add contact verification challenges, replacement identity fields, and asset-level access assignments.

Revision ID: 0003_contacts_verification_access
Revises: 0002_enforce_user_retention
Create Date: 2026-12-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_contacts_verification_access"
down_revision = "0002_enforce_user_retention"
branch_labels = None
depends_on = None


def upgrade():
    # 1. Extend authorised_contacts without modifying existing verification flags
    with op.batch_alter_table("authorised_contacts") as batch_op:
        batch_op.add_column(
            sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column("phone_verified_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column("pending_email", sa.String(255), nullable=True)
        )
        batch_op.add_column(
            sa.Column("pending_phone", sa.String(32), nullable=True)
        )
        batch_op.add_column(
            sa.Column(
                "asset_scope_mode",
                sa.String(32),
                nullable=False,
                server_default="ASSIGNED_ONLY",
            )
        )
        batch_op.add_column(
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True)
        )

    # Backfill updated_at from created_at so existing rows remain valid before enforcing NOT NULL
    op.execute(
        sa.text(
            "UPDATE authorised_contacts SET updated_at = COALESCE(created_at, CURRENT_TIMESTAMP) "
            "WHERE updated_at IS NULL"
        )
    )

    with op.batch_alter_table("authorised_contacts") as batch_op:
        batch_op.alter_column(
            "updated_at",
            existing_type=sa.DateTime(timezone=True),
            nullable=False,
        )
        batch_op.create_index("ix_authorised_contacts_pending_email", ["pending_email"])
        batch_op.create_index("ix_authorised_contacts_pending_phone", ["pending_phone"])

    # 2. Hashed, single-use, expiring verification challenges (strict 10-day retention)
    op.create_table(
        "contact_verification_challenges",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "contact_id",
            sa.Integer(),
            sa.ForeignKey("authorised_contacts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("purpose", sa.String(16), nullable=False, server_default="VERIFY"),
        sa.Column("target_identity", sa.String(255), nullable=False),
        sa.Column("token_salt", sa.String(64), nullable=False),
        sa.Column("token_hash", sa.String(128), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("is_used", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_invalidated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "delivery_status",
            sa.String(32),
            nullable=False,
            server_default="NOT_CONFIGURED",
        ),
        sa.Column("challenge_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "retention_status", sa.String(32), nullable=False, server_default="ACTIVE"
        ),
        sa.Column(
            "scheduled_deletion_status",
            sa.String(32),
            nullable=False,
            server_default="SCHEDULED",
        ),
    )
    op.create_index(
        "ix_contact_verification_challenges_contact_id",
        "contact_verification_challenges",
        ["contact_id"],
    )
    op.create_index(
        "ix_contact_verification_challenges_challenge_expires_at",
        "contact_verification_challenges",
        ["challenge_expires_at"],
    )
    op.create_index(
        "ix_contact_verification_challenges_created_at",
        "contact_verification_challenges",
        ["created_at"],
    )
    op.create_index(
        "ix_contact_verification_challenges_expires_at",
        "contact_verification_challenges",
        ["expires_at"],
    )
    op.create_index(
        "ix_contact_verification_challenges_retention_status",
        "contact_verification_challenges",
        ["retention_status"],
    )
    op.create_index(
        "ix_verify_contact_channel",
        "contact_verification_challenges",
        ["contact_id", "channel", "created_at"],
    )
    op.create_index(
        "ix_verify_token_hash",
        "contact_verification_challenges",
        ["token_hash"],
    )
    op.create_index(
        "ix_verify_expires_retention",
        "contact_verification_challenges",
        ["expires_at", "retention_status"],
    )

    # 3. Asset-level access assignments for Users and AuthorisedContacts (strict 10-day retention)
    op.create_table(
        "asset_access_assignments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "contact_id",
            sa.Integer(),
            sa.ForeignKey("authorised_contacts.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "asset_id",
            sa.Integer(),
            sa.ForeignKey("assets.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("asset_code", sa.String(100), nullable=False),
        sa.Column("access_level", sa.String(32), nullable=False, server_default="READ"),
        sa.Column(
            "granted_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "retention_status", sa.String(32), nullable=False, server_default="ACTIVE"
        ),
        sa.Column(
            "scheduled_deletion_status",
            sa.String(32),
            nullable=False,
            server_default="SCHEDULED",
        ),
        sa.CheckConstraint(
            "(user_id IS NOT NULL AND contact_id IS NULL) OR "
            "(user_id IS NULL AND contact_id IS NOT NULL)",
            name="ck_asset_access_exactly_one_subject",
        ),
        sa.UniqueConstraint("user_id", "asset_code", name="uq_asset_access_user_code"),
        sa.UniqueConstraint(
            "contact_id", "asset_code", name="uq_asset_access_contact_code"
        ),
    )
    op.create_index(
        "ix_asset_access_assignments_user_id", "asset_access_assignments", ["user_id"]
    )
    op.create_index(
        "ix_asset_access_assignments_contact_id",
        "asset_access_assignments",
        ["contact_id"],
    )
    op.create_index(
        "ix_asset_access_assignments_asset_id", "asset_access_assignments", ["asset_id"]
    )
    op.create_index(
        "ix_asset_access_assignments_asset_code",
        "asset_access_assignments",
        ["asset_code"],
    )
    op.create_index(
        "ix_asset_access_assignments_created_at",
        "asset_access_assignments",
        ["created_at"],
    )
    op.create_index(
        "ix_asset_access_assignments_expires_at",
        "asset_access_assignments",
        ["expires_at"],
    )
    op.create_index(
        "ix_asset_access_assignments_retention_status",
        "asset_access_assignments",
        ["retention_status"],
    )
    op.create_index(
        "ix_asset_access_expires_retention",
        "asset_access_assignments",
        ["expires_at", "retention_status"],
    )


def downgrade():
    op.drop_index(
        "ix_asset_access_expires_retention", table_name="asset_access_assignments"
    )
    op.drop_index(
        "ix_asset_access_assignments_retention_status",
        table_name="asset_access_assignments",
    )
    op.drop_index(
        "ix_asset_access_assignments_expires_at", table_name="asset_access_assignments"
    )
    op.drop_index(
        "ix_asset_access_assignments_created_at", table_name="asset_access_assignments"
    )
    op.drop_index(
        "ix_asset_access_assignments_asset_code", table_name="asset_access_assignments"
    )
    op.drop_index(
        "ix_asset_access_assignments_asset_id", table_name="asset_access_assignments"
    )
    op.drop_index(
        "ix_asset_access_assignments_contact_id", table_name="asset_access_assignments"
    )
    op.drop_index(
        "ix_asset_access_assignments_user_id", table_name="asset_access_assignments"
    )
    op.drop_table("asset_access_assignments")

    op.drop_index(
        "ix_verify_expires_retention", table_name="contact_verification_challenges"
    )
    op.drop_index("ix_verify_token_hash", table_name="contact_verification_challenges")
    op.drop_index(
        "ix_verify_contact_channel", table_name="contact_verification_challenges"
    )
    op.drop_index(
        "ix_contact_verification_challenges_retention_status",
        table_name="contact_verification_challenges",
    )
    op.drop_index(
        "ix_contact_verification_challenges_expires_at",
        table_name="contact_verification_challenges",
    )
    op.drop_index(
        "ix_contact_verification_challenges_created_at",
        table_name="contact_verification_challenges",
    )
    op.drop_index(
        "ix_contact_verification_challenges_challenge_expires_at",
        table_name="contact_verification_challenges",
    )
    op.drop_index(
        "ix_contact_verification_challenges_contact_id",
        table_name="contact_verification_challenges",
    )
    op.drop_table("contact_verification_challenges")

    with op.batch_alter_table("authorised_contacts") as batch_op:
        batch_op.drop_index("ix_authorised_contacts_pending_phone")
        batch_op.drop_index("ix_authorised_contacts_pending_email")
        batch_op.drop_column("updated_at")
        batch_op.drop_column("asset_scope_mode")
        batch_op.drop_column("pending_phone")
        batch_op.drop_column("pending_email")
        batch_op.drop_column("phone_verified_at")
        batch_op.drop_column("email_verified_at")
