"""PyMySQL repository for `assets` (Phase 3 — zero SQLAlchemy imports).

Enforces:
- Strict identifier allowlists and parameterized `%s` queries.
- Strict 10-day retention filters on all active reads.
- Immutable `original_domain_purchase_date` once set.
- Optional optimistic concurrency via `expected_version` (requires migration 005).
- Caller-owned transactions via `connection=`.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any, Mapping, Sequence

from app.repositories.base_repository import BaseRepository
from database.exceptions import DatabaseQueryError

ASSETS_TABLE = "assets"

ASSET_COLUMNS: frozenset[str] = frozenset(
    {
        "id",
        "asset_id",
        "workbook_id",
        "serial_number",
        "organisation",
        "domain_or_subdomain",
        "asset_type",
        "parent_domain_id",
        "parent_registered_root_domain",
        "record_owner",
        "domain_registrar",
        "domain_purchase_date",
        "domain_purchase_cost",
        "domain_renewal_cost",
        "original_domain_purchase_date",
        "latest_domain_renewal_start_date",
        "domain_expiry_date",
        "domain_auto_renew",
        "domain_renewal_status",
        "domain_expiry_notification",
        "domain_currency",
        "dns_provider",
        "domain_renewal_in_progress",
        "ssl_provider",
        "ssl_issue_date",
        "ssl_cost",
        "ssl_expiry_date",
        "ssl_renewal_status",
        "ssl_issuer",
        "ssl_subject",
        "ssl_serial_number",
        "ssl_fingerprint",
        "ssl_san_names",
        "ssl_hostname",
        "ssl_type",
        "ssl_currency",
        "ssl_auto_renew",
        "ssl_renewal_in_progress",
        "website_system",
        "website_url",
        "environment",
        "hosting_provider",
        "server_ip",
        "website_status",
        "primary_contact_email",
        "secondary_contact_email",
        "contact_phone",
        "domain_verification_status",
        "ssl_verification_status",
        "verification_status",
        "verification_source",
        "last_independently_verified_at",
        "last_ssl_check",
        "ssl_check_status",
        "monitoring_enabled",
        "missing_fields",
        "remarks",
        "notes",
        "extra_fields_json",
        "created_at",
        "updated_at",
        "expires_at",
        "retention_status",
        "scheduled_deletion_status",
        "version",
    }
)

ASSET_INSERTABLE_COLUMNS: frozenset[str] = ASSET_COLUMNS - {"id", "version"}

ASSET_UPDATABLE_COLUMNS: frozenset[str] = ASSET_COLUMNS - {
    "id",
    "asset_id",
    "workbook_id",
    "created_at",
    "version",
}

ASSET_SORT_COLUMNS: frozenset[str] = frozenset(
    {
        "asset_id",
        "organisation",
        "domain_or_subdomain",
        "domain_expiry_date",
        "ssl_expiry_date",
        "domain_renewal_status",
        "ssl_renewal_status",
        "asset_type",
        "updated_at",
        "created_at",
    }
)

_SEARCH_COLUMNS = (
    "asset_id",
    "domain_or_subdomain",
    "organisation",
    "domain_registrar",
    "ssl_provider",
    "website_system",
    "parent_registered_root_domain",
    "record_owner",
)


def _to_naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def _now_naive_utc(now: dt.datetime | None = None) -> dt.datetime:
    return _to_naive_utc(now) or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _decode_asset_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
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


class AssetRepository(BaseRepository):
    """Parameterized MySQL queries for `assets`."""

    TABLE_NAME = ASSETS_TABLE
    ALLOWED_TABLES = frozenset({ASSETS_TABLE})
    ALLOWED_COLUMNS = ASSET_COLUMNS

    def find_by_id(
        self,
        asset_pk: int,
        *,
        workbook_id: str | None = None,
        now: dt.datetime | None = None,
        include_expired: bool = False,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        clauses = ["`id` = %s"]
        params: list[Any] = [int(asset_pk)]
        if workbook_id is not None:
            clauses.append("`workbook_id` = %s")
            params.append(workbook_id)
        if not include_expired:
            clauses.append(
                "`expires_at` > %s AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED'"
            )
            params.append(_now_naive_utc(now))
        sql = f"SELECT * FROM `{ASSETS_TABLE}` WHERE {' AND '.join(clauses)} LIMIT 1"
        return _decode_asset_row(self.fetch_one(sql, tuple(params), connection=connection))

    def find_by_code(
        self,
        workbook_id: str,
        asset_code: str,
        *,
        now: dt.datetime | None = None,
        include_expired: bool = False,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        clauses = ["`workbook_id` = %s", "`asset_id` = %s"]
        params: list[Any] = [workbook_id, asset_code]
        if not include_expired:
            clauses.append(
                "`expires_at` > %s AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED'"
            )
            params.append(_now_naive_utc(now))
        sql = f"SELECT * FROM `{ASSETS_TABLE}` WHERE {' AND '.join(clauses)} LIMIT 1"
        return _decode_asset_row(self.fetch_one(sql, tuple(params), connection=connection))

    def list_by_workbook(
        self,
        workbook_id: str,
        *,
        search: str | None = None,
        organisation: str | None = None,
        asset_type: str | None = None,
        permitted_asset_codes: set[str] | frozenset[str] | None = None,
        sort_by: str = "domain_or_subdomain",
        sort_dir: str = "asc",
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
            if not codes:
                return []
            placeholders = ", ".join(["%s"] * len(codes))
            clauses.append(f"`asset_id` IN ({placeholders})")
            params.extend(codes)

        if organisation:
            clauses.append("`organisation` = %s")
            params.append(organisation)

        if asset_type:
            clauses.append("`asset_type` = %s")
            params.append(asset_type)

        clean_search = (search or "").strip()
        if clean_search:
            pattern = f"%{_escape_like(clean_search)}%"
            or_parts = [f"`{col}` LIKE %s ESCAPE '\\\\'" for col in _SEARCH_COLUMNS]
            clauses.append(f"({' OR '.join(or_parts)})")
            params.extend([pattern] * len(_SEARCH_COLUMNS))

        sort_col = sort_by if sort_by in ASSET_SORT_COLUMNS else "domain_or_subdomain"
        direction = "DESC" if str(sort_dir).lower() == "desc" else "ASC"
        sql = (
            f"SELECT * FROM `{ASSETS_TABLE}` WHERE {' AND '.join(clauses)} "
            f"ORDER BY `{sort_col}` {direction}, `asset_id` ASC"
        )
        if limit is not None:
            safe_limit = max(1, min(int(limit), 5000))
            safe_offset = max(0, int(offset))
            sql += " LIMIT %s OFFSET %s"
            params.extend([safe_limit, safe_offset])

        rows = self.fetch_all(sql, tuple(params), connection=connection)
        return [_decode_asset_row(r) for r in rows if r is not None]

    def list_by_codes(
        self,
        workbook_id: str,
        asset_codes: Sequence[str] | set[str] | frozenset[str],
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        codes = sorted({str(c) for c in asset_codes if c})
        if not codes:
            return []
        ts = _now_naive_utc(now)
        placeholders = ", ".join(["%s"] * len(codes))
        sql = (
            f"SELECT * FROM `{ASSETS_TABLE}` WHERE `workbook_id` = %s "
            f"AND `asset_id` IN ({placeholders}) "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED'"
        )
        rows = self.fetch_all(sql, (workbook_id, *codes, ts), connection=connection)
        return [_decode_asset_row(r) for r in rows if r is not None]

    def create_asset(
        self,
        data: Mapping[str, Any],
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        payload: dict[str, Any] = {}
        for col, val in data.items():
            if col not in ASSET_INSERTABLE_COLUMNS:
                raise DatabaseQueryError(f"Unsupported asset column: {col}")
            if col == "extra_fields_json":
                payload[col] = json.dumps(val if val is not None else {})
            elif col in {"created_at", "updated_at", "expires_at", "last_independently_verified_at", "last_ssl_check"}:
                payload[col] = _to_naive_utc(val) if isinstance(val, dt.datetime) else val
            elif col in {"domain_renewal_in_progress", "ssl_renewal_in_progress", "monitoring_enabled"}:
                payload[col] = 1 if val else 0
            else:
                payload[col] = val

        for required in ("workbook_id", "asset_id", "domain_or_subdomain", "expires_at"):
            if not payload.get(required):
                raise DatabaseQueryError(f"Missing required asset column: {required}")

        payload.setdefault("created_at", ts)
        payload.setdefault("updated_at", ts)
        payload.setdefault("extra_fields_json", "{}")
        payload.setdefault("retention_status", "ACTIVE")
        payload.setdefault("scheduled_deletion_status", "SCHEDULED")
        payload.setdefault("domain_verification_status", "Unverified")
        payload.setdefault("ssl_verification_status", "Unverified")
        payload.setdefault("verification_status", "Unverified")

        columns = list(payload.keys())
        col_sql = ", ".join(self.quote_column(c) for c in columns)
        placeholders = ", ".join(["%s"] * len(columns))
        sql = f"INSERT INTO `{ASSETS_TABLE}` ({col_sql}) VALUES ({placeholders})"
        return self.execute_insert(sql, tuple(payload[c] for c in columns), connection=connection)

    def update_approved_fields(
        self,
        asset_pk: int,
        workbook_id: str,
        updates: Mapping[str, Any],
        *,
        expected_version: int | None = None,
        preserve_immutable_purchase_date: bool = True,
        bump_version: bool = False,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        if not updates:
            return 0
        ts = _now_naive_utc(now)

        clean_updates: dict[str, Any] = {}
        for col, val in updates.items():
            if col not in ASSET_UPDATABLE_COLUMNS:
                raise DatabaseQueryError(f"Column not permitted for asset update: {col}")
            if col == "extra_fields_json":
                clean_updates[col] = json.dumps(val if val is not None else {})
            elif col in {"updated_at", "expires_at", "last_independently_verified_at", "last_ssl_check"}:
                clean_updates[col] = _to_naive_utc(val) if isinstance(val, dt.datetime) else val
            elif col in {"domain_renewal_in_progress", "ssl_renewal_in_progress", "monitoring_enabled"}:
                clean_updates[col] = 1 if val else 0
            else:
                clean_updates[col] = val

        # Immutable original_domain_purchase_date guard: never overwrite once set
        if preserve_immutable_purchase_date and "original_domain_purchase_date" in clean_updates:
            current = self.find_by_id(
                asset_pk,
                workbook_id=workbook_id,
                include_expired=True,
                connection=connection,
            )
            if current and current.get("original_domain_purchase_date") is not None:
                clean_updates.pop("original_domain_purchase_date", None)
                if "domain_purchase_date" in clean_updates:
                    clean_updates.pop("domain_purchase_date", None)
            if not clean_updates:
                return 0

        clean_updates.setdefault("updated_at", ts)
        set_parts = [f"{self.quote_column(c)} = %s" for c in clean_updates]
        params: list[Any] = list(clean_updates.values())

        if bump_version or expected_version is not None:
            set_parts.append("`version` = `version` + 1")

        where_parts = [
            "`id` = %s",
            "`workbook_id` = %s",
            "`expires_at` > %s",
            "`retention_status` = 'ACTIVE'",
            "`scheduled_deletion_status` <> 'DELETED'",
        ]
        params.extend([int(asset_pk), workbook_id, ts])

        if expected_version is not None:
            where_parts.append("`version` = %s")
            params.append(int(expected_version))

        sql = f"UPDATE `{ASSETS_TABLE}` SET {', '.join(set_parts)} WHERE {' AND '.join(where_parts)}"
        return self.execute(sql, tuple(params), connection=connection)

    def set_parent_domain_id(
        self,
        asset_pk: int,
        workbook_id: str,
        parent_domain_id: int | None,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        sql = (
            f"UPDATE `{ASSETS_TABLE}` SET `parent_domain_id` = %s, `updated_at` = %s "
            "WHERE `id` = %s AND `workbook_id` = %s "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED'"
        )
        return self.execute(
            sql,
            (int(parent_domain_id) if parent_domain_id is not None else None, ts, int(asset_pk), workbook_id, ts),
            connection=connection,
        )

    def update_statuses(
        self,
        asset_pk: int,
        workbook_id: str,
        *,
        domain_renewal_status: str,
        ssl_renewal_status: str,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        sql = (
            f"UPDATE `{ASSETS_TABLE}` SET `domain_renewal_status` = %s, `ssl_renewal_status` = %s, "
            "`updated_at` = %s WHERE `id` = %s AND `workbook_id` = %s "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED'"
        )
        return self.execute(
            sql,
            (domain_renewal_status, ssl_renewal_status, ts, int(asset_pk), workbook_id, ts),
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
        sql = f"SELECT COUNT(*) AS `cnt` FROM `{ASSETS_TABLE}` WHERE {' AND '.join(clauses)}"
        row = self.fetch_one(sql, tuple(params), connection=connection)
        return int(row["cnt"]) if row and row.get("cnt") is not None else 0

    def delete_by_workbook(
        self,
        workbook_id: str,
        *,
        connection: Any | None = None,
    ) -> int:
        sql = f"DELETE FROM `{ASSETS_TABLE}` WHERE `workbook_id` = %s"
        return self.execute(sql, (workbook_id,), connection=connection)

    def delete_asset(
        self,
        asset_pk: int,
        workbook_id: str,
        *,
        connection: Any | None = None,
    ) -> int:
        sql = f"DELETE FROM `{ASSETS_TABLE}` WHERE `id` = %s AND `workbook_id` = %s"
        return self.execute(sql, (int(asset_pk), workbook_id), connection=connection)
