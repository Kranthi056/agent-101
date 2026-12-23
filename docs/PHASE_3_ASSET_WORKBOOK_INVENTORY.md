# Phase 3 — Asset Management, Workbook & Custom Field Inventory

## 1. Scope & Preservation Baseline

Phase 3 is a **controlled, additive, dual-track, backward-compatible migration** of asset management, workbook lifecycle processing, custom fields, pending updates, and verification/renewal records from SQLAlchemy to the PyMySQL + DBUtils + MySQL 8 repository architecture.

- Active default database backend remains **SQLite + SQLAlchemy** (no automatic backend switch).
- Existing UI, Flask routes, URLs, HTTP methods, request/response contracts, 10-day retention policy, Asia/Kolkata status calculations, UTC storage, and `openpyxl` workbook processing rules are preserved intact.
- SQLAlchemy is **not** removed globally, and unrelated modules (auth, monitoring, domain renewal, SSL reader, chat, Gmail, Firebase, push, scheduler) are **not** migrated in this phase.

---

## 2. Actual Models & Existing MySQL 8 Tables

All Phase 3 tables already exist in migrations `001_initial_schema.sql`–`003_operational_schema.sql` (no duplicate tables created):

| SQLAlchemy Model File | Model Class | Existing MySQL 8 Table | Migration File | Key Constraints / Notes |
| --- | --- | --- | --- | --- |
| `app/models/asset.py` | `Asset` | `assets` | `001_initial_schema.sql` | Unique `(workbook_id, asset_id)`, self-FK `parent_domain_id`, immutable `original_domain_purchase_date`, independent domain & SSL columns, `extra_fields_json` |
| `app/models/workbook.py` | `Workbook` | `workbooks` | `001_initial_schema.sql` | Stored generated `active_slot` + `UNIQUE KEY uq_workbooks_single_active` |
| `app/models/workbook.py` | `WorkbookStatusHistory` | `workbook_status_history` | `001_initial_schema.sql` | FK `workbook_id` (`ON DELETE CASCADE`) |
| `app/models/workbook.py` | `WorkbookGuidance` | `workbook_guidance` | `001_initial_schema.sql` | FK `workbook_id` (`ON DELETE CASCADE`) |
| `app/models/custom_field.py` | `CustomFieldDefinition` | `custom_field_definitions` | `001_initial_schema.sql` | Unique `field_key`, check constraints on `data_type` & `status` |
| `app/models/custom_field.py` | `AssetCustomFieldValue` | `asset_custom_field_values` | `001_initial_schema.sql` | Unique `(asset_id, field_definition_id)` |
| `app/models/access.py` | `AssetAccessAssignment` | `asset_access_assignments` | `002_authentication_schema.sql` | XOR check `ck_asset_access_exactly_one_subject` (`user_id` vs `contact_id`) |
| `app/models/pending.py` | `PendingUpdate` | `pending_updates` | `003_operational_schema.sql` | Unique `(workbook_id, update_id)` |
| `app/models/renewal.py` | `RenewalEvent` | `renewal_events` | `003_operational_schema.sql` | Unique `(workbook_id, event_id)` + duplicate guard `(workbook_id, asset_code, renewal_type, effective_renewal_date, new_expiry_date)` |
| `app/models/renewal_agent.py` | `RenewalVerificationCase` | `renewal_verification_cases` | `003_operational_schema.sql` | Check `ck_renewal_ver_case_type` (`DOMAIN` or `SSL`) |
| `app/models/renewal_agent.py` | `IncomingRenewalMessage` | `incoming_renewal_messages` | `003_operational_schema.sql` | Unique `(connection_key, gmail_message_id)` |
| `app/models/setting.py` | `SystemSetting` | `system_settings` | `001_initial_schema.sql` | Stores `workbook_system_state` & `expiry_warning_threshold_days` |

Optional additive migration `005_asset_workbook_concurrency.sql` adds `version INT UNSIGNED NOT NULL DEFAULT 1` to `assets` and `pending_updates` for optimistic concurrency control without altering or recreating any existing table definition.

---

## 3. Source Workbook File & Canonical Column Inventory

> **Important honest finding:** The source file `Website List - SSL Certificates & Domain Expiry Tracking.xlsx` is **not present anywhere in the repository filesystem**. Zero `.xlsx`, `.xls`, or `.csv` files exist in this repo. Therefore, byte-level or live Excel-file inspection against that workbook could not be performed.

Canonical export definitions found in `app/services/workbook_mapping_service.py`:

