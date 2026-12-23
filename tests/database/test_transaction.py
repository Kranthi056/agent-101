"""Unit tests for explicit transaction manager and nested SAVEPOINT handling (MOCKED)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from database.exceptions import DatabaseTransactionError
from database.transaction import commit, has_active_transaction, rollback, transaction


class _FakePool:
    def __init__(self) -> None:
        self.conn = MagicMock()
        self.cursor = MagicMock()
        self.conn.cursor.return_value = self.cursor
        self.acquires = 0

    def acquire(self):
        self.acquires += 1
        return self.conn


class TestTransactionManager(unittest.TestCase):
    def test_commit_on_success_and_releases_connection(self):
        pool = _FakePool()
        with transaction(pool=pool) as conn:
            self.assertIs(conn, pool.conn)
            self.assertTrue(has_active_transaction())
        self.assertFalse(has_active_transaction())
        pool.conn.commit.assert_called_once()
        pool.conn.rollback.assert_not_called()
        pool.conn.close.assert_called_once()

    def test_rollback_on_exception_and_releases_connection(self):
        pool = _FakePool()
        with self.assertRaises(RuntimeError):
            with transaction(pool=pool):
                raise RuntimeError("boom")
        self.assertFalse(has_active_transaction())
        pool.conn.rollback.assert_called_once()
        pool.conn.commit.assert_not_called()
        pool.conn.close.assert_called_once()

    def test_nested_transaction_uses_savepoint_commit_and_rollback(self):
        pool = _FakePool()
        with transaction(pool=pool):
            with self.assertRaises(ValueError):
                with transaction(pool=pool):
                    raise ValueError("inner failure")
            # Outer transaction remains active after inner savepoint rollback
            self.assertTrue(has_active_transaction())
        executed = [c.args[0] for c in pool.cursor.execute.call_args_list]
        self.assertTrue(any(s.startswith("SAVEPOINT `sp_ri_") for s in executed))
        self.assertTrue(any(s.startswith("ROLLBACK TO SAVEPOINT `sp_ri_") for s in executed))
        self.assertTrue(any(s.startswith("RELEASE SAVEPOINT `sp_ri_") for s in executed))
        self.assertEqual(pool.acquires, 1)
        pool.conn.commit.assert_called_once()

    def test_commit_or_rollback_without_connection_raises(self):
        with self.assertRaises(DatabaseTransactionError):
            commit()
        with self.assertRaises(DatabaseTransactionError):
            rollback()


if __name__ == "__main__":
    unittest.main()
