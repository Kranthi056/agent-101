# Phase 5 — Master Plan: Local Validation, Live Integration Testing & Production Deployment Preparation

## 1. Objective & Scope

Phase 5 prepares the **Website, SSL & Domain Renewal Intelligence Agent** (completed through Phase 4.8.2) for:

1. Reproducible local setup and MySQL 8 validation (Windows PowerShell & GitHub Codespaces).
2. Complete 20-journey functional workflow validation preserving workbook contracts and cross-user isolation.
3. Honest external integration readiness and live verification procedures (Gemini, Gmail OAuth 2.0, Firebase Admin/RTDB, FCM, Web Push VAPID).
4. Multi-user (4+ concurrent users) and 5-process worker validation (`run.py`, `scheduler_worker.py`, `monitoring_worker.py`, `chat_worker.py`, `notification_worker.py`).
5. 10-day retention verification across all 34 operational tables (plus exempt `schema_migrations`), security test verification, and backup/restore runbooks.
6. Production deployment architecture, process supervision, HTTPS/cookie hardening, deployment, and rollback procedures.

## 2. Sequential Execution Stages

| Stage | Name | Primary Scripts / Artifacts | Deliverable Document |
| :--- | :--- | :--- | :--- |
| **5.1** | Local Environment & MySQL Validation | `scripts/diagnose_env.py`, `scripts/validate_mysql.py`, `.env.example`, `app/__init__.py` CLI flag fix | `docs/PHASE_5_1_LOCAL_SETUP.md` |
| **5.2** | Complete 20-Item Workflow Validation | `scripts/validate_workflows_live.py` | `docs/PHASE_5_2_WORKFLOW_VALIDATION.md` |
| **5.3** | External Integration Validation | `scripts/validate_integrations.py` | `docs/PHASE_5_3_EXTERNAL_INTEGRATIONS.md` |
| **5.4** | Multi-User & 5-Process Worker Validation | `scripts/validate_multiprocess.py` | `docs/PHASE_5_4_MULTIUSER_WORKER_TESTING.md` |
| **5.5** | Retention (34 Tables), Security & Recovery | `tests/services/test_phase5_validation.py` | `docs/PHASE_5_5_SECURITY_RETENTION_RECOVERY.md` |
| **5.6** | Production Deployment Architecture | Supervision templates & runbook | `docs/PHASE_5_6_PRODUCTION_DEPLOYMENT.md` |
| **Final** | Consolidated Readiness Report | 7-category structured test matrix | `docs/PHASE_5_FINAL_READINESS_REPORT.md` |

## 3. Non-Negotiable Safety & Preservation Constraints

- **Preserve working functionality:** UI, templates, static assets, all 12 HTML routes, all dashboard API endpoints, legacy SQLite backend, and MySQL 8 backend remain intact.
- **No ORM in MySQL paths:** Zero SQLAlchemy, Flask-SQLAlchemy, Flask-Migrate, or Alembic in MySQL routes, services, repositories, or workers.
- **Zero SQLite fallback:** When `DATABASE_BACKEND=mysql`, missing config/pool/schema must fail closed.
- **Schema immutability:** Migrations `001`–`007` and their SHA-256 checksums are untouched.
- **10-day retention preserved:** All 34 operational tables remain bounded by the 10-day retention policy; only `schema_migrations` is exempt.
- **Zero secret leaks:** Diagnostic and validation scripts redact all secret values; no credentials are committed.
- **Honest reporting:** Every check requiring live MySQL 8, installed `requirements.txt` packages, or external provider credentials is marked `BLOCKED` inside the AI Studio sandbox — never simulated as `PASS`.
- **Stop condition:** Halt after Phase 5.6 and do **not** begin Phase 6 or perform production deployments.

## 4. Architecture Under Validation (5 Independent Processes)

1. `run.py` — Flask web application (`gunicorn -w 2 -b 0.0.0.0:5000 run:app` in production).
2. `scheduler_worker.py` — Singleton daily scheduler with lease protection (`--once`, `--status`).
3. `monitoring_worker.py` — Background domain calculation, SSL inspection & website availability worker (`--once`, `--status`).
4. `chat_worker.py` — Background AI chat processing worker calling Gemini Interactions API (`--once`, `--status`).
5. `notification_worker.py` — Background Gmail email delivery, incoming Gmail poll, FCM & Web Push worker (`--once`, `--status`).
