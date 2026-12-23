# MySQL 8 Setup Guide (Phase 3.1)

> **Updated in Phase 3.1:** See also the root [`MYSQL_SETUP.md`](../MYSQL_SETUP.md), [`LOCAL_DEVELOPMENT_SETUP.md`](../LOCAL_DEVELOPMENT_SETUP.md), and [`EXTERNAL_SERVICE_CONFIGURATION.md`](../EXTERNAL_SERVICE_CONFIGURATION.md).
>
> Setting `DATABASE_BACKEND=mysql` now isolates SQLAlchemy/Flask-SQLAlchemy/Flask-Migrate initialization strictly to SQLite mode, disables automatic SQLite fallback, and enables the Phase 3.1 PyMySQL repositories, pool recycling, audit logging, and 10-day retention service. **Phase 4** (workers, monitoring, chat jobs, Gmail polling, push delivery) has not been started.

## 1. Prerequisites

- Python **3.11+**
- **MySQL 8.0+** server (`utf8mb4` / `utf8mb4_unicode_ci`)
- Dependencies from `requirements.txt` (includes `PyMySQL>=1.1.1,<2.0`, `DBUtils>=3.1.0,<4.0`, `python-dotenv`, `Flask`, `Flask-Login`, `openpyxl`)

```powershell
# Windows PowerShell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

```bash
# Linux / macOS
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 2. Create Database & Least-Privilege User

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

## 3. Environment Configuration

Copy `.env.example` to `.env` (never commit `.env` or real secrets):

```env
DATABASE_BACKEND=mysql
DB_BACKEND=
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
MYSQL_AUTH_EXTENSIONS_ENABLED=false

MYSQL_POOL_SIZE=5
MYSQL_POOL_MAX_OVERFLOW=5
MYSQL_POOL_TIMEOUT=30
MYSQL_POOL_RECYCLE=1800
```

## 4. Verify Offline Migration Plan & Apply to Live MySQL 8

```bash
python -m database.migration_runner plan
```

Once connected to a real MySQL 8 server with `DATABASE_BACKEND=mysql`:

```bash
python -m database.migration_runner status
python -m database.migration_runner upgrade --confirm-backup
```

After migration `004_auth_otp_schema.sql` completes, set `MYSQL_AUTH_EXTENSIONS_ENABLED=true`.
