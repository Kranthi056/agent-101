# Complete Cross-Phase Audit — Phases 1, 2, and 3
## PyMySQL + DBUtils + MySQL 8 Migration Readiness Review

**Audit Mode:** STRICT AUDIT-ONLY (zero existing application, migration, test, or dependency files modified)  
**Audit Date:** 2026-12-22  
**Repository:** `Kranthi056/agent5` — Website, SSL & Domain Renewal Intelligence Agent  
**Environment:** Linux container, Python `3.11.2` (no `pip`, no `pytest`, no installed `Flask`/`Flask-Login`/`Flask-SQLAlchemy`/`Flask-Migrate`/`SQLAlchemy`/`python-dotenv`/`PyMySQL`/`DBUtils`/`werkzeug`/`openpyxl`, no reachable MySQL 8 server, no live Gmail/push providers, no original `.xlsx` source workbook in repo).

---

## 1. Executive Summary

This independent code-level audit inspected the actual files on disk across **Phase 1 (MySQL 8 Foundation)**, **Phase 2 (Auth, 6-Digit Email OTP & Authorization)**, and **Phase 3 (Assets, Workbooks & Custom Fields)** without relying on prior completion reports.

- **Architecture & Schema Integrity:** The additive dual-track PyMySQL architecture is structurally sound. All **5 SQL migrations (`001`–`005`)** parse cleanly with zero destructive DDL, define **31 `CREATE TABLE IF NOT EXISTS` tables** (+ `schema_migrations` = **32 tables** total), declare **75 foreign keys with 0 dangling references**, **0 duplicate constraint names**, and **0 duplicate `(table, index)` names**. All 36 core Phase 1–3 Python files pass `py_compile`, and all new `database/`, `app/repositories/`, `app/security/`, and `*_mysql_service.py`/`auth_otp_service.py` modules have **0 direct SQLAlchemy/ORM imports**.
- **Unit Test Status:** All **107 static `test_*` methods** across `tests/database` (56 = 42 Phase 1 + 14 Phase 2), `tests/repositories` (30), `tests/services` (12), and `tests/regression` (9) are present and aligned with prior test-report counts. Direct `python3 -m unittest discover -s tests/database` fails with `EXIT 1` (`ModuleNotFoundError: No module named 'dotenv'` from `app/__init__.py:6`, 7 module import errors out of 28 run). All unit tests are **mocked/in-memory only**.
- **Real Blockers Found (Code Defects, Contract Mismatches & Isolation Gaps):**
  1. **Active SQLAlchemy leakage in MySQL mode** (`app/__init__.py:98-110`, `app/routes/workbooks.py:58,82,481-485`, and transitive `status_service.get_configured_threshold_days()` calls in `workbook_mysql_service.py:269,1217` and `pending_verification_mysql_service.py:248`).
  2. **Excel export contract mismatches** in `workbook_mysql_service.py` vs legacy `Asset.to_export_dict()` / `PendingUpdate.to_export_dict()` (`Parent Domain ID` integer FK vs business code, `Domain Renewal Status` Title Case vs `UPPER_SNAKE_CASE`, `Domain Purchase Date` fallback ordering, `Reviewer` numeric ID vs email).
  3. **Workbook merge parity gaps** in `workbook_mysql_service.py:execute_merge_mysql()` (missing `parent_domain_id` resolution and non-normalized conflict comparison at line 1016).
  4. **Silent OTP verification no-op hazard** in `auth_otp_service.py:511,519` when `MYSQL_AUTH_EXTENSIONS_ENABLED` is `False` (default and undocumented in `.env.example` / `app/config.py`), plus un-cleared `pending_email` when OTP delivery fails.
  5. **Connection pool recycle semantics** in `database/pool.py:154-163` (`id(raw)` metadata tracking + `raw.close()` on `PooledDB` wrapper returning the socket to the pool rather than physically recycling it).
  6. **Incomplete retention coverage & zero MySQL retention/audit layer** (no `AuditLogRepository`, no MySQL purge service, legacy `has_any_expired_records()` omits 7 tables including `auth_email_otps`).
  7. **Unhooked Phase 2/3 runtime modules** (`authorization_mysql_service.py`, `pending_verification_mysql_service.py`, `auth_otp_service.py`, registration/approval/deactivation/password-reset services, all 3 workers, and all Flask CLI commands have **0** MySQL runtime callers).
- **Live Verification Gap:** Zero live MySQL 8 integration tests, zero Flask runtime tests, zero Gmail OAuth OTP delivery tests, and zero original `.xlsx` workbook round-trip tests have been executed.

### Final Phase 4 Readiness Decision

**`READY AFTER SPECIFIC BLOCKERS ARE RESOLVED.`**

*(Justification: The foundation, SQL schema, repositories, security controls, and mocked unit tests are fundamentally well-built and non-destructive, but the specific isolation, export-contract, pool-recycle, OTP-flag, merge-parity, and live-MySQL integration blockers enumerated in Sections 11–12 must be resolved before Phase 4 expands migration scope.)*

---

## 2. Phase 1 — MySQL 8 Foundation Audit

### Inspected Files
- `database/config.py`, `database/connection.py`, `database/pool.py`, `database/transaction.py`, `database/exceptions.py`, `database/health.py`, `database/migration_registry.py`, `database/migration_runner.py`, `database/sql/__init__.py`
- `database/migrations/001_initial_schema.sql` through `005_asset_workbook_concurrency.sql`
- `app/repositories/base_repository.py`, `schema_version_repository.py`, `user_repository.py`, `authorization_repository.py`
- `app/security/auth_user.py`, `app/__init__.py`, `app/config.py`, `requirements.txt`, `.env.example`

