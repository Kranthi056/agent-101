"""Safely demote legacy contact verification flags lacking authoritative challenge evidence.

Revision ID: 0004_reset_unverified_legacy_contacts
Revises: 0003_contacts_verification_access
Create Date: 2026-12-21

Legacy schema (0001_initial_schema) had email_verified / phone_verified booleans
without any token or OTP verification workflow. Any row flagged True without
both a channel verification timestamp and a matching used verification challenge
cannot be proven verified and must be reset to Unverified while preserving the
email_address and phone_number values themselves.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_reset_unverified_legacy_contacts"
down_revision = "0003_contacts_verification_access"
branch_labels = None
depends_on = None


def upgrade():
    # Demote legacy email_verified=True lacking authoritative timestamp or used EMAIL challenge
    op.execute(
        sa.text(
            """
            UPDATE authorised_contacts
            SET email_verified = 0,
                email_verified_at = NULL
            WHERE email_verified = 1
              AND (
                    email_verified_at IS NULL
                    OR NOT EXISTS (
                        SELECT 1
                        FROM contact_verification_challenges AS ch
                        WHERE ch.contact_id = authorised_contacts.id
                          AND ch.channel = 'EMAIL'
                          AND ch.is_used = 1
                          AND ch.used_at IS NOT NULL
                          AND LOWER(ch.target_identity) = LOWER(authorised_contacts.email_address)
                    )
                  )
            """
        )
    )

    # Demote legacy phone_verified=True lacking authoritative timestamp or used PHONE challenge
    op.execute(
        sa.text(
            """
            UPDATE authorised_contacts
            SET phone_verified = 0,
                phone_verified_at = NULL
            WHERE phone_verified = 1
              AND (
                    phone_verified_at IS NULL
                    OR NOT EXISTS (
                        SELECT 1
                        FROM contact_verification_challenges AS ch
                        WHERE ch.contact_id = authorised_contacts.id
                          AND ch.channel = 'PHONE'
                          AND ch.is_used = 1
                          AND ch.used_at IS NOT NULL
                          AND ch.target_identity = authorised_contacts.phone_number
                    )
                  )
            """
        )
    )

    # Clear legacy summary verified_at when neither channel holds authoritative verification
    op.execute(
        sa.text(
            """
            UPDATE authorised_contacts
            SET verified_at = NULL
            WHERE email_verified = 0
              AND phone_verified = 0
              AND verified_at IS NOT NULL
            """
        )
    )


def downgrade():
    # Intentionally a no-op: downgrade must NEVER restore unverified legacy True flags
    # or fabricate verification timestamps without authoritative ownership evidence.
    pass
