# MySQL 8 Foundation Audit — Website, SSL & Domain Renewal Intelligence Agent

**Repository:** `Kranthi056/agent5`  
**Phase:** Phase 1 — Additive PyMySQL + DBUtils + MySQL 8 Foundation  
**Status:** Existing SQLite + SQLAlchemy application remains active and unchanged.

---

## 1. Existing Architecture Summary

- **Runtime:** Python 3.11+ Flask application (`app/__init__.py:create_app`), with standalone worker entrypoints:
  - `run.py` — Flask dev server launcher
  - `chat_worker.py` — durable multi-user AI chat queue worker (`ai_chat_processing` lease)
  - `notification_worker.py` — email, Web Push, and incoming Gmail polling worker
  - `scheduler_worker.py` — daily domain/SSL monitoring scheduler worker
- **Active Database:** SQLite via `Flask-SQLAlchemy` (`db = SQLAlchemy()`) and `Flask-Migrate` / `Alembic` (`migrate = Migrate()`, `render_as_batch=True`).
- **Node/Vite Preview:** Root `package.json`, `index.html`, and `public/` provide an in-memory mock preview UI; untouched in Phase 1.
- **Prior PyMySQL Foundation Check:** Zero existing `pymysql`, `dbutils`, `app/repositories/`, `AuthUser`, or MySQL migration files existed in the imported branch before this phase.

---

## 2. Existing Database Configuration (`app/config.py`)

| Setting | Current Default | Notes |
|---|---|---|
| `SQLALCHEMY_DATABASE_URI` | `sqlite:///<STORAGE_DIR>/database/renewal_agent.db` | Overridden by `DATABASE_URL` |
| `SQLALCHEMY_TRACK_MODIFICATIONS` | `False` | Preserved |
| `SQLALCHEMY_ENGINE_OPTIONS` | `{"pool_pre_ping": True, "connect_args": {"check_same_thread": False, "timeout": 15}}` | SQLite-specific |
| `TestingConfig.SQLALCHEMY_DATABASE_URI` | `sqlite:///:memory:` | Preserved |
| `RETENTION_DAYS` | `10` (clamped `1..10`) | Option B 10-day strict deletion policy |
| `DISPLAY_TIMEZONE` | `Asia/Kolkata` | Preserved |

In `app/__init__.py`, an SQLAlchemy `Engine` connect listener executes `PRAGMA foreign_keys=ON` for SQLite connections only.

---

## 3. Existing Extension Initialization (`app/extensions.py`)

- `db = SQLAlchemy()`
- `migrate = Migrate()`
- `csrf = CSRFProtect()`
- `login_manager = LoginManager()` (`login_view = "auth.login_page"`, `session_protection = "strong"`)

All four extensions remain unchanged in Phase 1.

---

## 4. Existing Authentication & Authorization Design

- **Model:** `app/models/user.py` (`User`, table `users`) inheriting `flask_login.UserMixin` and `db.Model`.
- **Roles (`UserRole` enum):** `SUPER_ADMIN`, `ADMIN`, `VERIFIER`, `VIEWER`.
- **Password hashing:** `werkzeug.security.generate_password_hash(..., method="scrypt")` and `check_password_hash(...)`.
- **Actual `users` columns (12):**
  `id`, `username` (nullable unique), `email` (not null unique), `full_name`, `password_hash`, `role`, `is_active`, `created_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`, `last_login_at`.
- **Important Schema Gap Noted:** The existing SQLite `users` table does **not** include a `session_version` column.
  - The new MySQL `users` DDL (`database/migrations/002_authentication_schema.sql`) includes `session_version INT UNSIGNED NOT NULL DEFAULT 1` to support future session-version revocation cleanly.
  - `app/repositories/user_repository.py` checks schema compatibility cleanly and does not assume `session_version` exists on legacy SQLite rows.
  - `app/security/auth_user.py` supports optional `session_version` verification (fails closed when the session stores a version that does not match the current record).
- **RBAC (`app/services/authorization_service.py`):**
  - `SUPER_ADMIN` / `ADMIN`: all 12 permissions and unrestricted asset scope.
  - `VERIFIER`: `VIEW_ASSETS`, `SUBMIT_UPDATE`, `VIEW_NOTIFICATIONS`, `USE_AGENT` (scoped by `asset_access_assignments`).
  - `VIEWER`: `VIEW_ASSETS`, `VIEW_NOTIFICATIONS` (scoped by `asset_access_assignments`).
  - Designation/title does **not** grant permissions.