### Verification Summary
| Component | Finding | Classification |
|---|---|---|
| `database/config.py` | Validates `DATABASE_BACKEND` (`sqlite` default / `mysql`), masks password in `__repr__`/`sanitized_summary()`, bounds timeouts/pool settings. Minor gap: line 130 only rejects `SQLALCHEMY_DATABASE_URI=sqlite:///...` when `MYSQL_HOST` is empty (allows mixed config when `MYSQL_HOST` is set). | Minor code hardening note |
| `database/connection.py` | Enforces `utf8mb4`, `DictCursor`, `autocommit=False`, `SET time_zone = '+00:00', sql_mode = 'STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION'`; safe error messages without secret leakage. | Sound (unit tested only) |
| `database/pool.py` | Bounded `DBUtils.PooledDB` (`maxshared=0`, `blocking=False`, `reset=True`, `ping=1`) gated by `threading.BoundedSemaphore(max_connections)` with `pool_timeout`. **Defect/risk (L154–L163):** `pool_recycle` tracks age by `id(raw)` (vulnerable to Python memory-address reuse or wrapper identity churn) and calls `raw.close()` which on `PooledDedicatedDBConnection` returns the connection to the pool rather than physically destroying the socket — line 163 can re-acquire the same aged socket. | **Code Defect (Moderate)** |
| `database/transaction.py` | `threading.local()` isolation, explicit `commit()`/`rollback()`, regex-validated nested `SAVEPOINT` support (`sp_ri_{depth}_{counter}`), safe `finally` cleanup. Minor note: does not verify `pool` matches `_state.pool` if multiple pools ever exist. | Sound (unit tested only) |
| `database/sql/__init__.py` | Note: `database/sql.py` does not exist; package lives at `database/sql/__init__.py`. Regex + explicit allowlist validation for dynamic SQL identifiers (`validate_identifier`, `quote_identifier`). | Doc/path note (clean code) |
| `database/migration_registry.py` & `migration_runner.py` | LF-normalized SHA-256 checksums, quote/comment-aware splitter, duplicate version rejection, `--confirm-backup` and `--approve-destructive` gates, `schema_migrations` drift detection. Honest note: MySQL DDL auto-commits per statement, and `004`/`005` `ADD COLUMN` statements are not idempotent on partial-failure retry without manual recovery. | Sound with MySQL DDL caveat |
| `database/health.py` | Reports **stale Phase 1 text** (`"SQLite + SQLAlchemy remains the active runtime backend during Phase 1."` L41 and `"mode": "foundation_only"` L53, 62, 85, 95). | Documentation/runtime inconsistency |
| `app/__init__.py` | Sets `MYSQL_FOUNDATION_ONLY = True` and logs stale Phase 1 warning (L48–L57) even after Phases 2–3. **Unconditionally** initializes `db.init_app(app)` & `migrate.init_app(...)` (L60–L66) and runs SQLAlchemy `purge_if_any_expired()` inside `@app.before_request` (L98–L110) even when `DATABASE_BACKEND=mysql`. All Flask CLI commands (L171–L285) remain SQLAlchemy-only. | **Code Defect (High — isolation)** |
| `app/config.py` & `.env.example` | `PyMySQL>=1.1.1,<2.0` and `DBUtils>=3.1.0,<4.0` present in `requirements.txt` (L19–L20). `MYSQL_*` and `DATABASE_BACKEND=sqlite` present in `.env.example`. **`MYSQL_AUTH_EXTENSIONS_ENABLED` is missing** from both `.env.example` and `app/config.py`. Also `app/config.py` has duplicate `VERIFICATION_MAX_ATTEMPTS` definitions (L65 and L139). | Config/doc gap + minor duplicate |
| `app/repositories/base_repository.py` | Parameterized `%s` queries, strict allowlists, no implicit commits, wraps errors cleanly into `DatabaseQueryError`. | Sound (unit tested only) |
| `app/security/auth_user.py` | Frozen dataclass, never stores `password_hash`, strict 10-day retention in `is_expired()` with zero admin exemption, safe `__getstate__`/`__setstate__` forcing `_account_active=False` and `retention_status='EXPIRED'` on unpickle. Note: `matches_session_version(None)` returns `True` when `expected_version is None` (L119–L120), but `load_auth_user_from_mysql()` enforces `require_session_version_claim=True` (L436–L437) when `session_version` is enabled. | Sound (flag-dependent) |

### Schema & Foreign-Key Audit (`database/migrations/001`–`005`)
Executed read-only regex verification and `python3 -m database.migration_runner plan` (EXIT 0):

| Migration | `CREATE TABLE IF NOT EXISTS` | `ALTER TABLE` | Columns Added / Notable DDL | Destructive |
|---|---:|---:|---|---|
| `001_initial_schema.sql` | 7 | 0 | Core tables | No |
| `002_authentication_schema.sql` | 5 | 1 | Deferred FK `fk_custom_field_definitions_defined_by_user_id` → `users(id)` | No (`requires_table_rebuild: true`) |
| `003_operational_schema.sql` | 18 | 0 | Operational, monitoring, Gmail, push, renewal-agent, chat-job tables (incl. XOR `CHECK` constraints) | No |
| `004_auth_otp_schema.sql` | 1 (`auth_email_otps`) | 1 | `users`: `email_verified`, `email_verified_at`, `pending_email`, `approval_status` | No (`requires_table_rebuild: true`) |
| `005_asset_workbook_concurrency.sql` | 0 | 2 | `assets.version`, `pending_updates.version` | No |
| **Total** | **31** (+ `schema_migrations` = **32**) | **4** | **75 FKs checked, 0 dangling, 0 duplicate constraints, 0 duplicate `(table, index)` names** | **0 destructive** |