- **Note on column-count discrepancy:** Earlier requirements reference "18 original source columns". The actual repository code in `workbook_mapping_service.py` defines **33 canonical export columns** for `Current`, **19 columns** for `Updated / Pending Verification`, and **17 columns** for `All Renewals / History`.
- **Legacy two-sheet support:** `Website & Domain List` (+ optional `Notes` -> `workbook_guidance`) is supported via `detect_workbook_format()` and header alias maps.
- **No silent column dropping:** Unmapped/extra columns from uploaded Excel files are preserved in `assets.extra_fields_json` and registered in `custom_field_definitions` / `asset_custom_field_values` as `DETECTED_UNMAPPED`.

### `Current` Sheet (33 canonical columns)
`Asset ID`, `Parent Domain ID`, `Parent / Registered Root Domain`, `S. No.`, `Organisation`, `Record Owner / Responsible Person`, `Domain / Subdomain`, `Type`, `Domain Registrar`, `Domain Purchase Date`, `Domain Purchase Cost`, `Domain Renewal Cost`, `Domain Expiry Date`, `Domain Auto-Renew`, `Domain Expiry Notification`, `Domain Renewal Status`, `Latest Domain Renewal Start Date`, `SSL Provider`, `SSL Purchase / Issue Date`, `SSL Cost`, `SSL Expiry Date`, `SSL Renewal Status`, `Website / System`, `Website URL`, `Last SSL Check`, `SSL Check Status`, `Domain Verification Status`, `SSL Verification Status`, `Last Independently Verified`, `Verification Status`, `Verification Source`, `Missing Fields`, `Monitoring Enabled`.

### `Updated / Pending Verification` Sheet (19 canonical columns)
`Update ID`, `Received Date/Time`, `Source Channel`, `Sender Identity`, `Asset ID`, `Organisation`, `Domain / Hostname`, `Asset Type`, `Update Type`, `Field Name`, `Previous Value`, `Proposed Value`, `Renewal Start Date`, `Proposed Expiry Date`, `Evidence`, `Processing Status`, `Reviewer`, `Confirmation Date`, `Rejection Reason`.

### `All Renewals / History` Sheet (17 canonical columns)
`Event ID`, `Asset ID`, `Organisation`, `Domain / Hostname`, `Asset Type`, `Renewal Type`, `Previous Issue / Start Date`, `Previous Expiry Date`, `New Issue / Start Date`, `New Expiry Date`, `Effective Renewal Date`, `Source Channel`, `Authorised Sender`, `Verification Method`, `Confirmation Status`, `Renewal Cost`, `Notes`.

---

## 4. Existing Phase 3 Services & Pure-Stdlib Reuse

| Module | ORM Status | Phase 3 Strategy |
| --- | --- | --- |
| `app/services/workbook_schema_core.py` | **Pure stdlib (0 ORM imports)** | Reuse directly (`extract_registered_root_domain`, `validate_custom_field_value`, `can_enable_custom_field_monitoring`, `make_custom_field_key`) |
| `app/services/workbook_mapping_service.py` | **Pure stdlib (0 ORM imports)** | Reuse directly (sheet names, 33/19/17 column lists, header aliases, `detect_workbook_format`, `compute_missing_fields`, `resolve_parent_domain_links`) |
| `app/services/comparison_service.py` | **Pure stdlib (0 ORM imports)** | Reuse directly (supports dicts and ORM objects via `_get_field()`, `compare_field_change`, `resolve_target_asset_field`, `is_self_approval`) |
| `app/services/status_service.py` | Lazy `app.models.setting` import w/ fallback `15` | Call with explicit `threshold_days` read from `system_settings` via PyMySQL |
| `app/services/workbook_validation_service.py` | Imports `openpyxl`, `app.models.pending`, `app.utils.security` | Keep intact for SQLite; MySQL service invokes it lazily when `openpyxl` is installed |
| `app/services/workbook_merge_service.py` | Imports `Asset`, `PendingUpdate`, `RenewalEvent` (type hints) | Implement pure dict-based `build_replacement_preview_dict` & `build_merge_preview_dict` in `workbook_mysql_service.py` |
| `app/services/workbook_service.py` | Legacy SQLAlchemy (`61` broad hits / `40` narrow hits) | Retain intact; add pure-PyMySQL mirror `app/services/workbook_mysql_service.py` |
| `app/services/custom_field_service.py` | Legacy SQLAlchemy (`27` broad hits / `14` narrow hits) | Retain intact; add pure-PyMySQL mirror `app/services/custom_field_mysql_service.py` |

---

## 5. Phase 3 Route & API Contracts

