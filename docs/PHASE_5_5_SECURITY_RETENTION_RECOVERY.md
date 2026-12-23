# Phase 5.5 — 10-Day Retention, Security Verification & Backup/Restore Runbook

## 1. Complete 10-Day Retention Inventory (34 Operational Tables + 1 Exempt)

Verified by `tests/services/test_phase5_validation.py` directly against `database/migrations/001`–`007` DDL and `app/services/retention_mysql_service.py`.

### Child-Before-Parent Hard-Delete Order (34 Operational Tables)

1. `renewal_confirmation_deliveries`
2. `renewal_verification_cases`
3. `incoming_renewal_messages`
4. `push_delivery_records`
5. `push_subscriptions`
6. `user_notification_preferences`
7. `firebase_user_mappings`
8. `email_delivery_records`
9. `gmail_oauth_states`
10. `gmail_integrations`
11. `monitoring_logs`
12. `background_jobs`
13. `monitoring_runs`
14. `scheduler_leases` *(actively owned unexpired `RUNNING` leases are protected until expiry/stop)*
15. `message_processing_jobs`
16. `message_attachments`
17. `conversation_logs`
18. `conversations`
19. `notification_logs`
20. `asset_custom_field_values`
21. `custom_field_definitions`
22. `renewal_events` *(no permanent renewal history exemption)*
23. `pending_updates`
24. `asset_access_assignments`
25. `contact_verification_challenges`
26. `authorised_contacts`
27. `assets`
28. `workbook_guidance`
29. `workbook_status_history`
30. `workbooks`
31. `auth_email_otps`
32. `audit_logs`
33. `users`
34. `system_settings` *(protected technical keys: `workbook_system_state`, `expiry_warning_threshold_days`, `retention_days`, `display_timezone`, `scheduler_enabled`, `monitoring_daily_hour_ist`)*

### Exempt Metadata Table (1)

- `schema_migrations` — DDL version/checksum ledger only.

## 2. Security Test Matrix (10 Categories)

| # | Security Area | Control Verified | Offline / Static Status | Live MySQL Status |
| :--- | :--- | :--- | :--- | :--- |
| 1 | Unauthorized API access | Flask-Login + role decorators on all `/api/*` & `/api/admin/*` | `PASS` (unit/audit) | `BLOCKED` (run `validate_workflows_live.py`) |
| 2 | Cross-user isolation | Asset-scope & `user_id` ownership filters across assets, chats, notifications | `PASS` (unit) | `BLOCKED` |
| 3 | Session revocation | Deactivation/reset invalidates `session_version` / active session | `PASS` (unit) | `BLOCKED` |
| 4 | OTP expiry, lockout & HMAC | 6-digit OTP hashed with context-bound HMAC-SHA256 (`hmac_v2:`); fail-closed secret check | `PASS` (Phase 4.8.2 + 5.5) | `BLOCKED` |
| 5 | OAuth token exposure | Fernet encryption at rest; never logged or returned in API payloads | `PASS` (unit/static) | `BLOCKED` |
| 6 | SQL injection | Parameterized `%s` queries across `app/repositories/*.py`; zero untrusted f-string `WHERE` interpolation | `PASS` (static AST/regex scan) | `BLOCKED` |
| 7 | SSRF protection | `website_monitor_core.py`, `ssl_inspector.py`, `domain_verification_service.py` reject loopback/private/metadata IPs & non-HTTP schemes | `PASS` (unit tests) | `BLOCKED` |
| 8 | Unsafe redirects / URLs | `validate_safe_app_url` blocks `javascript:`, `data:`, `ftp:`; bounded `WEBSITE_CHECK_MAX_REDIRECTS=3` | `PASS` (unit tests) | `BLOCKED` |
| 9 | File upload validation | Extension allow-list (`.xlsx`), size limits, archive safety checks, path traversal prevention | `PASS` (Phase 3 unit) | `BLOCKED` |
| 10 | Log & diagnostic redaction | `scripts/diagnose_env.py` & `validate_integrations.py` never output secret values (canary test passes) | `PASS` (unit canary test) | `PASS` (stdlib verified) |

## 3. Backup & Restore Runbook (MySQL 8)

> **Confirmation Gate:** Never run destructive retention purges or restore drills against a production database without explicit operator approval and a verified off-host backup.

### 3.1 Logical Backup (`mysqldump`)

```bash
# Linux / Codespaces (uses MySQL option file or MYSQL_PWD in memory — never pass password on CLI history!)
mysqldump \
  --host="${MYSQL_HOST}" \
  --port="${MYSQL_PORT:-3306}" \
  --user="${MYSQL_USER}" \
  --single-transaction \
  --routines \
  --triggers \
  --set-gtid-purged=OFF \
  --default-character-set=utf8mb4 \
  "${MYSQL_DATABASE}" | gzip > "backup_renewal_agent_$(date -u +%Y%m%dT%H%M%SZ).sql.gz"

# Record SHA-256 checksum immediately
sha256sum backup_renewal_agent_*.sql.gz > backup_checksums.sha256
```

### 3.2 Restore Verification Drill (Isolated Test DB Only)

```bash
# 1. Verify archive checksum
sha256sum -c backup_checksums.sha256

# 2. Create a clean scratch database (NEVER overwrite production during a drill)
mysql -h "${MYSQL_HOST}" -u "${ADMIN_USER}" -p -e \
  "CREATE DATABASE renewal_agent_restore_drill CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"

# 3. Restore backup into scratch DB
gunzip -c backup_renewal_agent_<TIMESTAMP>.sql.gz | \
  mysql -h "${MYSQL_HOST}" -u "${MYSQL_USER}" renewal_agent_restore_drill

# 4. Run non-destructive schema/table/checksum validation against restored DB
DATABASE_BACKEND=mysql MYSQL_DATABASE=renewal_agent_restore_drill python scripts/validate_mysql.py
```

### 3.3 Storage Directory Backup

Back up the upload/export storage folder referenced by `STORAGE_DIR` (default `./storage/`) alongside the MySQL dump — exclude temporary/cache files and never bundle `.env` or Firebase service account JSON inside database backups.
