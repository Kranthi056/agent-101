"""Standalone Python email notification delivery worker (Prompt 11).

Run explicitly as a dedicated background process — NEVER auto-started inside
Flask web workers, ``create_app()``, or ``scheduler_worker.py``:

    python notification_worker.py           # continuous delivery loop
    python notification_worker.py --once    # run one delivery batch cycle and exit
    python notification_worker.py --status  # print worker & Gmail status JSON and exit

Reuses ``SchedulerLease`` with a dedicated ``email_notification_delivery`` key
so notification delivery runs independently without interfering with
``scheduler_worker.py``.

Email and Web Push share this single-worker lease safely because they operate
on separate tables, claim tokens, retry states, bounded batches, and 10-second
HTTP timeouts, wrapped in independent ``try/except`` blocks. For high-volume
deployments, consider splitting Web Push onto its own dedicated lease key.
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
from app.services.email_notification_core import DEFAULT_EMAIL_LEASE_KEY
from app.services.monitoring_core import WORKER_FAILED, WORKER_STOPPED

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("notification_worker")


def _build_worker_id() -> str:
    host = socket.gethostname()[:32]
    return f"email-{host}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


def _start_heartbeat_thread(
    app,
    worker_id: str,
    ownership_token: str | None,
    lease_generation: int | None,
    stop_event: threading.Event,
    interval_sec: int,
    lease_seconds: int,
) -> threading.Thread:
    def _loop():
        from app.services.monitoring_service import renew_scheduler_lease

        while not stop_event.wait(interval_sec):
            try:
                with app.app_context():
                    ok = renew_scheduler_lease(
                        worker_id,
                        ownership_token=ownership_token,
                        lease_generation=lease_generation,
                        lease_seconds=lease_seconds,
                        lease_key=DEFAULT_EMAIL_LEASE_KEY,
                    )
                    if not ok:
                        logger.warning(
                            "Email worker lease lost for %s (gen=%s); stopping.",
                            worker_id,
                            lease_generation,
                        )
                        stop_event.set()
                        break
            except Exception as exc:
                logger.warning("Email worker heartbeat renewal failed: %s", exc)

    thread = threading.Thread(target=_loop, name="email-worker-heartbeat", daemon=True)
    thread.start()
    return thread


def _run_mysql_notification_worker(app, args) -> int:
    from app.repositories.gmail_repository import GmailRepository
    from app.repositories.monitoring_repository import MonitoringRepository
    from app.repositories.notification_repository import NotificationRepository
    from app.services.email_notification_core import DEFAULT_EMAIL_LEASE_KEY
    from app.services.gmail_mysql_service import (
        get_email_worker_status_snapshot_mysql,
        get_gmail_status_snapshot_mysql,
        poll_incoming_gmail_mysql,
        process_email_delivery_cycle_mysql,
    )
    from app.services.push_mysql_service import (
        get_push_status_snapshot_mysql,
        process_push_delivery_cycle_mysql,
    )

    pool = app.extensions.get("mysql_pool")
    if pool is None:
        logger.error("MySQL pool not initialized. Refusing to fall back to SQLite.")
        return 1

    if args.status:
        payload = {
            "worker": get_email_worker_status_snapshot_mysql(pool=pool),
            "gmail": get_gmail_status_snapshot_mysql(pool=pool, config=app.config, include_admin_details=False),
            "counts": GmailRepository(pool=pool).count_deliveries_by_status(),
            "push": get_push_status_snapshot_mysql(pool=pool, config=app.config, include_admin_details=False),
            "push_counts": NotificationRepository(pool=pool).count_deliveries_by_status(),
        }
        print(json.dumps(payload, indent=2, default=str))
        return 0

    worker_id = _build_worker_id()
    lease_seconds = int(app.config.get("EMAIL_WORKER_LEASE_SECONDS", 120))
    poll_seconds = int(app.config.get("EMAIL_WORKER_POLL_SECONDS", 15))

    def _run_once() -> dict:
        out: dict = {}
        try:
            out["email"] = process_email_delivery_cycle_mysql(pool=pool, config=app.config, worker_id=worker_id)
        except Exception as exc:
            logger.exception("MySQL email delivery cycle failed: %s", exc)
            out["email"] = {"status": "ERROR", "error": str(exc)}
        try:
            out["push"] = process_push_delivery_cycle_mysql(pool=pool, config=app.config, worker_id=worker_id)
        except Exception as exc:
            logger.exception("MySQL push/FCM delivery cycle failed: %s", exc)
            out["push"] = {"status": "ERROR", "error": str(exc)}
        try:
            out["incoming_replies"] = poll_incoming_gmail_mysql(pool=pool, config=app.config)
        except Exception as exc:
            logger.exception("MySQL incoming Gmail poll failed: %s", exc)
            out["incoming_replies"] = {"status": "ERROR", "error": str(exc)}
        return out

    mon_repo = MonitoringRepository(pool=pool)
    acquired, lease = mon_repo.acquire_lease(
        lease_key=DEFAULT_EMAIL_LEASE_KEY,
        worker_id=worker_id,
        lease_seconds=lease_seconds,
    )
    if not acquired or lease is None:
        logger.warning("Another MySQL notification worker holds the lease. Exiting.")
        return 2
    token = lease["ownership_token"]
    gen = int(lease.get("lease_generation") or 0)

    if args.once:
        try:
            print(json.dumps(_run_once(), indent=2, default=str))
            return 0
        finally:
            mon_repo.release_lease(
                lease_key=DEFAULT_EMAIL_LEASE_KEY,
                worker_id=worker_id,
                ownership_token=token,
                lease_generation=gen,
                worker_state=WORKER_STOPPED,
            )

    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("Received signal %s; shutting down MySQL notification worker cleanly.", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    exit_state = WORKER_STOPPED
    last_error = None
    try:
        logger.info("MySQL notification worker started (worker=%s, poll=%ss)", worker_id, poll_seconds)
        while not stop_event.is_set():
            mon_repo.renew_lease(
                lease_key=DEFAULT_EMAIL_LEASE_KEY,
                worker_id=worker_id,
                ownership_token=token,
                lease_generation=gen,
                lease_seconds=lease_seconds,
            )
            summary = _run_once()
            if (summary.get("email") or {}).get("claimed") or (summary.get("push") or {}).get("claimed"):
                logger.info("MySQL notification cycle: %s", summary)
            stop_event.wait(poll_seconds)
        return 0
    except Exception as exc:
        exit_state = WORKER_FAILED
        last_error = str(exc)
        logger.exception("MySQL notification worker crashed: %s", exc)
        return 1
    finally:
        mon_repo.release_lease(
            lease_key=DEFAULT_EMAIL_LEASE_KEY,
            worker_id=worker_id,
            ownership_token=token,
            lease_generation=gen,
            worker_state=exit_state,
            last_error=last_error,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dedicated Gmail email notification delivery worker.")
    parser.add_argument("--once", action="store_true", help="Run a single delivery batch and exit.")
    parser.add_argument("--status", action="store_true", help="Print worker & Gmail status JSON and exit.")
    args = parser.parse_args(argv)

    app = create_app()
    if app.config.get("DATABASE_BACKEND") == "mysql":
        return _run_mysql_notification_worker(app, args)

    from app.services.email_delivery_service import (
        get_email_delivery_counts,
        get_email_worker_config,
        get_email_worker_status_snapshot,
        process_email_delivery_cycle,
    )
    from app.services.gmail_oauth_service import get_gmail_status_snapshot
    from app.services.incoming_gmail_service import poll_incoming_gmail_replies
    from app.services.monitoring_service import (
        acquire_scheduler_lease,
        release_scheduler_lease,
    )
    from app.services.push_delivery_service import (
        get_push_delivery_counts,
        get_push_status_snapshot,
        process_push_delivery_cycle,
    )
    from app.services.renewal_agent_service import (
        process_confirmation_delivery_cycle,
        process_verification_jobs_cycle,
    )

    if args.status:
        with app.app_context():
            payload = {
                "worker": get_email_worker_status_snapshot(),
                "gmail": get_gmail_status_snapshot(include_admin_details=False),
                "counts": get_email_delivery_counts(),
                "push": get_push_status_snapshot(include_admin_details=False),
                "push_counts": get_push_delivery_counts(include_all=True),
            }
            print(json.dumps(payload, indent=2, default=str))
        return 0

    worker_id = _build_worker_id()

    if args.once:
        with app.app_context():
            cfg = get_email_worker_config()
            acquired, lease = acquire_scheduler_lease(
                worker_id,
                lease_seconds=cfg["lease_seconds"],
                lease_key=DEFAULT_EMAIL_LEASE_KEY,
            )
            if not acquired or lease is None:
                logger.warning("Another notification worker currently holds the email lease. Exiting.")
                return 2
            token = lease.ownership_token
            gen = int(lease.lease_generation or 0)
            try:
                try:
                    email_summary = process_email_delivery_cycle(worker_id=worker_id)
                except Exception as exc:
                    logger.exception("Email delivery cycle failed: %s", exc)
                    email_summary = {"status": "ERROR", "error": str(exc)}
                try:
                    push_summary = process_push_delivery_cycle(worker_id=worker_id)
                except Exception as exc:
                    logger.exception("Push delivery cycle failed: %s", exc)
                    push_summary = {"status": "ERROR", "error": str(exc)}
                try:
                    incoming_summary = poll_incoming_gmail_replies()
                except Exception as exc:
                    logger.exception("Incoming Gmail reply poll failed: %s", exc)
                    incoming_summary = {"status": "ERROR", "error": str(exc)}
                try:
                    verify_summary = process_verification_jobs_cycle(worker_id=worker_id)
                except Exception as exc:
                    logger.exception("Verification jobs cycle failed: %s", exc)
                    verify_summary = {"status": "ERROR", "error": str(exc)}
                try:
                    confirm_summary = process_confirmation_delivery_cycle(worker_id=worker_id)
                except Exception as exc:
                    logger.exception("Confirmation email cycle failed: %s", exc)
                    confirm_summary = {"status": "ERROR", "error": str(exc)}
                print(
                    json.dumps(
                        {
                            "email": email_summary,
                            "push": push_summary,
                            "incoming_replies": incoming_summary,
                            "verification_jobs": verify_summary,
                            "confirmation_emails": confirm_summary,
                        },
                        indent=2,
                        default=str,
                    )
                )
                return 0
            finally:
                release_scheduler_lease(
                    worker_id,
                    ownership_token=token,
                    lease_generation=gen,
                    worker_state=WORKER_STOPPED,
                    lease_key=DEFAULT_EMAIL_LEASE_KEY,
                )

    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("Received signal %s; shutting down notification worker cleanly.", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    with app.app_context():
        cfg = get_email_worker_config()
        acquired, lease = acquire_scheduler_lease(
            worker_id,
            lease_seconds=cfg["lease_seconds"],
            lease_key=DEFAULT_EMAIL_LEASE_KEY,
        )
        if not acquired or lease is None:
            logger.warning("Another notification worker already holds the email lease. Exiting.")
            return 2
        token = lease.ownership_token
        gen = int(lease.lease_generation or 0)

    hb_thread = _start_heartbeat_thread(
        app,
        worker_id,
        token,
        gen,
        stop_event,
        cfg["heartbeat_seconds"],
        cfg["lease_seconds"],
    )
    exit_state = WORKER_STOPPED
    last_error = None
    try:
        logger.info("Notification delivery worker started (worker=%s, poll=%ss)", worker_id, cfg["poll_seconds"])
        while not stop_event.is_set():
            try:
                with app.app_context():
                    summary = process_email_delivery_cycle(worker_id=worker_id)
                    if summary.get("claimed") or summary.get("enqueued") or summary.get("recovered_uncertain"):
                        logger.info("Email delivery cycle: %s", summary)
            except Exception as exc:
                logger.exception("Email delivery cycle failed: %s", exc)
            try:
                with app.app_context():
                    push_summary = process_push_delivery_cycle(
                        worker_id=worker_id,
                        stop_event=stop_event,
                    )
                    if (
                        push_summary.get("claimed")
                        or push_summary.get("enqueued")
                        or push_summary.get("recovered_uncertain")
                    ):
                        logger.info("Push delivery cycle: %s", push_summary)
            except Exception as exc:
                logger.exception("Push delivery cycle failed: %s", exc)
            try:
                with app.app_context():
                    incoming_summary = poll_incoming_gmail_replies()
                    if incoming_summary.get("created") or incoming_summary.get("rejected"):
                        logger.info("Incoming Gmail replies cycle: %s", incoming_summary)
            except Exception as exc:
                logger.exception("Incoming Gmail reply poll failed: %s", exc)
            try:
                with app.app_context():
                    verify_summary = process_verification_jobs_cycle(worker_id=worker_id)
                    if verify_summary.get("checked"):
                        logger.info("Verification jobs cycle: %s", verify_summary)
            except Exception as exc:
                logger.exception("Verification jobs cycle failed: %s", exc)
            try:
                with app.app_context():
                    confirm_summary = process_confirmation_delivery_cycle(worker_id=worker_id)
                    if confirm_summary.get("claimed"):
                        logger.info("Confirmation email cycle: %s", confirm_summary)
            except Exception as exc:
                logger.exception("Confirmation email cycle failed: %s", exc)
            stop_event.wait(cfg["poll_seconds"])
        return 0
    except Exception as exc:
        exit_state = WORKER_FAILED
        last_error = str(exc)
        logger.exception("Notification worker crashed: %s", exc)
        return 1
    finally:
        stop_event.set()
        hb_thread.join(timeout=5)
        with app.app_context():
            release_scheduler_lease(
                worker_id,
                ownership_token=token,
                lease_generation=gen,
                worker_state=exit_state,
                last_error=last_error,
                lease_key=DEFAULT_EMAIL_LEASE_KEY,
            )


if __name__ == "__main__":
    sys.exit(main())
