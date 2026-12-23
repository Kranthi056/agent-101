"""Enforce non-nullable 10-day retention metadata on users table.

Revision ID: 0002_enforce_user_retention
Revises: 0001_initial_schema
Create Date: 2026-12-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_enforce_user_retention"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade():
    # Backfill any existing user rows whose expires_at was NULL to created_at + 10 days (SQLite syntax)
    op.execute(
        sa.text(
            "UPDATE users SET expires_at = datetime(created_at, '+10 days') "
            "WHERE expires_at IS NULL"
        )
    )

    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(
            sa.Column("retention_status", sa.String(32), nullable=False, server_default="ACTIVE")
        )
        batch_op.add_column(
            sa.Column(
                "scheduled_deletion_status",
                sa.String(32),
                nullable=False,
                server_default="SCHEDULED",
            )
        )
        batch_op.alter_column("expires_at", existing_type=sa.DateTime(timezone=True), nullable=False)
        batch_op.create_index("ix_users_expires_retention", ["expires_at", "retention_status"])


def downgrade():
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_index("ix_users_expires_retention")
        batch_op.alter_column("expires_at", existing_type=sa.DateTime(timezone=True), nullable=True)
        batch_op.drop_column("scheduled_deletion_status")
        batch_op.drop_column("retention_status")