*Schema Note:* `migrations/` (Alembic) contains **14 Python files** (13 version scripts `0001`–`0013` + `env.py`) serving the legacy SQLite backend.

---

## 3. Phase 2 — Authentication, 6-Digit Email OTP & Authorization Audit

### Inspected Files
- `app/repositories/auth_otp_repository.py`, `app/repositories/user_repository.py`, `app/repositories/authorization_repository.py`
- `app/services/auth_mysql_service.py`, `app/services/auth_otp_service.py`, `app/services/authorization_mysql_service.py`
- `app/routes/auth.py`

### 20-Point Feature & Security Audit
1. **Login (`auth.py:36-76` + `auth_mysql_service.py:367-408`):** Checks `is_active`, retention accessibility, `approval_status` (only if `include_auth_extensions=True`), password hash, updates `last_login_at`, stores `session["auth_session_version"]` if non-null. **Gap:** No `USER_LOGIN` audit event in MySQL branch.
2. **Logout (`auth.py:190-203` + `auth_mysql_service.py:445-458`):** Increments `session_version` when enabled, clears session claim, calls `logout_user()`. **Gap:** Silently returns `False` without revoking if `include_session_version=False`; no `USER_LOGOUT` audit event.
3. **First-run / post-expiry bootstrap (`auth.py:104-155` + `auth_mysql_service.py:332-364`):** Disabled if env admin configured, locked if valid admin exists, constant-time `hmac.compare_digest` setup token check, scrypt hashing, 10-day expiry. **Gap:** No `ADMIN_BOOTSTRAP` audit event in MySQL branch.
4. **Ordinary user registration:** Implemented in `auth_mysql_service.py:142-201` (forces `VIEWER`, `is_active=False`, `email_verified=False`, `PENDING_APPROVAL`, blocks privileged `requested_role`). **Gap:** **No Flask route** (`/register` has 0 template/route hits).
5. **Account approval:** Implemented in `auth_mysql_service.py:204-250` (requires `is_admin` + `MANAGE_USERS`, blocks non-`SUPER_ADMIN` assigning `SUPER_ADMIN`, checks retention expiry). **Gap:** **No Flask route**.
6. **Account deactivation:** Implemented in `auth_mysql_service.py:253-280` (blocks self-deactivation and non-`SUPER_ADMIN` deactivating `SUPER_ADMIN`, calls `repo.deactivate_user` incrementing `session_version`). **Gap:** **No Flask route**.
7. **Password hashing:** Lazy Werkzeug `scrypt` (`auth_mysql_service.py:74-98`), min length 10.
8. **Password reset:** Implemented in `auth_otp_service.py:535-588` (strength check, atomic `PASSWORD_RESET` OTP consumption, password update + `increment_session_version=True`). **Gap:** **No Flask route** (`/reset-password` has 0 hits).
9. **Session revocation (`session_version`):** Enforced in `load_auth_user_from_mysql()` (L435–L437) with `require_session_version_claim=True` when `session_version` column exists. **Caveat:** Disabled silently when `MYSQL_AUTH_EXTENSIONS_ENABLED` is unset/false in `app/__init__.py:83` / `app/routes/auth.py:32`.
10. **6-digit OTP generation:** `secrets.randbelow(1_000_000)` zero-padded to 6 ASCII digits (`auth_otp_service.py:132-134`).
11. **OTP storage protection:** Random 16-byte hex salt + HMAC-SHA256 bound to `salt:user_id:clean_email:purpose:otp_code` (`auth_otp_service.py:137-152`, `auth_otp_repository.py:150-200`). Zero plaintext OTP storage/logging/return.
12. **OTP expiry & retention:** Default 600s TTL (`otp_expires_at`) plus capped 10-day retention (`expires_at`); both verified in `_check_and_consume_otp_in_conn()` (L422–L425).
13. **OTP attempt limit:** Max 5 attempts, auto-invalidates on 5th failure (`auth_otp_service.py:427-459`).
14. **OTP cooldown & hourly rate limit:** Enforced (default 60s cooldown, 5/hour, `auth_otp_service.py:250-284`). Minor note: `DELIVERY_UNAVAILABLE` attempts still count against cooldown and hourly limits.
15. **OTP single-use & concurrency:** `FOR UPDATE` row lock + conditional `UPDATE ... WHERE is_used = 0 AND is_invalidated = 0` inside transaction (`auth_otp_repository.py:244-257`).
16. **OTP email & purpose binding:** Enforced in both SQL lookup (`target_email`, `purpose`) and HMAC input. Prior active OTPs for same `(user_id, purpose)` are invalidated before issuing a new one (L287–L291).
17. **Email replacement safety:** Writes `pending_email` and leaves primary `email` intact until OTP verification succeeds (`auth_otp_service.py:293-295, 519-526`). **Minor defect:** If Step 2 email delivery fails (`DELIVERY_UNAVAILABLE`/`FAILED`), Step 3 invalidates the OTP **without clearing `pending_email`**.
18. **Silent OTP no-op hazard (`auth_otp_service.py:511,519`):** **Code Defect (Moderate-High):** When `user_repo._include_auth_extensions` is `False`, `verify_email_otp()` consumes the OTP and returns `OtpVerifyResult(verified=True)` **without updating `email_verified` or replacing `email`**.
19. **Honest delivery failure handling:** `UnconfiguredEmailOtpSender` returns `DELIVERY_UNAVAILABLE`, and Step 3 marks `is_invalidated = 1` so undelivered OTPs cannot be redeemed.
20. **Authorization & contact verification (`authorization_mysql_service.py`):** Role-only RBAC (designation ignored), expired admins fail closed (`AUTH_EXPIRED_USER`), strict email/phone channel separation (`AUTH_CHANNEL_NOT_VERIFIED`), contact asset scoping enforced. **Gap:** **Zero non-test runtime callers** anywhere in `app/`.

