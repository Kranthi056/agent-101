# Phase 1 to 4.8.1 — Final Cross-Phase Integration Audit

**Status:** Offline remediation and static/unit verification complete. **Not verified for production deployment** (no live MySQL 8 server, Flask runtime dependencies, or live external provider credentials exist in this environment).

## 1. Architecture & ORM Isolation Audit

- **MySQL backend initialization (`app/__init__.py`)**: When `DATABASE_BACKEND=mysql`, initializes the PyMySQL + DBUtils pool strictly via `MySQLConfig.from_env(enforce_backend_mysql=True)` and skips `db.init_app`, `migrate.init_app`, and `from app import models`.
- **Repositories (`app/repositories/*.py`)**: Zero SQLAlchemy, Flask-SQLAlchemy, Flask-Migrate, Alembic, `app.models`, or `app.extensions` imports anywhere (verified via AST scan).
- **MySQL services (`app/services/*mysql*.py`)**: Zero SQLAlchemy/ORM/Flask-SQLAlchemy imports anywhere (verified via AST scan).
- **Dashboard blueprint (`app/routes/dashboard.py`)**: Zero top-level ORM imports; zero ORM or SQLite symbols referenced inside any `if _is_mysql_mode():` branch (24+ branches scanned via AST).
- **Workers (`chat_worker.py`, `monitoring_worker.py`, `notification_worker.py`, `scheduler_worker.py`)**: Zero top-level ORM imports; each refuses SQLite fallback when `DATABASE_BACKEND=mysql`.
- **Route blueprints top-level ORM scan**:
  - **Clean (0 top-level ORM imports):** `__init__.py`, `auth.py`, `dashboard.py`, `firebase_realtime.py`, `gmail_notifications.py`, `messages.py`, `monitoring.py`, `push_notifications.py`, `ssl_monitoring.py`, `workbooks.py`.
  - **Existing findings (out of Phase 4.8.1 dashboard scope, preserved intentionally):**
    - `app/routes/domain_renewals.py:8`: `from app.models.user import ADMIN_ROLES, VIEW_ROLES`
    - `app/routes/renewal_agent.py:18-19`: `from app.models.contact import AuthorisedContact`, `from app.models.user import ADMIN_ROLES, VIEW_ROLES`
- **Flask CLI commands finding (`app/__init__.py:293-350`)**:
  - `monitoring-run`, `monitoring-status`, `notifications-run-once`, and `notifications-status` still invoke legacy SQLite services (`monitoring_service`, `email_delivery_service`, `push_delivery_service`) without `DATABASE_BACKEND=mysql` branches. Use the dedicated standalone workers (`scheduler_worker.py`, `monitoring_worker.py`, `notification_worker.py`, `chat_worker.py`) when running in MySQL mode.

## 2. Migration Integrity (`database/migrations/001`–`007`)

No migration files were modified in Phase 4.8.1. Offline verification via `python3 -m database.migration_runner plan` returned `EXIT 0`, `total_files: 7`, `has_destructive: false`:

| Version | Filename | Statements | SHA-256 Checksum |
|---|---|---|---|
| `001` | `001_initial_schema.sql` | 7 | `c2700a55211c797b936a068d7b1f05b7fd898c34f4f6c10bbc18e760e39d9d9e` |
| `002` | `002_authentication_schema.sql` | 6 | `6e325c8f495b3d31a1d2cc9a2643b9b247c5f01378b6589b5f0a8e73cbc5963e` |
| `003` | `003_operational_schema.sql` | 18 | `0d3f26bb10d58dc487a9d4790b4a352756b2018bd04ad6185aac9472d734b4f6` |
| `004` | `004_auth_otp_schema.sql` | 2 | `c5fdfd9f483162502c13fafe7044887298e97e9083fa4dcbfe7001562f649c62` |
| `005` | `005_asset_workbook_concurrency.sql` | 2 | `411652b665131a1babf175e8a7853f09306a20a2229de0b65852b968d747f203` |
| `006` | `006_monitoring_jobs_schema.sql` | 2 | `97c5d699be98935e073482f28beed227a004834d53e5f5187ff89333f89c09c9` |
| `007` | `007_phase4_4_to_4_8_schema.sql` | 7 | `4658df970e5ca8740e9d5a716f5208fe29de4a55afda9515b659fb84fa4597ed` |

## 3. 10-Day Retention Policy Reconciliation

- Migrations `001`–`007` define **34 operational tables** (`CREATE TABLE IF NOT EXISTS`).
- `schema_migrations` is created by `database/migration_runner.py` and is explicitly **exempt** from retention purging (34 purged + 1 exempt = 35 total schema tables).
- Cross-check confirmed **0 missing tables** in `app/services/retention_mysql_service.py` (verified both by regex/AST script and `test_covers_all_34_application_tables_and_exempts_schema_migrations`).
- All new Phase 4.8.1 contact records, contact asset assignments, and verification challenges enforce `expires_at` capped at `<= 10 days` and `<= parent contact expires_at`.

## 4. Security & Authorization Findings

- All dashboard API routes enforce server-side authentication and role checks (`VIEW_ROLES` or `ADMIN_ROLES`) plus asset-scope filtering (`user_has_all_assets` / `get_permitted_asset_codes_for_user`) before returning data.
- `api_verify_email` only consumes single-use hashed email tokens on `POST`, never on `GET /verify/email/<token>`.
- `contact_mysql_service` stores only salted SHA-256 hashes of tokens/OTPs, compares with `hmac.compare_digest`, never returns plaintext secrets, enforces cooldown/hourly limits and attempt lockout, requires confirmation + reason to disable verified contacts, and blocks direct overwrite of verified emails/phones without the Replacement Identity workflow.
- `pending_verification_mysql_service` enforces self-approval denial, atomic conditional status claims, immutable `original_domain_purchase_date`, strict Domain/SSL separation, and submitter-or-approver authorization for `CANCEL`.
- All MySQL repository queries use parameterized `%s` placeholders and strict column allowlists.
- Note: `api_contacts_verify_request` currently returns `NOT_CONFIGURED` honestly until a real Gmail/SMS provider adapter is wired into the MySQL contact verification path.

## 5. Remaining Items Required Before Production Cutover

1. Install Python dependencies from `requirements.txt` in the target runtime environment.
2. Provision MySQL 8 and execute `python3 -m database.migration_runner upgrade --confirm-backup` manually after backup verification.
3. Run live MySQL 8 integration tests, concurrent worker lock/claim tests, and retention purge verification.
4. Configure and verify real credentials for Gemini, Gmail OAuth 2.0, Firebase Admin/RTDB, and Web Push VAPID/FCM.
5. Refactor top-level `app.models` imports out of `app/routes/domain_renewals.py` and `app/routes/renewal_agent.py` if strict zero-ORM module-import mode is needed when SQLAlchemy is uninstalled.
6. Add MySQL branches to the 4 legacy Flask CLI commands in `app/__init__.py` (or deprecate them in favor of the standalone worker entrypoints).
