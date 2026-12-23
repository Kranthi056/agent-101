# Phase 4.4–4.8 — Local Setup Guide (Windows PowerShell)

This guide walks you through running the Website, SSL & Domain Renewal Intelligence Agent locally on Windows using PowerShell after downloading the repository ZIP.

> **Important:** For monitoring, scheduled checks, AI chat replies, email delivery, incoming Gmail polling, Firebase real-time events, and push notifications to function continuously, the Flask web server and all background worker processes must **remain running continuously**.

---

## 1. Python Virtual Environment & Dependencies

```powershell
# Open PowerShell in the extracted project folder
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

If PowerShell blocks script activation, run once in the current session:
```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
```

---

## 2. Create `.env` from `.env.example`

```powershell
Copy-Item .env.example .env
notepad .env
```

Set core variables (never commit `.env` or secrets to Git):
```env
FLASK_ENV=development
SECRET_KEY=<generate-strong-random-hex>
DATABASE_BACKEND=mysql
MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
MYSQL_USER=agent5_user
MYSQL_PASSWORD=<strong-password>
MYSQL_DATABASE=agent5
RETENTION_DAYS=10
DISPLAY_TIMEZONE=Asia/Kolkata
```

Generate a strong `SECRET_KEY` and Fernet encryption key (for Gmail/Push tokens):
```powershell
python -c "import secrets; print(secrets.token_hex(32))"
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

---

## 3. MySQL 8 Database Setup & Migrations

1. Ensure MySQL 8 is installed and running as a Windows service.
2. Create the database and least-privilege user:
```sql
CREATE DATABASE agent5 CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'agent5_user'@'127.0.0.1' IDENTIFIED BY '<strong-password>';
GRANT ALL PRIVILEGES ON agent5.* TO 'agent5_user'@'127.0.0.1';
FLUSH PRIVILEGES;
```
3. Preview migration plan (safe read-only):
```powershell
python -m database.migration_runner plan
```
4. **Take a verified backup first**, then apply migrations `001`–`007`:
```powershell
python -m database.migration_runner upgrade --confirm-backup
```

---

## 4. Gemini API Configuration (Phase 4.4)

1. Obtain an API key from Google AI Studio.
2. Add to `.env`:
```env
GEMINI_API_KEY=<your-gemini-api-key>
GEMINI_CHAT_MODEL=gemini-helium
```
Never place `GEMINI_API_KEY` in frontend JavaScript.

---

## 5. Gmail API OAuth 2.0 Configuration (Phase 4.5)

1. In Google Cloud Console, enable **Gmail API**.
2. Create an OAuth 2.0 **Web application** client.
3. Add authorized redirect URI:
   - Local dev: `http://127.0.0.1:5000/api/gmail/oauth/callback`
4. Add to `.env`:
```env
GMAIL_OAUTH_CLIENT_ID=<client-id>
GMAIL_OAUTH_CLIENT_SECRET=<client-secret>
GMAIL_OAUTH_REDIRECT_URI=http://127.0.0.1:5000/api/gmail/oauth/callback
GMAIL_TOKEN_ENCRYPTION_KEY=<generated-fernet-key>
GMAIL_APP_BASE_URL=http://127.0.0.1:5000
```
5. OAuth scopes & consent flow:
   - Default outbound alerts use send-only scope (`https://www.googleapis.com/auth/gmail.send`) via `POST /api/gmail/oauth/start`.
   - Incoming reply polling is opt-in and uses read-only scope (`gmail.readonly`) via `POST /api/gmail/oauth/start-incoming`.
   - After connecting via the dashboard Settings page, tokens are stored encrypted in MySQL `gmail_integrations`.

---

## 6. Firebase Admin SDK, RTDB Rules & FCM (Phases 4.6–4.7)

