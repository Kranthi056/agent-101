#!/usr/bin/env python3
"""Phase 5.4 multi-user & 5-process worker readiness validator.

Checks:
- All 5 independent process entry points exist and compile cleanly.
- All 4 workers expose --once and --status CLI flags.
- Pool sizing bounds are sane for 5 concurrent processes sharing MySQL 8.
- Optionally probes live worker --status output if --live-status is passed with MySQL configured.
"""

from __future__ import annotations

import argparse
import json
import os
import py_compile
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

PROCESSES: tuple[str, ...] = (
    "run.py",
    "scheduler_worker.py",
    "monitoring_worker.py",
    "chat_worker.py",
    "notification_worker.py",
)

WORKERS: tuple[str, ...] = (
    "scheduler_worker.py",
    "monitoring_worker.py",
    "chat_worker.py",
    "notification_worker.py",
)


def _int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def validate_multiprocess(*, live_status: bool = False) -> tuple[dict[str, Any], int]:
    proc_checks: list[dict[str, Any]] = []
    failures: list[str] = []

    for name in PROCESSES:
        path = REPO_ROOT / name
        if not path.is_file():
            proc_checks.append({"file": name, "status": "FAIL", "reason": "Missing file"})
            failures.append(f"Missing {name}")
            continue
        try:
            py_compile.compile(str(path), doraise=True)
            compiled = True
        except py_compile.PyCompileError as exc:
            compiled = False
            failures.append(f"Compile error in {name}: {exc}")
        text = path.read_text(encoding="utf-8", errors="replace")
        is_worker = name in WORKERS
        has_once = ("--once" in text) if is_worker else None
        has_status = ("--status" in text) if is_worker else None
        if is_worker and not (has_once and has_status):
            failures.append(f"{name} missing --once or --status flag")
        entry: dict[str, Any] = {
            "file": name,
            "compiled": compiled,
            "is_worker": is_worker,
            "supports_once": has_once,
            "supports_status": has_status,
            "status": "PASS" if compiled and (not is_worker or (has_once and has_status)) else "FAIL",
        }
        proc_checks.append(entry)

    # Pool sizing check for 5 concurrent processes (web + 4 workers)
    pool_size = _int_env("MYSQL_POOL_SIZE", 5)
    pool_overflow = _int_env("MYSQL_POOL_MAX_OVERFLOW", 5)
    max_per_proc = pool_size + pool_overflow
    gunicorn_workers = 2  # recommended baseline from Phase 5.6
    estimated_total_max = (gunicorn_workers + len(WORKERS)) * max_per_proc
    pool_plan = {
        "pool_size_per_process": pool_size,
        "max_overflow_per_process": pool_overflow,
        "max_connections_per_process": max_per_proc,
        "assumed_web_workers": gunicorn_workers,
        "background_worker_processes": len(WORKERS),
        "estimated_max_mysql_connections": estimated_total_max,
        "within_default_mysql_151_limit": estimated_total_max <= 140,
    }
    if not pool_plan["within_default_mysql_151_limit"]:
        failures.append(
            f"Estimated max connections ({estimated_total_max}) approaches MySQL default max_connections=151; reduce pool sizes or raise max_connections."
        )

    live_worker_results: list[dict[str, Any]] = []
    live_blocked = False
    if live_status:
        backend = (os.environ.get("DATABASE_BACKEND") or os.environ.get("DB_BACKEND") or "").strip().lower()
        if backend != "mysql":
            live_blocked = True
            for w in WORKERS:
                live_worker_results.append({"worker": w, "status": "BLOCKED", "reason": "DATABASE_BACKEND != mysql"})
        else:
            for w in WORKERS:
                proc = subprocess.run(
                    [sys.executable, str(REPO_ROOT / w), "--status"],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                ok = proc.returncode == 0
                if not ok:
                    failures.append(f"{w} --status exited {proc.returncode}")
                live_worker_results.append(
                    {
                        "worker": w,
                        "status": "PASS" if ok else "FAIL",
                        "exit_code": proc.returncode,
                        "stdout_preview": (proc.stdout or "")[:300],
                        "stderr_preview": (proc.stderr or "")[:200],
                    }
                )

    if failures:
        status, code = "FAIL", 1
    elif live_blocked:
        status, code = "BLOCKED", 2
    else:
        status, code = "PASS", 0

    return (
        {
            "check": "phase_5_4_multiprocess_readiness",
            "status": status,
            "processes": proc_checks,
            "pool_sizing": pool_plan,
            "live_worker_status": live_worker_results if live_status else "NOT_RUN (pass --live-status on live MySQL 8)",
            "failures": failures,
        },
        code,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 5.4 multi-user & 5-process worker readiness validator.")
    parser.add_argument("--live-status", action="store_true", help="Invoke --status on all 4 workers (requires live MySQL 8).")
    args = parser.parse_args()
    report, code = validate_multiprocess(live_status=args.live_status)
    print(json.dumps(report, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
