-- Migration: 005_asset_workbook_concurrency.sql
-- Description: Additive optimistic concurrency version columns for Phase 3 assets and pending_updates.
-- DDL Notice: MySQL 8 DDL triggers implicit commits and is NOT fully transactional.
--             ALTER TABLE on InnoDB may require table rebuild depending on algorithm/INSTANT support.
-- Compatibility: Standard MySQL 8.0 syntax (does NOT use unsupported ADD COLUMN IF NOT EXISTS).
-- Destructive Operations: NONE (purely additive nullable-safe DEFAULT 1 columns; never drops or modifies existing data).
-- Execution: Manual only via `python -m database.migration_runner upgrade --confirm-backup`.

ALTER TABLE `assets`
    ADD COLUMN `version` INT UNSIGNED NOT NULL DEFAULT 1 AFTER `scheduled_deletion_status`;

ALTER TABLE `pending_updates`
    ADD COLUMN `version` INT UNSIGNED NOT NULL DEFAULT 1 AFTER `scheduled_deletion_status`;
