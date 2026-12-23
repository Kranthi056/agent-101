# Phase 5.1 — Local Environment & MySQL 8 Setup Guide

## 1. Phase 5.1 Defects Fixed During Audit

1. **`app/__init__.py` (`monitoring-run` CLI error message):** Corrected `--run-once` to `--once` so the guidance matches the actual flag implemented on `scheduler_worker.py` (all four workers accept `--once` and `--status`).
2. **`.env.example`:** Added Phase 4.8.2 variables `OTP_HMAC_SECRET=` (blank secret placeholder) and `ALLOW_LEGACY_SHA256_VERIFY=true` used by `app/services/contact_mysql_service.py`.

## 2. Prerequisites

- Python **3.10+** (verified on Python **3.11.2** in sandbox).
- MySQL **8.0+** server (`utf8mb4` character set).
- Optional for Firebase Admin/RTDB/FCM live features: `firebase-admin` (dynamically imported in `app/services/firebase_service.py`; not bundled in `requirements.txt`).
- Note: `gemini_chat_service.py` uses Python stdlib `urllib.request`, requiring no additional AI SDK.

## 3. MySQL 8 Database Creation (Run Once as MySQL Admin)

```sql
CREATE DATABASE IF NOT EXISTS renewal_agent
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

CREATE USER IF NOT EXISTS 'renewal_agent_user'@'127.0.0.1'
  IDENTIFIED BY '<STRONG_LOCAL_PASSWORD>';

GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, REFERENCES, DROP
  ON renewal_agent.*
  TO 'renewal_agent_user'@'127.0.0.1';

FLUSH PRIVILEGES;
```

> Use a dedicated least-privilege application account in production (revoke `CREATE`, `ALTER`, `DROP` after migrations if your operations policy uses a separate migration account).

## 4. Environment Setup — Windows PowerShell

```powershell
# 1. Create and activate virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install pinned dependencies
python -m pip install --upgrade pip
pip install -r requirements.txt
# Optional for Firebase Admin / RTDB / FCM:
# pip install firebase-admin

# 3. Create .env from template (never commit .env)
Copy-Item .env.example .env

# 4. Generate strong secrets (paste output into .env)
python -c "import secrets; print('SECRET_KEY=' + secrets.token_urlsafe(48))"
python -c "import secrets; print('OTP_HMAC_SECRET=' + secrets.token_urlsafe(48))"
python -c "from cryptography.fernet import Fernet; print('GMAIL_TOKEN_ENCRYPTION_KEY=' + Fernet.generate_key().decode())"
python -c "from cryptography.fernet import Fernet; print('PUSH_ENCRYPTION_KEY=' + Fernet.generate_key().decode())"
```

## 5. Environment Setup — GitHub Codespaces / Linux Bash

```bash
# 1. Create and activate virtual environment
python3 -m venv .venv
source .venv/bin/activate

# 2. Install dependencies
python -m pip install --upgrade pip
pip install -r requirements.txt
# Optional for Firebase Admin / RTDB / FCM:
# pip install firebase-admin

# 3. Create .env from template (never commit .env)
cp .env.example .env

# 4. Generate strong secrets
python -c "import secrets; print('SECRET_KEY=' + secrets.token_urlsafe(48))"
python -c "import secrets; print('OTP_HMAC_SECRET=' + secrets.token_urlsafe(48))"
python -c "from cryptography.fernet import Fernet; print('GMAIL_TOKEN_ENCRYPTION_KEY=' + Fernet.generate_key().decode())"
python -c "from cryptography.fernet import Fernet; print('PUSH_ENCRYPTION_KEY=' + Fernet.generate_key().decode())"
```

## 6. Minimum `.env` Configuration for Local MySQL Mode

```ini
DATABASE_BACKEND=mysql
MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
MYSQL_DATABASE=renewal_agent
MYSQL_USER=renewal_agent_user
MYSQL_PASSWORD=<YOUR_LOCAL_MYSQL_PASSWORD>
MYSQL_CHARSET=utf8mb4
MYSQL_AUTH_EXTENSIONS_ENABLED=false   # Set to true AFTER migration 004+ is applied
MYSQL_POOL_SIZE=5
MYSQL_POOL_MAX_OVERFLOW=5
MYSQL_POOL_TIMEOUT=30
MYSQL_POOL_RECYCLE=1800

SECRET_KEY=<GENERATED_SECRET>
OTP_HMAC_SECRET=<GENERATED_SECRET>
ALLOW_LEGACY_SHA256_VERIFY=true
SESSION_COOKIE_SECURE=false           # Local HTTP only; MUST be true in production HTTPS
RETENTION_DAYS=10
DISPLAY_TIMEZONE=Asia/Kolkata
```