1. Create a Firebase project and enable **Authentication**, **Realtime Database**, and **Cloud Messaging**.
2. Generate a Service Account JSON key from Firebase Console → Project Settings → Service accounts, and save it outside Git (e.g. `C:\secrets\agent5-firebase-admin.json`).
3. Add to `.env`:
```env
FIREBASE_PROJECT_ID=<your-project-id>
FIREBASE_SERVICE_ACCOUNT_PATH=C:\secrets\agent5-firebase-admin.json
FIREBASE_DATABASE_URL=https://<your-project-id>-default-rtdb.<region>.firebasedatabase.app
FIREBASE_WEB_API_KEY=<web-api-key>
FIREBASE_WEB_AUTH_DOMAIN=<your-project-id>.firebaseapp.com
FIREBASE_WEB_APP_ID=<web-app-id>
FIREBASE_WEB_MESSAGING_SENDER_ID=<sender-id>
FIREBASE_WEB_STORAGE_BUCKET=<your-project-id>.appspot.com
FIREBASE_PRESENCE_TTL_SECONDS=120
FCM_ENABLED=true
```
4. Deploy RTDB security rules from `firebase/database.rules.json`:
```powershell
npm install -g firebase-tools
firebase login
firebase use <your-project-id>
# Copy/link firebase/database.rules.json as configured in firebase.json, or paste into Firebase Console -> Realtime Database -> Rules
firebase deploy --only database
```

---

## 7. Web Push VAPID Key Generation (Phase 4.7)

Generate a VAPID key pair using `py-vapid` (installed with `pywebpush`):
```powershell
vapid --gen
# Or inspect generated public/private keys with Python:
python -c "from py_vapid import Vapid; v=Vapid(); v.generate_keys(); print('PRIVATE=', v.private_pem().decode()); print('PUBLIC=', v.public_key)"
```
Add to `.env`:
```env
VAPID_PUBLIC_KEY=<base64url-public-key>
VAPID_PRIVATE_KEY=<pem-or-base64url-private-key>
VAPID_SUBJECT=mailto:admin@yourdomain.com
PUSH_ENCRYPTION_KEY=<generated-fernet-key>
PUSH_REQUIRE_HTTPS=false
PUSH_APP_BASE_URL=http://127.0.0.1:5000
```
Set `PUSH_REQUIRE_HTTPS=true` in production with TLS.

---

## 8. Start All Required Processes (Separate PowerShell Terminals)

Keep all terminals open and running continuously:

**Terminal 1 — Flask Web Server:**
```powershell
.\.venv\Scripts\Activate.ps1
python run.py
```

**Terminal 2 — Daily Monitoring Scheduler Worker:**
```powershell
.\.venv\Scripts\Activate.ps1
python scheduler_worker.py
```

**Terminal 3 — Monitoring Job Worker:**
```powershell
.\.venv\Scripts\Activate.ps1
python monitoring_worker.py
```

**Terminal 4 — AI Chat Worker:**
```powershell
.\.venv\Scripts\Activate.ps1
python chat_worker.py
```

**Terminal 5 — Notification Worker (Email, Gmail Polling, Web Push & FCM):**
```powershell
.\.venv\Scripts\Activate.ps1
python notification_worker.py
```

---

## 9. Run Automated Tests

```powershell
.\.venv\Scripts\Activate.ps1
python -m unittest tests.database.test_migration_runner tests.services.test_retention_mysql_service tests.services.test_phase4_4_to_4_8
```

---

## 10. Health Checks

Once signed in as an admin user:
- Dashboard overview status map: `GET http://127.0.0.1:5000/api/dashboard/overview`
- Operational health summary: `GET http://127.0.0.1:5000/api/admin/health`
- Gmail readiness: `GET http://127.0.0.1:5000/api/gmail/status`
- Firebase readiness: `GET http://127.0.0.1:5000/api/firebase/status`
- Push/VAPID readiness: `GET http://127.0.0.1:5000/api/push/status`
- Chat monitor summary: `GET http://127.0.0.1:5000/api/chat-monitor/summary`
