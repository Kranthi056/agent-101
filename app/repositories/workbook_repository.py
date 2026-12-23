"""PyMySQL repository for `workbooks`, `workbook_status_history`, `workbook_guidance`, and `system_settings`."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any, Mapping, Sequence

from app.repositories.base_repository import BaseRepository

WORKBOOKS_TABLE = "workbooks"
HISTORY_TABLE = "workbook_status_history"
GUIDANCE_TABLE = "workbook_guidance"
SETTINGS_TABLE = "system_settings"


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
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value) if value else default
        except ValueError:
            return default
    return default


def _decode_workbook(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    out["is_active"] = bool(out.get("is_active"))
    out["sheet_names_json"] = _decode_json(out.get("sheet_names_json"), [])
    out["validation_summary_json"] = _decode_json(out.get("validation_summary_json"), {})
    out["last_import_summary_json"] = _decode_json(out.get("last_import_summary_json"), {})
    raw_payload = out.get("parsed_payload_json")
    out["parsed_payload_json"] = _decode_json(raw_payload, None) if raw_payload is not None else None
    return out


class WorkbookRepository(BaseRepository):
    """Parameterized MySQL queries managing workbook lifecycle and single-active guarantees."""

    TABLE_NAME = WORKBOOKS_TABLE
    ALLOWED_TABLES = frozenset({WORKBOOKS_TABLE, HISTORY_TABLE, GUIDANCE_TABLE, SETTINGS_TABLE})
    ALLOWED_COLUMNS = frozenset(
        {
            "id",
            "original_filename",
            "stored_filename",
            "storage_scope",
            "sha256_hash",
            "file_size_bytes",
            "state",
            "validation_status",
            "import_status",
            "is_active",
            "source_format",
            "sheet_names_json",
            "current_row_count",
            "pending_row_count",
            "renewal_row_count",
            "validation_summary_json",
            "parsed_payload_json",
            "last_import_summary_json",
            "uploaded_by",
            "uploaded_at",
            "imported_at",
            "deleted_at",
            "deletion_status",
            "created_at",
            "expires_at",
            "retention_status",
            "scheduled_deletion_status",
        }
    )

    def get_active_workbook(
        self,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT * FROM `{WORKBOOKS_TABLE}` "
            "WHERE `is_active` = 1 AND `state` = 'ACTIVE' "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `deletion_status` = 'NOT_DELETED' LIMIT 1"
        )
        return _decode_workbook(self.fetch_one(sql, (ts,), connection=connection))

    def find_by_id(
        self,
        workbook_id: str,
        *,
        now: dt.datetime | None = None,
        include_expired: bool = False,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        clauses = ["`id` = %s"]
        params: list[Any] = [workbook_id]
        if not include_expired:
            clauses.append("`expires_at` > %s AND `retention_status` = 'ACTIVE'")
            params.append(_now_naive_utc(now))
        sql = f"SELECT * FROM `{WORKBOOKS_TABLE}` WHERE {' AND '.join(clauses)} LIMIT 1"
        return _decode_workbook(self.fetch_one(sql, tuple(params), connection=connection))

    def list_recent(
        self,
        *,
        limit: int = 20,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        safe_limit = max(1, min(int(limit), 200))
        sql = (
            f"SELECT * FROM `{WORKBOOKS_TABLE}` "
            "WHERE `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "ORDER BY `uploaded_at` DESC LIMIT %s"
        )
        rows = self.fetch_all(sql, (ts, safe_limit), connection=connection)
        return [_decode_workbook(r) for r in rows if r is not None]

    def create_workbook(
        self,
        data: Mapping[str, Any],
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> str:
        ts = _now_naive_utc(now)
        wb_id = str(data["id"])
        sql = (
            f"INSERT INTO `{WORKBOOKS_TABLE}` "
            "(`id`, `original_filename`, `stored_filename`, `storage_scope`, `sha256_hash`, "
            "`file_size_bytes`, `state`, `validation_status`, `import_status`, `is_active`, "
            "`source_format`, `sheet_names_json`, `current_row_count`, `pending_row_count`, "
            "`renewal_row_count`, `validation_summary_json`, `parsed_payload_json`, "
            "`last_import_summary_json`, `uploaded_by`, `uploaded_at`, `deletion_status`, "
            "`created_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        )
        self.execute(
            sql,
            (
                wb_id,
                str(data["original_filename"])[:255],
                data.get("stored_filename"),
                str(data.get("storage_scope") or "staging"),
                str(data["sha256_hash"]),
                int(data.get("file_size_bytes") or 0),
                str(data.get("state") or "UPLOADED"),
                str(data.get("validation_status") or "PENDING"),
                str(data.get("import_status") or "NOT_IMPORTED"),
                1 if data.get("is_active") else 0,
                str(data.get("source_format") or "three_sheet"),
                json.dumps(list(data.get("sheet_names_json") or [])),
                int(data.get("current_row_count") or 0),
                int(data.get("pending_row_count") or 0),
                int(data.get("renewal_row_count") or 0),
                json.dumps(dict(data.get("validation_summary_json") or {})),
                json.dumps(data["parsed_payload_json"]) if data.get("parsed_payload_json") is not None else None,
                json.dumps(dict(data.get("last_import_summary_json") or {})),
                str(data["uploaded_by"])[:255],
                _to_naive_utc(data.get("uploaded_at")) or ts,
                str(data.get("deletion_status") or "NOT_DELETED"),
                _to_naive_utc(data.get("created_at")) or ts,
                _to_naive_utc(data["expires_at"]),
                str(data.get("retention_status") or "ACTIVE"),
                str(data.get("scheduled_deletion_status") or "SCHEDULED"),
            ),
            connection=connection,
        )
        return wb_id

    def update_validation_result(
        self,
        workbook_id: str,
        *,
        source_format: str,
        sheet_names: Sequence[str],
        current_row_count: int,
        pending_row_count: int,
        renewal_row_count: int,
        validation_status: str,
        validation_summary: Mapping[str, Any],
        parsed_payload: Mapping[str, Any] | None,
        state: str,
        connection: Any | None = None,
    ) -> int:
        sql = (
            f"UPDATE `{WORKBOOKS_TABLE}` SET "
            "`source_format` = %s, `sheet_names_json` = %s, "
            "`current_row_count` = %s, `pending_row_count` = %s, `renewal_row_count` = %s, "
            "`validation_status` = %s, `validation_summary_json` = %s, `parsed_payload_json` = %s, "
            "`state` = %s WHERE `id` = %s"
        )
        return self.execute(
            sql,
            (
                source_format,
                json.dumps(list(sheet_names)),
                int(current_row_count),
                int(pending_row_count),
                int(renewal_row_count),
                validation_status,
                json.dumps(dict(validation_summary)),
                json.dumps(dict(parsed_payload)) if parsed_payload is not None else None,
                state,
                workbook_id,
            ),
            connection=connection,
        )

    def update_state(
        self,
        workbook_id: str,
        *,
        state: str,
        import_status: str | None = None,
        last_import_summary: Mapping[str, Any] | None = None,
        clear_parsed_payload: bool = False,
        connection: Any | None = None,
    ) -> int:
        sets = ["`state` = %s"]
        params: list[Any] = [state]
        if import_status is not None:
            sets.append("`import_status` = %s")
            params.append(import_status)
        if last_import_summary is not None:
            sets.append("`last_import_summary_json` = %s")
            params.append(json.dumps(dict(last_import_summary)))
        if clear_parsed_payload:
            sets.append("`parsed_payload_json` = NULL")
        params.append(workbook_id)
        sql = f"UPDATE `{WORKBOOKS_TABLE}` SET {', '.join(sets)} WHERE `id` = %s"
        return self.execute(sql, tuple(params), connection=connection)

    def deactivate_workbook(
        self,
        workbook_id: str,
        *,
        state: str = "REPLACED",
        import_status: str = "REPLACED",
        storage_scope: str = "deleted",
        clear_stored_filename: bool = True,
        clear_parsed_payload: bool = True,
        connection: Any | None = None,
    ) -> int:
        """Deactivate a workbook BEFORE activating its replacement (satisfies uq_workbooks_single_active)."""
        sets = [
            "`is_active` = 0",
            "`state` = %s",
            "`import_status` = %s",
            "`storage_scope` = %s",
        ]
        params: list[Any] = [state, import_status, storage_scope]
        if clear_stored_filename:
            sets.append("`stored_filename` = NULL")
        if clear_parsed_payload:
            sets.append("`parsed_payload_json` = NULL")
        params.append(workbook_id)
        sql = f"UPDATE `{WORKBOOKS_TABLE}` SET {', '.join(sets)} WHERE `id` = %s"
        return self.execute(sql, tuple(params), connection=connection)

    def activate_workbook(
        self,
        workbook_id: str,
        *,
        storage_scope: str = "active",
        last_import_summary: Mapping[str, Any] | None = None,
        imported_at: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(imported_at)
        sets = [
            "`is_active` = 1",
            "`state` = 'ACTIVE'",
            "`import_status` = 'IMPORTED'",
            "`storage_scope` = %s",
            "`imported_at` = %s",
        ]
        params: list[Any] = [storage_scope, ts]
        if last_import_summary is not None:
            sets.append("`last_import_summary_json` = %s")
            params.append(json.dumps(dict(last_import_summary)))
        params.append(workbook_id)
        sql = f"UPDATE `{WORKBOOKS_TABLE}` SET {', '.join(sets)} WHERE `id` = %s"
        return self.execute(sql, tuple(params), connection=connection)

    def update_row_counts(
        self,
        workbook_id: str,
        *,
        current_row_count: int,
        pending_row_count: int,
        renewal_row_count: int,
        last_import_summary: Mapping[str, Any] | None = None,
        connection: Any | None = None,
    ) -> int:
        sets = [
            "`current_row_count` = %s",
            "`pending_row_count` = %s",
            "`renewal_row_count` = %s",
        ]
        params: list[Any] = [int(current_row_count), int(pending_row_count), int(renewal_row_count)]
        if last_import_summary is not None:
            sets.append("`last_import_summary_json` = %s")
            params.append(json.dumps(dict(last_import_summary)))
        params.append(workbook_id)
        sql = f"UPDATE `{WORKBOOKS_TABLE}` SET {', '.join(sets)} WHERE `id` = %s"
        return self.execute(sql, tuple(params), connection=connection)

    def update_storage(
        self,
        workbook_id: str,
        *,
        storage_scope: str,
        stored_filename: str | None = None,
        deletion_status: str | None = None,
        deleted_at: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        sets = ["`storage_scope` = %s", "`stored_filename` = %s"]
        params: list[Any] = [storage_scope, stored_filename]
        if deletion_status is not None:
            sets.append("`deletion_status` = %s")
            params.append(deletion_status)
        if deleted_at is not None:
            sets.append("`deleted_at` = %s")
            params.append(_to_naive_utc(deleted_at))
        params.append(workbook_id)
        sql = f"UPDATE `{WORKBOOKS_TABLE}` SET {', '.join(sets)} WHERE `id` = %s"
        return self.execute(sql, tuple(params), connection=connection)

    def delete_workbook(
        self,
        workbook_id: str,
        *,
        connection: Any | None = None,
    ) -> int:
        sql = f"DELETE FROM `{WORKBOOKS_TABLE}` WHERE `id` = %s"
        return self.execute(sql, (workbook_id,), connection=connection)

    def add_status_history(
        self,
        *,
        workbook_id: str,
        from_state: str | None,
        to_state: str,
        action: str,
        actor_email: str,
        message: str = "",
        expires_at: dt.datetime,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        sql = (
            f"INSERT INTO `{HISTORY_TABLE}` "
            "(`workbook_id`, `from_state`, `to_state`, `action`, `actor_email`, `message`, "
            "`created_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED')"
        )
        return self.execute_insert(
            sql,
            (
                workbook_id,
                from_state,
                to_state,
                action[:64],
                actor_email[:255],
                (message or "")[:500],
                ts,
                _to_naive_utc(expires_at),
            ),
            connection=connection,
        )

    def list_status_history(
        self,
        *,
        workbook_id: str | None = None,
        limit: int = 25,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        clauses = ["`expires_at` > %s", "`retention_status` = 'ACTIVE'"]
        params: list[Any] = [ts]
        if workbook_id is not None:
            clauses.append("`workbook_id` = %s")
            params.append(workbook_id)
        safe_limit = max(1, min(int(limit), 200))
        sql = (
            f"SELECT * FROM `{HISTORY_TABLE}` WHERE {' AND '.join(clauses)} "
            "ORDER BY `created_at` DESC LIMIT %s"
        )
        params.append(safe_limit)
        return self.fetch_all(sql, tuple(params), connection=connection)

    def add_guidance_entries(
        self,
        workbook_id: str,
        entries: Sequence[Mapping[str, Any]],
        *,
        expires_at: dt.datetime,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        if not entries:
            return 0
        ts = _now_naive_utc(now)
        exp = _to_naive_utc(expires_at)
        sql = (
            f"INSERT INTO `{GUIDANCE_TABLE}` "
            "(`workbook_id`, `source_sheet`, `row_number`, `content`, "
            "`created_at`, `expires_at`, `retention_status`, `scheduled_deletion_status`) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'ACTIVE', 'SCHEDULED')"
        )
        batch = [
            (
                workbook_id,
                str(e.get("source_sheet") or "Notes")[:120],
                int(e.get("row_number") or idx + 1),
                str(e.get("content") or ""),
                ts,
                exp,
            )
            for idx, e in enumerate(entries)
        ]
        return self.execute_many(sql, batch, connection=connection)

    def list_guidance_entries(
        self,
        workbook_id: str,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT * FROM `{GUIDANCE_TABLE}` "
            "WHERE `workbook_id` = %s AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "ORDER BY `row_number` ASC"
        )
        return self.fetch_all(sql, (workbook_id, ts), connection=connection)

    def delete_guidance_by_workbook(
        self,
        workbook_id: str,
        *,
        connection: Any | None = None,
    ) -> int:
        sql = f"DELETE FROM `{GUIDANCE_TABLE}` WHERE `workbook_id` = %s"
        return self.execute(sql, (workbook_id,), connection=connection)

    def get_system_setting(
        self,
        setting_key: str,
        *,
        default: str | None = None,
        connection: Any | None = None,
    ) -> str | None:
        sql = f"SELECT `setting_value` FROM `{SETTINGS_TABLE}` WHERE `setting_key` = %s LIMIT 1"
        row = self.fetch_one(sql, (setting_key,), connection=connection)
        if row and row.get("setting_value") is not None:
            return str(row["setting_value"])
        return default

    def set_system_workbook_state(
        self,
        state: str,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        sql = (
            f"INSERT INTO `{SETTINGS_TABLE}` "
            "(`setting_key`, `setting_value`, `is_protected`, `updated_at`, `expires_at`) "
            "VALUES ('workbook_system_state', %s, 1, %s, NULL) "
            "ON DUPLICATE KEY UPDATE `setting_value` = VALUES(`setting_value`), `updated_at` = VALUES(`updated_at`)"
        )
        return self.execute(sql, (state, ts), connection=connection)