### Phase 2 Gaps vs Prior Claims
Confirmed absent: `AuditLogRepository`, registration route, approval/deactivation routes, OTP request/verify routes, password-reset route, live Gmail OAuth OTP sender adapter, live MySQL integration tests.

---

## 4. Phase 3 — Asset Management, Workbook & Custom Field Audit

### Inspected Files
- `database/migrations/005_asset_workbook_concurrency.sql`
- `app/repositories/{asset_repository,asset_relationship_repository,asset_access_repository,custom_field_repository,workbook_repository,pending_update_repository,verification_repository}.py`
- `app/services/{custom_field_mysql_service,asset_mysql_service,pending_verification_mysql_service,workbook_mysql_service,status_service,comparison_service,workbook_mapping_service}.py`
- `app/models/{asset,pending,renewal}.py`
- `app/routes/workbooks.py`, `app/routes/dashboard.py`

### Key Concrete Findings
1. **Transitive SQLAlchemy leakage via `status_service.py` (High):**
   - `workbook_mysql_service.py:269` (`_build_asset_payload`)
   - `workbook_mysql_service.py:1217` (`_asset_to_export_row`)
   - `pending_verification_mysql_service.py:248` (`apply_pending_action_mysql`)
   - All three invoke `compute_asset_statuses()` **without** passing `threshold_days` read from MySQL `system_settings`. `status_service.get_configured_threshold_days()` (L38–L48) lazily executes `from app.models.setting import get_setting_value` (SQLAlchemy query) inside `try ... except Exception: return 15`.
   - `asset_mysql_service.py:353` (`update_asset_fields_mysql`) similarly calls `serialize_asset_row_mysql(reloaded or asset)` using default `15` rather than reading `eff_threshold`.
2. **Excel export contract mismatches (`workbook_mysql_service.py` vs legacy model `to_export_dict()`):**
   | Sheet / Column | Legacy SQLAlchemy Export | Phase 3 MySQL Export | Status |
   |---|---|---|---|
   | `Current` / `Parent Domain ID` | `self.parent_domain.asset_id` (`str`, e.g. `AST-001`) or `""` (`asset.py:145`) | `asset.get("parent_domain_id")` (raw numeric FK `int` or `None`, `workbook_mysql_service.py:1227`) | **Mismatch** |
   | `Current` / `Domain Purchase Date` | Prefers `original_domain_purchase_date`, falls back to `domain_purchase_date` (`asset.py:153-155`) | Exports `domain_purchase_date` directly (`workbook_mysql_service.py:1235`) | **Mismatch** |
   | `Current` / `Domain Renewal Status` | `UPPER_SNAKE_CASE` (e.g. `"RENEWAL_UPCOMING"`, `asset.py:165`) | Title Case (e.g. `"Renewal Upcoming"`, `workbook_mysql_service.py:1241`) | **Mismatch** |
   | `Updated / Pending Verification` / `Reviewer` | `self.reviewer.email` or `""` (`pending.py:145`) | `p.get("reviewer_id")` (numeric user ID, `workbook_mysql_service.py:1310`) | **Mismatch** |
3. **Workbook merge parity gaps (`workbook_mysql_service.py:execute_merge_mysql`):**
   - Line 1000 skips `parent_domain_code` and never links `parent_domain_id` for newly added or merged assets (legacy `workbook_service.py:797-798` links them after flush; `_persist_parsed_rows_mysql` L354–L362 does link them on initial/replace import).
   - Line 1016 compares `cur_norm != inc_val` without using `_compare_val()` (which `build_merge_preview_dict` uses), risking spurious conflicts on `Decimal`/`float` or whitespace-padded strings.
4. **Pending verification route & behavior gaps (`pending_verification_mysql_service.py`):**
   - **Unhooked:** Zero non-test callers in `app/routes/`. `dashboard.py` routes `/api/pending` (L812), `/api/pending/<int:pending_id>` (L956), and `/api/pending/<int:pending_id>/action` (L1271) remain 100% legacy SQLAlchemy.
   - Line 185 passes `competing_open_records=[]` to `compare_field_change()`, disabling competing-pending detection (though stale-snapshot, blank-incoming, immutable-field, and self-approval checks DO work with plain dicts via `comparison_service._get_field()`).
   - Approved `DOMAIN`/`SSL` expiry updates do **not** insert a `RenewalEvent` record.
5. **Active dual-backend leakage in `app/routes/workbooks.py`:**
   - L10 imports `ADMIN_ROLES, VIEW_ROLES` from `app.models.user` (ORM module).
   - `workbooks_page` (L58), `api_status` (L82), and `POST /api/retention/purge` (L481–L485) call SQLAlchemy `get_retention_overview()` / `purge_expired_data()` even when `DATABASE_BACKEND=mysql`.
   - MySQL mutation routes pass no `audit_callback` (zero audit records).
