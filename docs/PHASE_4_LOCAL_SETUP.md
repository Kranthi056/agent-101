# Phase 4.1–4.3 — Local Setup & Worker Startup Guide

All credentials must be entered manually in your local `.env` (never committed). Missing required MySQL settings fail explicitly with **zero automatic fallback to SQLite**.

> **Continuous Operation Note:** Local development environments and GitHub Codespaces must remain running for the background worker and scheduler processes to operate continuously.

## 1. Install Dependencies

### Windows (PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### Linux / macOS (Bash)
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 2. Configure `.env`

Copy `.env.example` to `.env` and populate MySQL credentials plus Phase 4 tuning variables:

```env
DATABASE_BACKEND=mysql
SQLALCHEMY_DATABASE_URI=
DATABASE_URL=

MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
MYSQL_DATABASE=renewal_agent
MYSQL_USER=renewal_agent_user
MYSQL_PASSWORD=<your-password>

# Phase 4.1-4.3 scheduler, worker & website check defaults
SCHEDULER_ENABLED=true
SCHEDULER_LEASE_SECONDS=120
SCHEDULER_HEARTBEAT_SECONDS=30
SCHEDULER_CATCHUP_ENABLED=true
SCHEDULER_STALE_RUN_SECONDS=900
SCHEDULER_MAX_SLOT_ATTEMPTS=2
DISPLAY_TIMEZONE=Asia/Kolkata
MONITORING_DAILY_TIME_IST=09:00
MONITORING_WORKER_POLL_SECONDS=5
MONITORING_WORKER_LEASE_SECONDS=120
MONITORING_JOB_TIMEOUT_SECONDS=30
MONITORING_JOB_MAX_ATTEMPTS=3
MONITORING_JOB_BACKOFF_BASE_SECONDS=30
MONITORING_JOB_BACKOFF_MAX_SECONDS=1800
WEBSITE_CHECK_TIMEOUT_SECONDS=6
WEBSITE_CHECK_MAX_REDIRECTS=3

# Optional authoritative RDAP domain checks (defaults to disabled/UNAVAILABLE)
DOMAIN_RDAP_ENABLED=false
DOMAIN_VERIFICATION_PROVIDER=
```

## 3. Apply Migrations (Manual, After Backup)

```bash
python -m database.migration_runner plan
python -m database.migration_runner status
python -m database.migration_runner upgrade --confirm-backup
```

This applies migrations `001` through `006` (including `background_jobs` and additive `monitoring_logs` observation columns).

## 4. Exact Commands to Start All 3 Processes

Open three separate terminals with `.venv` activated:

### Terminal 1 — Flask Web Application
```powershell
python run.py
```

### Terminal 2 — Background Monitoring Worker
```powershell
python monitoring_worker.py
```
Diagnostics / single-shot execution:
```powershell
python monitoring_worker.py --status
python monitoring_worker.py --once
```

### Terminal 3 — Daily Scheduler (09:00 Asia/Kolkata)
```powershell
python scheduler_worker.py
```
Diagnostics / single-shot execution:
```powershell
python scheduler_worker.py --status
python scheduler_worker.py --once
```

## 5. Worker Concurrency & Troubleshooting
- **Multiple workers:** Run additional `python monitoring_worker.py` processes against MySQL 8; `SELECT ... FOR UPDATE SKIP LOCKED` prevents duplicate job execution.
- **No active workbook:** `scheduler_worker.py` logs `NO_ACTIVE_WORKBOOK` and defers scheduling safely until a workbook is uploaded and activated.
- **Health check:** `python monitoring_worker.py --status` reports all 5 runtime states (`code_imported`, `config_validated`, `mysql_connected`, `migrations_completed`, `operational`).
- **Retention purge:** Run manually anytime with `flask --app run:app purge-expired` (hard-deletes expired rows across all 32 application tables, exempting only `schema_migrations`).
- **Stuck jobs:** Expired leases are recovered automatically to `RETRY_WAIT` (or `FAILED` once `max_attempts` is exhausted). Admins can inspect, cancel, or requeue via `/api/monitoring/jobs`.
