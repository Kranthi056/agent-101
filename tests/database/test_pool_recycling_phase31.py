"""Phase 3.1 unit tests verifying true physical recycling and discard in database/pool.py."""

from __future__ import annotations

import threading
import unittest

from database.config import MySQLConfig
from database.exceptions import DatabaseConnectionError
from database.pool import MySQLConnectionPool


class _FakeDBAPISocket:
    def __init__(self, seq: int) -> None:
        self.seq = seq
        self.open = True
        self.closed = False
        self.rolled_back = 0

    def close(self) -> None:
        self.open = False
        self.closed = True

    def rollback(self) -> None:
        self.rolled_back += 1

    def autocommit(self, _flag: bool) -> None:
        pass


class _FakeSteadyWrapper:
    def __init__(self, sock: _FakeDBAPISocket) -> None:
        self._con = sock
        self._closed = False

    def close(self) -> None:
        self._closed = True
        self._con.close()


class _FakePooledWrapper:
    """Mimics DBUtils.PooledDB PooledDedicatedDBConnection -> SteadyDBConnection -> PyMySQL."""

    def __init__(self, pool_impl: "_FakePooledDB", steady: _FakeSteadyWrapper) -> None:
        self._pool = pool_impl
        self._con = steady

    def rollback(self) -> None:
        self._con._con.rollback()

    def autocommit(self, flag: bool) -> None:
        self._con._con.autocommit(flag)

    def close(self) -> None:
        if self._con is not None:
            self._pool.cache(self._con)
            self._con = None


class _FakePooledDB:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._idle_cache: list[_FakeSteadyWrapper] = []
        self._seq = 0
        self._connections = 0
        self.created_sockets: list[_FakeDBAPISocket] = []

    def connection(self) -> _FakePooledWrapper:
        with self._lock:
            if self._idle_cache:
                steady = self._idle_cache.pop(0)
            else:
                self._seq += 1
                sock = _FakeDBAPISocket(self._seq)
                self.created_sockets.append(sock)
                steady = _FakeSteadyWrapper(sock)
            self._connections += 1
            return _FakePooledWrapper(self, steady)

    def cache(self, steady: _FakeSteadyWrapper) -> None:
        with self._lock:
            self._connections = max(0, self._connections - 1)
            self._idle_cache.append(steady)

    def close(self) -> None:
        with self._lock:
            self._idle_cache.clear()


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class TestPoolRecyclingPhase31(unittest.TestCase):
    def _cfg(self, *, recycle: int = 30, pool_size: int = 2, max_overflow: int = 0) -> MySQLConfig:
        return MySQLConfig(
            host="127.0.0.1",
            port=3306,
            database="renewal_agent_test",
            user="tester",
            password="pw",
            pool_size=pool_size,
            pool_max_overflow=max_overflow,
            pool_timeout=1,
            pool_recycle=recycle,
        )

    def test_aged_connection_is_physically_discarded_not_recached(self) -> None:
        fake_db = _FakePooledDB()
        clock = _FakeClock(100.0)
        pool = MySQLConnectionPool(self._cfg(recycle=30), pool_factory=lambda _c: fake_db, clock=clock)

        lease1 = pool.acquire()
        sock1 = lease1.raw_connection._con._con
        lease1.close()
        self.assertFalse(sock1.closed)

        # Advance clock past pool_recycle
        clock.now = 135.0
        lease2 = pool.acquire()
        sock2 = lease2.raw_connection._con._con
        lease2.close()

        self.assertTrue(sock1.closed, "Aged socket must be physically closed")
        self.assertIsNot(sock1, sock2, "PooledDB must not return the aged socket")
        self.assertEqual(pool.status()["recycled_connections"], 1)
        self.assertEqual(len(fake_db.created_sockets), 2)

    def test_broken_connection_is_discarded_on_close(self) -> None:
        fake_db = _FakePooledDB()
        pool = MySQLConnectionPool(self._cfg(), pool_factory=lambda _c: fake_db)

        lease1 = pool.acquire()
        sock1 = lease1.raw_connection._con._con
        lease1.mark_broken()
        lease1.close()

        self.assertTrue(sock1.closed)
        self.assertEqual(pool.status()["discarded_connections"], 1)

        lease2 = pool.acquire()
        sock2 = lease2.raw_connection._con._con
        lease2.close()
        self.assertIsNot(sock1, sock2)

    def test_failed_rollback_discards_connection(self) -> None:
        fake_db = _FakePooledDB()
        pool = MySQLConnectionPool(self._cfg(), pool_factory=lambda _c: fake_db)

        lease1 = pool.acquire()
        sock1 = lease1.raw_connection._con._con

        def _boom() -> None:
            raise RuntimeError("socket reset")

        sock1.rollback = _boom  # type: ignore[method-assign]
        lease1.close()

        self.assertTrue(sock1.closed)
        self.assertEqual(pool.status()["discarded_connections"], 1)

    def test_pool_exhaustion_raises_timeout(self) -> None:
        fake_db = _FakePooledDB()
        pool = MySQLConnectionPool(self._cfg(pool_size=1, max_overflow=0), pool_factory=lambda _c: fake_db)
        lease = pool.acquire()
        try:
            with self.assertRaises(DatabaseConnectionError):
                pool.acquire()
        finally:
            lease.close()

    def test_closed_pool_rejects_acquire(self) -> None:
        fake_db = _FakePooledDB()
        pool = MySQLConnectionPool(self._cfg(), pool_factory=lambda _c: fake_db)
        pool.close()
        with self.assertRaises(DatabaseConnectionError):
            pool.acquire()


if __name__ == "__main__":
    unittest.main()
