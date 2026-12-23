# Phase 4.8.1 — Dashboard Route Remediation & Inventory

## Scope

Phase 4.8.1 completes pure-PyMySQL branches for all remaining dashboard API routes in `app/routes/dashboard.py`, repairs critical runtime defects discovered in existing MySQL dashboard paths, preserves every SQLite branch unchanged, and maintains zero SQLAlchemy/ORM imports in MySQL execution paths.

## Summary of Changes

### New Files
- `app/repositories/contact_repository.py`: Pure-PyMySQL repository for `authorised_contacts` and `contact_verification_challenges` with column allowlists, parameterized `%s` SQL, 10-day retention filtering, authoritative verification helpers (`is_email_verified_authoritative`, `is_phone_verified_authoritative`), safe serializers (never exposing `token_salt` or `token_hash`), and atomic challenge claim/attempt-increment helpers.
- `app/services/contact_mysql_service.py`: Pure-PyMySQL contact management & channel verification service mirroring legacy `verification_service.py` guarantees (cryptographic tokens/OTPs, salted SHA-256 hashing, `hmac.compare_digest`, resend cooldown, hourly cap, attempt lockout, replacement identity workflow, emergency disable confirmation+reason, honest `NOT_CONFIGURED` delivery status, audit logging, and 10-day retention cap).
- `tests/services/test_phase4_8_1_dashboard.py`: Isolated unit, contract, and AST ORM-isolation test suite covering all Phase 4.8.1 additions and bug fixes.

### Modified Files
- `app/repositories/__init__.py`: Exported `ContactRepository`.
- `app/repositories/asset_access_repository.py`: Added `"SUBMIT"` to `ALLOWED_ACCESS_LEVELS` and added `revoke_all_for_contact(contact_id, connection=...)`.
- `app/repositories/audit_log_repository.py`: Added optional `target_id` filter to `list_recent(...)`.
- `app/repositories/monitoring_repository.py`: Added `list_logs_for_workbook(...)` with workbook and permitted asset PK scoping.
- `app/repositories/notification_repository.py`: Added optional `channel_filter` parameter to `list_deliveries(...)`.
- `app/services/pending_verification_mysql_service.py`: Added atomic `CANCEL` action support (submitter or approver authorization, terminal-state guard, independent `domain_renewal_in_progress`/`ssl_renewal_in_progress` recomputation, audit events for `CANCEL`, `CLARIFY`, and `REJECT`).
- `app/services/dashboard_mysql_service.py`:
  - Fixed `compute_asset_statuses` calls to pass `SimpleNamespace` via `_asset_to_ns(row)` and read `st["domain"]["status"]` / `st["ssl"]["status"]`.
  - Fixed `pending_open_count` to call `PendingUpdateRepository.list_open_for_workbook(...)` (removed nonexistent `open_only=True` kwarg) and apply permitted asset scoping.
  - Wired `VerificationRepository.list_renewal_events_by_workbook(...)` to populate `renewal_events_count`, `domain_renewals_count`, `ssl_renewals_count`, and `recent_renewals`.
  - Added `_get_threshold_days_mysql(...)` reading `expiry_warning_threshold_days` from `system_settings` with config fallback.
  - Forwarded `channel_filter` in `get_notifications_payload_mysql(...)`.
  - Added pure-PyMySQL payload builders: `get_renewals_payload_mysql`, `get_domains_payload_mysql`, `get_ssl_payload_mysql`, `get_access_assets_catalog_mysql`.
- `app/routes/dashboard.py`:
  - Imported `OPEN_PENDING_STATUSES as _CMP_OPEN_PENDING_STATUSES` from pure-stdlib `app.services.comparison_service`.
  - Added `_user_has_permission_active(user, permission)` and updated `pending_page`, `ssl_page`, `domains_page`, and `chat_page` to eliminate `NameError` in MySQL mode.
  - Guarded `api_pending_list`, `api_pending_detail`, and `api_pending_action` with `if _is_mysql_mode():` instead of unconditionally calling `_mysql_pool()` (fixing SQLite-mode `RuntimeError`).
  - Forwarded `channel_filter` in `api_notifications`.
  - Added pure-PyMySQL `if _is_mysql_mode():` branches for all 15 previously unmigrated API routes while keeping every legacy SQLite branch untouched.

