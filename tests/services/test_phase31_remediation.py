"""Phase 3.1 regression tests for OTP integrity, workbook export parity, and config hardening."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
import unittest

from app.services.auth_otp_service import (
    DeliveryResult,
    PURPOSE_INITIAL_VERIFY,
    PURPOSE_PASSWORD_RESET,
    PURPOSE_REPLACE_IDENTITY,
    issue_email_otp,
    reset_password_with_otp,
    verify_email_otp,
)
from app.services.workbook_mysql_service import _asset_to_export_row, _compare_val
from database.config import MySQLConfig, get_database_backend, get_missing_mysql_env_vars
from database.exceptions import DatabaseConfigurationError
from database.health import check_database_health


class _FakeConn:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return self

    def execute(self, _sql, _params=()):
        pass

    def fetchone(self):
        return None

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        pass


class _FakePool:
    def __init__(self) -> None:
        self.conn = _FakeConn()

    def acquire(self):
        return self.conn


class _FakeOtpRepo:
    def __init__(self, pool=None) -> None:
        self.pool = pool
        self.rows: dict[int, dict] = {}
        self.next_id = 1
        self.consumed: list[int] = []

    def get_latest_otp(self, *, user_id, purpose, target_email=None, for_update=False, connection=None):
        matches = [
            r
            for r in self.rows.values()
            if r["user_id"] == user_id
            and r["purpose"] == purpose
            and (target_email is None or r["target_email"] == target_email)
        ]
        return matches[-1] if matches else None

    def count_recent_requests(self, *, user_id, purpose, since, connection=None):
        return 0

    def invalidate_active_otps(self, *, user_id, purpose, connection=None):
        for r in self.rows.values():
            if r["user_id"] == user_id and r["purpose"] == purpose:
                r["is_invalidated"] = True

    def create_otp(self, **kwargs) -> int:
        oid = self.next_id
        self.next_id += 1
        self.rows[oid] = {
            "id": oid,
            **kwargs,
            "attempt_count": 0,
            "is_used": False,
            "is_invalidated": False,
            "retention_status": "ACTIVE",
            "expires_at": kwargs["created_at"] + dt.timedelta(days=10),
        }
        return oid

    def update_delivery_status(self, otp_id, status, invalidate_on_failure=True, connection=None):
        self.rows[otp_id]["delivery_status"] = status
        if status != "SENT" and invalidate_on_failure:
            self.rows[otp_id]["is_invalidated"] = True

    def mark_used(self, otp_id, used_at, connection=None):
        self.rows[otp_id]["is_used"] = True
        self.consumed.append(otp_id)
        return 1

    def record_failed_attempt(self, otp_id, invalidate=False, connection=None):
        self.rows[otp_id]["attempt_count"] += 1
        if invalidate:
            self.rows[otp_id]["is_invalidated"] = True


class _FakeUserRepo:
    def __init__(self, *, include_auth_extensions: bool = True, fail_update_rows: int | None = None):
        self._include_auth_extensions = include_auth_extensions
        self._include_session_version = True
        self.fail_update_rows = fail_update_rows
        self.user = {
            "id": 1,
            "email": "user@example.com",
            "pending_email": None,
            "email_verified": False,
        }
        self.pending_email_calls: list[str | None] = []

    def find_by_id(self, user_id, connection=None):
        return self.user if user_id == 1 else None

    def find_by_email(self, email, connection=None):
        return self.user if email == self.user["email"] else None

    def set_pending_email(self, user_id, pending_email, connection=None):
        self.pending_email_calls.append(pending_email)
        self.user["pending_email"] = pending_email
        return 1

    def apply_verified_email(self, user_id, email, verified_at, replace_primary_email=False, connection=None):
        if self.fail_update_rows is not None:
            return self.fail_update_rows
        if replace_primary_email:
            self.user["email"] = email
        self.user["email_verified"] = True
        self.user["pending_email"] = None
        return 1

    def update_password_hash(self, user_id, pw_hash, increment_session_version=True, connection=None):
        if self.fail_update_rows is not None:
            return self.fail_update_rows
        self.user["password_hash"] = pw_hash
        return 1


class _FailingSender:
    def send_otp(self, **_kwargs):
        return DeliveryResult(status="DELIVERY_UNAVAILABLE", detail="No Gmail OAuth")


class _CapturingSender:
    def __init__(self) -> None:
        self.last_code: str | None = None

    def send_otp(self, **kwargs):
        self.last_code = kwargs["otp_code"]
        return DeliveryResult(status="SENT", detail="ok")


class TestPhase31Remediation(unittest.TestCase):
    def test_otp_verify_fails_closed_when_auth_extensions_disabled(self) -> None:
        pool = _FakePool()
        otp_repo = _FakeOtpRepo(pool=pool)
        user_repo = _FakeUserRepo(include_auth_extensions=False)
        res = verify_email_otp(
            user_id=1,
            target_email="user@example.com",
            purpose=PURPOSE_INITIAL_VERIFY,
            otp_code="123456",
            secret_key="test-secret",
            otp_repo=otp_repo,
            user_repo=user_repo,
            pool=pool,
        )
        self.assertFalse(res.verified)
        self.assertEqual(res.code, "FEATURE_DISABLED")
        self.assertEqual(otp_repo.consumed, [])

    def test_failed_replace_delivery_clears_pending_email(self) -> None:
        pool = _FakePool()
        otp_repo = _FakeOtpRepo(pool=pool)
        user_repo = _FakeUserRepo(include_auth_extensions=True)
        res = issue_email_otp(
            user_id=1,
            target_email="new@example.com",
            purpose=PURPOSE_REPLACE_IDENTITY,
            secret_key="test-secret",
            otp_repo=otp_repo,
            user_repo=user_repo,
            sender=_FailingSender(),
            pool=pool,
        )
        self.assertFalse(res.issued)
        self.assertEqual(res.delivery_status, "DELIVERY_UNAVAILABLE")
        self.assertIsNone(user_repo.user["pending_email"])

    def test_verify_rolls_back_when_user_update_affects_zero_rows(self) -> None:
        pool = _FakePool()
        otp_repo = _FakeOtpRepo(pool=pool)
        user_repo = _FakeUserRepo(include_auth_extensions=True, fail_update_rows=0)
        sender = _CapturingSender()
        now = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
        issue_res = issue_email_otp(
            user_id=1,
            target_email="user@example.com",
            purpose=PURPOSE_INITIAL_VERIFY,
            secret_key="test-secret",
            otp_repo=otp_repo,
            user_repo=user_repo,
            sender=sender,
            pool=pool,
            now=now,
        )
        self.assertTrue(issue_res.issued)
        res = verify_email_otp(
            user_id=1,
            target_email="user@example.com",
            purpose=PURPOSE_INITIAL_VERIFY,
            otp_code=sender.last_code or "",
            secret_key="test-secret",
            otp_repo=otp_repo,
            user_repo=user_repo,
            pool=pool,
            now=now + dt.timedelta(seconds=5),
        )
        self.assertFalse(res.verified)
        self.assertEqual(res.code, "USER_UPDATE_FAILED")
        self.assertGreaterEqual(pool.conn.rollbacks, 1)

    def test_password_reset_rolls_back_when_user_update_fails(self) -> None:
        pool = _FakePool()
        otp_repo = _FakeOtpRepo(pool=pool)
        user_repo = _FakeUserRepo(include_auth_extensions=True, fail_update_rows=0)
        sender = _CapturingSender()
        now = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
        issue_email_otp(
            user_id=1,
            target_email="user@example.com",
            purpose=PURPOSE_PASSWORD_RESET,
            secret_key="test-secret",
            otp_repo=otp_repo,
            user_repo=user_repo,
            sender=sender,
            pool=pool,
            now=now,
        )
        res = reset_password_with_otp(
            user_id=1,
            target_email="user@example.com",
            otp_code=sender.last_code or "",
            new_password="StrongPassword!123",
            secret_key="test-secret",
            otp_repo=otp_repo,
            user_repo=user_repo,
            pool=pool,
            password_hasher=lambda pw: f"hashed:{pw}",
            now=now + dt.timedelta(seconds=5),
        )
        self.assertFalse(res.verified)
        self.assertEqual(res.code, "USER_UPDATE_FAILED")
        self.assertGreaterEqual(pool.conn.rollbacks, 1)

    def test_workbook_export_row_parity(self) -> None:
        asset = {
            "id": 10,
            "asset_id": "AST-002",
            "parent_domain_id": 5,
            "original_domain_purchase_date": dt.date(2023, 1, 10),
            "domain_purchase_date": dt.date(2025, 1, 10),
            "domain_expiry_date": dt.date(2027, 5, 1),
            "ssl_expiry_date": dt.date(2027, 5, 1),
            "domain_renewal_in_progress": True,
            "ssl_renewal_in_progress": False,
            "domain_or_subdomain": "app.example.com",
            "monitoring_enabled": True,
        }
        row = _asset_to_export_row(asset, {}, parent_code_by_pk={5: "AST-001"}, threshold_days=15)
        self.assertEqual(row["Parent Domain ID"], "AST-001")
        self.assertEqual(row["Domain Purchase Date"], "2023-01-10")
        self.assertEqual(row["Domain Renewal Status"], "RENEWAL_PROGRESS")

    def test_compare_val_normalizes_decimal_and_whitespace(self) -> None:
        self.assertEqual(_compare_val(Decimal("120.00")), _compare_val(120))
        self.assertEqual(_compare_val("  example.com  "), "example.com")
        self.assertIs(_compare_val(True), True)
        self.assertIs(type(_compare_val(True)), bool)

    def test_config_db_backend_alias_and_missing_vars(self) -> None:
        self.assertEqual(get_database_backend({"DB_BACKEND": "mysql"}), "mysql")
        self.assertEqual(
            get_missing_mysql_env_vars({"DATABASE_BACKEND": "mysql"}),
            ["MYSQL_HOST", "MYSQL_DATABASE", "MYSQL_USER"],
        )
        with self.assertRaises(DatabaseConfigurationError) as ctx:
            MySQLConfig.from_env({"DATABASE_BACKEND": "mysql"})
        self.assertIn("MYSQL_HOST", str(ctx.exception))
        self.assertIn("MYSQL_DATABASE", str(ctx.exception))
        self.assertIn("MYSQL_USER", str(ctx.exception))

    def test_health_reports_5_states_without_foundation_only(self) -> None:
        health = check_database_health(env={"DATABASE_BACKEND": "mysql"})
        self.assertNotEqual(health.get("mode"), "foundation_only")
        self.assertIn("states", health)
        self.assertTrue(health["states"]["code_imported"])
        self.assertFalse(health["states"]["config_validated"])
        self.assertFalse(health["states"]["mysql_connected"])


if __name__ == "__main__":
    unittest.main()
