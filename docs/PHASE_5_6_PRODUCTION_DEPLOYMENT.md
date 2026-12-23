# Phase 5.6 — Production Deployment Architecture & Runbook

## 1. Environment Separation (Local vs Staging vs Production)

| Concern | Local (PowerShell / Codespaces) | Staging | Production |
| :--- | :--- | :--- | :--- |
| **Web Server** | `python run.py` | `gunicorn -w 2 -b 127.0.0.1:5000 run:app` behind HTTPS proxy | `gunicorn -w 2 -b 127.0.0.1:5000 run:app` behind TLS-terminating Nginx/LB |
| **Database** | Local MySQL 8 (`renewal_agent_local`) | Isolated managed MySQL 8 (`renewal_agent_staging`) | Managed MySQL 8 with automated backups & TLS |
| **Cookies / HTTPS** | `SESSION_COOKIE_SECURE=false` (`http://127.0.0.1`) | `SESSION_COOKIE_SECURE=true`, `PUSH_REQUIRE_HTTPS=true` | `SESSION_COOKIE_SECURE=true`, `PUSH_REQUIRE_HTTPS=true`, HSTS |
| **Secrets** | `.env` (gitignored, never committed) | Platform secret manager / restricted env file (`chmod 600`) | Dedicated secret manager (rotated independently from staging) |
| **Worker Hosting** | 5 local terminals (validation only — **NOT** 24/7!) | Always-on supervised VM/container (`systemd` / `supervisord`) | Always-on supervised VM/container (`systemd` / `supervisord`) |
| **Scheduler Count** | `1` instance | Strictly **`1`** singleton instance | Strictly **`1`** singleton instance (`scheduler_leases` enforced) |

> **Hosting notice:** GitHub Codespaces and VS Code terminals automatically suspend and are **never** suitable for permanent worker or scheduler hosting.

## 2. Target Production Topology

```
HTTPS Clients (Browser / Push)
        │
        ▼
  Nginx / Reverse Proxy (TLS 1.2+, HSTS, X-Forwarded-Proto, upload limit)
        │
        ▼
  Gunicorn (2 workers, 127.0.0.1:5000, run:app)
        │
        ├──▶ MySQL 8 (utf8mb4, automated daily backups + binlog PITR, max_connections >= 151)
        │         ▲
        │         ├── scheduler_worker.py      (SINGLETON — 1 replica only)
        │         ├── monitoring_worker.py     (1+ replicas, lease-protected jobs)
        │         ├── chat_worker.py           (1+ replicas → Gemini Interactions API)
        │         └── notification_worker.py   (1+ replicas → Gmail OAuth, FCM, Web Push)
        │
        └──▶ Persistent Storage (STORAGE_DIR — restricted perms, backed up with DB)
```

## 3. Process Supervision Templates (`systemd` — Linux Production Host)

Create five unit files under `/etc/systemd/system/` (adjust `User`, `WorkingDirectory`, and `EnvironmentFile`):

### 3.1 `renewal-web.service`
```ini
[Unit]
Description=Renewal Agent Flask Web (Gunicorn)
After=network.target mysql.service

[Service]
User=renewal
WorkingDirectory=/opt/renewal-agent
EnvironmentFile=/etc/renewal-agent/prod.env
ExecStart=/opt/renewal-agent/.venv/bin/gunicorn -w 2 -b 127.0.0.1:5000 --timeout 60 --access-logfile - --error-logfile - run:app
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

### 3.2 Worker Units (`renewal-scheduler`, `renewal-monitoring`, `renewal-chat`, `renewal-notification`)
Repeat this pattern for each worker (`scheduler_worker.py`, `monitoring_worker.py`, `chat_worker.py`, `notification_worker.py`):

```ini
[Unit]
Description=Renewal Agent Worker (replace script name)
After=network.target mysql.service

[Service]
User=renewal
WorkingDirectory=/opt/renewal-agent
EnvironmentFile=/etc/renewal-agent/prod.env
ExecStart=/opt/renewal-agent/.venv/bin/python /opt/renewal-agent/scheduler_worker.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

- Run **only one** `renewal-scheduler.service` host-wide (lease guard in `scheduler_leases` provides belt-and-suspenders duplicate protection).
- Enable & check status:
  ```bash
  sudo systemctl daemon-reload
  sudo systemctl enable --now renewal-web renewal-scheduler renewal-monitoring renewal-chat renewal-notification
  sudo systemctl status renewal-web renewal-scheduler renewal-monitoring renewal-chat renewal-notification
  ```

## 4. Connection Pool & Production Hardening Checklist

- `MYSQL_POOL_SIZE=5`, `MYSQL_POOL_MAX_OVERFLOW=5` (`10` max per process → `60` total across 2 Gunicorn + 4 workers).
- `FLASK_DEBUG=false`, `SESSION_COOKIE_SECURE=true`, `PUSH_REQUIRE_HTTPS=true`.
- `SECRET_KEY` and `OTP_HMAC_SECRET`: distinct 48+ byte CSPRNG values.
- `GMAIL_TOKEN_ENCRYPTION_KEY` and `PUSH_ENCRYPTION_KEY`: distinct Fernet keys.
- `ALLOW_LEGACY_SHA256_VERIFY=false` once all pre-Phase-4.8.2 challenges have aged out (after 10-day retention cycle).
- `FIREBASE_SERVICE_ACCOUNT_PATH`: stored outside repo with `chmod 600` readable only by `renewal` user.
- Set `GMAIL_OAUTH_REDIRECT_URI`, `GMAIL_APP_BASE_URL`, and `PUSH_APP_BASE_URL` to your exact HTTPS domain.
- Nginx: enforce TLS redirect, `client_max_body_size` matching `MAX_UPLOAD_MB`, `proxy_set_header X-Forwarded-Proto https;`, and HSTS.

## 5. Logging, Health Monitoring & Alerting

- Public liveness probe: `GET /health` (no secrets).
- Authenticated admin health: `GET /api/admin/health` (DB pool, scheduler lease, worker queue depth).
- Worker status CLI: `python <worker>.py --status` (monitoring/cron alert on non-zero exit).
- Centralize journald/stdout logs (`journalctl -u 'renewal-*' -f`), verify secrets never appear in logs, alert on repeated HTTP 5xx, stale `scheduler_leases`, or growing failed job queues.

## 6. Deployment & Rollback Runbook

### Deploy
1. Verify off-host MySQL backup completed and checksum logged (see Phase 5.5).
2. Pull approved release tag into `/opt/renewal-agent`.
3. Install updated Python dependencies inside `.venv`.
4. Preview migrations: `python -m database.migration_runner plan`.
5. Apply additive migrations only if pending: `python -m database.migration_runner up`.
6. Restart web + workers gracefully (`systemctl restart renewal-web renewal-monitoring renewal-chat renewal-notification renewal-scheduler`).
7. Run read-only checks: `python scripts/validate_mysql.py`, `python scripts/validate_integrations.py`, `python scripts/validate_multiprocess.py --live-status`, `GET /health`.

### Rollback
1. Stop workers first, then revert `/opt/renewal-agent` to the previous release tag.
2. Restart web + workers against the compatible additive schema.
3. Only restore a MySQL backup if a release corrupted data — restore into a **scratch database first**, verify with `validate_mysql.py`, then promote under formal incident approval. (Remember: MySQL DDL triggers implicit commits.)
