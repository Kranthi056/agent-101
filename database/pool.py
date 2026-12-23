"""Bounded DBUtils.PooledDB connection pool manager with explicit overflow and timeout gating.

Pooling policy:
- Uses DBUtils.PooledDB backed by PyMySQL with DictCursor and autocommit=False.
- mincached=0, maxcached=pool_size (idle connections retained up to MYSQL_POOL_SIZE).
- maxconnections=pool_size + pool_max_overflow (hard cap; no unlimited overflow).
- Because DBUtils.PooledDB.connection() does not enforce a timed blocking wait for
  pool_timeout seconds across all versions, MySQLConnectionPool wraps checkout with
  a threading.BoundedSemaphore(max_connections) acquired with timeout=pool_timeout.
- Connections older than pool_recycle seconds are recycled on checkout.
- A single shared pool is managed at module/app scope; repositories reuse it.
"""

from __future__ import annotations

import threading
import time
import weakref
from dataclasses import dataclass
from typing import Any

from database.config import MySQLConfig
from database.connection import build_connect_kwargs
from database.exceptions import DatabaseConfigurationError, DatabaseConnectionError

_CREATED_AT_ATTR = "_mysql_pool_created_at"
_DISCARDED_ATTR = "_mysql_pool_discarded"


def _import_pooled_db():
    try:
        from dbutils.pooled_db import PooledDB
    except ImportError:
        try:
            from DBUtils.PooledDB import PooledDB  # type: ignore[no-redef]
        except ImportError as exc:
            raise DatabaseConnectionError(
                "DBUtils is not installed. Install dependencies with 'pip install -r requirements.txt'."
            ) from exc
    return PooledDB


def _import_pymysql_module():
    try:
        import pymysql
    except ImportError as exc:
        raise DatabaseConnectionError(
            "PyMySQL is not installed. Install dependencies with 'pip install -r requirements.txt'."
        ) from exc
    return pymysql


@dataclass
class _TrackedConnectionMeta:
    created_at: float
    last_used_at: float


def _get_real_attr(obj: Any, name: str, default: Any = None) -> Any:
    """Fetch attribute without synthesizing attributes on MagicMock objects."""
    dct = getattr(obj, "__dict__", None)
    if isinstance(dct, dict):
        return dct.get(name, default)
    return getattr(obj, name, default)


def _unwrap_dbapi_connection(raw: Any) -> Any:
    """Return the underlying DBAPI socket object beneath DBUtils wrapper layers.

    For DBUtils `PooledDedicatedDBConnection`, `_con` is a `SteadyDBConnection`,
    whose `_con` is the real `pymysql.connections.Connection`. Unwrapping avoids
    tracking ephemeral wrapper identities or reusing Python `id()` addresses.
    """
    current = raw
    for _ in range(4):
        inner = _get_real_attr(current, "_con", None)
        if inner is None or inner is current:
            break
        current = inner
    return current


def _is_connection_discarded(target: Any) -> bool:
    if _get_real_attr(target, _DISCARDED_ATTR, False) is True:
        return True
    if _get_real_attr(target, "_closed", False) is True:
        return True
    if _get_real_attr(target, "open", True) is False:
        return True
    return False


def _physically_discard_connection(raw: Any, underlying: Any) -> None:
    """Close and invalidate the real DBAPI connection so PooledDB cannot cache/reuse it."""
    # Mark underlying object discarded so any subsequent inspection rejects it.
    try:
        setattr(underlying, _DISCARDED_ATTR, True)
    except Exception:
        pass

    # If wrapped in DBUtils PooledDedicatedDBConnection -> SteadyDBConnection,
    # physically close the underlying SteadyDBConnection / PyMySQL socket BEFORE
    # releasing the pooled wrapper, and clear wrapper._con so PooledDB.cache()
    # does NOT return the closed socket to _idle_cache.
    steady = _get_real_attr(raw, "_con", None)
    if underlying is not raw:
        try:
            if hasattr(underlying, "close"):
                underlying.close()
        except Exception:
            pass
    if steady is not None and steady is not raw and steady is not underlying:
        try:
            if hasattr(steady, "close"):
                steady.close()
        except Exception:
            pass
    # Support explicit discard() hook on custom/mock wrappers
    discard_fn = _get_real_attr(raw, "discard", None)
    if callable(discard_fn):
        try:
            discard_fn()
            return
        except Exception:
            pass

    # Detach wrapper from closed SteadyDBConnection before raw.close() when
    # running against real DBUtils.PooledDB so cache() ignores the discarded slot.
    pool_ref = _get_real_attr(raw, "_pool", None)
    if steady is not None and pool_ref is not None and isinstance(getattr(raw, "__dict__", None), dict) and "_con" in raw.__dict__:
        try:
            # Decrement active count in DBUtils PooledDB if present and drop _con
            # so PooledDedicatedDBConnection.close() does not call cache(steady).
            raw._con = None
            lock = _get_real_attr(pool_ref, "_lock", None)
            if lock is not None and hasattr(pool_ref, "_connections"):
                with lock:
                    if pool_ref._connections > 0:
                        pool_ref._connections -= 1
            return
        except Exception:
            pass

    if hasattr(raw, "close"):
        try:
            raw.close()
        except Exception:
            pass


