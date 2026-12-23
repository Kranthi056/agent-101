"""Standalone Phase 4.1-4.3 MySQL background monitoring worker.

Run explicitly as a dedicated background process — NEVER inside Flask web requests:

    python monitoring_worker.py           # continuous worker loop
    python monitoring_worker.py --once    # claim & execute at most one job and exit
    python monitoring_worker.py --status  # print database health & queue counts JSON

Responsibilities:
1. Validate MySQL configuration (zero automatic fallback to SQLite).
2. Verify database health (`mysql_connected` / `migrations_completed`).
3. Atomically claim eligible jobs via `SELECT ... FOR UPDATE SKIP LOCKED`.
4. Dispatch strictly registered job types (`DOMAIN_CHECK`, `SSL_CHECK`, `WEBSITE_CHECK`).
5. Execute within bounded timeout, handle retries/leases safely, and reconnect on recoverable DB failures.
6. Handle SIGTERM and SIGINT gracefully.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import socket
import sys
import threading
import uuid

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("monitoring_worker")


def _build_worker_id() -> str:
    host = socket.gethostname()[:32]
    return f"mon-{host}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


def _worker_app_config() -> dict:
    from app.config import BaseConfig

    return {
        "SSL_READER_PORT": BaseConfig.SSL_READER_PORT,
        "SSL_READER_CONNECT_TIMEOUT_SECONDS": BaseConfig.SSL_READER_CONNECT_TIMEOUT_SECONDS,
        "SSL_READER_ALLOW_INTERNAL_TARGETS": BaseConfig.SSL_READER_ALLOW_INTERNAL_TARGETS,
        "SSL_READER_ALLOWED_INTERNAL_HOSTS": BaseConfig.SSL_READER_ALLOWED_INTERNAL_HOSTS,
        "DOMAIN_VERIFICATION_PROVIDER": BaseConfig.DOMAIN_VERIFICATION_PROVIDER,
        "DOMAIN_RDAP_ENABLED": BaseConfig.DOMAIN_RDAP_ENABLED,
        "DOMAIN_RDAP_TIMEOUT_SECONDS": BaseConfig.DOMAIN_RDAP_TIMEOUT_SECONDS,
        "DOMAIN_RDAP_BOOTSTRAP_URL": BaseConfig.DOMAIN_RDAP_BOOTSTRAP_URL,
        "WEBSITE_CHECK_TIMEOUT_SECONDS": float(os.getenv("WEBSITE_CHECK_TIMEOUT_SECONDS", "6.0")),
        "WEBSITE_CHECK_MAX_REDIRECTS": int(os.getenv("WEBSITE_CHECK_MAX_REDIRECTS", "3")),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 4.1-4.3 MySQL monitoring background worker.")
    parser.add_argument("--once", action="store_true", help="Claim and process a single job and exit.")
    parser.add_argument("--status", action="store_true", help="Print DB health and job status JSON and exit.")
    args = parser.parse_args(argv)

    from database.config import MySQLConfig, get_database_backend
    from database.health import check_database_health
    from database.pool import close_pool, get_pool, init_pool

    backend = get_database_backend()
    if backend != "mysql":
        logger.error(
            "monitoring_worker.py requires DATABASE_BACKEND=mysql (current=%s). Refusing fallback.",
            backend,
        )
        return 2

    cfg = MySQLConfig.from_env()
    cfg.validate()

    pool = init_pool(cfg)
    try:
        health = check_database_health(pool=pool)
        if args.status:
            print(json.dumps(health, indent=2, default=str))
            return 0 if health.get("operational") else 1

        if not health.get("mysql_connected"):
            logger.error("MySQL is not reachable: %s", health.get("error") or health)
            return 1

        from app.services.job_worker_mysql_service import process_one_job_mysql

        worker_id = _build_worker_id()
        app_cfg = _worker_app_config()
        poll_seconds = max(1.0, min(float(os.getenv("MONITORING_WORKER_POLL_SECONDS", "5")), 60.0))
        lease_seconds = max(30, min(int(os.getenv("MONITORING_WORKER_LEASE_SECONDS", "120")), 600))
        job_timeout = max(5.0, min(float(os.getenv("MONITORING_JOB_TIMEOUT_SECONDS", "30")), 180.0))
        backoff_base = max(5.0, min(float(os.getenv("MONITORING_JOB_BACKOFF_BASE_SECONDS", "30")), 600.0))
        backoff_max = max(60.0, min(float(os.getenv("MONITORING_JOB_BACKOFF_MAX_SECONDS", "1800")), 86400.0))

        if args.once:
            outcome = process_one_job_mysql(
                pool,
                worker_id=worker_id,
                lease_seconds=lease_seconds,
                job_timeout_seconds=job_timeout,
                backoff_base_seconds=backoff_base,
                backoff_max_seconds=backoff_max,
                app_config=app_cfg,
            )
            print(json.dumps(outcome, indent=2, default=str))
            return 0

        stop_event = threading.Event()

        def _handle_signal(signum, _frame):
            logger.info("Received signal %s; shutting down monitoring worker gracefully.", signum)
            stop_event.set()

        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

        logger.info("Monitoring worker %s started (poll=%ss, lease=%ss).", worker_id, poll_seconds, lease_seconds)
        reconnect_delay = 2.0
        while not stop_event.is_set():
            try:
                active_pool = get_pool()
                outcome = process_one_job_mysql(
                    active_pool,
                    worker_id=worker_id,
                    lease_seconds=lease_seconds,
                    job_timeout_seconds=job_timeout,
                    backoff_base_seconds=backoff_base,
                    backoff_max_seconds=backoff_max,
                    app_config=app_cfg,
                )
                reconnect_delay = 2.0
                if outcome.get("claimed"):
                    logger.info(
                        "Processed job %s -> %s",
                        outcome.get("job_uid"),
                        outcome.get("status"),
                    )
                    continue
                stop_event.wait(poll_seconds)
            except Exception as exc:
                logger.warning("Recoverable worker error (%s); retrying in %ss.", type(exc).__name__, reconnect_delay)
                stop_event.wait(reconnect_delay)
                reconnect_delay = min(reconnect_delay * 2.0, 60.0)
                try:
                    close_pool()
                    pool = init_pool(cfg)
                except Exception as recon_exc:
                    logger.warning("Pool reconnect failed: %s", type(recon_exc).__name__)
        return 0
    finally:
        close_pool()


if __name__ == "__main__":
    sys.exit(main())
