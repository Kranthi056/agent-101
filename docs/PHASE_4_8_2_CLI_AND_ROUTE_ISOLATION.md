# Phase 4.8.2 — CLI, Worker & Legacy Route Isolation

## Summary

Phase 4.8.2 completed MySQL-mode isolation across legacy Flask routes, all 7 Flask CLI commands, the standalone background workers, and the shared workbook validation parser. Zero SQLAlchemy, Flask-SQLAlchemy, Flask-Migrate, Alembic, or SQLite service imports execute on MySQL code paths. SQLite behavior is preserved unchanged.

## 1. Legacy Route Isolation

### `app/routes/domain_renewals.py` (7 routes — full pure-PyMySQL support)
- Replaced top-level `from app.models.user import ADMIN_ROLES, VIEW_ROLES` with `from app.security.auth_user import ADMIN_ROLES, VIEW_ROLES`.
- Removed top-level `app.services.domain_renewal_service` import; lazily loaded only when `DATABASE_BACKEND != "mysql"` via `_sqlite_domain_renewal_service()`.
- Added `_require_mysql_pool()` failing closed with `RuntimeError` if `DATABASE_BACKEND=mysql` and `mysql_pool` is absent (never falls back to SQLite).
- Implemented `/app/services/domain_renewal_mysql_service.py` (pure PyMySQL, zero ORM imports) covering all 7 endpoints:
  - `GET /api/domain-renewals/pending` → `list_domain_renewal_submissions_mysql`
  - `POST /api/domain-renewals` → `submit_domain_renewal_mysql` (field allowlist, subdomain safeguard, verified expiry preserved, optional `domain_renewal_in_progress`, 10-day retention cap)
  - `GET /api/domain-renewals/<int:pending_id>` → `get_domain_renewal_detail_mysql`
  - `POST /api/domain-renewals/<int:pending_id>/approve` → `approve_domain_renewal_mysql` (atomic claim, self-approval denial, stale-expiry conflict protection, duplicate event guard, strictly DOMAIN fields — SSL & `original_domain_purchase_date` untouched)
  - `POST /api/domain-renewals/<int:pending_id>/reject` → `reject_domain_renewal_mysql`
  - `POST /api/domain-renewals/<int:pending_id>/cancel` → `cancel_domain_renewal_mysql`
  - `GET /api/domain-renewals/history` → `list_domain_renewal_history_mysql`

### `app/routes/renewal_agent.py` (5 routes — MySQL reads + honest `501 NOT_CONFIGURED` for unported mutations)
- Replaced top-level `from app.models.user import ADMIN_ROLES, VIEW_ROLES` with `from app.security.auth_user import ADMIN_ROLES, VIEW_ROLES`.
- Removed top-level imports of `AuthorisedContact`, `authorization_service`, `incoming_gmail_service`, and `renewal_agent_service`; loaded lazily strictly in SQLite mode.
- Added `list_cases_by_workbook` and `list_incoming_messages` (10-day retention filtered) to `app/repositories/verification_repository.py`.
- MySQL branches:
  - `GET /api/renewal-agent/cases`: pure-PyMySQL scoped list via `VerificationRepository.list_cases_by_workbook` + `AuthorizationRepository`.
  - `GET /api/renewal-agent/cases/<int:case_id>`: pure-PyMySQL asset-scoped case detail.
  - `GET /api/renewal-agent/messages`: admin-only pure-PyMySQL incoming message metadata via `VerificationRepository.list_incoming_messages`.
  - `POST /api/renewal-agent/cases/<int:case_id>/reverify`: controlled `501` JSON `{"code": "NOT_CONFIGURED", "status": "NOT_CONFIGURED"}` (zero SQLite fallback).
  - `POST /api/renewal-agent/chat-submit`: enforces `PERM_USE_AGENT` (`403`) and message validation (`400`), then returns controlled `501` JSON `{"code": "NOT_CONFIGURED", "status": "NOT_CONFIGURED"}` (zero SQLite fallback).

