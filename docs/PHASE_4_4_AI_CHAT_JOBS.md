# Phase 4.4 — AI Chat Jobs & Multi-User Conversations (MySQL 8 / PyMySQL)

## 1. Objective

Phase 4.4 migrates multi-user AI conversation management and durable asynchronous Gemini job processing to the pure-PyMySQL + DBUtils repository architecture, with zero SQLAlchemy imports in MySQL execution paths.

## 2. Architecture & Schema Changes

Migration: `database/migrations/007_phase4_4_to_4_8_schema.sql`

No duplicate chat queue table is created. Existing `message_processing_jobs` is extended additively:

- `correlation_id VARCHAR(64) NULL` (with index `ix_msg_jobs_correlation_id`)
- `lease_expires_at DATETIME(6) NULL` (with composite index `ix_msg_jobs_lease` on `(status, lease_expires_at)`)
- `last_error_retryable TINYINT(1) NULL`

Existing tables `conversations`, `conversation_logs`, `message_attachments`, and `message_processing_jobs` all remain under the strict 10-day retention policy (`expires_at`, `retention_status`, `scheduled_deletion_status`).

## 3. Modules Implemented

| Layer | File | Responsibility |
| --- | --- | --- |
| Repository | `app/repositories/conversation_repository.py` | Raw-SQL CRUD, ownership-scoped queries, `FOR UPDATE SKIP LOCKED` job claiming, lease renewal/recovery, retry/backoff updates, and retention expiry caps |
| Repository helper | `app/repositories/custom_field_repository.py` | Added `get_values_map_for_assets` for authorized chat asset context assembly |
| Repository helper | `app/repositories/audit_log_repository.py` | Added `record_event` wrapper delegating to `create_log` |
| Service | `app/services/chat_mysql_service.py` | Message validation, idempotent intake, ownership isolation, authorized asset grounding, server-side Gemini processing cycle, retry handling, monitor snapshots |
| Routes | `app/routes/messages.py` | Zero top-level ORM imports; MySQL branches for all 8 conversation/chat-monitor routes; SQLite preserved lazily |
| Worker | `chat_worker.py` | Added `_run_mysql_chat_worker()` executing durable job cycles and publishing minimal RTDB completion/failure events via `firebase_service.publish_realtime_event_from_config` |
| Dashboard intake | `app/routes/dashboard.py` | `POST /api/chat` delegates to `intake_user_message_mysql` in MySQL mode |

## 4. API Endpoints (Preserved Contracts)

- `GET /api/conversations`
- `POST /api/conversations`
- `GET /api/conversations/<conversation_uid>`
- `GET /api/conversations/<conversation_uid>/messages`
- `POST /api/conversations/<conversation_uid>/messages`
- `DELETE /api/conversations/<conversation_uid>`
- `GET /api/chat-monitor/summary`
- `POST /api/chat-monitor/jobs/<job_uid>/retry`
- `POST /api/chat` (dashboard alias)

## 5. Multi-User Concurrency & Security Guarantees

- **Durable queue claiming:** Workers claim queued rows using MySQL 8 `FOR UPDATE SKIP LOCKED` inside short transactions so concurrent workers never double-process a job.
- **Lease recovery:** Stale claimed jobs whose `lease_expires_at` has elapsed are safely eligible for reclaim.
- **Retry & backoff:** Transient failures record `last_error_retryable = 1` and apply bounded exponential backoff using `CHAT_JOB_BASE_BACKOFF_SECONDS`, `CHAT_JOB_MAX_BACKOFF_SECONDS`, and `CHAT_JOB_MAX_ATTEMPTS`.
- **Ownership isolation:** Every list/detail/message/delete operation checks conversation ownership and asset access assignments (`_can_user_access_conversation` and `_load_authorized_assets_mysql`) for 4+ concurrent users.
- **Server-side Gemini key only:** `GEMINI_API_KEY` is never exposed to browsers or stored in database rows. When unset, Gemini reports `NOT_CONFIGURED` honestly and chat jobs do not fabricate AI answers.
- **Retention enforcement:** Conversation, message, and job expiry dates are capped to the 10-day retention window and purged by `retention_mysql_service.py`.

## 6. Configuration Variables

- `GEMINI_API_KEY`
- `GEMINI_CHAT_MODEL` (default: `gemini-helium`)
- `GEMINI_CHAT_TIMEOUT_SECONDS` (default: `30.0`)
- `CHAT_JOB_BATCH_SIZE` (default: `8`)
- `CHAT_JOB_MAX_ATTEMPTS` (default: `3`)
- `CHAT_JOB_BASE_BACKOFF_SECONDS` (default: `15`)
- `CHAT_JOB_MAX_BACKOFF_SECONDS` (default: `300`)
- `CHAT_JOB_STALE_CLAIM_SECONDS` (default: `180`)
- `CHAT_JOB_POLL_SECONDS` (default: `5`)
- `CHAT_JOB_LEASE_SECONDS` (default: `90`)

## 7. Verification Status

- Syntax compilation (`py_compile`), AST SQLAlchemy-isolation check, and isolated unit tests passed.
- Live MySQL 8 `FOR UPDATE SKIP LOCKED` concurrency testing and live Gemini API round-trip testing remain **BLOCKED — REQUIRED EXTERNAL CONFIGURATION OR SERVICE UNAVAILABLE** in this environment.
