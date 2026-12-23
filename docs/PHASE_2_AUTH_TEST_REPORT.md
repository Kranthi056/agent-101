# Phase 2 — Authentication & Authorization Test Report

> **Important:** Live MySQL 8 integration testing, `pytest`, Flask runtime testing, and live Gmail OAuth OTP delivery are **BLOCKED BY ENVIRONMENT** (this container has Python `3.11.2`, no `pip`, no `pytest`, no `Flask`, no `SQLAlchemy`, no `dotenv`, no `PyMySQL`, no `DBUtils`, no `werkzeug`, and no reachable MySQL 8 server). All passing Python unit tests below used **mocked/in-memory repositories** and injected password hashers/senders.

## Verification Commands & Exact Results

### 1. Python Syntax Compilation (`py_compile`)
Command:
```bash
python3 -m py_compile \
  app/__init__.py app/routes/auth.py \
  app/repositories/__init__.py app/repositories/base_repository.py \
  app/repositories/schema_version_repository.py app/repositories/user_repository.py \
  app/repositories/auth_otp_repository.py app/repositories/authorization_repository.py \
  app/security/__init__.py app/security/auth_user.py \
  app/services/auth_mysql_service.py app/services/auth_otp_service.py \
  app/services/authorization_mysql_service.py database/migration_runner.py \
  tests/database/test_user_repository.py tests/database/test_migration_runner.py \
  tests/database/test_auth_otp_service.py tests/database/test_auth_mysql_service.py \
  tests/database/test_authorization_mysql_service.py
```
Result: **PASS** (exit code `0`, `PY_COMPILE_OK`).

### 2. Offline MySQL Migration Plan (stdlib-only)
Command:
```bash
python3 -m database.migration_runner plan
```
Result: **PASS** (exit code `0`):
- `total_files`: `4`
- `applied_count`: `0`
- `pending_count`: `4`
- `has_destructive`: `false`
- `001_initial_schema.sql`: 7 statements, `requires_table_rebuild: false`
- `002_authentication_schema.sql`: 6 statements, `requires_table_rebuild: true`
- `003_operational_schema.sql`: 18 statements, `requires_table_rebuild: false`
- `004_auth_otp_schema.sql`: 2 statements (`ALTER TABLE users`, `CREATE TABLE IF NOT EXISTS auth_email_otps`), `requires_table_rebuild: true`
- Checksum (`004`): `c5fdfd9f483162502c13fafe7044887298e97e9083fa4dcbfe7001562f649c62`

### 3. Direct `unittest` Discovery (without stubbing `app/__init__.py`)
Command:
```bash
python3 -m unittest discover -s tests/database -v
```
Result: **28 run, 21 passed, 7 import errors** (exit code `1`).
Cause: importing `app.repositories.*`, `app.security.*`, or `app.services.*` triggers `app/__init__.py` line 6 (`from dotenv import load_dotenv`), which is not installed in this container.

### 4. Isolated Full `unittest` Suite (in-memory `app` & `app.services` namespace stub in CLI only)
Command:
```bash
python3 -c "<namespace stub for app & app.services> + unittest discover tests/database"
```
Result:
- **Initial run:** `56 run, 1 failure` — caught real ordering bug in `authorize_user_message()` where `not user.is_authenticated` ran before retention expiry, returning `AUTH_UNKNOWN_SENDER` instead of `AUTH_EXPIRED_USER`.
- **Fix applied:** Reordered `authorize_user_message()` to check `user is None or is_anonymous`, then `_is_user_accessible()` (`AUTH_EXPIRED_USER`), then `is_active` (`AUTH_DISABLED_CONTACT`), then `is_authenticated`.
- **Final run:** **56/56 PASSED (`failures=0, errors=0, skipped=0`, `1.138s`)**.

Breakdown:
- `test_auth_mysql_service.py`: 3 tests (bootstrap lock & setup token, ordinary registration privilege block + duplicate email + pending login denial, admin approval + session_version claim check + logout revocation + deactivation & self-deactivation guard)
- `test_auth_otp_service.py`: 7 tests (6-digit format & HMAC binding, issue/verify/single-use replay block without plaintext storage, unconfigured Gmail `DELIVERY_UNAVAILABLE` invalidation, 5-attempt lockout, cooldown/superseding/hourly rate limit/expiry, email replacement preserves old email until verified + conflict block, password reset weak-password guard & `session_version` revocation)
- `test_authorization_mysql_service.py`: 4 tests (designation ignored & asset scoping, expired admin has no blanket exemption, email verification never authorizes phone channel, contact asset scope/disabled/expired/unverified denial + audit callback)
- Phase 1 test modules (`test_auth_user`, `test_base_repository`, `test_connection`, `test_database_health`, `test_migration_runner`, `test_mysql_config`, `test_pool`, `test_transaction`, `test_user_repository`): 42 tests (**42/42 PASS**, `test_repo_migrations_discover_all_31_tables_offline` updated for `004`).

### 5. Zero-ORM Import Check on MySQL Track
Command:
```bash
grep -rnIE '(sqlalchemy|flask_sqlalchemy|flask_migrate|alembic|db\.session)' \
  database/ app/repositories/ app/security/ \
  app/services/auth_mysql_service.py app/services/auth_otp_service.py \
  app/services/authorization_mysql_service.py
```
Result: **0 ORM imports**. Only match is the status string literal `database/health.py:37: "mode": "active_legacy_sqlalchemy"`.

### 6. External Commands Required for Live Integration Verification
Run in an environment with Python 3.11+, `requirements.txt` installed, and a dedicated MySQL 8.0 test database:
```bash
pip install -r requirements.txt
DATABASE_BACKEND=mysql python -m database.migration_runner plan
DATABASE_BACKEND=mysql python -m database.migration_runner upgrade --confirm-backup
pytest tests/database -v
```
