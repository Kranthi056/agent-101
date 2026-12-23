"""Explicit thread-local transaction manager with nested savepoint support."""

from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from typing import Any, Iterator

from database.connection import safe_close_connection, safe_close_cursor
from database.exceptions import DatabaseTransactionError
from database.pool import MySQLConnectionPool, get_pool

_SAVEPOINT_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


class _TransactionState(threading.local):
    def __init__(self) -> None:
        super().__init__()
        self.connection: Any = None
        self.pool: MySQLConnectionPool | None = None
        self.depth: int = 0
        self.savepoints: list[str] = []
        self.counter: int = 0


_state = _TransactionState()


def _validate_savepoint_name(name: str) -> str:
    if not _SAVEPOINT_NAME_RE.match(name):
        raise DatabaseTransactionError(f"Invalid savepoint identifier: {name!r}.")
    return name


def has_active_transaction() -> bool:
    """Return True if the current thread currently owns an active transaction."""
    return _state.connection is not None and _state.depth > 0


def get_connection(pool: MySQLConnectionPool | None = None) -> Any:
    """Return the current thread's transactional connection, or acquire one from the pool.

    Callers outside a `transaction()` block must close the returned connection.
    """
    if _state.connection is not None:
        return _state.connection
    target_pool = pool or get_pool()
    return target_pool.acquire()


@contextmanager
def get_cursor(
    *,
    connection: Any | None = None,
    pool: MySQLConnectionPool | None = None,
) -> Iterator[Any]:
    """Yield a cursor bound to an explicit/active connection or a short-lived pooled connection."""
    owns_connection = False
    conn = connection
    if conn is None:
        if _state.connection is not None:
            conn = _state.connection
        else:
            target_pool = pool or get_pool()
            conn = target_pool.acquire()
            owns_connection = True

    cursor = None
    try:
        cursor = conn.cursor()
        yield cursor
    finally:
        safe_close_cursor(cursor)
        if owns_connection:
            safe_close_connection(conn)


def commit(connection: Any | None = None) -> None:
    """Explicitly commit the provided or active thread-local connection."""
    conn = connection if connection is not None else _state.connection
    if conn is None:
        raise DatabaseTransactionError("Cannot commit: no active database connection or transaction.")
    try:
        conn.commit()
    except Exception as exc:
        raise DatabaseTransactionError(f"Failed to commit transaction ({exc.__class__.__name__}).") from exc


def rollback(connection: Any | None = None) -> None:
    """Explicitly rollback the provided or active thread-local connection."""
    conn = connection if connection is not None else _state.connection
    if conn is None:
        raise DatabaseTransactionError("Cannot rollback: no active database connection or transaction.")
    try:
        conn.rollback()
    except Exception as exc:
        raise DatabaseTransactionError(f"Failed to rollback transaction ({exc.__class__.__name__}).") from exc


@contextmanager
def transaction(pool: MySQLConnectionPool | None = None) -> Iterator[Any]:
    """Run operations atomically; nested calls automatically use MySQL SAVEPOINTs."""
    if _state.connection is not None and _state.depth > 0:
        # Nested transaction via SAVEPOINT on the same thread-owned connection
        conn = _state.connection
        _state.counter += 1
        sp_name = _validate_savepoint_name(f"sp_ri_{_state.depth}_{_state.counter}")
        cur = None
        try:
            cur = conn.cursor()
            cur.execute(f"SAVEPOINT `{sp_name}`")
        finally:
            safe_close_cursor(cur)
        _state.depth += 1
        _state.savepoints.append(sp_name)
        try:
            yield conn
        except BaseException:
            rb_cur = None
            try:
                rb_cur = conn.cursor()
                rb_cur.execute(f"ROLLBACK TO SAVEPOINT `{sp_name}`")
                rb_cur.execute(f"RELEASE SAVEPOINT `{sp_name}`")
            finally:
                safe_close_cursor(rb_cur)
            raise
        else:
            rel_cur = None
            try:
                rel_cur = conn.cursor()
                rel_cur.execute(f"RELEASE SAVEPOINT `{sp_name}`")
            finally:
                safe_close_cursor(rel_cur)
        finally:
            _state.depth -= 1
            if _state.savepoints and _state.savepoints[-1] == sp_name:
                _state.savepoints.pop()
        return

    # Outermost transaction: acquire a dedicated connection from the pool
    target_pool = pool or get_pool()
    conn = target_pool.acquire()
    _state.connection = conn
    _state.pool = target_pool
    _state.depth = 1
    _state.savepoints = []
    try:
        yield conn
        commit(conn)
    except BaseException:
        try:
            rollback(conn)
        except Exception:
            pass
        raise
    finally:
        _state.connection = None
        _state.pool = None
        _state.depth = 0
        _state.savepoints = []
        safe_close_connection(conn)
