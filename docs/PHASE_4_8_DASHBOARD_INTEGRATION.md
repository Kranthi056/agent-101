# Phase 4.8 — Dashboard Integration & End-to-End Completion

## 1. Objective

Phase 4.8 wires the Phase 4.1–4.7 pure-PyMySQL services into the existing Flask dashboard API contracts, eliminates top-level SQLAlchemy imports from `app/routes/dashboard.py`, adds an admin-only operational health endpoint, and reports honest status badges across every external integration.

## 2. Modules Implemented & Updated

| File | Change Summary |
| --- | --- |
| `app/services/dashboard_mysql_service.py` | New pure-PyMySQL service assembling overview, assets, notifications, audit, settings, integrations status map, and admin health summary |
| `app/routes/dashboard.py` | Zero top-level SQLAlchemy imports; legacy SQLite ORM symbols load lazily inside `_load_legacy_sqlite_deps()` guarded by `@dashboard_bp.before_request` strictly when `DATABASE_BACKEND != "mysql"`; pure-PyMySQL branches active for `/api/dashboard/overview`, `/api/assets`, `/api/assets/<asset_code>`, `/api/pending`, `/api/notifications`, `/api/audit`, `/api/settings`, `/api/chat`, plus additive admin-only `GET /api/admin/health` |
| `app/__init__.py` | Registered `firebase_realtime_bp` |
| `app/services/retention_mysql_service.py` | Updated to cover all 34 purged application tables + 1 exempt `schema_migrations` table = 35 tables |

## 3. Honest Integration Status Values

Dashboard overview, settings, and admin health endpoints avoid misleading "live" badges when services are missing or failing, distinguishing:

- `NOT_CONFIGURED` — required environment keys or service account files are absent
- `CONFIGURED` — credentials/settings are present, awaiting active handshake or worker run
- `CONNECTED` — active lease/connection confirmed (e.g., live scheduler lease or connected OAuth token)
- `DISCONNECTED` — previously configured worker/lease is stopped or expired
- `ERROR` — component reported an error state (e.g., failed scheduler state)
- `LAST_SYNC_FAILED` — Gmail integration is connected but the most recent incoming poll failed
- `PENDING` — no completed run recorded yet

## 4. Dashboard API Coverage Notes

- **Pure-PyMySQL routes covered in Phase 4.8:**
  - `GET /api/dashboard/overview`
  - `GET /api/assets` & `GET /api/assets/<asset_code>`
  - `GET /api/pending` (with comparison map)
  - `GET /api/notifications`
  - `GET /api/audit`
  - `GET /api/settings`
  - `POST /api/chat`
  - `GET /api/admin/health` (additive, `ADMIN_ROLES` only, returns HTTP `409` outside MySQL mode)
- **Existing SQLite compatibility preservation:** Other legacy dashboard routes in `app/routes/dashboard.py` (such as pending detail/action, renewals, domains, ssl, contacts, and access catalog) remain preserved verbatim under the guarded SQLite lazy loader when `DATABASE_BACKEND=sqlite` and were not altered beyond Phase 4.8 scope.

## 5. Retention Inventory (35 Total Tables)

- **34 purged application tables** (10-day hard `DELETE`, child-before-parent FK-safe order):
  `renewal_confirmation_deliveries`, `renewal_verification_cases`, `incoming_renewal_messages`, `push_delivery_records`, `push_subscriptions`, `user_notification_preferences`, `firebase_user_mappings`, `email_delivery_records`, `gmail_oauth_states`, `gmail_integrations`, `monitoring_logs`, `background_jobs`, `monitoring_runs`, `scheduler_leases`, `message_processing_jobs`, `message_attachments`, `conversation_logs`, `conversations`, `notification_logs`, `asset_custom_field_values`, `custom_field_definitions`, `renewal_events`, `pending_updates`, `asset_access_assignments`, `contact_verification_challenges`, `authorised_contacts`, `assets`, `workbook_guidance`, `workbook_status_history`, `workbooks`, `auth_email_otps`, `audit_logs`, `users`, `system_settings` (technical setting keys preserved).
- **1 exempt metadata table:** `schema_migrations`.

## 6. Verification Status

- AST scan confirmed **0 top-level imports** of `sqlalchemy`, `app.extensions`, or `app.models` across all 15 Phase 4.4–4.8 repositories, services, and route modules.
- Live end-to-end dashboard browser verification against MySQL 8 and live external integrations remains **BLOCKED — REQUIRED EXTERNAL CONFIGURATION OR SERVICE UNAVAILABLE**.
