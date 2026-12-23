# Phase 4.5 — Gmail API OAuth 2.0 & Incoming Reply Polling (MySQL 8 / PyMySQL)

## 1. Objective

Phase 4.5 implements the pure-PyMySQL Gmail API OAuth 2.0 integration, encrypted token storage, outbound email delivery worker path, and opt-in incremental incoming reply polling with attachment screening and duplicate prevention.

## 2. Schema Changes

Migration: `database/migrations/007_phase4_4_to_4_8_schema.sql`

Existing tables are extended additively (no duplicate tables):

- `gmail_integrations`:
  - `sync_state VARCHAR(32) NULL`
  - `last_sync_status VARCHAR(32) NULL`
  - `last_sync_at DATETIME(6) NULL`
  - `polling_interval_seconds INT NULL`
- `incoming_renewal_messages`:
  - `attachment_rejected_count INT NOT NULL DEFAULT 0`
  - `attachment_summary_json JSON NULL`

Existing tables `gmail_integrations`, `gmail_oauth_states`, `email_delivery_records`, and `incoming_renewal_messages` all remain covered by the 10-day retention policy.

## 3. Modules Implemented

| Layer | File | Responsibility |
| --- | --- | --- |
| Repository | `app/repositories/gmail_repository.py` | Raw-SQL storage for OAuth integration records, single-use hashed CSRF states, outbound email deliveries, and incoming renewal message deduplication |
| Service | `app/services/gmail_mysql_service.py` | Fernet encryption/decryption of OAuth tokens, readiness checks, OAuth start/callback flow, disconnect/revocation, outbound delivery cycle, attachment screening, incremental reply polling |
| Routes | `app/routes/gmail_notifications.py` | Zero top-level ORM imports; MySQL branches for all 9 Gmail endpoints; SQLite preserved lazily |
| Worker | `notification_worker.py` | Added `_run_mysql_notification_worker()` running outbound email delivery cycles and incremental incoming Gmail polling |

## 4. API Endpoints (Preserved Contracts)

- `GET /api/gmail/status`
- `POST /api/gmail/oauth/start` (send-only default scope)
- `POST /api/gmail/oauth/start-incoming` (explicit opt-in read-only scope)
- `GET /api/gmail/oauth/callback`
- `POST /api/gmail/disconnect`
- `PATCH /api/gmail/config`
- `PATCH /api/gmail/incoming-config`
- `GET /api/gmail/deliveries`
- `POST /api/gmail/deliveries/<int:delivery_id>/retry`

## 5. Security & Operational Controls

- **Least-privilege OAuth scopes:** Default flow requests send-only `https://www.googleapis.com/auth/gmail.send`. Reading replies requires explicit admin opt-in via `/api/gmail/oauth/start-incoming` (`gmail.readonly`).
- **Encrypted credentials:** OAuth tokens are encrypted at rest with Fernet (`GMAIL_TOKEN_ENCRYPTION_KEY`) via `encrypt_credentials_mysql` / `decrypt_credentials_mysql`. Plaintext tokens are never logged or returned to clients.
- **Single-use hashed CSRF state:** OAuth `state` parameters are stored hashed with strict TTL (`GMAIL_OAUTH_STATE_TTL_SECONDS`, clamped 60–900s) and consumed once in `handle_oauth_callback_mysql`.
- **Attachment screening:** `inspect_message_attachments` inspects Gmail MIME parts, rejects disallowed or oversized attachments (`GMAIL_ATTACHMENT_MAX_BYTES`, default 1 MB, max 5 MB), and records `attachment_rejected_count` and sanitized `attachment_summary_json` without saving untrusted binaries blindly.
- **Duplicate prevention & incremental polling:** Incoming message identifiers are deduplicated before insert, and sync state/status (`last_sync_status`, `last_sync_at`, `sync_state`) surfaces `LAST_SYNC_FAILED` honestly when a poll fails.
- **Honest unconfigured status:** When OAuth credentials or encryption keys are missing, status returns `NOT_CONFIGURED` with zero fake tokens or simulated deliveries.

## 6. Configuration Variables

- `GMAIL_OAUTH_CLIENT_ID`
- `GMAIL_OAUTH_CLIENT_SECRET`
- `GMAIL_OAUTH_REDIRECT_URI`
- `GMAIL_TOKEN_ENCRYPTION_KEY` (valid Fernet key)
- `GMAIL_OAUTH_STATE_TTL_SECONDS` (default: `600`)
- `GMAIL_APP_BASE_URL`
- `GMAIL_TOKEN_STORAGE_PATH` (optional local path)
- `GMAIL_POLL_INTERVAL_SECONDS` (default: `300`)
- `GMAIL_ATTACHMENT_MAX_BYTES` (default: `1048576`)
- `GMAIL_INCOMING_POLL_BATCH_SIZE` (default: `25`)
- `GMAIL_INCOMING_MAX_BODY_BYTES` (default: `65536`)
- `EMAIL_DELIVERY_*` batch/attempt/backoff/lease settings

## 7. Verification Status

- Syntax compilation, AST SQLAlchemy-isolation check, and unit tests (including attachment screening and encryption readiness) passed.
- Live Google OAuth 2.0 consent, live Gmail send, and live incoming reply polling remain **BLOCKED — REQUIRED EXTERNAL CONFIGURATION OR SERVICE UNAVAILABLE**.
