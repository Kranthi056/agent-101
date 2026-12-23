"""Unit tests for MySQLConfig validation, credential masking, and SQLite default compatibility."""

from __future__ import annotations

import unittest

from database.config import MySQLConfig, get_database_backend
from database.exceptions import DatabaseConfigurationError


def _valid_mysql_env(**overrides):
    env = {
        "DATABASE_BACKEND": "mysql",
        "MYSQL_HOST": "127.0.0.1",
        "MYSQL_PORT": "3306",
        "MYSQL_DATABASE": "renewal_agent",
        "MYSQL_USER": "renewal_agent_user",
        "MYSQL_PASSWORD": "SuperSecretTestPassword!123",
        "MYSQL_CHARSET": "utf8mb4",
        "MYSQL_POOL_SIZE": "5",
        "MYSQL_POOL_MAX_OVERFLOW": "5",
        "MYSQL_POOL_TIMEOUT": "15",
        "MYSQL_POOL_RECYCLE": "1800",
    }
    env.update(overrides)
    return env


class TestMySQLConfig(unittest.TestCase):
    def test_default_backend_is_sqlite(self):
        self.assertEqual(get_database_backend({}), "sqlite")

    def test_invalid_backend_rejected(self):
        with self.assertRaises(DatabaseConfigurationError):
            get_database_backend({"DATABASE_BACKEND": "postgres"})

    def test_valid_mysql_config_and_max_connections(self):
        cfg = MySQLConfig.from_env(_valid_mysql_env())
        self.assertEqual(cfg.host, "127.0.0.1")
        self.assertEqual(cfg.port, 3306)
        self.assertEqual(cfg.database, "renewal_agent")
        self.assertEqual(cfg.max_connections, 10)
        self.assertEqual(cfg.charset, "utf8mb4")

    def test_password_masked_in_repr_and_summary(self):
        secret = "TopSecretValue!999"
        cfg = MySQLConfig.from_env(_valid_mysql_env(MYSQL_PASSWORD=secret))
        self.assertNotIn(secret, repr(cfg))
        self.assertNotIn(secret, str(cfg))
        self.assertNotIn(secret, str(cfg.sanitized_summary()))
        self.assertEqual(cfg.sanitized_summary()["password"], "***")

    def test_missing_required_fields_rejected(self):
        for field_name in ("MYSQL_HOST", "MYSQL_DATABASE", "MYSQL_USER"):
            with self.subTest(field=field_name):
                with self.assertRaises(DatabaseConfigurationError):
                    MySQLConfig.from_env(_valid_mysql_env(**{field_name: ""}))

    def test_invalid_port_rejected(self):
        for bad_port in ("0", "70000", "abc", "-5"):
            with self.subTest(port=bad_port):
                with self.assertRaises(DatabaseConfigurationError):
                    MySQLConfig.from_env(_valid_mysql_env(MYSQL_PORT=bad_port))

    def test_invalid_pool_settings_rejected(self):
        with self.assertRaises(DatabaseConfigurationError):
            MySQLConfig.from_env(_valid_mysql_env(MYSQL_POOL_SIZE="0"))
        with self.assertRaises(DatabaseConfigurationError):
            MySQLConfig.from_env(_valid_mysql_env(MYSQL_POOL_MAX_OVERFLOW="-1"))
        with self.assertRaises(DatabaseConfigurationError):
            MySQLConfig.from_env(_valid_mysql_env(MYSQL_POOL_TIMEOUT="0"))
        with self.assertRaises(DatabaseConfigurationError):
            MySQLConfig.from_env(_valid_mysql_env(MYSQL_POOL_RECYCLE="5"))

    def test_rejects_sqlite_url_when_mysql_selected(self):
        with self.assertRaises(DatabaseConfigurationError):
            MySQLConfig.from_env(
                _valid_mysql_env(DATABASE_URL="sqlite:///storage/database/renewal_agent.db")
            )

    def test_rejects_mysql_config_when_backend_is_sqlite(self):
        with self.assertRaises(DatabaseConfigurationError):
            MySQLConfig.from_env(_valid_mysql_env(DATABASE_BACKEND="sqlite"))


if __name__ == "__main__":
    unittest.main()
