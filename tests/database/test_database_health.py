"""Unit tests for credential-safe database health checks (MOCKED for MySQL)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from database.config import MySQLConfig
from database.health import check_database_health
from database.pool import MySQLConnectionPool


class _FakeRawPool:
    def __init__(self, row=None, error=None):
        self._row = row
        self._error = error

    def connection(self):
        if self._error:
            raise self._error
        conn = MagicMock()
        cur = MagicMock()
        cur.fetchone.return_value = self._row
        conn.cursor.return_value = cur
        return conn


class TestDatabaseHealth(unittest.TestCase):
    def test_sqlite_mode_reports_active_legacy_without_mysql_error(self):
        status = check_database_health(env={"DATABASE_BACKEND": "sqlite"})
        self.assertEqual(status["backend"], "sqlite")
        self.assertTrue(status["available"])
        self.assertEqual(status["mode"], "active_legacy_sqlalchemy")

    def test_mysql_connected_health_reports_version_without_secrets(self):
        secret = "NeverRevealMyPassword!"
        cfg = MySQLConfig(
            host="127.0.0.1",
            port=3306,
            database="renewal_agent_test",
            user="app_user",
            password=secret,
        )
        pool = MySQLConnectionPool(
            cfg,
            pool_factory=lambda _c: _FakeRawPool(
                row={"db_name": "renewal_agent_test", "server_version": "8.0.36"}
            ),
        )
        status = check_database_health(env={"DATABASE_BACKEND": "mysql"}, pool=pool)
        self.assertTrue(status["available"])
        self.assertEqual(status["database"], "renewal_agent_test")
        self.assertEqual(status["server_version"], "8.0.36")
        self.assertNotIn(secret, str(status))

    def test_mysql_failure_does_not_leak_credentials(self):
        secret = "TopSecretPW!"
        cfg = MySQLConfig(
            host="127.0.0.1",
            port=3306,
            database="renewal_agent_test",
            user="app_user",
            password=secret,
        )
        pool = MySQLConnectionPool(
            cfg,
            pool_factory=lambda _c: _FakeRawPool(error=RuntimeError(f"bad pw {secret}")),
        )
        status = check_database_health(env={"DATABASE_BACKEND": "mysql"}, pool=pool)
        self.assertFalse(status["available"])
        self.assertNotIn(secret, str(status))


if __name__ == "__main__":
    unittest.main()