### `app/routes/workbooks.py` (Dual-backend hook added)
- `GET /workbooks`
- `GET /api/workbooks/status`
- `GET /api/workbooks/guard-check`
- `POST /api/workbooks/upload`
- `GET /api/workbooks/<workbook_id>/preview`
- `GET /api/workbooks/<workbook_id>/validation`
- `POST /api/workbooks/<workbook_id>/validate`
- `POST /api/workbooks/<workbook_id>/import`
- `GET /api/workbooks/<workbook_id>/replace/preview`
- `POST /api/workbooks/<workbook_id>/replace`
- `GET /api/workbooks/<workbook_id>/merge/preview`
- `POST /api/workbooks/<workbook_id>/merge`
- `POST /api/workbooks/<workbook_id>/cancel`
- `GET /api/workbooks/active/export`
- `DELETE /api/workbooks/active`
- `POST /api/retention/purge` (stays on legacy retention path in Phase 3)
- `GET /api/custom-fields`
- `POST /api/custom-fields`
- `PATCH|PUT /api/custom-fields/<int:field_id>`

### `app/routes/dashboard.py` (Minimal surgical hooks for Phase 3 endpoints only)
- `GET /api/assets`
- `GET /api/assets/<asset_code>`
- `POST /api/pending/<int:pending_id>/action` (stays on legacy path where `domain_renewal_service` is required, while `pending_verification_mysql_service.py` provides the tested pure-PyMySQL approval/reject/clarify logic ready for Phase 4 cutover)

---

## 6. Repository Mapping (7 New Pure-PyMySQL Repositories)

| New Repository | Tables Owned | Key Operations |
| --- | --- | --- |
| `app/repositories/asset_repository.py` | `assets` | Lookup, filtered/scoped listing, facets, create, allowlisted update with immutable `original_domain_purchase_date` & optional optimistic `version`, parent link, status updates, counts, deletes |
| `app/repositories/asset_relationship_repository.py` | `assets` | Parent/children lookup, same-workbook/no-cycle/root-domain validated parent linking, clear link, list by registered root domain, orphaned subdomains |
| `app/repositories/asset_access_repository.py` | `asset_access_assignments` | XOR-validated user/contact grant & revoke, permission checks, permitted asset code sets, revoke all for user, delete by asset |
| `app/repositories/custom_field_repository.py` | `custom_field_definitions`, `asset_custom_field_values` | Definition CRUD/archive, value upsert, SQL `JOIN` fetch for asset maps, list by definition, delete by workbook |
| `app/repositories/workbook_repository.py` | `workbooks`, `workbook_status_history`, `workbook_guidance`, `system_settings` | Active lookup, create/update validation/state, single-active deactivate-then-activate, row counts, storage updates, status history, guidance entries, system workbook state |
| `app/repositories/pending_update_repository.py` | `pending_updates` | Lookup, filtered listing, open updates, create, atomic conditional `atomic_claim_status` (guards non-terminal + retention + optional `version`), mark applied, counts, delete by workbook |
| `app/repositories/verification_repository.py` | `renewal_verification_cases`, `incoming_renewal_messages`, `renewal_events` | Verification case CRUD/claim/complete, incoming message lookup/create, renewal event CRUD/list/count/delete (all honoring 10-day retention) |

---

## 7. Key Risks & Mitigations

1. **Missing source `.xlsx` & unavailable `openpyxl` in container:** Real `.xlsx` round-trip tests are guarded with `skipIf(openpyxl is None, ...)` and reported honestly as skipped. No fake `.xlsx` artifacts are generated.
2. **MySQL 8 single-active workbook unique constraint (`uq_workbooks_single_active`):** `replace_active_workbook` strictly deactivates the old workbook (`is_active = 0`) before setting the new workbook active (`is_active = 1`) inside a single transaction.
3. **Immutable `original_domain_purchase_date`:** Enforced in both `AssetRepository.update_approved_fields()` and `workbook_mysql_service.execute_merge()`.
4. **Concurrent pending approval races:** `PendingUpdateRepository.atomic_claim_status()` uses a conditional `UPDATE ... WHERE processing_status NOT IN (...) AND expires_at > %s AND retention_status = 'ACTIVE' AND scheduled_deletion_status <> 'DELETED'` (plus optional `AND version = %s`).
5. **Dual-track isolation:** Route hooks check `DATABASE_BACKEND == "mysql"` and `"mysql_pool" in current_app.extensions`, leaving the active SQLite + SQLAlchemy path untouched.
6. **10-day retention on all records including `renewal_events`:** Every read query filters `retention_status = 'ACTIVE'`, `expires_at > now`, and `scheduled_deletion_status <> 'DELETED'`.
