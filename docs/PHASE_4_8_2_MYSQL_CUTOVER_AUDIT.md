# Phase 4.8.2 — MySQL Cutover Readiness & Security Audit

## Cutover Readiness Decision

**`READY WITH DOCUMENTED LIMITATIONS`**

*(Not declared production-ready. Live MySQL 8, installed `requirements.txt` dependencies, and external provider credentials are required for full end-to-end validation in VS Code / GitHub Codespaces.)*

## 1. Repository-Wide Static ORM & Indirect-Import Audit (129 Python Files)

Scanned `app/`, `database/`, and root `*.py` using Python AST inspection against `(sqlalchemy, flask_sqlalchemy, flask_migrate, alembic, app.models, app.extensions)` and top-level imports of legacy SQLite services across routes/workers:

| Category | Description | Count | Details |
|---|---|---|---|
| **A** | Verified pure-Python / stdlib / MySQL core (no ORM anywhere) | Included in B | Repositories, `database/`, `app/security/`, `workbook_validation_service.py`, `domain_renewal_mysql_service.py`, `contact_mysql_service.py`, etc. |
| **B** | MySQL-safe modules (0 top-level ORM; documented lazy SQLite note only) | **62** | Single lazy note: `app/services/status_service.py:43` (`from app.models.setting import get_setting_value`) runs **only** when `explicit_threshold is None`; all MySQL callers pass an explicit threshold. |
| **C** | Dual-mode routes, app factory, and workers (MySQL path isolated) | **17** | Single top-level import note: `app/__init__.py:12` imports `csrf, login_manager` from `app.extensions` (which instantiates `SQLAlchemy()` / `Migrate()` objects without calling `init_app()` in MySQL mode). Zero ORM calls or SQLite session binding occur in MySQL mode. |
| **D** | Unsafe/indirect ORM or top-level SQLite service leaks in MySQL mode | **0** | All Phase 4.8.2 Category D findings remediated (`domain_renewals.py`, `renewal_agent.py`, `workbooks.py`, `workbook_validation_service.py`, `app/__init__.py` CLI commands, `chat_worker.py`, `notification_worker.py`, `scheduler_worker.py`). |
| **E** | Preserved legacy SQLite models & services (untouched for rollback/SQLite mode) | **50** | Never imported when `DATABASE_BACKEND=mysql`. |

`ROUTE_WORKER_TOP_SQLITE_SVC_LEAKS = []`

## 2. Backend Selection & Fail-Closed Startup Verification

Verified offline against `database/config.py`:
- `DATABASE_BACKEND=mysql` with missing `MYSQL_*` vars → raises `DatabaseConfigurationError` (`Automatic fallback to SQLite is disabled when DATABASE_BACKEND=mysql`).
- Default (unset `DATABASE_BACKEND`) → preserves `sqlite`.
- Unknown backend (e.g., `postgres`) → raises `DatabaseConfigurationError`.
- Routes (`workbooks.py`, `domain_renewals.py`, `renewal_agent.py`, `dashboard.py`) and all 7 CLI commands fail closed if `mysql_pool` is missing in MySQL mode.

## 3. Security Review — OTP & Verification Token Hashing

### `app/services/auth_otp_service.py` (login/email OTP)
- Already uses keyed **HMAC-SHA256** (`compute_otp_hmac`) bound to `(secret_key, salt, user_id, target_email, purpose, otp_code)`. No change required.

### `app/services/contact_mysql_service.py` (upgraded in Phase 4.8.2)
- **Before:** ordinary salted SHA-256 (`hashlib.sha256(f"{salt}:{raw_secret}")`).
- **After:** keyed **HMAC-SHA256** with `hmac_v2:` prefix bound to `(secret_key, salt, contact_id, channel, purpose, target_identity, raw_secret)`.
- Server secret resolved via `OTP_HMAC_SECRET` or `SECRET_KEY` (config or env). **Fails closed (`500`)** if neither is configured when generating new challenges or verifying `hmac_v2:` digests.
- Constant-time comparison via `hmac.compare_digest`.
- **Backward-compatible transition:** unprefixed legacy salted-SHA-256 hashes remain verifiable only when `ALLOW_LEGACY_SHA256_VERIFY` is enabled (defaults to `True` during transition; setting it to `False` rejects legacy digests immediately).
- **Migration implications:** Existing in-flight challenges (10-minute phone OTP / 30-minute email token TTL) naturally expire; after transition, disable `ALLOW_LEGACY_SHA256_VERIFY=false` in `.env` and rotate `OTP_HMAC_SECRET` only during maintenance windows (rotation invalidates open challenges).

## 4. Migration Integrity (Migrations 001–007 Unchanged)

Verified via `python3 -m database.migration_runner plan`:
- `total_files`: `7`, `has_destructive`: `false`.
- Recorded SHA-256 checksums:
  - `001_initial_schema.sql`: `c2700a55211c797b936a068d7b1f05b7fd898c34f4f6c10bbc18e760e39d9d9e`
  - `002_authentication_schema.sql`: `6e325c8f495b3d31a1d2cc9a2643b9b247c5f01378b6589b5f0a8e73cbc5963e`
  - `003_operational_schema.sql`: `0d3f26bb10d58dc487a9d4790b4a352756b2018bd04ad6185aac9472d734b4f6`
  - `004_auth_otp_schema.sql`: `c5fdfd9f483162502c13fafe7044887298e97e9083fa4dcbfe7001562f649c62`
  - `005_asset_workbook_concurrency.sql`: `411652b665131a1babf175e8a7853f09306a20a2229de0b65852b968d747f203`
  - `006_monitoring_jobs_schema.sql`: `97c5d699be98935e073482f28beed227a004834d53e5f5187ff89333f89c09c9`
  - `007_phase4_4_to_4_8_schema.sql`: `4658df970e5ca8740e9d5a716f5208fe29de4a55afda9515b659fb84fa4597ed`

## 5. Known Limitations Before Production Cutover

1. `POST /api/renewal-agent/cases/<id>/reverify` and `POST /api/renewal-agent/chat-submit` return controlled `501 NOT_CONFIGURED` in MySQL mode until automated incoming-message parsing and re-verification pipelines are ported to MySQL.
2. `app/extensions.py` still imports `SQLAlchemy` and `Migrate` at module level via `app/__init__.py:12` (uninitialized in MySQL mode; class instantiation only).
3. `app/services/status_service.py:43` contains a lazy `app.models.setting` import guarded by `explicit_threshold is None`.
4. Live MySQL 8 DDL/DML execution, concurrency locking (`FOR UPDATE`), and external integrations (Gmail OAuth, Gemini API, Firebase Admin/RTDB/FCM, Web Push VAPID) have not been executed inside AI Studio because no live database, installed dependencies, or credentials exist here.
5. `ALLOW_LEGACY_SHA256_VERIFY` should be set to `false` after any pre-upgrade open contact challenges expire.
