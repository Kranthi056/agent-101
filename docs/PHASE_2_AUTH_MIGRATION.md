# Phase 2 — Authentication & Authorization Migration to PyMySQL

## Status Summary

- **Mode:** Dual-track, non-breaking additive migration.
- **Default Backend:** `DATABASE_BACKEND=sqlite` (existing SQLite + SQLAlchemy behavior unchanged).
- **MySQL Track:** Pure PyMySQL + DBUtils repository and service layer for authentication, custom 6-digit email OTP verification, and RBAC/asset-scope authorization (`0` SQLAlchemy imports).
- **Phase 3 Work:** NOT started.

## Architecture & Scope

### Created Files (Phase 2)
- `database/migrations/004_auth_otp_schema.sql` — One-time additive MySQL 8 migration extending `users` (`email_verified`, `email_verified_at`, `pending_email`, `approval_status`, index `ix_users_pending_email`, check `ck_users_approval_status`) and creating `auth_email_otps` (17 columns, HMAC-SHA256 + salt only, 10-day retention schema).
- `app/repositories/auth_otp_repository.py` — Parameterized repository for `auth_email_otps` (`INITIAL_VERIFY`, `REPLACE_IDENTITY`, `PASSWORD_RESET`).
- `app/repositories/authorization_repository.py` — Parameterized repository replacing ORM lookups in authorization (`asset_access_assignments` and `authorised_contacts`).
- `app/services/auth_mysql_service.py` — Pure-PyMySQL auth & account lifecycle service (`register_ordinary_user_mysql`, `approve_user_account_mysql`, `deactivate_user_mysql`, `create_super_admin_mysql`, `bootstrap_first_admin_mysql`, `authenticate_user_mysql`, `load_auth_user_from_mysql`, `logout_and_revoke_mysql`).
- `app/services/auth_otp_service.py` — Custom 6-digit email OTP service with HMAC-SHA256 binding to `(user_id, target_email, purpose, otp_code)`, expiry, 5-attempt lockout, resend cooldown, hourly rate limit, single-use `FOR UPDATE` consumption, prior OTP invalidation, identity replacement (`pending_email` staged until verified), and atomic password reset with `session_version` increment.
- `app/services/authorization_mysql_service.py` — Pure-PyMySQL RBAC, asset scope, and incoming agent message authorization service (designation/department/org ignored; independent authoritative email vs phone verification; strict 10-day retention with no blanket admin exemption).
- `tests/database/test_auth_otp_service.py`
- `tests/database/test_auth_mysql_service.py`
- `tests/database/test_authorization_mysql_service.py`
- `docs/PHASE_2_AUTH_INVENTORY.md`
- `docs/PHASE_2_AUTH_MIGRATION.md`
- `docs/PHASE_2_AUTH_TEST_REPORT.md`
- `docs/PHASE_2_REMAINING_ORM_INVENTORY.md`

### Modified Existing Files (Minimal, Backward-Compatible)
- `app/repositories/user_repository.py` — Added optional `include_auth_extensions: bool = False` flag preserving legacy 12-col and `002` 13-col compatibility, plus `has_valid_admin()`, `has_any_user()`, `list_users()`, `update_profile()`, `set_approval_status()`, `set_pending_email()`, and `apply_verified_email()`.
- `app/repositories/__init__.py` — Exported `AuthOtpRepository` and `AuthorizationRepository`.
- `app/__init__.py` — Updated `load_user(user_id)` with a MySQL-only branch delegating to `UserRepository` + `load_auth_user_from_mysql` (reads `session["auth_session_version"]`). Default `sqlite` branch is unchanged.
- `app/routes/auth.py` — Added `DATABASE_BACKEND == "mysql"` branches inside existing `/login`, `/setup`, and `/logout` routes delegating to `auth_mysql_service`. URLs, HTTP methods, forms, redirects, status codes, error messages, and CSRF handling remain unchanged; default `sqlite` branch is unchanged.
- `tests/database/test_migration_runner.py` — Updated offline discovery count from `3` files / `30` tables to `4` files / `31` tables to account for `004_auth_otp_schema.sql`.

## Migration `004_auth_otp_schema.sql` Notes
- **MySQL 8.0 syntax:** Uses standard `ALTER TABLE \`users\` ADD COLUMN ...` (MySQL 8.0 does **not** support `ADD COLUMN IF NOT EXISTS`). It is a one-time manual upgrade after `001`, `002`, and `003`.
- **DDL implicit commit:** MySQL 8 DDL triggers implicit commits and is not transactional; `ALTER TABLE` on `users` sets `requires_table_rebuild: true` in the planner.
- **Safety gate:** Never executed automatically. Always run manually after taking and verifying a backup:
  ```bash
  python -m database.migration_runner plan
  python -m database.migration_runner upgrade --confirm-backup
  ```
- **Destructive operations:** None (`has_destructive: false`).
- **Config flag:** When running MySQL after applying `004_auth_otp_schema.sql`, enable `MYSQL_AUTH_EXTENSIONS_ENABLED=True` in Flask config so `UserRepository` selects and enforces `email_verified`, `email_verified_at`, `pending_email`, and `approval_status`.

## Security & Preservation Guarantees
- **Custom 6-digit email OTP:** Generated via `secrets.randbelow(1_000_000)`, stored as `otp_salt` + HMAC-SHA256 digest bound to user, email, and purpose; verified with `hmac.compare_digest`. Plaintext OTPs are never stored, logged, returned, or sent to Gemini.
- **Gmail delivery honesty:** `UnconfiguredEmailOtpSender` returns `DELIVERY_UNAVAILABLE` and immediately invalidates the undelivered OTP so it can never be redeemed or falsely mark an email verified.
- **No blanket admin exemption:** Expired accounts fail closed in `AuthUser`, `auth_mysql_service`, and `authorization_mysql_service`.
- **Session revocation:** `logout_and_revoke_mysql`, `deactivate_user_mysql`, and `reset_password_with_otp` increment `session_version`; `load_auth_user_from_mysql` fails closed when the session claim is missing or stale.
- **Audit logging note:** Existing SQLite auth routes still write `audit_logs` via SQLAlchemy `record_audit_event`. In `mysql` mode, audit log persistence awaits the Phase 3+ MySQL audit repository; auth routes do not mix cross-backend writes.
- **No unrequested UI or route changes:** Existing app only defines `/login`, `/setup`, and `/logout`. Ordinary registration, approval, deactivation, OTP verification, email replacement, and password-reset workflows live in the PyMySQL service layer without altering existing templates or API contracts.
- **Contact verification preserved:** `app/services/verification_service.py` and contact routes in `app/routes/dashboard.py` remain untouched.
