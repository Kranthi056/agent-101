# Phase 5.3 — External Integration Setup & Validation Guide

## 1. Honest Sandbox Baseline

All five external providers were inspected with `python3 scripts/validate_integrations.py` inside the AI Studio sandbox:

| Provider | Sandbox Status | Reason | Extra Package Needed? |
| :--- | :--- | :--- | :--- |
| **Gemini AI (`gemini_chat_service.py`)** | `NOT_CONFIGURED` | `GEMINI_API_KEY` not set | **No** (uses Python stdlib `urllib.request`, `store=false`) |
| **Gmail API OAuth 2.0** | `NOT_CONFIGURED` | OAuth client ID/secret, redirect URI & Fernet encryption key not set | Yes (`google-auth`, `google-auth-oauthlib`, `google-api-python-client`, `cryptography` — all in `requirements.txt`) |
| **Firebase Admin & RTDB** | `NOT_CONFIGURED` | Project ID, service account JSON & RTDB URL not set | Yes (`firebase-admin` — **optional**, install separately via `pip install firebase-admin`) |
| **Firebase Cloud Messaging (FCM)** | `NOT_CONFIGURED` | `FCM_ENABLED=false`, sender ID & service account absent | Yes (`firebase-admin`) |
| **Web Push (VAPID)** | `NOT_CONFIGURED` | VAPID public/private keys, subject & `PUSH_ENCRYPTION_KEY` not set | Yes (`pywebpush`, `cryptography` — in `requirements.txt`) |

Zero simulated successes are used anywhere. When unconfigured, routes and workers return explicit `NOT_CONFIGURED` statuses.

## 2. Running the Validation Script

```bash
# Non-destructive config & package readiness check (no network calls, no secrets printed)
python scripts/validate_integrations.py

# Opt-in live Gemini ping (only after setting GEMINI_API_KEY in .env)
python scripts/validate_integrations.py --live-gemini

# Opt-in read-only Firebase RTDB probe (only after installing firebase-admin and configuring service account)
python scripts/validate_integrations.py --live-firebase
```

## 3. Provider Setup & Live Verification Checklists

### 3.1 Gemini Interactions API
- **Env vars:** `GEMINI_API_KEY`, `GEMINI_CHAT_MODEL` (optional; defaults to `gemini-helium`), `GEMINI_CHAT_TIMEOUT_SECONDS`.
- **Security rules:** Strictly server-side (`x-goog-api-key` header), stateless (`store=false`), never exposed to browsers.
- **Live check:** Run `python scripts/validate_integrations.py --live-gemini`, then submit a chat message via `/chat` while `chat_worker.py --once` runs and verify the real model reply persists in `conversation_logs` with a 10-day retention expiry.

### 3.2 Gmail API OAuth 2.0
- **Env vars:** `GMAIL_OAUTH_CLIENT_ID`, `GMAIL_OAUTH_CLIENT_SECRET`, `GMAIL_OAUTH_REDIRECT_URI`, `GMAIL_TOKEN_ENCRYPTION_KEY` (Fernet key), `GMAIL_APP_BASE_URL`.
- **Security rules:** State token validated per user (`gmail_oauth_states`); refresh/access tokens encrypted at rest in `gmail_integrations`; never printed to logs or API JSON.
- **Live check:** Complete browser OAuth consent against your local callback URI, send one test renewal alert via `notification_worker.py --once`, confirm `email_delivery_records` records delivery status, and verify disconnect clears stored tokens.

### 3.3 Firebase Auth Custom-Token Bridge & Realtime Database
- **Install optional SDK:** `pip install firebase-admin`.
- **Env vars:** `FIREBASE_PROJECT_ID`, `FIREBASE_DATABASE_URL` (`https://*.firebaseio.com` or `*.firebasedatabase.app`), `FIREBASE_SERVICE_ACCOUNT_PATH` (path to JSON file stored **outside** git repo), plus `FIREBASE_WEB_*` public client keys.
- **Security rules:** MySQL remains authoritative for identity, roles, and revocation. RTDB events carry IDs only (never message bodies or PII). Never commit the service account JSON.
- **Live check:** Run `python scripts/validate_integrations.py --live-firebase`, sign into `/chat` in two browser tabs, confirm presence updates and real-time event delivery without exposing another user's UID path.

### 3.4 Firebase Cloud Messaging (FCM)
- **Env vars:** `FCM_ENABLED=true`, `FIREBASE_WEB_MESSAGING_SENDER_ID`, plus Firebase Admin credentials above.
- **Live check:** Register a browser FCM token, trigger a test notification via `notification_worker.py --once`, verify `push_delivery_records` updates cleanly.

### 3.5 Web Push (VAPID)
- **Generate keys once:** `python -c "from py_vapid import Vapid; v=Vapid(); v.generate_keys(); print(v.private_key); print(v.public_key)"` (or `webpush` CLI).
- **Env vars:** `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY`, `VAPID_SUBJECT` (`mailto:you@example.com`), `PUSH_ENCRYPTION_KEY` (Fernet), `PUSH_REQUIRE_HTTPS=true` in production.
- **Live check:** Subscribe in a supported browser on `localhost` or HTTPS staging, trigger a renewal notification via `notification_worker.py --once`, verify delivery & invalid-endpoint cleanup.
