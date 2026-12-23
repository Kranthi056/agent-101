# Phase 6.4 — Deployment & Rollback Guide (Development, Staging, Production)

> **Important MySQL DDL Warning:** In MySQL 8, DDL statements (`CREATE TABLE`, `ALTER TABLE`, `DROP TABLE`, etc.) trigger **implicit commits** and cannot be rolled back inside a transaction. Always create and verify a MySQL backup **before** running `python -m database.migration_runner upgrade --confirm-backup`. Never run automatic table drops or database resets.

## 1. Development Environment (Local PowerShell or Codespaces)

```bash
# 1. Virtual environment & dependencies
python3 -m venv .venv
source .venv/bin/activate                 # Windows PS: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
# Optional for Firebase/FCM:
# pip install firebase-admin

# 2. Environment file
cp .env.example .env                      # Set DATABASE_BACKEND=mysql, MYSQL_*, SECRET_KEY, OTP_HMAC_SECRET
                                          # Keep SESSION_COOKIE_SECURE=false for http://127.0.0.1

# 3. Create database (once as MySQL admin)
# CREATE DATABASE renewal_agent CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

# 4. Plan & apply migrations (reviewed, non-destructive)
python -m database.migration_runner plan
python -m database.migration_runner upgrade --confirm-backup
python -m database.migration_runner status
# Now set MYSQL_AUTH_EXTENSIONS_ENABLED=true in .env

# 5. Bootstrap first Super Admin
flask --app run.py create-admin

# 6. Verify readiness
python scripts/diagnose_env.py --text
python scripts/validate_mysql.py

# 7. Start 5 processes in 5 separate terminals (validation only — NOT 24/7 hosting)
python run.py
python scheduler_worker.py
python monitoring_worker.py
python chat_worker.py
python notification_worker.py
```

## 2. Staging Environment (Dedicated HTTPS Host + Staging MySQL 8)

1. Provision an isolated MySQL 8 database (`renewal_agent_staging`) and separate least-privilege user.
2. Place staging secrets in `/etc/renewal-agent/staging.env` (`chmod 600`), setting:
   - `FLASK_ENV=production`
   - `DATABASE_BACKEND=mysql`
   - `SECRET_KEY=<UNIQUE_STAGING_CSPRNG_48B>`
   - `OTP_HMAC_SECRET=<UNIQUE_STAGING_CSPRNG_48B>`
   - `SESSION_COOKIE_SECURE=true`
   - `PUSH_REQUIRE_HTTPS=true`
   - Exact staging URLs for `GMAIL_OAUTH_REDIRECT_URI`, `GMAIL_APP_BASE_URL`, `PUSH_APP_BASE_URL`.
3. Install dependencies, run `python -m database.migration_runner plan`, take a backup, run `upgrade --confirm-backup`, run `status`.
4. Bootstrap staging admin (`flask --app run.py create-admin`).
5. Start all 5 services under `systemd` (`renewal-web` using `gunicorn -c deploy/gunicorn.conf.py run:app`, plus the 4 workers — strictly **1** scheduler instance).
6. Run live staging validation suite:
   - `GET https://<staging-host>/health` → `200 {"status": "ok"}`
   - `python scripts/validate_mysql.py` → exit `0`
   - `python scripts/validate_integrations.py` (plus `--live-gemini` / `--live-firebase` if enabled)
   - `python scripts/validate_multiprocess.py --live-status` → exit `0`
   - `python scripts/validate_workflows_live.py --base-url https://<staging-host> --confirm-test-db --allow-remote-staging`
   - Full 4-user concurrency test, 10-day retention test, and backup/restore drill into a scratch DB.

## 3. Production Deployment Procedure (Only After Staging Passes!)

1. **Pre-flight:** Confirm staging sign-off, maintenance window (if schema changes), and valid TLS cert.
2. **Backup (Mandatory):** Take a full logical backup with `mysqldump --single-transaction` + SHA-256 checksum (and back up `STORAGE_DIR`) to off-host storage.
3. **Code release:** Pull approved release tag into `/opt/renewal-agent` and update `.venv` dependencies (`pip install -r requirements.txt`).
4. **Migration review:** Run `python -m database.migration_runner plan`. Confirm zero unexpected/destructive operations.
5. **Migration apply (if pending):** Run `python -m database.migration_runner upgrade --confirm-backup`, then `python -m database.migration_runner status`.
6. **Restart order:** Restart workers and Gunicorn cleanly:
   ```bash
   sudo systemctl restart renewal-web renewal-monitoring renewal-chat renewal-notification renewal-scheduler
   ```
7. **Post-deploy verification:**
   - `curl -fsS https://<prod-host>/health`
   - `python scripts/validate_mysql.py`
   - `python scripts/validate_multiprocess.py --live-status`
   - Authenticated admin check of `GET /api/admin/health`
   - Check logs: `journalctl -u 'renewal-*' --since '5 min ago' --no-pager`

## 4. Upgrade & Rollback Procedures

### Application Upgrade (Zero/Low Risk Additive Release)
Follow steps 2–7 above. Never skip backup or `migration_runner plan`.

### Code Rollback (Compatible Schema)
```bash
sudo systemctl stop renewal-scheduler renewal-monitoring renewal-chat renewal-notification renewal-web
# Revert /opt/renewal-agent to previous release tag (and venv if deps changed)
sudo systemctl start renewal-web renewal-monitoring renewal-chat renewal-notification renewal-scheduler
curl -fsS https://<prod-host>/health
python scripts/validate_multiprocess.py --live-status
```

### Data Recovery Rollback (If a Migration or Release Corrupted Data)
Because MySQL DDL auto-commits:
1. Keep the app in maintenance / stopped state.
2. Verify off-host backup checksum (`sha256sum -c backup_checksums.sha256`).
3. Restore backup into a **new scratch database** first and validate with `DATABASE_BACKEND=mysql MYSQL_DATABASE=<scratch_db> python scripts/validate_mysql.py`.
4. Only after confirming integrity and obtaining formal incident approval, cut over `MYSQL_DATABASE` (or swap database names) and restart all 5 services.
