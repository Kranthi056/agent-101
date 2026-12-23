"""Phase 4.1 — Durable background job worker dispatcher (zero SQLAlchemy).

Guarantees:
- Dispatches ONLY explicitly registered job types (`DOMAIN_CHECK`, `SSL_CHECK`,
  `WEBSITE_CHECK`, `MONITORING_RUN`).
- Atomic claiming via `SELECT ... FOR UPDATE SKIP LOCKED` inside a transaction.
- Bounded per-job timeout via `ThreadPoolExecutor`.
- Bounded exponential backoff with jitter on retryable failures; moves exhausted
  or permanent failures to `FAILED`.
- Recovers expired leases before claiming so crashed workers cannot stall work.
- Updates parent `MonitoringRun` summary once all jobs for a run finish.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from typing import Any, Callable, Mapping

from app.repositories.background_job_repository import BackgroundJobRepository
from app.services.domain_ssl_monitoring_mysql_service import (
    check_domain_for_asset_mysql,
    check_ssl_for_asset_mysql,
)
from app.services.job_queue_core import (
    JOB_TYPE_DOMAIN_CHECK,
    JOB_TYPE_MONITORING_RUN,
    JOB_TYPE_SSL_CHECK,
    JOB_TYPE_WEBSITE_CHECK,
    REGISTERED_JOB_TYPES,
    compute_next_retry_at,
    sanitize_job_error,
    should_retry_job,
)
from app.services.monitoring_mysql_service import refresh_run_summary_mysql
from app.services.website_monitoring_mysql_service import check_website_for_asset_mysql
from app.utils.time_utils import utc_now
from database.transaction import transaction

logger = logging.getLogger(__name__)

JobHandler = Callable[[Any, Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]]


def _handle_domain_check(pool: Any, job: Mapping[str, Any], cfg: Mapping[str, Any]) -> dict[str, Any]:
    payload = job.get("payload_json") or {}
    wb_id = str(job.get("workbook_id") or payload.get("workbook_id") or "")
    asset_pk = job.get("asset_id") or payload.get("asset_id")
    if not wb_id or not asset_pk:
        raise ValueError("INVALID_PAYLOAD: workbook_id and asset_id are required.")
    return check_domain_for_asset_mysql(
        pool,
        workbook_id=wb_id,
        asset_pk=int(asset_pk),
        run_id=job.get("run_id"),
        trigger_source=str(payload.get("trigger_source") or "MANUAL"),
        requested_by_user_id=job.get("owner_user_id"),
        app_config=cfg,
    )


def _handle_ssl_check(pool: Any, job: Mapping[str, Any], cfg: Mapping[str, Any]) -> dict[str, Any]:
    payload = job.get("payload_json") or {}
    wb_id = str(job.get("workbook_id") or payload.get("workbook_id") or "")
    asset_pk = job.get("asset_id") or payload.get("asset_id")
    if not wb_id or not asset_pk:
        raise ValueError("INVALID_PAYLOAD: workbook_id and asset_id are required.")
    return check_ssl_for_asset_mysql(
        pool,
        workbook_id=wb_id,
        asset_pk=int(asset_pk),
        run_id=job.get("run_id"),
        trigger_source=str(payload.get("trigger_source") or "MANUAL"),
        requested_by_user_id=job.get("owner_user_id"),
        app_config=cfg,
    )


def _handle_website_check(pool: Any, job: Mapping[str, Any], cfg: Mapping[str, Any]) -> dict[str, Any]:
    payload = job.get("payload_json") or {}
    wb_id = str(job.get("workbook_id") or payload.get("workbook_id") or "")
    asset_pk = job.get("asset_id") or payload.get("asset_id")
    if not wb_id or not asset_pk:
        raise ValueError("INVALID_PAYLOAD: workbook_id and asset_id are required.")
    return check_website_for_asset_mysql(
        pool,
        workbook_id=wb_id,
        asset_pk=int(asset_pk),
        run_id=job.get("run_id"),
        trigger_source=str(payload.get("trigger_source") or "MANUAL"),
        requested_by_user_id=job.get("owner_user_id"),
        app_config=cfg,
    )


def _handle_monitoring_run_finalize(pool: Any, job: Mapping[str, Any], _cfg: Mapping[str, Any]) -> dict[str, Any]:
    run_id = str(job.get("run_id") or "")
    if not run_id:
        raise ValueError("INVALID_PAYLOAD: run_id is required.")
    return refresh_run_summary_mysql(pool, run_id) or {"run_id": run_id, "status": "NOT_FOUND"}


DEFAULT_JOB_HANDLERS: dict[str, JobHandler] = {
    JOB_TYPE_DOMAIN_CHECK: _handle_domain_check,
    JOB_TYPE_SSL_CHECK: _handle_ssl_check,
    JOB_TYPE_WEBSITE_CHECK: _handle_website_check,
    JOB_TYPE_MONITORING_RUN: _handle_monitoring_run_finalize,
}


def _classify_exception(exc: Exception) -> tuple[str, str]:
    msg = str(exc)
    if ":" in msg:
        prefix = msg.split(":", 1)[0].strip().upper()
        if prefix in {"INVALID_PAYLOAD", "UNAUTHORIZED", "FORBIDDEN", "VALIDATION_ERROR"}:
            return prefix, sanitize_job_error(msg) or prefix
    name = type(exc).__name__.lower()
    if "timeout" in name:
        return "TIMEOUT", sanitize_job_error(msg) or "Operation timed out."
    if isinstance(exc, ValueError):
        return "VALIDATION_ERROR", sanitize_job_error(msg) or "Invalid job input."
    return "TEMP_NETWORK_ERROR", sanitize_job_error(msg) or "Unexpected worker error."


def process_one_job_mysql(
    pool: Any,
    *,
    worker_id: str,
    lease_seconds: int = 120,
    job_timeout_seconds: float = 30.0,
    backoff_base_seconds: float = 30.0,
    backoff_max_seconds: float = 1800.0,
    handlers: Mapping[str, JobHandler] | None = None,
    app_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Recover expired leases, atomically claim one job, execute within timeout, and finalize."""
    repo = BackgroundJobRepository(pool)
    registry = dict(handlers or DEFAULT_JOB_HANDLERS)
    allowed_types = [t for t in registry.keys() if t in REGISTERED_JOB_TYPES]
    if not allowed_types:
        return {"claimed": False, "reason": "NO_REGISTERED_HANDLERS"}

    # Recover expired leases from crashed workers
    recovery = repo.recover_expired_leases()

    with transaction(pool) as conn:
        job = repo.claim_next_job(
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            job_types=allowed_types,
            connection=conn,
        )

    if job is None:
        return {"claimed": False, "recovered": recovery}

    job_uid = str(job["job_uid"])
    claim_token = str(job["claim_token"])
    job_type = str(job["job_type"]).upper()
    attempt_count = int(job.get("attempt_count") or 1)
    max_attempts = int(job.get("max_attempts") or 3)
    handler = registry.get(job_type)
    now = utc_now()

    if handler is None:
        repo.fail_job(
            job_uid=job_uid,
            claim_token=claim_token,
            error_code="UNREGISTERED_JOB_TYPE",
            error_summary=f"Job type '{job_type}' is not registered.",
            retryable=False,
            now=now,
        )
        return {"claimed": True, "job_uid": job_uid, "status": "FAILED", "error_code": "UNREGISTERED_JOB_TYPE"}

    cfg = dict(app_config or {})
    timeout = max(1.0, min(float(job_timeout_seconds or 30.0), 180.0))

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(handler, pool, job, cfg)
            result = future.result(timeout=timeout)
    except FuturesTimeoutError:
        err_code = "TIMEOUT"
        err_summary = f"Job exceeded execution timeout ({timeout}s)."
        if should_retry_job(attempt_count, max_attempts, err_code):
            next_at = compute_next_retry_at(
                now, attempt_count, base_seconds=backoff_base_seconds, max_seconds=backoff_max_seconds
            )
            repo.schedule_retry(
                job_uid=job_uid,
                claim_token=claim_token,
                next_retry_at=next_at,
                error_code=err_code,
                error_summary=err_summary,
                now=now,
            )
            return {"claimed": True, "job_uid": job_uid, "status": "RETRY_WAIT", "error_code": err_code}
        repo.fail_job(
            job_uid=job_uid,
            claim_token=claim_token,
            error_code=err_code,
            error_summary=err_summary,
            retryable=True,
            now=now,
        )
        if job.get("run_id"):
            refresh_run_summary_mysql(pool, str(job["run_id"]))
        return {"claimed": True, "job_uid": job_uid, "status": "FAILED", "error_code": err_code}
    except Exception as exc:
        err_code, err_summary = _classify_exception(exc)
        if should_retry_job(attempt_count, max_attempts, err_code):
            next_at = compute_next_retry_at(
                now, attempt_count, base_seconds=backoff_base_seconds, max_seconds=backoff_max_seconds
            )
            repo.schedule_retry(
                job_uid=job_uid,
                claim_token=claim_token,
                next_retry_at=next_at,
                error_code=err_code,
                error_summary=err_summary,
                now=now,
            )
            return {"claimed": True, "job_uid": job_uid, "status": "RETRY_WAIT", "error_code": err_code}
        repo.fail_job(
            job_uid=job_uid,
            claim_token=claim_token,
            error_code=err_code,
            error_summary=err_summary,
            retryable=False,
            now=now,
        )
        if job.get("run_id"):
            refresh_run_summary_mysql(pool, str(job["run_id"]))
        return {"claimed": True, "job_uid": job_uid, "status": "FAILED", "error_code": err_code}

    # Handler returned a skipped/blocked permanent outcome vs completed outcome
    res_dict = dict(result or {})
    if res_dict.get("skipped") and res_dict.get("error_code") in {"NO_ACTIVE_WORKBOOK", "ASSET_NOT_FOUND"}:
        repo.fail_job(
            job_uid=job_uid,
            claim_token=claim_token,
            error_code=str(res_dict["error_code"]),
            error_summary=str(res_dict.get("error_message") or "Skipped."),
            retryable=False,
            now=now,
        )
        final_status = "FAILED"
    else:
        repo.complete_job(
            job_uid=job_uid,
            claim_token=claim_token,
            result_summary=res_dict,
            now=now,
        )
        final_status = "COMPLETED"

    if job.get("run_id"):
        refresh_run_summary_mysql(pool, str(job["run_id"]))

    return {"claimed": True, "job_uid": job_uid, "status": final_status, "result": res_dict}
