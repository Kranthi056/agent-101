# Phase 2 — Remaining SQLAlchemy ORM Inventory

## Summary

Phase 2 is an **additive dual-track migration** that preserves the active SQLite + SQLAlchemy application unchanged. Therefore, the broad scan of legacy runtime files under `app/` (excluding `app/models/`) still reports the exact same baseline SQLAlchemy footprint, while the new MySQL authentication/OTP/authorization track has **0 ORM imports**.

## Comparison Against Pre-Phase-2 Baseline

| Scan Metric (Runtime `app/`, excl. `app/models/`) | Pre-Phase-2 Baseline | Post-Phase-2 | Notes |
| --- | ---: | ---: | --- |
| Files with SQLAlchemy/ORM hits | 23 | 23 | Legacy SQLite modules retained intact for dual-track compatibility |
| ORM imports | 26 | 26 | None added; 0 in new Phase 1 & 2 MySQL modules |
| `db.session` calls | 336 | 336 | Unchanged in SQLite branch; MySQL auth uses `UserRepository` / `AuthOtpRepository` / `AuthorizationRepository` |
| Query/statement matches | 400 | 400 | Broad regex incl. `.query`, `db.select`, `sa.select`, `select(`, `update(`, `delete(`, `func.*(` |
| **Grand Total** | **762** | **762** | Narrower scan (excl. generic `select/update/delete/func`) = 680 across 22 files |

## New Phase 1 & Phase 2 PyMySQL Modules (0 ORM Imports)
- `database/*` (only string literal `"active_legacy_sqlalchemy"` in `database/health.py:37`)
- `app/repositories/__init__.py`, `base_repository.py`, `schema_version_repository.py`, `user_repository.py`, `auth_otp_repository.py`, `authorization_repository.py`
- `app/security/__init__.py`, `auth_user.py`
- `app/services/auth_mysql_service.py`
- `app/services/auth_otp_service.py`
- `app/services/authorization_mysql_service.py`

## Per-File Remaining SQLAlchemy Runtime Hits (Narrow Scan: 22 Files, 680 Hits)

| File | Imports | `db.session` | Query Stmts | Total |
| --- | ---: | ---: | ---: | ---: |
| `app/__init__.py` | 2 | 2 | 0 | 4 |
| `app/extensions.py` | 2 | 0 | 0 | 2 |
| `app/routes/auth.py` | 0 | 3 | 0 | 3 |
| `app/routes/dashboard.py` | 2 | 34 | 48 | 84 |
| `app/routes/renewal_agent.py` | 0 | 0 | 1 | 1 |
| `app/services/auth_service.py` | 0 | 5 | 5 | 10 |
| `app/services/authorization_service.py` | 1 | 0 | 4 | 5 |
| `app/services/chat_job_service.py` | 2 | 27 | 18 | 47 |
| `app/services/custom_field_service.py` | 0 | 6 | 8 | 14 |
| `app/services/domain_renewal_service.py` | 2 | 27 | 18 | 47 |
| `app/services/email_delivery_service.py` | 2 | 17 | 13 | 32 |
| `app/services/gmail_oauth_service.py` | 0 | 17 | 4 | 21 |
| `app/services/incoming_gmail_service.py` | 1 | 13 | 9 | 23 |
| `app/services/message_service.py` | 1 | 19 | 14 | 34 |
| `app/services/monitoring_service.py` | 2 | 32 | 21 | 55 |
| `app/services/push_delivery_service.py` | 2 | 30 | 19 | 51 |
| `app/services/push_notification_core.py` | 0 | 0 | 3 | 3 |
| `app/services/renewal_agent_service.py` | 2 | 17 | 21 | 40 |
| `app/services/retention_service.py` | 2 | 16 | 76 | 94 |
| `app/services/ssl_reader_service.py` | 1 | 6 | 9 | 16 |
| `app/services/verification_service.py` | 2 | 40 | 12 | 54 |
| `app/services/workbook_service.py` | 0 | 25 | 15 | 40 |

*Note:* The 23rd file in the broad scan matches a generic `select(`/ `update(`/ `delete(`/ `func.` token without `.query` or `db.session`. All legacy SQLAlchemy code remains active until later phases migrate audit logs, contacts/verification, assets/workbooks, monitoring, renewals, chat jobs, and notifications, followed by final cutover.
