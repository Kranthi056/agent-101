"""PyMySQL repository for `pending_updates` (Phase 3 — zero SQLAlchemy imports).

Includes atomic conditional status claiming to prevent concurrent double-approve,
double-reject, or post-expiry mutations, plus optional optimistic `version` checks.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any, Mapping, Sequence

from app.repositories.base_repository import BaseRepository
from database.exceptions import DatabaseQueryError

PENDING_TABLE = "pending_updates"

TERMINAL_PENDING_STATUSES: tuple[str, ...] = (
    "VERIFIED",
    "APPLIED",
    "REJECTED",
    "CANCELLED",
    "CANCELLED_BY_USER",
    "AUTO_EXPIRED",
)

PENDING_INSERTABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "update_id",
        "workbook_id",
        "asset_id",
        "target_asset_code",
        "organisation",
        "hostname_or_domain",
        "received_at",
        "source_channel",
        "sender_identity",
        "update_type",
        "asset_type",
        "field_name",
        "previous_value",
        "proposed_value",
        "previous_expiry_date",
        "parsed_renewal_start_date",
        "parsed_expiry_date",
        "proposed_registrar",
        "proposed_renewal_cost",
        "proposed_currency",
        "proposed_auto_renew",
        "transaction_reference",
        "evidence_reference",
        "processing_status",
        "submitted_by_user_id",
        "reviewer_id",
        "confirmation_timestamp",
        "rejection_reason",
        "cancelled_by_user_id",
        "cancelled_at",
        "cancellation_reason",
        "notes",
        "extra_fields_json",
        "created_at",
        "expires_at",
        "retention_status",
        "scheduled_deletion_status",
    }
)

PENDING_CLAIM_UPDATABLE: frozenset[str] = frozenset(
    {
        "processing_status",
        "reviewer_id",
        "confirmation_timestamp",
        "rejection_reason",
        "cancelled_by_user_id",
        "cancelled_at",
        "cancellation_reason",
        "notes",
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


def _decode_pending(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    extra = out.get("extra_fields_json")
    if isinstance(extra, str):
        try:
            out["extra_fields_json"] = json.loads(extra) if extra else {}
        except ValueError:
            out["extra_fields_json"] = {}
    elif extra is None:
        out["extra_fields_json"] = {}
    return out


class PendingUpdateRepository(BaseRepository):
    """Parameterized MySQL queries for `pending_updates`."""

    TABLE_NAME = PENDING_TABLE
    ALLOWED_TABLES = frozenset({PENDING_TABLE})
    ALLOWED_COLUMNS = PENDING_INSERTABLE_COLUMNS | {"id", "version"}

    def find_by_id(
        self,
        pending_id: int,
        *,
        workbook_id: str | None = None,
        now: dt.datetime | None = None,
        include_expired: bool = False,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        clauses = ["`id` = %s"]
        params: list[Any] = [int(pending_id)]
        if workbook_id is not None:
            clauses.append("`workbook_id` = %s")
            params.append(workbook_id)
        if not include_expired:
            clauses.append(
                "`expires_at` > %s AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED'"
            )
            params.append(_now_naive_utc(now))
        sql = f"SELECT * FROM `{PENDING_TABLE}` WHERE {' AND '.join(clauses)} LIMIT 1"
        return _decode_pending(self.fetch_one(sql, tuple(params), connection=connection))

    def find_by_update_id(
        self,
        workbook_id: str,
        update_id: str,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT * FROM `{PENDING_TABLE}` "
            "WHERE `workbook_id` = %s AND `update_id` = %s "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' LIMIT 1"
        )
        return _decode_pending(self.fetch_one(sql, (workbook_id, update_id, ts), connection=connection))

    def list_by_workbook(
        self,
        workbook_id: str,
        *,
        status: str | None = None,
        update_type: str | None = None,
        permitted_asset_codes: set[str] | frozenset[str] | None = None,
        limit: int | None = None,
        offset: int = 0,
        now: dt.datetime | None = None,
        include_expired: bool = False,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        if permitted_asset_codes is not None and not permitted_asset_codes:
            return []
        clauses = ["`workbook_id` = %s"]
        params: list[Any] = [workbook_id]
        if not include_expired:
            clauses.append(
                "`expires_at` > %s AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED'"
            )
            params.append(_now_naive_utc(now))
        if permitted_asset_codes is not None:
            codes = sorted(str(c) for c in permitted_asset_codes if c)
            placeholders = ", ".join(["%s"] * len(codes))
            clauses.append(f"`target_asset_code` IN ({placeholders})")
            params.extend(codes)
        if status:
            clauses.append("`processing_status` = %s")
            params.append(status.strip().upper())
        if update_type:
            clauses.append("`update_type` = %s")
            params.append(update_type.strip().upper())

        sql = f"SELECT * FROM `{PENDING_TABLE}` WHERE {' AND '.join(clauses)} ORDER BY `received_at` DESC"
        if limit is not None:
            sql += " LIMIT %s OFFSET %s"
            params.extend([max(1, min(int(limit), 1000)), max(0, int(offset))])
        return [_decode_pending(r) for r in self.fetch_all(sql, tuple(params), connection=connection) if r]

    def list_open_for_workbook(
        self,
        workbook_id: str,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        placeholders = ", ".join(["%s"] * len(TERMINAL_PENDING_STATUSES))
        sql = (
            f"SELECT * FROM `{PENDING_TABLE}` "
            f"WHERE `workbook_id` = %s AND `processing_status` NOT IN ({placeholders}) "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' "
            "ORDER BY `received_at` DESC"
        )
        return [
            _decode_pending(r)
            for r in self.fetch_all(sql, (workbook_id, *TERMINAL_PENDING_STATUSES, ts), connection=connection)
            if r
        ]

    def list_by_asset_code(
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
            f"SELECT * FROM `{PENDING_TABLE}` "
            "WHERE `workbook_id` = %s AND `target_asset_code` = %s "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' "
            "ORDER BY `received_at` DESC LIMIT %s"
        )
        return [
            _decode_pending(r)
            for r in self.fetch_all(sql, (workbook_id, asset_code, ts, max(1, min(int(limit), 200))), connection=connection)
            if r
        ]

    def create_pending_update(
        self,
        data: Mapping[str, Any],
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        payload: dict[str, Any] = {}
        for col, val in data.items():
            if col not in PENDING_INSERTABLE_COLUMNS:
                raise DatabaseQueryError(f"Unsupported pending_updates column: {col}")
            if col == "extra_fields_json":
                payload[col] = json.dumps(dict(val) if val else {})
            elif col in {"received_at", "confirmation_timestamp", "cancelled_at", "created_at", "expires_at"}:
                payload[col] = _to_naive_utc(val) if isinstance(val, dt.datetime) else val
            else:
                payload[col] = val

        for req in ("update_id", "workbook_id", "target_asset_code", "update_type", "processing_status", "expires_at"):
            if not payload.get(req):
                raise DatabaseQueryError(f"Missing required pending_updates column: {req}")

        payload.setdefault("received_at", ts)
        payload.setdefault("created_at", ts)
        payload.setdefault("source_channel", "WORKBOOK_UPLOAD")
        payload.setdefault("extra_fields_json", "{}")
        payload.setdefault("retention_status", "ACTIVE")
        payload.setdefault("scheduled_deletion_status", "SCHEDULED")

        cols = list(payload.keys())
        col_sql = ", ".join(self.quote_column(c) for c in cols)
        placeholders = ", ".join(["%s"] * len(cols))
        sql = f"INSERT INTO `{PENDING_TABLE}` ({col_sql}) VALUES ({placeholders})"
        return self.execute_insert(sql, tuple(payload[c] for c in cols), connection=connection)

    def atomic_claim_status(
        self,
        pending_id: int,
        workbook_id: str,
        *,
        updates: Mapping[str, Any],
        terminal_statuses: Sequence[str] = TERMINAL_PENDING_STATUSES,
        expected_version: int | None = None,
        bump_version: bool = False,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        if not updates or "processing_status" not in updates:
            raise DatabaseQueryError("atomic_claim_status requires processing_status in updates.")
        ts = _now_naive_utc(now)
        set_parts: list[str] = []
        params: list[Any] = []
        for col, val in updates.items():
            if col not in PENDING_CLAIM_UPDATABLE:
                raise DatabaseQueryError(f"Column not allowed in atomic_claim_status: {col}")
            set_parts.append(f"{self.quote_column(col)} = %s")
            params.append(_to_naive_utc(val) if isinstance(val, dt.datetime) else val)

        if bump_version or expected_version is not None:
            set_parts.append("`version` = `version` + 1")

        term_list = tuple(terminal_statuses) or TERMINAL_PENDING_STATUSES
        term_placeholders = ", ".join(["%s"] * len(term_list))
        where_parts = [
            "`id` = %s",
            "`workbook_id` = %s",
            f"`processing_status` NOT IN ({term_placeholders})",
            "`expires_at` > %s",
            "`retention_status` = 'ACTIVE'",
            "`scheduled_deletion_status` <> 'DELETED'",
        ]
        params.extend([int(pending_id), workbook_id, *term_list, ts])
        if expected_version is not None:
            where_parts.append("`version` = %s")
            params.append(int(expected_version))

        sql = f"UPDATE `{PENDING_TABLE}` SET {', '.join(set_parts)} WHERE {' AND '.join(where_parts)}"
        return self.execute(sql, tuple(params), connection=connection)

    def mark_applied(
        self,
        pending_id: int,
        workbook_id: str,
        *,
        reviewer_id: int | None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        return self.atomic_claim_status(
            pending_id,
            workbook_id,
            updates={
                "processing_status": "APPLIED",
                "reviewer_id": reviewer_id,
                "confirmation_timestamp": ts,
            },
            now=ts,
            connection=connection,
        )

    def count_by_workbook(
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
        sql = f"SELECT COUNT(*) AS `cnt` FROM `{PENDING_TABLE}` WHERE {' AND '.join(clauses)}"
        row = self.fetch_one(sql, tuple(params), connection=connection)
        return int(row["cnt"]) if row and row.get("cnt") is not None else 0

    def delete_by_workbook(
        self,
        workbook_id: str,
        *,
        connection: Any | None = None,
    ) -> int:
        sql = f"DELETE FROM `{PENDING_TABLE}` WHERE `workbook_id` = %s"
        return self.execute(sql, (workbook_id,), connection=connection)
