-- Migration: 007_phase4_4_to_4_8_schema.sql
-- Description: Phase 4.4-4.8 additive MySQL 8 schema: extends existing chat, Gmail, and push tables without duplication; adds `firebase_user_mappings` and `user_notification_preferences` (both under 10-day retention).
-- DDL Notice: MySQL 8 DDL triggers implicit commits and is NOT fully transactional. Always take and verify a backup before running.
-- Destructive Operations: NONE (CREATE TABLE IF NOT EXISTS + additive nullable/defaulted ALTER TABLE columns only).
-- Requires Table Rebuild: true (ALTER TABLE on message_processing_jobs, gmail_integrations, incoming_renewal_messages, push_subscriptions, push_delivery_records).
-- Rollback Limitation: MySQL DDL cannot be automatically rolled back; restoring from pre-migration backup is required to revert.
-- Execution: Manual only via `python -m database.migration_runner upgrade --confirm-backup`.

-- Phase 4.4: Extend existing `message_processing_jobs` (do NOT duplicate chat queue table).
ALTER TABLE `message_processing_jobs`
    ADD COLUMN `correlation_id` VARCHAR(64) NULL,
    ADD COLUMN `lease_expires_at` DATETIME(6) NULL,
    ADD COLUMN `last_error_retryable` TINYINT(1) NULL,
    ADD KEY `ix_msg_jobs_lease` (`status`, `lease_expires_at`),
    ADD KEY `ix_msg_jobs_correlation_id` (`correlation_id`);

-- Phase 4.5: Extend existing `gmail_integrations` and `incoming_renewal_messages`.
ALTER TABLE `gmail_integrations`
    ADD COLUMN `sync_state` VARCHAR(32) NULL,
    ADD COLUMN `last_sync_status` VARCHAR(32) NULL,
    ADD COLUMN `last_sync_at` DATETIME(6) NULL,
    ADD COLUMN `polling_interval_seconds` INT NULL;

ALTER TABLE `incoming_renewal_messages`
    ADD COLUMN `attachment_rejected_count` INT NOT NULL DEFAULT 0,
    ADD COLUMN `attachment_summary_json` JSON NULL;

-- Phase 4.6: MySQL user <-> Firebase Auth UID mapping & presence tracking (10-day retention).
-- MySQL remains authoritative for identity, approval, roles, and revocation.
CREATE TABLE IF NOT EXISTS `firebase_user_mappings` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `user_id` INT NOT NULL,
    `firebase_uid` VARCHAR(128) NOT NULL,
    `revoked_at` DATETIME(6) NULL,
    `last_token_issued_at` DATETIME(6) NULL,
    `presence_state` VARCHAR(24) NOT NULL DEFAULT 'OFFLINE',
    `last_seen_at` DATETIME(6) NULL,
    `presence_expires_at` DATETIME(6) NULL,
    `created_at` DATETIME(6) NOT NULL,
    `updated_at` DATETIME(6) NOT NULL,
    `expires_at` DATETIME(6) NOT NULL,
    `retention_status` VARCHAR(32) NOT NULL DEFAULT 'ACTIVE',
    `scheduled_deletion_status` VARCHAR(32) NOT NULL DEFAULT 'SCHEDULED',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uq_firebase_user_mappings_user_id` (`user_id`),
    UNIQUE KEY `uq_firebase_user_mappings_firebase_uid` (`firebase_uid`),
    KEY `ix_firebase_user_mappings_presence` (`presence_state`, `presence_expires_at`),
    KEY `ix_firebase_user_mappings_expires_retention` (`expires_at`, `retention_status`),
    CONSTRAINT `ck_firebase_presence_state` CHECK (presence_state IN ('ONLINE', 'OFFLINE', 'AWAY')),
    CONSTRAINT `fk_firebase_user_mappings_user_id` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Phase 4.7: Extend existing `push_subscriptions` and `push_delivery_records` for FCM + Web Push.
ALTER TABLE `push_subscriptions`
    ADD COLUMN `channel` VARCHAR(24) NOT NULL DEFAULT 'WEB_PUSH',
    ADD COLUMN `fcm_token_hash` VARCHAR(64) NULL,
    ADD COLUMN `encrypted_fcm_token` TEXT NULL,
    ADD UNIQUE KEY `uq_push_sub_fcm_token_hash` (`fcm_token_hash`),
    ADD KEY `ix_push_sub_channel_status` (`channel`, `status`);

ALTER TABLE `push_delivery_records`
    ADD COLUMN `channel` VARCHAR(24) NOT NULL DEFAULT 'WEB_PUSH',
    ADD COLUMN `provider_message_id` VARCHAR(160) NULL,
    ADD COLUMN `event_type` VARCHAR(64) NULL,
    ADD KEY `ix_push_deliv_channel_status` (`channel`, `delivery_status`);

-- Phase 4.7: Per-user notification channel & event preferences (10-day retention).
CREATE TABLE IF NOT EXISTS `user_notification_preferences` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `user_id` INT NOT NULL,
    `email_enabled` TINYINT(1) NOT NULL DEFAULT 0,
    `web_push_enabled` TINYINT(1) NOT NULL DEFAULT 1,
    `fcm_enabled` TINYINT(1) NOT NULL DEFAULT 1,
    `in_app_enabled` TINYINT(1) NOT NULL DEFAULT 1,
    `event_preferences_json` JSON NOT NULL DEFAULT (JSON_OBJECT()),
    `created_at` DATETIME(6) NOT NULL,
    `updated_at` DATETIME(6) NOT NULL,
    `expires_at` DATETIME(6) NOT NULL,
    `retention_status` VARCHAR(32) NOT NULL DEFAULT 'ACTIVE',
    `scheduled_deletion_status` VARCHAR(32) NOT NULL DEFAULT 'SCHEDULED',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uq_user_notif_prefs_user_id` (`user_id`),
    KEY `ix_user_notif_prefs_expires_retention` (`expires_at`, `retention_status`),
    CONSTRAINT `fk_user_notif_prefs_user_id` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
