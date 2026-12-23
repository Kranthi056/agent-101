# External Service Configuration

This document lists the environment variables required for external integrations. **No secrets are stored in this repository.** Populate values locally in `.env` (which is git-ignored) or via your secret manager.

## 1. Gmail API OAuth 2.0

Used for outbound OTP/notification delivery and incoming renewal message polling (worker migration scheduled for Phase 4).

| Variable | Purpose |
| --- | --- |
| `GMAIL_OAUTH_CLIENT_ID` | OAuth 2.0 Web Client ID from Google Cloud Console |
| `GMAIL_OAUTH_CLIENT_SECRET` | OAuth 2.0 Client Secret (never commit) |
| `GMAIL_OAUTH_REDIRECT_URI` | Exact authorized callback URL (e.g. `http://127.0.0.1:5000/gmail/oauth/callback`) |
| `GMAIL_APP_BASE_URL` | Base URL for links in notification emails |
| `GMAIL_OAUTH_STATE_TTL_SECONDS` | CSRF state expiry in seconds |
| `GMAIL_TOKEN_ENCRYPTION_KEY` | Fernet/symmetric key for encrypting stored OAuth tokens at rest |
| `GMAIL_INCOMING_MAX_BODY_BYTES` | Maximum parsed incoming email body size |
| `GMAIL_INCOMING_POLL_BATCH_SIZE` | Messages fetched per polling cycle |

**Status in Phase 3.1:** `BLOCKED BY MISSING INPUT OR EXTERNAL SERVICE` (requires real Google Cloud OAuth credentials and live mailbox testing).

## 2. Firebase Admin SDK / Realtime Database

Optional external notification/sync target. Keep the service account JSON outside the repository directory or in a git-ignored path with restricted OS permissions.

| Variable | Purpose |
| --- | --- |
| `FIREBASE_PROJECT_ID` | Firebase project ID |
| `FIREBASE_DATABASE_URL` | Realtime Database URL (`https://<project>-default-rtdb.<region>.firebasedatabase.app`) |
| `FIREBASE_SERVICE_ACCOUNT_PATH` | Absolute local path to the downloaded service account JSON key |

**Status in Phase 3.1:** `BLOCKED BY MISSING INPUT OR EXTERNAL SERVICE` (placeholders added to `.env.example`; no live credentials provided).

## 3. Gemini API

Used by the existing renewal intelligence chat workflow.

| Variable | Purpose |
| --- | --- |
| `GEMINI_API_KEY` | Server-side API key (never expose to browser code) |
| `GEMINI_CHAT_MODEL` | Model identifier |
| `GEMINI_CHAT_TIMEOUT_SECONDS` | Request timeout in seconds |

**Status in Phase 3.1:** Preserved unchanged; worker/service migration deferred to Phase 4.

## 4. Web Push (VAPID)

Used by existing browser push notifications.

| Variable | Purpose |
| --- | --- |
| `VAPID_PUBLIC_KEY` | Public VAPID key shared with browser subscription client |
| `VAPID_PRIVATE_KEY` | Private VAPID key kept strictly server-side |
| `VAPID_SUBJECT` | `mailto:<admin-email>` contact URI |
| `PUSH_ENCRYPTION_KEY` | Key for encrypting stored subscription secrets |
| `PUSH_APP_BASE_URL` | Public base URL for notification links |
| `PUSH_REQUIRE_HTTPS` | Require HTTPS in production (`true`/`false`) |
| `PUSH_SUBSCRIPTION_TTL_DAYS` | Retention cap for subscriptions (respects 10-day policy ceiling) |

## 5. Verification Before Live Testing

- **Windows (PowerShell):** verify variables are loaded without printing secret values:
  ```powershell
  python -c "import os; from dotenv import load_dotenv; load_dotenv(); print({k: bool(os.getenv(k)) for k in ['MYSQL_PASSWORD','GMAIL_OAUTH_CLIENT_ID','GMAIL_OAUTH_CLIENT_SECRET','FIREBASE_PROJECT_ID','GEMINI_API_KEY','VAPID_PRIVATE_KEY']})"
  ```
- **Linux / macOS (Bash):** same command with `python3`.
