# Phase 6.1 — Live Validation Evidence Review

## 1. Evidence Summary

No live MySQL 8 test logs, staging outputs, external API test results, multi-process worker logs, or backup/restore drill transcripts were supplied by the user prior to Phase 6. Per Phase 6 rules, every unexecuted live check is classified strictly as **`BLOCKED`** or **`NOT TESTED`** — never `PASS`.

## 2. 15-Item Live Validation Evidence Matrix

| # | Validation Item | Required Live Evidence | Actual Evidence Available | Classification | Exact Action Required Locally |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | MySQL 8 connection & schema validation | `python scripts/validate_mysql.py` exit `0` | Exit `2` (`DATABASE_BACKEND` unset; no live MySQL 8 in sandbox) | **`BLOCKED`** | Configure MySQL 8 & `.env`, install `requirements.txt`, run `validate_mysql.py` |
| 2 | Migrations `001`–`007` | `python -m database.migration_runner upgrade --confirm-backup` + `status` | Offline `plan` passes (7/7 files, exact SHA-256, `has_destructive: false`); live DB apply not executed | **`BLOCKED`** | Run `plan`, take initial backup, run `upgrade --confirm-backup`, verify `status` |
| 3 | Administrator setup & authentication | `flask --app run.py create-admin` + `POST /login` + session cookie check | Offline auth/OTP unit checks pass; live MySQL login not run | **`BLOCKED`** | Bootstrap first admin on local MySQL 8 and verify login/logout/revocation |
| 4 | Complete dashboard workflow | All 12 HTML routes + dashboard API endpoints live check | Offline checks pass; live Flask + MySQL 8 not run | **`BLOCKED`** | Run `validate_workflows_live.py --confirm-test-db` and manual 20-item checklist |
| 5 | Workbook import & export | Round-trip `.xlsx` preserving sheet name, columns, order & data | Offline workbook tests pass; live DB round-trip not run | **`BLOCKED`** | Import a test workbook, verify columns/rows, export and diff against original |
| 6 | Domain, SSL & website monitoring | `monitoring_worker.py --once` updating domain/SSL/HTTP rows | Offline SSRF/URL tests pass; live outbound check not run | **`BLOCKED`** | Execute `monitoring_worker.py --once` against safe test domains on local MySQL |
| 7 | Gemini API | `python scripts/validate_integrations.py --live-gemini` exit `0` | `NOT_CONFIGURED` (`GEMINI_API_KEY` absent) | **`NOT TESTED`** | Add key to local `.env` and run `--live-gemini` |
| 8 | Gmail OAuth & email delivery | Interactive OAuth consent + test send via `notification_worker.py --once` | `NOT_CONFIGURED` (env keys & packages absent) | **`NOT TESTED`** | Configure OAuth credentials, install deps, complete consent & test send |
| 9 | Firebase Authentication & RTDB | `pip install firebase-admin` + `--live-firebase` exit `0` | `NOT_CONFIGURED` (credentials & optional SDK absent) | **`NOT TESTED`** | Install `firebase-admin`, add service account outside repo, run `--live-firebase` |
| 10 | FCM & Web Push (VAPID) | Live push subscription & delivery via `notification_worker.py --once` | `NOT_CONFIGURED` (`FCM_ENABLED=false`, VAPID keys & `pywebpush` absent) | **`NOT TESTED`** | Generate VAPID keys, enable FCM if desired, test delivery on localhost/HTTPS |
| 11 | Four or more concurrent users | 4 active accounts verifying independent sessions & isolation (`MP-01`–`MP-07`) | Not executed live | **`BLOCKED`** | Run 4-user concurrency test on local MySQL 8 per `PHASE_5_4_MULTIUSER_WORKER_TESTING.md` |
| 12 | All 5 worker processes simultaneously | `run.py` + 4 workers running together; `--live-status` exit `0` | Static `py_compile` & pool sizing pass (max 60 conns); live run absent | **`BLOCKED`** | Start all 5 processes locally and run `validate_multiprocess.py --live-status` |
| 13 | Job recovery & duplicate prevention | Two schedulers started (only 1 acquires lease); killed worker job reclaimed | Not executed live | **`BLOCKED`** | Execute duplicate-scheduler and mid-job kill/restart drill on local MySQL 8 |
| 14 | 10-day retention verification | Live purge check against aged test rows across 34 tables + exempt `schema_migrations` | Offline DDL-to-`RETENTION_TABLE_ORDER` test passes (34/34 exact match) | **`BLOCKED`** | Run retention purge verification against non-production MySQL test DB |
| 15 | Backup & restore | `mysqldump`, SHA-256 verify, restore into scratch DB, `validate_mysql.py` exit `0` | Not executed live | **`BLOCKED`** | Execute runbook in `PHASE_5_5_SECURITY_RETENTION_RECOVERY.md` |

## 3. Defects Identified & Fixed During Phase 6.1 Review

1. **Missing public `/health` endpoint:** Phase 5 docs referenced `GET /health`, but only authenticated `GET /api/admin/health` existed. Added non-sensitive `GET /health` (`{"status": "ok"}`, `Cache-Control: no-store`) in `app/__init__.py`.
2. **CLI command typos in Phase 5 docs:** Corrected `bootstrap-admin` → `create-admin` and `migration_runner up` → `migration_runner upgrade --confirm-backup` in `docs/PHASE_5_1_LOCAL_SETUP.md` and `docs/PHASE_5_2_WORKFLOW_VALIDATION.md`.

## 4. Gate Decision

Essential live validation items **1–6 and 11–15** remain **`BLOCKED`**, and external provider checks **7–10** remain **`NOT TESTED`**. Production approval is therefore **STOPPED** at **`2. READY FOR LOCAL VALIDATION`**.