6. **Original source workbook compatibility:**
   - Repository search confirmed **0 `.xlsx`, `.xls`, or `.csv` files** in the repo.
   - Canonical export lists in `app/services/workbook_mapping_service.py` have **33** (`Current`), **19** (`Updated / Pending Verification`), and **17** (`All Renewals / History`) columns.
   - Earlier prompt references to an original 18-column file (`Website List - SSL Certificates & Domain Expiry Tracking.xlsx`) **cannot be verified** in this environment → **`BLOCKED BY ENVIRONMENT`**.
7. **Positive findings confirmed:**
   - `custom_field_mysql_service.py` cleanly mirrors detection, approval, strict monitoring opt-in, raw-value preservation, and re-validation with zero ORM imports.
   - `workbook_mysql_service.py` forces uploaded pending rows away from `VERIFIED`/`APPLIED`/`APPROVED`, deactivates old workbook before activating replacement (`uq_workbooks_single_active`), stages merged renewals safely, and applies Excel formula-injection neutralization (`_sanitize_excel_cell`).
   - `asset_mysql_service.py` preserves RBAC & asset-scope filtering, immutable `original_domain_purchase_date`, and multi-label root domain extraction.

---

## 5. Cross-Phase Wiring & Dependency Audit

| Producer → Consumer | Status | Evidence |
|---|---|---|
| `app/__init__.py` → `database/pool.py` | Wired (with stale Phase 1 flag/log) | L46–L57 initialize pool when `DATABASE_BACKEND=mysql`, still sets `MYSQL_FOUNDATION_ONLY=True` and unconditionally runs `db.init_app(app)` |
| `app/__init__.py` `load_user` → `auth_mysql_service.load_auth_user_from_mysql` | Wired (flag-dependent) | L75–L89; depends on undocumented `MYSQL_AUTH_EXTENSIONS_ENABLED` |
| `app/routes/auth.py` → `auth_mysql_service` | Partially wired | `/login`, `/setup`, `/logout` wired; no audit logging; no register/approve/deactivate/reset routes |
| `app/routes/auth.py` → `auth_otp_service` | **Not wired** | 0 imports of `auth_otp_service` outside `tests/` |
| `app/routes/*` → `authorization_mysql_service` | **Not wired** | 0 imports outside `tests/` |
| `app/routes/workbooks.py` → `workbook_mysql_service` & `custom_field_mysql_service` | Mostly wired | 14 workbook & custom-field endpoints wired; `workbooks_page` / `api_status` / `/api/retention/purge` still hit SQLAlchemy retention |
| `app/routes/dashboard.py` → `asset_mysql_service` | Partially wired | Only `/api/assets` (L565) and `/api/assets/<asset_code>` (L691) wired; all other 25+ endpoints remain legacy SQLAlchemy |
| `app/routes/dashboard.py` → `pending_verification_mysql_service` | **Not wired** | 0 imports outside `tests/`; `/api/pending*` routes remain SQLAlchemy-only |
| Phase 3 MySQL services → `status_service.py` | **Hidden ORM fallback** | `workbook_mysql_service.py:269,1217` & `pending_verification_mysql_service.py:248` omit `threshold_days` |
| Phase 1–3 MySQL layer → `AuditLogRepository` | **Missing** | No `audit_log_repository.py` in `app/repositories/` |
| Workers (`scheduler_worker.py`, `notification_worker.py`, `chat_worker.py`) & `run.py` → MySQL | **Not wired** | 0 references to `mysql` or `DATABASE_BACKEND` |
| Frontend templates/JS → new endpoints | Verified clean for existing routes | Frontend calls `/api/assets`, `/api/pending`, `/api/workbooks`, `/api/custom-fields`, `/api/retention`; 0 references to `/register`, `/reset-password`, `/otp` |

---

## 6. Reconciled SQLAlchemy / ORM Inventory

Independent scan of runtime `app/` (excluding `app/models/` [18 files], `app/repositories/` [13 files], `app/security/auth_user.py`, `*_mysql_service.py`, `auth_otp_service.py`, and Alembic `migrations/` [14 files]):

| Metric | Phase 2 Doc | Phase 3 Doc | Independent Audit Scan | Reconciliation Explanation |
|---|---:|---:|---:|---|
| `sqlalchemy` / `flask_sqlalchemy` / `flask_migrate` imports | 26 | 25 | **26** | Regex variance on `app.extensions` / multi-line import count |
| `app.models.*` imports (outside `app/models/`) | *(excluded)* | *(excluded)* | **108** | Prior docs excluded `app.models.*` imports from import column |
| `app.extensions` imports | *(partial)* | *(excluded)* | **18** | Prior Phase 3 doc explicitly excluded `app.extensions` |
| `db.session` occurrences | 336 | 336 | **336** | **Exact match** |
| Broad query regex (`.query`, `select(`, `update(`, `delete(`, `func.*(`) | 400 | 402 | **402** (23 files) | **Exact match** with Phase 3 |
| Strict query regex (`.query`, `db.select`, `sa.select`) | 318 | 316 | **316** (22 files) | **Exact match** with Phase 3 |
| **Phase-2/3-style Broad Total** (`sa_imp + sess + broad_q`) | **762** | **763** | **764** | 1-hit regex boundary diff (`26` vs `25` SA imports) |
| **Phase-2/3-style Strict Total** (`sa_imp + sess + strict_q`) | **680** | **677** | **678** | Same 1-hit import diff + 2-hit query diff (`chat_job_service`, `incoming_gmail_service`) |
| **Full Runtime Broad Total** (incl. `app.models.*` imports) | *(not shown)* | *(not shown)* | **872** | `764 + 108` `app.models.*` imports |
| **Full Runtime Broad Total** (incl. `app.models.*` + `app.extensions`) | *(not shown)* | *(not shown)* | **890** | `872 + 18` `app.extensions` imports |
| Zero-ORM Check (New Phase 1–3 MySQL layer) | 0 | 0 | **0 direct ORM imports** | 3 transitive `status_service` call sites noted above |