class _PooledConnectionLease:
    """Thin proxy ensuring semaphore release, rollback-on-close, and broken-socket discard."""

    def __init__(self, raw_connection: Any, pool: MySQLConnectionPool) -> None:
        self._raw = raw_connection
        self._pool = pool
        self._closed = False
        self._broken = False
        self._close_lock = threading.Lock()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)

    @property
    def raw_connection(self) -> Any:
        return self._raw

    @property
    def closed(self) -> bool:
        return self._closed

    def mark_broken(self) -> None:
        """Mark the leased connection as broken so it is discarded on close."""
        self._broken = True

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            broken = self._broken
        self._pool._release_raw(self._raw, broken=broken)

    def __enter__(self) -> _PooledConnectionLease:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if exc_type is not None:
            try:
                self._raw.rollback()
            except Exception:
                self._broken = True
        self.close()


class MySQLConnectionPool:
    """Thread-safe bounded connection pool built on DBUtils.PooledDB + PyMySQL."""

    def __init__(
        self,
        config: MySQLConfig,
        *,
        pool_factory: Any | None = None,
        clock: Any = time.monotonic,
    ) -> None:
        if config.pool_size < 1 or config.pool_max_overflow < 0:
            raise DatabaseConfigurationError("Invalid pool_size or pool_max_overflow values.")
        self._config = config
        self._max_connections = config.max_connections
        self._gate = threading.BoundedSemaphore(self._max_connections)
        self._lock = threading.Lock()
        self._active_leases = 0
        self._recycled_count = 0
        self._discarded_count = 0
        self._closed = False
        self._clock = clock
        # WeakKeyDictionary keyed by the real DBAPI connection object (never id(raw)).
        self._conn_meta: weakref.WeakKeyDictionary[Any, _TrackedConnectionMeta] = (
            weakref.WeakKeyDictionary()
        )

        if pool_factory is not None:
            self._pool = pool_factory(config)
        else:
            PooledDB = _import_pooled_db()
            pymysql = _import_pymysql_module()
            kwargs = build_connect_kwargs(config)
            self._pool = PooledDB(
                creator=pymysql,
                mincached=0,
                maxcached=config.pool_size,
                maxshared=0,  # Never share a live transactional connection across threads
                maxconnections=self._max_connections,
                blocking=False,  # Semaphore enforces explicit pool_timeout instead
                reset=True,  # Always rollback on return to pool
                ping=1,  # Ping stale idle connections before reuse
                **kwargs,
            )

    @property
    def config(self) -> MySQLConfig:
        return self._config

    @property
    def closed(self) -> bool:
        return self._closed

    def _get_meta(self, underlying: Any) -> _TrackedConnectionMeta | None:
        with self._lock:
            try:
                meta = self._conn_meta.get(underlying)
                if meta is not None:
                    return meta
            except TypeError:
                pass
        created = getattr(underlying, _CREATED_AT_ATTR, None)
        if isinstance(created, (int, float)):
            return _TrackedConnectionMeta(created_at=float(created), last_used_at=float(created))
        return None

    def _set_meta(self, underlying: Any, meta: _TrackedConnectionMeta) -> None:
        with self._lock:
            try:
                self._conn_meta[underlying] = meta
                return
            except TypeError:
                pass
        try:
            setattr(underlying, _CREATED_AT_ATTR, meta.created_at)
        except Exception:
            pass

    def _pop_meta(self, underlying: Any) -> None:
        with self._lock:
            try:
                self._conn_meta.pop(underlying, None)
            except TypeError:
                pass
        try:
            if hasattr(underlying, _CREATED_AT_ATTR):
                delattr(underlying, _CREATED_AT_ATTR)
        except Exception:
            pass

    def acquire(self) -> _PooledConnectionLease:
        """Checkout a PyMySQL connection respecting pool_timeout and true pool_recycle."""
        if self._closed:
            raise DatabaseConnectionError("MySQL connection pool has been shut down.")
        acquired = self._gate.acquire(timeout=float(self._config.pool_timeout))
        if not acquired:
            raise DatabaseConnectionError(
                f"Timed out after {self._config.pool_timeout}s waiting for a pooled MySQL connection "
                f"(max_connections={self._max_connections})."
            )

        raw = None
        underlying = None
        max_attempts = max(2, self._max_connections + 2)
        try:
            for _attempt in range(max_attempts):
                raw = self._pool.connection()
                underlying = _unwrap_dbapi_connection(raw)
                now = float(self._clock())
                meta = self._get_meta(underlying)

                if _is_connection_discarded(underlying):
                    self._pop_meta(underlying)
                    _physically_discard_connection(raw, underlying)
                    with self._lock:
                        self._discarded_count += 1
                    raw = None
                    underlying = None
                    continue

                if meta is not None and (now - meta.created_at) >= self._config.pool_recycle:
                    # Physically discard aged connection so PooledDB cannot hand it back.
                    self._pop_meta(underlying)
                    _physically_discard_connection(raw, underlying)
                    with self._lock:
                        self._recycled_count += 1
                    raw = None
                    underlying = None
                    continue

                if meta is None:
                    self._set_meta(underlying, _TrackedConnectionMeta(created_at=now, last_used_at=now))
                else:
                    meta.last_used_at = now
                break
            else:
                raise DatabaseConnectionError(
                    "Unable to obtain a fresh non-expired MySQL connection after recycling attempts."
                )

            if hasattr(raw, "autocommit"):
                try:
                    raw.autocommit(False)
                except Exception as exc:
                    self._pop_meta(underlying)
                    _physically_discard_connection(raw, underlying)
                    with self._lock:
                        self._discarded_count += 1
                    raw = None
                    raise DatabaseConnectionError(
                        f"Failed to configure autocommit=False on MySQL connection ({exc.__class__.__name__})."
                    ) from exc

            with self._lock:
                self._active_leases += 1
            return _PooledConnectionLease(raw, self)
        except DatabaseConnectionError:
            self._gate.release()
            raise
        except Exception as exc:
            if raw is not None:
                if underlying is None:
                    underlying = _unwrap_dbapi_connection(raw)
                self._pop_meta(underlying)
                _physically_discard_connection(raw, underlying)
                with self._lock:
                    self._discarded_count += 1
            self._gate.release()
            raise DatabaseConnectionError(
                f"Failed to acquire connection from MySQL pool for '{self._config.database}' "
                f"({exc.__class__.__name__})."
            ) from exc

    def _release_raw(self, raw: Any, *, broken: bool = False) -> None:
        underlying = _unwrap_dbapi_connection(raw)
        should_discard = broken or _is_connection_discarded(underlying)
        try:
            if not should_discard:
                try:
                    raw.rollback()
                except Exception:
                    should_discard = True
            if should_discard:
                self._pop_meta(underlying)
                _physically_discard_connection(raw, underlying)
                with self._lock:
                    self._discarded_count += 1
            else:
                try:
                    raw.close()
                except Exception:
                    self._pop_meta(underlying)
                    _physically_discard_connection(raw, underlying)
                    with self._lock:
                        self._discarded_count += 1
        finally:
            with self._lock:
                if self._active_leases > 0:
                    self._active_leases -= 1
            self._gate.release()

    def status(self) -> dict[str, int | bool]:
        """Return safe, non-sensitive pool utilization snapshot."""
        with self._lock:
            active = self._active_leases
            closed = self._closed
            recycled = self._recycled_count
            discarded = self._discarded_count
        return {
            "closed": closed,
            "pool_size": self._config.pool_size,
            "pool_max_overflow": self._config.pool_max_overflow,
            "max_connections": self._max_connections,
            "active_leases": active,
            "available_slots": max(0, self._max_connections - active),
            "pool_timeout": self._config.pool_timeout,
            "pool_recycle": self._config.pool_recycle,
            "recycled_connections": recycled,
            "discarded_connections": discarded,
        }

    def close(self) -> None:
        """Close the underlying DBUtils pool safely."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            if hasattr(self._pool, "close"):
                self._pool.close()
        finally:
            with self._lock:
                self._conn_meta.clear()


_global_pool_lock = threading.Lock()
_global_pool: MySQLConnectionPool | None = None


def init_pool(config: MySQLConfig, *, pool_factory: Any | None = None) -> MySQLConnectionPool:
    """Initialize or replace the process-wide MySQL connection pool."""
    global _global_pool
    with _global_pool_lock:
        if _global_pool is not None and not _global_pool.closed:
            return _global_pool
        _global_pool = MySQLConnectionPool(config, pool_factory=pool_factory)
        return _global_pool


def get_pool() -> MySQLConnectionPool:
    """Return the active process-wide MySQL pool (initializes lazily from env when MySQL is selected)."""
    global _global_pool
    with _global_pool_lock:
        if _global_pool is not None and not _global_pool.closed:
            return _global_pool
        config = MySQLConfig.from_env(enforce_backend_mysql=True)
        _global_pool = MySQLConnectionPool(config)
        return _global_pool


def close_pool() -> None:
    """Shut down the global pool if initialized."""
    global _global_pool
    with _global_pool_lock:
        pool = _global_pool
        _global_pool = None
    if pool is not None:
        pool.close()


def get_pool_if_initialized() -> MySQLConnectionPool | None:
    """Return the global pool without triggering lazy creation."""
    with _global_pool_lock:
        return _global_pool
