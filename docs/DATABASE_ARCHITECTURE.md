# Database Architecture — Dual-Track Phase 1 Foundation

## 1. Active Runtime vs New Foundation

- **Active Runtime (`DATABASE_BACKEND=sqlite`, default):**
  - SQLite + `Flask-SQLAlchemy` + `Flask-Migrate` / `Alembic`.
  - Unchanged behavior, unchanged API contracts, unchanged schemas and data.
- **Additive Foundation (`database/` + `app/repositories/` + `app/security/`):**
  - Pure `PyMySQL` + `DBUtils.PooledDB` + raw parameterized SQL (`%s`).
  - Zero SQLAlchemy imports anywhere inside `database/`, `app/repositories/`, or `app/security/`.
  - Setting `DATABASE_BACKEND=mysql` in Phase 1 validates config and initializes the pool **in foundation-only mode** with an explicit warning; it does **not** fall back to SQLite and does **not** execute migrations automatically.

## 2. Connection Pooling Policy (`database/pool.py`)

- Backed by `DBUtils.PooledDB` with `creator=pymysql`, `charset='utf8mb4'`, `DictCursor`, `autocommit=False`, `reset=True`, `ping=1`, `maxshared=0` (connections are never shared across concurrent requests).
- **Explicit hard cap:** `max_connections = MYSQL_POOL_SIZE + MYSQL_POOL_MAX_OVERFLOW`.
- **Timed waiting:** Because `DBUtils.PooledDB` does not natively provide a timed wait timeout on checkout across all versions, `MySQLConnectionPool` gates checkout with `threading.BoundedSemaphore(max_connections)` using `timeout=MYSQL_POOL_TIMEOUT`.
- **Recycling:** Connections older than `MYSQL_POOL_RECYCLE` seconds are closed and replaced on checkout.
- **Single pool:** Managed globally via `init_pool()` / `get_pool()` / `close_pool()` — repositories reuse the pool instead of creating one per instance.

## 3. Transaction Management (`database/transaction.py`)

- Thread-local connection ownership inside `with transaction():`.
- Commits explicitly on clean exit; rolls back explicitly on exception; always returns connection to pool.
- Nested `with transaction():` calls create MySQL `SAVEPOINT` / `ROLLBACK TO SAVEPOINT` / `RELEASE SAVEPOINT` statements on the same connection.
- Repositories never silently commit; transaction boundaries belong to callers.

## 4. Repository Conventions (`app/repositories/`)

- Only repositories with real responsibilities exist in Phase 1:
  - `BaseRepository` — `fetch_one`, `fetch_all`, `execute`, `execute_insert`, `execute_many`, `build_where_eq`, strict identifier allowlists.
  - `SchemaVersionRepository` — tracks `schema_migrations` versions and SHA-256 checksums.
  - `UserRepository` — mapped to actual `users` table (12 existing columns + optional `session_version` for Phase 2).
- User-provided values are always passed via `%s` placeholders.
- Dynamic table/column identifiers are validated against both regex and explicit allowlists.

## 5. Custom Flask-Login `AuthUser` (`app/security/auth_user.py`)

- Built from plain Python dicts with zero SQLAlchemy dependency.
- Preserves exact roles (`SUPER_ADMIN`, `ADMIN`, `VERIFIER`, `VIEWER`) and permissions.
- Fails closed on inactive accounts, expired accounts (10-day retention policy), or `session_version` mismatch.
- Never stores `password_hash`; pickle serialization clears active state and PII to force reload/revalidation.
- **Retention distinction:** Operational and personal data (conversations, messages, contacts, uploads, renewal history, notifications, monitoring logs, audit logs) remain subject to the 10-day deletion policy without blanket admin exemptions.

## 6. Components Still Depending on SQLAlchemy (Intentionally Unconverted in Phase 1)

All 23 runtime Python files (`762` static hits: `26` imports, `336` `db.session` calls, `400` query/statement matches) documented in `docs/MYSQL_FOUNDATION_AUDIT.md` remain on SQLAlchemy until Phase 2+.
