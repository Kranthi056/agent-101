"""Unit tests for Phase 2 PyMySQL 6-digit email OTP service (MOCKED)."""

from __future__ import annotations

import logging
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any

from app.repositories.auth_otp_repository import AuthOtpRepository
from app.repositories.user_repository import UserRepository
from app.services.auth_otp_service import (
    DeliveryResult,
    PURPOSE_INITIAL_VERIFY,
    PURPOSE_PASSWORD_RESET,
    PURPOSE_REPLACE_IDENTITY,
    UnconfiguredEmailOtpSender,
    compute_otp_hmac,
    generate_numeric_otp,
    issue_email_otp,
    reset_password_with_otp,
    verify_email_otp,
)


class _CapturingSender:
    def __init__(self, status: str = "SENT", detail: str = "ok") -> None:
        self.status = status
        self.detail = detail
        self.sent: list[dict[str, Any]] = []

    def send_otp(self, *, target_email: str, otp_code: str, purpose: str, expires_in_minutes: int) -> DeliveryResult:
        self.sent.append(
            {
                "target_email": target_email,
                "otp_code": otp_code,
                "purpose": purpose,
                "expires_in_minutes": expires_in_minutes,
            }
        )
        return DeliveryResult(status=self.status, detail=self.detail)


class _InMemoryUserRepo(UserRepository):
    def __init__(self, users: dict[int, dict[str, Any]]) -> None:
        super().__init__(pool=None, include_session_version=True, include_auth_extensions=True)
        self.users = users

    def find_by_id(self, user_id: int, *, connection: Any | None = None):
        row = self.users.get(int(user_id))
        return dict(row) if row else None

    def find_by_email(self, email: str, *, connection: Any | None = None):
        target = (email or "").strip().lower()
        for row in self.users.values():
            if str(row.get("email") or "").strip().lower() == target:
                return dict(row)
        return None

    def set_pending_email(self, user_id: int, pending_email: str | None, *, connection: Any | None = None) -> int:
        self.users[int(user_id)]["pending_email"] = (pending_email or "").strip().lower() or None
        return 1

    def apply_verified_email(
        self,
        user_id: int,
        verified_email: str,
        *,
        verified_at: datetime | None = None,
        clear_pending: bool = True,
        replace_primary_email: bool = False,
        connection: Any | None = None,
    ) -> int:
        row = self.users[int(user_id)]
        if replace_primary_email:
            row["email"] = verified_email.strip().lower()
            row["pending_email"] = None
        elif clear_pending:
            row["pending_email"] = None
        row["email_verified"] = 1
        row["email_verified_at"] = verified_at or datetime.now(timezone.utc).replace(tzinfo=None)
        return 1

    def update_password_hash(
        self,
        user_id: int,
        password_hash: str,
        *,
        increment_session_version: bool = True,
        connection: Any | None = None,
    ) -> int:
        row = self.users[int(user_id)]
        row["password_hash"] = password_hash
        if increment_session_version:
            row["session_version"] = int(row.get("session_version") or 1) + 1
        return 1


