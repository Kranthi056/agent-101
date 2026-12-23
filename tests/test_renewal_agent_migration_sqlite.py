"""Real SQLite migration verification for 0001 -> 0012 (Prompt 12.3).

Executes the full Alembic migration chain including ``0012_incoming_email_verification``
inside an isolated temporary SQLite database using the real ``sqlite3`` engine and the
shared ``_SqliteMigrationHarness`` (no Flask/SQLAlchemy/Alembic install required).
"""

from __future__ import annotations

import pathlib
import sqlite3
import tempfile
import unittest

from tests.test_web_push_migration_sqlite import (
    _SqliteMigrationHarness,
    _discover_revision_chain,
    _seed_prereq_rows,
)


class TestMigration0012Sqlite(unittest.TestCase):
    def test_full_chain_0001_to_0012_constraints_and_downgrade(self):
        chain = _discover_revision_chain()
        revisions = [r[0] for r in chain]
        idx_12 = revisions.index("0012_incoming_email_verification")
        self.assertEqual(revisions[idx_12 - 1], "0011_web_push_xor_constraints")
        self.assertEqual(chain[idx_12][1], "0011_web_push_xor_constraints")
        self.assertEqual(revisions[-1], "0013_workbook_custom_fields_and_ai_chat")
        chain_to_12 = chain[: idx_12 + 1]

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = pathlib.Path(tmpdir) / "test_0012.db"
            h = _SqliteMigrationHarness(db_path)
            try:
                for _rev, _down, path in chain_to_12:
                    h.load_and_exec(path, "upgrade")

                self.assertEqual(h.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)

                gm_cols = {
                    r[1] for r in h.conn.execute("PRAGMA table_info(gmail_integrations)").fetchall()
                }
                for col in (
                    "incoming_reply_enabled",
                    "incoming_read_scope_granted",
                    "last_incoming_poll_at",
                    "incoming_history_cursor",
                    "last_incoming_error_code",
                    "last_incoming_error_summary",
                ):
                    self.assertIn(col, gm_cols)

                state_cols = {
                    r[1] for r in h.conn.execute("PRAGMA table_info(gmail_oauth_states)").fetchall()
                }
                self.assertIn("requested_scopes", state_cols)

                tables = {
                    r[0]
                    for r in h.conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                for tbl in (
                    "incoming_renewal_messages",
                    "renewal_verification_cases",
                    "renewal_confirmation_deliveries",
                ):
                    self.assertIn(tbl, tables)

                seed = _seed_prereq_rows(h.conn)
                wb_id = seed["wb_id"]
                asset_id = seed["asset_id"]
                contact_id = seed["contact_id"]
                now_iso = seed["ts"]
                exp_iso = seed["exp"]

                h.conn.execute(
                    """
                    INSERT INTO incoming_renewal_messages (
                        connection_key, source_channel, gmail_message_id, auth_result,
                        extracted_payload_json, response_category, injection_flags_json,
                        processing_status, received_at, created_at, expires_at,
                        retention_status, scheduled_deletion_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "primary_gmail", "GMAIL_REPLY", "gm-msg-1", "AUTHORISED",
                        "{}", "RENEWAL_COMPLETED", "[]", "PROCESSED",
                        now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED",
                    ),
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    h.conn.execute(
                        """
                        INSERT INTO incoming_renewal_messages (
                            connection_key, source_channel, gmail_message_id, auth_result,
                            extracted_payload_json, response_category, injection_flags_json,
                            processing_status, received_at, created_at, expires_at,
                            retention_status, scheduled_deletion_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            "primary_gmail", "GMAIL_REPLY", "gm-msg-1", "AUTHORISED",
                            "{}", "RENEWAL_COMPLETED", "[]", "PROCESSED",
                            now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED",
                        ),
                    )

                with self.assertRaises(sqlite3.IntegrityError):
                    h.conn.execute(
                        """
                        INSERT INTO renewal_verification_cases (
                            case_code, workbook_id, asset_id, renewal_type,
                            evidence_references_json, verification_status,
                            observed_evidence_json, attempt_count, max_attempts,
                            confirmation_status, created_at, updated_at, expires_at,
                            retention_status, scheduled_deletion_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            "VER-BAD", wb_id, asset_id, "WEBSITE",
                            "[]", "AWAITING_VERIFICATION", "{}", 0, 5,
                            "NOT_QUEUED", now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED",
                        ),
                    )

                h.conn.execute(
                    """
                    INSERT INTO renewal_verification_cases (
                        case_code, workbook_id, asset_id, contact_id, renewal_type,
                        evidence_references_json, verification_status,
                        observed_evidence_json, attempt_count, max_attempts,
                        confirmation_status, created_at, updated_at, expires_at,
                        retention_status, scheduled_deletion_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "VER-OK1", wb_id, asset_id, contact_id, "SSL",
                        "[]", "AWAITING_VERIFICATION", "{}", 0, 5,
                        "NOT_QUEUED", now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED",
                    ),
                )
                case_id = h.conn.execute(
                    "SELECT id FROM renewal_verification_cases WHERE case_code='VER-OK1'"
                ).fetchone()[0]

                h.conn.execute(
                    """
                    INSERT INTO renewal_confirmation_deliveries (
                        case_id, workbook_id, asset_id, contact_id, recipient_email,
                        notification_kind, delivery_status, attempt_count, max_attempts,
                        uncertain_outcome, created_at, expires_at,
                        retention_status, scheduled_deletion_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        case_id, wb_id, asset_id, contact_id, "contact@example.com",
                        "VERIFIED_UPDATE", "PENDING", 0, 4,
                        0, now_iso, exp_iso, "ACTIVE", "SCHEDULED",
                    ),
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    h.conn.execute(
                        """
                        INSERT INTO renewal_confirmation_deliveries (
                            case_id, workbook_id, asset_id, contact_id, recipient_email,
                            notification_kind, delivery_status, attempt_count, max_attempts,
                            uncertain_outcome, created_at, expires_at,
                            retention_status, scheduled_deletion_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            case_id, wb_id, asset_id, contact_id, "contact@example.com",
                            "VERIFIED_UPDATE", "PENDING", 0, 4,
                            0, now_iso, exp_iso, "ACTIVE", "SCHEDULED",
                        ),
                    )

                self.assertEqual(h.conn.execute("PRAGMA foreign_key_check").fetchall(), [])

                # Safe downgrade 0012 -> 0011
                h.load_and_exec(chain_to_12[-1][2], "downgrade")
                tables_after = {
                    r[0]
                    for r in h.conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                self.assertNotIn("incoming_renewal_messages", tables_after)
                self.assertNotIn("renewal_verification_cases", tables_after)
                self.assertNotIn("renewal_confirmation_deliveries", tables_after)
            finally:
                h.close()


if __name__ == "__main__":
    unittest.main()
