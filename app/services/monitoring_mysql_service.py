"""Phase 4.1-4.3 — Pure-PyMySQL monitoring scheduling, run summaries, and job orchestration.

Zero SQLAlchemy imports. Enforces:
- NO_ACTIVE_WORKBOOK guard (never invents an active workbook).
- Daily 09:00 Asia/Kolkata scheduling with UTC storage and duplicate slot prevention
  via `schedule_slot_key = "{workbook_id}:{YYYY-MM-DD}"`.
- Enqueues idempotent `DOMAIN_CHECK`, `SSL_CHECK`, and `WEBSITE_CHECK` jobs into
  `background_jobs` so long-running checks execute inside `monitoring_worker.py`
  and never block Flask web requests.
- Deduplicates shared assets so multiple users sharing access do not spawn duplicate jobs.
- Enforces RBAC, asset-level scope, and safe error redaction on all read/admin APIs.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from typing import Any, Mapping

from app.repositories.asset_repository import AssetRepository
from app.repositories.authorization_repository import AuthorizationRepository
from app.repositories.background_job_repository import BackgroundJobRepository
from app.repositories.monitoring_repository import MonitoringRepository
from app.repositories.workbook_repository import WorkbookRepository
from app.security.auth_user import ADMIN_ROLES
from app.services.audit_mysql_service import record_audit_event_mysql
from app.services.authorization_mysql_service import (
    PERM_MANAGE_SETTINGS,
    PERM_SUBMIT_UPDATE,
    PERM_VIEW_ASSETS,
    user_has_all_assets,
    user_has_permission,
)
from app.services.job_queue_core import (
    JOB_TYPE_DOMAIN_CHECK,
    JOB_TYPE_SSL_CHECK,
    JOB_TYPE_WEBSITE_CHECK,
    JOB_QUEUED,
)
from app.services.monitoring_core import (
    DEFAULT_LEASE_KEY,
    DEFAULT_MONITORING_TIME,
    DEFAULT_TIMEZONE,
    LAST_RUN_FAILED,
    LAST_RUN_SUCCESS,
    MAX_SCHEDULED_ATTEMPTS,
    RUN_COMPLETED,
    RUN_FAILED,
    RUN_PARTIAL,
    RUN_RUNNING,
    SOURCE_MANUAL,
    SOURCE_SCHEDULED,
    TYPE_DOMAIN_CALC,
    TYPE_SSL_INSPECT,
    can_retry_scheduled_run,
    derive_scheduler_status,
    is_root_domain_eligible,
    make_schedule_slot_key,
    should_run_catchup,
)
from app.services.website_monitoring_mysql_service import TYPE_WEBSITE_AVAILABILITY
from app.utils.time_utils import IST, ensure_utc, to_ist_display, to_utc_iso, utc_now
from database.transaction import transaction


class MonitoringMySQLError(Exception):
    """Structured error carrying HTTP status code and machine-readable code."""

    def __init__(self, message: str, status_code: int = 400, code: str = "MONITORING_ERROR"):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _cap_expiry(*candidates: dt.datetime | None) -> dt.datetime:
    base = utc_now() + dt.timedelta(days=10)
    valid = [ensure_utc(c) for c in candidates if c is not None]
    return min(valid) if valid else base


def _job_idem_key(job_type: str, workbook_id: str, asset_pk: int, scope: str) -> str:
    raw = f"{job_type}:{workbook_id}:{asset_pk}:{scope}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:64]


def _serialize_run(run: Mapping[str, Any], *, is_admin: bool = False) -> dict[str, Any]:
    summary = dict(run.get("summary_json") or {})
    started = run.get("started_at")
    completed = run.get("completed_at")
    duration_sec = None
    if isinstance(started, dt.datetime) and isinstance(completed, dt.datetime):
        duration_sec = max(0.0, round((ensure_utc(completed) - ensure_utc(started)).total_seconds(), 2))

    data = {
        "run_id": run.get("run_id"),
        "workbook_id": run.get("workbook_id"),
        "trigger_source": run.get("trigger_source"),
        "scheduled_for_date_ist": str(run["scheduled_for_date_ist"])[:10] if run.get("scheduled_for_date_ist") else None,
        "status": run.get("status"),
        "started_at": to_utc_iso(started) if isinstance(started, dt.datetime) else started,
        "started_display": to_ist_display(started) if isinstance(started, dt.datetime) else None,
        "completed_at": to_utc_iso(completed) if isinstance(completed, dt.datetime) else completed,
        "completed_display": to_ist_display(completed) if isinstance(completed, dt.datetime) else None,
        "duration_seconds": duration_sec,
        "attempt_count": int(run.get("attempt_count") or 1),
        "summary": summary,
    }
    if is_admin:
        data["worker_id"] = run.get("worker_id")
        data["error_message"] = run.get("error_message")
    return data


def _serialize_log(row: Mapping[str, Any]) -> dict[str, Any]:
    ts = row.get("check_timestamp")
    exp = row.get("certificate_expiry_date")
    iss = row.get("certificate_issue_date")
    return {
        "id": row.get("id"),
        "run_id": row.get("run_id"),
        "monitoring_type": row.get("monitoring_type"),
        "trigger_source": row.get("trigger_source"),
        "asset_id": row.get("asset_id"),
        "hostname": row.get("hostname"),
        "check_timestamp": to_utc_iso(ts) if isinstance(ts, dt.datetime) else ts,
        "check_display": to_ist_display(ts) if isinstance(ts, dt.datetime) else None,
        "check_status": row.get("check_status"),
        "calculated_status": row.get("calculated_status"),
        "days_remaining": row.get("days_remaining"),
        "observation_source": row.get("observation_source"),
        "confidence_status": row.get("confidence_status"),
        "certificate_issuer": row.get("certificate_issuer"),
        "certificate_expiry_date": exp.isoformat() if isinstance(exp, (dt.date, dt.datetime)) else exp,
        "certificate_issue_date": iss.isoformat() if isinstance(iss, (dt.date, dt.datetime)) else iss,
        "hostname_verified": (bool(row["hostname_verified"]) if row.get("hostname_verified") is not None else None),
        "hostname_coverage_status": row.get("hostname_coverage_status"),
        "verification_result": row.get("verification_result"),
        "requested_url": row.get("requested_url"),
        "final_safe_url": row.get("final_safe_url"),
        "http_status_code": row.get("http_status_code"),
        "response_time_ms": row.get("response_time_ms"),
        "availability_status": row.get("availability_status"),
        "error_classification": row.get("error_classification"),
        "redirect_count": row.get("redirect_count"),
        "observed_change_detected": bool(row.get("observed_change_detected")),
        "error_message": row.get("error_message"),
    }


def _serialize_job(job: Mapping[str, Any], *, is_admin: bool = False) -> dict[str, Any]:
    out = {
        "job_uid": job.get("job_uid"),
        "job_type": job.get("job_type"),
        "status": job.get("status"),
        "priority": job.get("priority"),
        "workbook_id": job.get("workbook_id"),
        "asset_id": job.get("asset_id"),
        "run_id": job.get("run_id"),
        "attempt_count": job.get("attempt_count"),
        "max_attempts": job.get("max_attempts"),
        "scheduled_at": to_utc_iso(job["scheduled_at"]) if isinstance(job.get("scheduled_at"), dt.datetime) else job.get("scheduled_at"),
        "next_retry_at": to_utc_iso(job["next_retry_at"]) if isinstance(job.get("next_retry_at"), dt.datetime) else job.get("next_retry_at"),
        "started_at": to_utc_iso(job["started_at"]) if isinstance(job.get("started_at"), dt.datetime) else job.get("started_at"),
        "completed_at": to_utc_iso(job["completed_at"]) if isinstance(job.get("completed_at"), dt.datetime) else job.get("completed_at"),
        "last_error_code": job.get("last_error_code"),
        "last_error_summary": job.get("last_error_summary"),
        "result_summary": job.get("result_summary_json"),
    }
    if is_admin:
        out["worker_id"] = job.get("worker_id")
        out["owner_user_id"] = job.get("owner_user_id")
        out["last_error_retryable"] = job.get("last_error_retryable")
    return out


def get_scheduler_config_mysql(app_config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    cfg = dict(app_config or {})
    return {
        "scheduler_enabled": bool(cfg.get("SCHEDULER_ENABLED", True)),
        "lease_seconds": int(cfg.get("SCHEDULER_LEASE_SECONDS", 120)),
        "heartbeat_seconds": int(cfg.get("SCHEDULER_HEARTBEAT_SECONDS", 30)),
        "catchup_enabled": bool(cfg.get("SCHEDULER_CATCHUP_ENABLED", True)),
        "stale_run_seconds": int(cfg.get("SCHEDULER_STALE_RUN_SECONDS", 900)),
        "max_slot_attempts": int(cfg.get("SCHEDULER_MAX_SLOT_ATTEMPTS", MAX_SCHEDULED_ATTEMPTS)),
        "configured_time_ist": str(cfg.get("MONITORING_DAILY_TIME_IST") or DEFAULT_MONITORING_TIME),
        "configured_timezone": str(cfg.get("DISPLAY_TIMEZONE") or DEFAULT_TIMEZONE),
        "job_max_attempts": int(cfg.get("MONITORING_JOB_MAX_ATTEMPTS", 3)),
    }


def get_scheduler_status_mysql(
    pool: Any,
    user: Any | None = None,
    *,
    app_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = get_scheduler_config_mysql(app_config)
    mon_repo = MonitoringRepository(pool)
    wb_repo = WorkbookRepository(pool)
    lease = mon_repo.get_lease(DEFAULT_LEASE_KEY)
    snap = derive_scheduler_status(
        lease,
        utc_now(),
        configured_time_ist=cfg["configured_time_ist"],
        configured_tz=cfg["configured_timezone"],
        scheduler_enabled=cfg["scheduler_enabled"],
    )
    active_wb = wb_repo.get_active_workbook()
    snap["has_active_workbook"] = active_wb is not None
    if not active_wb:
        snap["workbook_state"] = "NO_ACTIVE_WORKBOOK"
    if user is not None and str(getattr(user, "role", "")).upper() not in ADMIN_ROLES:
        snap["worker_id"] = None
        snap["last_error"] = None
    return snap


def check_catchup_due_mysql(
    pool: Any,
    *,
    now: dt.datetime | None = None,
    app_config: Mapping[str, Any] | None = None,
) -> tuple[bool, dt.date, str]:
    cfg = get_scheduler_config_mysql(app_config)
    ts = ensure_utc(now) if now is not None else utc_now()
    wb_repo = WorkbookRepository(pool)
    mon_repo = MonitoringRepository(pool)
    active_wb = wb_repo.get_active_workbook(now=ts)
    lease = mon_repo.get_lease(DEFAULT_LEASE_KEY) or {}
    return should_run_catchup(
        ts,
        lease.get("last_completed_slot_date_ist"),
        time_str=cfg["configured_time_ist"],
        tz_name=cfg["configured_timezone"],
        catchup_enabled=cfg["catchup_enabled"],
        has_active_workbook=active_wb is not None,
        active_workbook_id=str(active_wb["id"]) if active_wb else None,
        last_completed_workbook_id=(
            str(lease["last_completed_workbook_id"]) if lease.get("last_completed_workbook_id") else None
        ),
    )


def schedule_monitoring_run_mysql(
    pool: Any,
    *,
    trigger_source: str,
    worker_id: str | None = None,
    ownership_token: str | None = None,
    lease_generation: int | None = None,
    schedule_slot_date_ist: dt.date | None = None,
    triggered_by_user_id: int | None = None,
    permitted_asset_codes: set[str] | frozenset[str] | None = None,
    include_website_checks: bool = True,
    app_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a MonitoringRun and enqueue idempotent Domain/SSL/Website jobs.

    Never executes slow network checks inside the request/scheduler call itself;
    `monitoring_worker.py` claims and executes jobs atomically.
    """
    cfg = get_scheduler_config_mysql(app_config)
    wb_repo = WorkbookRepository(pool)
    asset_repo = AssetRepository(pool)
    mon_repo = MonitoringRepository(pool)
    job_repo = BackgroundJobRepository(pool)
    now = utc_now()
    today_ist = schedule_slot_date_ist or now.astimezone(IST).date()
    norm_source = str(trigger_source or SOURCE_MANUAL).upper()

    if norm_source == SOURCE_SCHEDULED and ownership_token is not None and lease_generation is not None:
        if not mon_repo.verify_lease_ownership(
            worker_id=str(worker_id or ""),
            ownership_token=ownership_token,
            lease_generation=int(lease_generation),
            now=now,
        ):
            return {"skipped": True, "reason": "LEASE_OWNERSHIP_LOST"}

    # Recover stale RUNNING runs before checking slot eligibility
    mon_repo.mark_stale_runs_failed(stale_seconds=cfg["stale_run_seconds"], now=now)

    active_wb = wb_repo.get_active_workbook(now=now)
    if not active_wb:
        raise MonitoringMySQLError(
            "No active workbook is loaded. Upload and activate a workbook before running monitoring.",
            423,
            "NO_ACTIVE_WORKBOOK",
        )
    wb_id = str(active_wb["id"])
    slot_key = make_schedule_slot_key(wb_id, today_ist) if norm_source == SOURCE_SCHEDULED else None
    attempt_num = 1

    if slot_key:
        existing_run = mon_repo.find_run_by_slot_key(slot_key)
        if existing_run is not None:
            can_retry, reason = can_retry_scheduled_run(
                existing_run.get("status"),
                existing_run.get("attempt_count"),
                max_attempts=cfg["max_slot_attempts"],
            )
            if not can_retry:
                return {"skipped": True, "reason": reason, "run": _serialize_run(existing_run)}
            attempt_num = int(existing_run.get("attempt_count") or 1) + 1
            slot_key = f"{slot_key}:retry:{attempt_num}"

    assets = asset_repo.list_by_workbook(
        wb_id,
        permitted_asset_codes=permitted_asset_codes,
        now=now,
    )

    run_id = f"RUN-{uuid.uuid4().hex[:12].upper()}"
    run_exp = _cap_expiry(now + dt.timedelta(days=10), active_wb.get("expires_at"))
    enqueued_counts = {"domain": 0, "ssl": 0, "website": 0, "skipped_subdomains": 0, "skipped_no_url": 0, "deduped": 0}
    job_scope = slot_key or run_id

    with transaction(pool) as conn:
        run_row = mon_repo.create_run(
            run_id=run_id,
            workbook_id=wb_id,
            trigger_source=norm_source,
            schedule_slot_key=slot_key,
            scheduled_for_date_ist=today_ist if norm_source == SOURCE_SCHEDULED else None,
            worker_id=worker_id,
            triggered_by_user_id=triggered_by_user_id,
            summary={"phase": "ENQUEUED", "asset_count": len(assets)},
            attempt_count=attempt_num,
            expires_at=run_exp,
            now=now,
            connection=conn,
        )

        for asset in assets:
            asset_pk = int(asset["id"])
            asset_exp = _cap_expiry(run_exp, asset.get("expires_at"))
            base_payload = {
                "workbook_id": wb_id,
                "asset_id": asset_pk,
                "asset_code": str(asset["asset_id"]),
                "trigger_source": norm_source,
            }

            eligible, _elig_reason = is_root_domain_eligible(
                asset.get("asset_type"),
                asset.get("parent_domain_id"),
                asset.get("extra_fields_json"),
            )
            if eligible:
                _, created = job_repo.enqueue_job(
                    job_type=JOB_TYPE_DOMAIN_CHECK,
                    idempotency_key=_job_idem_key(JOB_TYPE_DOMAIN_CHECK, wb_id, asset_pk, job_scope),
                    workbook_id=wb_id,
                    asset_id=asset_pk,
                    run_id=run_id,
                    owner_user_id=triggered_by_user_id,
                    payload=base_payload,
                    priority=100,
                    max_attempts=cfg["job_max_attempts"],
                    status=JOB_QUEUED,
                    expires_at=asset_exp,
                    now=now,
                    connection=conn,
                )
                if created:
                    enqueued_counts["domain"] += 1
                else:
                    enqueued_counts["deduped"] += 1
            else:
                enqueued_counts["skipped_subdomains"] += 1

            ssl_target = str(asset.get("ssl_hostname") or asset.get("domain_or_subdomain") or "").strip()
            if ssl_target:
                _, created = job_repo.enqueue_job(
                    job_type=JOB_TYPE_SSL_CHECK,
                    idempotency_key=_job_idem_key(JOB_TYPE_SSL_CHECK, wb_id, asset_pk, job_scope),
                    workbook_id=wb_id,
                    asset_id=asset_pk,
                    run_id=run_id,
                    owner_user_id=triggered_by_user_id,
                    payload=base_payload,
                    priority=110,
                    max_attempts=cfg["job_max_attempts"],
                    status=JOB_QUEUED,
                    expires_at=asset_exp,
                    now=now,
                    connection=conn,
                )
                if created:
                    enqueued_counts["ssl"] += 1
                else:
                    enqueued_counts["deduped"] += 1

            if include_website_checks:
                url = str(asset.get("website_url") or "").strip()
                if url:
                    _, created = job_repo.enqueue_job(
                        job_type=JOB_TYPE_WEBSITE_CHECK,
                        idempotency_key=_job_idem_key(JOB_TYPE_WEBSITE_CHECK, wb_id, asset_pk, job_scope),
                        workbook_id=wb_id,
                        asset_id=asset_pk,
                        run_id=run_id,
                        owner_user_id=triggered_by_user_id,
                        payload=base_payload,
                        priority=120,
                        max_attempts=cfg["job_max_attempts"],
                        status=JOB_QUEUED,
                        expires_at=asset_exp,
                        now=now,
                        connection=conn,
                    )
                    if created:
                        enqueued_counts["website"] += 1
                    else:
                        enqueued_counts["deduped"] += 1
                else:
                    enqueued_counts["skipped_no_url"] += 1

        total_enqueued = enqueued_counts["domain"] + enqueued_counts["ssl"] + enqueued_counts["website"]
        if total_enqueued == 0:
            mon_repo.finalize_run(
                run_id=run_id,
                status=RUN_COMPLETED,
                summary={**enqueued_counts, "total_jobs": 0, "successful_jobs": 0, "failed_jobs": 0},
                now=now,
                connection=conn,
            )

        if norm_source == SOURCE_SCHEDULED and ownership_token is not None and lease_generation is not None:
            mon_repo.record_lease_run_outcome(
                worker_id=str(worker_id or ""),
                ownership_token=ownership_token,
                lease_generation=int(lease_generation),
                run_id=run_id,
                last_run_status=LAST_RUN_SUCCESS if total_enqueued >= 0 else LAST_RUN_FAILED,
                slot_date_ist=today_ist if total_enqueued == 0 else None,
                workbook_id=wb_id if total_enqueued == 0 else None,
                now=now,
                connection=conn,
            )

    refreshed = mon_repo.find_run_by_id(run_id) or run_row
    return {
        "skipped": False,
        "run": _serialize_run(refreshed, is_admin=True),
        "enqueued": enqueued_counts,
        "total_jobs_enqueued": total_enqueued,
    }


