"""Unit tests for Phase 2 PyMySQL authentication & lifecycle service (MOCKED)."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from typing import Any

from app.repositories.user_repository import UserRepository
from app.security.auth_user import AuthUser
from app.services.auth_mysql_service import (
    approve_user_account_mysql,
    authenticate_user_mysql,
    bootstrap_first_admin_mysql,
    deactivate_user_mysql,
    load_auth_user_from_mysql,
    logout_and_revoke_mysql,
    register_ordinary_user_mysql,
)


class _MemoryUserRepo(UserRepository):
    def __init__(self) -> None:
        super().__init__(pool=None, include_session_version=True, include_auth_extensions=True)
        self.rows: dict[int, dict[str, Any]] = {}
        self._next_id = 1

    def find_by_id(self, user_id: int, *, connection=None):
        row = self.rows.get(int(user_id))
        return dict(row) if row else None

    def find_by_email(self, email: str, *, connection=None):
        target = (email or "").strip().lower()
        for row in self.rows.values():
            if row["email"].lower() == target:
                return dict(row)
        return None

    def has_valid_admin(self, *, now=None, connection=None) -> bool:
        ts = now or datetime.now(timezone.utc).replace(tzinfo=None)
        return any(
            r["role"] in ("SUPER_ADMIN", "ADMIN")
            and r["is_active"] == 1
            and r["retention_status"] == "ACTIVE"
            and r["expires_at"] > ts
            for r in self.rows.values()
        )

    def create_user(
        self,
        *,
        email: str,
        password_hash: str,
        full_name: str = "Administrator",
        role: str = "VIEWER",
        username: str | None = None,
        is_active: bool = True,
        retention_days: int = 10,
        created_at: datetime | None = None,
        expires_at: datetime | None = None,
        session_version: int = 1,
        email_verified: bool = False,
        approval_status: str = "APPROVED",
        connection=None,
    ) -> int:
        uid = self._next_id
        self._next_id += 1
        now = created_at or datetime.now(timezone.utc).replace(tzinfo=None)
        self.rows[uid] = {
            "id": uid,
            "username": username,
            "email": email.strip().lower(),
            "full_name": full_name,
            "password_hash": password_hash,
            "role": role,
            "is_active": 1 if is_active else 0,
            "session_version": session_version,
            "created_at": now,
            "expires_at": expires_at or (now + timedelta(days=min(max(retention_days, 1), 10))),
            "retention_status": "ACTIVE",
            "scheduled_deletion_status": "SCHEDULED",
            "last_login_at": None,
            "email_verified": 1 if email_verified else 0,
            "email_verified_at": None,
            "pending_email": None,
            "approval_status": approval_status,
        }
        return uid

    def update_auth_fields(self, user_id: int, updates: dict[str, Any], *, connection=None) -> int:
        row = self.rows[int(user_id)]
        for k, v in updates.items():
            row[k] = (1 if v else 0) if k in ("is_active", "email_verified") else v
        return 1

    def set_approval_status(self, user_id: int, approval_status: str, *, is_active=None, connection=None) -> int:
        row = self.rows[int(user_id)]
        row["approval_status"] = approval_status
        if is_active is not None:
            row["is_active"] = 1 if is_active else 0
        return 1

    def deactivate_user(self, user_id: int, *, connection=None) -> int:
        row = self.rows[int(user_id)]
        row["is_active"] = 0
        row["session_version"] += 1
        return 1

    def increment_session_version(self, user_id: int, *, connection=None) -> int:
        self.rows[int(user_id)]["session_version"] += 1
        return 1


def _fake_hash(password: str) -> str:
    return f"fakehash:{password}"


def _fake_verify(pw_hash: str, password: str) -> bool:
    return pw_hash == f"fakehash:{password}"


class TestAuthMySQLService(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 22, 12, 0, 0)
        self.repo = _MemoryUserRepo()

    def test_bootstrap_locks_after_first_admin_and_checks_setup_token(self):
        # Bad setup token rejected
        user, err = bootstrap_first_admin_mysql(
            "admin@example.test", "Root Admin", "StrongPass123!",
            repo=self.repo, setup_token="wrong", configured_setup_token="expected",
            password_hasher=_fake_hash, now=self.now,
        )
        self.assertIsNone(user)
        self.assertIn("token", err.lower())

        # Valid bootstrap succeeds
        admin, err = bootstrap_first_admin_mysql(
            "admin@example.test", "Root Admin", "StrongPass123!",
            repo=self.repo, setup_token="expected", configured_setup_token="expected",
            password_hasher=_fake_hash, now=self.now,
        )
        self.assertIsNone(err)
        self.assertEqual(admin.role, "SUPER_ADMIN")
        self.assertFalse(hasattr(admin, "password_hash"))

        # Second bootstrap locked
        second, err2 = bootstrap_first_admin_mysql(
            "admin2@example.test", "Second", "StrongPass123!",
            repo=self.repo, password_hasher=_fake_hash, now=self.now,
        )
        self.assertIsNone(second)
        self.assertIn("locked", err2.lower())

    def test_ordinary_registration_blocks_self_assigned_admin_and_requires_approval(self):
        denied, err = register_ordinary_user_mysql(
            "attacker@example.test", "Mallory", "StrongPass123!",
            requested_role="SUPER_ADMIN", repo=self.repo, password_hasher=_fake_hash, now=self.now,
        )
        self.assertIsNone(denied)
        self.assertIn("privileged", err.lower())

        user, err = register_ordinary_user_mysql(
            "alice@example.test", "Alice", "StrongPass123!",
            repo=self.repo, password_hasher=_fake_hash, now=self.now,
        )
        self.assertIsNone(err)
        self.assertEqual(user.role, "VIEWER")
        raw = self.repo.rows[user.id]
        self.assertEqual(raw["approval_status"], "PENDING_APPROVAL")
        self.assertEqual(raw["is_active"], 0)
        self.assertEqual(raw["email_verified"], 0)

        # Duplicate email rejected
        dup, err_dup = register_ordinary_user_mysql(
            "ALICE@example.test", "Alice Two", "StrongPass123!",
            repo=self.repo, password_hasher=_fake_hash, now=self.now,
        )
        self.assertIsNone(dup)
        self.assertIn("already exists", err_dup.lower())

        # Pending user cannot log in
        self.assertIsNone(
            authenticate_user_mysql(
                "alice@example.test", "StrongPass123!",
                repo=self.repo, password_verifier=_fake_verify, now=self.now,
            )
        )

    def test_admin_approval_login_logout_and_deactivation_revoke_sessions(self):
        admin, _ = bootstrap_first_admin_mysql(
            "admin@example.test", "Root", "StrongPass123!",
            repo=self.repo, password_hasher=_fake_hash, now=self.now,
        )
        pending, _ = register_ordinary_user_mysql(
            "bob@example.test", "Bob", "StrongPass123!",
            repo=self.repo, password_hasher=_fake_hash, now=self.now,
        )

        # Non-admin cannot approve
        fake_viewer = AuthUser.from_row({**self.repo.rows[pending.id], "is_active": 1})
        res_denied, _ = approve_user_account_mysql(fake_viewer, pending.id, repo=self.repo)
        self.assertIsNone(res_denied)

        # Admin approves as VERIFIER
        approved, err = approve_user_account_mysql(admin, pending.id, assigned_role="VERIFIER", repo=self.repo)
        self.assertIsNone(err)
        self.assertEqual(approved.role, "VERIFIER")

        # Login succeeds
        logged_in = authenticate_user_mysql(
            "bob@example.test", "StrongPass123!",
            repo=self.repo, password_verifier=_fake_verify, now=self.now,
        )
        self.assertIsNotNone(logged_in)
        sv_before = logged_in.session_version

        # Missing session_version claim fails closed
        self.assertIsNone(load_auth_user_from_mysql(logged_in.id, repo=self.repo, expected_session_version=None, now=self.now))

        # Matching claim succeeds
        self.assertIsNotNone(
            load_auth_user_from_mysql(logged_in.id, repo=self.repo, expected_session_version=sv_before, now=self.now)
        )

        # Logout revokes session_version
        self.assertTrue(logout_and_revoke_mysql(logged_in.id, repo=self.repo))
        self.assertIsNone(
            load_auth_user_from_mysql(logged_in.id, repo=self.repo, expected_session_version=sv_before, now=self.now)
        )

        # Deactivation denies login & requires admin (and blocks self-deactivation)
        self_ok, _ = deactivate_user_mysql(admin, admin.id, repo=self.repo)
        self.assertFalse(self_ok)
        ok, _ = deactivate_user_mysql(admin, pending.id, repo=self.repo)
        self.assertTrue(ok)
        self.assertIsNone(
            authenticate_user_mysql(
                "bob@example.test", "StrongPass123!",
                repo=self.repo, password_verifier=_fake_verify, now=self.now,
            )
        )


if __name__ == "__main__":
    unittest.main()
