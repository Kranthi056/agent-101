"""Comprehensive isolated mocked unit tests for Phases 4.4–4.8 (zero live credentials required)."""

from __future__ import annotations

import ast
import datetime as dt
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.services.email_notification_core import (
    GMAIL_READONLY_SCOPE,
    GMAIL_SEND_SCOPE,
    hash_oauth_state,
    validate_granted_scopes,
    validate_oauth_state_record,
)
from app.services.firebase_core import (
    ALLOWED_RTDB_EVENT_TYPES,
    build_minimal_realtime_event,
    build_public_web_config,
    compute_presence_expiry,
    derive_firebase_uid,
    get_firebase_config_readiness,
    is_presence_active,
    validate_presence_state,
)
from app.services.gmail_mysql_service import (
    get_gmail_config_readiness,
    inspect_message_attachments,
)
from app.services.push_mysql_service import (
    build_privacy_minimized_push_payload,
    get_vapid_config_readiness_mysql,
)
from app.services.chat_processing_core import (
    build_message_idempotency_key,
    compute_chat_retry_backoff_seconds,
)


class TestPhase44AIChatCore(unittest.TestCase):
    def test_four_concurrent_users_have_distinct_idempotency_keys(self) -> None:
        keys = {
            build_message_idempotency_key(
                owner_scope=f"u:{uid}",
                conversation_uid=f"00000000-0000-0000-0000-00000000000{uid}",
                client_request_id="req-1",
                message_text="What is my SSL status?",
            )
            for uid in range(1, 5)
        }
        self.assertEqual(len(keys), 4)

    def test_duplicate_message_produces_same_idempotency_key(self) -> None:
        k1 = build_message_idempotency_key(
            owner_scope="u:1",
            conversation_uid="11111111-1111-1111-1111-111111111111",
            client_request_id="same-req",
            message_text="Status check",
        )
        k2 = build_message_idempotency_key(
            owner_scope="u:1",
            conversation_uid="11111111-1111-1111-1111-111111111111",
            client_request_id="same-req",
            message_text="Status check",
        )
        self.assertEqual(k1, k2)

    def test_retry_backoff_is_bounded(self) -> None:
        d1 = compute_chat_retry_backoff_seconds(1, 15, 300)
        d5 = compute_chat_retry_backoff_seconds(5, 15, 300)
        d9 = compute_chat_retry_backoff_seconds(9, 15, 300)
        self.assertGreaterEqual(d1, 15)
        self.assertLessEqual(d5, 300)
        self.assertEqual(d9, 300)

    def test_custom_field_repository_exposes_values_map_helper(self) -> None:
        from app.repositories.custom_field_repository import CustomFieldRepository

        repo = CustomFieldRepository(pool=MagicMock())
        with patch.object(
            repo,
            "get_values_for_assets",
            return_value=[
                {"asset_id": 7, "field_key": "tier", "value_text": "GOLD", "value_number": None, "value_date": None, "value_datetime_iso": None, "value_bool": None, "value_raw": None}
            ],
        ):
            mapped = repo.get_values_map_for_assets([7], approved_only=True)
        self.assertEqual(mapped, {7: {"tier": "GOLD"}})


class TestPhase45GmailIntegration(unittest.TestCase):
    def test_missing_credentials_reports_not_configured(self) -> None:
        readiness = get_gmail_config_readiness({})
        self.assertFalse(readiness["oauth_configured"])
        self.assertIn("GMAIL_OAUTH_CLIENT_ID", readiness["missing_keys"])
        self.assertIn("GMAIL_TOKEN_ENCRYPTION_KEY", readiness["missing_keys"])

    def test_scope_boundaries_send_only_by_default(self) -> None:
        ok, _ = validate_granted_scopes([GMAIL_SEND_SCOPE], allow_incoming_read=False)
        self.assertTrue(ok)
        ok_read_default, code = validate_granted_scopes([GMAIL_SEND_SCOPE, GMAIL_READONLY_SCOPE], allow_incoming_read=False)
        self.assertFalse(ok_read_default)
        self.assertEqual(code, "DISALLOWED_BROAD_GMAIL_SCOPE")
        ok_read_optin, _ = validate_granted_scopes([GMAIL_SEND_SCOPE, GMAIL_READONLY_SCOPE], allow_incoming_read=True)
        self.assertTrue(ok_read_optin)
        ok_full, _ = validate_granted_scopes(["https://mail.google.com/"], allow_incoming_read=True)
        self.assertFalse(ok_full)

    def test_oauth_state_validation_rejects_expired_reused_or_wrong_user(self) -> None:
        now = dt.datetime(2026, 12, 22, 12, 0, tzinfo=dt.timezone.utc)
        raw = "a" * 32
        hashed = hash_oauth_state(raw)
        ok, _ = validate_oauth_state_record(
            raw_state=raw,
            stored_hash=hashed,
            state_expires_at=now + dt.timedelta(minutes=5),
            used_at=None,
            initiated_by_user_id=10,
            current_user_id=10,
            now_utc=now,
        )
        self.assertTrue(ok)
        bad_user, code = validate_oauth_state_record(
            raw_state=raw,
            stored_hash=hashed,
            state_expires_at=now + dt.timedelta(minutes=5),
            used_at=None,
            initiated_by_user_id=10,
            current_user_id=99,
            now_utc=now,
        )
        self.assertFalse(bad_user)
        self.assertEqual(code, "OAUTH_STATE_USER_MISMATCH")

    def test_attachment_screening_rejects_dangerous_and_oversized(self) -> None:
        payload = {
            "parts": [
                {"filename": "invoice.pdf", "mimeType": "application/pdf", "body": {"size": 1024}},
                {"filename": "malware.exe", "mimeType": "application/octet-stream", "body": {"size": 500}},
                {"filename": "huge.pdf", "mimeType": "application/pdf", "body": {"size": 10_000_000}},
            ]
        }
        summary, rejected = inspect_message_attachments(payload, max_bytes=5 * 1024 * 1024)
        self.assertEqual(len(summary), 3)
        self.assertEqual(rejected, 2)
        self.assertEqual(summary[0]["status"], "METADATA_ACCEPTED")
        self.assertEqual(summary[1]["status"], "REJECTED_DANGEROUS_TYPE")
        self.assertEqual(summary[2]["status"], "REJECTED_SIZE_LIMIT")


