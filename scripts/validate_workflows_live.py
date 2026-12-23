#!/usr/bin/env python3
"""Phase 5.2 guarded live workflow validator for local/staging MySQL 8.

Safety rules:
- Refuses to execute mutating workflow checks unless BOTH:
  1. --confirm-test-db is passed explicitly, AND
  2. --base-url points to a local/staging URL (or --allow-remote-staging is set).
- Never invents simulated PASS results: exits 2 (BLOCKED) if dependencies,
  MySQL 8, or target server are unavailable.
- Never prints passwords, OTPs, session cookies, or tokens.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

WORKFLOW_CATALOG: tuple[dict[str, str], ...] = (
    {"id": "WF-01", "name": "First Admin Bootstrap", "route": "POST /setup | flask bootstrap-admin"},
    {"id": "WF-02", "name": "Admin Login & Session Cookie", "route": "POST /login"},
    {"id": "WF-03", "name": "User Registration", "route": "POST /api/auth/register"},
    {"id": "WF-04", "name": "Email 6-Digit OTP Verification", "route": "POST /api/auth/otp/request & /verify"},
    {"id": "WF-05", "name": "Admin User Approval & Deactivation", "route": "POST /api/admin/users/<id>/approve|deactivate"},
    {"id": "WF-06", "name": "Workbook Upload & Security Check", "route": "POST /api/workbooks/upload"},
    {"id": "WF-07", "name": "Workbook Preview & Validation", "route": "GET /preview, POST /validate"},
    {"id": "WF-08", "name": "Workbook Import (Contract Preserved)", "route": "POST /api/workbooks/<id>/import"},
    {"id": "WF-09", "name": "Workbook Export (Original Sheet/Cols)", "route": "GET /api/workbooks/active/export"},
    {"id": "WF-10", "name": "Workbook Replace & Merge Preview/Apply", "route": "POST /replace & /merge"},
    {"id": "WF-11", "name": "Custom Field Create & Update", "route": "GET/POST/PATCH /api/custom-fields"},
    {"id": "WF-12", "name": "Asset Listing, Detail & Scope Filter", "route": "GET /api/assets & /api/assets/<code>"},
    {"id": "WF-13", "name": "Authorised Contact CRUD & Verification", "route": "POST/PATCH /api/contacts & /verify/*"},
    {"id": "WF-14", "name": "Contact-to-Asset Scope Assignment", "route": "POST /api/contacts/<id>/assets"},
    {"id": "WF-15", "name": "Domain Renewal Pending -> Approve/Reject/Cancel", "route": "/api/domain-renewals/*"},
    {"id": "WF-16", "name": "SSL Monitoring Independent Status View", "route": "GET /api/ssl"},
    {"id": "WF-17", "name": "Domain Expiry & Availability Overview", "route": "GET /api/domains & /api/dashboard/overview"},
    {"id": "WF-18", "name": "Pending Verification & Renewal Agent Read", "route": "GET /api/pending & /api/renewal-agent/cases"},
    {"id": "WF-19", "name": "AI Chat & Notifications Scoped History", "route": "POST /api/chat & GET /api/notifications"},
    {"id": "WF-20", "name": "Cross-User Isolation & Unauthorized API Guard", "route": "GET /api/assets, /api/audit, /api/admin/health"},
)


def _is_local_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def _http_probe(url: str, timeout: float = 5.0) -> tuple[int | None, str]:
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), "ok"
    except urllib.error.HTTPError as exc:
        return int(exc.code), f"http_{exc.code}"
    except Exception as exc:
        return None, str(exc)[:160]


def run_probe(base_url: str, *, confirm_test_db: bool, allow_remote_staging: bool) -> tuple[dict[str, Any], int]:
    results: list[dict[str, Any]] = []
    if not confirm_test_db:
        return (
            {
                "check": "phase_5_2_workflow_validation",
                "status": "BLOCKED",
                "reason": "Safety gate: pass --confirm-test-db only against a dedicated non-production test database.",
                "workflow_count": len(WORKFLOW_CATALOG),
            },
            2,
        )
    if not _is_local_url(base_url) and not allow_remote_staging:
        return (
            {
                "check": "phase_5_2_workflow_validation",
                "status": "BLOCKED",
                "reason": f"Refusing non-local URL {base_url!r} without --allow-remote-staging.",
                "workflow_count": len(WORKFLOW_CATALOG),
            },
            2,
        )

    # Probe server reachability and unauthenticated route guards (non-destructive)
    health_url = f"{base_url.rstrip('/')}/health"
    health_code, health_note = _http_probe(health_url)
    if health_code is None:
        return (
            {
                "check": "phase_5_2_workflow_validation",
                "status": "BLOCKED",
                "reason": f"Target Flask server unreachable at {health_url}: {health_note}",
                "workflow_count": len(WORKFLOW_CATALOG),
                "workflows": [
                    {**wf, "status": "BLOCKED", "detail": "Flask server not running"} for wf in WORKFLOW_CATALOG
                ],
            },
            2,
        )

    # Verify unauthorized API calls are rejected (WF-20 unauthenticated half)
    unauth_guards: list[dict[str, Any]] = []
    for path in ("/api/assets", "/api/dashboard/overview", "/api/admin/health", "/api/audit", "/api/workbooks/status"):
        code, note = _http_probe(f"{base_url.rstrip('/')}{path}")
        protected = code in {401, 403, 302}
        unauth_guards.append({"path": path, "http_status": code, "protected": protected, "note": note})

    all_guards_ok = all(g["protected"] for g in unauth_guards)
    for wf in WORKFLOW_CATALOG:
        if wf["id"] == "WF-20":
            results.append(
                {
                    **wf,
                    "status": "PASS" if all_guards_ok else "FAIL",
                    "detail": f"Unauthenticated guard probe passed={all_guards_ok}; run authenticated cross-user checks with test accounts.",
                }
            )
        else:
            results.append(
                {
                    **wf,
                    "status": "BLOCKED",
                    "detail": "Requires interactive/test-account credentials on live local/staging MySQL 8 (see docs/PHASE_5_2_WORKFLOW_VALIDATION.md).",
                }
            )

    status = "FAIL" if not all_guards_ok else "BLOCKED"
    exit_code = 1 if not all_guards_ok else 2
    return (
        {
            "check": "phase_5_2_workflow_validation",
            "status": status,
            "target_base_url": base_url,
            "health_status": health_code,
            "unauthenticated_guards": unauth_guards,
            "workflows": results,
            "note": "Authenticated mutating journeys WF-01..WF-19 require dedicated non-prod test accounts and follow docs/PHASE_5_2_WORKFLOW_VALIDATION.md.",
        },
        exit_code,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 5.2 guarded live workflow probe.")
    parser.add_argument("--base-url", default=os.environ.get("APP_BASE_URL", "http://127.0.0.1:5000"))
    parser.add_argument("--confirm-test-db", action="store_true", help="Confirm target uses a disposable local/staging test DB.")
    parser.add_argument("--allow-remote-staging", action="store_true", help="Allow targeting a remote staging URL.")
    parser.add_argument("--list", action="store_true", help="List the 20 workflow checks without connecting.")
    args = parser.parse_args()

    if args.list:
        print(json.dumps({"workflow_count": len(WORKFLOW_CATALOG), "workflows": list(WORKFLOW_CATALOG)}, indent=2))
        return 0

    report, code = run_probe(
        args.base_url,
        confirm_test_db=args.confirm_test_db,
        allow_remote_staging=args.allow_remote_staging,
    )
    print(json.dumps(report, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
