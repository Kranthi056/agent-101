"""Unit tests for bounded MySQLConnectionPool manager (MOCKED — no live MySQL server)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from database.config import MySQLConfig
from database.exceptions import DatabaseConnectionError
from database.pool import MySQLConnectionPool


class _FakeRawPool:
    def __init__(self) -> None:
        self.created = 0
        self.closed = False

    def connection(self):
        self.created += 1
        conn = MagicMock()
        conn.conn_id = self.created
        return conn

    def close(self) -> None:
        self.closed = True


class TestPool(unittest.TestCase):
    def _pool(self, *, pool_size=1, max_overflow=1, timeout=1):
        cfg = MySQLConfig(
            host="127.0.0.1",
            port=3306,
            database="renewal_agent_test",
            user="test_user",
            password="secret",
            pool_size=pool_size,
            pool_max_overflow=max_overflow,
            pool_timeout=timeout,
            pool_recycle=60,
        )
        raw = _FakeRawPool()
        return MySQLConnectionPool(cfg, pool_factory=lambda _c: raw), raw

    def test_enforces_max_connections_and_timeout(self):
        pool, _ = self._pool(pool_size=1, max_overflow=1, timeout=1)
        c1 = pool.acquire()
        c2 = pool.acquire()
        try:
            self.assertEqual(pool.status()["active_leases"], 2)
            self.assertEqual(pool.status()["available_slots"], 0)
            with self.assertRaises(DatabaseConnectionError):
                pool.acquire()
        finally:
            c1.close()
            c2.close()
        self.assertEqual(pool.status()["active_leases"], 0)
        self.assertEqual(pool.status()["available_slots"], 2)

    def test_close_is_idempotent_and_blocks_new_checkouts(self):
        pool, raw = self._pool()
        c1 = pool.acquire()
        c1.close()
        c1.close()  # Must not double-release semaphore
        self.assertEqual(pool.status()["active_leases"], 0)

        pool.close()
        self.assertTrue(raw.closed)
        with self.assertRaises(DatabaseConnectionError):
            pool.acquire()


if __name__ == "__main__":
    unittest.main()