- **Retention safeguard:** All operational data (conversations, messages, contacts, uploads, renewal records, history, notifications, monitoring logs, audit logs) remains subject to the 10-day retention policy. Even minimum administrator credentials do not grant a blanket exemption to operational or personal records.

---

## 5. Existing Model Inventory (30 Tables across 17 Files)

| # | Table | Model Class | File | Cols |
|---:|---|---|---|---:|
| 1 | `users` | `User` | `app/models/user.py` | 12 |
| 2 | `system_settings` | `SystemSetting` | `app/models/setting.py` | 6 |
| 3 | `workbooks` | `Workbook` | `app/models/workbook.py` | 27 |
| 4 | `workbook_status_history` | `WorkbookStatusHistory` | `app/models/workbook.py` | 11 |
| 5 | `workbook_guidance` | `WorkbookGuidance` | `app/models/workbook.py` | 9 |
| 6 | `assets` | `Asset` | `app/models/asset.py` | 64 |
| 7 | `custom_field_definitions` | `CustomFieldDefinition` | `app/models/custom_field.py` | 20 |
| 8 | `asset_custom_field_values` | `AssetCustomFieldValue` | `app/models/custom_field.py` | 16 |
| 9 | `authorised_contacts` | `AuthorisedContact` | `app/models/contact.py` | 20 |
| 10 | `contact_verification_challenges` | `ContactVerificationChallenge` | `app/models/contact.py` | 19 |
| 11 | `asset_access_assignments` | `AssetAccessAssignment` | `app/models/access.py` | 11 |
| 12 | `pending_updates` | `PendingUpdate` | `app/models/pending.py` | 38 |
| 13 | `renewal_events` | `RenewalEvent` | `app/models/renewal.py` | 33 |
| 14 | `audit_logs` | `AuditLog` | `app/models/audit.py` | 13 |
| 15 | `notification_logs` | `NotificationLog` | `app/models/notification.py` | 14 |
| 16 | `conversations` | `Conversation` | `app/models/conversation.py` | 16 |
| 17 | `conversation_logs` | `ConversationLog` | `app/models/conversation.py` | 18 |
| 18 | `message_attachments` | `MessageAttachment` | `app/models/conversation.py` | 12 |
| 19 | `message_processing_jobs` | `MessageProcessingJob` | `app/models/chat_job.py` | 26 |
| 20 | `monitoring_runs` | `MonitoringRun` | `app/models/monitoring.py` | 18 |
| 21 | `scheduler_leases` | `SchedulerLease` | `app/models/monitoring.py` | 23 |
| 22 | `monitoring_logs` | `MonitoringLog` | `app/models/monitoring.py` | 31 |
| 23 | `gmail_integrations` | `GmailIntegration` | `app/models/email_notification.py` | 24 |
| 24 | `gmail_oauth_states` | `GmailOAuthState` | `app/models/email_notification.py` | 11 |
| 25 | `email_delivery_records` | `EmailDeliveryRecord` | `app/models/email_notification.py` | 26 |
| 26 | `push_subscriptions` | `PushSubscription` | `app/models/push_notification.py` | 23 |
| 27 | `push_delivery_records` | `PushDeliveryRecord` | `app/models/push_notification.py` | 32 |
| 28 | `incoming_renewal_messages` | `IncomingRenewalMessage` | `app/models/renewal_agent.py` | 28 |
| 29 | `renewal_verification_cases` | `RenewalVerificationCase` | `app/models/renewal_agent.py` | 36 |
| 30 | `renewal_confirmation_deliveries` | `RenewalConfirmationDelivery` | `app/models/renewal_agent.py` | 24 |

---

## 6. Existing Alembic Migration Inventory (13 Scripts)

1. `0001_initial_schema.py`
2. `0002_enforce_user_retention.py`
3. `0003_contacts_verification_access.py`
4. `0004_reset_unverified_legacy_contacts.py`
5. `0005_conversations_and_message_intake.py`
6. `0006_domain_renewal_workflow.py`
7. `0007_ssl_certificate_reader.py`
8. `0008_daily_scheduler_monitoring.py`
9. `0009_gmail_oauth_email_notifications.py`
10. `0010_web_push_notifications.py`
11. `0011_web_push_xor_constraints.py`
12. `0012_incoming_email_verification.py`
13. `0013_workbook_custom_fields_and_ai_chat.py`

