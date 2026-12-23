# Gmail API & Google OAuth 2.0 Setup Guide

This application sends approved domain and SSL renewal reminder emails using the official **Gmail API v1** and **Google OAuth 2.0** with the minimum required send-only scope (`https://www.googleapis.com/auth/gmail.send`). It does **not** use SMTP passwords, does **not** read inboxes, and runs outbound delivery in a separate standalone worker (`notification_worker.py`).

> **Important:** Preview/mock mode (`public/preview/`) never connects to Google OAuth and never sends real emails. Gmail delivery is only operational after completing the steps below against the real Python/Flask backend and running an authorized test send.

---

## 1. Google Cloud Project Setup

1. Open the [Google Cloud Console](https://console.cloud.google.com/) and create or select a dedicated project for this application.
2. Navigate to **APIs & Services → Library**, search for **Gmail API**, and click **Enable**.

## 2. OAuth Consent Screen

1. Go to **APIs & Services → OAuth consent screen**.
2. Choose **Internal** (recommended for Google Workspace) or **External**.
3. Enter your application name, user support email, and developer contact email.
4. Under **Scopes**, add **only** the send-only scope:
   - `https://www.googleapis.com/auth/gmail.send`
   - Do **not** add `gmail.readonly`, `gmail.modify`, `gmail.compose`, `gmail.metadata`, or `https://mail.google.com/`.
5. While in **Testing** mode, add the sender Google account under **Test users**.

## 3. OAuth 2.0 Client Credentials

1. Go to **APIs & Services → Credentials → Create Credentials → OAuth client ID**.
2. Select **Web application**.
3. Add the exact **Authorized redirect URI** matching `GMAIL_OAUTH_REDIRECT_URI`:
   - Local development example: `http://127.0.0.1:5000/api/gmail/oauth/callback` (or `http://localhost:5000/api/gmail/oauth/callback`)
   - Production example: `https://your-domain.example/api/gmail/oauth/callback`
   - Non-local redirect URIs **must** use `https://` and must not contain fragments (`#`).
4. Copy the generated **Client ID** and **Client Secret** into your server environment variables (never commit them to Git or paste them into the browser UI).

## 4. Environment Variables

Configure these variables in your server environment or untracked `.env` file (see `.env.example` for the full list of empty placeholders):

| Variable | Purpose |
| --- | --- |
| `GMAIL_OAUTH_CLIENT_ID` | OAuth 2.0 Client ID from Google Cloud Console |
| `GMAIL_OAUTH_CLIENT_SECRET` | OAuth 2.0 Client Secret (server-side only) |
| `GMAIL_OAUTH_REDIRECT_URI` | Exact callback URL registered in Google Cloud |
| `GMAIL_TOKEN_ENCRYPTION_KEY` | Fernet key encrypting OAuth tokens at rest (required; fails closed if missing) |
| `GMAIL_OAUTH_SCOPES` | Keep as `https://www.googleapis.com/auth/gmail.send` |
| `GMAIL_OAUTH_STATE_TTL_SECONDS` | Short-lived CSRF state TTL (default `600`) |
| `GMAIL_APP_BASE_URL` | Optional HTTPS dashboard base URL used in reminder links |
| `EMAIL_DELIVERY_BATCH_SIZE` | Records processed per worker cycle (default `20`) |
| `EMAIL_DELIVERY_MAX_ATTEMPTS` | Max retry attempts per delivery record (default `4`) |
| `EMAIL_DELIVERY_RETRY_BASE_SECONDS` | Initial exponential backoff delay in seconds (default `60`) |
| `EMAIL_DELIVERY_RETRY_MAX_SECONDS` | Max exponential backoff cap in seconds (default `3600`) |
| `EMAIL_DELIVERY_POLL_SECONDS` | Worker poll interval in seconds (default `60`) |
| `EMAIL_DELIVERY_LEASE_SECONDS` | Worker lease TTL in seconds (default `180`) |
| `EMAIL_DELIVERY_STALE_PROCESSING_SECONDS` | Threshold for marking interrupted sends uncertain (default `300`) |

### Generate a Fernet Encryption Key

Install dependencies first, then generate a dedicated key:

```bash
pip install -r requirements.txt
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Store the output in `GMAIL_TOKEN_ENCRYPTION_KEY` inside your secret manager or server environment. Do **not** commit it to source control. Rotating or losing this key invalidates stored OAuth credentials and requires reconnecting Gmail.

## 5. Local Database Migration & Initial Connection

```bash
flask db upgrade
```

Migration `0009_gmail_oauth_email_notifications` adds `email_notifications_enabled` (default `False`) to `authorised_contacts` and creates `gmail_integrations`, `gmail_oauth_states`, and `email_delivery_records`.

1. Start the Flask web server (on HTTPS in production, or `127.0.0.1` in local dev).
2. Sign in as an **Administrator**, open **Settings**, and click **Connect Gmail**.
3. Complete the Google consent prompt and verify only `gmail.send` is requested.
4. After redirect, Gmail remains **Connected · Paused** (`email_delivery_enabled = False`) until an administrator explicitly clicks **Enable Email Delivery**.
5. In **Authorised Contacts**, explicitly opt in (`email_notifications_enabled = True`) only verified, active contacts who should receive renewal reminder emails.

## 6. Standalone Notification Worker

Outbound email delivery never runs automatically inside the Flask web server or `create_app()`. Run the dedicated worker separately:

- **Continuous loop** (recommended under systemd / supervisor / container service):
  ```bash
  python notification_worker.py
  ```
- **Run a single delivery cycle**:
  ```bash
  python notification_worker.py --once
  # or via Flask CLI:
  flask notifications-run-once
  ```
- **Check worker status**:
  ```bash
  python notification_worker.py --status
  # or via Flask CLI:
  flask notifications-status
  ```
- **Graceful shutdown**: send `SIGTERM` or `SIGINT` (`Ctrl+C`). The worker finishes any active claim update and releases its `email_notification_delivery` lease cleanly.

## 7. Delivery Semantics & Uncertain Outcomes

The Gmail API does **not** provide an exactly-once delivery guarantee across process crashes or dropped network responses:

- `SENT` means the Gmail API accepted the message for relay and returned a provider message ID. It does **not** guarantee inbox placement.
- If the worker crashes or times out after claiming a row (`PROCESSING`) and before persisting Gmail's response, recovery marks the row `FAILED` with `uncertain_outcome = True`.
- Uncertain rows are **never** auto-retried blindly. An administrator must review and explicitly acknowledge duplicate risk (`acknowledge_duplicate_risk: true`) before requeuing.
- Dashboard reminders (`NotificationLog`, channel `DASHBOARD`) remain visible even when Gmail is not configured, paused, revoked, or unavailable.

## 8. Testing Instructions

1. **Automated unit tests** (safe to run without live credentials):
   ```bash
   python3 -m unittest tests.test_gmail_notifications -v
   ```
   Pure-stdlib tests run anywhere. Integration tests requiring Flask, SQLAlchemy, and `cryptography` run automatically in environments with `requirements.txt` installed.
2. **Authorized live smoke test** (after configuring Google OAuth in a non-production environment):
   - Use a single verified, opted-in test contact owned by your team.
   - Ensure an active test asset is within the 15-day reminder window and dashboard reminder rows exist.
   - Run `python notification_worker.py --once`.
   - Confirm the delivery record moves to `SENT` with a real Gmail message ID and arrives in the test inbox.
   - Test **Disconnect** in **Settings** to confirm local credentials are removed.

## 9. Production Security Requirements

- Always serve the callback URL over **HTTPS** with secure session cookies enabled.
- Keep `GMAIL_OAUTH_CLIENT_SECRET` and `GMAIL_TOKEN_ENCRYPTION_KEY` in a dedicated secret manager with restricted access.
- Never log raw OAuth tokens, authorization codes, client secrets, or unredacted provider payloads.
- Restrict OAuth connection, enable/disable, disconnect, delivery inspection, and retry controls to Administrators only with CSRF protection enabled.
- Enforce the application's **10-day retention policy**: `EmailDeliveryRecord`, expired/stale `GmailOAuthState` rows, and owner-expired `GmailIntegration` credentials are permanently purged by `retention_service.py`.
- Monitor **Settings** for `REVOKED` status (e.g., after password change, token revocation, or 7-day expiry of Testing-mode refresh tokens).
