"""PyMySQL repository for `renewal_verification_cases`, `renewal_events`, and `incoming_renewal_messages`."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any, Mapping

from app.repositories.base_repository import BaseRepository
from database.exceptions import DatabaseQueryError

VERIFICATION_CASES_TABLE = "renewal_verification_cases"
RENEWAL_EVENTS_TABLE = "renewal_events"
INCOMING_MESSAGES_TABLE = "incoming_renewal_messages"

ALLOWED_RENEWAL_TYPES = frozenset({"DOMAIN", "SSL"})

RENEWAL_EVENT_INSERTABLE: frozenset[str] = frozenset(
    {
        "event_id",
        "workbook_id",
        "asset_id",
        "asset_code",
        "organisation",
        "hostname_or_root_domain",
        "asset_type",
        "renewal_type",
        "previous_issue_or_start_date",
        "previous_expiry_date",
        "new_issue_or_start_date",
        "new_expiry_date",
        "effective_renewal_date",
        "source_channel",
        "authorised_sender",
        "verification_method",
        "confirmation_status",
        "provider",
        "renewal_cost",
        "currency",
        "invoice_reference",
        "pending_update_id",
        "related_update_code",
        "approved_by_user_id",
        "approved_by_email",
        "approval_timestamp",
        "notes",
        "extra_fields_json",
        "created_at",
        "expires_at",
        "retention_status",
        "scheduled_deletion_status",
    }
)


def _to_naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def _now_naive_utc(now: dt.datetime | None = None) -> dt.datetime:
    return _to_naive_utc(now) or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def _decode_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (list, dict)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value) if value else default
        except ValueError:
            return default
    return default


def _decode_case(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    out["evidence_references_json"] = _decode_json(out.get("evidence_references_json"), [])
    out["observed_evidence_json"] = _decode_json(out.get("observed_evidence_json"), {})
    return out


def _decode_renewal(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    out["extra_fields_json"] = _decode_json(out.get("extra_fields_json"), {})
    return out


class VerificationRepository(BaseRepository):
    """Parameterized MySQL queries for verification cases and renewal events (strict 10-day retention)."""

    TABLE_NAME = VERIFICATION_CASES_TABLE
    ALLOWED_TABLES = frozenset({VERIFICATION_CASES_TABLE, RENEWAL_EVENTS_TABLE, INCOMING_MESSAGES_TABLE})
    ALLOWED_COLUMNS = RENEWAL_EVENT_INSERTABLE | {"id"}

    # --- Renewal Verification Cases ---
    def create_verification_case(
        self,
        data: Mapping[str, Any],
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        renewal_type = str(data.get("renewal_type") or "").strip().upper()
        if renewal_type not in ALLOWED_RENEWAL_TYPES:
            raise DatabaseQueryError(f"Unsupported renewal_type: {renewal_type}. Expected DOMAIN or SSL.")
        ts = _now_naive_utc(now)
        sql = (
            f"INSERT INTO `{VERIFICATION_CASES_TABLE}` "
            "(`case_code`, `workbook_id`, `asset_id`, `pending_update_id`, `latest_message_id`, "
            "`contact_id`, `renewal_event_id`, `renewal_type`, `original_expiry_date`, "
            "`claimed_renewal_date`, `claimed_new_expiry_date`, `expected_completion_date`, "
            "`extracted_status`, `explanation`, `evidence_references_json`, `verification_status`, "
            "`max_attempts`, `next_verification_at`, `created_at`, `updated_at`, `expires_at`, "
            "`retention_status`, `scheduled_deletion_status`) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED')"
        )
        return self.execute_insert(
            sql,
            (
                str(data["case_code"])[:64],
                str(data["workbook_id"]),
                int(data["asset_id"]),
                data.get("pending_update_id"),
                data.get("latest_message_id"),
                data.get("contact_id"),
                data.get("renewal_event_id"),
                renewal_type,
                data.get("original_expiry_date"),
                data.get("claimed_renewal_date"),
                data.get("claimed_new_expiry_date"),
                data.get("expected_completion_date"),
                data.get("extracted_status"),
                data.get("explanation"),
                json.dumps(list(data.get("evidence_references_json") or [])),
                str(data.get("verification_status") or "AWAITING_VERIFICATION"),
                int(data.get("max_attempts") or 5),
                _to_naive_utc(data.get("next_verification_at")),
                ts,
                ts,
                _to_naive_utc(data["expires_at"]),
            ),
            connection=connection,
        )

    def find_case_by_id(
        self,
        case_id: int,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT * FROM `{VERIFICATION_CASES_TABLE}` "
            "WHERE `id` = %s AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' LIMIT 1"
        )
        return _decode_case(self.fetch_one(sql, (int(case_id), ts), connection=connection))

    def find_case_by_code(
        self,
        case_code: str,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT * FROM `{VERIFICATION_CASES_TABLE}` "
            "WHERE `case_code` = %s AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' LIMIT 1"
        )
        return _decode_case(self.fetch_one(sql, (case_code, ts), connection=connection))

    def list_cases_by_asset(
        self,
        asset_id: int,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT * FROM `{VERIFICATION_CASES_TABLE}` "
            "WHERE `asset_id` = %s AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' "
            "ORDER BY `created_at` DESC"
        )
        return [_decode_case(r) for r in self.fetch_all(sql, (int(asset_id), ts), connection=connection) if r]

    def list_cases_by_workbook(
        self,
        workbook_id: str,
        *,
        status_filter: str | None = None,
        renewal_type: str | None = None,
        limit: int = 100,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        clauses = [
            "`workbook_id` = %s",
            "`expires_at` > %s",
            "`retention_status` = 'ACTIVE'",
            "`scheduled_deletion_status` <> 'DELETED'",
        ]
        params: list[Any] = [workbook_id, ts]
        if status_filter:
            clauses.append("`verification_status` = %s")
            params.append(status_filter.strip().upper())
        if renewal_type:
            clauses.append("`renewal_type` = %s")
            params.append(renewal_type.strip().upper())
        params.append(max(1, min(int(limit), 500)))
        sql = (
            f"SELECT * FROM `{VERIFICATION_CASES_TABLE}` "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY `created_at` DESC LIMIT %s"
        )
        return [_decode_case(r) for r in self.fetch_all(sql, tuple(params), connection=connection) if r]

    def claim_case_for_worker(
        self,
        case_id: int,
        *,
        worker_id: str,
        claim_token: str,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        sql = (
            f"UPDATE `{VERIFICATION_CASES_TABLE}` "
            "SET `worker_id` = %s, `claim_token` = %s, `claimed_at` = %s, "
            "`attempt_count` = `attempt_count` + 1, `updated_at` = %s "
            "WHERE `id` = %s AND `claim_token` IS NULL "
            "AND `verification_status` = 'AWAITING_VERIFICATION' "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED'"
        )
        return self.execute(sql, (worker_id[:120], claim_token[:64], ts, ts, int(case_id), ts), connection=connection)

    def complete_case(
        self,
        case_id: int,
        *,
        verification_status: str,
        outcome_code: str | None = None,
        outcome_reason: str | None = None,
        verification_source: str | None = None,
        observed_expiry_date: dt.date | None = None,
        observed_evidence: Mapping[str, Any] | None = None,
        claim_token: str | None = None,
        renewal_event_id: int | None = None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        clauses = ["`id` = %s"]
        where_params: list[Any] = [int(case_id)]
        if claim_token is not None:
            clauses.append("`claim_token` = %s")
            where_params.append(claim_token)
        sql = (
            f"UPDATE `{VERIFICATION_CASES_TABLE}` SET "
            "`verification_status` = %s, `outcome_code` = %s, `outcome_reason` = %s, "
            "`verification_source` = %s, `observed_expiry_date` = %s, "
            "`observed_evidence_json` = %s, `renewal_event_id` = COALESCE(%s, `renewal_event_id`), "
            "`last_verified_at` = %s, `claim_token` = NULL, `updated_at` = %s "
            f"WHERE {' AND '.join(clauses)}"
        )
        return self.execute(
            sql,
            (
                verification_status,
                outcome_code,
                (outcome_reason or "")[:500] if outcome_reason else None,
                verification_source,
                observed_expiry_date,
                json.dumps(dict(observed_evidence or {})),
                renewal_event_id,
                ts,
                ts,
                *where_params,
            ),
            connection=connection,
        )

    # --- Incoming Messages (read helper) ---
    def find_incoming_message_by_id(
        self,
        message_id: int,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT * FROM `{INCOMING_MESSAGES_TABLE}` "
            "WHERE `id` = %s AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' LIMIT 1"
        )
        return self.fetch_one(sql, (int(message_id), ts), connection=connection)

    def list_incoming_messages(
        self,
        *,
        limit: int = 100,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        safe_limit = max(1, min(int(limit), 500))
        sql = (
            f"SELECT `id`, `gmail_message_id`, `gmail_thread_id`, `sender_email`, `raw_subject`, "
            "`contact_id`, `auth_result`, `rejection_reason`, `response_category`, "
            "`matched_workbook_id`, `matched_asset_id`, `renewal_type`, `processing_status`, "
            "`attachment_rejected_count`, `received_at`, `expires_at`, `retention_status` "
            f"FROM `{INCOMING_MESSAGES_TABLE}` "
            "WHERE `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' "
            "ORDER BY `received_at` DESC LIMIT %s"
        )
        return [r for r in self.fetch_all(sql, (ts, safe_limit), connection=connection) if r]

    # --- Renewal Events (strict 10-day retention — NO permanent history!) ---
    def create_renewal_event(
        self,
        data: Mapping[str, Any],
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        payload: dict[str, Any] = {}
        for col, val in data.items():
            if col not in RENEWAL_EVENT_INSERTABLE:
                raise DatabaseQueryError(f"Unsupported renewal_events column: {col}")
            if col == "extra_fields_json":
                payload[col] = json.dumps(dict(val) if val else {})
            elif col in {"approval_timestamp", "created_at", "expires_at"}:
                payload[col] = _to_naive_utc(val) if isinstance(val, dt.datetime) else val
            else:
                payload[col] = val

        for req in ("event_id", "workbook_id", "asset_code", "renewal_type", "effective_renewal_date", "expires_at"):
            if not payload.get(req):
                raise DatabaseQueryError(f"Missing required renewal_events column: {req}")

        payload.setdefault("confirmation_status", "CONFIRMED")
        payload.setdefault("extra_fields_json", "{}")
        payload.setdefault("created_at", ts)
        payload.setdefault("retention_status", "ACTIVE")
        payload.setdefault("scheduled_deletion_status", "SCHEDULED")

        cols = list(payload.keys())
        col_sql = ", ".join(self.quote_column(c) for c in cols)
        placeholders = ", ".join(["%s"] * len(cols))
        sql = f"INSERT INTO `{RENEWAL_EVENTS_TABLE}` ({col_sql}) VALUES ({placeholders})"
        return self.execute_insert(sql, tuple(payload[c] for c in cols), connection=connection)

    def find_renewal_event_by_event_id(
        self,
        workbook_id: str,
        event_id: str,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT * FROM `{RENEWAL_EVENTS_TABLE}` "
            "WHERE `workbook_id` = %s AND `event_id` = %s "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' LIMIT 1"
        )
        return _decode_renewal(self.fetch_one(sql, (workbook_id, event_id, ts), connection=connection))

    def list_renewal_events_by_workbook(
        self,
        workbook_id: str,
        *,
        now: dt.datetime | None = None,
        include_expired: bool = False,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["`workbook_id` = %s"]
        params: list[Any] = [workbook_id]
        if not include_expired:
            clauses.append(
                "`expires_at` > %s AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED'"
            )
            params.append(_now_naive_utc(now))
        sql = (
            f"SELECT * FROM `{RENEWAL_EVENTS_TABLE}` WHERE {' AND '.join(clauses)} "
            "ORDER BY `effective_renewal_date` ASC, `created_at` ASC"
        )
        return [_decode_renewal(r) for r in self.fetch_all(sql, tuple(params), connection=connection) if r]

    def list_renewal_events_by_asset(
        self,
        workbook_id: str,
        asset_code: str,
        *,
        limit: int = 10,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT * FROM `{RENEWAL_EVENTS_TABLE}` "
            "WHERE `workbook_id` = %s AND `asset_code` = %s "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' "
            "ORDER BY `effective_renewal_date` DESC, `created_at` DESC LIMIT %s"
        )
        return [
            _decode_renewal(r)
            for r in self.fetch_all(sql, (workbook_id, asset_code, ts, max(1, min(int(limit), 200))), connection=connection)
            if r
        ]

    def count_renewals_by_workbook(
        self,
        workbook_id: str,
        *,
        include_expired: bool = False,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        clauses = ["`workbook_id` = %s"]
        params: list[Any] = [workbook_id]
        if not include_expired:
            clauses.append(
                "`expires_at` > %s AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED'"
            )
            params.append(_now_naive_utc(now))
        sql = f"SELECT COUNT(*) AS `cnt` FROM `{RENEWAL_EVENTS_TABLE}` WHERE {' AND '.join(clauses)}"
        row = self.fetch_one(sql, tuple(params), connection=connection)
        return int(row["cnt"]) if row and row.get("cnt") is not None else 0

    def delete_renewals_by_workbook(
        self,
        workbook_id: str,
        *,
        connection: Any | None = None,
    ) -> int:
        sql = f"DELETE FROM `{RENEWAL_EVENTS_TABLE}` WHERE `workbook_id` = %s"
        return self.execute(sql, (workbook_id,), connection=connection)
