"""Unit tests for PyMySQL connection creation and cleanup (MOCKED — no live MySQL server)."""

from __future__ import annotations

import types
import unittest
from unittest.mock import MagicMock, patch

from database.config import MySQLConfig
from database.connection import create_connection, safe_close_connection, safe_close_cursor
from database.exceptions import DatabaseConnectionError


def _cfg() -> MySQLConfig:
    return MySQLConfig(
        host="127.0.0.1",
        port=3306,
        database="renewal_agent_test",
        user="test_user",
        password="HiddenPassword!42",
    )


class TestConnection(unittest.TestCase):
    def test_create_connection_sets_utf8mb4_dictcursor_and_explicit_transactions(self):
        fake_conn = MagicMock()
        fake_cursor_cls = object()
        fake_pymysql = types.SimpleNamespace(connect=MagicMock(return_value=fake_conn))

        with patch("database.connection._import_pymysql", return_value=(fake_pymysql, fake_cursor_cls)):
            conn = create_connection(_cfg())

        self.assertIs(conn, fake_conn)
        kwargs = fake_pymysql.connect.call_args.kwargs
        self.assertEqual(kwargs["charset"], "utf8mb4")
        self.assertIs(kwargs["cursorclass"], fake_cursor_cls)
        self.assertFalse(kwargs["autocommit"])
        fake_conn.autocommit.assert_called_once_with(False)

    def test_create_connection_failure_masks_password(self):
        def boom(**_kwargs):
            raise RuntimeError("Access denied using password HiddenPassword!42")

        fake_pymysql = types.SimpleNamespace(connect=boom)
        with patch("database.connection._import_pymysql", return_value=(fake_pymysql, object)):
            with self.assertRaises(DatabaseConnectionError) as ctx:
                create_connection(_cfg())

        self.assertNotIn("HiddenPassword!42", str(ctx.exception))
        self.assertIn("renewal_agent_test", str(ctx.exception))

    def test_safe_close_helpers_swallow_close_errors(self):
        cur = MagicMock()
        cur.close.side_effect = RuntimeError("cursor already closed")
        conn = MagicMock()
        conn.close.side_effect = RuntimeError("conn dropped")

        safe_close_cursor(cur)
        safe_close_connection(conn)
        safe_close_cursor(None)
        safe_close_connection(None)
        cur.close.assert_called_once()
        conn.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
