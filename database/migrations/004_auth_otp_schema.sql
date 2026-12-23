-- Migration: 004_auth_otp_schema.sql
-- Description: Phase 2 additive authentication extension for user-level 6-digit email OTP
--   verification (`auth_email_otps`) and email verification / approval columns on `users`.
--
-- IMPORTANT — Manual execution & MySQL 8 compatibility notes:
--   1. Run ONLY AFTER migrations 001, 002, and 003 have been applied.
--   2. Standard MySQL 8.0 ALTER TABLE syntax is used (MySQL 8.0 does NOT support
--      `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`). This migration is a one-time upgrade.
--   3. MySQL 8 DDL triggers implicit commits and is NOT transactional; ALTER TABLE on `users`
--      may rebuild table metadata/rows depending on MySQL version/algorithm.
--   4. Always take and verify a backup before running:
--        python -m database.migration_runner upgrade --confirm-backup
--   5. Destructive Operations: NONE (adds nullable/defaulted columns and creates a new table).
--      Never drops, truncates, or deletes existing user or contact data.
--   6. Retention Policy: `auth_email_otps` enforces the approved 10-day retention schema
--      (`created_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`).

-- Extend `users` with email verification and account approval columns for Phase 2 PyMySQL auth.
ALTER TABLE `users`
    ADD COLUMN `email_verified` TINYINT(1) NOT NULL DEFAULT 0 AFTER `last_login_at`,
    ADD COLUMN `email_verified_at` DATETIME(6) NULL AFTER `email_verified`,
    ADD COLUMN `pending_email` VARCHAR(255) NULL AFTER `email_verified_at`,
    ADD COLUMN `approval_status` VARCHAR(32) NOT NULL DEFAULT 'APPROVED' AFTER `pending_email`,
    ADD KEY `ix_users_pending_email` (`pending_email`),
    ADD CONSTRAINT `ck_users_approval_status`
        CHECK (`approval_status` IN ('PENDING_APPROVAL', 'APPROVED', 'REJECTED'));

-- User-level 6-digit email OTP challenges (HMAC-SHA256 + per-challenge random salt only;
-- plaintext OTP codes are never stored). Separate from `contact_verification_challenges`
-- which remains dedicated to authorised contact email/phone verification.
CREATE TABLE IF NOT EXISTS `auth_email_otps` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `user_id` INT NOT NULL,
    `target_email` VARCHAR(255) NOT NULL,
    `purpose` VARCHAR(32) NOT NULL,
    `otp_salt` VARCHAR(64) NOT NULL,
    `otp_hmac` CHAR(64) NOT NULL,
    `attempt_count` INT NOT NULL DEFAULT 0,
    `max_attempts` INT NOT NULL DEFAULT 5,
    `is_used` TINYINT(1) NOT NULL DEFAULT 0,
    `is_invalidated` TINYINT(1) NOT NULL DEFAULT 0,
    `delivery_status` VARCHAR(32) NOT NULL DEFAULT 'PENDING',
    `otp_expires_at` DATETIME(6) NOT NULL,
    `used_at` DATETIME(6) NULL,
    `created_at` DATETIME(6) NOT NULL,
    `expires_at` DATETIME(6) NOT NULL,
    `retention_status` VARCHAR(32) NOT NULL DEFAULT 'ACTIVE',
    `scheduled_deletion_status` VARCHAR(32) NOT NULL DEFAULT 'SCHEDULED',
    PRIMARY KEY (`id`),
    KEY `ix_auth_email_otps_user_purpose_created` (`user_id`, `purpose`, `created_at`),
    KEY `ix_auth_email_otps_otp_expires_at` (`otp_expires_at`),
    KEY `ix_auth_email_otps_expires_retention` (`expires_at`, `retention_status`),
    CONSTRAINT `ck_auth_email_otps_purpose`
        CHECK (`purpose` IN ('INITIAL_VERIFY', 'REPLACE_IDENTITY', 'PASSWORD_RESET')),
    CONSTRAINT `ck_auth_email_otps_delivery_status`
        CHECK (`delivery_status` IN ('PENDING', 'SENT', 'DELIVERY_UNAVAILABLE', 'FAILED')),
    CONSTRAINT `ck_auth_email_otps_max_attempts`
        CHECK (`max_attempts` BETWEEN 1 AND 5),
    CONSTRAINT `fk_auth_email_otps_user_id`
        FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