---

## 7. Retention Policy Audit (Strict 10-Day Complete Deletion — Option B)

- **AuthUser (`app/security/auth_user.py:105-115`):** Properly enforces `retention_status == 'ACTIVE'`, `scheduled_deletion_status != 'DELETED'`, non-null `expires_at > now`, with **no blanket admin exemption**.
- **MySQL repositories (`user`, `auth_otp`, `asset`, `workbook`, `custom_field`, `pending_update`, `verification`, `asset_access`):** Scope queries to active/non-expired rows by default and cap retention at 10 days.
- **Legacy `app/services/retention_service.py` Gaps (Concrete Code Findings):**
  1. `has_any_expired_records()` (L243–L333) **omits 7 tables**: `MessageProcessingJob`, `CustomFieldDefinition`, `AssetCustomFieldValue`, `IncomingRenewalMessage`, `RenewalVerificationCase`, `RenewalConfirmationDelivery`, and `auth_email_otps`. Because `purge_if_any_expired()` gates purging on `has_any_expired_records()`, expired rows in those tables alone will **not** trigger automatic purge.
  2. `purge_expired_data()` does **not** purge `auth_email_otps` (table created in migration `004`).
  3. `total_db_purged` compaction trigger sum (L600–L630) omits `incoming_messages_purged`, `verification_cases_purged`, and `confirmation_deliveries_purged`.
  4. **No MySQL retention/purge service exists**; MySQL `before_request` and `POST /api/retention/purge` still invoke SQLAlchemy `retention_service`.

---

## 8. Test Suite Inventory & Honest Categorization

| Category | Scope / Command | Result | Notes |
|---|---|---|---|
| **A. Syntax / Compile** | `py_compile` across 36 Phase 1–3 Python files | **PASS** (0 errors) | Read-only verification run in this audit |
| **A. Offline Migration Plan** | `python3 -m database.migration_runner plan` | **PASS** (EXIT 0) | 5 files, 0 applied, 5 pending, `has_destructive=false` |
| **B. Direct `unittest` (no stubs)** | `python3 -m unittest discover -s tests/database` | **FAIL (EXIT 1)** | 28 run, 7 module import errors: `ModuleNotFoundError: No module named 'dotenv'` (`app/__init__.py:6`) |
| **C. Isolated Mocked Unit Tests** | Static inventory: `tests/database` (12 files / 56 methods: 42 Phase 1 + 14 Phase 2), `tests/repositories` (7 / 30), `tests/services` (3 / 12), `tests/regression` (3 / 9) | **107 methods present** (prior Phase 3 report: 106 pass, 1 skipped `openpyxl`) | **Mocked/in-memory DB only**; NOT live integration tests |
| **D. Legacy Flask/SQLite Suite** | `tests/test_*.py` (21 files, 208 test methods) | **`BLOCKED BY ENVIRONMENT`** | `Flask`, `SQLAlchemy`, `pytest`, `dotenv`, `werkzeug`, `openpyxl` unavailable |
| **E. Live MySQL 8 Integration** | `migration_runner status/upgrade` & live repo/concurrency/FK tests | **`BLOCKED BY ENVIRONMENT`** | No `PyMySQL`, `DBUtils`, or reachable MySQL 8 server |
| **F. Live External Providers** | Gmail OAuth OTP delivery, Web Push, RDAP/SSL external targets | **`BLOCKED BY ENVIRONMENT`** | No credentials/network provider setup in container |

*(Reconciliation note: Phase 1 test report stated 42 tests across 9 files; verified exact sum = `6+4+3+3+6+9+2+4+5 = 42`. Phase 2 added 14 tests across 3 files = `56`. Phase 3 added 51 tests across 13 files = `107`. Earlier Phase 1 doc had an accurate count.)*

---

## 9. Issues Classified by Type

