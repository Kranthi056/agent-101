"""PyMySQL repository for `background_jobs` (Phase 4.1 — zero SQLAlchemy).

Provides MySQL 8-safe durable job operations:
- Idempotent enqueueing (`uq_background_jobs_idempotency_key`).
- Transactional atomic claiming using `SELECT ... FOR UPDATE SKIP LOCKED`.
- Lease renewal & expired-lease recovery so crashed workers cannot stall jobs.
- Idempotent completion fenced by `(claim_token, status='RUNNING')`.
- Bounded retry scheduling (`RETRY_WAIT`) vs permanent failure (`FAILED`).
- Safe administrative requeue (`FAILED`/`CANCELLED`) and cancellation.
- Strict 10-day retention cap and filtering on all active reads.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import Any, Mapping, Sequence

from app.repositories.base_repository import BaseRepository
from app.services.job_queue_core import (
    ACTIVE_JOB_STATUSES,
    ALL_JOB_STATUSES,
    CANCELLABLE_JOB_STATUSES,
    CLAIMABLE_JOB_STATUSES,
    JOB_CANCELLED,
    JOB_COMPLETED,
    JOB_FAILED,
    JOB_PENDING,
    JOB_QUEUED,
    JOB_RETRY_WAIT,
    JOB_RUNNING,
    REGISTERED_JOB_TYPES,
    REQUEUEABLE_JOB_STATUSES,
    sanitize_job_error,
    sanitize_job_payload,
)
from database.exceptions import DatabaseQueryError

JOBS_TABLE = "background_jobs"
MAX_RETENTION_DAYS = 10


def _to_naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def _now_naive_utc(now: dt.datetime | None = None) -> dt.datetime:
    return _to_naive_utc(now) or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def _cap_expiry(candidate: dt.datetime | None, ref: dt.datetime) -> dt.datetime:
    max_exp = ref + dt.timedelta(days=MAX_RETENTION_DAYS)
    if candidate is None:
        return max_exp
    cand = _to_naive_utc(candidate) or max_exp
    return min(cand, max_exp)


def _decode_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value) if value else default
        except ValueError:
            return default
    return default


def _decode_job(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    out["payload_json"] = _decode_json(out.get("payload_json"), {})
    out["result_summary_json"] = (
        _decode_json(out.get("result_summary_json"), None)
        if out.get("result_summary_json") is not None
        else None
    )
    if out.get("last_error_retryable") is not None:
        out["last_error_retryable"] = bool(out["last_error_retryable"])
    return out


class BackgroundJobRepository(BaseRepository):
    """Parameterized PyMySQL repository backing the Phase 4.1 durable job queue."""

    TABLE_NAME = JOBS_TABLE
    ALLOWED_TABLES = frozenset({JOBS_TABLE})
    ALLOWED_COLUMNS = frozenset(
        {
            "id",
            "job_uid",
            "job_type",
            "status",
            "priority",
            "workbook_id",
            "asset_id",
            "run_id",
            "owner_user_id",
            "idempotency_key",
            "payload_json",
            "result_summary_json",
            "attempt_count",
            "max_attempts",
            "scheduled_at",
            "next_retry_at",
            "started_at",
            "completed_at",
            "worker_id",
            "claim_token",
            "lease_expires_at",
            "last_error_code",
            "last_error_summary",
            "last_error_retryable",
            "created_at",
            "updated_at",
            "expires_at",
            "retention_status",
            "scheduled_deletion_status",
        }
    )

    def enqueue_job(
        self,
        *,
        job_type: str,
        idempotency_key: str,
        workbook_id: str | None = None,
        asset_id: int | None = None,
        run_id: str | None = None,
        owner_user_id: int | None = None,
        payload: Mapping[str, Any] | None = None,
        priority: int = 100,
        max_attempts: int = 3,
        status: str = JOB_QUEUED,
        scheduled_at: dt.datetime | None = None,
        expires_at: dt.datetime | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Insert a job idempotently. Returns ``(job_row, created)``."""
        norm_type = str(job_type or "").strip().upper()
        if norm_type not in REGISTERED_JOB_TYPES:
            raise ValueError(f"Unregistered job_type: {job_type!r}")
        norm_status = str(status or JOB_QUEUED).strip().upper()
        if norm_status not in {JOB_PENDING, JOB_QUEUED}:
            raise ValueError(f"Initial job status must be PENDING or QUEUED, got {status!r}")
        idem = str(idempotency_key or "").strip()[:128]
        if not idem:
            raise ValueError("idempotency_key is required")

        existing = self.find_by_idempotency_key(idem, include_expired=False, connection=connection)
        if existing is not None:
            return existing, False

        ts = _now_naive_utc(now)
        sched_ts = _to_naive_utc(scheduled_at) or ts
        exp_ts = _cap_expiry(expires_at, ts)
        job_uid = str(uuid.uuid4())
        clean_payload = sanitize_job_payload(payload)
        capped_attempts = max(1, min(int(max_attempts or 3), 10))
        norm_priority = max(1, min(int(priority or 100), 1000))

        sql = (
            f"INSERT IGNORE INTO `{JOBS_TABLE}` ("
            "`job_uid`, `job_type`, `status`, `priority`, `workbook_id`, `asset_id`, "
            "`run_id`, `owner_user_id`, `idempotency_key`, `payload_json`, "
            "`attempt_count`, `max_attempts`, `scheduled_at`, `next_retry_at`, "
            "`created_at`, `updated_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`"
            ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 0, %s, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED')"
        )
        params = (
            job_uid,
            norm_type,
            norm_status,
            norm_priority,
            workbook_id,
            asset_id,
            run_id,
            owner_user_id,
            idem,
            json.dumps(clean_payload, separators=(",", ":")),
            capped_attempts,
            sched_ts,
            sched_ts,
            ts,
            ts,
            exp_ts,
        )
        affected = self.execute(sql, params, connection=connection)
        row = self.find_by_idempotency_key(idem, include_expired=True, connection=connection)
        if row is None:
            raise DatabaseQueryError("Failed to read enqueued background job.")
        return row, affected > 0

    def find_by_uid(
        self,
        job_uid: str,
        *,
        now: dt.datetime | None = None,
        include_expired: bool = False,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        clauses = ["`job_uid` = %s"]
        params: list[Any] = [str(job_uid).strip()]
        if not include_expired:
            clauses.append(
                "`expires_at` > %s AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED'"
            )
            params.append(_now_naive_utc(now))
        sql = f"SELECT * FROM `{JOBS_TABLE}` WHERE {' AND '.join(clauses)} LIMIT 1"
        return _decode_job(self.fetch_one(sql, tuple(params), connection=connection))

    def find_by_idempotency_key(
        self,
        idempotency_key: str,
        *,
        now: dt.datetime | None = None,
        include_expired: bool = False,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        clauses = ["`idempotency_key` = %s"]
        params: list[Any] = [str(idempotency_key).strip()]
        if not include_expired:
            clauses.append(
                "`expires_at` > %s AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED'"
            )
            params.append(_now_naive_utc(now))
        sql = f"SELECT * FROM `{JOBS_TABLE}` WHERE {' AND '.join(clauses)} LIMIT 1"
        return _decode_job(self.fetch_one(sql, tuple(params), connection=connection))

    def claim_next_job(
        self,
        *,
        worker_id: str,
        lease_seconds: int = 120,
        job_types: Sequence[str] | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        """Atomically claim one eligible job using MySQL 8 `FOR UPDATE SKIP LOCKED`.

        Caller must execute inside a transaction so row locking prevents concurrent
        workers from claiming the same job.
        """
        allowed_types = tuple(
            t for t in (str(x).upper() for x in (job_types or REGISTERED_JOB_TYPES)) if t in REGISTERED_JOB_TYPES
        )
        if not allowed_types:
            return None

        ts = _now_naive_utc(now)
        lease_exp = ts + dt.timedelta(seconds=max(30, min(int(lease_seconds or 120), 600)))
        type_ph = ", ".join(["%s"] * len(allowed_types))
        status_vals = tuple(sorted(CLAIMABLE_JOB_STATUSES))
        status_ph = ", ".join(["%s"] * len(status_vals))

        select_sql = (
            f"SELECT * FROM `{JOBS_TABLE}` "
            f"WHERE `status` IN ({status_ph}) "
            f"AND `job_type` IN ({type_ph}) "
            "AND `scheduled_at` <= %s "
            "AND (`next_retry_at` IS NULL OR `next_retry_at` <= %s) "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' "
            "ORDER BY `priority` ASC, `scheduled_at` ASC, `id` ASC "
            "LIMIT 1 FOR UPDATE SKIP LOCKED"
        )
        candidate = self.fetch_one(
            select_sql,
            (*status_vals, *allowed_types, ts, ts, ts),
            connection=connection,
        )
        if candidate is None:
            return None

        claim_token = uuid.uuid4().hex
        update_sql = (
            f"UPDATE `{JOBS_TABLE}` SET "
            "`status` = %s, `worker_id` = %s, `claim_token` = %s, "
            "`lease_expires_at` = %s, `started_at` = COALESCE(`started_at`, %s), "
            "`attempt_count` = `attempt_count` + 1, `updated_at` = %s "
            f"WHERE `id` = %s AND `status` IN ({status_ph})"
        )
        updated = self.execute(
            update_sql,
            (
                JOB_RUNNING,
                str(worker_id)[:120],
                claim_token,
                lease_exp,
                ts,
                ts,
                candidate["id"],
                *status_vals,
            ),
            connection=connection,
        )
        if updated != 1:
            return None

        candidate["status"] = JOB_RUNNING
        candidate["worker_id"] = str(worker_id)[:120]
        candidate["claim_token"] = claim_token
        candidate["lease_expires_at"] = lease_exp
        candidate["started_at"] = candidate.get("started_at") or ts
        candidate["attempt_count"] = int(candidate.get("attempt_count") or 0) + 1
        candidate["updated_at"] = ts
        return _decode_job(candidate)

    def renew_job_lease(
        self,
        *,
        job_uid: str,
        claim_token: str,
        worker_id: str,
        lease_seconds: int = 120,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        """Extend lease strictly when still owned by `(worker_id, claim_token)`."""
        ts = _now_naive_utc(now)
        lease_exp = ts + dt.timedelta(seconds=max(30, min(int(lease_seconds or 120), 600)))
        sql = (
            f"UPDATE `{JOBS_TABLE}` SET `lease_expires_at` = %s, `updated_at` = %s "
            "WHERE `job_uid` = %s AND `status` = %s "
            "AND `worker_id` = %s AND `claim_token` = %s"
        )
        return (
            self.execute(
                sql,
                (lease_exp, ts, str(job_uid), JOB_RUNNING, str(worker_id)[:120], str(claim_token)),
                connection=connection,
            )
            == 1
        )

    def recover_expired_leases(
        self,
        *,
        now: dt.datetime | None = None,
        limit: int = 100,
        connection: Any | None = None,
    ) -> dict[str, int]:
        """Move crashed `RUNNING` jobs whose lease expired to `RETRY_WAIT` or `FAILED`."""
        ts = _now_naive_utc(now)
        cap = max(1, min(int(limit or 100), 500))

        requeue_sql = (
            f"UPDATE `{JOBS_TABLE}` SET "
            "`status` = %s, `worker_id` = NULL, `claim_token` = NULL, "
            "`lease_expires_at` = NULL, `next_retry_at` = %s, "
            "`last_error_code` = 'LEASE_EXPIRED', "
            "`last_error_summary` = 'Worker lease expired before completion; scheduled for recovery.', "
            "`last_error_retryable` = 1, `updated_at` = %s "
            "WHERE `status` = %s AND `lease_expires_at` IS NOT NULL AND `lease_expires_at` <= %s "
            "AND `attempt_count` < `max_attempts` "
            "LIMIT %s"
        )
        requeued = self.execute(
            requeue_sql,
            (JOB_RETRY_WAIT, ts, ts, JOB_RUNNING, ts, cap),
            connection=connection,
        )

        fail_sql = (
            f"UPDATE `{JOBS_TABLE}` SET "
            "`status` = %s, `worker_id` = NULL, `claim_token` = NULL, "
            "`lease_expires_at` = NULL, `completed_at` = %s, "
            "`last_error_code` = 'LEASE_EXPIRED', "
            "`last_error_summary` = 'Worker lease expired after reaching maximum attempts.', "
            "`last_error_retryable` = 0, `updated_at` = %s "
            "WHERE `status` = %s AND `lease_expires_at` IS NOT NULL AND `lease_expires_at` <= %s "
            "AND `attempt_count` >= `max_attempts` "
            "LIMIT %s"
        )
        failed = self.execute(
            fail_sql,
            (JOB_FAILED, ts, ts, JOB_RUNNING, ts, cap),
            connection=connection,
        )
        return {"requeued": int(requeued), "failed": int(failed)}

    def complete_job(
        self,
        *,
        job_uid: str,
        claim_token: str,
        result_summary: Mapping[str, Any] | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        """Idempotently mark a claimed RUNNING job as COMPLETED."""
        ts = _now_naive_utc(now)
        safe_result = sanitize_job_payload(result_summary) if result_summary is not None else None
        sql = (
            f"UPDATE `{JOBS_TABLE}` SET "
            "`status` = %s, `result_summary_json` = %s, "
            "`completed_at` = %s, `lease_expires_at` = NULL, `claim_token` = NULL, "
            "`last_error_code` = NULL, `last_error_summary` = NULL, `last_error_retryable` = NULL, "
            "`updated_at` = %s "
            "WHERE `job_uid` = %s AND `status` = %s AND `claim_token` = %s"
        )
        return (
            self.execute(
                sql,
                (
                    JOB_COMPLETED,
                    json.dumps(safe_result, separators=(",", ":")) if safe_result is not None else None,
                    ts,
                    ts,
                    str(job_uid),
                    JOB_RUNNING,
                    str(claim_token),
                ),
                connection=connection,
            )
            == 1
        )

    def schedule_retry(
        self,
        *,
        job_uid: str,
        claim_token: str,
        next_retry_at: dt.datetime,
        error_code: str,
        error_summary: str | None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        """Return a RUNNING job to RETRY_WAIT with bounded backoff timestamp."""
        ts = _now_naive_utc(now)
        retry_ts = _to_naive_utc(next_retry_at) or ts
        sql = (
            f"UPDATE `{JOBS_TABLE}` SET "
            "`status` = %s, `next_retry_at` = %s, `worker_id` = NULL, "
            "`claim_token` = NULL, `lease_expires_at` = NULL, "
            "`last_error_code` = %s, `last_error_summary` = %s, `last_error_retryable` = 1, "
            "`updated_at` = %s "
            "WHERE `job_uid` = %s AND `status` = %s AND `claim_token` = %s"
        )
        return (
            self.execute(
                sql,
                (
                    JOB_RETRY_WAIT,
                    retry_ts,
                    str(error_code)[:64],
                    sanitize_job_error(error_summary),
                    ts,
                    str(job_uid),
                    JOB_RUNNING,
                    str(claim_token),
                ),
                connection=connection,
            )
            == 1
        )

    def fail_job(
        self,
        *,
        job_uid: str,
        claim_token: str,
        error_code: str,
        error_summary: str | None,
        retryable: bool = False,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        """Mark a RUNNING job as permanently FAILED."""
        ts = _now_naive_utc(now)
        sql = (
            f"UPDATE `{JOBS_TABLE}` SET "
            "`status` = %s, `completed_at` = %s, `worker_id` = NULL, "
            "`claim_token` = NULL, `lease_expires_at` = NULL, "
            "`last_error_code` = %s, `last_error_summary` = %s, `last_error_retryable` = %s, "
            "`updated_at` = %s "
            "WHERE `job_uid` = %s AND `status` = %s AND `claim_token` = %s"
        )
        return (
            self.execute(
                sql,
                (
                    JOB_FAILED,
                    ts,
                    str(error_code)[:64],
                    sanitize_job_error(error_summary),
                    1 if retryable else 0,
                    ts,
                    str(job_uid),
                    JOB_RUNNING,
                    str(claim_token),
                ),
                connection=connection,
            )
            == 1
        )

    def admin_requeue_job(
        self,
        *,
        job_uid: str,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        """Safely reset a FAILED or CANCELLED job back to QUEUED (admin action)."""
        ts = _now_naive_utc(now)
        allowed = tuple(sorted(REQUEUEABLE_JOB_STATUSES))
        ph = ", ".join(["%s"] * len(allowed))
        sql = (
            f"UPDATE `{JOBS_TABLE}` SET "
            "`status` = %s, `attempt_count` = 0, `next_retry_at` = %s, `scheduled_at` = %s, "
            "`worker_id` = NULL, `claim_token` = NULL, `lease_expires_at` = NULL, "
            "`completed_at` = NULL, `last_error_code` = NULL, `last_error_summary` = NULL, "
            "`last_error_retryable` = NULL, `updated_at` = %s "
            f"WHERE `job_uid` = %s AND `status` IN ({ph}) "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE'"
        )
        return (
            self.execute(sql, (JOB_QUEUED, ts, ts, ts, str(job_uid), *allowed, ts), connection=connection)
            == 1
        )

    def cancel_job(
        self,
        *,
        job_uid: str,
        reason: str | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        """Cancel a PENDING/QUEUED/RETRY_WAIT job safely."""
        ts = _now_naive_utc(now)
        allowed = tuple(sorted(CANCELLABLE_JOB_STATUSES))
        ph = ", ".join(["%s"] * len(allowed))
        sql = (
            f"UPDATE `{JOBS_TABLE}` SET "
            "`status` = %s, `completed_at` = %s, `last_error_code` = 'CANCELLED', "
            "`last_error_summary` = %s, `updated_at` = %s "
            f"WHERE `job_uid` = %s AND `status` IN ({ph})"
        )
        return (
            self.execute(
                sql,
                (JOB_CANCELLED, ts, sanitize_job_error(reason or "Cancelled by administrator."), ts, str(job_uid), *allowed),
                connection=connection,
            )
            == 1
        )

    def list_jobs(
        self,
        *,
        status: str | None = None,
        job_type: str | None = None,
        run_id: str | None = None,
        owner_user_id: int | None = None,
        limit: int = 50,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        clauses = [
            "`expires_at` > %s",
            "`retention_status` = 'ACTIVE'",
            "`scheduled_deletion_status` <> 'DELETED'",
        ]
        params: list[Any] = [ts]

        if status:
            st = str(status).upper()
            if st not in ALL_JOB_STATUSES:
                return []
            clauses.append("`status` = %s")
            params.append(st)
        if job_type:
            jt = str(job_type).upper()
            if jt not in REGISTERED_JOB_TYPES:
                return []
            clauses.append("`job_type` = %s")
            params.append(jt)
        if run_id:
            clauses.append("`run_id` = %s")
            params.append(str(run_id))
        if owner_user_id is not None:
            clauses.append("`owner_user_id` = %s")
            params.append(int(owner_user_id))

        cap = max(1, min(int(limit or 50), 200))
        sql = (
            f"SELECT * FROM `{JOBS_TABLE}` WHERE {' AND '.join(clauses)} "
            "ORDER BY `created_at` DESC, `id` DESC LIMIT %s"
        )
        params.append(cap)
        rows = self.fetch_all(sql, tuple(params), connection=connection)
        return [_decode_job(r) for r in rows if r is not None]

    def summarize_by_run(
        self,
        run_id: str,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[str, int]:
        """Return job counts by status bucket for a single monitoring run."""
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT `status`, COUNT(*) AS `cnt` FROM `{JOBS_TABLE}` "
            "WHERE `run_id` = %s AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "GROUP BY `status`"
        )
        rows = self.fetch_all(sql, (str(run_id), ts), connection=connection)
        counts: dict[str, int] = {s: 0 for s in sorted(ALL_JOB_STATUSES)}
        total = 0
        for row in rows:
            st = str(row.get("status") or "").upper()
            cnt = int(row.get("cnt") or 0)
            if st in counts:
                counts[st] = cnt
            total += cnt
        counts["total_jobs"] = total
        counts["successful_jobs"] = counts[JOB_COMPLETED]
        counts["failed_jobs"] = counts[JOB_FAILED]
        counts["cancelled_jobs"] = counts[JOB_CANCELLED]
        counts["pending_jobs"] = sum(counts[s] for s in ACTIVE_JOB_STATUSES)
        return counts
