# Phase 6.2 — Production Infrastructure Architecture

## 1. Hosting Requirements

- **Runtime:** Always-on Linux VM/container (e.g., Ubuntu 22.04/24.04 LTS or managed container platform supporting background workers).
- **Python:** **3.11.x** (verified on Python 3.11.2; minimum 3.10+).
- **Not suitable for production:** GitHub Codespaces, local VS Code terminals, or serverless scale-to-zero functions without dedicated worker hosting.
- **Sizing Baseline (small-to-medium deployment, 4–25 users):**
  - App + 4 workers host: 2 vCPU, 2–4 GB RAM, 20 GB SSD (for logs, venv, and bounded `STORAGE_DIR`).
  - Managed MySQL 8.0+ database: 2 vCPU, 2–4 GB RAM, automated daily snapshots + binary-log point-in-time recovery, TLS required, `utf8mb4` default charset.

## 2. Gunicorn Configuration (`deploy/gunicorn.conf.py`)

- Entry point: `gunicorn -c deploy/gunicorn.conf.py run:app`
- Binds internally to `127.0.0.1:5000` behind TLS-terminating reverse proxy.
- `workers = 2` default (bounded `1..4` via `GUNICORN_WORKERS`).
- `preload_app = False` so **every** web worker creates its own isolated PyMySQL/DBUtils pool (never forks live DB sockets).
- `timeout = 60`, `graceful_timeout = 30`, `max_requests = 1000` (+ jitter `100`).
- Logs strictly to stdout/stderr (`accesslog = "-"`, `errorlog = "-"`) for journald/central log shipping.

## 3. MySQL 8 Connection Pool Budget

| Process | Count | Pool Size | Max Overflow | Max Connections |
| :--- | :---: | :---: | :---: | :---: |
| Gunicorn Web Workers | 2 | 5 | 5 | 20 |
| `scheduler_worker.py` (singleton) | 1 | 5 | 5 | 10 |
| `monitoring_worker.py` | 1 | 5 | 5 | 10 |
| `chat_worker.py` | 1 | 5 | 5 | 10 |
| `notification_worker.py` | 1 | 5 | 5 | 10 |
| **Total** | **6 processes** | — | — | **60 max** |

Safely inside MySQL 8's default `max_connections = 151` (leaves 91 connections for admin sessions, backups, and brief restart overlap).

## 4. Five Independently Managed Processes

1. **Web (`renewal-web.service`):** `gunicorn -c deploy/gunicorn.conf.py run:app`
2. **Scheduler (`renewal-scheduler.service`):** `python scheduler_worker.py` *(strictly **1** replica host-wide; guarded by `scheduler_leases`)*
3. **Monitoring (`renewal-monitoring.service`):** `python monitoring_worker.py`
4. **Chat (`renewal-chat.service`):** `python chat_worker.py`
5. **Notification (`renewal-notification.service`):** `python notification_worker.py`

> Complete `systemd` unit templates are documented in `docs/PHASE_5_6_PRODUCTION_DEPLOYMENT.md`.

## 5. HTTPS, Domain, DNS & Reverse Proxy (Manual Operator Steps)

- No DNS records or live deployments were modified by AI Studio.
- Configure DNS `A`/`AAAA` (or `CNAME`) to your HTTPS load balancer or Nginx server.
- Terminate TLS 1.2+ with auto-renewing certificates (e.g., Let's Encrypt / managed ACM).
- Proxy headers: forward `Host`, `X-Real-IP`, `X-Forwarded-For`, and `X-Forwarded-Proto https`.
- Set `client_max_body_size` in Nginx to match `MAX_UPLOAD_MB` (default `10m`).
- Match OAuth redirect URIs and base URLs exactly: `GMAIL_OAUTH_REDIRECT_URI`, `GMAIL_APP_BASE_URL`, `PUSH_APP_BASE_URL`.

## 6. Secrets & Persistent Storage

- Store production env file outside the repo (e.g., `/etc/renewal-agent/prod.env`, owned by root/app user, mode `0600`) or use your cloud secret manager.
- Store `FIREBASE_SERVICE_ACCOUNT_PATH` outside the repo with mode `0600`.
- Persistent `STORAGE_DIR` (subdirs: `active/`, `uploads/`, `backups/`, `attachments/`, `database/`) must reside on durable disk backed up alongside MySQL 8. Keep `chmod 0750` owned by the service account.
- Optional package reminder: install `firebase-admin` only if enabling Firebase Admin/RTDB/FCM.