### Code Defects
1. **`app/__init__.py:98-110` (High):** `enforce_retention_on_request()` unconditionally invokes SQLAlchemy `purge_if_any_expired()` even when `DATABASE_BACKEND=mysql`.
2. **`app/routes/workbooks.py:58,82,481-485` (High):** Workbook page, `/api/workbooks/status`, and `POST /api/retention/purge` invoke SQLAlchemy retention functions in MySQL mode; L10 imports from `app.models.user`.
3. **Transitive SQLAlchemy fallback (High):** `workbook_mysql_service.py:269,1217`, `pending_verification_mysql_service.py:248`, and `asset_mysql_service.py:353` do not pass `threshold_days` read from MySQL `system_settings` to `status_service.compute_asset_statuses()`.
4. **`workbook_mysql_service.py` export mismatches (Medium):** `Parent Domain ID` (L1227), `Domain Purchase Date` (L1235), `Domain Renewal Status` (L1241), and `Reviewer` (L1310) diverge from legacy `to_export_dict()` contracts.
5. **`workbook_mysql_service.py:1000,1016` (Medium):** `execute_merge_mysql()` omits `parent_domain_id` linking and skips `_compare_val()` normalization during conflict detection.
6. **`auth_otp_service.py:511,519` (Medium-High):** `verify_email_otp()` consumes OTP and returns `verified=True` without updating `users` when `_include_auth_extensions=False`; `issue_email_otp()` (L294–L295) leaves stale `pending_email` when delivery fails.
7. **`database/pool.py:154-163` (Medium):** `pool_recycle` tracks age by `id(raw)` and calls `raw.close()` on a `PooledDB` wrapper (which returns the connection to the pool rather than physically destroying it).
8. **`retention_service.py:243-333,600-630` (Medium):** `has_any_expired_records()` omits 7 tables; `purge_expired_data()` omits `auth_email_otps`; `total_db_purged` omits 3 renewal-agent counters.
9. **`pending_verification_mysql_service.py:185,226-244` (Low-Medium):** Passes `competing_open_records=[]` (disables competing-pending check) and does not create a `RenewalEvent` on approved domain/SSL expiry updates.
10. **`app/config.py:65,139` (Low):** Duplicate `VERIFICATION_MAX_ATTEMPTS` attribute definition.

### Missing Functionality / Wiring (Not Yet Implemented)
- `AuditLogRepository` + MySQL audit logging hooks across `auth.py`, `workbooks.py`, `dashboard.py`.
- MySQL 10-day retention/purge service (incl. `auth_email_otps`).
- Flask routes for registration, admin approval/deactivation, OTP issue/verify, email replacement, password reset.
- MySQL dual-backend hooks for `authorization_mysql_service.py`, `pending_verification_mysql_service.py` (`/api/pending*`), remaining 25+ `dashboard.py` routes, Flask CLI commands, and 3 workers (`scheduler_worker.py`, `notification_worker.py`, `chat_worker.py`).
- Live Gmail OAuth adapter implementing `EmailOtpSender`.

### Environment-Only Blockers
- Python packages (`PyMySQL`, `DBUtils`, `Flask`, `Flask-Login`, `Flask-SQLAlchemy`, `Flask-Migrate`, `SQLAlchemy`, `python-dotenv`, `werkzeug`, `openpyxl`, `pytest`) and `pip` absent.
- No live MySQL 8.0+ server reachable.
- No live Gmail OAuth / Web Push / RDAP credentials.
- Original source workbook `Website List - SSL Certificates & Domain Expiry Tracking.xlsx` not present in repository.

### Documentation / Status Inconsistencies
- `app/__init__.py:48-57` (`MYSQL_FOUNDATION_ONLY = True`, Phase 1 warning log) and `database/health.py:41,53,62,85,95` (`"mode": "foundation_only"`, Phase 1 text) are stale after Phases 2–3.
- `MYSQL_AUTH_EXTENSIONS_ENABLED` is undocumented in `.env.example` and `app/config.py`.
- Prior ORM reports (`762` / `763` / `680` / `677`) excluded `108` `app.models.*` imports and `18` `app.extensions` imports (reconciled in Section 6).
- `database/sql.py` referenced in some checklists actually resides at `database/sql/__init__.py`.

---

## 10. Cross-Phase Readiness Matrix

*(Uses ONLY the 7 permitted status labels.)*

