"""Add restricted SSL certificate reader metadata columns to monitoring_logs.

Revision ID: 0007_ssl_certificate_reader
Revises: 0006_domain_renewal_workflow
Create Date: 2026-12-21
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0007_ssl_certificate_reader"
down_revision = "0006_domain_renewal_workflow"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("monitoring_logs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("workbook_id", sa.String(length=36), nullable=True))
        batch_op.add_column(sa.Column("certificate_issuer", sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column("certificate_subject", sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column("certificate_serial_number", sa.String(length=200), nullable=True))
        batch_op.add_column(sa.Column("certificate_san_names", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("hostname_verified", sa.Boolean(), nullable=True))
        batch_op.add_column(sa.Column("hostname_coverage_status", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("verification_result", sa.String(length=64), nullable=True))
        batch_op.add_column(
            sa.Column(
                "observed_change_detected",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
        batch_op.add_column(sa.Column("pending_update_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("requested_by_user_id", sa.Integer(), nullable=True))
        batch_op.create_index("ix_monitoring_logs_workbook_id", ["workbook_id"], unique=False)
        batch_op.create_index("ix_monitoring_logs_pending_update_id", ["pending_update_id"], unique=False)
        batch_op.create_index("ix_monitoring_logs_requested_by_user_id", ["requested_by_user_id"], unique=False)
        batch_op.create_index(
            "ix_monitoring_workbook_asset_ts",
            ["workbook_id", "asset_id", "check_timestamp"],
            unique=False,
        )
        batch_op.create_foreign_key(
            "fk_monitoring_logs_workbook_id",
            "workbooks",
            ["workbook_id"],
            ["id"],
            ondelete="CASCADE",
        )
        batch_op.create_foreign_key(
            "fk_monitoring_logs_pending_update_id",
            "pending_updates",
            ["pending_update_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_foreign_key(
            "fk_monitoring_logs_requested_by_user_id",
            "users",
            ["requested_by_user_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("monitoring_logs", schema=None) as batch_op:
        batch_op.drop_constraint("fk_monitoring_logs_requested_by_user_id", type_="foreignkey")
        batch_op.drop_constraint("fk_monitoring_logs_pending_update_id", type_="foreignkey")
        batch_op.drop_constraint("fk_monitoring_logs_workbook_id", type_="foreignkey")
        batch_op.drop_index("ix_monitoring_workbook_asset_ts")
        batch_op.drop_index("ix_monitoring_logs_requested_by_user_id")
        batch_op.drop_index("ix_monitoring_logs_pending_update_id")
        batch_op.drop_index("ix_monitoring_logs_workbook_id")
        batch_op.drop_column("requested_by_user_id")
        batch_op.drop_column("pending_update_id")
        batch_op.drop_column("observed_change_detected")
        batch_op.drop_column("verification_result")
        batch_op.drop_column("hostname_coverage_status")
        batch_op.drop_column("hostname_verified")
        batch_op.drop_column("certificate_san_names")
        batch_op.drop_column("certificate_serial_number")
        batch_op.drop_column("certificate_subject")
        batch_op.drop_column("certificate_issuer")
        batch_op.drop_column("workbook_id")
