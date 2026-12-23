#!/usr/bin/env python3
"""Phase 5.3 external integration readiness & opt-in live validator.

Rules:
- Never simulates success when credentials are missing (reports NOT_CONFIGURED / BLOCKED).
- Never prints API keys, OAuth client secrets, encryption keys, or VAPID private keys.
- Performs NO external network calls unless explicit opt-in flags (--live-gemini / --live-firebase) are passed.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_env_map() -> dict[str, str]:
    merged: dict[str, str] = {}
    env_file = REPO_ROOT / ".env"
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
                v = v[1:-1]
            if k:
                merged[k] = v
    for k, v in os.environ.items():
        if v is not None:
            merged[k] = v
    return merged


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ModuleNotFoundError, ValueError):
        return False


def _is_set(env: dict[str, str], key: str) -> bool:
    return bool((env.get(key) or "").strip())


def _is_valid_firebase_db_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (
        host.endswith(".firebaseio.com") or host.endswith(".firebasedatabase.app")
    )


def _check_gemini(env: dict[str, str], *, live: bool) -> dict[str, Any]:
    api_key_set = _is_set(env, "GEMINI_API_KEY")
    model = (env.get("GEMINI_CHAT_MODEL") or "gemini-helium").strip()
    if not api_key_set:
        return {
            "provider": "gemini",
            "status": "NOT_CONFIGURED",
            "live_tested": False,
            "sdk_required": False,
            "notes": "GEMINI_API_KEY is missing. gemini_chat_service.py uses Python stdlib urllib.request (store=false).",
        }
    result: dict[str, Any] = {
        "provider": "gemini",
        "status": "CONFIGURED",
        "live_tested": False,
        "sdk_required": False,
        "model": model,
    }
    if live:
        try:
            from app.services.gemini_chat_service import call_gemini_interaction

            resp = call_gemini_interaction(
                api_key=env["GEMINI_API_KEY"],
                system_instruction="Reply strictly with OK.",
                turns=[{"role": "user", "content": [{"type": "text", "text": "ping"}]}],
                model=model,
                timeout_seconds=float(env.get("GEMINI_CHAT_TIMEOUT_SECONDS") or 20),
            )
            result["live_tested"] = True
            result["status"] = "PASS" if resp.get("text") else "FAIL"
            result["interaction_id_present"] = bool(resp.get("interaction_id"))
        except Exception as exc:
            result["live_tested"] = True
            result["status"] = "FAIL"
            result["error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
    return result


def _check_gmail(env: dict[str, str]) -> dict[str, Any]:
    required = (
        "GMAIL_OAUTH_CLIENT_ID",
        "GMAIL_OAUTH_CLIENT_SECRET",
        "GMAIL_OAUTH_REDIRECT_URI",
        "GMAIL_TOKEN_ENCRYPTION_KEY",
    )
    missing = [k for k in required if not _is_set(env, k)]
    packages = {
        "google_auth": _has_module("google.auth"),
        "google_auth_oauthlib": _has_module("google_auth_oauthlib"),
        "googleapiclient": _has_module("googleapiclient"),
        "cryptography": _has_module("cryptography"),
    }
    missing_pkgs = [k for k, ok in packages.items() if not ok]
    if missing:
        status = "NOT_CONFIGURED"
    elif missing_pkgs:
        status = "BLOCKED"
    else:
        status = "CONFIGURED"
    return {
        "provider": "gmail_oauth",
        "status": status,
        "live_tested": False,
        "missing_env_keys": missing,
        "missing_packages": missing_pkgs,
        "notes": "Live OAuth send/receive requires interactive Google OAuth consent in browser on local/staging.",
    }


def _check_firebase(env: dict[str, str], *, live: bool) -> dict[str, Any]:
    project_set = _is_set(env, "FIREBASE_PROJECT_ID")
    sa_path = (env.get("FIREBASE_SERVICE_ACCOUNT_PATH") or "").strip()
    sa_exists = bool(sa_path and os.path.isfile(sa_path))
    db_url = (env.get("FIREBASE_DATABASE_URL") or "").strip()
    db_url_ok = _is_valid_firebase_db_url(db_url)
    has_sdk = _has_module("firebase_admin")

    missing: list[str] = []
    if not project_set:
        missing.append("FIREBASE_PROJECT_ID")
    if not sa_exists:
        missing.append("FIREBASE_SERVICE_ACCOUNT_PATH (existing JSON file)")
    if not db_url_ok:
        missing.append("FIREBASE_DATABASE_URL (valid https *.firebaseio.com or *.firebasedatabase.app)")

    if missing:
        return {
            "provider": "firebase_admin_rtdb",
            "status": "NOT_CONFIGURED",
            "live_tested": False,
            "firebase_admin_installed": has_sdk,
            "missing": missing,
            "notes": "Optional package: pip install firebase-admin.",
        }
    if not has_sdk:
        return {
            "provider": "firebase_admin_rtdb",
            "status": "BLOCKED",
            "live_tested": False,
            "firebase_admin_installed": False,
            "notes": "Config present, but firebase-admin is not installed. Run: pip install firebase-admin",
        }
    out: dict[str, Any] = {
        "provider": "firebase_admin_rtdb",
        "status": "CONFIGURED",
        "live_tested": False,
        "firebase_admin_installed": True,
        "web_sdk_ready": all(
            _is_set(env, k) for k in ("FIREBASE_WEB_API_KEY", "FIREBASE_WEB_AUTH_DOMAIN", "FIREBASE_WEB_APP_ID")
        ),
    }
    if live:
        try:
            import firebase_admin  # type: ignore
            from firebase_admin import credentials, db  # type: ignore

            app_name = "phase5_probe"
            try:
                fb_app = firebase_admin.get_app(app_name)
            except ValueError:
                cred = credentials.Certificate(sa_path)
                fb_app = firebase_admin.initialize_app(cred, {"databaseURL": db_url}, name=app_name)
            ref = db.reference("/__phase5_health_check_nonexistent__", app=fb_app)
            _ = ref.get()
            out["live_tested"] = True
            out["status"] = "PASS"
        except Exception as exc:
            out["live_tested"] = True
            out["status"] = "FAIL"
            out["error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
    return out


def _check_fcm(env: dict[str, str]) -> dict[str, Any]:
    enabled = (env.get("FCM_ENABLED") or "false").strip().lower() == "true"
    has_sender = _is_set(env, "FIREBASE_WEB_MESSAGING_SENDER_ID")
    has_sa = bool((env.get("FIREBASE_SERVICE_ACCOUNT_PATH") or "").strip() and os.path.isfile(env.get("FIREBASE_SERVICE_ACCOUNT_PATH", "")))
    has_sdk = _has_module("firebase_admin")
    if not enabled or not has_sender or not has_sa:
        status = "NOT_CONFIGURED"
    elif not has_sdk:
        status = "BLOCKED"
    else:
        status = "CONFIGURED"
    return {
        "provider": "fcm",
        "status": status,
        "live_tested": False,
        "fcm_enabled_flag": enabled,
        "messaging_sender_id_set": has_sender,
        "service_account_present": has_sa,
        "firebase_admin_installed": has_sdk,
    }


def _check_web_push(env: dict[str, str]) -> dict[str, Any]:
    required = ("VAPID_PUBLIC_KEY", "VAPID_PRIVATE_KEY", "VAPID_SUBJECT", "PUSH_ENCRYPTION_KEY")
    missing = [k for k in required if not _is_set(env, k)]
    has_pkg = _has_module("pywebpush")
    has_crypto = _has_module("cryptography")
    if missing:
        status = "NOT_CONFIGURED"
    elif not (has_pkg and has_crypto):
        status = "BLOCKED"
    else:
        status = "CONFIGURED"
    return {
        "provider": "web_push_vapid",
        "status": status,
        "live_tested": False,
        "missing_env_keys": missing,
        "pywebpush_installed": has_pkg,
        "cryptography_installed": has_crypto,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 5.3 external integration readiness validator (no secrets printed).")
    parser.add_argument("--live-gemini", action="store_true", help="Send a minimal live ping to Gemini Interactions API.")
    parser.add_argument("--live-firebase", action="store_true", help="Perform a read-only live probe against Firebase RTDB.")
    args = parser.parse_args()

    env = _load_env_map()
    providers = [
        _check_gemini(env, live=args.live_gemini),
        _check_gmail(env),
        _check_firebase(env, live=args.live_firebase),
        _check_fcm(env),
        _check_web_push(env),
    ]
    any_fail = any(p["status"] == "FAIL" for p in providers)
    all_ready_or_pass = all(p["status"] in {"CONFIGURED", "PASS"} for p in providers)
    overall = "FAIL" if any_fail else ("CONFIGURED" if all_ready_or_pass else "NOT_CONFIGURED")
    report = {
        "check": "phase_5_3_external_integrations",
        "overall_status": overall,
        "secrets_redacted": True,
        "simulated_success_used": False,
        "providers": providers,
    }
    print(json.dumps(report, indent=2))
    return 1 if any_fail else (0 if all_ready_or_pass else 2)


if __name__ == "__main__":
    raise SystemExit(main())
