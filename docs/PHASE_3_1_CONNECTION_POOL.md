# Phase 3.1 — Connection Pool Recycling Report

## Problem Identified in Cross-Phase Audit
Previously, `database/pool.py`:
1. Tracked connection age using `id(raw)` (unsafe because Python reuses memory addresses and wraps underlying DBAPI connections in `SteadyDBConnection`).
2. Called `raw.close()` to "recycle" aged or broken connections, which in `DBUtils.PooledDB` returns the wrapper back to the pool cache instead of physically discarding the socket.

## Remediation in `database/pool.py`
1. **Identity-safe age tracking:** Replaced `id(raw)` with a `weakref.WeakKeyDictionary` keyed on the unwrapped underlying DBAPI socket (with fallback to a `_mysql_pool_created_at` attribute if an object is not weak-referenceable).
2. **Physical discard (`_physically_discard_connection()`):**
   - Closes the underlying DBAPI socket directly.
   - Closes the `SteadyDBConnection` wrapper safely.
   - Detaches `raw._con` and decrements `_connections` when present so `PooledDB.cache()` cannot re-cache a closed socket.
   - Marks the connection discarded via strict boolean flag (`_mysql_pool_discarded = True`).
3. **Mock-safe inspection (`_get_real_attr()` / `_is_connection_discarded()`):**
   - Reads `__dict__` directly before falling back to `getattr` on non-mocks, preventing `unittest.mock.MagicMock` from synthesizing truthy attributes and causing false-positive discards.
4. **Failure handling:**
   - Added `mark_broken()`.
   - Connections that fail `rollback()` or `autocommit(False)` on release are physically discarded instead of returned to the idle pool.
5. **Observability & testability:**
   - Added `recycled_connections` and `discarded_connections` counters to `status()`.
   - Added injectable `clock=` parameter for deterministic expiry tests.

## Verification
- Unit tests in `tests/database/test_pool.py` and `tests/database/test_pool_recycling_phase31.py` cover:
  - Aged connection physically discarded (not re-cached).
  - Broken connection discarded on close.
  - Failed rollback discards connection.
  - Pool exhaustion raises timeout.
  - Closed pool rejects acquire.
  - Idempotent close blocks new checkouts.
- Live MySQL 8 socket recycling test: **BLOCKED** (no live MySQL 8 server in this environment).
