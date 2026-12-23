# Phase 4.1 — Durable Background Job Architecture

## Reused Existing Infrastructure (Zero Duplication)
- `scheduler_worker.py` — preserved legacy SQLite path; added explicit MySQL mode dispatch (`_run_mysql_scheduler`) when `DATABASE_BACKEND=mysql`.
- `app/services/monitoring_core.py` — reused timezone (`Asia/Kolkata`), daily `09:00` slot math, `should_run_catchup()` (`NO_ACTIVE_WORKBOOK`), `make_schedule_slot_key()`, `can_retry_scheduled_run()`, `derive_scheduler_status()`, and `is_root_domain_eligible()`.
- Existing `003_operational_schema.sql` tables — reused `monitoring_runs`, `scheduler_leases`, `monitoring_logs`, and `notification_logs`. (`message_processing_jobs` remains reserved for Phase 4.4 chat workflows.)

## New Components
1. **Sequential Migration `database/migrations/006_monitoring_jobs_schema.sql`**
   - Leaves migrations `001`–`005` untouched with identical SHA-256 checksums.
   - Adds `background_jobs` table with `CHECK` constraint for `PENDING`, `QUEUED`, `RUNNING`, `RETRY_WAIT`, `COMPLETED`, `FAILED`, `CANCELLED`, unique `job_uid` and `idempotency_key`, lease columns, retry metadata, FK constraints (`ON DELETE CASCADE`/`SET NULL`), claiming/lease/retention indexes, and 10-day retention columns.
   - Adds additive nullable observation columns on `monitoring_logs` (`idempotency_key` UNIQUE, `observation_source`, `confidence_status`, `requested_url`, `final_safe_url`, `http_status_code`, `response_time_ms`, `availability_status`, `error_classification`, `redirect_count`).
   - **Rollback note:** MySQL 8 DDL triggers implicit commits and cannot be automatically rolled back; restore from pre-migration backup to revert.
2. **`app/services/job_queue_core.py`** (pure stdlib)
   - Status constants, registered job type allowlist (`DOMAIN_CHECK`, `SSL_CHECK`, `WEBSITE_CHECK`, `MONITORING_RUN`), retryable vs permanent error classification, exponential backoff with bounded jitter, payload secret scrubbing, and single-line traceback-free error sanitization.
3. **`app/repositories/background_job_repository.py`** (PyMySQL)
   - Idempotent enqueueing (`INSERT IGNORE` + `uq_background_jobs_idempotency_key`).
   - Transactional atomic claiming via **`SELECT ... FOR UPDATE SKIP LOCKED`**.
   - Owner-fenced lease renewal (`worker_id` + `claim_token`).
   - `recover_expired_leases()` moving crashed `RUNNING` jobs to `RETRY_WAIT` or `FAILED` (if `attempt_count >= max_attempts`).
   - Idempotent completion fenced by `(claim_token, status='RUNNING')`.
   - Safe administrative requeue (`FAILED`/`CANCELLED`) and cancellation (`PENDING`/`QUEUED`/`RETRY_WAIT`).
4. **`app/repositories/monitoring_repository.py`** (PyMySQL)
   - Distributed `scheduler_leases` acquisition/renewal/release fenced by `ownership_token` and monotonic `lease_generation`.
   - `monitoring_runs` creation, stale-run recovery, finalization, and listing.
   - Idempotent `monitoring_logs` insertion and `notification_logs` dashboard reminder deduplication.
5. **`app/services/monitoring_mysql_service.py` & `app/services/job_worker_mysql_service.py`**
   - Scheduler enqueues idempotent per-asset jobs (never executes slow network checks inside Flask requests).
   - Worker recovers expired leases, claims jobs atomically, executes registered handlers inside a bounded `ThreadPoolExecutor` timeout, applies backoff/retry vs permanent failure, and refreshes parent `monitoring_runs` summary totals (`total_jobs`, `successful_jobs`, `failed_jobs`, `cancelled_jobs`, `pending_jobs`, duration).
   - Shared assets are deduplicated per `(job_type, workbook_id, asset_id, slot_key_or_run_id)` so concurrent users never duplicate work.
6. **`monitoring_worker.py`** (standalone process)
   - Supports `--once`, `--status`, and continuous polling loop.
   - Validates `DATABASE_BACKEND=mysql` (refuses SQLite fallback), verifies DB health, handles `SIGINT`/`SIGTERM` gracefully, and reconnects with bounded backoff after recoverable DB failures.

## Retention & Audit
- `background_jobs` is added to `app/services/retention_mysql_service.py` (`RETENTION_TABLE_ORDER`, placed before `monitoring_runs` for FK-safe child-before-parent deletion). Total tables: **32 purged + 1 exempt (`schema_migrations`) = 33 tables**.
- Tolerates unmigrated `background_jobs` during pre-006 operation (`OPTIONAL_PHASE4_TABLES`).
- Admin requeue, cancel, and manual run enqueue record redacted audit events via `audit_mysql_service`.
