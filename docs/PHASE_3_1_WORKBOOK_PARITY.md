# Phase 3.1 — Workbook Parity Report

## Implemented Fixes in `app/services/workbook_mysql_service.py`

### 1. Four Excel Export Mismatches Fixed
1. **`Parent Domain ID`:** Exports the parent asset's business `asset_id` string (resolved via `parent_code_by_pk`) instead of the internal numeric primary key.
2. **`Domain Purchase Date`:** Prefers immutable `original_domain_purchase_date`, falling back to `domain_purchase_date` only when absent.
3. **`Domain Renewal Status`:** Normalized to uppercase underscore form (`.upper().replace(" ", "_")`, e.g., `"Renewal Progress"` -> `"RENEWAL_PROGRESS"`).
4. **`Reviewer`:** Exports reviewer email via `UserRepository.find_emails_by_ids()` instead of numeric `reviewer_id`.

### 2. Merge Parity & Normalization
- Enhanced `_compare_val()` to normalize `Decimal`, `bool` (preserving `bool` distinct from numeric `int`/`float`), `datetime`, and whitespace strings.
- Added post-upsert `parent_domain_id` linking pass in `execute_merge_mysql()` so newly inserted child/parent rows link accurately in the same merge operation.
- Passed explicit `threshold_days` into `compute_asset_statuses()` from `_build_asset_payload()` and `_asset_to_export_row()` (and likewise in `asset_mysql_service.py` and `pending_verification_mysql_service.py`).

### 3. Pending Verification Sibling & Renewal Event Parity (`pending_verification_mysql_service.py`)
- Replaced hardcoded `open_siblings = []` with `pending_repo.list_open_for_workbook()` so `*_renewal_in_progress` is cleared only when no other open renewal request of the same type remains.
- Created `RenewalEvent` records via `VerificationRepository.create_renewal_event()` on approved `DOMAIN`/`SSL` expiry renewals.
- Replaced broken `to_ist_date` import with `IST` constant from `app.utils.time_utils`.

## Physical Source `.xlsx` Status
- Repository scan for `.xlsx`, `.xls`, and `.csv` files returned **0 files**.
- Exact column-by-column verification against the original 18-column Excel workbook file is therefore:
  **`BLOCKED BY MISSING INPUT OR EXTERNAL SERVICE`** (original physical `.xlsx` file is not present in this repository).
- Code-level export parity, `_compare_val()` normalization, formula-injection sanitization, replacement preview, and self-approval guards are verified via isolated mocked unit tests (`tests/services/test_workbook_mysql_service.py` and `tests/services/test_phase31_remediation.py`).