def refresh_run_summary_mysql(pool: Any, run_id: str) -> dict[str, Any] | None:
    """Recompute run summary from `background_jobs` and finalize when no active jobs remain."""
    mon_repo = MonitoringRepository(pool)
    job_repo = BackgroundJobRepository(pool)
    run = mon_repo.find_run_by_id(run_id)
    if not run:
        return None
    counts = job_repo.summarize_by_run(run_id)
    total = counts["total_jobs"]
    pending = counts["pending_jobs"]
    failed = counts["failed_jobs"]
    succeeded = counts["successful_jobs"]

    if pending > 0:
        new_status = RUN_RUNNING
    elif total == 0 or failed == 0:
        new_status = RUN_COMPLETED
    elif succeeded > 0:
        new_status = RUN_PARTIAL
    else:
        new_status = RUN_FAILED

    summary = {
        "total_jobs": total,
        "successful_jobs": succeeded,
        "failed_jobs": failed,
        "cancelled_jobs": counts["cancelled_jobs"],
        "pending_jobs": pending,
        "skipped_jobs": 0,
    }
    if pending == 0:
        mon_repo.finalize_run(run_id=run_id, status=new_status, summary=summary)
    return {"run_id": run_id, "status": new_status, "summary": summary}


def trigger_manual_monitoring_mysql(
    pool: Any,
    user: Any,
    *,
    app_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if not user_has_permission(user, PERM_SUBMIT_UPDATE):
        raise MonitoringMySQLError("Permission denied to trigger monitoring runs.", 403, "FORBIDDEN")

    auth_repo = AuthorizationRepository(pool)
    permitted = None if user_has_all_assets(user) else auth_repo.get_permitted_asset_codes_for_user(int(user.id))
    if permitted is not None and not permitted:
        raise MonitoringMySQLError("No authorised assets are assigned to your account.", 403, "NO_PERMITTED_ASSETS")

    res = schedule_monitoring_run_mysql(
        pool,
        trigger_source=SOURCE_MANUAL,
        triggered_by_user_id=int(user.id),
        permitted_asset_codes=permitted,
        include_website_checks=True,
        app_config=app_config,
    )
    record_audit_event_mysql(
        pool,
        actor_email=getattr(user, "email", None),
        actor_id=getattr(user, "id", None),
        action="MONITORING_RUN_ENQUEUED",
        entity_type="monitoring_run",
        entity_id=(res.get("run") or {}).get("run_id"),
        status="SUCCESS",
        summary=f"Manual monitoring run enqueued {res.get('total_jobs_enqueued', 0)} jobs.",
    )
    return res


def list_monitoring_runs_mysql(pool: Any, user: Any, *, limit: int = 25) -> dict[str, Any]:
    if not user_has_permission(user, PERM_VIEW_ASSETS):
        raise MonitoringMySQLError("Permission denied.", 403, "FORBIDDEN")
    wb_repo = WorkbookRepository(pool)
    active_wb = wb_repo.get_active_workbook()
    if not active_wb:
        return {"has_active_workbook": False, "runs": []}
    mon_repo = MonitoringRepository(pool)
    is_admin = str(getattr(user, "role", "")).upper() in ADMIN_ROLES
    runs = mon_repo.list_runs(workbook_id=str(active_wb["id"]), limit=limit)
    return {
        "has_active_workbook": True,
        "runs": [_serialize_run(r, is_admin=is_admin) for r in runs],
    }


def get_monitoring_run_detail_mysql(pool: Any, user: Any, run_id: str) -> dict[str, Any]:
    if not user_has_permission(user, PERM_VIEW_ASSETS):
        raise MonitoringMySQLError("Permission denied.", 403, "FORBIDDEN")
    mon_repo = MonitoringRepository(pool)
    run = mon_repo.find_run_by_id(run_id)
    if not run:
        raise MonitoringMySQLError("Monitoring run not found or expired.", 404, "RUN_NOT_FOUND")
    is_admin = str(getattr(user, "role", "")).upper() in ADMIN_ROLES
    permitted_pks = None
    if not user_has_all_assets(user):
        auth_repo = AuthorizationRepository(pool)
        asset_repo = AssetRepository(pool)
        codes = auth_repo.get_permitted_asset_codes_for_user(int(user.id))
        assets = asset_repo.list_by_codes(str(run["workbook_id"]), codes) if codes else []
        permitted_pks = [int(a["id"]) for a in assets]
    logs = mon_repo.list_logs_for_run(run_id, permitted_asset_pks=permitted_pks)
    return {
        "run": _serialize_run(run, is_admin=is_admin),
        "logs": [_serialize_log(l) for l in logs],
    }


def get_asset_observations_mysql(pool: Any, user: Any, asset_code: str, *, limit: int = 25) -> dict[str, Any]:
    if not user_has_permission(user, PERM_VIEW_ASSETS):
        raise MonitoringMySQLError("Permission denied.", 403, "FORBIDDEN")
    wb_repo = WorkbookRepository(pool)
    wb = wb_repo.get_active_workbook()
    if not wb:
        raise MonitoringMySQLError("No active workbook.", 423, "NO_ACTIVE_WORKBOOK")
    wb_id = str(wb["id"])
    clean_code = (asset_code or "").strip()
    if not user_has_all_assets(user):
        auth_repo = AuthorizationRepository(pool)
        if clean_code not in auth_repo.get_permitted_asset_codes_for_user(int(user.id)):
            raise MonitoringMySQLError("You do not have access to this asset.", 403, "ASSET_ACCESS_DENIED")
    asset_repo = AssetRepository(pool)
    asset = asset_repo.find_by_code(wb_id, clean_code)
    if not asset:
        raise MonitoringMySQLError("Asset not found in active workbook.", 404, "ASSET_NOT_FOUND")
    mon_repo = MonitoringRepository(pool)
    pk = int(asset["id"])
    domain_logs = mon_repo.list_logs_for_asset(pk, monitoring_type=TYPE_DOMAIN_CALC, workbook_id=wb_id, limit=limit)
    ssl_logs = mon_repo.list_logs_for_asset(pk, monitoring_type=TYPE_SSL_INSPECT, workbook_id=wb_id, limit=limit)
    web_logs = mon_repo.list_logs_for_asset(pk, monitoring_type=TYPE_WEBSITE_AVAILABILITY, workbook_id=wb_id, limit=limit)
    return {
        "asset_id": clean_code,
        "latest_domain": _serialize_log(domain_logs[0]) if domain_logs else None,
        "latest_ssl": _serialize_log(ssl_logs[0]) if ssl_logs else None,
        "latest_website": _serialize_log(web_logs[0]) if web_logs else None,
        "domain_logs": [_serialize_log(r) for r in domain_logs],
        "ssl_logs": [_serialize_log(r) for r in ssl_logs],
        "website_logs": [_serialize_log(r) for r in web_logs],
    }


def list_jobs_admin_mysql(
    pool: Any,
    user: Any,
    *,
    status: str | None = None,
    job_type: str | None = None,
    run_id: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    if not user_has_permission(user, PERM_MANAGE_SETTINGS):
        raise MonitoringMySQLError("Administrator permission required.", 403, "FORBIDDEN")
    repo = BackgroundJobRepository(pool)
    jobs = repo.list_jobs(status=status, job_type=job_type, run_id=run_id, limit=limit)
    return {"jobs": [_serialize_job(j, is_admin=True) for j in jobs]}


def admin_requeue_job_mysql(pool: Any, user: Any, job_uid: str) -> dict[str, Any]:
    if not user_has_permission(user, PERM_MANAGE_SETTINGS):
        raise MonitoringMySQLError("Administrator permission required.", 403, "FORBIDDEN")
    repo = BackgroundJobRepository(pool)
    ok = repo.admin_requeue_job(job_uid=job_uid)
    if not ok:
        raise MonitoringMySQLError("Job cannot be requeued (must be FAILED or CANCELLED and unexpired).", 409, "INVALID_JOB_STATE")
    record_audit_event_mysql(
        pool,
        actor_email=getattr(user, "email", None),
        actor_id=getattr(user, "id", None),
        action="MONITORING_JOB_REQUEUED",
        entity_type="background_job",
        entity_id=job_uid,
        status="SUCCESS",
        summary=f"Admin requeued job {job_uid}.",
    )
    return {"requeued": True, "job_uid": job_uid}


def admin_cancel_job_mysql(pool: Any, user: Any, job_uid: str, *, reason: str | None = None) -> dict[str, Any]:
    if not user_has_permission(user, PERM_MANAGE_SETTINGS):
        raise MonitoringMySQLError("Administrator permission required.", 403, "FORBIDDEN")
    repo = BackgroundJobRepository(pool)
    ok = repo.cancel_job(job_uid=job_uid, reason=reason)
    if not ok:
        raise MonitoringMySQLError("Job cannot be cancelled (must be PENDING, QUEUED, or RETRY_WAIT).", 409, "INVALID_JOB_STATE")
    record_audit_event_mysql(
        pool,
        actor_email=getattr(user, "email", None),
        actor_id=getattr(user, "id", None),
        action="MONITORING_JOB_CANCELLED",
        entity_type="background_job",
        entity_id=job_uid,
        status="SUCCESS",
        summary=f"Admin cancelled job {job_uid}.",
    )
    return {"cancelled": True, "job_uid": job_uid}