All 13 Alembic scripts remain untouched in Phase 1.

---

## 7. Dependencies That Must Remain Temporarily

Because **762 runtime ORM-related hits across 23 files** (`26` imports, `336` `db.session` calls, `400` query/statement matches) are intentionally NOT converted in Phase 1, the following dependencies **must remain** in `requirements.txt`:

- `SQLAlchemy>=2.0.30,<3.0`
- `Flask-SQLAlchemy>=3.1.1,<4.0`
- `Flask-Migrate>=4.0.7,<5.0`
- `alembic>=1.13.1,<2.0`

New additive dependencies added in Phase 1:

- `PyMySQL>=1.1.1,<2.0`
- `DBUtils>=3.1.0,<4.0`
(`python-dotenv>=1.0.1,<2.0` was already present.)

---

## 8. Integration Risks & MySQL 8 Differences

1. **Single-active workbook partial unique index:** SQLite uses `UNIQUE(is_active) WHERE is_active = 1`. MySQL 8 has no partial unique indexes; translated using a stored generated column `active_slot TINYINT UNSIGNED GENERATED ALWAYS AS (IF(is_active = 1, 1, NULL)) STORED` with `UNIQUE KEY uq_workbooks_single_active (active_slot)`.
2. **Timezone-aware timestamps:** SQLAlchemy `DateTime(timezone=True)` maps to MySQL `DATETIME(6)` storing UTC timestamps consistently in application code.
3. **DDL implicit commits:** MySQL DDL statements trigger implicit commits; migrations cannot claim full transactional rollback.
4. **Cross-user isolation & locking:** Concurrent AI chat workers, email/push workers, and scheduler leases must use `SELECT ... FOR UPDATE` inside explicit transactions when ported in later phases.
5. **No MySQL fallback:** Selecting `DATABASE_BACKEND=mysql` before Phase 2+ ORM conversion is complete must **not** silently fall back to SQLite; it initializes the foundation pool and emits an explicit foundation-only warning.
6. **JSON columns:** MySQL 8 native `JSON` columns do not accept literal default expressions in older point releases without expression syntax `(JSON_ARRAY())` / `(JSON_OBJECT())`; defaults are applied via MySQL 8 expression defaults or explicit repository inserts.
7. **Environment constraints:** This container runs Python 3.11.2 without `pip`, `pytest`, or a live MySQL 8 server. Live MySQL integration verification must be executed in an external Python + MySQL 8 environment.

---

## 9. Files Planned for Creation & Modification

### Created (New Files Only — Zero Conflict with Active Code)
- `database/__init__.py`
- `database/exceptions.py`
- `database/config.py`
- `database/connection.py`
- `database/pool.py`
- `database/transaction.py`
- `database/health.py`
- `database/migration_registry.py`
- `database/migration_runner.py`
- `database/sql/__init__.py`
- `database/migrations/__init__.py`
- `database/migrations/001_initial_schema.sql`
- `database/migrations/002_authentication_schema.sql`
- `database/migrations/003_operational_schema.sql`
- `app/repositories/__init__.py`
- `app/repositories/base_repository.py`
- `app/repositories/schema_version_repository.py`
- `app/repositories/user_repository.py`
- `app/security/__init__.py`
- `app/security/auth_user.py`
- `tests/database/__init__.py` + 9 unit test modules
- `docs/MYSQL_FOUNDATION_AUDIT.md`, `docs/MYSQL_SETUP.md`, `docs/MYSQL_MIGRATIONS.md`, `docs/DATABASE_ARCHITECTURE.md`, `docs/MYSQL_FOUNDATION_TEST_REPORT.md`

### Modified (Minimal Backward-Compatible Changes)
1. `requirements.txt` — append `PyMySQL` and `DBUtils` only; retain all existing entries.
2. `.env.example` — add `DATABASE_BACKEND=sqlite`, `SQLALCHEMY_DATABASE_URI`, MySQL connection/pool settings, and `LOG_LEVEL=INFO` while preserving all existing keys.
3. `app/__init__.py` — add a strictly opt-in `DATABASE_BACKEND` inspection hook that leaves `sqlite` mode 100% unchanged, logs an explicit foundation-only warning and initializes only the PyMySQL pool when `DATABASE_BACKEND=mysql`, rejects unknown backends without silent fallback, and never executes migrations automatically.
