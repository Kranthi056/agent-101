"""PyMySQL repository for `monitoring_runs`, `scheduler_leases`, `monitoring_logs`, and `notification_logs`.

Zero SQLAlchemy imports. Reuses the existing Phase 1/3 schema (`003_operational_schema.sql`)
plus additive optional columns from migration `006_monitoring_jobs_schema.sql`.
Enforces strict 10-day retention and lease-generation fencing.
"""

from __future__ import annotations

import datetime as dt
import json
import secrets
from typing import Any, Mapping, Sequence

from app.repositories.base_repository import BaseRepository

RUNS_TABLE = "monitoring_runs"
LEASES_TABLE = "scheduler_leases"
LOGS_TABLE = "monitoring_logs"
NOTIF_TABLE = "notification_logs"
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


def _decode_run(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    out["summary_json"] = _decode_json(out.get("summary_json"), {})
    return out


class MonitoringRepository(BaseRepository):
    """Parameterized MySQL operations over existing monitoring & scheduler tables."""

    TABLE_NAME = RUNS_TABLE
    ALLOWED_TABLES = frozenset({RUNS_TABLE, LEASES_TABLE, LOGS_TABLE, NOTIF_TABLE})
    ALLOWED_COLUMNS = frozenset()

    # ------------------------------------------------------------------
    # Scheduler Leases (distributed lock with ownership_token + generation)
    # ------------------------------------------------------------------

    def get_lease(
        self,
        lease_key: str = "daily_monitoring",
        *,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        sql = f"SELECT * FROM `{LEASES_TABLE}` WHERE `lease_key` = %s LIMIT 1"
        return self.fetch_one(sql, (lease_key,), connection=connection)

    def acquire_lease(
        self,
        *,
        worker_id: str,
        lease_key: str = "daily_monitoring",
        lease_seconds: int = 120,
        configured_time_ist: str = "09:00",
        configured_timezone: str = "Asia/Kolkata",
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Atomically acquire or take over an expired lease with generation fencing."""
        ts = _now_naive_utc(now)
        ttl = max(30, min(int(lease_seconds or 120), 600))
        lease_exp = ts + dt.timedelta(seconds=ttl)
        exp_ts = _cap_expiry(None, ts)
        token = secrets.token_hex(24)

        row = self.fetch_one(
            f"SELECT * FROM `{LEASES_TABLE}` WHERE `lease_key` = %s FOR UPDATE",
            (lease_key,),
            connection=connection,
        )
        if row is None:
            sql = (
                f"INSERT IGNORE INTO `{LEASES_TABLE}` ("
                "`lease_key`, `worker_id`, `ownership_token`, `lease_generation`, "
                "`worker_state`, `last_run_status`, `lease_acquired_at`, `lease_expires_at`, "
                "`heartbeat_at`, `configured_time_ist`, `configured_timezone`, "
                "`created_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`"
                ") VALUES (%s, %s, %s, 1, 'RUNNING', 'NONE', %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED')"
            )
            inserted = self.execute(
                sql,
                (
                    lease_key,
                    str(worker_id)[:120],
                    token,
                    ts,
                    lease_exp,
                    ts,
                    configured_time_ist,
                    configured_timezone,
                    ts,
                    exp_ts,
                ),
                connection=connection,
            )
            if inserted == 1:
                return True, self.get_lease(lease_key, connection=connection)
            row = self.fetch_one(
                f"SELECT * FROM `{LEASES_TABLE}` WHERE `lease_key` = %s FOR UPDATE",
                (lease_key,),
                connection=connection,
            )
            if row is None:
                return False, None

        current_state = str(row.get("worker_state") or "STOPPED").upper()
        current_exp = _to_naive_utc(row.get("lease_expires_at"))
        is_actively_owned = (
            current_state == "RUNNING"
            and current_exp is not None
            and current_exp > ts
            and str(row.get("worker_id") or "") != str(worker_id)[:120]
        )
        if is_actively_owned:
            return False, row

        new_gen = int(row.get("lease_generation") or 0) + 1
        upd_sql = (
            f"UPDATE `{LEASES_TABLE}` SET "
            "`worker_id` = %s, `ownership_token` = %s, `lease_generation` = %s, "
            "`worker_state` = 'RUNNING', `lease_acquired_at` = %s, `lease_expires_at` = %s, "
            "`heartbeat_at` = %s, `configured_time_ist` = %s, `configured_timezone` = %s, "
            "`expires_at` = %s, `retention_status` = 'ACTIVE' "
            "WHERE `lease_key` = %s AND `lease_generation` = %s"
        )
        affected = self.execute(
            upd_sql,
            (
                str(worker_id)[:120],
                token,
                new_gen,
                ts,
                lease_exp,
                ts,
                configured_time_ist,
                configured_timezone,
                exp_ts,
                lease_key,
                int(row.get("lease_generation") or 0),
            ),
            connection=connection,
        )
        if affected != 1:
            return False, self.get_lease(lease_key, connection=connection)
        return True, self.get_lease(lease_key, connection=connection)

    def verify_lease_ownership(
        self,
        *,
        worker_id: str,
        ownership_token: str,
        lease_generation: int,
        lease_key: str = "daily_monitoring",
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT `id` FROM `{LEASES_TABLE}` "
            "WHERE `lease_key` = %s AND `worker_id` = %s "
            "AND `ownership_token` = %s AND `lease_generation` = %s "
            "AND `worker_state` = 'RUNNING' AND `lease_expires_at` > %s LIMIT 1"
        )
        return (
            self.fetch_one(
                sql,
                (lease_key, str(worker_id)[:120], str(ownership_token), int(lease_generation), ts),
                connection=connection,
            )
            is not None
        )

    def renew_lease(
        self,
        *,
        worker_id: str,
        ownership_token: str,
        lease_generation: int,
        lease_key: str = "daily_monitoring",
        lease_seconds: int = 120,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        ts = _now_naive_utc(now)
        lease_exp = ts + dt.timedelta(seconds=max(30, min(int(lease_seconds or 120), 600)))
        exp_ts = _cap_expiry(None, ts)
        sql = (
            f"UPDATE `{LEASES_TABLE}` SET "
            "`heartbeat_at` = %s, `lease_expires_at` = %s, `expires_at` = %s "
            "WHERE `lease_key` = %s AND `worker_id` = %s "
            "AND `ownership_token` = %s AND `lease_generation` = %s "
            "AND `worker_state` = 'RUNNING'"
        )
        return (
            self.execute(
                sql,
                (
                    ts,
                    lease_exp,
                    exp_ts,
                    lease_key,
                    str(worker_id)[:120],
                    str(ownership_token),
                    int(lease_generation),
                ),
                connection=connection,
            )
            == 1
        )

    def record_lease_run_outcome(
        self,
        *,
        worker_id: str,
        ownership_token: str,
        lease_generation: int,
        run_id: str,
        last_run_status: str,
        slot_date_ist: dt.date | None = None,
        workbook_id: str | None = None,
        last_error: str | None = None,
        lease_key: str = "daily_monitoring",
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        ts = _now_naive_utc(now)
        is_success = str(last_run_status or "").upper() == "LAST_RUN_SUCCESS"
        sql = (
            f"UPDATE `{LEASES_TABLE}` SET "
            "`last_run_id` = %s, `last_run_at` = %s, `last_run_status` = %s, "
            "`last_success_at` = CASE WHEN %s = 1 THEN %s ELSE `last_success_at` END, "
            "`last_completed_slot_date_ist` = CASE WHEN %s = 1 AND %s IS NOT NULL THEN %s ELSE `last_completed_slot_date_ist` END, "
            "`last_completed_workbook_id` = CASE WHEN %s = 1 AND %s IS NOT NULL THEN %s ELSE `last_completed_workbook_id` END, "
            "`last_error` = %s "
            "WHERE `lease_key` = %s AND `worker_id` = %s "
            "AND `ownership_token` = %s AND `lease_generation` = %s"
        )
        return (
            self.execute(
                sql,
                (
                    run_id,
                    ts,
                    last_run_status,
                    1 if is_success else 0,
                    ts,
                    1 if is_success else 0,
                    slot_date_ist,
                    slot_date_ist,
                    1 if is_success else 0,
                    workbook_id,
                    workbook_id,
                    (str(last_error)[:500] if last_error else None),
                    lease_key,
                    str(worker_id)[:120],
                    str(ownership_token),
                    int(lease_generation),
                ),
                connection=connection,
            )
            == 1
        )

    def release_lease(
        self,
        *,
        worker_id: str,
        ownership_token: str,
        lease_generation: int,
        worker_state: str = "STOPPED",
        last_error: str | None = None,
        lease_key: str = "daily_monitoring",
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        ts = _now_naive_utc(now)
        safe_state = str(worker_state or "STOPPED").upper()
        if safe_state not in {"STOPPED", "FAILED"}:
            safe_state = "STOPPED"
        sql = (
            f"UPDATE `{LEASES_TABLE}` SET "
            "`worker_state` = %s, `ownership_token` = NULL, `lease_expires_at` = NULL, "
            "`heartbeat_at` = %s, `last_error` = COALESCE(%s, `last_error`) "
            "WHERE `lease_key` = %s AND `worker_id` = %s "
            "AND `ownership_token` = %s AND `lease_generation` = %s"
        )
        return (
            self.execute(
                sql,
                (
                    safe_state,
                    ts,
                    (str(last_error)[:500] if last_error else None),
                    lease_key,
                    str(worker_id)[:120],
                    str(ownership_token),
                    int(lease_generation),
                ),
                connection=connection,
            )
            == 1
        )

    # ------------------------------------------------------------------
    # Monitoring Runs
    # ------------------------------------------------------------------

    def find_run_by_id(
        self,
        run_id: str,
        *,
        now: dt.datetime | None = None,
        include_expired: bool = False,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        clauses = ["`run_id` = %s"]
        params: list[Any] = [str(run_id)]
        if not include_expired:
            clauses.append(
                "`expires_at` > %s AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED'"
            )
            params.append(_now_naive_utc(now))
        return _decode_run(
            self.fetch_one(f"SELECT * FROM `{RUNS_TABLE}` WHERE {' AND '.join(clauses)} LIMIT 1", tuple(params), connection=connection)
        )

    def find_run_by_slot_key(
        self,
        schedule_slot_key: str,
        *,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        return _decode_run(
            self.fetch_one(
                f"SELECT * FROM `{RUNS_TABLE}` WHERE `schedule_slot_key` = %s LIMIT 1",
                (str(schedule_slot_key),),
                connection=connection,
            )
        )

    def create_run(
        self,
        *,
        run_id: str,
        workbook_id: str,
        trigger_source: str,
        schedule_slot_key: str | None = None,
        scheduled_for_date_ist: dt.date | None = None,
        worker_id: str | None = None,
        triggered_by_user_id: int | None = None,
        summary: Mapping[str, Any] | None = None,
        attempt_count: int = 1,
        expires_at: dt.datetime | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[str, Any]:
        ts = _now_naive_utc(now)
        exp_ts = _cap_expiry(expires_at, ts)
        sql = (
            f"INSERT INTO `{RUNS_TABLE}` ("
            "`run_id`, `schedule_slot_key`, `workbook_id`, `trigger_source`, "
            "`scheduled_for_date_ist`, `status`, `started_at`, `worker_id`, "
            "`triggered_by_user_id`, `summary_json`, `attempt_count`, "
            "`created_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`"
            ") VALUES (%s, %s, %s, %s, %s, 'RUNNING', %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED')"
        )
        self.execute(
            sql,
            (
                str(run_id),
                schedule_slot_key,
                workbook_id,
                str(trigger_source).upper()[:16],
                scheduled_for_date_ist,
                ts,
                (str(worker_id)[:120] if worker_id else None),
                triggered_by_user_id,
                json.dumps(dict(summary or {}), separators=(",", ":")),
                max(1, int(attempt_count or 1)),
                ts,
                exp_ts,
            ),
            connection=connection,
        )
        return self.find_run_by_id(run_id, include_expired=True, connection=connection) or {"run_id": run_id}

    def finalize_run(
        self,
        *,
        run_id: str,
        status: str,
        summary: Mapping[str, Any],
        error_message: str | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        ts = _now_naive_utc(now)
        sql = (
            f"UPDATE `{RUNS_TABLE}` SET "
            "`status` = %s, `completed_at` = %s, `summary_json` = %s, `error_message` = %s "
            "WHERE `run_id` = %s"
        )
        return (
            self.execute(
                sql,
                (
                    str(status).upper()[:24],
                    ts,
                    json.dumps(dict(summary), separators=(",", ":")),
                    (str(error_message)[:500] if error_message else None),
                    str(run_id),
                ),
                connection=connection,
            )
            == 1
        )

    def mark_stale_runs_failed(
        self,
        *,
        stale_seconds: int = 900,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        cutoff = ts - dt.timedelta(seconds=max(60, int(stale_seconds or 900)))
        sql = (
            f"UPDATE `{RUNS_TABLE}` SET "
            "`status` = 'FAILED', `completed_at` = %s, "
            "`error_message` = 'Monitoring run timed out before completion.' "
            "WHERE `status` = 'RUNNING' AND `started_at` <= %s"
        )
        return int(self.execute(sql, (ts, cutoff), connection=connection))

    def list_runs(
        self,
        *,
        workbook_id: str | None = None,
        limit: int = 25,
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
        if workbook_id:
            clauses.append("`workbook_id` = %s")
            params.append(workbook_id)
        cap = max(1, min(int(limit or 25), 100))
        params.append(cap)
        sql = (
            f"SELECT * FROM `{RUNS_TABLE}` WHERE {' AND '.join(clauses)} "
            "ORDER BY `started_at` DESC, `id` DESC LIMIT %s"
        )
        rows = self.fetch_all(sql, tuple(params), connection=connection)
        return [_decode_run(r) for r in rows if r is not None]

    # ------------------------------------------------------------------
    # Monitoring Logs (reuses table for Domain, SSL, and Website checks)
    # ------------------------------------------------------------------

    def insert_observation_log(
        self,
        data: Mapping[str, Any],
        *,
        include_phase4_columns: bool = True,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> tuple[int | None, bool]:
        """Insert a monitoring observation idempotently. Returns ``(log_id, inserted)``."""
        ts = _now_naive_utc(now)
        exp_ts = _cap_expiry(data.get("expires_at"), ts)
        check_ts = _to_naive_utc(data.get("check_timestamp")) or ts
        started_ts = _to_naive_utc(data.get("started_at")) or check_ts
        completed_ts = _to_naive_utc(data.get("completed_at")) or ts

        base_cols = [
            "run_id",
            "monitoring_type",
            "trigger_source",
            "workbook_id",
            "asset_id",
            "hostname",
            "started_at",
            "completed_at",
            "check_timestamp",
            "check_status",
            "calculated_status",
            "days_remaining",
            "certificate_issuer",
            "certificate_subject",
            "certificate_serial_number",
            "certificate_fingerprint",
            "certificate_san_names",
            "certificate_issue_date",
            "certificate_expiry_date",
            "hostname_verified",
            "hostname_coverage_status",
            "verification_result",
            "observed_change_detected",
            "pending_update_id",
            "requested_by_user_id",
            "error_message",
            "created_at",
            "expires_at",
            "retention_status",
            "scheduled_deletion_status",
        ]
        values: list[Any] = [
            data.get("run_id"),
            str(data.get("monitoring_type") or "SSL_INSPECTION")[:32],
            str(data.get("trigger_source") or "MANUAL")[:16],
            data.get("workbook_id"),
            int(data["asset_id"]),
            str(data.get("hostname") or "not-recorded")[:255],
            started_ts,
            completed_ts,
            check_ts,
            str(data.get("check_status") or "UNKNOWN")[:32],
            (str(data["calculated_status"])[:32] if data.get("calculated_status") else None),
            data.get("days_remaining"),
            (str(data["certificate_issuer"])[:255] if data.get("certificate_issuer") else None),
            (str(data["certificate_subject"])[:255] if data.get("certificate_subject") else None),
            (str(data["certificate_serial_number"])[:200] if data.get("certificate_serial_number") else None),
            (str(data["certificate_fingerprint"])[:255] if data.get("certificate_fingerprint") else None),
            data.get("certificate_san_names"),
            data.get("certificate_issue_date"),
            data.get("certificate_expiry_date"),
            (1 if data.get("hostname_verified") is True else (0 if data.get("hostname_verified") is False else None)),
            (str(data["hostname_coverage_status"])[:64] if data.get("hostname_coverage_status") else None),
            (str(data["verification_result"])[:64] if data.get("verification_result") else None),
            1 if data.get("observed_change_detected") else 0,
            data.get("pending_update_id"),
            data.get("requested_by_user_id"),
            (str(data["error_message"])[:500] if data.get("error_message") else None),
            ts,
            exp_ts,
            "ACTIVE",
            "SCHEDULED",
        ]

        if include_phase4_columns:
            p4_cols = [
                "idempotency_key",
                "observation_source",
                "confidence_status",
                "requested_url",
                "final_safe_url",
                "http_status_code",
                "response_time_ms",
                "availability_status",
                "error_classification",
                "redirect_count",
            ]
            base_cols.extend(p4_cols)
            values.extend(
                [
                    (str(data["idempotency_key"])[:128] if data.get("idempotency_key") else None),
                    (str(data["observation_source"])[:64] if data.get("observation_source") else None),
                    (str(data["confidence_status"])[:32] if data.get("confidence_status") else None),
                    (str(data["requested_url"])[:500] if data.get("requested_url") else None),
                    (str(data["final_safe_url"])[:500] if data.get("final_safe_url") else None),
                    (int(data["http_status_code"]) if data.get("http_status_code") is not None else None),
                    (int(data["response_time_ms"]) if data.get("response_time_ms") is not None else None),
                    (str(data["availability_status"])[:32] if data.get("availability_status") else None),
                    (str(data["error_classification"])[:64] if data.get("error_classification") else None),
                    (int(data["redirect_count"]) if data.get("redirect_count") is not None else None),
                ]
            )

        col_sql = ", ".join(f"`{c}`" for c in base_cols)
        ph_sql = ", ".join(["%s"] * len(base_cols))
        sql = f"INSERT IGNORE INTO `{LOGS_TABLE}` ({col_sql}) VALUES ({ph_sql})"
        affected = self.execute(sql, tuple(values), connection=connection)
        if affected == 1:
            row = self.fetch_one("SELECT LAST_INSERT_ID() AS `id`", (), connection=connection)
            return (int(row["id"]) if row and row.get("id") else None), True
        return None, False

    def list_logs_for_asset(
        self,
        asset_pk: int,
        *,
        monitoring_type: str | None = None,
        workbook_id: str | None = None,
        limit: int = 25,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        clauses = [
            "`asset_id` = %s",
            "`expires_at` > %s",
            "`retention_status` = 'ACTIVE'",
            "`scheduled_deletion_status` <> 'DELETED'",
        ]
        params: list[Any] = [int(asset_pk), ts]
        if workbook_id:
            clauses.append("(`workbook_id` = %s OR `workbook_id` IS NULL)")
            params.append(workbook_id)
        if monitoring_type:
            clauses.append("`monitoring_type` = %s")
            params.append(str(monitoring_type).upper()[:32])
        cap = max(1, min(int(limit or 25), 100))
        params.append(cap)
        sql = (
            f"SELECT * FROM `{LOGS_TABLE}` WHERE {' AND '.join(clauses)} "
            "ORDER BY `check_timestamp` DESC, `id` DESC LIMIT %s"
        )
        return self.fetch_all(sql, tuple(params), connection=connection)

    def list_logs_for_run(
        self,
        run_id: str,
        *,
        permitted_asset_pks: Sequence[int] | None = None,
        limit: int = 200,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        if permitted_asset_pks is not None and not permitted_asset_pks:
            return []
        ts = _now_naive_utc(now)
        clauses = [
            "`run_id` = %s",
            "`expires_at` > %s",
            "`retention_status` = 'ACTIVE'",
            "`scheduled_deletion_status` <> 'DELETED'",
        ]
        params: list[Any] = [str(run_id), ts]
        if permitted_asset_pks is not None:
            ids = [int(i) for i in permitted_asset_pks]
            ph = ", ".join(["%s"] * len(ids))
            clauses.append(f"`asset_id` IN ({ph})")
            params.extend(ids)
        cap = max(1, min(int(limit or 200), 500))
        params.append(cap)
        sql = (
            f"SELECT * FROM `{LOGS_TABLE}` WHERE {' AND '.join(clauses)} "
            "ORDER BY `check_timestamp` DESC, `id` DESC LIMIT %s"
        )
        return self.fetch_all(sql, tuple(params), connection=connection)

    def list_logs_for_workbook(
        self,
        workbook_id: str,
        *,
        permitted_asset_pks: Sequence[int] | None = None,
        limit: int = 200,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        """List active non-expired monitoring logs scoped to workbook and permitted asset PKs."""
        if permitted_asset_pks is not None and not permitted_asset_pks:
            return []
        ts = _now_naive_utc(now)
        clauses = [
            "`workbook_id` = %s",
            "`expires_at` > %s",
            "`retention_status` = 'ACTIVE'",
            "`scheduled_deletion_status` <> 'DELETED'",
        ]
        params: list[Any] = [str(workbook_id), ts]
        if permitted_asset_pks is not None:
            ids = [int(i) for i in permitted_asset_pks]
            ph = ", ".join(["%s"] * len(ids))
            clauses.append(f"`asset_id` IN ({ph})")
            params.extend(ids)
        cap = max(1, min(int(limit or 200), 1000))
        params.append(cap)
        sql = (
            f"SELECT * FROM `{LOGS_TABLE}` WHERE {' AND '.join(clauses)} "
            "ORDER BY `check_timestamp` DESC, `id` DESC LIMIT %s"
        )
        return self.fetch_all(sql, tuple(params), connection=connection)

    # ------------------------------------------------------------------
    # Internal Dashboard Reminder Logs (deduplicated)
    # ------------------------------------------------------------------

    def insert_dashboard_reminder(
        self,
        *,
        asset_pk: int,
        notification_type: str,
        expiry_cycle: str,
        notification_stage: str,
        expires_at: dt.datetime | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> bool:
        ts = _now_naive_utc(now)
        exp_ts = _cap_expiry(expires_at, ts)
        sql = (
            f"INSERT IGNORE INTO `{NOTIF_TABLE}` ("
            "`asset_id`, `notification_type`, `expiry_cycle`, `notification_stage`, "
            "`recipient`, `channel`, `delivery_status`, `sent_at`, "
            "`created_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`"
            ") VALUES (%s, %s, %s, %s, 'system:dashboard', 'DASHBOARD', 'PENDING', NULL, %s, %s, 'ACTIVE', 'SCHEDULED')"
        )
        return (
            self.execute(
                sql,
                (int(asset_pk), notification_type[:64], expiry_cycle[:64], notification_stage[:64], ts, exp_ts),
                connection=connection,
            )
            == 1
        )
