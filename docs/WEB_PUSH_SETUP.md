# Browser & Mobile Web Push Setup Guide (Prompt 12)

This application supports two clearly separated browser notification mechanisms:

1. **Foreground Browser-Local Notifications (Web Notifications API)**: Displayed while an authorised dashboard tab is open. Requires explicit user permission (`DEFAULT`, `GRANTED`, `DENIED`) and does **not** deliver alerts when the browser is closed.
2. **Background Web Push Notifications (Push API + Service Worker + VAPID)**: Server-delivered push messages transmitted via `pywebpush` from `notification_worker.py` to browser push services (`fcm.googleapis.com`, Mozilla Push Service, Apple Web Push, etc.). Works when the dashboard tab or browser is closed **only** when HTTPS, valid VAPID keys, encryption configuration, and an active user subscription are configured.

> **Important:** Preview/mock mode (`public/preview/`) never requests real browser notification permission, never registers a Service Worker, never calls VAPID endpoints, and never sends real push notifications. All Web Push records shown in Preview mode are clearly labelled `DEMO`.

---

## 1. Install Server Dependencies

```bash
pip install -r requirements.txt
```

This installs `pywebpush>=2.0.0,<3.0` along with `cryptography`, `Flask`, `SQLAlchemy`, and `Flask-Migrate`.

## 2. Generate VAPID Keys & Encryption Key

Never hardcode keys or commit them to source control. Generate fresh server-side keys in your environment:

```bash
# Generate a VAPID P-256 key pair (using py_vapid bundled with pywebpush)
python -c "from py_vapid import Vapid; v = Vapid(); v.generate_keys(); print('PUBLIC:', v.public_key_pem.decode()); print('PRIVATE:', v.private_key_pem.decode())"

# Or generate base64url raw VAPID keys with the vapid CLI:
vapid --gen

# Generate a Fernet key for encrypting stored push endpoints & p256dh/auth secrets:
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Store `VAPID_PRIVATE_KEY` and `PUSH_ENCRYPTION_KEY` strictly in your secret manager or untracked `.env` file. Only `VAPID_PUBLIC_KEY` is ever exposed to authenticated frontend sessions via `/api/push/config` and `/api/push/status`.

## 3. Environment Variables

Configure these keys in your server environment (see `.env.example` for empty placeholders):

| Variable | Purpose |
| --- | --- |
| `VAPID_PUBLIC_KEY` | URL-safe base64 VAPID public key shared with authorised browsers |
| `VAPID_PRIVATE_KEY` | VAPID private key (**strictly server-side**, never exposed) |
| `VAPID_SUBJECT` | Contact URI starting with `mailto:` or `https://` (required by push services) |
| `PUSH_ENCRYPTION_KEY` | Fernet key encrypting stored subscription endpoints & `p256dh`/`auth` keys (fails closed if missing/invalid) |
| `PUSH_REQUIRE_HTTPS` | Keep `true` in production; permits `http://localhost` / `http://127.0.0.1` for local dev only |
| `PUSH_APP_BASE_URL` | Optional HTTPS base URL reference |
| `PUSH_SUBSCRIPTION_TTL_DAYS` | Subscription lifetime in days (strictly capped at `10` days under Option B retention) |
| `PUSH_DELIVERY_BATCH_SIZE` | Max push deliveries claimed per worker cycle (default `25`) |
| `PUSH_DELIVERY_MAX_ATTEMPTS` | Max retry attempts per delivery record (default `4`) |
| `PUSH_DELIVERY_BASE_BACKOFF_SECONDS` | Initial exponential backoff delay in seconds (default `60`) |
| `PUSH_DELIVERY_MAX_BACKOFF_SECONDS` | Max exponential backoff delay cap in seconds (default `3600`) |
| `PUSH_DELIVERY_STALE_CLAIM_SECONDS` | Stale `PROCESSING` claim threshold before marking uncertain (default `300`) |

If any required variable is missing or HTTPS is unavailable (outside localhost), the dashboard displays `NOT_CONFIGURED` while dashboard reminders and Gmail email notifications continue working normally.

## 4. Database Migration

```bash
flask db upgrade
```

Migration `0010_web_push_notifications` (preserved as historical) creates:
- `push_subscriptions` (unique `endpoint_hash`, encrypted endpoint & keys, legacy owner check `ck_push_sub_owner_required`, 10-day retention fields)
- `push_delivery_records` (unique dedup constraints for reminders & events, atomic claim fields, status tracking, 10-day retention fields)

Migration `0011_web_push_xor_constraints` upgrades `0010` to enforce:
- `ck_push_sub_owner_xor` on `push_subscriptions` (strict XOR: either `user_id` or `contact_id`, never both or neither)
- `ck_push_delivery_source_xor_event` on `push_delivery_records` (strict XOR: either `source_notification_id` or `event_key`, preventing SQLite `NULL` uniqueness bypass)
- Pre-flight validation that aborts loudly with offending row IDs (without deleting or modifying data) if any invalid row exists
- Safe `downgrade()` back to `0010` without losing valid rows

## 5. HTTPS & Service Worker Requirements

- Browsers require a **Secure Context** (`https://`) to register Service Workers and use the Push API (`http://localhost` and `http://127.0.0.1` are treated as secure by most desktop browsers for local testing only).
- The Flask app serves the Service Worker at `/sw.js` with `Service-Worker-Allowed: /` and `Cache-Control: no-store`.
- If deploying behind a reverse proxy (Nginx / Caddy / ALB), ensure `/sw.js` is proxied with HTTPS termination and does **not** cache stale worker scripts.
- Click navigation strictly validates target URLs to approved relative same-origin dashboard paths (`/overview`, `/assets`, `/domains`, `/ssl`, `/pending`, `/renewals`, `/notifications`, `/workbooks`, `/settings`).

