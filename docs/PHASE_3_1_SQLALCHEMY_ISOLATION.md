# Phase 3.1 — SQLAlchemy Isolation Report

## Objective
Ensure that when `DATABASE_BACKEND=mysql`, the application does not initialize SQLAlchemy, Flask-SQLAlchemy, Flask-Migrate, or import ORM models during startup, auth, workbook, or pending-verification flows, and never silently falls back to SQLite.

## Changes Implemented
1. **`app/__init__.py`:**
   - Removed top-level `sqlalchemy`, `db`, `migrate`, and `app.models` imports.
   - Guarded `_register_sqlite_foreign_keys_listener()`, `db.init_app()`, `migrate.init_app()`, and `from app import models` strictly behind `database_backend == "sqlite"`.
   - Replaced `MYSQL_FOUNDATION_ONLY = True` with `MYSQL_FOUNDATION_ONLY = False` and `MYSQL_DUAL_TRACK_ENABLED = (database_backend == "mysql")`.
   - Wired `before_request` retention check to `retention_mysql_service.purge_if_any_expired_mysql()` in MySQL mode.
   - Updated CLI commands: `init-db` exits cleanly in MySQL mode directing to `database.migration_runner upgrade --confirm-backup`; `purge-expired` uses `purge_expired_data_mysql`; `create-admin` uses `has_valid_admin_mysql` / `create_super_admin_mysql`.
2. **`database/config.py`:**
   - Supports `DATABASE_BACKEND` as primary selector with `DB_BACKEND` as compatibility alias when unset.
   - Rejects `DATABASE_URL` or `SQLALCHEMY_DATABASE_URI` pointing to `sqlite:` when MySQL mode is selected.
   - Reports missing required variables via `get_missing_mysql_env_vars()` with zero automatic SQLite fallback.
3. **`app/security/auth_user.py` & `app/routes/workbooks.py`:**
   - Added `VIEW_ROLES` to `app/security/auth_user.py`.
   - Switched `app/routes/workbooks.py` to import `ADMIN_ROLES, VIEW_ROLES` from `app.security.auth_user` (0 top-level SQLAlchemy/`app.models`/`app.extensions` imports).
4. **`app/routes/auth.py`:**
   - Removed top-level `db`, `record_audit_event`, and legacy `auth_service` imports.
5. **Explicit `threshold_days`:**
   - Passed explicit `threshold_days` to `compute_asset_statuses()` from MySQL services (`workbook_mysql_service.py`, `asset_mysql_service.py`, `pending_verification_mysql_service.py`) so MySQL paths never trigger legacy ORM `SystemSetting` lookups.

## Static AST Leakage Scan Results (Verified)
| Scope | Files | `sqlalchemy` / `flask_sqlalchemy` / `flask_migrate` | `app.models` | `app.extensions` | `db.session` |
| --- | --- | --- | --- | --- | --- |
| `database/` | 11 | 0 | 0 | 0 | 0 |
| `app/repositories/` | 14 | 0 | 0 | 0 | 0 |
| `app/security/` | 2 | 0 | 0 | 0 | 0 |
| MySQL services (9 files) | 9 | 0 | 0 | 0 | 0 |
| `app/__init__.py` (top-level) | 1 | 0 | 0 | 1 (`csrf, login_manager` only) | N/A |
| `app/routes/auth.py` (top-level) | 1 | 0 | 0 | 0 | N/A |
| `app/routes/workbooks.py` (top-level) | 1 | 0 | 0 | 0 | N/A |
| `app/routes/dashboard.py` (top-level)* | 1 | 2 | 12 | 1 | N/A |

\* `app/routes/dashboard.py` retains legacy SQLite imports at top level for non-pending dashboard routes whose conversion belongs to Phase 4. Pending-verification routes (`/api/pending`, `/api/pending/<id>`, `/api/pending/<id>/action`) have dedicated MySQL branches using PyMySQL repositories and services.

## Stale Phrase Check
- `foundation_only` / `FOUNDATION-ONLY` counts in `database/health.py` and `app/__init__.py`: **0**.
