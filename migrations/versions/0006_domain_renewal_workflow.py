"""Add structured domain renewal submission, approval, cancellation, and history link columns.

Revision ID: 0006_domain_renewal_workflow
Revises: 0005_conversations_and_message_intake
Create Date: 2026-12-21
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0006_domain_renewal_workflow"
down_revision = "0005_conversations_and_message_intake"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("pending_updates", schema=None) as batch_op:
        batch_op.add_column(sa.Column("previous_expiry_date", sa.Date(), nullable=True))
        batch_op.add_column(sa.Column("proposed_registrar", sa.String(length=200), nullable=True))
        batch_op.add_column(sa.Column("proposed_renewal_cost", sa.Numeric(precision=12, scale=2), nullable=True))
        batch_op.add_column(sa.Column("proposed_currency", sa.String(length=10), nullable=True))
        batch_op.add_column(sa.Column("proposed_auto_renew", sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column("transaction_reference", sa.String(length=120), nullable=True))
        batch_op.add_column(sa.Column("submitted_by_user_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("cancelled_by_user_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("cancellation_reason", sa.Text(), nullable=True))
        batch_op.create_index("ix_pending_updates_submitted_by_user_id", ["submitted_by_user_id"], unique=False)
        batch_op.create_foreign_key(
            "fk_pending_updates_submitted_by_user_id",
            "users",
            ["submitted_by_user_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_foreign_key(
            "fk_pending_updates_cancelled_by_user_id",
            "users",
            ["cancelled_by_user_id"],
            ["id"],
            ondelete="SET NULL",
        )

    with op.batch_alter_table("renewal_events", schema=None) as batch_op:
        batch_op.add_column(sa.Column("pending_update_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("related_update_code", sa.String(length=100), nullable=True))
        batch_op.add_column(sa.Column("approved_by_user_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("approved_by_email", sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column("approval_timestamp", sa.DateTime(timezone=True), nullable=True))
        batch_op.create_index("ix_renewal_events_pending_update_id", ["pending_update_id"], unique=True)
        batch_op.create_index("ix_renewal_events_related_update_code", ["related_update_code"], unique=False)
        batch_op.create_foreign_key(
            "fk_renewal_events_pending_update_id",
            "pending_updates",
            ["pending_update_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_foreign_key(
            "fk_renewal_events_approved_by_user_id",
            "users",
            ["approved_by_user_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("renewal_events", schema=None) as batch_op:
        batch_op.drop_constraint("fk_renewal_events_approved_by_user_id", type_="foreignkey")
        batch_op.drop_constraint("fk_renewal_events_pending_update_id", type_="foreignkey")
        batch_op.drop_index("ix_renewal_events_related_update_code")
        batch_op.drop_index("ix_renewal_events_pending_update_id")
        batch_op.drop_column("approval_timestamp")
        batch_op.drop_column("approved_by_email")
        batch_op.drop_column("approved_by_user_id")
        batch_op.drop_column("related_update_code")
        batch_op.drop_column("pending_update_id")

    with op.batch_alter_table("pending_updates", schema=None) as batch_op:
        batch_op.drop_constraint("fk_pending_updates_cancelled_by_user_id", type_="foreignkey")
        batch_op.drop_constraint("fk_pending_updates_submitted_by_user_id", type_="foreignkey")
        batch_op.drop_index("ix_pending_updates_submitted_by_user_id")
        batch_op.drop_column("cancellation_reason")
        batch_op.drop_column("cancelled_at")
        batch_op.drop_column("cancelled_by_user_id")
        batch_op.drop_column("submitted_by_user_id")
        batch_op.drop_column("transaction_reference")
        batch_op.drop_column("proposed_auto_renew")
        batch_op.drop_column("proposed_currency")
        batch_op.drop_column("proposed_renewal_cost")
        batch_op.drop_column("proposed_registrar")
        batch_op.drop_column("previous_expiry_date")