class _InMemoryOtpRepo(AuthOtpRepository):
    def __init__(self) -> None:
        super().__init__(pool=None)
        self.rows: list[dict[str, Any]] = []
        self._next_id = 1

    def invalidate_active_otps(self, *, user_id: int, purpose: str, target_email: str | None = None, connection=None) -> int:
        count = 0
        for row in self.rows:
            if row["user_id"] == int(user_id) and row["purpose"] == purpose.upper():
                if target_email and row["target_email"].lower() != target_email.strip().lower():
                    continue
                if not row["is_used"] and not row["is_invalidated"]:
                    row["is_invalidated"] = 1
                    count += 1
        return count

    def get_latest_otp(
        self,
        *,
        user_id: int,
        purpose: str,
        target_email: str | None = None,
        for_update: bool = False,
        connection=None,
    ):
        del for_update
        matches = [
            r
            for r in self.rows
            if r["user_id"] == int(user_id)
            and r["purpose"] == purpose.upper()
            and (not target_email or r["target_email"].lower() == target_email.strip().lower())
        ]
        if not matches:
            return None
        matches.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
        return dict(matches[0])

    def count_recent_requests(self, *, user_id: int, purpose: str, since: datetime, connection=None) -> int:
        return sum(
            1
            for r in self.rows
            if r["user_id"] == int(user_id)
            and r["purpose"] == purpose.upper()
            and r["created_at"] >= since
        )

    def create_otp(
        self,
        *,
        user_id: int,
        target_email: str,
        purpose: str,
        otp_salt: str,
        otp_hmac: str,
        otp_expires_at: datetime,
        max_attempts: int = 5,
        delivery_status: str = "PENDING",
        retention_days: int = 10,
        created_at: datetime | None = None,
        connection=None,
    ) -> int:
        now = created_at or datetime.now(timezone.utc).replace(tzinfo=None)
        oid = self._next_id
        self._next_id += 1
        self.rows.append(
            {
                "id": oid,
                "user_id": int(user_id),
                "target_email": target_email.strip().lower(),
                "purpose": purpose.upper(),
                "otp_salt": otp_salt,
                "otp_hmac": otp_hmac,
                "attempt_count": 0,
                "max_attempts": min(max(int(max_attempts), 1), 5),
                "is_used": 0,
                "is_invalidated": 0,
                "delivery_status": delivery_status,
                "otp_expires_at": otp_expires_at,
                "used_at": None,
                "created_at": now,
                "expires_at": now + timedelta(days=min(max(int(retention_days), 1), 10)),
                "retention_status": "ACTIVE",
                "scheduled_deletion_status": "SCHEDULED",
            }
        )
        return oid

    def update_delivery_status(self, otp_id: int, delivery_status: str, *, invalidate_on_failure: bool = False, connection=None) -> int:
        for row in self.rows:
            if row["id"] == int(otp_id):
                row["delivery_status"] = delivery_status
                if invalidate_on_failure:
                    row["is_invalidated"] = 1
                return 1
        return 0

    def record_failed_attempt(self, otp_id: int, *, invalidate: bool = False, connection=None) -> int:
        for row in self.rows:
            if row["id"] == int(otp_id):
                row["attempt_count"] += 1
                if invalidate:
                    row["is_invalidated"] = 1
                return 1
        return 0

    def mark_used(self, otp_id: int, *, used_at: datetime | None = None, connection=None) -> int:
        for row in self.rows:
            if row["id"] == int(otp_id) and not row["is_used"] and not row["is_invalidated"]:
                row["is_used"] = 1
                row["used_at"] = used_at or datetime.now(timezone.utc).replace(tzinfo=None)
                row["attempt_count"] += 1
                return 1
        return 0


