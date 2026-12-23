# Phase 3 — Remaining SQLAlchemy ORM Inventory

## 1. Summary

Because Phase 3 is an **additive dual-track migration** that keeps the active SQLite + SQLAlchemy backend completely intact, the legacy runtime SQLAlchemy footprint remains in place while all new Phase 1–3 MySQL modules have **0 ORM imports** (`ZERO_ORM_VIOLATIONS: 0`).

## 2. Scan Results (Runtime `app/`, excluding `app/models/`, `app/repositories/`, `app/security/`, `*_mysql_service.py`, `auth_otp_service.py`)

| Scan Mode | Files | ORM Imports | `db.session` | Query Matches | Total |
| --- | ---: | ---: | ---: | ---: | ---: |
| Broad regex (incl. `.query`, `db.select`, `sa.select`, `select(`, `update(`, `delete(`, `func.*(`) | 23 | 25 | 336 | 402 | **763** |
| Narrow regex (`.query`, `db.select`, `sa.select` only) | 22 | 25 | 336 | 316 | **677** |

## 3. Per-File Remaining Narrow-Scan Footprint (22 Files)

| File | Imports | `db.session` | Query Matches | Total | Phase Status |
| --- | ---: | ---: | ---: | ---: | --- |
| `app/__init__.py` | 2 | 2 | 0 | 4 | Dual-track hook added (Phase 2) |
| `app/extensions.py` | 1 | 0 | 0 | 1 | Legacy SQLite kept |
| `app/routes/auth.py` | 0 | 3 | 0 | 3 | Dual-track hook added (Phase 2) |
| `app/routes/dashboard.py` | 2 | 34 | 48 | 84 | Dual-track hooks added for `/api/assets` & `/api/assets/<asset_code>` (Phase 3) |
| `app/routes/renewal_agent.py` | 0 | 0 | 1 | 1 | Phase 4+ |
| `app/services/auth_service.py` | 0 | 5 | 5 | 10 | MySQL mirror added (Phase 2) |
| `app/services/authorization_service.py` | 1 | 0 | 4 | 5 | MySQL mirror added (Phase 2) |
| `app/services/chat_job_service.py` | 2 | 27 | 17 | 46 | Phase 4+ |
| `app/services/custom_field_service.py` | 0 | 6 | 8 | 14 | MySQL mirror added (Phase 3) |
| `app/services/domain_renewal_service.py` | 2 | 27 | 18 | 47 | Phase 4+ |
| `app/services/email_delivery_service.py` | 2 | 17 | 13 | 32 | Phase 4+ |
| `app/services/gmail_oauth_service.py` | 0 | 17 | 4 | 21 | Phase 4+ |
| `app/services/incoming_gmail_service.py` | 1 | 13 | 8 | 22 | Phase 4+ |
| `app/services/message_service.py` | 1 | 19 | 14 | 34 | Phase 4+ |
| `app/services/monitoring_service.py` | 2 | 32 | 21 | 55 | Phase 4+ |
| `app/services/push_delivery_service.py` | 2 | 30 | 19 | 51 | Phase 4+ |
| `app/services/push_notification_core.py` | 0 | 0 | 3 | 3 | Phase 4+ |
| `app/services/renewal_agent_service.py` | 2 | 17 | 21 | 40 | Phase 4+ |
| `app/services/retention_service.py` | 2 | 16 | 76 | 94 | Phase 4+ |
| `app/services/ssl_reader_service.py` | 1 | 6 | 9 | 16 | Phase 4+ |
| `app/services/verification_service.py` | 2 | 40 | 12 | 54 | Phase 4+ |
| `app/services/workbook_service.py` | 0 | 25 | 15 | 40 | MySQL mirror added (Phase 3) |

*Note:* Minor 1-hit variance vs Phase 2's reported 762 (`25` vs `26` imports, `402` vs `400` broad query matches) is due to regex refinement excluding `app.extensions` from ORM-only import counts and matching `\bupdate\s*\(` / `\bdelete\s*\(`. No new SQLAlchemy imports or calls were introduced.
