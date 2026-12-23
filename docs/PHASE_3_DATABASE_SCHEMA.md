# Phase 3 — MySQL 8 Database Schema Summary

## 1. Reuse of Existing Tables (Zero Duplicate Tables)

Phase 3 reuses all existing tables created in migrations `001`–`003`:

- `001_initial_schema.sql`: `system_settings`, `workbooks` (stored generated `active_slot` + `uq_workbooks_single_active`), `workbook_status_history`, `workbook_guidance`, `assets`, `custom_field_definitions`, `asset_custom_field_values`.
- `002_authentication_schema.sql`: `asset_access_assignments` (`ck_asset_access_exactly_one_subject` XOR constraint).
- `003_operational_schema.sql`: `pending_updates`, `renewal_events`, `renewal_verification_cases`, `incoming_renewal_messages`.

## 2. Additive Migration `005_asset_workbook_concurrency.sql`

- **Checksum (SHA-256):** `411652b665131a1babf175e8a7853f09306a20a2229de0b65852b968d747f203`
- **Destructive operations:** `NONE`
- **Requires table rebuild flag:** `true` (InnoDB `ALTER TABLE` — MySQL 8 DDL triggers implicit commits and is NOT transactional)
- **MySQL 8.0 compatibility:** Standard `ALTER TABLE ... ADD COLUMN` (does **not** use unsupported `ADD COLUMN IF NOT EXISTS`).
- **Execution:** Manual only via `python -m database.migration_runner upgrade --confirm-backup`.

```sql
ALTER TABLE `assets`
    ADD COLUMN `version` INT UNSIGNED NOT NULL DEFAULT 1 AFTER `scheduled_deletion_status`;

ALTER TABLE `pending_updates`
    ADD COLUMN `version` INT UNSIGNED NOT NULL DEFAULT 1 AFTER `scheduled_deletion_status`;
```

## 3. Offline Migration Plan Verification (`001`–`005`)

| Version | Filename | Statements | Destructive | Table Rebuild |
| --- | --- | ---: | --- | --- |
| `001` | `001_initial_schema.sql` | 7 | No | No |
| `002` | `002_authentication_schema.sql` | 6 | No | Yes |
| `003` | `003_operational_schema.sql` | 18 | No | No |
| `004` | `004_auth_otp_schema.sql` | 2 | No | Yes |
| `005` | `005_asset_workbook_concurrency.sql` | 2 | No | Yes |

Total: **5 migration files**, **31 `CREATE TABLE IF NOT EXISTS` tables**, **0 destructive operations**.
