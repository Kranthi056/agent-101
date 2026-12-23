# Phase 4.7 — FCM & Web Push Notifications (MySQL 8 / PyMySQL)

## 1. Objective

Phase 4.7 implements dual-channel push notifications supporting standard VAPID Web Push and Firebase Cloud Messaging (FCM), backed by pure-PyMySQL repositories, per-user notification preferences, privacy-minimized payloads, invalid-token cleanup, and strict 10-day retention.

## 2. Schema Changes

Migration: `database/migrations/007_phase4_4_to_4_8_schema.sql`

Existing tables extended additively:

- `push_subscriptions`:
  - `channel VARCHAR(24) NOT NULL DEFAULT 'WEB_PUSH'` (index `ix_push_sub_channel_status` on `(channel, status)`)
  - `fcm_token_hash VARCHAR(64) NULL` (unique index `uq_push_sub_fcm_token_hash`)
  - `encrypted_fcm_token TEXT NULL`
- `push_delivery_records`:
  - `channel VARCHAR(24) NOT NULL DEFAULT 'WEB_PUSH'` (index `ix_push_deliv_channel_status` on `(channel, delivery_status)`)
  - `provider_message_id VARCHAR(160) NULL`
  - `event_type VARCHAR(64) NULL`

New table added (under 10-day retention):

- `user_notification_preferences`:
  - `user_id INT NOT NULL` (unique FK → `users.id ON DELETE CASCADE`)
  - `email_enabled TINYINT(1) NOT NULL DEFAULT 0`
  - `web_push_enabled TINYINT(1) NOT NULL DEFAULT 1`
  - `fcm_enabled TINYINT(1) NOT NULL DEFAULT 1`
  - `in_app_enabled TINYINT(1) NOT NULL DEFAULT 1`
  - `event_preferences_json JSON NOT NULL DEFAULT (JSON_OBJECT())`
  - Standard retention columns: `created_at`, `updated_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`

Registered in `app/services/retention_mysql_service.py` under `RETENTION_TABLE_ORDER` and `OPTIONAL_PHASE4_TABLES`.

## 3. Modules & Assets Implemented

| Layer | File | Responsibility |
| --- | --- | --- |
| Repository | `app/repositories/notification_repository.py` | Raw-SQL CRUD for Web Push subscriptions, encrypted FCM tokens, delivery records, retries, invalid-token deactivation, and user notification preferences |
| Service | `app/services/push_mysql_service.py` | VAPID readiness checks, encrypted token storage, subscription/FCM registration, preference updates, privacy-minimized payload generation, delivery cycle, retry logic |
| Routes | `app/routes/push_notifications.py` | Zero top-level ORM imports; MySQL branches for preserved endpoints plus additive FCM token and preference routes; SQLite preserved lazily |
| Service worker | `app/static/js/firebase-messaging-sw.js` | Background FCM message handler with privacy-minimized notification display |
| Worker | `notification_worker.py` | Runs push/FCM delivery cycles alongside email delivery and Gmail polling |

## 4. API Endpoints

Preserved endpoints:
- `GET /sw.js`
- `GET /api/push/config`
- `GET /api/push/status`
- `GET /api/push/subscriptions`
- `POST /api/push/subscriptions`
- `PATCH /api/push/subscriptions/<int:sub_id>`
- `DELETE /api/push/subscriptions/<int:sub_id>`
- `GET /api/push/deliveries`
- `POST /api/push/deliveries/<int:delivery_id>/retry`

Additive endpoints (Phase 4.7):
- `POST /api/push/fcm-tokens` — registers an encrypted, hash-deduplicated FCM device token.
- `GET /api/notifications/preferences` — fetches current user channel and event preferences.
- `PATCH /api/notifications/preferences` — updates current user channel and event preferences.

## 5. Privacy, Consent & Lifecycle Guarantees

- **User-initiated permission only:** Client scripts must only request browser notification permission on explicit user interaction — never automatically on page load.
- **Privacy-minimized payloads:** `build_privacy_minimized_push_payload()` omits sensitive asset values, credentials, and raw email/chat content from OS-level push notifications.
- **Encrypted tokens at rest:** FCM tokens are stored encrypted with a SHA-256 lookup hash (`fcm_token_hash`) for deduplication without exposing raw tokens.
- **Invalid-token cleanup:** Permanent provider rejection errors (e.g., HTTP 404/410 for Web Push or unregistered FCM tokens) mark subscriptions inactive so future cycles do not repeatedly hit dead endpoints.
- **10-day retention:** `push_subscriptions`, `push_delivery_records`, `notification_logs`, and `user_notification_preferences` are all purged by `retention_mysql_service.py` after 10 days (capped via `PUSH_SUBSCRIPTION_TTL_DAYS`).

## 6. Configuration Variables

- `VAPID_PUBLIC_KEY`
- `VAPID_PRIVATE_KEY` (server-side only)
- `VAPID_SUBJECT` (e.g., `mailto:admin@example.com`)
- `PUSH_ENCRYPTION_KEY` (server-side Fernet key)
- `PUSH_REQUIRE_HTTPS` (default: `true`)
- `PUSH_APP_BASE_URL`
- `PUSH_SUBSCRIPTION_TTL_DAYS` (default: `10`, max: `10`)
- `PUSH_DELIVERY_BATCH_SIZE`, `PUSH_DELIVERY_MAX_ATTEMPTS`, `PUSH_DELIVERY_BASE_BACKOFF_SECONDS`, `PUSH_DELIVERY_MAX_BACKOFF_SECONDS`, `PUSH_DELIVERY_STALE_CLAIM_SECONDS`
- `FCM_ENABLED` (default: `false`; also requires Firebase Admin configuration)

## 7. Verification Status

- Syntax compilation, AST SQLAlchemy-isolation check, and unit tests for VAPID readiness, payload minimization, and retention registration passed.
- Live Web Push delivery (`pywebpush`) and live FCM send via Firebase Admin SDK remain **BLOCKED — REQUIRED EXTERNAL CONFIGURATION OR SERVICE UNAVAILABLE**.
