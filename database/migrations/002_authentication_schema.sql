-- Migration: 002_authentication_schema.sql
-- Description: Authentication & RBAC MySQL 8 schema: users (includes session_version for future Phase 2 revocation), authorised_contacts, contact_verification_challenges, asset_access_assignments, audit_logs.
-- DDL Notice: MySQL 8 DDL triggers implicit commits and is NOT fully transactional.
-- Destructive Operations: NONE (CREATE TABLE IF NOT EXISTS only; never drops or alters existing data).
-- Execution: Manual only via `python -m database.migration_runner upgrade --confirm-backup`.

-- Source model: app/models/user.py (User)
CREATE TABLE IF NOT EXISTS `users` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `username` VARCHAR(100) NULL,
    `email` VARCHAR(255) NOT NULL,
    `full_name` VARCHAR(160) NOT NULL DEFAULT 'Administrator',
    `password_hash` VARCHAR(255) NOT NULL,
    `role` VARCHAR(32) NOT NULL DEFAULT 'VIEWER',
    `is_active` TINYINT(1) NOT NULL DEFAULT 1,
    `session_version` INT UNSIGNED NOT NULL DEFAULT 1,
    `created_at` DATETIME(6) NOT NULL,
    `expires_at` DATETIME(6) NOT NULL,
    `retention_status` VARCHAR(32) NOT NULL DEFAULT 'ACTIVE',
    `scheduled_deletion_status` VARCHAR(32) NOT NULL DEFAULT 'SCHEDULED',
    `last_login_at` DATETIME(6) NULL,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uq_users_username` (`username`),
    UNIQUE KEY `uq_users_email` (`email`),
    KEY `ix_users_created_at` (`created_at`),
    KEY `ix_users_expires_at` (`expires_at`),
    KEY `ix_users_retention_status` (`retention_status`),
    KEY `ix_users_expires_retention` (`expires_at`, `retention_status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Source model: app/models/contact.py (AuthorisedContact)
CREATE TABLE IF NOT EXISTS `authorised_contacts` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `contact_name` VARCHAR(200) NOT NULL,
    `email_address` VARCHAR(255) NULL,
    `phone_number` VARCHAR(32) NULL,
    `email_verified` TINYINT(1) NOT NULL DEFAULT 0,
    `phone_verified` TINYINT(1) NOT NULL DEFAULT 0,
    `email_verified_at` DATETIME(6) NULL,
    `phone_verified_at` DATETIME(6) NULL,
    `pending_email` VARCHAR(255) NULL,
    `pending_phone` VARCHAR(32) NULL,
    `role` VARCHAR(64) NOT NULL DEFAULT 'NOTIFY_ONLY',
    `asset_scope_mode` VARCHAR(32) NOT NULL DEFAULT 'ASSIGNED_ONLY',
    `email_notifications_enabled` TINYINT(1) NOT NULL DEFAULT 0,
    `is_active` TINYINT(1) NOT NULL DEFAULT 1,
    `verified_at` DATETIME(6) NULL,
    `created_at` DATETIME(6) NOT NULL,
    `updated_at` DATETIME(6) NOT NULL,
    `expires_at` DATETIME(6) NOT NULL,
    `retention_status` VARCHAR(32) NOT NULL DEFAULT 'ACTIVE',
    `scheduled_deletion_status` VARCHAR(32) NOT NULL DEFAULT 'SCHEDULED',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uq_authorised_contacts_email_address` (`email_address`),
    UNIQUE KEY `uq_authorised_contacts_phone_number` (`phone_number`),
    KEY `ix_authorised_contacts_pending_email` (`pending_email`),
    KEY `ix_authorised_contacts_pending_phone` (`pending_phone`),
    KEY `ix_authorised_contacts_created_at` (`created_at`),
    KEY `ix_authorised_contacts_expires_at` (`expires_at`),
    KEY `ix_authorised_contacts_retention_status` (`retention_status`),
    KEY `ix_contacts_expires_retention` (`expires_at`, `retention_status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Source model: app/models/contact.py (ContactVerificationChallenge)
CREATE TABLE IF NOT EXISTS `contact_verification_challenges` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `contact_id` INT NOT NULL,
    `channel` VARCHAR(16) NOT NULL,
    `purpose` VARCHAR(16) NOT NULL DEFAULT 'VERIFY',
    `target_identity` VARCHAR(255) NOT NULL,
    `token_salt` VARCHAR(64) NOT NULL,
    `token_hash` VARCHAR(128) NOT NULL,
    `attempt_count` INT NOT NULL DEFAULT 0,
    `max_attempts` INT NOT NULL DEFAULT 5,
    `is_used` TINYINT(1) NOT NULL DEFAULT 0,
    `is_invalidated` TINYINT(1) NOT NULL DEFAULT 0,
    `delivery_status` VARCHAR(32) NOT NULL DEFAULT 'NOT_CONFIGURED',
    `challenge_expires_at` DATETIME(6) NOT NULL,
    `used_at` DATETIME(6) NULL,
    `created_by_user_id` INT NULL,
    `created_at` DATETIME(6) NOT NULL,
    `expires_at` DATETIME(6) NOT NULL,
    `retention_status` VARCHAR(32) NOT NULL DEFAULT 'ACTIVE',
    `scheduled_deletion_status` VARCHAR(32) NOT NULL DEFAULT 'SCHEDULED',
    PRIMARY KEY (`id`),
    KEY `ix_contact_verification_challenges_contact_id` (`contact_id`),
    KEY `ix_contact_verification_challenges_challenge_expires_at` (`challenge_expires_at`),
    KEY `ix_contact_verification_challenges_created_at` (`created_at`),
    KEY `ix_contact_verification_challenges_expires_at` (`expires_at`),
    KEY `ix_contact_verification_challenges_retention_status` (`retention_status`),
    KEY `ix_verify_contact_channel` (`contact_id`, `channel`, `created_at`),
    KEY `ix_verify_token_hash` (`token_hash`),
    KEY `ix_verify_expires_retention` (`expires_at`, `retention_status`),
    CONSTRAINT `fk_contact_verification_challenges_contact_id` FOREIGN KEY (`contact_id`) REFERENCES `authorised_contacts` (`id`) ON DELETE CASCADE,
    CONSTRAINT `fk_contact_verification_challenges_created_by_user_id` FOREIGN KEY (`created_by_user_id`) REFERENCES `users` (`id`) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Source model: app/models/access.py (AssetAccessAssignment)
