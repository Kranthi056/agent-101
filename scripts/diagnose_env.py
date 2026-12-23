#!/usr/bin/env python3
"""Phase 5.1 non-destructive environment diagnostic script.

Rules:
- Pure Python standard library only (runs even when requirements.txt is not installed).
- NEVER prints secret values, passwords, tokens, API keys, or connection strings containing secrets.
- Non-destructive: performs read-only inspections only (no DB writes, no migrations, no network calls).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_MIGRATION_CHECKSUMS: dict[str, str] = {
    "001_initial_schema.sql": "c2700a55211c797b936a068d7b1f05b7fd898c34f4f6c10bbc18e760e39d9d9e",
    "002_authentication_schema.sql": "6e325c8f495b3d31a1d2cc9a2643b9b247c5f01378b6589b5f0a8e73cbc5963e",
    "003_operational_schema.sql": "0d3f26bb10d58dc487a9d4790b4a352756b2018bd04ad6185aac9472d734b4f6",
    "004_auth_otp_schema.sql": "c5fdfd9f483162502c13fafe7044887298e97e9083fa4dcbfe7001562f649c62",
    "005_asset_workbook_concurrency.sql": "411652b665131a1babf175e8a7853f09306a20a2229de0b65852b968d747f203",
    "006_monitoring_jobs_schema.sql": "97c5d699be98935e073482f28beed227a004834d53e5f5187ff89333f89c09c9",
    "007_phase4_4_to_4_8_schema.sql": "4658df970e5ca8740e9d5a716f5208fe29de4a55afda9515b659fb84fa4597ed",
}

PROCESS_FILES: tuple[str, ...] = (
    "run.py",
    "scheduler_worker.py",
    "monitoring_worker.py",
    "chat_worker.py",
    "notification_worker.py",
)

WORKER_FILES: tuple[str, ...] = (
    "scheduler_worker.py",
    "monitoring_worker.py",
    "chat_worker.py",
    "notification_worker.py",
)

SECRET_ENV_KEYS: frozenset[str] = frozenset(
    {
        "MYSQL_PASSWORD",
        "SECRET_KEY",
        "OTP_HMAC_SECRET",
        "SETUP_TOKEN",
        "ADMIN_PASSWORD",
        "GEMINI_API_KEY",
        "GMAIL_OAUTH_CLIENT_SECRET",
        "GMAIL_TOKEN_ENCRYPTION_KEY",
        "PUSH_ENCRYPTION_KEY",
        "VAPID_PRIVATE_KEY",
        "DATABASE_URL",
        "SQLALCHEMY_DATABASE_URI",
    }
)

ENV_GROUPS: dict[str, tuple[str, ...]] = {
    "core": (
        "DATABASE_BACKEND",
        "DB_BACKEND",
        "SECRET_KEY",
        "OTP_HMAC_SECRET",
        "ALLOW_LEGACY_SHA256_VERIFY",
        "SESSION_COOKIE_SECURE",
        "RETENTION_DAYS",
        "DISPLAY_TIMEZONE",
        "STORAGE_DIR",
    ),
    "mysql": (
        "MYSQL_HOST",
        "MYSQL_PORT",
        "MYSQL_DATABASE",
        "MYSQL_USER",
        "MYSQL_PASSWORD",
        "MYSQL_CHARSET",
        "MYSQL_AUTH_EXTENSIONS_ENABLED",
        "MYSQL_POOL_SIZE",
        "MYSQL_POOL_MAX_OVERFLOW",
        "MYSQL_POOL_TIMEOUT",
        "MYSQL_POOL_RECYCLE",
    ),
    "gemini": (
        "GEMINI_API_KEY",
        "GEMINI_CHAT_MODEL",
        "GEMINI_CHAT_TIMEOUT_SECONDS",
    ),
    "gmail": (
        "GMAIL_OAUTH_CLIENT_ID",
        "GMAIL_OAUTH_CLIENT_SECRET",
        "GMAIL_OAUTH_REDIRECT_URI",
        "GMAIL_TOKEN_ENCRYPTION_KEY",
        "GMAIL_APP_BASE_URL",
    ),
    "firebase": (
        "FIREBASE_PROJECT_ID",
        "FIREBASE_DATABASE_URL",
        "FIREBASE_SERVICE_ACCOUNT_PATH",
        "FIREBASE_WEB_API_KEY",
        "FIREBASE_WEB_AUTH_DOMAIN",
        "FIREBASE_WEB_APP_ID",
        "FIREBASE_WEB_MESSAGING_SENDER_ID",
        "FCM_ENABLED",
    ),
    "web_push": (
        "VAPID_PUBLIC_KEY",
        "VAPID_PRIVATE_KEY",
        "VAPID_SUBJECT",
        "PUSH_ENCRYPTION_KEY",
        "PUSH_APP_BASE_URL",
        "PUSH_REQUIRE_HTTPS",
    ),
}

# Packages checked via importlib.metadata (optional packages listed separately)
OPTIONAL_PACKAGES: tuple[str, ...] = ("firebase-admin",)

_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)")
_NON_SECRET_SAFE_VALUES: frozenset[str] = frozenset(
    {
        "DATABASE_BACKEND",
        "DB_BACKEND",
        "MYSQL_CHARSET",
        "MYSQL_AUTH_EXTENSIONS_ENABLED",
        "FCM_ENABLED",
        "ALLOW_LEGACY_SHA256_VERIFY",
        "SESSION_COOKIE_SECURE",
        "PUSH_REQUIRE_HTTPS",
        "DISPLAY_TIMEZONE",
        "RETENTION_DAYS",
        "GEMINI_CHAT_MODEL",
    }
)


def parse_env_file(env_path: Path) -> dict[str, str]:
    """Read key=value pairs from .env without modifying os.environ or executing shell code."""
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def effective_env(file_env: dict[str, str]) -> dict[str, str]:
    merged = dict(file_env)
    for k, v in os.environ.items():
        if v is not None:
            merged[k] = v
    return merged


def redact_env_status(key: str, raw_val: str | None) -> dict[str, Any]:
    """Return non-secret status metadata for an environment variable."""
    if raw_val is None:
        return {"status": "MISSING"}
    stripped = raw_val.strip()
    if not stripped:
        return {"status": "EMPTY"}
    if key in SECRET_ENV_KEYS:
        return {"status": "SET", "redacted": True, "length_ok": len(stripped) >= 12}
    if key in _NON_SECRET_SAFE_VALUES:
        return {"status": "SET", "value": stripped}
    return {"status": "SET", "redacted": False}


def check_packages(req_path: Path) -> dict[str, Any]:
    required: list[dict[str, Any]] = []
    missing: list[str] = []
    if req_path.is_file():
        for line in req_path.read_text(encoding="utf-8", errors="replace").splitlines():
            clean = line.strip()
            if not clean or clean.startswith("#"):
                continue
            m = _REQ_NAME_RE.match(clean)
            if not m:
                continue
            pkg = m.group(1)
            try:
                ver = importlib.metadata.version(pkg)
                required.append({"package": pkg, "installed": True, "version": ver})
            except importlib.metadata.PackageNotFoundError:
                required.append({"package": pkg, "installed": False, "version": None})
                missing.append(pkg)
    optional: list[dict[str, Any]] = []
    for pkg in OPTIONAL_PACKAGES:
        try:
            ver = importlib.metadata.version(pkg)
            optional.append({"package": pkg, "installed": True, "version": ver})
        except importlib.metadata.PackageNotFoundError:
            optional.append({"package": pkg, "installed": False, "version": None})
    return {
        "requirements_file_present": req_path.is_file(),
        "total_required": len(required),
        "installed_count": len(required) - len(missing),
        "missing_required": missing,
        "required": required,
        "optional": optional,
    }


def check_migrations(migrations_dir: Path) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    all_ok = True
    for filename, expected_sha in EXPECTED_MIGRATION_CHECKSUMS.items():
        path = migrations_dir / filename
        if not path.is_file():
            results.append({"file": filename, "status": "MISSING", "expected_sha256": expected_sha, "actual_sha256": None})
            all_ok = False
            continue
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        matched = actual == expected_sha
        if not matched:
            all_ok = False
        results.append(
            {
                "file": filename,
                "status": "PASS" if matched else "CHECKSUM_MISMATCH",
                "expected_sha256": expected_sha,
                "actual_sha256": actual,
            }
        )
    return {"all_ok": all_ok, "expected_count": len(EXPECTED_MIGRATION_CHECKSUMS), "files": results}


def check_processes_and_workers(root: Path) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    all_ok = True
    for name in PROCESS_FILES:
        path = root / name
        exists = path.is_file()
        has_once = False
        has_status = False
        if exists and name in WORKER_FILES:
            text = path.read_text(encoding="utf-8", errors="replace")
            has_once = "--once" in text
            has_status = "--status" in text
            if not (has_once and has_status):
                all_ok = False
        if not exists:
            all_ok = False
        entries.append(
            {
                "file": name,
                "exists": exists,
                "is_worker": name in WORKER_FILES,
                "supports_once_flag": has_once if name in WORKER_FILES else None,
                "supports_status_flag": has_status if name in WORKER_FILES else None,
            }
        )
    return {"all_ok": all_ok, "processes": entries}


def check_directories(root: Path, env_map: dict[str, str]) -> dict[str, Any]:
    dirs = ("app", "database", "database/migrations", "docs", "scripts", "tests")
    dir_status: dict[str, dict[str, Any]] = {}
    for rel in dirs:
        p = root / rel
        dir_status[rel] = {"exists": p.is_dir(), "readable": os.access(p, os.R_OK) if p.exists() else False}
    storage_dir_raw = env_map.get("STORAGE_DIR", "").strip()
    storage_path = Path(storage_dir_raw) if storage_dir_raw else (root / "storage")
    dir_status["storage"] = {
        "exists": storage_path.is_dir(),
        "writable": os.access(storage_path, os.W_OK) if storage_path.exists() else False,
    }
    return dir_status


def run_diagnostics(root: Path = REPO_ROOT) -> tuple[dict[str, Any], int]:
    env_path = root / ".env"
    file_env = parse_env_file(env_path)
    merged = effective_env(file_env)

    py_ok = sys.version_info >= (3, 10)
    pkg_report = check_packages(root / "requirements.txt")
    mig_report = check_migrations(root / "database" / "migrations")
    proc_report = check_processes_and_workers(root)
    dir_report = check_directories(root, merged)

    backend = (merged.get("DATABASE_BACKEND") or merged.get("DB_BACKEND") or "sqlite").strip().lower()
    backend_valid = backend in {"sqlite", "mysql"}

    env_report: dict[str, dict[str, Any]] = {}
    for group, keys in ENV_GROUPS.items():
        env_report[group] = {k: redact_env_status(k, merged.get(k)) for k in keys}

    blockers: list[str] = []
    if not py_ok:
        blockers.append(f"Python >= 3.10 required; found {sys.version.split()[0]}")
    if pkg_report["missing_required"]:
        blockers.append(f"Missing {len(pkg_report['missing_required'])} package(s) from requirements.txt")
    if not mig_report["all_ok"]:
        blockers.append("One or more migration files 001-007 missing or checksum mismatch")
    if not proc_report["all_ok"]:
        blockers.append("One or more process/worker entry points missing or missing --once/--status flags")
    if not backend_valid:
        blockers.append(f"Invalid DATABASE_BACKEND value: {backend!r} (expected 'sqlite' or 'mysql')")
    if backend == "mysql":
        for req_k in ("MYSQL_HOST", "MYSQL_DATABASE", "MYSQL_USER", "MYSQL_PASSWORD"):
            if not (merged.get(req_k) or "").strip():
                blockers.append(f"DATABASE_BACKEND=mysql requires {req_k}")

    # Report readiness honestly
    overall_status = "PASS" if not blockers else "BLOCKED"
    exit_code = 0 if not blockers else 2

    # Separate secret-safety check note: this report never contains secret values
    report = {
        "check": "phase_5_1_environment_diagnostics",
        "overall_status": overall_status,
        "secrets_redacted": True,
        "python": {
            "version": sys.version.split()[0],
            "executable": sys.executable,
            "meets_minimum_3_10": py_ok,
            "platform": platform.system(),
            "architecture": platform.machine(),
        },
        "env_file_present": env_path.is_file(),
        "env_example_present": (root / ".env.example").is_file(),
        "configured_backend": backend,
        "backend_valid": backend_valid,
        "packages": pkg_report,
        "migrations": mig_report,
        "processes": proc_report,
        "directories": dir_report,
        "env_keys": env_report,
        "blockers": blockers,
    }
    return report, exit_code


def _print_text(report: dict[str, Any]) -> None:
    print(f"Environment Diagnostic Status: {report['overall_status']}")
    print(f"Python: {report['python']['version']} ({report['python']['platform']} {report['python']['architecture']})")
    print(f"Backend: {report['configured_backend']} (valid={report['backend_valid']})")
    print(f".env present: {report['env_file_present']} | .env.example present: {report['env_example_present']}")
    pkgs = report["packages"]
    print(f"Packages installed: {pkgs['installed_count']}/{pkgs['total_required']}")
    if pkgs["missing_required"]:
        print("Missing required packages:", ", ".join(pkgs["missing_required"]))
    opt_missing = [p["package"] for p in pkgs["optional"] if not p["installed"]]
    if opt_missing:
        print("Optional packages not installed:", ", ".join(opt_missing))
    print(f"Migrations 001-007 integrity OK: {report['migrations']['all_ok']}")
    print(f"Process/worker files OK: {report['processes']['all_ok']}")
    if report["blockers"]:
        print("Blockers:")
        for b in report["blockers"]:
            print(f"  - {b}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Non-destructive Phase 5.1 environment diagnostic (secrets redacted).")
    parser.add_argument("--text", action="store_true", help="Print concise human-readable text instead of JSON.")
    args = parser.parse_args()
    report, code = run_diagnostics()
    if args.text:
        _print_text(report)
    else:
        print(json.dumps(report, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
