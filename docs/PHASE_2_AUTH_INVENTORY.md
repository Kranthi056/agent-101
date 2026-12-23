# Phase 2 Authentication & Authorization Inventory

**Repository:** `Kranthi056/agent5`  
**Phase:** Phase 2 — Authentication & Authorization Migration to PyMySQL (Dual-Track, Non-Breaking)

---

## 1. Phase 1 Prerequisite Verification

Verified present and implemented (non-placeholder):
- `database/config.py`, `database/connection.py`, `database/pool.py`, `database/transaction.py`, `database/exceptions.py`, `database/health.py`
- `database/migration_registry.py`, `database/migration_runner.py`, `database/migrations/001..003_*.sql` (30 tables)
- `app/repositories/base_repository.py`, `app/repositories/schema_version_repository.py`, `app/repositories/user_repository.py`
- `app/security/auth_user.py` (`AuthUser`)
- Phase 1 test suite (`tests/database/`, 42/42 mocked unit tests passing)

---

## 2. Existing Authentication & Authorization Code Inventory

| Existing File | Existing Function / Route | Existing ORM Dependency | Target PyMySQL Repository / Service | Schema Fields Required | Status / Notes |
|---|---|---|---|---|---|
| `app/models/user.py` | `User`, `UserRole`, `ADMIN_ROLES`, `VIEW_ROLES` | `db.Model`, `db.Column`, `db.relationship` | `UserRepository` + `AuthUser` | `id`, `username`, `email`, `full_name`, `password_hash`, `role`, `is_active`, `created_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`, `last_login_at` | Preserved for SQLite runtime |
| `app/__init__.py` | `load_user(user_id)` | `db.session.get(User, int(user_id))` | `UserRepository.find_by_id` + `AuthUser.from_row` | `users.*` + optional `session_version` | Dual-backend dispatch wired when `DATABASE_BACKEND=mysql` |
| `app/routes/auth.py` | `GET/POST /login` | `db.session.commit()` (audit log) | `auth_mysql_service.authenticate_user_mysql` | `users.*` + `session_version` | Preserves route, form, redirects, CSRF |
| `app/routes/auth.py` | `POST /setup` | `db.session.commit()` (audit log) | `auth_mysql_service.bootstrap_first_admin_mysql` | `users.*` + `session_version` | Locked once valid admin exists |
| `app/routes/auth.py` | `POST /logout` | `db.session.commit()` (audit log) | `logout_user()` + `session.clear()` + optional `UserRepository.increment_session_version` | `users.session_version` | Invalidates active session |
| `app/services/auth_service.py` | `has_valid_admin`, `has_any_user`, `sync_env_admin_if_configured`, `create_super_admin_record`, `bootstrap_first_admin`, `authenticate_user` | `User.query`, `db.session.add`, `db.session.commit` (10 hits) | `UserRepository` + `app/services/auth_mysql_service.py` | `users.*` + `session_version` | Original kept intact for SQLite; MySQL service added |
| `app/services/authorization_service.py` | `get_permitted_asset_codes_for_user`, `contact_has_asset_access`, `authorize_agent_message`, `authorize_user_message` | `AssetAccessAssignment.query`, `AuthorisedContact.query`, `func`, `or_` (5 hits) | `AuthorizationRepository` + `app/services/authorization_mysql_service.py` | `asset_access_assignments.*`, `authorised_contacts.*` | Original kept intact for SQLite; MySQL service added |
| `app/services/verification_service.py` | Contact email token & phone OTP verification | `AuthorisedContact.query`, `ContactVerificationChallenge.query`, `db.session` (61 hits) | Deferred (Phase 3/contact migration) — contact workflow preserved | `authorised_contacts.*`, `contact_verification_challenges.*` | Not altered in Phase 2 to avoid breaking active contact UI/API |
| `app/routes/dashboard.py` | `/contacts`, `/api/contacts*`, `/verify/email/<token>`, `/api/verify/email`, `/api/access/assets-catalog` | Mixed SQLAlchemy dashboard/contact queries | Deferred to contact/dashboard batch | `authorised_contacts`, `contact_verification_challenges`, `asset_access_assignments` | Unchanged to preserve API contracts |

---

## 3. Gaps Identified Between Current Repo & Requested Auth Capabilities

1. **No existing public `/register` or `/password-reset` Flask routes exist** in `app/routes/auth.py` (which only defines `/login`, `/setup`, `/logout`). To honor the non-breaking preservation rules, no routes or UI forms are added/altered in `app/routes/auth.py`. Instead, the underlying PyMySQL repository + service functions (`register_ordinary_user_mysql`, `approve_user_account_mysql`, `request_email_otp`, `verify_email_otp`, `reset_password_with_otp`) are implemented cleanly in `app/services/auth_mysql_service.py` and `app/services/auth_otp_service.py`.
2. **No existing user-level 6-digit email OTP table exists** (existing `contact_verification_challenges` belongs to `authorised_contacts`). Added manual non-destructive migration `database/migrations/004_auth_otp_schema.sql` defining `auth_email_otps` plus additive nullable/defaulted columns on `users` (`email_verified`, `email_verified_at`, `pending_email`, `approval_status`).
3. **Existing `users` table in SQLite lacks `session_version`, `email_verified`, `email_verified_at`, `pending_email`, and `approval_status`.** `UserRepository` supports both legacy 12-col rows, `002` 13-col rows, and `004` 17-col rows via explicit constructor flags without inventing fields on SQLite.
4. **No live Gmail credentials or MySQL 8 server exist in this environment.** `AuthOtpService` uses an explicit `EmailOtpSender` protocol defaulting to `UnconfiguredEmailOtpSender` (reports `DELIVERY_UNAVAILABLE` honestly and never marks an email verified without real delivery + OTP verification).
