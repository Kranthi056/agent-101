"""Unit tests for SQLAlchemy-free Flask-Login AuthUser security invariants."""

from __future__ import annotations

import pickle
import unittest
from datetime import datetime, timedelta, timezone

from app.security.auth_user import AuthUser


def _base_row(**overrides):
    now = datetime.now(timezone.utc)
    row = {
        "id": 42,
        "username": "ops",
        "email": "ops@example.test",
        "full_name": "Ops Lead",
        "password_hash": "scrypt:must-never-be-kept",
        "role": "VERIFIER",
        "is_active": 1,
        "session_version": 2,
        "created_at": now - timedelta(days=1),
        "expires_at": now + timedelta(days=9),
        "retention_status": "ACTIVE",
        "scheduled_deletion_status": "SCHEDULED",
        "last_login_at": now,
    }
    row.update(overrides)
    return row


class TestAuthUser(unittest.TestCase):
    def test_valid_user_interface_and_no_password_hash(self):
        user = AuthUser.from_row(_base_row(), expected_session_version=2)
        self.assertIsNotNone(user)
        self.assertEqual(user.get_id(), "42")
        self.assertTrue(user.is_active)
        self.assertTrue(user.is_authenticated)
        self.assertFalse(user.is_anonymous)
        self.assertFalse(user.is_admin)
        self.assertTrue(user.has_permission("SUBMIT_UPDATE"))
        self.assertFalse(user.has_permission("APPROVE_UPDATES"))
        self.assertNotIn("password_hash", user.to_dict())
        self.assertNotIn("scrypt:must-never-be-kept", repr(user))
        self.assertEqual(user.to_session_payload(), {"user_id": 42, "session_version": 2})

    def test_inactive_account_rejected(self):
        user = AuthUser.from_row(_base_row(is_active=0), expected_session_version=2)
        self.assertFalse(user.is_active)
        self.assertFalse(user.is_authenticated)
        self.assertEqual(user.permissions, frozenset())

    def test_expired_admin_rejected_no_blanket_exemption(self):
        expired_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        admin = AuthUser.from_row(_base_row(role="SUPER_ADMIN", expires_at=expired_at))
        self.assertTrue(admin.is_expired())
        self.assertFalse(admin.is_active)
        self.assertFalse(admin.is_admin)
        self.assertFalse(admin.has_permission("MANAGE_USERS"))

    def test_session_version_mismatch_revokes_access(self):
        user = AuthUser.from_row(_base_row(session_version=3), expected_session_version=2)
        self.assertFalse(user.matches_session_version(2))
        self.assertFalse(user.is_active)
        self.assertFalse(user.is_authenticated)

    def test_designation_cannot_grant_permissions(self):
        # Even if caller puts an arbitrary designation field in row, only role matters
        user = AuthUser.from_row(_base_row(role="VIEWER", designation="Chief Admin"))
        self.assertFalse(user.is_admin)
        self.assertFalse(user.has_permission("MANAGE_USERS"))
        self.assertTrue(user.has_permission("VIEW_ASSETS"))

    def test_pickle_serialization_strips_active_state_and_pii(self):
        user = AuthUser.from_row(_base_row(role="ADMIN"), expected_session_version=2)
        restored = pickle.loads(pickle.dumps(user))
        self.assertEqual(restored.get_id(), "42")
        self.assertEqual(restored.email, "")
        self.assertFalse(restored.is_active)
        self.assertFalse(restored.is_authenticated)


if __name__ == "__main__":
    unittest.main()
