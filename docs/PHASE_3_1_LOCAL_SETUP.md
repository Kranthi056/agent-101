# Phase 3.1 — Local Setup & 5-State Runtime Checklist

Quick checklist for verifying a local workstation running `DATABASE_BACKEND=mysql`. Full step-by-step instructions live in [`MYSQL_SETUP.md`](../MYSQL_SETUP.md), [`LOCAL_DEVELOPMENT_SETUP.md`](../LOCAL_DEVELOPMENT_SETUP.md), and [`EXTERNAL_SERVICE_CONFIGURATION.md`](../EXTERNAL_SERVICE_CONFIGURATION.md).

## 5 Separate Runtime States (`database/health.py`)

| # | State Key | Meaning | How to Verify Locally |
| --- | --- | --- | --- |
| 1 | `code_imported` | `database.*` package imports cleanly with zero SQLAlchemy dependencies | `python -c "import database.health; print('ok')"` |
| 2 | `config_validated` | `DATABASE_BACKEND=mysql`, all required `MYSQL_*` vars present, no `sqlite:` URL conflict | `python -c "from database.config import validate_mysql_config; print(validate_mysql_config())"` |
| 3 | `mysql_connected` | Live TCP + auth handshake succeeds through `DBUtils.PooledDB` | `python -m database.migration_runner status` |
| 4 | `migrations_completed` | All 5 migrations (`001`–`005`) recorded in `schema_migrations` | `python -m database.migration_runner upgrade --confirm-backup` |
| 5 | `operational` | States 1–4 are all true and the pool is ready to serve traffic | `python -c "from database.health import check_database_health; print(check_database_health())"` |

## Post-Migration Switch
- Enable `MYSQL_AUTH_EXTENSIONS_ENABLED=true` in `.env` **only after** migration `004_auth_otp_schema.sql` has succeeded.
- Bootstrap the initial super admin with `flask --app run:app create-admin`.
- Confirm legacy SQLite files under `storage/database/` remain untouched.
