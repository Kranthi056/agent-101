"""Standalone durable multi-user AI chat worker (Prompt 12.4).

Runs completely independently of scheduler_worker.py and notification_worker.py
using its own SchedulerLease key ('ai_chat_processing'), so AI latency or errors
never block expiry monitoring, Gmail notifications, or Web Push delivery.

    python chat_worker.py           # continuous processing loop
    python chat_worker.py --once    # process one batch and exit
    python chat_worker.py --status  # print queue & worker health JSON and exit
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

from app import create_app
from app.services.monitoring_core import WORKER_FAILED, WORKER_STOPPED

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("chat_worker")


def _build_worker_id() -> str:
    host = socket.gethostname()[:32]
    return f"chat-{host}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


def _run_mysql_chat_worker(app, args) -> int:
    from app.repositories.monitoring_repository import MonitoringRepository
    from app.services.chat_mysql_service import (
        DEFAULT_CHAT_LEASE_KEY,
        get_chat_monitor_snapshot_mysql,
        process_chat_jobs_cycle_mysql,
    )
    from app.services.firebase_service import publish_realtime_event_from_config

    pool = app.extensions.get("mysql_pool")
    if pool is None:
        logger.error("MySQL pool not initialized. Refusing to fall back to SQLite.")
        return 1

    if args.status:
        print(
            json.dumps(
                get_chat_monitor_snapshot_mysql(
                    pool=pool,
                    gemini_api_key=app.config.get("GEMINI_API_KEY", ""),
                    gemini_model=app.config.get("GEMINI_CHAT_MODEL", "gemini-helium"),
                ),
                indent=2,
                default=str,
            )
        )
        return 0

    worker_id = _build_worker_id()
    poll_seconds = int(app.config.get("CHAT_JOB_POLL_SECONDS", 5))
    lease_seconds = int(app.config.get("CHAT_JOB_LEASE_SECONDS", 90))
    batch_size = int(app.config.get("CHAT_JOB_BATCH_SIZE", 8))
    base_backoff = int(app.config.get("CHAT_JOB_BASE_BACKOFF_SECONDS", 15))
    max_backoff = int(app.config.get("CHAT_JOB_MAX_BACKOFF_SECONDS", 300))
    stale_seconds = int(app.config.get("CHAT_JOB_STALE_CLAIM_SECONDS", 180))
    timeout_seconds = float(app.config.get("GEMINI_CHAT_TIMEOUT_SECONDS", 30.0))

    def _publish_event(*, user_id: int, event_type: str, conversation_uid: str, job_uid: str) -> None:
        publish_realtime_event_from_config(
            pool=pool,
            config=app.config,
            user_id=user_id,
            event_type=event_type,
            payload={"conversation_uid": conversation_uid, "job_uid": job_uid},
        )

    def _run_once() -> dict:
        return process_chat_jobs_cycle_mysql(
            pool=pool,
            worker_id=worker_id,
            gemini_api_key=app.config.get("GEMINI_API_KEY", ""),
            gemini_model=app.config.get("GEMINI_CHAT_MODEL", "gemini-helium"),
            timeout_seconds=timeout_seconds,
            batch_size=batch_size,
            base_backoff_seconds=base_backoff,
            max_backoff_seconds=max_backoff,
            lease_seconds=lease_seconds,
            stale_seconds=stale_seconds,
            event_publisher=_publish_event,
        )

    if args.once:
        summary = _run_once()
        print(json.dumps(summary, indent=2, default=str))
        return 0

    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("Received signal %s; shutting down MySQL chat worker cleanly.", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    mon_repo = MonitoringRepository(pool=pool)
    acquired, lease = mon_repo.acquire_lease(
        lease_key=DEFAULT_CHAT_LEASE_KEY,
        worker_id=worker_id,
        lease_seconds=lease_seconds,
    )
    if not acquired or lease is None:
        logger.warning("Another MySQL chat worker currently holds the lease. Exiting.")
        return 2
    token = lease["ownership_token"]
    gen = int(lease.get("lease_generation") or 0)

    exit_state = WORKER_STOPPED
    last_error = None
    try:
        logger.info("MySQL AI chat worker started (worker=%s, poll=%ss)", worker_id, poll_seconds)
        while not stop_event.is_set():
            try:
                mon_repo.renew_lease(
                    lease_key=DEFAULT_CHAT_LEASE_KEY,
                    worker_id=worker_id,
                    ownership_token=token,
                    lease_generation=gen,
                    lease_seconds=lease_seconds,
                )
                summary = _run_once()
                if summary.get("claimed") or summary.get("recovered"):
                    logger.info("MySQL chat job cycle: %s", summary)
            except Exception as exc:
                logger.exception("MySQL chat job cycle failed: %s", exc)
            stop_event.wait(poll_seconds)
        return 0
    except Exception as exc:
        exit_state = WORKER_FAILED
        last_error = str(exc)
        logger.exception("MySQL chat worker crashed: %s", exc)
        return 1
    finally:
        mon_repo.release_lease(
            lease_key=DEFAULT_CHAT_LEASE_KEY,
            worker_id=worker_id,
            ownership_token=token,
            lease_generation=gen,
            worker_state=exit_state,
            last_error=last_error,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dedicated durable multi-user AI chat worker.")
    parser.add_argument("--once", action="store_true", help="Process one batch cycle and exit.")
    parser.add_argument("--status", action="store_true", help="Print chat queue & worker health JSON.")
    args = parser.parse_args(argv)

    app = create_app()
    if app.config.get("DATABASE_BACKEND") == "mysql":
        return _run_mysql_chat_worker(app, args)

    from app.services.chat_job_service import (
        DEFAULT_CHAT_LEASE_KEY,
        get_chat_monitor_snapshot,
        process_chat_jobs_cycle,
    )
    from app.services.monitoring_service import (
        acquire_scheduler_lease,
        release_scheduler_lease,
        renew_scheduler_lease,
    )

    if args.status:
        with app.app_context():
            print(json.dumps(get_chat_monitor_snapshot(), indent=2, default=str))
        return 0

    worker_id = _build_worker_id()
    poll_seconds = int(app.config.get("CHAT_JOB_POLL_SECONDS", 5))
    lease_seconds = int(app.config.get("CHAT_JOB_LEASE_SECONDS", 120))

    if args.once:
        with app.app_context():
            acquired, lease = acquire_scheduler_lease(
                worker_id, lease_seconds=lease_seconds, lease_key=DEFAULT_CHAT_LEASE_KEY
            )
            if not acquired or lease is None:
                logger.warning("Another chat worker currently holds the lease. Exiting.")
                return 2
            token, gen = lease.ownership_token, int(lease.lease_generation or 0)
            try:
                summary = process_chat_jobs_cycle(worker_id=worker_id)
                print(json.dumps(summary, indent=2, default=str))
                return 0
            finally:
                release_scheduler_lease(
                    worker_id,
                    ownership_token=token,
                    lease_generation=gen,
                    worker_state=WORKER_STOPPED,
                    lease_key=DEFAULT_CHAT_LEASE_KEY,
                )

    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("Received signal %s; shutting down chat worker cleanly.", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    with app.app_context():
        acquired, lease = acquire_scheduler_lease(
            worker_id, lease_seconds=lease_seconds, lease_key=DEFAULT_CHAT_LEASE_KEY
        )
        if not acquired or lease is None:
            logger.warning("Another chat worker already holds the lease. Exiting.")
            return 2
        token, gen = lease.ownership_token, int(lease.lease_generation or 0)

    exit_state = WORKER_STOPPED
    last_error = None
    try:
        logger.info("AI chat worker started (worker=%s, poll=%ss)", worker_id, poll_seconds)
        while not stop_event.is_set():
            try:
                with app.app_context():
                    renew_scheduler_lease(
                        worker_id,
                        ownership_token=token,
                        lease_generation=gen,
                        lease_seconds=lease_seconds,
                        lease_key=DEFAULT_CHAT_LEASE_KEY,
                    )
                    summary = process_chat_jobs_cycle(worker_id=worker_id)
                    if summary.get("claimed") or summary.get("recovered"):
                        logger.info("Chat job cycle: %s", summary)
            except Exception as exc:
                logger.exception("Chat job cycle failed: %s", exc)
            stop_event.wait(poll_seconds)
        return 0
    except Exception as exc:
        exit_state = WORKER_FAILED
        last_error = str(exc)
        logger.exception("Chat worker crashed: %s", exc)
        return 1
    finally:
        stop_event.set()
        with app.app_context():
            release_scheduler_lease(
                worker_id,
                ownership_token=token,
                lease_generation=gen,
                worker_state=exit_state,
                last_error=last_error,
                lease_key=DEFAULT_CHAT_LEASE_KEY,
            )


if __name__ == "__main__":
    sys.exit(main())