## 7. Safe Migration Workflow (001–007)

```bash
# Step 1: Preview migration plan (read-only)
python -m database.migration_runner plan

# Step 2: Apply pending migrations (only after verifying target DB & backup)
python -m database.migration_runner upgrade --confirm-backup

# Step 3: Verify migration status & checksums
python -m database.migration_runner status

# Step 4: Now enable auth extensions in .env:
#   MYSQL_AUTH_EXTENSIONS_ENABLED=true
```

### Recorded Migration Checksums (`001`–`007`)

| File | SHA-256 |
| :--- | :--- |
| `001_initial_schema.sql` | `c2700a55211c797b936a068d7b1f05b7fd898c34f4f6c10bbc18e760e39d9d9e` |
| `002_authentication_schema.sql` | `6e325c8f495b3d31a1d2cc9a2643b9b247c5f01378b6589b5f0a8e73cbc5963e` |
| `003_operational_schema.sql` | `0d3f26bb10d58dc487a9d4790b4a352756b2018bd04ad6185aac9472d734b4f6` |
| `004_auth_otp_schema.sql` | `c5fdfd9f483162502c13fafe7044887298e97e9083fa4dcbfe7001562f649c62` |
| `005_asset_workbook_concurrency.sql` | `411652b665131a1babf175e8a7853f09306a20a2229de0b65852b968d747f203` |
| `006_monitoring_jobs_schema.sql` | `97c5d699be98935e073482f28beed227a004834d53e5f5187ff89333f89c09c9` |
| `007_phase4_4_to_4_8_schema.sql` | `4658df970e5ca8740e9d5a716f5208fe29de4a55afda9515b659fb84fa4597ed` |

## 8. Non-Destructive Diagnostic & Validation Commands

```bash
# 1. Environment diagnostic (pure stdlib, secrets redacted)
python scripts/diagnose_env.py --text
python scripts/diagnose_env.py

# 2. Live MySQL 8 validation (read-only: version, 35 tables, checksums, FKs, indexes, pool)
python scripts/validate_mysql.py

# 3. Bootstrap first Super Admin (MySQL mode)
flask --app run.py create-admin

# 4. Run Flask app & check health endpoint
python run.py
# GET http://127.0.0.1:5000/health
# GET http://127.0.0.1:5000/api/admin/health  (authenticated ADMIN/SUPER_ADMIN)
```

## 9. Sandbox Diagnostic Baseline (Actual Output)

- `python3 scripts/diagnose_env.py` → exit `2` (`BLOCKED`):
  - Python `3.11.2` (`meets_minimum_3_10: true`).
  - Migrations `001`–`007`: **7/7 PASS** (exact SHA-256 match).
  - Process/worker entry points: **5/5 present**, all 4 workers support `--once` and `--status`.
  - Directories (`app`, `database`, `database/migrations`, `docs`, `scripts`, `tests`, `storage`): all accessible (`storage` writable).
  - Blocker: `0/20` packages from `requirements.txt` installed inside AI Studio sandbox (`optional` `firebase-admin` also not installed).
  - `secrets_redacted: true`.
- `python3 scripts/validate_mysql.py` → exit `2` (`BLOCKED`):
  - `DATABASE_BACKEND is 'UNSET'` inside sandbox; no live MySQL 8 server is running.

## 10. Troubleshooting Matrix

| Symptom | Root Cause | Fix |
| :--- | :--- | :--- |
| `DatabaseConfigurationError: missing MYSQL_*` | `DATABASE_BACKEND=mysql` with incomplete `.env` | Populate `MYSQL_HOST`, `MYSQL_PORT`, `MYSQL_DATABASE`, `MYSQL_USER`, `MYSQL_PASSWORD` |
| `ModuleNotFoundError: pymysql` / `dbutils` | Virtualenv inactive or deps uninstalled | Activate `.venv`, run `pip install -r requirements.txt` |
| `Access denied for user` | Wrong password or host grant mismatch (`localhost` vs `127.0.0.1`) | Verify grant matches `MYSQL_HOST` (`127.0.0.1`) |
| `OTP_HMAC_SECRET` / secret error on contact verify | Both `OTP_HMAC_SECRET` and `SECRET_KEY` empty | Set strong random values in `.env` |
| `MYSQL_AUTH_EXTENSIONS_ENABLED` missing columns | Flag set `true` before applying migration `004` | Apply migrations `001`–`007` first, then set flag to `true` |
| `CHECKSUM_MISMATCH` in `schema_migrations` | Edited migration SQL after applying | Restore original migration file; create a new numbered migration instead |
