# Phase 5.4 — Multi-User & 5-Process Worker Validation

## 1. Five Independent Processes

| # | Process | Local Start Command | One-Shot / Health Flag | Role |
| :--- | :--- | :--- | :--- | :--- |
| 1 | Flask Web App | `python run.py` | `GET /health` | Serves HTML UI + REST APIs (Gunicorn in prod) |
| 2 | Scheduler Worker | `python scheduler_worker.py` | `--once`, `--status` | **Singleton** daily scheduler with MySQL lease protection (`scheduler_leases`) |
| 3 | Monitoring Worker | `python monitoring_worker.py` | `--once`, `--status` | Claims `background_jobs`; runs domain calc, SSL inspection & website checks |
| 4 | Chat Worker | `python chat_worker.py` | `--once`, `--status` | Claims `message_processing_jobs`; calls Gemini API statelessly |
| 5 | Notification Worker | `python notification_worker.py` | `--once`, `--status` | Delivers Gmail emails, polls incoming Gmail, dispatches FCM & Web Push |

## 2. Launching All 5 Processes Locally (Windows PowerShell — 5 Terminals)

```powershell
# Terminal 1: Web app
.\.venv\Scripts\Activate.ps1; python run.py

# Terminal 2: Scheduler (singleton)
.\.venv\Scripts\Activate.ps1; python scheduler_worker.py

# Terminal 3: Monitoring worker
.\.venv\Scripts\Activate.ps1; python monitoring_worker.py

# Terminal 4: Chat worker
.\.venv\Scripts\Activate.ps1; python chat_worker.py

# Terminal 5: Notification worker
.\.venv\Scripts\Activate.ps1; python notification_worker.py
```

## 3. Launching All 5 Processes Locally (Codespaces / Linux Bash)

```bash
# Terminal 1..5 (activate .venv in each):
python run.py
python scheduler_worker.py
python monitoring_worker.py
python chat_worker.py
python notification_worker.py

# Verify all 4 worker status snapshots against live MySQL 8:
python scripts/validate_multiprocess.py --live-status
```

> **Important:** GitHub Codespaces and VS Code terminals stop when idle or disconnected. They are suitable for **local validation only**, never permanent 24/7 worker hosting.

## 4. Connection Pool Budget (MySQL 8 Default `max_connections = 151`)

With default `MYSQL_POOL_SIZE=5`, `MYSQL_POOL_MAX_OVERFLOW=5` (`10` max connections per process):
- Production baseline (`2` Gunicorn workers + `4` background workers = `6` processes): max **`60` connections** — comfortably below MySQL's `151` limit (`<= 140` safety threshold).
- If scaling Gunicorn or monitoring workers upward, cap total `(web_workers + bg_workers) * (POOL_SIZE + POOL_MAX_OVERFLOW) <= 140` or raise MySQL `max_connections`.

## 5. Multi-User Concurrent Test Plan (4+ Simultaneous Users — Run on Live MySQL 8)

Create 4 active accounts: **Admin 1**, **User A** (Asset Group 1), **User B** (Asset Group 2), **User C** (read-only / limited scope).

| Test ID | Scenario | Expected Result | Sandbox Status |
| :--- | :--- | :--- | :--- |
| **MP-01** | All 4 users log in concurrently and query `/api/dashboard/overview` | Independent sessions; zero cross-user data bleed | `BLOCKED` (needs live MySQL 8) |
| **MP-02** | User A & User B submit AI chat messages simultaneously while `chat_worker.py` runs | Jobs claimed cleanly with unique leases; replies land strictly in each user's conversation | `BLOCKED` |
| **MP-03** | Start **two** instances of `scheduler_worker.py` simultaneously | Only one acquires `scheduler_leases` row; duplicate daily run is prevented | `BLOCKED` |
| **MP-04** | Kill (`SIGKILL` / `Ctrl+C`) `monitoring_worker.py` mid-job, wait > `MONITORING_WORKER_LEASE_SECONDS`, restart worker | Stale lease expires and job is reclaimed and completed without duplicate asset corruption | `BLOCKED` |
| **MP-05** | Stop `notification_worker.py`, trigger renewal notifications, then restart worker | Queued `email_delivery_records` / `push_delivery_records` drain cleanly on restart | `BLOCKED` |
| **MP-06** | Verify `GET /api/admin/health` while all 5 processes run | Reports healthy DB pool, scheduler lease, and queue metrics without exposing secrets | `BLOCKED` |
| **MP-07** | Admin deactivates User C while User C actively polls `/api/assets` | User C's next request is immediately rejected (session version invalidated) | `BLOCKED` |

## 6. Offline Static Readiness Result

`scripts/validate_multiprocess.py` validates:
- All 5 process entry points exist and pass `py_compile`.
- All 4 worker scripts implement `--once` and `--status`.
- Default pool sizing yields max `60` connections (`<= 140` safe ceiling).
- Live `--live-status` execution remains `BLOCKED` inside AI Studio sandbox until connected to live MySQL 8.
