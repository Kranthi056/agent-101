# Phase 3.1 — Remediation Inventory

Scope: Remediate the five blockers identified in `docs/PHASE_1_TO_3_CROSS_PHASE_AUDIT.md` without redesigning UI, altering SQLite records, modifying existing SQL migration checksums (`001`–`005`), or starting Phase 4.

## Modified & Created Files

### Database & Config
| File | Action | Purpose |
| --- | --- | --- |
| `database/config.py` | Modified | Added `DATABASE_BACKEND` primary + `DB_BACKEND` alias, `REQUIRED_MYSQL_ENV_VARS`, `get_missing_mysql_env_vars()`, explicit rejection of `sqlite:` URLs in MySQL mode, zero auto-fallback, `is_mysql_auth_extensions_enabled()`. |
| `database/health.py` | Modified | Removed stale `foundation_only` / Phase 1 wording; added 5-state runtime reporting (`code_imported`, `config_validated`, `mysql_connected`, `migrations_completed`, `operational`). |
| `database/pool.py` | Modified | Replaced `id(raw)` tracking and `raw.close()` recycling with `WeakKeyDictionary` + physical socket discard, `mark_broken()`, rollback/autocommit discard, `recycled_connections`/`discarded_connections` counters, injectable `clock=`, and `MagicMock`-safe `__dict__` attribute inspection. |
| `app/config.py` | Modified | Added `MYSQL_AUTH_EXTENSIONS_ENABLED`; removed duplicate `VERIFICATION_MAX_ATTEMPTS`. |
| `.env.example` | Modified | Documented `DATABASE_BACKEND`/`DB_BACKEND`, added `MYSQL_AUTH_EXTENSIONS_ENABLED=false`, added empty Firebase placeholders. |

### Security, Repositories & Services
| File | Action | Purpose |
| --- | --- | --- |
| `app/security/auth_user.py` | Modified | Added `VIEW_ROLES` constant so routes do not import role sets from ORM-coupled modules. |
| `app/repositories/user_repository.py` | Modified | Added `find_emails_by_ids()` and `list_users_safe()` (excludes `password_hash`). |
| `app/repositories/audit_log_repository.py` | Created | Parameterized PyMySQL repository for `audit_logs` with secret/OTP redaction and 10-day retention cap. |
| `app/repositories/__init__.py` | Modified | Exported `AuditLogRepository`. |
| `app/services/audit_mysql_service.py` | Created | `record_audit_event_mysql()` and `build_audit_callback()`. |
| `app/services/retention_mysql_service.py` | Created | Option B 10-day retention purge across all 31 application tables (exempts `schema_migrations`). |
| `app/services/retention_service.py` | Modified | Patched legacy `has_any_expired_records()` (+6 models) and `total_db_purged` (+3 counters). |
| `app/services/workbook_mysql_service.py` | Modified | Fixed 4 Excel export mismatches, `Decimal`/`bool`/`datetime` normalization in `_compare_val()`, explicit `threshold_days`, post-upsert `parent_domain_id` linking on merge. |
| `app/services/asset_mysql_service.py` | Modified | Passed explicit `threshold_days=_get_threshold_days(pool)` to `serialize_asset_row_mysql()`. |
| `app/services/pending_verification_mysql_service.py` | Modified | Loaded real `open_siblings`, passed explicit `threshold_days`, guarded `*_renewal_in_progress` clear, created `RenewalEvent` on approved expiry renewals, replaced missing `to_ist_date` import with `IST`. |
| `app/services/auth_otp_service.py` | Modified | Fail-closed `FEATURE_DISABLED` before consuming OTP, atomic user updates with rollback on 0 rows/error, cleared `pending_email` when replacement delivery fails. |

### App Factory & Routes
| File | Action | Purpose |
| --- | --- | --- |
| `app/__init__.py` | Modified | Guarded SQLAlchemy, Flask-Migrate, SQLite FK listener, and `app.models` strictly to SQLite mode; wired MySQL retention hook & CLI (`init-db`, `purge-expired`, `create-admin`). |
| `app/routes/auth.py` | Modified | Removed top-level SQLAlchemy imports; added MySQL audit logging and 8 Phase 3.1 auth/OTP/admin API endpoints. |
| `app/routes/workbooks.py` | Modified | Imported `ADMIN_ROLES`/`VIEW_ROLES` from `app.security.auth_user`; wired `retention_mysql_service` and `audit_mysql_service`. |
| `app/routes/dashboard.py` | Modified | Added MySQL branches for `GET /api/pending`, `GET /api/pending/<id>`, and `POST /api/pending/<id>/action` (legacy SQLite imports remain for Phase 4 routes). |

### Tests
| File | Action | Purpose |
| --- | --- | --- |
| `tests/database/test_pool_recycling_phase31.py` | Created | Aged/broken/rollback-failure physical discard, exhaustion timeout, closed pool rejection. |
| `tests/repositories/test_audit_log_repository.py` | Created | Secret/OTP redaction, 10-day retention cap, batched delete limit. |
| `tests/services/test_retention_mysql_service.py` | Created | All 31 tables + `schema_migrations` exemption, auth extension flag, lease & system setting guards. |
| `tests/services/test_phase31_remediation.py` | Created | Config alias/missing vars, 5-state health, export parity, `_compare_val`, OTP fail-closed/rollback/pending_email cleanup. |

## Explicitly Deferred to Phase 4 (Not Modified)
- Background workers (monitoring, SSL checks, domain RDAP verification, scheduler).
- Chat job processing, Gemini chat service, incoming Gmail polling, outbound email delivery worker.
- Web Push delivery worker and push subscription routes.
- Full removal of legacy SQLAlchemy imports from `app/routes/dashboard.py` (non-pending routes) and other Phase 4 routes.
