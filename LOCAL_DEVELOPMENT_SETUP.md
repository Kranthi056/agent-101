# Local Development Setup

This guide covers running the **Website, SSL & Domain Renewal Intelligence Agent** locally on Windows (PowerShell) or Linux/macOS (Bash) with either the preserved **SQLite** compatibility backend or the **MySQL 8 (PyMySQL + DBUtils)** backend.

> **Security:** Never commit `.env`, API keys, OAuth client secrets, service account JSON files, or real passwords.

## 1. Python Environment

### Windows (PowerShell)
```powershell
python --version   # Expect 3.11+
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

### Linux / macOS (Bash)
```bash
python3 --version  # Expect 3.11+
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install --upgrade pip
pip install -r requirements.txt
```

## 2. Configure `.env`

Copy `.env.example` to `.env`:

- **Windows (PowerShell):** `Copy-Item .env.example .env`
- **Linux / macOS (Bash):** `cp .env.example .env`

Generate a strong `SECRET_KEY`:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Choose your backend:

- **MySQL 8 (Phase 3.1 target):**
  - `DATABASE_BACKEND=mysql`
  - Clear `SQLALCHEMY_DATABASE_URI` and `DATABASE_URL` (must not point to `sqlite:`).
  - Fill `MYSQL_HOST`, `MYSQL_PORT`, `MYSQL_DATABASE`, `MYSQL_USER`, `MYSQL_PASSWORD`.
  - Keep `MYSQL_AUTH_EXTENSIONS_ENABLED=false` until migration `004_auth_otp_schema.sql` is applied.
  - Follow [`MYSQL_SETUP.md`](./MYSQL_SETUP.md) for creating the database and running migrations.
- **SQLite (legacy compatibility):**
  - `DATABASE_BACKEND=sqlite`
  - `SQLALCHEMY_DATABASE_URI=sqlite:///storage/database/renewal_agent.db`

## 3. Initialize Database & Bootstrap Admin

### MySQL Mode
```bash
python -m database.migration_runner plan
python -m database.migration_runner status
python -m database.migration_runner upgrade --confirm-backup
flask --app run:app create-admin
```

### SQLite Legacy Mode
```bash
flask --app run:app init-db
flask --app run:app create-admin
```

## 4. Run the Application

```bash
python run.py
```

By default the app binds to `FLASK_HOST` / `FLASK_PORT` (check `.env`). Use `flask --app run:app purge-expired` to run a manual 10-day retention purge against the configured backend.

## 5. Run Tests

With `requirements.txt` installed inside `.venv`:

```bash
python -m unittest discover -s tests/database -v
python -m unittest discover -s tests/repositories -v
python -m unittest discover -s tests/services -v
```

> **Note:** In minimal environments lacking `python-dotenv`, `PyMySQL`, or `DBUtils`, direct `unittest discover -s tests/database` will fail with `ModuleNotFoundError: No module named 'dotenv'` when `app/__init__.py` is imported. Always install `requirements.txt` before running tests directly.

## 6. External Integrations

See [`EXTERNAL_SERVICE_CONFIGURATION.md`](./EXTERNAL_SERVICE_CONFIGURATION.md) for configuring Gmail OAuth 2.0, Firebase Admin SDK / RTDB, Gemini API, and Web Push VAPID keys.