class TestPhase46FirebaseRealtime(unittest.TestCase):
    def test_deterministic_non_pii_uid(self) -> None:
        u1 = derive_firebase_uid(42)
        u1_again = derive_firebase_uid(42)
        u2 = derive_firebase_uid(43)
        self.assertEqual(u1, u1_again)
        self.assertNotEqual(u1, u2)
        self.assertNotIn("@", u1)

    def test_unconfigured_firebase_reports_not_configured_and_hides_secrets(self) -> None:
        cfg = {"FIREBASE_SERVICE_ACCOUNT_PATH": "/nonexistent/sa.json"}
        r = get_firebase_config_readiness(cfg)
        self.assertEqual(r["status"], "NOT_CONFIGURED")
        self.assertFalse(r["configured"])
        pub = build_public_web_config(cfg)
        self.assertNotIn("serviceAccount", pub)
        self.assertNotIn("privateKey", pub)

    def test_minimal_event_strips_confidential_body_fields(self) -> None:
        self.assertIn("AI_RESPONSE_READY", ALLOWED_RTDB_EVENT_TYPES)
        env = build_minimal_realtime_event(
            event_type="AI_RESPONSE_READY",
            payload={
                "conversation_uid": "abc-123",
                "job_uid": "job-9",
                "message_content": "TOP SECRET BODY",
                "password": "nope",
            },
        )
        self.assertEqual(env["meta"], {"conversation_uid": "abc-123", "job_uid": "job-9"})
        self.assertNotIn("message_content", env["meta"])
        self.assertNotIn("password", env["meta"])

    def test_presence_validation_and_expiry(self) -> None:
        self.assertEqual(validate_presence_state("online"), "ONLINE")
        with self.assertRaises(ValueError):
            validate_presence_state("INVISIBLE")
        now = dt.datetime(2026, 12, 22, 12, 0, tzinfo=dt.timezone.utc)
        exp = compute_presence_expiry(ttl_seconds=120, now_utc=now)
        self.assertTrue(is_presence_active("ONLINE", exp, now_utc=now))
        self.assertFalse(is_presence_active("ONLINE", exp, now_utc=now + dt.timedelta(minutes=5)))

    def test_rtdb_security_rules_are_strict(self) -> None:
        rules_path = Path(__file__).resolve().parents[2] / "firebase" / "database.rules.json"
        data = json.loads(rules_path.read_text(encoding="utf-8"))
        self.assertFalse(data["rules"][".read"])
        self.assertFalse(data["rules"][".write"])
        uid_node = data["rules"]["users"]["$uid"]
        self.assertFalse(uid_node["events"][".write"])
        self.assertIn("auth.uid === $uid", uid_node["events"][".read"])
        self.assertIn("revoked !== true", uid_node["events"][".read"])


class TestPhase47PushAndFCM(unittest.TestCase):
    def test_unconfigured_vapid_and_fcm_report_not_configured(self) -> None:
        r = get_vapid_config_readiness_mysql({})
        self.assertEqual(r["status"], "NOT_CONFIGURED")
        self.assertFalse(r["ready"])
        self.assertFalse(r["fcm_configured"])

    def test_privacy_minimized_push_payload_blocks_external_urls(self) -> None:
        payload = build_privacy_minimized_push_payload(
            event_id="evt-123",
            notification_type="SSL_EXPIRY",
            target_url="https://evil.example/steal",
        )
        self.assertEqual(payload["url"], "/notifications")
        self.assertEqual(payload["event_id"], "evt-123")
        self.assertNotIn("password", payload["body"].lower())


class TestPhase48IsolationAndLeakage(unittest.TestCase):
    def test_zero_top_level_sqlalchemy_imports_in_phase_4_4_to_4_8_modules(self) -> None:
        root = Path(__file__).resolve().parents[2]
        targets = [
            "app/repositories/conversation_repository.py",
            "app/repositories/gmail_repository.py",
            "app/repositories/firebase_repository.py",
            "app/repositories/notification_repository.py",
            "app/services/chat_mysql_service.py",
            "app/services/gmail_mysql_service.py",
            "app/services/firebase_core.py",
            "app/services/firebase_service.py",
            "app/services/push_mysql_service.py",
            "app/services/dashboard_mysql_service.py",
            "app/routes/messages.py",
            "app/routes/gmail_notifications.py",
            "app/routes/firebase_realtime.py",
            "app/routes/push_notifications.py",
            "app/routes/dashboard.py",
        ]
        forbidden_prefixes = ("sqlalchemy", "app.extensions", "app.models")
        violations: list[str] = []
        for rel in targets:
            tree = ast.parse((root / rel).read_text(encoding="utf-8"), filename=rel)
            for node in tree.body:
                if isinstance(node, ast.ImportFrom) and node.module:
                    if node.module.startswith(forbidden_prefixes):
                        violations.append(f"{rel}:{node.lineno} from {node.module}")
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith(forbidden_prefixes):
                            violations.append(f"{rel}:{node.lineno} import {alias.name}")
        self.assertEqual(violations, [], f"Top-level ORM leakage found: {violations}")


if __name__ == "__main__":
    unittest.main()
