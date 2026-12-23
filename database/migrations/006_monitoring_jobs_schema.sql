-- Migration: 006_monitoring_jobs_schema.sql
-- Description: Phase 4.1-4.3 additive MySQL 8 schema: durable `background_jobs` queue and idempotent observation columns on `monitoring_logs`.
-- DDL Notice: MySQL 8 DDL triggers implicit commits and is NOT fully transactional. Always take and verify a backup before running.
-- Destructive Operations: NONE (CREATE TABLE IF NOT EXISTS + additive nullable ALTER TABLE columns only).
-- Requires Table Rebuild: true (ALTER TABLE monitoring_logs ADD COLUMN).
-- Rollback Limitation: MySQL DDL cannot be automatically rolled back; restoring from pre-migration backup is required to revert.
-- Execution: Manual only via `python -m database.migration_runner upgrade --confirm-backup`.

-- Durable MySQL 8 background job queue for Phase 4.1-4.3 monitoring tasks.
-- Does NOT duplicate `message_processing_jobs` (reserved for chat workflows).
CREATE TABLE IF NOT EXISTS `background_jobs` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `job_uid` VARCHAR(36) NOT NULL,
    `job_type` VARCHAR(64) NOT NULL,
    `status` VARCHAR(24) NOT NULL DEFAULT 'PENDING',
    `priority` INT NOT NULL DEFAULT 100,
    `workbook_id` VARCHAR(36) NULL,
    `asset_id` INT NULL,
    `run_id` VARCHAR(64) NULL,
    `owner_user_id` INT NULL,
    `idempotency_key` VARCHAR(128) NOT NULL,
    `payload_json` JSON NOT NULL DEFAULT (JSON_OBJECT()),
    `result_summary_json` JSON NULL,
    `attempt_count` INT NOT NULL DEFAULT 0,
    `max_attempts` INT NOT NULL DEFAULT 3,
    `scheduled_at` DATETIME(6) NOT NULL,
    `next_retry_at` DATETIME(6) NULL,
    `started_at` DATETIME(6) NULL,
    `completed_at` DATETIME(6) NULL,
    `worker_id` VARCHAR(120) NULL,
    `claim_token` VARCHAR(64) NULL,
    `lease_expires_at` DATETIME(6) NULL,
    `last_error_code` VARCHAR(64) NULL,
    `last_error_summary` VARCHAR(500) NULL,
    `last_error_retryable` TINYINT(1) NULL,
    `created_at` DATETIME(6) NOT NULL,
    `updated_at` DATETIME(6) NOT NULL,
    `expires_at` DATETIME(6) NOT NULL,
    `retention_status` VARCHAR(32) NOT NULL DEFAULT 'ACTIVE',
    `scheduled_deletion_status` VARCHAR(32) NOT NULL DEFAULT 'SCHEDULED',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uq_background_jobs_job_uid` (`job_uid`),
    UNIQUE KEY `uq_background_jobs_idempotency_key` (`idempotency_key`),
    CONSTRAINT `ck_background_jobs_status` CHECK (
        status IN ('PENDING','QUEUED','RUNNING','RETRY_WAIT','COMPLETED','FAILED','CANCELLED')
    ),
    KEY `ix_bg_jobs_claim` (`status`, `next_retry_at`, `priority`, `scheduled_at`),
    KEY `ix_bg_jobs_lease` (`status`, `lease_expires_at`),
    KEY `ix_bg_jobs_run_id` (`run_id`),
    KEY `ix_bg_jobs_wb_type_status` (`workbook_id`, `job_type`, `status`),
    KEY `ix_bg_jobs_owner_created` (`owner_user_id`, `created_at`),
    KEY `ix_bg_jobs_expires_retention` (`expires_at`, `retention_status`),
    CONSTRAINT `fk_background_jobs_workbook_id` FOREIGN KEY (`workbook_id`) REFERENCES `workbooks` (`id`) ON DELETE CASCADE,
    CONSTRAINT `fk_background_jobs_asset_id` FOREIGN KEY (`asset_id`) REFERENCES `assets` (`id`) ON DELETE CASCADE,
    CONSTRAINT `fk_background_jobs_run_id` FOREIGN KEY (`run_id`) REFERENCES `monitoring_runs` (`run_id`) ON DELETE SET NULL,
    CONSTRAINT `fk_background_jobs_owner_user_id` FOREIGN KEY (`owner_user_id`) REFERENCES `users` (`id`) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Additive observation columns on `monitoring_logs` to reuse the existing table
-- for Domain RDAP/calc observations (Phase 4.2) and Website availability checks (Phase 4.3).
-- Note: MySQL 8 does not support `ADD COLUMN IF NOT EXISTS`; run once via migration_runner.
ALTER TABLE `monitoring_logs`
    ADD COLUMN `idempotency_key` VARCHAR(128) NULL,
    ADD COLUMN `observation_source` VARCHAR(64) NULL,
    ADD COLUMN `confidence_status` VARCHAR(32) NULL,
    ADD COLUMN `requested_url` VARCHAR(500) NULL,
    ADD COLUMN `final_safe_url` VARCHAR(500) NULL,
    ADD COLUMN `http_status_code` INT NULL,
    ADD COLUMN `response_time_ms` INT NULL,
    ADD COLUMN `availability_status` VARCHAR(32) NULL,
    ADD COLUMN `error_classification` VARCHAR(64) NULL,
    ADD COLUMN `redirect_count` INT NULL,
    ADD UNIQUE KEY `uq_monitoring_logs_idempotency_key` (`idempotency_key`),
    ADD KEY `ix_monitoring_logs_type_asset_ts` (`monitoring_type`, `asset_id`, `check_timestamp`),
    ADD KEY `ix_monitoring_logs_availability` (`availability_status`);
