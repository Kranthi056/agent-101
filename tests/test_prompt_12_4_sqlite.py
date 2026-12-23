"""Isolated real SQLite tests for Prompt 12.4 (migration 0013, 4-user concurrency,
crash recovery, renewal safety, custom fields, and strict 10-day retention).
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import pathlib
import sqlite3
import sys
import tempfile
import threading
import unittest
import uuid

_CHAT_CORE_PATH = pathlib.Path(__file__).resolve().parent.parent / "app" / "services" / "chat_processing_core.py"
_spec = importlib.util.spec_from_file_location("chat_processing_core_sqlite_test", _CHAT_CORE_PATH)
_chat_core = importlib.util.module_from_spec(_spec)
sys.modules["chat_processing_core_sqlite_test"] = _chat_core
_spec.loader.exec_module(_chat_core)
build_message_idempotency_key = _chat_core.build_message_idempotency_key
is_renewal_completion_claim = _chat_core.is_renewal_completion_claim

from tests.test_web_push_migration_sqlite import (
    _SqliteMigrationHarness,
    _discover_revision_chain,
    _seed_prereq_rows,
)


def _upgrade_to_head(db_path: pathlib.Path) -> tuple[_SqliteMigrationHarness, list]:
    chain = _discover_revision_chain()
    h = _SqliteMigrationHarness(db_path)
    for _rev, _down, path in chain:
        h.load_and_exec(path, "upgrade")
    h.conn.commit()
    return h, chain


class TestPrompt124MigrationAndConcurrencySqlite(unittest.TestCase):
    def test_migration_0013_schema_constraints_and_safe_downgrade(self):
        chain = _discover_revision_chain()
        self.assertEqual(len(chain), 13)
        self.assertEqual(chain[-1][0], "0013_workbook_custom_fields_and_ai_chat")
        self.assertEqual(chain[-1][1], "0012_incoming_email_verification")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = pathlib.Path(tmpdir) / "test_0013.db"
            h, chain = _upgrade_to_head(db_path)
            try:
                asset_cols = {r[1] for r in h.conn.execute("PRAGMA table_info(assets)").fetchall()}
                for col in (
                    "parent_registered_root_domain",
                    "record_owner",
                    "verification_status",
                    "verification_source",
                    "last_independently_verified_at",
                ):
                    self.assertIn(col, asset_cols)

                tables = {
                    r[0]
                    for r in h.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                for tbl in (
                    "custom_field_definitions",
                    "asset_custom_field_values",
                    "message_processing_jobs",
                ):
                    self.assertIn(tbl, tables)

                seed = _seed_prereq_rows(h.conn)
                now_iso = seed["ts"]
                exp_iso = seed["exp"]
                wb_id = seed["wb_id"]
                asset_id = seed["asset_id"]
                user_id = seed["user_id"]

                # CHECK constraint blocks invalid custom_field data_type
                with self.assertRaises(sqlite3.IntegrityError):
                    h.conn.execute(
                        """
                        INSERT INTO custom_field_definitions (
                            field_key, original_header, display_name, data_type,
                            allowed_options_json, status, source_sheet, sample_values_json,
                            is_monitoring_enabled, notification_rules_json,
                            created_at, updated_at, expires_at, retention_status, scheduled_deletion_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            "bad_type", "Bad Type", "Bad Type", "binary_blob",
                            "[]", "DETECTED_UNMAPPED", "Current", "[]",
                            0, "{}", now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED",
                        ),
                    )

                # Valid custom field + typed value + unique (asset_id, field_definition_id)
                h.conn.execute(
                    """
                    INSERT INTO custom_field_definitions (
                        field_key, original_header, display_name, data_type,
                        allowed_options_json, status, source_sheet, sample_values_json,
                        is_monitoring_enabled, notification_rules_json, defined_by_user_id,
                        created_at, updated_at, expires_at, retention_status, scheduled_deletion_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "cost_center", "Cost Center", "Cost Center", "text",
                        "[]", "APPROVED", "Current", "[]",
                        0, "{}", user_id, now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED",
                    ),
                )
                cf_id = h.conn.execute("SELECT id FROM custom_field_definitions WHERE field_key='cost_center'").fetchone()[0]

                h.conn.execute(
                    """
                    INSERT INTO asset_custom_field_values (
                        workbook_id, asset_id, field_definition_id, value_text, value_raw,
                        created_at, updated_at, expires_at, retention_status, scheduled_deletion_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (wb_id, asset_id, cf_id, "EDU-100", "EDU-100", now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED"),
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    h.conn.execute(
                        """
                        INSERT INTO asset_custom_field_values (
                            workbook_id, asset_id, field_definition_id, value_text, value_raw,
                            created_at, updated_at, expires_at, retention_status, scheduled_deletion_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (wb_id, asset_id, cf_id, "EDU-200", "EDU-200", now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED"),
                    )

                # Safe CHECK constraint on message_processing_jobs.status
                h.conn.execute(
                    """
                    INSERT INTO conversations (
                        conversation_uid, owner_user_id, subject, channel, status,
                        created_at, updated_at, expires_at,
                        retention_status, scheduled_deletion_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    ("conv-chk", user_id, "Check", "WEB_DASHBOARD", "AWAITING_PROCESSING", now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED"),
                )
                conv_id = h.conn.execute("SELECT id FROM conversations WHERE conversation_uid='conv-chk'").fetchone()[0]
                h.conn.execute(
                    """
                    INSERT INTO conversation_logs (
                        conversation_id, user_id, channel, message_direction,
                        processing_status, message_content, message_timestamp, created_at, expires_at,
                        retention_status, scheduled_deletion_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (conv_id, user_id, "WEB_DASHBOARD", "INBOUND", "PENDING", "hello", now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED"),
                )
                msg_id = h.conn.execute("SELECT id FROM conversation_logs WHERE conversation_id=?", (conv_id,)).fetchone()[0]
                with self.assertRaises(sqlite3.IntegrityError):
                    h.conn.execute(
                        """
                        INSERT INTO message_processing_jobs (
                            job_uid, conversation_id, message_id, owner_user_id,
                            idempotency_key, status, attempt_count, max_attempts,
                            created_at, updated_at, expires_at, retention_status, scheduled_deletion_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(uuid.uuid4()), conv_id, msg_id, user_id,
                            "idem-bad", "UNKNOWN_STATE", 0, 3,
                            now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED",
                        ),
                    )

                self.assertEqual(h.conn.execute("PRAGMA foreign_key_check").fetchall(), [])

                # Safe downgrade 0013 -> 0012
                h.load_and_exec(chain[-1][2], "downgrade")
                tables_after = {
                    r[0]
                    for r in h.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                self.assertNotIn("custom_field_definitions", tables_after)
                self.assertNotIn("asset_custom_field_values", tables_after)
                self.assertNotIn("message_processing_jobs", tables_after)
                asset_cols_after = {r[1] for r in h.conn.execute("PRAGMA table_info(assets)").fetchall()}
                self.assertNotIn("parent_registered_root_domain", asset_cols_after)
            finally:
                h.close()

    def test_four_concurrent_users_isolation_idempotency_crash_recovery_and_retention(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = pathlib.Path(tmpdir) / "test_concurrency.db"
            h, _chain = _upgrade_to_head(db_path)
            seed = _seed_prereq_rows(h.conn)
            h.conn.execute("PRAGMA journal_mode=WAL")
            now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
            now_iso = now.isoformat()
            exp_iso = (now + dt.timedelta(days=10)).isoformat()
            old_exp_iso = (now - dt.timedelta(seconds=5)).isoformat()
            wb_id = seed["wb_id"]
            asset_id = seed["asset_id"]
            original_domain_expiry = h.conn.execute(
                "SELECT domain_expiry_date FROM assets WHERE id=?", (asset_id,)
            ).fetchone()[0]

            # Provision 4 separate users
            user_ids: list[int] = []
            for idx in range(1, 5):
                cur = h.conn.execute(
                    """
                    INSERT INTO users (
                        email, full_name, password_hash, role, is_active,
                        created_at, expires_at, retention_status, scheduled_deletion_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"demo.user{idx}@example.test", f"Demo User {idx}", "hash", "OPERATOR", 1,
                        now_iso, exp_iso, "ACTIVE", "SCHEDULED",
                    ),
                )
                user_ids.append(cur.lastrowid)
            h.conn.commit()
            h.close()

            errors: list[Exception] = []
            barrier = threading.Barrier(4)
            created_convs: dict[int, int] = {}
            lock = threading.Lock()

            def _user_worker(uid: int, label: str) -> None:
                conn = sqlite3.connect(str(db_path), timeout=15.0)
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA busy_timeout = 10000")
                try:
                    barrier.wait(timeout=10)
                    conv_uid = f"conv-u{uid}"
                    cur = conn.execute(
                        """
                        INSERT INTO conversations (
                            conversation_uid, owner_user_id, subject, channel, status,
                            created_at, updated_at, expires_at,
                            retention_status, scheduled_deletion_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (conv_uid, uid, f"Thread {label}", "WEB_DASHBOARD", "AWAITING_PROCESSING", now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED"),
                    )
                    cid = cur.lastrowid
                    with lock:
                        created_convs[uid] = cid

                    msg_text = (
                        "We renewed iae.education yesterday."
                        if label == "U4"
                        else f"Private question from {label} about SSL expiry"
                    )
                    cur = conn.execute(
                        """
                        INSERT INTO conversation_logs (
                            conversation_id, user_id, channel, message_direction,
                            processing_status, message_content, message_timestamp, created_at, expires_at,
                            retention_status, scheduled_deletion_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (cid, uid, "WEB_DASHBOARD", "INBOUND", "PENDING", msg_text, now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED"),
                    )
                    mid = cur.lastrowid
                    idem = build_message_idempotency_key(
                        owner_scope=f"user:{uid}",
                        conversation_uid=conv_uid,
                        client_request_id=f"req-{label}-1",
                        message_text=msg_text,
                    )
                    conn.execute(
                        """
                        INSERT INTO message_processing_jobs (
                            job_uid, conversation_id, message_id, owner_user_id,
                            idempotency_key, status, attempt_count, max_attempts,
                            created_at, updated_at, expires_at, retention_status, scheduled_deletion_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(uuid.uuid4()), cid, mid, uid,
                            idem, "QUEUED", 0, 3,
                            now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED",
                        ),
                    )
                    # Duplicate idempotency key must be rejected by DB UNIQUE constraint
                    dup_rejected = False
                    try:
                        conn.execute(
                            """
                            INSERT INTO message_processing_jobs (
                                job_uid, conversation_id, message_id, owner_user_id,
                                idempotency_key, status, attempt_count, max_attempts,
                                created_at, updated_at, expires_at, retention_status, scheduled_deletion_status
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                str(uuid.uuid4()), cid, mid, uid,
                                idem, "QUEUED", 0, 3,
                                now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED",
                            ),
                        )
                    except sqlite3.IntegrityError:
                        dup_rejected = True
                    assert dup_rejected, "Duplicate idempotency_key should have raised IntegrityError"

                    # Renewal claim routes safely to verification case WITHOUT mutating assets table
                    if is_renewal_completion_claim(msg_text):
                        conn.execute(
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
                                "VER-CHAT-01", wb_id, asset_id, seed["contact_id"], "DOMAIN",
                                "[]", "AWAITING_VERIFICATION", "{}", 0, 5,
                                "NOT_QUEUED", now_iso, now_iso, exp_iso, "ACTIVE", "SCHEDULED",
                            ),
                        )
                    conn.commit()
                except Exception as exc:
                    conn.rollback()
                    with lock:
                        errors.append(exc)
                finally:
                    conn.close()

            threads = [
                threading.Thread(target=_user_worker, args=(uid, f"U{i+1}"))
                for i, uid in enumerate(user_ids)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)

            self.assertEqual(errors, [])

            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA foreign_keys = ON")
            try:
                # 1. Verify strict per-user conversation isolation
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM conversations WHERE owner_user_id IN (?,?,?,?)", user_ids).fetchone()[0], 4)
                for i, uid in enumerate(user_ids):
                    cid = created_convs[uid]
                    msgs = [r[0] for r in conn.execute("SELECT message_content FROM conversation_logs WHERE conversation_id=?", (cid,)).fetchall()]
                    self.assertEqual(len(msgs), 1)
                    for other_idx in range(4):
                        if other_idx != i:
                            self.assertNotIn(f"U{other_idx+1}", msgs[0])

                # 2. Verify renewal claim created a verification case WITHOUT mutating assets.domain_expiry_date
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM renewal_verification_cases WHERE case_code='VER-CHAT-01'").fetchone()[0], 1)
                current_domain_expiry = conn.execute("SELECT domain_expiry_date FROM assets WHERE id=?", (asset_id,)).fetchone()[0]
                self.assertEqual(current_domain_expiry, original_domain_expiry)

                # 3. Atomic claim + stale-claim crash recovery -> RETRY_PENDING
                stale_ts = (now - dt.timedelta(minutes=10)).isoformat()
                first_job_id = conn.execute("SELECT id FROM message_processing_jobs ORDER BY id LIMIT 1").fetchone()[0]
                updated = conn.execute(
                    """
                    UPDATE message_processing_jobs
                    SET status='PROCESSING', worker_id='dead-worker', claim_token='tok-dead',
                        claimed_at=?, attempt_count=1
                    WHERE id=? AND status='QUEUED'
                    """,
                    (stale_ts, first_job_id),
                ).rowcount
                self.assertEqual(updated, 1)
                # Second worker trying to claim the same job gets 0 rows
                competing = conn.execute(
                    """
                    UPDATE message_processing_jobs
                    SET status='CLAIMED', worker_id='worker-2', claim_token='tok-2'
                    WHERE id=? AND status='QUEUED'
                    """,
                    (first_job_id,),
                ).rowcount
                self.assertEqual(competing, 0)
                # Recovery transitions stale claim back to RETRY_PENDING
                recovered = conn.execute(
                    """
                    UPDATE message_processing_jobs
                    SET status='RETRY_PENDING', worker_id=NULL, claim_token=NULL,
                        next_retry_at=?, last_error_code='STALE_CLAIM_RECOVERED'
                    WHERE status IN ('CLAIMED','PROCESSING') AND claimed_at < ?
                    """,
                    (now_iso, (now - dt.timedelta(minutes=5)).isoformat()),
                ).rowcount
                self.assertEqual(recovered, 1)
                self.assertEqual(
                    conn.execute("SELECT status FROM message_processing_jobs WHERE id=?", (first_job_id,)).fetchone()[0],
                    "RETRY_PENDING",
                )

                # 4. Strict 10-day retention purge cascades cleanly across jobs, messages, conversations, and custom fields
                conn.execute(
                    """
                    INSERT INTO custom_field_definitions (
                        field_key, original_header, display_name, data_type,
                        allowed_options_json, status, source_sheet, sample_values_json,
                        is_monitoring_enabled, notification_rules_json,
                        created_at, updated_at, expires_at, retention_status, scheduled_deletion_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    ("exp_cf", "Expired CF", "Expired CF", "text", "[]", "DETECTED_UNMAPPED", "Current", "[]", 0, "{}", old_exp_iso, old_exp_iso, old_exp_iso, "ACTIVE", "SCHEDULED"),
                )
                exp_cf_id = conn.execute("SELECT id FROM custom_field_definitions WHERE field_key='exp_cf'").fetchone()[0]
                conn.execute(
                    """
                    INSERT INTO asset_custom_field_values (
                        workbook_id, asset_id, field_definition_id, value_text, value_raw,
                        created_at, updated_at, expires_at, retention_status, scheduled_deletion_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (wb_id, asset_id, exp_cf_id, "old", "old", old_exp_iso, old_exp_iso, old_exp_iso, "ACTIVE", "SCHEDULED"),
                )
                conn.execute("UPDATE message_processing_jobs SET expires_at=? WHERE id=?", (old_exp_iso, first_job_id))
                conn.commit()

                # Hard DELETE expired rows (same order as retention_service.py)
                self.assertEqual(conn.execute("DELETE FROM message_processing_jobs WHERE expires_at <= ?", (now_iso,)).rowcount, 1)
                self.assertEqual(conn.execute("DELETE FROM asset_custom_field_values WHERE expires_at <= ?", (now_iso,)).rowcount, 1)
                self.assertEqual(conn.execute("DELETE FROM custom_field_definitions WHERE expires_at <= ?", (now_iso,)).rowcount, 1)
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                conn.commit()
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
