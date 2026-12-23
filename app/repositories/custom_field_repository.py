"""PyMySQL repository for `custom_field_definitions` and `asset_custom_field_values` (Phase 3)."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any, Mapping, Sequence

from app.repositories.base_repository import BaseRepository
from database.exceptions import DatabaseQueryError

CF_DEFS_TABLE = "custom_field_definitions"
CF_VALUES_TABLE = "asset_custom_field_values"

CF_DEF_COLUMNS: frozenset[str] = frozenset(
    {
        "id",
        "field_key",
        "original_header",
        "display_name",
        "description",
        "data_type",
        "allowed_options_json",
        "status",
        "source_sheet",
        "sample_values_json",
        "is_monitoring_enabled",
        "monitoring_purpose",
        "verification_method",
        "notification_rules_json",
        "defined_by_user_id",
        "created_at",
        "updated_at",
        "expires_at",
        "retention_status",
        "scheduled_deletion_status",
    }
)

CF_DEF_UPDATABLE: frozenset[str] = CF_DEF_COLUMNS - {"id", "field_key", "created_at"}


def _to_naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def _now_naive_utc(now: dt.datetime | None = None) -> dt.datetime:
    return _to_naive_utc(now) or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def _decode_json_field(value: Any, default: Any) -> Any:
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


def _decode_def(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    out["allowed_options_json"] = _decode_json_field(out.get("allowed_options_json"), [])
    out["sample_values_json"] = _decode_json_field(out.get("sample_values_json"), [])
    out["notification_rules_json"] = _decode_json_field(out.get("notification_rules_json"), {})
    out["is_monitoring_enabled"] = bool(out.get("is_monitoring_enabled"))
    return out


class CustomFieldRepository(BaseRepository):
    """Parameterized MySQL queries for custom field definitions and EAV values."""

    TABLE_NAME = CF_DEFS_TABLE
    ALLOWED_TABLES = frozenset({CF_DEFS_TABLE, CF_VALUES_TABLE})
    ALLOWED_COLUMNS = CF_DEF_COLUMNS

    def find_definition_by_id(
        self,
        field_id: int,
        *,
        now: dt.datetime | None = None,
        include_expired: bool = False,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        clauses = ["`id` = %s"]
        params: list[Any] = [int(field_id)]
        if not include_expired:
            clauses.append(
                "`expires_at` > %s AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED'"
            )
            params.append(_now_naive_utc(now))
        sql = f"SELECT * FROM `{CF_DEFS_TABLE}` WHERE {' AND '.join(clauses)} LIMIT 1"
        return _decode_def(self.fetch_one(sql, tuple(params), connection=connection))

    def find_definition_by_key(
        self,
        field_key: str,
        *,
        now: dt.datetime | None = None,
        include_expired: bool = False,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        clauses = ["`field_key` = %s"]
        params: list[Any] = [field_key]
        if not include_expired:
            clauses.append(
                "`expires_at` > %s AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED'"
            )
            params.append(_now_naive_utc(now))
        sql = f"SELECT * FROM `{CF_DEFS_TABLE}` WHERE {' AND '.join(clauses)} LIMIT 1"
        return _decode_def(self.fetch_one(sql, tuple(params), connection=connection))

    def list_definitions(
        self,
        *,
        include_archived: bool = False,
        approved_only: bool = False,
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
        if approved_only:
            clauses.append("`status` = 'APPROVED'")
        elif not include_archived:
            clauses.append("`status` <> 'ARCHIVED'")
        sql = (
            f"SELECT * FROM `{CF_DEFS_TABLE}` WHERE {' AND '.join(clauses)} "
            "ORDER BY `status` ASC, `display_name` ASC"
        )
        return [_decode_def(r) for r in self.fetch_all(sql, tuple(params), connection=connection) if r]

    def create_definition(
        self,
        data: Mapping[str, Any],
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        payload = {
            "field_key": str(data["field_key"]),
            "original_header": str(data["original_header"])[:200],
            "display_name": str(data.get("display_name") or data["original_header"])[:200],
            "description": data.get("description"),
            "data_type": str(data.get("data_type") or "text"),
            "allowed_options_json": json.dumps(list(data.get("allowed_options_json") or [])),
            "status": str(data.get("status") or "DETECTED_UNMAPPED"),
            "source_sheet": str(data.get("source_sheet") or "Current")[:120],
            "sample_values_json": json.dumps(list(data.get("sample_values_json") or [])),
            "is_monitoring_enabled": 1 if data.get("is_monitoring_enabled") else 0,
            "monitoring_purpose": data.get("monitoring_purpose"),
            "verification_method": data.get("verification_method"),
            "notification_rules_json": json.dumps(dict(data.get("notification_rules_json") or {})),
            "defined_by_user_id": data.get("defined_by_user_id"),
            "created_at": _to_naive_utc(data.get("created_at")) or ts,
            "updated_at": _to_naive_utc(data.get("updated_at")) or ts,
            "expires_at": _to_naive_utc(data["expires_at"]),
            "retention_status": str(data.get("retention_status") or "ACTIVE"),
            "scheduled_deletion_status": str(data.get("scheduled_deletion_status") or "SCHEDULED"),
        }
        cols = list(payload.keys())
        col_sql = ", ".join(self.quote_column(c) for c in cols)
        placeholders = ", ".join(["%s"] * len(cols))
        sql = f"INSERT INTO `{CF_DEFS_TABLE}` ({col_sql}) VALUES ({placeholders})"
        return self.execute_insert(sql, tuple(payload[c] for c in cols), connection=connection)

    def update_definition(
        self,
        field_id: int,
        updates: Mapping[str, Any],
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        if not updates:
            return 0
        ts = _now_naive_utc(now)
        clean: dict[str, Any] = {}
        for col, val in updates.items():
            if col not in CF_DEF_UPDATABLE:
                raise DatabaseQueryError(f"Unsupported custom field definition column: {col}")
            if col in {"allowed_options_json", "sample_values_json"}:
                clean[col] = json.dumps(list(val or []))
            elif col == "notification_rules_json":
                clean[col] = json.dumps(dict(val or {}))
            elif col == "is_monitoring_enabled":
                clean[col] = 1 if val else 0
            elif col in {"updated_at", "expires_at"}:
                clean[col] = _to_naive_utc(val) if isinstance(val, dt.datetime) else val
            else:
                clean[col] = val
        clean.setdefault("updated_at", ts)
        set_sql = ", ".join(f"{self.quote_column(c)} = %s" for c in clean)
        sql = f"UPDATE `{CF_DEFS_TABLE}` SET {set_sql} WHERE `id` = %s"
        return self.execute(sql, (*clean.values(), int(field_id)), connection=connection)

    def archive_definition(
        self,
        field_id: int,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        return self.update_definition(
            field_id,
            {"status": "ARCHIVED", "is_monitoring_enabled": False},
            now=now,
            connection=connection,
        )

    def upsert_value(
        self,
        *,
        workbook_id: str,
        asset_id: int,
        field_definition_id: int,
        value_text: str | None = None,
        value_number: float | None = None,
        value_date: dt.date | None = None,
        value_datetime_iso: str | None = None,
        value_bool: bool | None = None,
        value_raw: str | None = None,
        validation_error: str | None = None,
        expires_at: dt.datetime,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        exp = _to_naive_utc(expires_at)
        if exp is None:
            raise DatabaseQueryError("expires_at is required for custom field values.")
        bool_int = None if value_bool is None else (1 if value_bool else 0)
        sql = (
            f"INSERT INTO `{CF_VALUES_TABLE}` "
            "(`workbook_id`, `asset_id`, `field_definition_id`, `value_text`, `value_number`, "
            "`value_date`, `value_datetime_iso`, `value_bool`, `value_raw`, `validation_error`, "
            "`created_at`, `updated_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED') "
            "ON DUPLICATE KEY UPDATE "
            "`workbook_id` = VALUES(`workbook_id`), "
            "`value_text` = VALUES(`value_text`), "
            "`value_number` = VALUES(`value_number`), "
            "`value_date` = VALUES(`value_date`), "
            "`value_datetime_iso` = VALUES(`value_datetime_iso`), "
            "`value_bool` = VALUES(`value_bool`), "
            "`value_raw` = VALUES(`value_raw`), "
            "`validation_error` = VALUES(`validation_error`), "
            "`updated_at` = VALUES(`updated_at`), "
            "`expires_at` = VALUES(`expires_at`), "
            "`retention_status` = 'ACTIVE', "
            "`scheduled_deletion_status` = 'SCHEDULED'"
        )
        return self.execute_insert(
            sql,
            (
                workbook_id,
                int(asset_id),
                int(field_definition_id),
                value_text,
                value_number,
                value_date,
                value_datetime_iso,
                bool_int,
                value_raw,
                validation_error,
                ts,
                ts,
                exp,
            ),
            connection=connection,
        )

    def get_values_for_assets(
        self,
        asset_ids: Sequence[int],
        *,
        approved_only: bool = False,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        if not asset_ids:
            return []
        ids = [int(i) for i in asset_ids]
        placeholders = ", ".join(["%s"] * len(ids))
        ts = _now_naive_utc(now)
        status_clause = "d.`status` = 'APPROVED'" if approved_only else "d.`status` <> 'ARCHIVED'"
        sql = (
            f"SELECT v.`id`, v.`workbook_id`, v.`asset_id`, v.`field_definition_id`, "
            "v.`value_text`, v.`value_number`, v.`value_date`, v.`value_datetime_iso`, "
            "v.`value_bool`, v.`value_raw`, v.`validation_error`, "
            "d.`field_key`, d.`display_name`, d.`data_type`, d.`status` AS `def_status` "
            f"FROM `{CF_VALUES_TABLE}` v "
            f"INNER JOIN `{CF_DEFS_TABLE}` d ON d.`id` = v.`field_definition_id` "
            f"WHERE v.`asset_id` IN ({placeholders}) "
            "AND v.`expires_at` > %s AND v.`retention_status` = 'ACTIVE' "
            "AND v.`scheduled_deletion_status` <> 'DELETED' "
            "AND d.`expires_at` > %s AND d.`retention_status` = 'ACTIVE' "
            "AND d.`scheduled_deletion_status` <> 'DELETED' "
            f"AND {status_clause} "
            "ORDER BY d.`display_name` ASC"
        )
        return self.fetch_all(sql, (*ids, ts, ts), connection=connection)

    def get_values_map_for_assets(
        self,
        asset_ids: Sequence[int],
        *,
        approved_only: bool = False,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[int, dict[str, Any]]:
        """Return `{asset_id: {field_key: display_value}}` map for AI chat context and UI."""
        rows = self.get_values_for_assets(
            asset_ids,
            approved_only=approved_only,
            now=now,
            connection=connection,
        )
        mapping: dict[int, dict[str, Any]] = {}
        for row in rows:
            aid = int(row["asset_id"])
            key = str(row.get("field_key") or "").strip()
            if not key:
                continue
            val: Any = row.get("value_text")
            if val is None and row.get("value_number") is not None:
                val = row.get("value_number")
            elif val is None and row.get("value_date") is not None:
                val = row.get("value_date").isoformat() if hasattr(row.get("value_date"), "isoformat") else str(row.get("value_date"))
            elif val is None and row.get("value_datetime_iso") is not None:
                val = row.get("value_datetime_iso")
            elif val is None and row.get("value_bool") is not None:
                val = bool(row.get("value_bool"))
            elif val is None:
                val = row.get("value_raw")
            mapping.setdefault(aid, {})[key] = val
        return mapping

    def list_values_for_definition(
        self,
        field_definition_id: int,
        *,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        sql = f"SELECT * FROM `{CF_VALUES_TABLE}` WHERE `field_definition_id` = %s"
        return self.fetch_all(sql, (int(field_definition_id),), connection=connection)

    def update_revalidated_value(
        self,
        value_id: int,
        *,
        value_text: str | None,
        value_number: float | None,
        value_date: dt.date | None,
        value_datetime_iso: str | None,
        value_bool: bool | None,
        validation_error: str | None,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        bool_int = None if value_bool is None else (1 if value_bool else 0)
        sql = (
            f"UPDATE `{CF_VALUES_TABLE}` SET `value_text` = %s, `value_number` = %s, "
            "`value_date` = %s, `value_datetime_iso` = %s, `value_bool` = %s, "
            "`validation_error` = %s, `updated_at` = %s WHERE `id` = %s"
        )
        return self.execute(
            sql,
            (value_text, value_number, value_date, value_datetime_iso, bool_int, validation_error, ts, int(value_id)),
            connection=connection,
        )

    def delete_values_for_workbook(
        self,
        workbook_id: str,
        *,
        connection: Any | None = None,
    ) -> int:
        sql = f"DELETE FROM `{CF_VALUES_TABLE}` WHERE `workbook_id` = %s"
        return self.execute(sql, (workbook_id,), connection=connection)
