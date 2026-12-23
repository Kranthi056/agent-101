# Phase 3 — Workbook Compatibility Report

## 1. Source Workbook Availability (Honest Disclosure)

- Referenced file: `Website List - SSL Certificates & Domain Expiry Tracking.xlsx`
- **Repository status:** **NOT PRESENT** anywhere in the repository filesystem (0 `.xlsx`, `.xls`, or `.csv` files exist).
- **Container dependency status:** `openpyxl` is **NOT installed** in this Linux Python 3.11 container.
- Consequently, **no byte-level or live Excel-file comparison** against that file was performed, and **no fake `.xlsx` file** was created. Live `openpyxl` round-trip tests are explicitly guarded with `unittest.skipIf(not HAS_OPENPYXL, ...)`.

## 2. Column Count Discrepancy Disclosure

Earlier requirements refer to "18 original source columns". The repository's canonical export definition in `app/services/workbook_mapping_service.py` actually defines:

- **`Current` sheet:** **33 canonical export columns** (`CURRENT_EXPORT_COLUMNS`)
- **`Updated / Pending Verification` sheet:** **19 canonical export columns** (`PENDING_EXPORT_COLUMNS`)
- **`All Renewals / History` sheet:** **17 canonical export columns** (`RENEWALS_EXPORT_COLUMNS`)

When exporting an active workbook, `workbook_mysql_service.export_active_workbook_mysql()` preserves those exact 3 sheet names and exact 33 / 19 / 17 column orderings, appending only `APPROVED` custom field columns not already present in `CURRENT_EXPORT_COLUMNS`.

## 3. Supported Formats & Header Preservation

| Format | Detection Rule | Behaviour |
| --- | --- | --- |
| Three-sheet operational | Exact sheets: `Current`, `Updated / Pending Verification`, `All Renewals / History` (+ optional `Notes`/`Guidance`/`Instructions`) | Canonical import into `assets`, `pending_updates`, `renewal_events`, `workbook_guidance` |
| Legacy two-sheet | Single sheet `Website & Domain List` (+ optional `Notes`/`Guidance`/`Instructions`) | Maps known headers via `CURRENT_HEADER_ALIASES`; extracts `Notes` into `workbook_guidance`; never invents missing dates/costs/events |
| Unknown / extra columns | Any header outside alias maps | **Never discarded**: preserved in `assets.extra_fields_json` and synced into `custom_field_definitions` (`DETECTED_UNMAPPED`) + `asset_custom_field_values` |

## 4. Safety & Integrity Rules Preserved

- **Formula injection defense:** `_sanitize_excel_cell()` prefixes leading `=`, `+`, `-`, `@`, `\t`, `\r` with `'`.
- **Safe filenames & paths:** Display names sanitized via `_sanitize_display_filename()`; disk operations confined via `app.utils.security.resolve_confined_path()`.
- **Multi-label public suffix linking:** Uses `workbook_schema_core.extract_registered_root_domain()` (e.g., `portal.example.co.in` -> `example.co.in`, `mail.agency.gov.in` -> `agency.gov.in`). Links subdomains only when the parent exists in the workbook.
- **No fabricated verification or history:** Uploaded rows default to `Unverified`; pending rows and merged renewals are forced to `PENDING_CONFIRMATION`.
- **No permanent history:** All workbook rows, assets, pending updates, guidance, custom fields, and `renewal_events` inherit the strict 10-day retention cap.