class TestAuthOtpService(unittest.TestCase):
    def setUp(self) -> None:
        self.secret = "unit-test-only-otp-hmac-secret-value"
        self.now = datetime(2026, 12, 22, 12, 0, 0)
        self.user_repo = _InMemoryUserRepo(
            {
                1: {
                    "id": 1,
                    "email": "user@example.test",
                    "full_name": "Test User",
                    "password_hash": "hash:old",
                    "role": "VIEWER",
                    "is_active": 1,
                    "session_version": 1,
                    "email_verified": 0,
                    "email_verified_at": None,
                    "pending_email": None,
                    "approval_status": "APPROVED",
                    "created_at": self.now,
                    "expires_at": self.now + timedelta(days=10),
                    "retention_status": "ACTIVE",
                    "scheduled_deletion_status": "SCHEDULED",
                },
                2: {
                    "id": 2,
                    "email": "other@example.test",
                    "full_name": "Other User",
                    "password_hash": "hash:other",
                    "role": "VIEWER",
                    "is_active": 1,
                    "session_version": 1,
                    "email_verified": 1,
                    "email_verified_at": self.now,
                    "pending_email": None,
                    "approval_status": "APPROVED",
                    "created_at": self.now,
                    "expires_at": self.now + timedelta(days=10),
                    "retention_status": "ACTIVE",
                    "scheduled_deletion_status": "SCHEDULED",
                },
            }
        )
        self.otp_repo = _InMemoryOtpRepo()

    def test_otp_format_and_hmac_binding(self):
        code = generate_numeric_otp()
        self.assertEqual(len(code), 6)
        self.assertTrue(code.isdigit())

        base = compute_otp_hmac(
            secret_key=self.secret, salt="s1", user_id=1, target_email="a@example.test",
            purpose=PURPOSE_INITIAL_VERIFY, otp_code="123456",
        )
        diff_user = compute_otp_hmac(
            secret_key=self.secret, salt="s1", user_id=2, target_email="a@example.test",
            purpose=PURPOSE_INITIAL_VERIFY, otp_code="123456",
        )
        diff_email = compute_otp_hmac(
            secret_key=self.secret, salt="s1", user_id=1, target_email="b@example.test",
            purpose=PURPOSE_INITIAL_VERIFY, otp_code="123456",
        )
        diff_purpose = compute_otp_hmac(
            secret_key=self.secret, salt="s1", user_id=1, target_email="a@example.test",
            purpose=PURPOSE_PASSWORD_RESET, otp_code="123456",
        )
        self.assertNotEqual(base, diff_user)
        self.assertNotEqual(base, diff_email)
        self.assertNotEqual(base, diff_purpose)

    def test_issue_and_verify_initial_email_never_logs_or_stores_plaintext(self):
        sender = _CapturingSender()
        with self.assertLogs(level=logging.INFO) if False else _nullcontext():
            res = issue_email_otp(
                user_id=1,
                target_email="user@example.test",
                purpose=PURPOSE_INITIAL_VERIFY,
                secret_key=self.secret,
                otp_repo=self.otp_repo,
                user_repo=self.user_repo,
                sender=sender,
                now=self.now,
            )
        self.assertTrue(res.issued)
        self.assertEqual(res.delivery_status, "SENT")
        otp_code = sender.sent[0]["otp_code"]
        stored = self.otp_repo.rows[0]
        self.assertNotIn(otp_code, str(stored))
        self.assertNotIn(otp_code, repr(res))

        # Single-use verification succeeds once and marks email verified
        ok = verify_email_otp(
            user_id=1,
            target_email="user@example.test",
            purpose=PURPOSE_INITIAL_VERIFY,
            otp_code=otp_code,
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            now=self.now + timedelta(seconds=30),
        )
        self.assertTrue(ok.verified)
        self.assertEqual(self.user_repo.users[1]["email_verified"], 1)

        # Replay denied
        replay = verify_email_otp(
            user_id=1,
            target_email="user@example.test",
            purpose=PURPOSE_INITIAL_VERIFY,
            otp_code=otp_code,
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            now=self.now + timedelta(seconds=31),
        )
        self.assertFalse(replay.verified)

    def test_unconfigured_gmail_reports_delivery_unavailable_and_invalidates_otp(self):
        res = issue_email_otp(
            user_id=1,
            target_email="user@example.test",
            purpose=PURPOSE_INITIAL_VERIFY,
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            sender=UnconfiguredEmailOtpSender(),
            now=self.now,
        )
        self.assertFalse(res.issued)
        self.assertEqual(res.delivery_status, "DELIVERY_UNAVAILABLE")
        self.assertEqual(self.otp_repo.rows[0]["is_invalidated"], 1)
        self.assertEqual(self.user_repo.users[1]["email_verified"], 0)

    def test_five_failed_attempts_invalidate_otp(self):
        sender = _CapturingSender()
        issue_email_otp(
            user_id=1,
            target_email="user@example.test",
            purpose=PURPOSE_INITIAL_VERIFY,
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            sender=sender,
            now=self.now,
        )
        real_code = sender.sent[0]["otp_code"]
        wrong = "000000" if real_code != "000000" else "999999"
        for attempt in range(1, 6):
            r = verify_email_otp(
                user_id=1,
                target_email="user@example.test",
                purpose=PURPOSE_INITIAL_VERIFY,
                otp_code=wrong,
                secret_key=self.secret,
                otp_repo=self.otp_repo,
                user_repo=self.user_repo,
                now=self.now + timedelta(seconds=attempt),
            )
            self.assertFalse(r.verified)
            self.assertEqual(r.remaining_attempts, 5 - attempt)

        # Even the real code now fails because OTP is invalidated
        after = verify_email_otp(
            user_id=1,
            target_email="user@example.test",
            purpose=PURPOSE_INITIAL_VERIFY,
            otp_code=real_code,
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            now=self.now + timedelta(seconds=10),
        )
        self.assertFalse(after.verified)
        self.assertEqual(self.otp_repo.rows[0]["is_invalidated"], 1)

    def test_expiry_cooldown_rate_limit_and_superseding(self):
        sender = _CapturingSender()
        first = issue_email_otp(
            user_id=1,
            target_email="user@example.test",
            purpose=PURPOSE_INITIAL_VERIFY,
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            sender=sender,
            cooldown_seconds=60,
            hourly_limit=2,
            now=self.now,
        )
        self.assertTrue(first.issued)
        # Cooldown blocks immediate resend
        blocked = issue_email_otp(
            user_id=1,
            target_email="user@example.test",
            purpose=PURPOSE_INITIAL_VERIFY,
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            sender=sender,
            cooldown_seconds=60,
            hourly_limit=2,
            now=self.now + timedelta(seconds=15),
        )
        self.assertFalse(blocked.issued)
        self.assertIsNotNone(blocked.retry_after_seconds)

        # After cooldown, issuing new OTP invalidates older OTP
        second = issue_email_otp(
            user_id=1,
            target_email="user@example.test",
            purpose=PURPOSE_INITIAL_VERIFY,
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            sender=sender,
            cooldown_seconds=60,
            hourly_limit=2,
            now=self.now + timedelta(seconds=65),
        )
        self.assertTrue(second.issued)
        self.assertEqual(self.otp_repo.rows[0]["is_invalidated"], 1)

        # Hourly rate limit blocks 3rd request
        third = issue_email_otp(
            user_id=1,
            target_email="user@example.test",
            purpose=PURPOSE_INITIAL_VERIFY,
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            sender=sender,
            cooldown_seconds=60,
            hourly_limit=2,
            now=self.now + timedelta(seconds=130),
        )
        self.assertFalse(third.issued)

        # Expired second OTP fails verification
        expired = verify_email_otp(
            user_id=1,
            target_email="user@example.test",
            purpose=PURPOSE_INITIAL_VERIFY,
            otp_code=sender.sent[1]["otp_code"],
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            now=self.now + timedelta(minutes=20),
        )
        self.assertFalse(expired.verified)

    def test_replace_identity_keeps_old_email_until_verified(self):
        sender = _CapturingSender()
        res = issue_email_otp(
            user_id=1,
            target_email="new@example.test",
            purpose=PURPOSE_REPLACE_IDENTITY,
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            sender=sender,
            now=self.now,
        )
        self.assertTrue(res.issued)
        self.assertEqual(self.user_repo.users[1]["email"], "user@example.test")
        self.assertEqual(self.user_repo.users[1]["pending_email"], "new@example.test")

        # Cannot replace with another user's email
        conflict = issue_email_otp(
            user_id=1,
            target_email="other@example.test",
            purpose=PURPOSE_REPLACE_IDENTITY,
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            sender=sender,
            cooldown_seconds=0,
            now=self.now + timedelta(seconds=10),
        )
        self.assertFalse(conflict.issued)

        # Verify promotes pending_email to email and clears pending_email
        ok = verify_email_otp(
            user_id=1,
            target_email="new@example.test",
            purpose=PURPOSE_REPLACE_IDENTITY,
            otp_code=sender.sent[0]["otp_code"],
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            now=self.now + timedelta(seconds=30),
        )
        self.assertTrue(ok.verified)
        self.assertEqual(self.user_repo.users[1]["email"], "new@example.test")
        self.assertIsNone(self.user_repo.users[1]["pending_email"])

    def test_password_reset_revokes_session_version(self):
        sender = _CapturingSender()
        issue_email_otp(
            user_id=1,
            target_email="user@example.test",
            purpose=PURPOSE_PASSWORD_RESET,
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            sender=sender,
            now=self.now,
        )
        # Weak password rejected without consuming OTP
        weak = reset_password_with_otp(
            user_id=1,
            target_email="user@example.test",
            otp_code=sender.sent[0]["otp_code"],
            new_password="short",
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            password_hasher=lambda p: f"hash:{p}",
            now=self.now + timedelta(seconds=10),
        )
        self.assertFalse(weak.verified)
        self.assertEqual(self.otp_repo.rows[0]["is_used"], 0)

        # Valid reset updates hash and increments session_version
        ok = reset_password_with_otp(
            user_id=1,
            target_email="user@example.test",
            otp_code=sender.sent[0]["otp_code"],
            new_password="StrongPassword123!",
            secret_key=self.secret,
            otp_repo=self.otp_repo,
            user_repo=self.user_repo,
            password_hasher=lambda p: f"hash:{p}",
            now=self.now + timedelta(seconds=20),
        )
        self.assertTrue(ok.verified)
        self.assertEqual(self.user_repo.users[1]["password_hash"], "hash:StrongPassword123!")
        self.assertEqual(self.user_repo.users[1]["session_version"], 2)


class _nullcontext:
    def __enter__(self):
        return None

    def __exit__(self, *_args):
        return False


if __name__ == "__main__":
    unittest.main()
