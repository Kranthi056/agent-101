"""Unit tests for UserRepository mapped to the actual `users` schema (MOCKED)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from app.repositories.user_repository import UserRepository
from database.exceptions import DatabaseQueryError


class _FakePool:
    def __init__(self, row=None, lastrowid=11, rowcount=1):
        self.cursor = MagicMock()
        self.cursor.fetchone.return_value = row
        self.cursor.fetchall.return_value = []
        self.cursor.lastrowid = lastrowid
        self.cursor.rowcount = rowcount
        self.cursor.execute.return_value = rowcount
        self.conn = MagicMock()
        self.conn.cursor.return_value = self.cursor

    def acquire(self):
        return self.conn


class TestUserRepository(unittest.TestCase):
    def test_find_by_email_normalizes_and_parameterizes(self):
        pool = _FakePool(row={"id": 3, "email": "admin@example.test", "role": "ADMIN"})
        repo = UserRepository(pool=pool)
        row = repo.find_by_email("  ADMIN@Example.Test ")
        self.assertEqual(row["id"], 3)
        sql, params = pool.cursor.execute.call_args.args
        self.assertIn("LOWER(`email`) = %s", sql)
        self.assertEqual(params, ("admin@example.test",))

    def test_create_user_caps_retention_at_10_days(self):
        pool = _FakePool(lastrowid=99)
        repo = UserRepository(pool=pool)
        new_id = repo.create_user(
            email="ops@example.test",
            password_hash="scrypt:dummyhash",
            role="VERIFIER",
            retention_days=365,
        )
        self.assertEqual(new_id, 99)
        _sql, params = pool.cursor.execute.call_args.args
        created_at = params[7]
        expires_at = params[8]
        self.assertEqual((expires_at - created_at).days, 10)

    def test_rejects_disallowed_update_field_and_invalid_role(self):
        repo = UserRepository(pool=_FakePool())
        with self.assertRaises(DatabaseQueryError):
            repo.update_auth_fields(1, {"password_hash": "direct-overwrite"})
        with self.assertRaises(DatabaseQueryError):
            repo.update_auth_fields(1, {"role": "SUPER_GOD_MODE"})

    def test_deactivate_and_password_update_increment_session_version(self):
        pool = _FakePool()
        repo = UserRepository(pool=pool)
        repo.update_password_hash(5, "scrypt:new")
        sql_pw = pool.cursor.execute.call_args_list[0].args[0]
        self.assertIn("`session_version` = `session_version` + 1", sql_pw)

        repo.deactivate_user(5)
        sql_deact = pool.cursor.execute.call_args_list[1].args[0]
        self.assertIn("`is_active` = 0", sql_deact)
        self.assertIn("`session_version` = `session_version` + 1", sql_deact)

    def test_legacy_mode_without_session_version(self):
        pool = _FakePool()
        repo = UserRepository(pool=pool, include_session_version=False)
        with self.assertRaises(DatabaseQueryError):
            repo.increment_session_version(1)


if __name__ == "__main__":
    unittest.main()
