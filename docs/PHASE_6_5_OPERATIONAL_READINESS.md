# Phase 6.5 — Operational Readiness & Administrator Runbook

## 1. Honest Integration & Process States

The application reports explicit, non-simulated states across `GET /api/admin/health`, Gmail, Firebase, Push, and Scheduler services:

- `NOT_CONFIGURED` — Required environment keys or credentials are absent.
- `CONFIGURED` — Credentials/config exist locally, live connection not yet verified.
- `CONNECTED` — Verified active connection / live worker heartbeat.
- `DISCONNECTED` — Configured but worker stopped or OAuth disconnected.
- `PENDING` — Queued work waiting for a worker cycle.
- `LAST_SYNC_FAILED` — Previously connected integration failed its latest sync/poll.
- `ERROR` — Last operation encountered an error (details logged server-side, never exposing secrets).

> No external integration is ever reported `CONNECTED` without an actual verified connection.

## 2. Monitoring & Alerting Matrix

| Area | Primary Signal / Check | Recommended Alert Trigger | First Response |
| :--- | :--- | :--- | :--- |
| **Application uptime** | `GET /health` (200 `{"status":"ok"}`) | 2+ consecutive non-200 responses | Check `journalctl -u renewal-web`, restart `renewal-web` |
| **Database availability** | `GET /api/admin/health` & `scripts/validate_mysql.py` | Pool timeout, connection error, or MySQL down | Verify MySQL host, `SHOW PROCESSLIST`, disk space, TLS cert |
| **Worker availability (4 workers)** | `systemctl status renewal-*` & `python <worker>.py --status` | Service inactive or stale heartbeat | Inspect worker journal logs, restart failed unit |
| **Scheduler execution** | `scheduler_leases` & `monitoring_runs` via `/api/admin/health` | Missed daily IST run or duplicate lease contention | Verify strictly **1** `renewal-scheduler` replica is running |
| **Failed jobs & retry queues** | `background_jobs`, `message_processing_jobs`, `email_delivery_records`, `push_delivery_records` | Dead/failed count rising or queue age > 30 min | Check worker logs and downstream provider status; fix root cause before retry |
| **Gmail sync failures** | Gmail status `LAST_SYNC_FAILED` / `DISCONNECTED` | Repeated token refresh or API errors | Re-authorize Gmail OAuth in dashboard settings; check `GMAIL_TOKEN_ENCRYPTION_KEY` unchanged |
| **Gemini API failures** | Chat job failures (`AI_NOT_CONFIGURED`, HTTP 429/5xx) | Elevated failed chat jobs | Check `GEMINI_API_KEY` validity, quota, and outbound HTTPS |
| **Firebase connectivity** | Firebase status (`ERROR` / `NOT_CONFIGURED`) | Auth bridge or RTDB errors | Verify service account file permissions, clock sync, and RTDB URL/rules |
| **FCM / Web Push failures** | `push_delivery_records` error counts | Spike in 401/403/5xx (404/410 expired subscriptions clean automatically) | Verify VAPID keys, `PUSH_REQUIRE_HTTPS`, and FCM flag |
| **10-day retention execution** | `flask --app run.py purge-expired` & automatic request purge | Records older than 10 days persisting (outside `schema_migrations` & 6 tech keys) | Inspect `retention_mysql_service` logs; confirm clock is UTC-synced |
| **Database capacity** | MySQL storage & `max_connections` usage | Disk > 75% or connections > 100/151 | Inspect table sizes, verify retention purge running, scale storage |
| **Log rotation** | `journald` `SystemMaxUse` / `logrotate` | Disk growth from logs | Enforce 14–30 day log rotation; ensure zero secret logging |
| **Backup verification** | Automated daily `mysqldump` + SHA-256 log | Missing dump > 26h or checksum mismatch | Re-run backup immediately and verify off-host storage permissions |
| **Recovery drills** | Scheduled quarterly scratch-DB restore drill | Overdue > 90 days or failed `validate_mysql.py` | Execute drill per `PHASE_5_5_SECURITY_RETENTION_RECOVERY.md` |

## 3. Routine Administrator Commands

```bash
# Service health & logs
systemctl status renewal-web renewal-scheduler renewal-monitoring renewal-chat renewal-notification
journalctl -u 'renewal-*' -n 100 --no-pager

# Worker status snapshots (read-only)
python scripts/validate_multiprocess.py --live-status

# Notification queue & integration snapshot (read-only)
flask --app run.py notifications-status
flask --app run.py monitoring-status

# Explicit manual 10-day retention purge (safe, non-exempt tables only)
flask --app run.py purge-expired

# Non-destructive MySQL schema/checksum verification
python scripts/validate_mysql.py
```

## 4. Incident Escalation Checklist

1. Freeze deployments and record exact UTC timestamp + affected service.
2. Collect redacted logs (`journalctl`), worker `--status`, and `/api/admin/health` output (never share `.env` or secret values in tickets).
3. Isolate the single failing process or external provider — remember workers operate independently so a Gemini or Gmail outage does **not** halt core asset viewing or monitoring.
4. Apply targeted restart/rollback per `PHASE_6_4_DEPLOYMENT_ROLLBACK.md` and document root cause + recovery verification.