CREATE TABLE IF NOT EXISTS `asset_access_assignments` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `user_id` INT NULL,
    `contact_id` INT NULL,
    `asset_id` INT NULL,
    `asset_code` VARCHAR(100) NOT NULL,
    `access_level` VARCHAR(32) NOT NULL DEFAULT 'READ',
    `granted_by_user_id` INT NULL,
    `created_at` DATETIME(6) NOT NULL,
    `expires_at` DATETIME(6) NOT NULL,
    `retention_status` VARCHAR(32) NOT NULL DEFAULT 'ACTIVE',
    `scheduled_deletion_status` VARCHAR(32) NOT NULL DEFAULT 'SCHEDULED',
    PRIMARY KEY (`id`),
    KEY `ix_asset_access_assignments_user_id` (`user_id`),
    KEY `ix_asset_access_assignments_contact_id` (`contact_id`),
    KEY `ix_asset_access_assignments_asset_id` (`asset_id`),
    KEY `ix_asset_access_assignments_asset_code` (`asset_code`),
    KEY `ix_asset_access_assignments_created_at` (`created_at`),
    KEY `ix_asset_access_assignments_expires_at` (`expires_at`),
    KEY `ix_asset_access_assignments_retention_status` (`retention_status`),
    CONSTRAINT `ck_asset_access_exactly_one_subject` CHECK ((user_id IS NOT NULL AND contact_id IS NULL) OR (user_id IS NULL AND contact_id IS NOT NULL)),
    UNIQUE KEY `uq_asset_access_user_code` (`user_id`, `asset_code`),
    UNIQUE KEY `uq_asset_access_contact_code` (`contact_id`, `asset_code`),
    KEY `ix_asset_access_expires_retention` (`expires_at`, `retention_status`),
    CONSTRAINT `fk_asset_access_assignments_user_id` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE,
    CONSTRAINT `fk_asset_access_assignments_contact_id` FOREIGN KEY (`contact_id`) REFERENCES `authorised_contacts` (`id`) ON DELETE CASCADE,
    CONSTRAINT `fk_asset_access_assignments_asset_id` FOREIGN KEY (`asset_id`) REFERENCES `assets` (`id`) ON DELETE CASCADE,
    CONSTRAINT `fk_asset_access_assignments_granted_by_user_id` FOREIGN KEY (`granted_by_user_id`) REFERENCES `users` (`id`) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Source model: app/models/audit.py (AuditLog)
CREATE TABLE IF NOT EXISTS `audit_logs` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `actor_id` INT NULL,
    `actor_identity` VARCHAR(255) NOT NULL,
    `action` VARCHAR(100) NOT NULL,
    `target_type` VARCHAR(64) NOT NULL,
    `target_id` VARCHAR(100) NULL,
    `action_summary` VARCHAR(500) NOT NULL DEFAULT '',
    `status` VARCHAR(32) NOT NULL DEFAULT 'SUCCESS',
    `timestamp` DATETIME(6) NOT NULL,
    `created_at` DATETIME(6) NOT NULL,
    `expires_at` DATETIME(6) NOT NULL,
    `retention_status` VARCHAR(32) NOT NULL DEFAULT 'ACTIVE',
    `scheduled_deletion_status` VARCHAR(32) NOT NULL DEFAULT 'SCHEDULED',
    PRIMARY KEY (`id`),
    KEY `ix_audit_logs_action` (`action`),
    KEY `ix_audit_logs_created_at` (`created_at`),
    KEY `ix_audit_logs_expires_at` (`expires_at`),
    KEY `ix_audit_logs_retention_status` (`retention_status`),
    KEY `ix_audit_expires_retention` (`expires_at`, `retention_status`),
    CONSTRAINT `fk_audit_logs_actor_id` FOREIGN KEY (`actor_id`) REFERENCES `users` (`id`) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Cross-migration foreign keys (emitted once referenced tables exist)
ALTER TABLE `custom_field_definitions` ADD CONSTRAINT `fk_custom_field_definitions_defined_by_user_id` FOREIGN KEY (`defined_by_user_id`) REFERENCES `users` (`id`) ON DELETE SET NULL;