### `app/routes/workbooks.py` (all routes preserved)
- Removed top-level imports of `app.services.retention_service` and `app.services.workbook_service`.
- Added lazy SQLite-only loaders `_sqlite_workbook_service()` and `_sqlite_retention_service()`.
- Updated `_mysql_pool()` to fail closed when `DATABASE_BACKEND=mysql` and `mysql_pool` is missing.

### `app/services/workbook_validation_service.py`
- Removed `from app.models.pending import ALLOWED_PENDING_STATUSES, PendingStatus` (previously the sole ORM import leaked into `workbook_mysql_service.py`).
- Replaced with pure-stdlib constants matching `app/models/pending.py` verbatim (`RECEIVED`, `PARSED`, `NEEDS_CLARIFICATION`, `PENDING_CONFIRMATION`, `PENDING`, `VERIFIED`, `APPROVED`, `REJECTED`, `APPLIED`, `CANCELLED`).

## 2. Flask CLI Command Inventory (`app/__init__.py`)

| Command | MySQL Mode Behavior | SQLite Mode Behavior |
|---|---|---|
| `init-db` | Already MySQL-safe: raises `ClickException` directing to `python -m database.migration_runner upgrade --confirm-backup`. | Preserved (`db.create_all()`). |
| `purge-expired` | Already MySQL-safe: calls `purge_expired_data_mysql`. | Preserved (`purge_expired_data`). |
| `create-admin` | Already MySQL-safe: calls `has_valid_admin_mysql` / `create_super_admin_mysql`. | Preserved (`create_super_admin_record`). |
| `monitoring-run` | **Fixed:** raises `ClickException` directing to `python scheduler_worker.py --run-once` and `python monitoring_worker.py --once`. | Preserved (`run_monitoring_cycle`). |
| `monitoring-status` | **Fixed:** calls `get_scheduler_status_mysql(pool, app_config=app.config)`. | Preserved (`get_scheduler_status_snapshot`). |
| `notifications-run-once` | **Fixed:** calls `process_email_delivery_cycle_mysql` and `process_push_delivery_cycle_mysql` with safe error capture. | Preserved (`process_email_delivery_cycle`, `process_push_delivery_cycle`). |
| `notifications-status` | **Fixed:** composes JSON from `get_gmail_status_snapshot_mysql`, `get_email_worker_status_snapshot_mysql`, `GmailRepository.count_deliveries_by_status`, `get_push_status_snapshot_mysql`, and `NotificationRepository.count_deliveries_by_status`. | Preserved. |

## 3. Standalone Worker Top-Level Import Remediation

Static AST scanning caught top-level SQLite service imports in three standalone workers that would load SQLAlchemy before `main()` checked `DATABASE_BACKEND`:
- `chat_worker.py`: moved `chat_job_service` and `monitoring_service` imports into the SQLite branch of `main()`.
- `notification_worker.py`: moved `email_delivery_service`, `gmail_oauth_service`, `incoming_gmail_service`, `monitoring_service`, `push_delivery_service`, and `renewal_agent_service` imports into the SQLite heartbeat loop / SQLite branch of `main()`.
- `scheduler_worker.py`: moved `monitoring_service` imports into SQLite-only helpers and the SQLite branch of `main()`.
- `monitoring_worker.py`: already MySQL-only and clean.

## 4. Defect Found & Fixed in Phase 4.8.1 Code

During Phase 4.8.2 integration review, `app/services/contact_mysql_service.py` was found calling `record_audit_event_mysql(...)` with incorrect keyword names (`actor_identity`, `target_type`, `target_id`, `action_summary`) instead of the actual signature (`actor_email`, `entity_type`, `entity_id`, `summary`). All 9 call sites were fixed and locked down by a signature-introspection regression test in `tests/services/test_phase4_8_2_cutover.py`.
