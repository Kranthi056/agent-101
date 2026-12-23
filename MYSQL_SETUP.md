# MySQL 8 Setup Guide (Phase 3.1)

This guide configures the additive **PyMySQL + DBUtils + MySQL 8** backend alongside the preserved SQLite legacy compatibility backend. Setting `DATABASE_BACKEND=mysql` activates the MySQL stack with **zero automatic fallback to SQLite** and guards all SQLAlchemy initialization strictly to `DATABASE_BACKEND=sqlite`.

> **Important:** Phase 3.1 remediates Phases 1–3 blockers (SQLAlchemy isolation, pool recycling, workbook export/merge parity, OTP transaction integrity, audit logging, and 10-day retention across all 31 application tables). **Phase 4** (workers, monitoring, chat jobs, Gmail polling, push delivery) has not been started. Never commit `.env` or real credentials.

## 1. Prerequisites

- Python **3.11+**
- **MySQL 8.0+** server (`utf8mb4` / `utf8mb4_unicode_ci`)
- Dependencies listed in `requirements.txt` (includes `PyMySQL>=1.1.1,<2.0`, `DBUtils>=3.1.0,<4.0`, `python-dotenv`, `Flask`, `Flask-Login`, `openpyxl`)

Install dependencies:

- **Windows (PowerShell):**
  ```powershell
  python -m venv .venv
  .\.venv\Scripts\Activate.ps1
  python -m pip install --upgrade pip
  pip install -r requirements.txt
  ```
- **Linux / macOS (Bash):**
  ```bash
  python3 -m venv .venv
  source .venv/bin/activate
  pip install --upgrade pip
  pip install -r requirements.txt
  ```

## 2. Create Database & Least-Privilege User

Connect as a MySQL admin user and create both the main database and a separate disposable database for integration tests (never point destructive tests at real data):

```sql
CREATE DATABASE renewal_agent
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

CREATE USER 'renewal_agent_user'@'localhost' IDENTIFIED BY '<strong-random-password>';

GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, REFERENCES
  ON renewal_agent.*
  TO 'renewal_agent_user'@'localhost';

CREATE DATABASE renewal_agent_test
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, REFERENCES
  ON renewal_agent_test.*
  TO 'renewal_agent_user'@'localhost';

FLUSH PRIVILEGES;
```

## 3. Environment Variables

Copy `.env.example` to `.env` and fill in values locally (leave secrets out of version control):

```env
# Primary selector (DB_BACKEND is accepted as a compatibility alias when unset)
DATABASE_BACKEND=mysql
DB_BACKEND=

# Do NOT set DATABASE_URL or SQLALCHEMY_DATABASE_URI to a sqlite: URL in MySQL mode
SQLALCHEMY_DATABASE_URI=
DATABASE_URL=

MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
MYSQL_DATABASE=renewal_agent
MYSQL_USER=renewal_agent_user
MYSQL_PASSWORD=<your-password>
MYSQL_CHARSET=utf8mb4
MYSQL_CONNECT_TIMEOUT=10
MYSQL_READ_TIMEOUT=30
MYSQL_WRITE_TIMEOUT=30

# Enable ONLY after migration 004_auth_otp_schema.sql has been applied
MYSQL_AUTH_EXTENSIONS_ENABLED=false

# Connection pool (DBUtils.PooledDB)
MYSQL_POOL_SIZE=5
MYSQL_POOL_MAX_OVERFLOW=5
MYSQL_POOL_TIMEOUT=30
MYSQL_POOL_RECYCLE=1800
```

## 4. Verify Offline Migration Plan

Before connecting to a live server, verify all 5 SQL migration files and SHA-256 checksums:

```bash
python -m database.migration_runner plan
```

Expected: `total_files: 5` (`001` through `005`), `has_destructive: false`.

| Version | File | Purpose |
| --- | --- | --- |
| `001` | `001_initial_schema.sql` | 7 core system/workbook/asset tables |
| `002` | `002_authentication_schema.sql` | 5 auth, access, and `audit_logs` tables |
| `003` | `003_operational_schema.sql` | 18 monitoring, renewal, chat, push, Gmail, notification tables |
| `004` | `004_auth_otp_schema.sql` | `auth_email_otps` + identity-verification columns |
| `005` | `005_asset_workbook_concurrency.sql` | Optimistic-locking version & concurrency columns |

Total schema: **31 application tables + `schema_migrations` = 32 tables**.

## 5. Apply Migrations to Live MySQL 8

After verifying a database backup (MySQL DDL triggers implicit commits and cannot be rolled back):

```bash
python -m database.migration_runner status
python -m database.migration_runner upgrade --confirm-backup
```

Only after migration `004_auth_otp_schema.sql` is applied, set `MYSQL_AUTH_EXTENSIONS_ENABLED=true` in `.env`.

## 6. Runtime Health Verification (5 Separate States)

The health module (`database/health.py`) reports five distinct states so configuration or migration gaps are never disguised as operational readiness:

1. `code_imported` — database package modules load cleanly.
2. `config_validated` — required MySQL env vars are present and no `sqlite:` URL conflicts exist.
3. `mysql_connected` — live TCP/DBAPI connection succeeds via `PooledDB`.
4. `migrations_completed` — `schema_migrations` contains all 5 expected migration versions.
5. `operational` — all previous states are true and the pool is ready to serve requests.

## 7. Legacy SQLite Compatibility

To run the preserved legacy SQLite backend without altering existing SQLite databases or records:

```env
DATABASE_BACKEND=sqlite
SQLALCHEMY_DATABASE_URI=sqlite:///storage/database/renewal_agent.db
```

In MySQL mode, `flask init-db` is intentionally blocked and directs you to `python -m database.migration_runner upgrade --confirm-backup`.