## 6. Browser & Mobile Compatibility

| Platform / Browser | Web Push Support | Requirements & Limitations |
| --- | --- | --- |
| **Desktop Chrome / Edge / Brave** | Supported | Requires HTTPS and user-granted permission. Background delivery works when tabs are closed (while OS browser service runs). |
| **Desktop Firefox** | Supported | Requires HTTPS and user-granted permission. |
| **Desktop Safari (macOS 13+)** | Supported | Requires HTTPS, valid `VAPID_SUBJECT`, and explicit user gesture. |
| **Android Chrome / Edge / Firefox** | Supported | Requires HTTPS. Aggressive OEM battery savers / Doze mode may delay delivery; disabling background restrictions for the browser improves reliability. |
| **iOS / iPadOS Safari (16.4+)** | Supported with restrictions | **Home Screen installation required** (`Share → Add to Home Screen`). Web Push does **not** work inside regular Safari browser tabs on iOS/iPadOS. Users must open the installed icon and click **Enable Push** inside it. |
| **Older browsers / HTTP origins** | Not supported | Dashboard displays `NOT_SUPPORTED` (when browser APIs are unavailable) or `NOT_CONFIGURED` (when HTTPS/VAPID is missing); dashboard & email alerts remain unaffected. |

No native iOS or Android applications are required or provided. Background delivery on mobile browsers is never guaranteed universally due to OS battery management, permission revocation, and platform policies (especially iOS/iPadOS Home Screen requirements).

## 7. User Opt-In Flow

1. Sign in to the dashboard over HTTPS (or `http://127.0.0.1` in local dev).
2. Open **Settings → Browser & Mobile Push Notifications**.
3. Click **Enable Push**. The app **never** prompts for permission automatically on page load and **never** re-prompts if permission is `DENIED`.
4. Grant permission in the browser prompt. The browser registers `/sw.js`, subscribes via `PushManager`, and stores the encrypted subscription tied strictly to the signed-in user.
5. Toggle **Disable/Enable** or **Remove** any device subscription at any time. Users can only manage their own devices.

## 8. Standalone Notification Worker

Web Push delivery shares the existing standalone `notification_worker.py` process under the `email_notification_delivery` lease, executing Email and Web Push in **independent `try/except` blocks** so a failure in Gmail never blocks Web Push and vice versa. Because both channels use separate tables, claim tokens, retry states, bounded batches, and 10-second HTTP timeouts, sharing the lease is safe for single-worker deployments; high-volume deployments should consider splitting Web Push onto its own dedicated lease key.

```bash
# Continuous loop (Email + Web Push)
python notification_worker.py

# Single delivery cycle (Email + Web Push)
python notification_worker.py --once
# or:
flask notifications-run-once

# Status inspection (Gmail + Web Push + Queue Counts)
python notification_worker.py --status
# or:
flask notifications-status
```

### Delivery Semantics, Security Controls & Limitations
- `SENT` means the push service accepted the encrypted message (HTTP 2xx). It does not guarantee the device was online or that OS settings displayed a banner.
- **Endpoint Validation & Redirect Blocking**: Subscription endpoints must use `https://` on port `443` with no credentials, fragments, backslashes, malformed hosts, or private/loopback/link-local/reserved/IPv4-mapped IPv6 addresses. Immediately before each delivery attempt, DNS answers are resolved and verified to contain only globally routable IPs, and `requests.Session` forces `allow_redirects=False` (HTTP `301/302/303/307/308` responses fail terminally as `HTTP_<code>_REDIRECT_BLOCKED`).
- **Residual Transport Limitation**: Because `pywebpush` delegates socket dialing to `requests`/`urllib3`, there is a narrow DNS-check-to-connect window where kernel/socket-level IP pinning is not enforced inside Python. For strict defense against DNS rebinding at the network layer, deploy behind an egress firewall or outbound HTTPS proxy blocking private/internal CIDRs.
- HTTP `404` / `410` automatically marks both the delivery and the subscription `EXPIRED` so dead endpoints stop being retried.
- HTTP `429` / `5xx` / timeouts transition to `RETRY` with exponential backoff up to `PUSH_DELIVERY_MAX_ATTEMPTS`.
- Crashed, stale, or mid-dispatch interrupted `PROCESSING` claims transition conservatively to `FAILED` with `uncertain_outcome = True`. Administrators must explicitly acknowledge duplicate risk before retrying.
- Approved Domain renewals cancel only outdated `DOMAIN_EXPIRY` queued pushes; approved SSL renewals cancel only outdated `SSL_EXPIRY` queued pushes.
- Graceful shutdown (`SIGTERM`/`SIGINT`) passes `stop_event` to stop claiming new push rows between items.

## 9. 10-Day Retention Policy (Option B)

All Web Push data is strictly governed by the central 10-day retention purge (`retention_service.py`):
- `PushSubscription` rows (including device metadata and encrypted keys) are purged after 10 days, when `subscription_expires_at` passes, or when the owning user/contact expires.
- `PushDeliveryRecord` rows (including payload previews, attempt counts, and error details) are purged after 10 days, when the workbook/asset/subscription expires, or when the owner expires.
- Expired workbooks are never pushed.

## 10. Automated Testing

Automated tests use mocked Web Push senders and **never** send real browser/mobile push notifications:

```bash
python3 -m unittest tests.test_web_push_notifications -v
```

Pure-stdlib core tests run in any Python 3.11+ environment. Full Flask/SQLAlchemy/cryptography integration tests run automatically when `requirements.txt` is installed.