## Complete Dashboard Route Inventory (38 Routes)

| URL | Method | Auth / Role | Permission / Scope | SQLite Status | MySQL Status | MySQL Repo / Service | MySQL ORM Status | Unit/Static Test |
|---|---|---|---|---|---|---|---|---|
| `/overview` | GET | `@login_required` | Authenticated | Preserved | Template-only | None | Clean | Static AST |
| `/assets` | GET | `@login_required` | Authenticated | Preserved | Template-only | None | Clean | Static AST |
| `/pending` | GET | `@login_required` | `_user_has_permission_active("SUBMIT_UPDATE")` | Preserved | Fixed (`NameError` eliminated) | `authorization_mysql_service` | Clean | Static AST |
| `/renewals` | GET | `@login_required` | Authenticated | Preserved | Template-only | None | Clean | Static AST |
| `/ssl` | GET | `@login_required` | `_user_has_permission_active("SUBMIT_UPDATE")` | Preserved | Fixed (`NameError` eliminated) | `authorization_mysql_service` | Clean | Static AST |
| `/domains` | GET | `@login_required` | `SUBMIT_UPDATE` / `APPROVE_UPDATES` | Preserved | Fixed (`NameError` eliminated) | `authorization_mysql_service` | Clean | Static AST |
| `/chat` | GET | `@login_required` | `_user_has_permission_active("USE_AGENT")` | Preserved | Fixed (`NameError` eliminated) | `authorization_mysql_service` | Clean | Static AST |
| `/contacts` | GET | `@login_required` | `ADMIN_ROLES` check (403) | Preserved | Template-only | None | Clean | Static AST |
| `/notifications` | GET | `@login_required` | Authenticated | Preserved | Template-only | None | Clean | Static AST |
| `/audit` | GET | `@login_required` | Authenticated | Preserved | Template-only | None | Clean | Static AST |
| `/settings` | GET | `@login_required` | Authenticated | Preserved | Template-only | None | Clean | Static AST |
| `/verify/email/<token>` | GET | Public (CSRF confirm page) | None (never consumes on GET) | Preserved | Template-only | None | Clean | Static AST |
| `/api/dashboard/overview` | GET | `VIEW_ROLES` | Asset-scoped | Preserved | Fixed (statuses, pending count, renewals) | `dashboard_mysql_service` | Clean | Mocked Unit + AST |
| `/api/assets` | GET | `VIEW_ROLES` | Asset-scoped | Preserved | Existing (`DATABASE_BACKEND == "mysql"`) | `asset_mysql_service` | Clean | Static AST |
| `/api/assets/<asset_code>` | GET | `VIEW_ROLES` | Asset-scoped | Preserved | Existing (`DATABASE_BACKEND == "mysql"`) | `asset_mysql_service` | Clean | Static AST |
| `/api/pending` | GET | `VIEW_ROLES` | Asset-scoped | Preserved (guard fixed) | Fixed (`_CMP_OPEN_PENDING_STATUSES`) | `PendingUpdateRepository`, `AssetRepository` | Clean | Static AST |
| `/api/pending/<int:pending_id>` | GET | `VIEW_ROLES` | Asset-scoped | Preserved (guard fixed) | Fixed (guard fixed) | `PendingUpdateRepository`, `AssetRepository` | Clean | Static AST |
| `/api/pending/<int:pending_id>/action` | POST | `VIEW_ROLES` | Approver (`APPROVE`/`REJECT`/`CLARIFY`) or Submitter/Approver (`CANCEL`) | Preserved (guard fixed) | Added `CANCEL` + audit logs | `pending_verification_mysql_service` | Clean | Mocked Unit + AST |
| `/api/renewals` | GET | `VIEW_ROLES` | Asset-scoped | Preserved | Added (Phase 4.8.1) | `dashboard_mysql_service.get_renewals_payload_mysql` | Clean | Mocked Unit + AST |
| `/api/domains` | GET | `VIEW_ROLES` | Asset-scoped | Preserved | Added (Phase 4.8.1) | `dashboard_mysql_service.get_domains_payload_mysql` | Clean | Mocked Unit + AST |
| `/api/ssl` | GET | `VIEW_ROLES` | Asset-scoped + run redaction | Preserved | Added (Phase 4.8.1) | `dashboard_mysql_service.get_ssl_payload_mysql` | Clean | Mocked Unit + AST |
| `/api/contacts` | GET | `ADMIN_ROLES` | Admin-only | Preserved | Added (Phase 4.8.1) | `contact_mysql_service.list_contacts_mysql` | Clean | Mocked Unit + AST |
| `/api/contacts/<int:contact_id>` | GET | `ADMIN_ROLES` | Admin-only | Preserved | Added (Phase 4.8.1) | `contact_mysql_service.get_contact_detail_mysql` | Clean | Mocked Unit + AST |
| `/api/contacts` | POST | `ADMIN_ROLES` | Admin-only | Preserved | Added (Phase 4.8.1) | `contact_mysql_service.create_contact_mysql` | Clean | Mocked Unit + AST |
| `/api/contacts/<int:contact_id>` | PATCH | `ADMIN_ROLES` | Admin-only | Preserved | Added (Phase 4.8.1) | `contact_mysql_service.update_contact_mysql` | Clean | Mocked Unit + AST |
| `/api/contacts/<int:contact_id>/enable` | POST | `ADMIN_ROLES` | Admin-only | Preserved | Added (Phase 4.8.1) | `contact_mysql_service.enable_contact_mysql` | Clean | Mocked Unit + AST |
| `/api/contacts/<int:contact_id>/disable` | POST | `ADMIN_ROLES` | Admin-only | Preserved | Added (Phase 4.8.1) | `contact_mysql_service.disable_contact_mysql` | Clean | Mocked Unit + AST |
| `/api/contacts/<int:contact_id>/assets` | POST | `ADMIN_ROLES` | Admin-only | Preserved | Added (Phase 4.8.1) | `contact_mysql_service.assign_contact_assets_mysql` | Clean | Mocked Unit + AST |
| `/api/contacts/<int:contact_id>/verify/request` | POST | `ADMIN_ROLES` | Admin-only | Preserved | Added (Phase 4.8.1) | `contact_mysql_service.request_channel_verification_mysql` | Clean | Mocked Unit + AST |
| `/api/contacts/<int:contact_id>/verify/phone` | POST | `ADMIN_ROLES` | Admin-only | Preserved | Added (Phase 4.8.1) | `contact_mysql_service.verify_phone_otp_mysql` | Clean | Mocked Unit + AST |
| `/api/verify/email` | POST | Public (token-verified) | Single-use hashed token | Preserved | Added (Phase 4.8.1) | `contact_mysql_service.verify_email_token_mysql` | Clean | Mocked Unit + AST |
| `/api/contacts/<int:contact_id>/activity` | GET | `ADMIN_ROLES` | Admin-only | Preserved | Added (Phase 4.8.1) | `contact_mysql_service.get_contact_activity_mysql` | Clean | Mocked Unit + AST |
| `/api/access/assets-catalog` | GET | `ADMIN_ROLES` | Admin-only | Preserved | Added (Phase 4.8.1) | `dashboard_mysql_service.get_access_assets_catalog_mysql` | Clean | Mocked Unit + AST |
| `/api/notifications` | GET | `VIEW_ROLES` | User-scoped / Admin all | Preserved | Fixed (`channel_filter` forwarded) | `dashboard_mysql_service.get_notifications_payload_mysql` | Clean | Mocked Unit + AST |
| `/api/audit` | GET | `ADMIN_ROLES` | Admin-only | Preserved | Existing | `dashboard_mysql_service.get_audit_payload_mysql` | Clean | Static AST |
| `/api/settings` | GET | `VIEW_ROLES` | Admin-redacted | Preserved | Existing | `dashboard_mysql_service.get_settings_payload_mysql` | Clean | Static AST |
| `/api/admin/health` | GET | `ADMIN_ROLES` | Admin-only (409 on SQLite) | Preserved | Existing | `dashboard_mysql_service.get_admin_health_summary_mysql` | Clean | Static AST |
| `/api/chat` | POST | `VIEW_ROLES` | Authenticated + active wb | Preserved | Existing | `chat_mysql_service.intake_user_message_mysql` | Clean | Static AST |
