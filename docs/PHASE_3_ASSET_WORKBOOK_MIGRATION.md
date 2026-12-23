# Phase 3 — Asset Management, Workbook & Custom Field Migration

## 1. Objective & Preservation Strategy

Phase 3 migrates asset management, workbook lifecycle processing, custom field management, pending update review, and verification/renewal data access to the **PyMySQL + DBUtils + MySQL 8** repository architecture using a **dual-track, additive, non-breaking** design.

- Active default backend remains **SQLite + SQLAlchemy** (`DATABASE_BACKEND` unset or `sqlite`).
- Zero UI, CSS, JavaScript, route URL, HTTP method, or API response contract changes.
- Zero SQLAlchemy removals and zero changes to unrelated modules (monitoring, domain renewal, SSL reader, chat, Gmail, Firebase, push, scheduler).
- Strict **10-day retention policy** (`retention_status = 'ACTIVE'`, `expires_at > now`, `scheduled_deletion_status <> 'DELETED'`) enforced on all active reads including `renewal_events`.

## 2. Files Added

### Migration
- `database/migrations/005_asset_workbook_concurrency.sql` (additive `version INT UNSIGNED NOT NULL DEFAULT 1` on `assets` and `pending_updates`)

### Repositories (7 New Pure-PyMySQL Modules, 0 ORM Imports)
- `app/repositories/asset_repository.py`
- `app/repositories/asset_relationship_repository.py`
- `app/repositories/asset_access_repository.py`
- `app/repositories/custom_field_repository.py`
- `app/repositories/workbook_repository.py`
- `app/repositories/pending_update_repository.py`
- `app/repositories/verification_repository.py`

### Services (4 New Pure-PyMySQL Modules, 0 ORM Imports)
- `app/services/custom_field_mysql_service.py`
- `app/services/asset_mysql_service.py`
- `app/services/pending_verification_mysql_service.py`
- `app/services/workbook_mysql_service.py`

### Tests (13 New Test Modules + Package `__init__.py` Files)
- `tests/repositories/test_asset_repository.py`
- `tests/repositories/test_asset_relationship_repository.py`
- `tests/repositories/test_asset_access_repository.py`
- `tests/repositories/test_custom_field_repository.py`
- `tests/repositories/test_workbook_repository.py`
- `tests/repositories/test_pending_update_repository.py`
- `tests/repositories/test_verification_repository.py`
- `tests/services/test_asset_mysql_service.py`
- `tests/services/test_custom_field_mysql_service.py`
- `tests/services/test_workbook_mysql_service.py`
- `tests/regression/test_workbook_contracts.py`
- `tests/regression/test_asset_permissions.py`
- `tests/regression/test_existing_workbook_format.py`

## 3. Existing Files Modified (Minimal Dual-Backend Hooks)

| File | Exact Change | Why Safe |
| --- | --- | --- |
| `app/repositories/__init__.py` | Exports all 7 new Phase 3 repositories | Additive export only |
| `app/routes/workbooks.py` | Adds `_mysql_pool()` helper and delegates workbook/custom-field routes to MySQL services when `DATABASE_BACKEND == "mysql"` and `mysql_pool` is registered | SQLite path completely untouched; exact URLs/methods/JSON payloads preserved |
| `app/routes/dashboard.py` | Imports `current_app`; delegates `/api/assets` and `/api/assets/<asset_code>` to `asset_mysql_service` when `DATABASE_BACKEND == "mysql"` and `mysql_pool` is registered | SQLite path completely untouched; `/api/pending/<id>/action` deferred until Phase 4 migrates `domain_renewal_service` |
| `tests/database/test_migration_runner.py` | Updated offline plan count expectation from `4` to `5` files (still `31` `CREATE TABLE IF NOT EXISTS`) | Reflects additive migration `005` |

## 4. Key Domain & Security Guarantees Preserved

1. **Single-active workbook guarantee:** `replace_active_workbook_mysql()` deactivates the old workbook (`is_active = 0`) before activating its replacement (`is_active = 1`) inside a single transaction to satisfy `uq_workbooks_single_active`.
2. **Immutable `original_domain_purchase_date`:** Guarded in `AssetRepository.update_approved_fields()`, `asset_mysql_service.update_asset_fields_mysql()`, `workbook_mysql_service.execute_merge_mysql()`, and `pending_verification_mysql_service.apply_pending_action_mysql()`.
3. **Independent domain & SSL statuses:** Computed separately via `status_service.compute_asset_statuses()` using Asia/Kolkata calendar date and configurable inclusive warning threshold (default `15` days). `Renewal Progress` retains urgency warnings separately.
4. **Unverified uploads:** Imported workbook rows always start as `Unverified`; uploaded pending updates and merged renewal events are forced to `PENDING_CONFIRMATION`.
5. **XOR asset access ownership:** `AssetAccessRepository` validates `(user_id IS NOT NULL) ^ (contact_id IS NOT NULL)` in Python prior to issuing SQL, matching MySQL constraint `ck_asset_access_exactly_one_subject`.
6. **Atomic pending claims & conflict guards:** `PendingUpdateRepository.atomic_claim_status()` guards non-terminal status, retention, and optional optimistic `version`. `pending_verification_mysql_service` blocks self-approval, blank incoming values, stale snapshots, and disallowed fields.
7. **Formula injection & archive safety:** Export sanitizes cells starting with `=`, `+`, `-`, `@`, `\t`, `\r`; uploads reuse `workbook_validation_service` / `resolve_confined_path`.
8. **Custom field monitoring opt-in:** Newly detected fields start as `DETECTED_UNMAPPED` with `is_monitoring_enabled = False`; date/datetime fields cannot enable monitoring without approval, purpose, verification method, and notification rules.

## 5. Deferred Scope (Phase 4+)

- `/api/pending/<int:pending_id>/action` dual-backend hook (depends on `domain_renewal_service.py` migration).
- `POST /api/retention/purge` PyMySQL purge implementation.
- Live MySQL 8 integration testing, live Flask route testing, and live `openpyxl` `.xlsx` round-trip testing (blocked by container environment).
