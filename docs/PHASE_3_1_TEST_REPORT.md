# Phase 3.1 — Verification & Test Report

Results are strictly separated by verification category. Static checks, isolated mocked unit tests, direct-run failures, and blocked live tests are never combined into one total.

## 1. Static Checks (PASS)
| Check | Command | Result |
| --- | --- | --- |
| Bytecode compilation | `python3 -m py_compile database/pool.py app/services/pending_verification_mysql_service.py tests/services/test_phase31_remediation.py` | **EXIT 0 (`PY_COMPILE_OK`)** (plus all 23 modified/created files compiled cleanly in prior step) |
| Offline migration plan | `python3 -m database.migration_runner plan` | **EXIT 0** — `total_files: 5` (`001`–`005`), `has_destructive: false`, checksums unchanged |
| ORM leakage AST scan | Python AST scan across `database/`, `app/repositories/`, `app/security/`, 9 MySQL services, and top-level `app/__init__.py`, `auth.py`, `workbooks.py` | **EXIT 0** — 0 SQLAlchemy/`app.models`/`db.session` references in all MySQL foundation/repo/security/service modules and top-level `app/__init__.py`, `auth.py`, `workbooks.py` (legacy `app/routes/dashboard.py` retains 2 SQLAlchemy, 12 `app.models`, 1 `app.extensions` top-level imports for Phase 4 routes) |
| Stale `foundation_only` scan | String scan in `database/health.py` and `app/__init__.py` | **0 matches** |
| Physical spreadsheet scan | Recursive scan for `.xlsx`, `.xls`, `.csv` | **0 files found** |

## 2. Isolated Mocked Unit Tests (PASS)
Executed with third-party stubs (`dotenv`, `pymysql`, `dbutils`, `flask_login`, `werkzeug`) injected into `sys.modules` because Python packages from `requirements.txt` are not installed in this container:

- **Directories:** `tests/database`, `tests/repositories`, `tests/services`
- **Result:** `Ran 117 tests in 2.171s — OK`
- **Breakdown:** `total=117, failures=0, errors=0, skipped=0`
- Includes:
  - `tests/database/test_pool.py` & `test_pool_recycling_phase31.py`
  - `tests/database/test_auth_otp_service.py`, `test_auth_mysql_service.py`, `test_authorization_mysql_service.py`, `test_auth_user.py`, `test_database_health.py`, `test_mysql_config.py`, `test_migration_runner.py`, `test_transaction.py`, `test_base_repository.py`, `test_user_repository.py`
  - `tests/repositories/test_audit_log_repository.py` + all Phase 3 repository tests
  - `tests/services/test_retention_mysql_service.py`, `test_phase31_remediation.py`, `test_workbook_mysql_service.py`, `test_asset_mysql_service.py`, `test_custom_field_mysql_service.py`

## 3. Direct Test Runner Without Stubs (FAILED — Container Dependency Gap)
- **Command:** `python3 -m unittest discover -s tests/database -v`
- **Exit code:** `DIRECT_EXIT=1`
- **Result:** `Ran 33 tests in 2.034s — FAILED (errors=7)`
- **Exact root cause:** `ModuleNotFoundError: No module named 'dotenv'` imported via `app/__init__.py:7` when loading `test_auth_mysql_service`, `test_auth_otp_service`, `test_auth_user`, `test_authorization_mysql_service`, `test_base_repository`, `test_migration_runner`, and `test_user_repository`.
- **Action for local environment:** Install `pip install -r requirements.txt` inside `.venv` before running direct `unittest` suites.

## 4. Blocked Live / External Tests
All live integration checks below are **`BLOCKED — REQUIRED EXTERNAL CONFIGURATION OR SERVICE UNAVAILABLE`**:
| Test | Blocker |
| --- | --- |
| Live MySQL 8 connection, migrations `001`–`005`, pool socket recycling | No live MySQL 8 server or `PyMySQL`/`DBUtils` packages installed |
| Live MySQL 10-day retention purge & FK cascade verification | No live MySQL 8 server |
| Exact 18-column Excel workbook import/export diff against original file | Original physical `.xlsx` file missing from repository (`0` spreadsheet files) |
| Live Gmail OAuth 2.0 OTP & replacement email delivery | No Google Cloud OAuth credentials |
| Live Firebase Admin SDK / RTDB notification integration | No Firebase service account credentials |
| Live `flask` CLI / HTTP route smoke test against MySQL mode | `Flask`, `Flask-Login`, `python-dotenv`, `PyMySQL`, `DBUtils` not installed in container |