| Capability / Area | Status | Primary Evidence |
|---|---|---|
| Phase 1 — MySQL config, connection & exceptions | `IMPLEMENTED — UNIT TESTED ONLY` | `database/config.py`, `connection.py`, `exceptions.py`; mocked unit tests |
| Phase 1 — Connection pool (`DBUtils.PooledDB`) | `PARTIALLY IMPLEMENTED` | `database/pool.py:154-163` `id(raw)`/`close()` recycle semantics defect |
| Phase 1 — Transaction & nested savepoint manager | `IMPLEMENTED — UNIT TESTED ONLY` | `database/transaction.py`; mocked unit tests |
| Phase 1 — Migration registry & runner (`001`–`005`) | `IMPLEMENTED — INTEGRATION PENDING` | `migration_runner plan` PASS (31 tables, 75 FKs, 0 dangling); no live MySQL |
| Phase 1 — Health check module | `PARTIALLY IMPLEMENTED` | `database/health.py` reports stale Phase 1 `"foundation_only"` strings |
| Phase 1 — `BaseRepository` & `SchemaVersionRepository` | `IMPLEMENTED — UNIT TESTED ONLY` | `app/repositories/base_repository.py`, `schema_version_repository.py` |
| Phase 1 — MySQL/SQLite backend isolation in `app/__init__.py` | `PARTIALLY IMPLEMENTED` | `enforce_retention_on_request()` & CLI still run SQLAlchemy unconditionally |
| Phase 2 — `AuthUser` & 10-day retention check | `IMPLEMENTED — UNIT TESTED ONLY` | `app/security/auth_user.py`; no admin exemption, safe unpickle |
| Phase 2 — Login, bootstrap & logout MySQL branches | `PARTIALLY IMPLEMENTED` | `app/routes/auth.py`; working hooks, no audit logging, flag undocumented |
| Phase 2 — Registration, approval, deactivation & password reset services | `IMPLEMENTED — UNIT TESTED ONLY` | `auth_mysql_service.py`, `auth_otp_service.py`; zero Flask routes wired |
| Phase 2 — 6-digit email OTP core & security | `PARTIALLY IMPLEMENTED` | Strong HMAC/lockout/single-use; silent no-op if `_include_auth_extensions=False` + stale `pending_email` on failure |
| Phase 2 — Live Gmail OAuth OTP delivery | `BLOCKED BY ENVIRONMENT` | `UnconfiguredEmailOtpSender` fallback only; no Gmail adapter/creds |
| Phase 2 — `authorization_mysql_service.py` | `IMPLEMENTED — INTEGRATION PENDING` | Complete pure-PyMySQL service; 0 non-test runtime callers |
| Phase 2 — `AuditLogRepository` & MySQL audit writes | `NOT IMPLEMENTED` | Missing from `app/repositories/` |
| Phase 3 — 7 repositories & schema migration `005` | `IMPLEMENTED — UNIT TESTED ONLY` | Clean SQL, 30 mocked repo tests; no live MySQL run |
| Phase 3 — `custom_field_mysql_service.py` & routes | `IMPLEMENTED — INTEGRATION PENDING` | Wired on `/api/custom-fields*`; no live MySQL or audit callback |
| Phase 3 — `asset_mysql_service.py` & `/api/assets*` routes | `IMPLEMENTED — INTEGRATION PENDING` | Wired; minor default-`15` threshold in `update_asset_fields_mysql` L353 |
| Phase 3 — `workbook_mysql_service.py` & export/merge parity | `PARTIALLY IMPLEMENTED` | `status_service` fallback, 4 export mismatches, merge missing `parent_domain_id` & `_compare_val` |
| Phase 3 — `pending_verification_mysql_service.py` | `PARTIALLY IMPLEMENTED` | Unhooked from `/api/pending*`; empty competing list; no `RenewalEvent` creation |
| Phase 3 — Original `.xlsx` workbook round-trip validation | `BLOCKED BY ENVIRONMENT` | Source `.xlsx` file absent from repository; `openpyxl` unavailable |
| Phase 3 — MySQL 10-day retention/purge service | `NOT IMPLEMENTED` | Legacy SQLAlchemy `retention_service.py` still active even in MySQL mode |
| Background workers (`scheduler`, `notification`, `chat`) MySQL support | `NOT IMPLEMENTED` | 0 MySQL references (scheduled for Phase 4+) |
| Live MySQL 8 integration & concurrency tests | `BLOCKED BY ENVIRONMENT` | No `PyMySQL`/`DBUtils`/MySQL 8 server available |
| Non-applicable legacy SQLite Alembic migrations (`migrations/`) | `NOT APPLICABLE` | Retained untouched for active SQLite runtime |

---

## 11. Blockers to Resolve Before Phase 4

1. **Eliminate SQLAlchemy leakage in MySQL mode:** Guard `enforce_retention_on_request()` in `app/__init__.py` and `workbooks.py` (`workbooks_page`, `api_status`, `POST /api/retention/purge`) when `DATABASE_BACKEND=mysql`; move `ADMIN_ROLES`/`VIEW_ROLES` import in `workbooks.py` off `app.models.user`; always pass MySQL-loaded `threshold_days` into `compute_asset_statuses()` in `workbook_mysql_service.py`, `pending_verification_mysql_service.py`, and `asset_mysql_service.update_asset_fields_mysql()`.
2. **Fix `workbook_mysql_service.py` export & merge parity:** Export parent business `asset_id` code (not raw FK), `original_domain_purchase_date` preference, `UPPER_SNAKE_CASE` domain status, and reviewer email; add `parent_domain_id` resolution and `_compare_val()` normalization to `execute_merge_mysql()`.
3. **Fix `auth_otp_service.py` silent no-op & `pending_email` cleanup:** Fail closed (refuse verification/update) if `user_repo._include_auth_extensions` is `False` instead of consuming the OTP and returning `verified=True`; clear `pending_email` when replacement OTP delivery fails; document `MYSQL_AUTH_EXTENSIONS_ENABLED` in `.env.example` and `app/config.py`.
4. **Fix `database/pool.py` recycle logic:** Avoid `id(raw)`-only tracking and ensure aged connections are physically closed (or delegate physical aging to MySQL/DBUtils underlying connection attribute check) rather than merely returning them to `PooledDB`.
5. **Update stale Phase 1 flags/messages:** Update `MYSQL_FOUNDATION_ONLY` / `database/health.py` wording to accurately reflect dual-track status.
6. **Run live MySQL 8 integration verification externally** (in an environment with `requirements.txt` and a disposable MySQL 8.0+ database) covering migrations `001`–`005`, FK cascades, `uq_workbooks_single_active`, `FOR UPDATE` OTP single-use race, `atomic_claim_status` double-approve race, and pool recycle under load.
7. **Complete retention gap & audit foundation (start of Phase 4 or prerequisite):** Implement `AuditLogRepository` and MySQL 10-day retention purge service (including `auth_email_otps`), and patch legacy `retention_service.py` missing-table checks.

---

## 12. Recommended Action Sequence (Wait for User Approval)

No application files were modified during this audit. Upon user approval, recommended order:

1. Apply the targeted fixes in Blockers #1–#5 (small, surgical, zero UI/API breakage) and add unit tests covering each fix.
2. Provision an external Python 3.11+ + MySQL 8.0+ test environment to execute `pip install -r requirements.txt`, `migration_runner upgrade --confirm-backup`, `pytest tests/`, and real concurrency/FK/workbook integration tests (providing the original source `.xlsx` file if 18-column compatibility testing is required).
3. Proceed to **Phase 4** (Audit logging, MySQL retention service, pending/renewal routes, monitoring, and background workers) only after Blockers #1–#6 are green.
