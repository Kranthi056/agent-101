"""Standalone Python daily monitoring scheduler worker (Prompts 10 & 10.1).

Run explicitly as a dedicated background process — NEVER auto-started inside
Flask web workers or on application import:

    python scheduler_worker.py           # continuous daily scheduler loop
    python scheduler_worker.py --once    # run one due/forced monitoring cycle and exit
    python scheduler_worker.py --status  # print live lease & latest run status as JSON

Uses APScheduler (BlockingScheduler + CronTrigger) when installed, with a
pure-stdlib timezone-aware sleep loop fallback if APScheduler is unavailable.
Fences all renewals, run starts, run commits, and releases using the lease's
random ``ownership_token`` and monotonic ``lease_generation``.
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
from app.services.monitoring_core import (
    SOURCE_SCHEDULED,
    WORKER_FAILED,
    WORKER_STOPPED,
    compute_next_scheduled_run_utc,
    parse_monitoring_time,
)
from app.utils.time_utils import utc_now

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("scheduler_worker")


def _build_worker_id() -> str:
    host = socket.gethostname()[:32]
    return f"{host}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


def _execute_scheduled_job(
    app,
    worker_id: str,
    ownership_token: str | None,
    lease_generation: int | None,
    stop_event: threading.Event | None = None,
    slot_date=None,
) -> None:
    from app.services.monitoring_service import (
        MonitoringError,
        run_monitoring_cycle,
        verify_lease_ownership,
    )

    with app.app_context():
        if not verify_lease_ownership(
            worker_id, ownership_token=ownership_token, lease_generation=lease_generation
        ):
            logger.warning("Worker %s lost lease ownership before starting job; aborting.", worker_id)
            if stop_event is not None:
                stop_event.set()
            return
        try:
            result = run_monitoring_cycle(
                SOURCE_SCHEDULED,
                worker_id=worker_id,
                ownership_token=ownership_token,
                lease_generation=lease_generation,
                schedule_slot_date_ist=slot_date,
            )
            if result.get("skipped"):
                logger.info("Scheduled run skipped: %s", result.get("reason"))
                if result.get("reason") == "LEASE_OWNERSHIP_LOST" and stop_event is not None:
                    stop_event.set()
            else:
                run_info = result.get("run") or {}
                logger.info(
                    "Scheduled run %s finished with status %s",
                    run_info.get("run_id"),
                    run_info.get("status"),
                )
        except MonitoringError as exc:
            if exc.status_code == 423:
                logger.info("Scheduled run deferred: no active workbook (%s).", exc.code)
            else:
                logger.error("Scheduled run error (%s): %s", exc.code, exc)
        except Exception as exc:
            logger.exception("Unexpected error during scheduled monitoring run: %s", exc)


def _start_heartbeat_thread(
    app,
    worker_id: str,
    ownership_token: str | None,
    lease_generation: int | None,
    stop_event: threading.Event,
    interval_sec: int,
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
                    )
                    if not ok:
                        logger.warning(
                            "Scheduler lease lost for worker %s (gen=%s); stopping.",
                            worker_id,
                            lease_generation,
                        )
                        stop_event.set()
                        break
            except Exception as exc:
                logger.warning("Heartbeat renewal failed: %s", exc)

    thread = threading.Thread(target=_loop, name="scheduler-heartbeat", daemon=True)
    thread.start()
    return thread


def _run_with_apscheduler(
    app,
    worker_id: str,
    ownership_token: str | None,
    lease_generation: int | None,
    stop_event: threading.Event,
    cfg: dict,
) -> bool:
    """Attempt to run the daily CronTrigger job using APScheduler."""
    try:
        from apscheduler.schedulers.blocking import BlockingScheduler
        from apscheduler.triggers.cron import CronTrigger
    except ImportError:
        return False

    hour, minute = parse_monitoring_time(cfg["configured_time_ist"])
    scheduler = BlockingScheduler(timezone=cfg["configured_timezone"])
    trigger = CronTrigger(hour=hour, minute=minute, timezone=cfg["configured_timezone"])

    scheduler.add_job(
        func=lambda: _execute_scheduled_job(
            app, worker_id, ownership_token, lease_generation, stop_event=stop_event
        ),
        trigger=trigger,
        id="daily_monitoring_job",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )

    def _watcher():
        stop_event.wait()
        try:
            scheduler.shutdown(wait=False)
        except Exception:
            pass

    threading.Thread(target=_watcher, name="scheduler-stop-watcher", daemon=True).start()
    logger.info(
        "APScheduler started for %s %s (worker=%s, gen=%s)",
        cfg["configured_time_ist"],
        cfg["configured_timezone"],
        worker_id,
        lease_generation,
    )
    scheduler.start()
    return True


def _run_with_stdlib_loop(
    app,
    worker_id: str,
    ownership_token: str | None,
    lease_generation: int | None,
    stop_event: threading.Event,
    cfg: dict,
) -> None:
    """Pure-stdlib fallback loop when APScheduler is not installed."""
    logger.info(
        "APScheduler not installed; using stdlib timezone-aware loop for %s %s (worker=%s, gen=%s)",
        cfg["configured_time_ist"],
        cfg["configured_timezone"],
        worker_id,
        lease_generation,
    )
    from app.services.monitoring_service import check_catchup_due

    while not stop_event.is_set():
        now = utc_now()
        with app.app_context():
            due, slot_date, reason = check_catchup_due(now)
            if due:
                logger.info("Running scheduled slot %s (%s)", slot_date.isoformat(), reason)
                _execute_scheduled_job(
                    app,
                    worker_id,
                    ownership_token,
                    lease_generation,
                    stop_event=stop_event,
                    slot_date=slot_date,
                )
                continue
            next_run = compute_next_scheduled_run_utc(
                now, cfg["configured_time_ist"], cfg["configured_timezone"]
            )
        sleep_seconds = min(max((next_run - now).total_seconds(), 1.0), 60.0)
        stop_event.wait(sleep_seconds)


def _run_mysql_scheduler(args) -> int:
    """Dedicated PyMySQL scheduler mode (zero SQLAlchemy imports, zero SQLite fallback)."""
    from dotenv import load_dotenv

    load_dotenv()

    from database.config import MySQLConfig
    from database.health import check_database_health
    from database.pool import close_pool, init_pool
    from app.repositories.monitoring_repository import MonitoringRepository
    from app.services.monitoring_core import (
        DEFAULT_LEASE_KEY,
        SOURCE_SCHEDULED,
        WORKER_FAILED,
        WORKER_STOPPED,
        compute_next_scheduled_run_utc,
    )
    from app.services.monitoring_mysql_service import (
        MonitoringMySQLError,
        check_catchup_due_mysql,
        get_scheduler_config_mysql,
        get_scheduler_status_mysql,
        schedule_monitoring_run_mysql,
    )
    from app.utils.time_utils import utc_now

    cfg_env = MySQLConfig.from_env()
    cfg_env.validate()
    pool = init_pool(cfg_env)
    try:
        health = check_database_health(pool=pool)
        sched_cfg = get_scheduler_config_mysql(
            {
                "SCHEDULER_ENABLED": os.getenv("SCHEDULER_ENABLED", "true").lower() == "true",
                "SCHEDULER_LEASE_SECONDS": int(os.getenv("SCHEDULER_LEASE_SECONDS", "120")),
                "SCHEDULER_HEARTBEAT_SECONDS": int(os.getenv("SCHEDULER_HEARTBEAT_SECONDS", "30")),
                "SCHEDULER_CATCHUP_ENABLED": os.getenv("SCHEDULER_CATCHUP_ENABLED", "true").lower() == "true",
                "SCHEDULER_STALE_RUN_SECONDS": int(os.getenv("SCHEDULER_STALE_RUN_SECONDS", "900")),
                "SCHEDULER_MAX_SLOT_ATTEMPTS": int(os.getenv("SCHEDULER_MAX_SLOT_ATTEMPTS", "2")),
                "MONITORING_DAILY_TIME_IST": os.getenv("MONITORING_DAILY_TIME_IST", "09:00"),
                "DISPLAY_TIMEZONE": os.getenv("DISPLAY_TIMEZONE", "Asia/Kolkata"),
            }
        )
        if args.status:
            snap = get_scheduler_status_mysql(pool, app_config=sched_cfg)
            snap["database_health"] = health
            print(json.dumps(snap, indent=2, default=str))
            return 0 if health.get("mysql_connected") else 1

        if not health.get("mysql_connected"):
            logger.error("MySQL is not reachable; exiting without SQLite fallback.")
            return 1

        if not sched_cfg["scheduler_enabled"]:
            logger.info("SCHEDULER_ENABLED is false; exiting.")
            return 0

        worker_id = _build_worker_id()
        mon_repo = MonitoringRepository(pool)
        acquired, lease = mon_repo.acquire_lease(
            worker_id=worker_id,
            lease_key=DEFAULT_LEASE_KEY,
            lease_seconds=sched_cfg["lease_seconds"],
            configured_time_ist=sched_cfg["configured_time_ist"],
            configured_timezone=sched_cfg["configured_timezone"],
        )
        if not acquired or lease is None:
            logger.warning("Another MySQL scheduler worker holds the active lease. Exiting.")
            return 2

        token = str(lease["ownership_token"])
        generation = int(lease["lease_generation"] or 0)
        stop_event = threading.Event()

        def _handle_signal(signum, _frame):
            logger.info("Received signal %s; stopping MySQL scheduler cleanly.", signum)
            stop_event.set()

        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

        if args.once:
            try:
                res = schedule_monitoring_run_mysql(
                    pool,
                    trigger_source=SOURCE_SCHEDULED,
                    worker_id=worker_id,
                    ownership_token=token,
                    lease_generation=generation,
                    app_config=sched_cfg,
                )
                print(json.dumps(res, indent=2, default=str))
                return 0
            except MonitoringMySQLError as exc:
                if exc.status_code == 423:
                    logger.info("Deferred: %s (%s)", exc, exc.code)
                    return 0
                logger.error("MySQL scheduled run error (%s): %s", exc.code, exc)
                return 1
            finally:
                mon_repo.release_lease(
                    worker_id=worker_id,
                    ownership_token=token,
                    lease_generation=generation,
                    worker_state=WORKER_STOPPED,
                )

        def _hb():
            while not stop_event.wait(sched_cfg["heartbeat_seconds"]):
                try:
                    ok = mon_repo.renew_lease(
                        worker_id=worker_id,
                        ownership_token=token,
                        lease_generation=generation,
                        lease_seconds=sched_cfg["lease_seconds"],
                    )
                    if not ok:
                        stop_event.set()
                        break
                except Exception as exc:
                    logger.warning("MySQL lease heartbeat error: %s", type(exc).__name__)

        hb_thread = threading.Thread(target=_hb, name="mysql-scheduler-hb", daemon=True)
        hb_thread.start()
        exit_state = WORKER_STOPPED
        last_err = None
        try:
            while not stop_event.is_set():
                now = utc_now()
                due, slot_date, reason = check_catchup_due_mysql(pool, now=now, app_config=sched_cfg)
                if due:
                    try:
                        logger.info("Scheduling MySQL monitoring slot %s (%s)", slot_date.isoformat(), reason)
                        schedule_monitoring_run_mysql(
                            pool,
                            trigger_source=SOURCE_SCHEDULED,
                            worker_id=worker_id,
                            ownership_token=token,
                            lease_generation=generation,
                            schedule_slot_date_ist=slot_date,
                            app_config=sched_cfg,
                        )
                    except MonitoringMySQLError as exc:
                        if exc.status_code == 423:
                            logger.info("No active workbook; deferring monitoring (%s).", exc.code)
                        else:
                            logger.error("MySQL scheduler error (%s): %s", exc.code, exc)
                next_run = compute_next_scheduled_run_utc(
                    now, sched_cfg["configured_time_ist"], sched_cfg["configured_timezone"]
                )
                stop_event.wait(min(max((next_run - now).total_seconds(), 1.0), 60.0))
            return 0
        except Exception as exc:
            exit_state = WORKER_FAILED
            last_err = str(exc)[:480]
            logger.exception("MySQL scheduler crashed: %s", type(exc).__name__)
            return 1
        finally:
            stop_event.set()
            hb_thread.join(timeout=5)
            mon_repo.release_lease(
                worker_id=worker_id,
                ownership_token=token,
                lease_generation=generation,
                worker_state=exit_state,
                last_error=last_err,
            )
    finally:
        close_pool()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Daily Website, SSL & Domain monitoring worker.")
    parser.add_argument("--once", action="store_true", help="Run a single monitoring cycle and exit.")
    parser.add_argument("--status", action="store_true", help="Print scheduler status JSON and exit.")
    args = parser.parse_args(argv)

    from database.config import get_database_backend

    if get_database_backend() == "mysql":
        return _run_mysql_scheduler(args)

    from app.services.monitoring_service import (
        acquire_scheduler_lease,
        check_catchup_due,
        get_scheduler_config,
        get_scheduler_status_snapshot,
        release_scheduler_lease,
    )

    app = create_app()

    if args.status:
        with app.app_context():
            print(json.dumps(get_scheduler_status_snapshot(), indent=2, default=str))
        return 0

    worker_id = _build_worker_id()

    if args.once:
        with app.app_context():
            acquired, lease = acquire_scheduler_lease(worker_id)
            if not acquired or lease is None:
                logger.warning("Another scheduler worker currently holds the lease. Exiting.")
                return 2
            token = lease.ownership_token
            generation = int(lease.lease_generation or 0)
            try:
                _execute_scheduled_job(app, worker_id, token, generation)
                return 0
            finally:
                release_scheduler_lease(
                    worker_id,
                    ownership_token=token,
                    lease_generation=generation,
                    worker_state=WORKER_STOPPED,
                )

    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("Received signal %s; shutting down scheduler worker cleanly.", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    with app.app_context():
        cfg = get_scheduler_config()
        if not cfg["scheduler_enabled"]:
            logger.info("SCHEDULER_ENABLED is false; exiting without starting worker.")
            return 0
        acquired, lease = acquire_scheduler_lease(worker_id)
        if not acquired or lease is None:
            logger.warning("Another scheduler worker already holds the active lease. Exiting.")
            return 2
        token = lease.ownership_token
        generation = int(lease.lease_generation or 0)

    hb_thread = _start_heartbeat_thread(
        app, worker_id, token, generation, stop_event, cfg["heartbeat_seconds"]
    )
    exit_state = WORKER_STOPPED
    last_error = None

    try:
        # One-shot missed-run catch-up on startup (never duplicates today's completed slot)
        with app.app_context():
            due, slot_date, reason = check_catchup_due()
            if due:
                logger.info("Missed-run catch-up triggered for %s (%s)", slot_date.isoformat(), reason)
                _execute_scheduled_job(
                    app, worker_id, token, generation, stop_event=stop_event, slot_date=slot_date
                )

        if not stop_event.is_set():
            used_apscheduler = _run_with_apscheduler(
                app, worker_id, token, generation, stop_event, cfg
            )
            if not used_apscheduler and not stop_event.is_set():
                _run_with_stdlib_loop(app, worker_id, token, generation, stop_event, cfg)
        return 0
    except Exception as exc:
        exit_state = WORKER_FAILED
        last_error = str(exc)
        logger.exception("Scheduler worker crashed: %s", exc)
        return 1
    finally:
        stop_event.set()
        hb_thread.join(timeout=5)
        with app.app_context():
            release_scheduler_lease(
                worker_id,
                ownership_token=token,
                lease_generation=generation,
                worker_state=exit_state,
                last_error=last_error,
            )


if __name__ == "__main__":
    sys.exit(main())
