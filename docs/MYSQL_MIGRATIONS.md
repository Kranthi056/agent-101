# Manual MySQL 8 Migrations Guide

Migrations in `database/migrations/` are **manual, versioned, checksum-verified `.sql` scripts**. They are **never** executed automatically on application startup.

## 1. Current Migration Files (30 Tables Total)

| Version | File | Tables | Contains DDL | Destructive | Notes |
|---|---|---:|---|---|---|
| `001` | `001_initial_schema.sql` | 7 | Yes | No | `system_settings`, `workbooks` (includes stored generated `active_slot` for single-active workbook enforcement), `workbook_status_history`, `workbook_guidance`, `assets`, `custom_field_definitions`, `asset_custom_field_values` |
| `002` | `002_authentication_schema.sql` | 5 | Yes | No | `users` (includes `session_version INT UNSIGNED NOT NULL DEFAULT 1`), `authorised_contacts`, `contact_verification_challenges`, `asset_access_assignments`, `audit_logs`, plus deferred FK from `custom_field_definitions.defined_by_user_id -> users.id` |
| `003` | `003_operational_schema.sql` | 18 | Yes | No | `pending_updates`, `renewal_events`, `notification_logs`, `conversations`, `conversation_logs`, `message_attachments`, `message_processing_jobs`, `monitoring_runs`, `scheduler_leases`, `monitoring_logs`, `gmail_integrations`, `gmail_oauth_states`, `email_delivery_records`, `push_subscriptions`, `push_delivery_records`, `incoming_renewal_messages`, `renewal_verification_cases`, `renewal_confirmation_deliveries` |

## 2. Commands

```bash
# Dry-run offline plan (does not touch any database)
python -m database.migration_runner plan

# Check live schema_migrations table and verify SHA-256 checksums
python -m database.migration_runner status

# Apply pending migrations (requires explicit backup confirmation)
python -m database.migration_runner upgrade --confirm-backup

# Destructive migrations (DROP TABLE / DROP COLUMN / TRUNCATE / DELETE FROM) require:
python -m database.migration_runner upgrade --confirm-backup --approve-destructive
```

## 3. MySQL DDL Safety & Backup Policy

- **DDL implicit commit:** MySQL 8 DDL statements (`CREATE TABLE`, `ALTER TABLE`, `DROP TABLE`) implicitly commit and cannot be rolled back inside a transaction.
- **Checksum enforcement:** Every applied migration is recorded in `schema_migrations` with its SHA-256 checksum. Editing an already-applied file causes the runner to abort with `MigrationError`.
- **Mandatory backup:** Always take and verify a full MySQL backup (e.g., `mysqldump --single-transaction --routines --triggers`) before running `upgrade --confirm-backup`.
- **Existing Alembic migrations untouched:** All 13 scripts under `migrations/versions/` remain intact for the active SQLite application until final cutover.
