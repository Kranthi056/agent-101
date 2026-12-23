# Phase 4.1–4.3 — Verification & Test Report

Results are strictly separated into the six required categories and never combined into a single misleading total.

## 1. Static Checks (PASS)
| Check | Command | Result |
| --- | --- | --- |
| Bytecode compilation | `python3 -m py_compile` across all 19 new/modified Phase 4.1–4.3 files | **EXIT 0 (`PY_COMPILE_OK`)** |
| Offline migration plan | `python3 -m database.migration_runner plan` | **EXIT 0** — `total_files: 6` (`001`–`005` checksums unchanged, `006_monitoring_jobs_schema.sql` checksum `97c5d699be98935e073482f28beed227a004834d53e5f5187ff89333f89c09c9`), `has_destructive: false` |
| ORM leakage AST scan | AST scan over 10 Phase 4 worker/repo/service modules + top-level `monitoring.py` & `ssl_monitoring.py` | **EXIT 0** — `sa_imports=0`, `app_models=0`, `app_ext=0`, `db_session=0` |
| Route registration scan | Regex scan on `app/routes/monitoring.py` & `app/routes/ssl_monitoring.py` | **11 routes verified** (9 in `monitoring.py`, 2 in `ssl_monitoring.py`) |
| Retention inventory | Verified `RETENTION_TABLE_ORDER` in `retention_mysql_service.py` | **32 application tables + 1 exempt (`schema_migrations`) = 33 total**, FK-safe child-before-parent order |

## 2. Unit & 3. Mocked Tests (Isolated Namespace-Stub Runner — PASS)
Because `requirements.txt` packages (`python-dotenv`, `PyMySQL`, `DBUtils`, `Flask`, `Flask-Login`, `werkzeug`) are not installed in this container, tests ran with stdlib stubs injected into `sys.modules`:

- **Total run:** `Ran 138 tests in 3.685s — OK` (`failures=0, errors=0, skipped=0`).
- **Breakdown by suite:**
  - `tests/services/test_phase4_1_background_jobs.py` (**10 tests**): statuses, retry classification, exponential backoff + jitter, payload/error secret scrubbing, `FOR UPDATE SKIP LOCKED` SQL, expired-lease recovery, Asia/Kolkata `09:00` slot math, `NO_ACTIVE_WORKBOOK` HTTP 423 guard, worker timeout -> `RETRY_WAIT` (mocked repo), admin requeue RBAC.
  - `tests/services/test_phase4_2_domain_ssl_monitoring.py` (**7 tests**): 15-day IST boundary, subdomain skip, exact-hostname & private-IP blocking, mocked RDAP observation -> `PENDING` update without overwriting `domain_expiry_date`, unconfigured adapter `UNAVAILABLE`, mocked SSL check leaving domain fields untouched, `HOSTNAME_MISMATCH` distinct from `EXPIRED`.
  - `tests/services/test_phase4_3_website_monitoring.py` (**4 tests**): SSRF URL rejection (schemes, credentials, localhost, loopback, private IPv4/IPv6, metadata IPs, non-standard ports), private DNS + simulated DNS-rebinding peer block, redirect-to-metadata / loop / max-redirects blocks, mocked classification of `AVAILABLE`/`HTTP_ERROR`/`DNS_FAILURE`/`TIMEOUT`/`TLS_FAILURE`/`CONNECTION_REFUSED`.
  - `tests/services/test_retention_mysql_service.py` (**3 tests**): 32-table coverage + `schema_migrations` exemption + `background_jobs` child-before-parent order + lease/settings guards.
  - `tests/database/test_migration_runner.py`: updated offline discovery assertion to `6` files / `32` `CREATE TABLE IF NOT EXISTS` statements.
  - All prior Phase 1–3.1 database, repository, and service tests passed with zero regressions.

## 4. MySQL Integration Tests
**`BLOCKED — LIVE MYSQL 8 SERVICE UNAVAILABLE`**
- No live MySQL 8 server, `PyMySQL`, or `DBUtils` runtime packages are available in this environment.
- Pending live verification against disposable `renewal_agent_test`: atomic `FOR UPDATE SKIP LOCKED` contention with concurrent workers, transaction rollback, lease recovery after SIGKILL, migration `006` DDL execution, observation idempotency constraints, 10-day purge execution, and FK cascade deletes.

## 5. Live Network Tests
**`BLOCKED — LIVE NETWORK ACCESS UNAVAILABLE`**
- No outbound live TLS/RDAP/HTTP checks against external hosts were executed in this container.

## 6. Full Application Runtime Tests
**`BLOCKED — REQUIRED EXTERNAL CONFIGURATION OR SERVICE UNAVAILABLE`**
- `Flask`, `Flask-Login`, `python-dotenv`, `PyMySQL`, `DBUtils`, and `APScheduler` are not installed in this container; direct `unittest` runs importing `app/__init__.py` fail with `ModuleNotFoundError: No module named 'dotenv'`.
