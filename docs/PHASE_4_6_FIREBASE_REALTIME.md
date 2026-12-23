# Phase 4.6 — Firebase Auth Custom-Token Bridge & RTDB Real-Time Communication

## 1. Objective

Phase 4.6 adds an optional real-time communication layer powered by Firebase Admin SDK, a Firebase Authentication custom-token bridge, and Firebase Realtime Database (RTDB). MySQL 8 remains the sole authoritative source for identity, account approval, roles, and revocation.

## 2. Schema Changes

Migration: `database/migrations/007_phase4_4_to_4_8_schema.sql`

Added table `firebase_user_mappings` (under 10-day retention):

- `user_id INT NOT NULL` (unique FK → `users.id ON DELETE CASCADE`)
- `firebase_uid VARCHAR(128) NOT NULL` (unique deterministic UID derived via `derive_firebase_uid`)
- `revoked_at DATETIME(6) NULL`
- `last_token_issued_at DATETIME(6) NULL`
- `presence_state VARCHAR(24) NOT NULL DEFAULT 'OFFLINE'` (`CHECK` constraint: `'ONLINE'`, `'OFFLINE'`, `'AWAY'`)
- `last_seen_at DATETIME(6) NULL`
- `presence_expires_at DATETIME(6) NULL`
- Standard retention columns: `created_at`, `updated_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`

Registered in `app/services/retention_mysql_service.py` under `RETENTION_TABLE_ORDER` and `OPTIONAL_PHASE4_TABLES`.

## 3. Modules & Assets Implemented

| Layer | File | Responsibility |
| --- | --- | --- |
| Repository | `app/repositories/firebase_repository.py` | Raw-SQL mapping persistence, token timestamp tracking, revocation recording, presence state updates |
| Pure core | `app/services/firebase_core.py` | Deterministic UID derivation, RTDB URL validation, config readiness checks, public web config builder, minimal event payload builder, presence validation/expiry |
| Admin service | `app/services/firebase_service.py` | Lazy Firebase Admin SDK initialization, custom-token issuance bound to MySQL user state, ID-token verification + MySQL check, user revocation, RTDB event publishing |
| Blueprint | `app/routes/firebase_realtime.py` | Registered in `app/__init__.py`; zero SQLAlchemy imports |
| RTDB rules | `firebase/database.rules.json` | Strict per-UID read/write isolation with `auth.token.revoked !== true` and validated presence values |
| Frontend module | `app/static/js/modules/firebase_realtime.js` | Vanilla JS client helper for custom-token sign-in, event listeners, and presence updates |

## 4. API Endpoints

- `GET /api/firebase/status` (`VIEW_ROLES`) — returns readiness and connection state (`NOT_CONFIGURED` / `CONFIGURED` / `CONNECTED` / `ERROR`).
- `GET /api/firebase/config` (`VIEW_ROLES`) — returns only public Firebase web config keys; never exposes service account credentials.
- `POST /api/firebase/custom-token` (`VIEW_ROLES`, MySQL mode required) — mints a short-lived custom token strictly for the authenticated, active MySQL user.
- `POST /api/firebase/presence` (`VIEW_ROLES`, MySQL mode required) — validates exact payload `{ "state": "ONLINE" | "AWAY" | "OFFLINE" }`, rejects unexpected fields, updates MySQL mapping with TTL expiry (`FIREBASE_PRESENCE_TTL_SECONDS`).
- `POST /api/firebase/revoke` (`ADMIN_ROLES`, MySQL mode required) — revokes a user's Firebase mapping and invalidates refresh tokens when Admin SDK is configured.

## 5. RTDB Security Rules (`firebase/database.rules.json`)

- Global default: `.read: false`, `.write: false`.
- `/users/$uid/events` and `/users/$uid/events/$eventId`:
  - `.read`: `auth != null && auth.uid === $uid && auth.token.revoked !== true`
  - `.write`: `false` (server Admin SDK writes only).
- `/users/$uid/presence`:
  - `.read`: `auth != null && auth.uid === $uid && auth.token.revoked !== true`
  - `.write`: same auth/non-revoked check plus required children `['state', 'updated_at']` and `state` in `{'ONLINE', 'AWAY', 'OFFLINE'}`.

## 6. Minimal Event Payloads & Presence Lifecycle

- Events emitted by workers (such as `chat_worker.py`) use `build_minimal_realtime_event()` to send minimal identifiers and status metadata only — never sensitive credentials, raw secrets, or full message contents.
- Presence records expire server-side after `FIREBASE_PRESENCE_TTL_SECONDS` (clamped 30–600s); `is_presence_active()` treats expired entries as offline.

## 7. Configuration Variables

- `FIREBASE_PROJECT_ID`
- `FIREBASE_SERVICE_ACCOUNT_PATH` (server-side JSON path; never commit)
- `FIREBASE_DATABASE_URL`
- `FIREBASE_WEB_API_KEY`
- `FIREBASE_WEB_AUTH_DOMAIN`
- `FIREBASE_WEB_APP_ID`
- `FIREBASE_WEB_MESSAGING_SENDER_ID`
- `FIREBASE_WEB_STORAGE_BUCKET`
- `FIREBASE_PRESENCE_TTL_SECONDS` (default: `120`)

## 8. Verification Status

- Syntax compilation, AST SQLAlchemy-isolation check, RTDB rules JSON validation, and unit tests for UID derivation, URL validation, minimal events, and presence expiry passed.
- Live Firebase Admin custom-token signing, RTDB writes, rules enforcement emulator/live test, and browser subscription remain **BLOCKED — REQUIRED EXTERNAL CONFIGURATION OR SERVICE UNAVAILABLE**.
