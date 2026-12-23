# Phase 3.1 — Retention (Option B) & Audit Logging Report

## Policy
Option B **10-day hard deletion** across **all 31 application tables**, with **no permanent renewal history exemption** (`renewal_events` expires after 10 days). Only `schema_migrations` (DDL runner metadata) is exempt.

## New Modules
1. **`app/repositories/audit_log_repository.py`**
   - Parameterized PyMySQL repository targeting `audit_logs` columns from `002_authentication_schema.sql`.
   - `sanitize_audit_text()` redacts passwords, tokens, OTP codes, API keys, and Bearer headers.
   - Caps retention at 10 days and performs batched `DELETE ... LIMIT %s`.
2. **`app/services/audit_mysql_service.py`**
   - `record_audit_event_mysql()` (best-effort when unmigrated) and `build_audit_callback()`.
   - Wired into `app/routes/auth.py`, `app/routes/workbooks.py`, and `app/routes/dashboard.py` pending-verification actions.
3. **`app/services/retention_mysql_service.py`**
   - `has_any_expired_records_mysql()`, `purge_expired_data_mysql()`, `purge_if_any_expired_mysql()`, `get_retention_overview_mysql()`.
   - Uses bounded batched deletes (`DEFAULT_BATCH_SIZE = 500`) in strict FK-safe child-before-parent order.
   - Guards actively owned `RUNNING` `scheduler_leases` (`lease_expires_at > ref`).
   - Clears stale `last_completed_workbook_id` pointers to expired/deleted/replaced workbooks.
   - Protects `TECHNICAL_SETTING_KEYS`: `workbook_system_state`, `expiry_warning_threshold_days`, `retention_days`, `display_timezone`, `scheduler_enabled`, `monitoring_daily_hour_ist`.
   - Handles optional `auth_email_otps` table via `include_auth_extensions`.
4. **Legacy Compatibility Patch (`app/services/retention_service.py`)**
   - Added 6 missing models to `has_any_expired_records()`: `MessageProcessingJob`, `CustomFieldDefinition`, `AssetCustomFieldValue`, `IncomingRenewalMessage`, `RenewalVerificationCase`, `RenewalConfirmationDelivery`.
   - Added 3 missing counters to `total_db_purged`: `incoming_messages_purged`, `verification_cases_purged`, `confirmation_deliveries_purged`.

## Complete 32-Table Inventory (31 Purged + 1 Exempt)
| # | Table | Purge Counter / Status |
| --- | --- | --- |
| 1 | `renewal_confirmation_deliveries` | `confirmation_deliveries_purged` |
| 2 | `renewal_verification_cases` | `verification_cases_purged` |
| 3 | `incoming_renewal_messages` | `incoming_messages_purged` |
| 4 | `push_delivery_records` | `push_deliveries_purged` |
| 5 | `push_subscriptions` | `push_subscriptions_purged` |
| 6 | `email_delivery_records` | `email_deliveries_purged` |
| 7 | `gmail_oauth_states` | `gmail_oauth_states_purged` |
| 8 | `gmail_integrations` | `gmail_integrations_purged` |
| 9 | `monitoring_logs` | `monitoring_purged` |
| 10 | `monitoring_runs` | `monitoring_runs_purged` |
| 11 | `scheduler_leases` | `scheduler_leases_purged` (active `RUNNING` lease protected) |
| 12 | `message_processing_jobs` | `chat_jobs_purged` |
| 13 | `message_attachments` | `attachments_purged` |
| 14 | `conversation_logs` | `conversations_purged` |
| 15 | `conversations` | `conversation_threads_purged` |
| 16 | `notification_logs` | `notifications_purged` |
| 17 | `asset_custom_field_values` | `custom_field_values_purged` |
| 18 | `custom_field_definitions` | `custom_field_defs_purged` |
| 19 | `renewal_events` | `renewals_purged` (no permanent exemption) |
| 20 | `pending_updates` | `pending_purged` |
| 21 | `asset_access_assignments` | `asset_access_purged` |
| 22 | `contact_verification_challenges` | `challenges_purged` |
| 23 | `authorised_contacts` | `contacts_purged` |
| 24 | `assets` | `assets_purged` |
| 25 | `workbook_guidance` | `guidance_purged` |
| 26 | `workbook_status_history` | `history_purged` |
| 27 | `workbooks` | `workbooks_purged` |
| 28 | `auth_email_otps` | `auth_email_otps_purged` (optional migration `004`) |
| 29 | `audit_logs` | `audit_purged` |
| 30 | `users` | `users_purged` |
| 31 | `system_settings` | `settings_purged` (6 technical keys protected) |
| 32 | `schema_migrations` | **EXEMPT** (DDL migration history metadata only) |
