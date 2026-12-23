"""Phase 3.1 unit tests for AuditLogRepository and sanitize_audit_text."""

from __future__ import annotations

import datetime as dt
import unittest

from app.repositories.audit_log_repository import AuditLogRepository, sanitize_audit_text


class _FakeAuditRepo(AuditLogRepository):
    def __init__(self) -> None:
        super().__init__(pool=None)
        self.calls: list[tuple[str, tuple]] = []

    def execute_insert(self, sql: str, params=(), *, connection=None) -> int:
        self.calls.append((sql, tuple(params)))
        return len(self.calls)

    def execute(self, sql: str, params=(), *, connection=None) -> int:
        self.calls.append((sql, tuple(params)))
        return 0

    def fetch_all(self, sql: str, params=(), *, connection=None) -> list[dict]:
        self.calls.append((sql, tuple(params)))
        return []

    def fetch_one(self, sql: str, params=(), *, connection=None) -> dict | None:
        self.calls.append((sql, tuple(params)))
        return {"cnt": 3}


class TestAuditLogRepository(unittest.TestCase):
    def test_sanitize_redacts_secrets_and_otps(self) -> None:
        raw = "Failed otp=123456 password:mysecretvalue Bearer eyJabc.def.ghi token=xyz99"
        cleaned = sanitize_audit_text(raw)
        self.assertNotIn("123456", cleaned)
        self.assertNotIn("mysecretvalue", cleaned)
        self.assertNotIn("eyJabc.def.ghi", cleaned)
        self.assertNotIn("xyz99", cleaned)
        self.assertIn("[REDACTED]", cleaned)

    def test_create_log_caps_retention_at_10_days(self) -> None:
        repo = _FakeAuditRepo()
        now = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
        repo.create_log(
            actor_identity="admin@example.com",
            action="USER_LOGIN",
            target_type="user",
            target_id="7",
            action_summary="otp=654321 ok",
            retention_days=999,
            now=now,
        )
        sql, params = repo.calls[0]
        self.assertIn("INSERT INTO `audit_logs`", sql)
        self.assertNotIn("654321", params[5])
        # expires_at must be capped at now + 10 days
        self.assertEqual(params[9], dt.datetime(2026, 1, 11, 12, 0, 0))

    def test_delete_expired_uses_batched_limit(self) -> None:
        repo = _FakeAuditRepo()
        deleted = repo.delete_expired(
            reference=dt.datetime(2026, 1, 20, 0, 0, 0, tzinfo=dt.timezone.utc),
            batch_size=250,
        )
        self.assertEqual(deleted, 0)
        sql, params = repo.calls[0]
        self.assertIn("DELETE FROM `audit_logs`", sql)
        self.assertIn("LIMIT %s", sql)
        self.assertEqual(params[1], 250)


if __name__ == "__main__":
    unittest.main()
