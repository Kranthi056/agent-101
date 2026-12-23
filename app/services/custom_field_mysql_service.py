"""Pure-PyMySQL custom workbook field service (Phase 3 — zero SQLAlchemy imports).

Mirrors `app/services/custom_field_service.py` using `CustomFieldRepository` and
pure-stdlib `workbook_schema_core` validators.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Callable, Mapping, Sequence

from app.repositories.custom_field_repository import CustomFieldRepository
from app.services.workbook_schema_core import (
    ALLOWED_CUSTOM_FIELD_STATUSES,
    CUSTOM_FIELD_STATUS_APPROVED,
    CUSTOM_FIELD_STATUS_ARCHIVED,
    CUSTOM_FIELD_STATUS_DETECTED,
    CUSTOM_FIELD_TYPES,
    can_enable_custom_field_monitoring,
    make_custom_field_key,
    validate_custom_field_value,
)
from app.utils.time_utils import compute_expiry, ensure_utc, to_ist_display, utc_now
from database.transaction import transaction


class CustomFieldMySQLError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _cap_expiry(base_exp: dt.datetime, *candidates: dt.datetime | None) -> dt.datetime:
    vals = [ensure_utc(c) for c in candidates if c is not None]
    return min([base_exp, *vals]) if vals else base_exp


def _format_definition_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "field_key": row["field_key"],
        "original_header": row["original_header"],
        "display_name": row["display_name"],
        "description": row.get("description"),
        "data_type": row.get("data_type") or "text",
        "allowed_options": list(row.get("allowed_options_json") or []),
        "status": row.get("status") or CUSTOM_FIELD_STATUS_DETECTED,
        "source_sheet": row.get("source_sheet") or "Current",
        "sample_values": list(row.get("sample_values_json") or []),
        "is_monitoring_enabled": bool(row.get("is_monitoring_enabled")),
        "monitoring_purpose": row.get("monitoring_purpose"),
        "verification_method": row.get("verification_method"),
        "notification_rules": dict(row.get("notification_rules_json") or {}),
        "defined_by_user_id": row.get("defined_by_user_id"),
        "created_at": row["created_at"].isoformat() if isinstance(row.get("created_at"), dt.datetime) else row.get("created_at"),
        "updated_at": row["updated_at"].isoformat() if isinstance(row.get("updated_at"), dt.datetime) else row.get("updated_at"),
        "expires_at_display": to_ist_display(row.get("expires_at")) if isinstance(row.get("expires_at"), dt.datetime) else None,
        "retention_status": row.get("retention_status") or "ACTIVE",
    }


def _typed_display_value(row: Mapping[str, Any]) -> Any:
    dtype = (row.get("data_type") or "text").lower()
    if dtype == "date" and row.get("value_date") is not None:
        v = row["value_date"]
        return v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else str(v)
    if dtype == "datetime" and row.get("value_datetime_iso"):
        return row["value_datetime_iso"]
    if dtype == "boolean" and row.get("value_bool") is not None:
        return bool(row["value_bool"])
    if dtype in ("number", "decimal", "currency") and row.get("value_number") is not None:
        return row["value_number"]
    if row.get("value_text") is not None:
        return row["value_text"]
    return row.get("value_raw")


def sync_detected_custom_fields_for_assets_mysql(
    *,
    pool: Any,
    workbook: Mapping[str, Any],
    asset_rows: Sequence[tuple[Mapping[str, Any], dict[str, Any]]],
    source_sheet: str = "Current",
    connection: Any | None = None,
    now: dt.datetime | None = None,
) -> dict[str, int]:
    """Register unfamiliar Excel headers and store typed EAV values inside caller's transaction."""
    repo = CustomFieldRepository(pool=pool)
    ts = ensure_utc(now) or utc_now()
    base_exp = _cap_expiry(compute_expiry(ts), workbook.get("expires_at"))

    header_samples: dict[str, list[str]] = {}
    for _asset, extra in asset_rows:
        if not isinstance(extra, dict):
            continue
        for raw_hdr, raw_val in extra.items():
            hdr = str(raw_hdr or "").strip()
            if not hdr or hdr == "Original Domain Auto-Renew and Status":
                continue
            samples = header_samples.setdefault(hdr, [])
            val_str = str(raw_val).strip() if raw_val is not None else ""
            if val_str and val_str not in samples and len(samples) < 5:
                samples.append(val_str[:120])

    created_defs = 0
    stored_values = 0
    defs_by_hdr: dict[str, dict[str, Any]] = {}

    for hdr, samples in header_samples.items():
        key = make_custom_field_key(hdr)
        defn = repo.find_definition_by_key(key, now=ts, include_expired=True, connection=connection)
        if defn is None:
            new_id = repo.create_definition(
                {
                    "field_key": key,
                    "original_header": hdr[:200],
                    "display_name": hdr[:200],
                    "data_type": "text",
                    "allowed_options_json": [],
                    "status": CUSTOM_FIELD_STATUS_DETECTED,
                    "source_sheet": source_sheet[:120],
                    "sample_values_json": samples,
                    "is_monitoring_enabled": False,
                    "notification_rules_json": {},
                    "created_at": ts,
                    "updated_at": ts,
                    "expires_at": base_exp,
                },
                now=ts,
                connection=connection,
            )
            defn = repo.find_definition_by_id(new_id, now=ts, include_expired=True, connection=connection) or {
                "id": new_id,
                "field_key": key,
                "data_type": "text",
                "allowed_options_json": [],
                "expires_at": base_exp,
            }
            created_defs += 1
        elif samples:
            merged = list(defn.get("sample_values_json") or [])
            for s in samples:
                if s not in merged and len(merged) < 5:
                    merged.append(s)
            repo.update_definition(
                int(defn["id"]),
                {"sample_values_json": merged},
                now=ts,
                connection=connection,
            )
            defn["sample_values_json"] = merged
        defs_by_hdr[hdr] = defn

    for asset, extra in asset_rows:
        if not isinstance(extra, dict):
            continue
        asset_pk = int(asset["id"])
        asset_exp = _cap_expiry(base_exp, asset.get("expires_at"))
        for raw_hdr, raw_val in extra.items():
            hdr = str(raw_hdr or "").strip()
            defn = defs_by_hdr.get(hdr)
            if defn is None:
                continue
            ok, slots, err = validate_custom_field_value(
                raw_val,
                str(defn.get("data_type") or "text"),
                allowed_options=list(defn.get("allowed_options_json") or []),
            )
            parsed_date = dt.date.fromisoformat(slots["value_date"]) if slots.get("value_date") else None
            raw_fallback = (
                slots.get("value_raw")
                if slots.get("value_raw") is not None
                else (str(raw_val).strip() if raw_val is not None else None)
            )
            repo.upsert_value(
                workbook_id=str(workbook["id"]),
                asset_id=asset_pk,
                field_definition_id=int(defn["id"]),
                value_text=slots.get("value_text"),
                value_number=slots.get("value_number"),
                value_date=parsed_date,
                value_datetime_iso=slots.get("value_datetime_iso"),
                value_bool=slots.get("value_bool"),
                value_raw=raw_fallback,
                validation_error=None if ok else err,
                expires_at=_cap_expiry(asset_exp, defn.get("expires_at")),
                now=ts,
                connection=connection,
            )
            stored_values += 1

    return {"detected_definitions_created": created_defs, "values_stored": stored_values}


def list_custom_field_definitions_mysql(
    *,
    pool: Any,
    include_archived: bool = False,
    approved_only: bool = False,
    now: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    repo = CustomFieldRepository(pool=pool)
    rows = repo.list_definitions(include_archived=include_archived, approved_only=approved_only, now=now)
    return [_format_definition_dict(r) for r in rows]


def get_approved_custom_field_definitions_mysql(
    *,
    pool: Any,
    now: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    return list_custom_field_definitions_mysql(pool=pool, approved_only=True, now=now)


def define_or_update_custom_field_mysql(
    *,
    pool: Any,
    user: Any,
    payload: Mapping[str, Any],
    field_id: int | None = None,
    audit_callback: Callable[..., None] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Create or update a custom field definition with strict monitoring opt-in & value re-validation."""
    if not isinstance(payload, Mapping):
        raise CustomFieldMySQLError("Payload must be a JSON object.", 400)

    repo = CustomFieldRepository(pool=pool)
    ts = ensure_utc(now) or utc_now()

    with transaction(pool=pool) as conn:
        if field_id is not None:
            defn = repo.find_definition_by_id(field_id, now=ts, connection=conn)
            if defn is None:
                raise CustomFieldMySQLError("Custom field definition not found or expired.", 404)
        else:
            raw_hdr = str(payload.get("original_header") or payload.get("display_name") or "").strip()
            if not raw_hdr:
                raise CustomFieldMySQLError("display_name or original_header is required.", 400)
            key = make_custom_field_key(raw_hdr)
            defn = repo.find_definition_by_key(key, now=ts, include_expired=True, connection=conn)
            if defn is None:
                exp = compute_expiry(ts)
                new_id = repo.create_definition(
                    {
                        "field_key": key,
                        "original_header": raw_hdr[:200],
                        "display_name": raw_hdr[:200],
                        "source_sheet": str(payload.get("source_sheet") or "Current")[:120],
                        "status": CUSTOM_FIELD_STATUS_DETECTED,
                        "created_at": ts,
                        "updated_at": ts,
                        "expires_at": exp,
                    },
                    now=ts,
                    connection=conn,
                )
                defn = repo.find_definition_by_id(new_id, now=ts, include_expired=True, connection=conn)
                if defn is None:
                    raise CustomFieldMySQLError("Failed to reload custom field definition.", 500)

        updates: dict[str, Any] = {}
        display_name = defn["display_name"]
        if "display_name" in payload:
            dn = str(payload.get("display_name") or "").strip()
            if not dn:
                raise CustomFieldMySQLError("display_name cannot be empty.", 400)
            display_name = dn[:200]
            updates["display_name"] = display_name

        if "description" in payload:
            updates["description"] = str(payload.get("description") or "").strip()[:1000] or None

        data_type = str(defn.get("data_type") or "text").lower()
        if "data_type" in payload:
            dt_val = str(payload.get("data_type") or "text").strip().lower()
            if dt_val not in CUSTOM_FIELD_TYPES:
                raise CustomFieldMySQLError(f"Unsupported data_type '{dt_val}'.", 400)
            data_type = dt_val
            updates["data_type"] = dt_val

        allowed_options = list(defn.get("allowed_options_json") or [])
        if "allowed_options" in payload:
            opts = payload.get("allowed_options")
            if not isinstance(opts, list):
                raise CustomFieldMySQLError("allowed_options must be a list of strings.", 400)
            allowed_options = [str(o).strip()[:100] for o in opts if str(o).strip()][:50]
            updates["allowed_options_json"] = allowed_options

        status = str(defn.get("status") or CUSTOM_FIELD_STATUS_DETECTED)
        if "status" in payload:
            st = str(payload.get("status") or "").strip().upper()
            if st not in ALLOWED_CUSTOM_FIELD_STATUSES:
                raise CustomFieldMySQLError(f"Unsupported status '{st}'.", 400)
            status = st
            updates["status"] = st

        monitoring_purpose = defn.get("monitoring_purpose")
        if "monitoring_purpose" in payload:
            monitoring_purpose = str(payload.get("monitoring_purpose") or "").strip()[:255] or None
            updates["monitoring_purpose"] = monitoring_purpose

        verification_method = defn.get("verification_method")
        if "verification_method" in payload:
            verification_method = str(payload.get("verification_method") or "").strip()[:120] or None
            updates["verification_method"] = verification_method

        notification_rules = dict(defn.get("notification_rules_json") or {})
        if "notification_rules" in payload:
            rules = payload.get("notification_rules")
            if rules is not None and not isinstance(rules, dict):
                raise CustomFieldMySQLError("notification_rules must be a JSON object.", 400)
            notification_rules = dict(rules or {})
            updates["notification_rules_json"] = notification_rules

        want_mon = bool(payload.get("is_monitoring_enabled", defn.get("is_monitoring_enabled", False)))
        if want_mon:
            ok, err = can_enable_custom_field_monitoring(
                data_type=data_type,
                status=status,
                monitoring_purpose=monitoring_purpose,
                verification_method=verification_method,
                notification_rules=notification_rules,
            )
            if not ok:
                raise CustomFieldMySQLError(err, 400)
            updates["is_monitoring_enabled"] = True
        else:
            updates["is_monitoring_enabled"] = False

        updates["defined_by_user_id"] = getattr(user, "id", None)
        updates["updated_at"] = ts
        repo.update_definition(int(defn["id"]), updates, now=ts, connection=conn)

        # Re-validate existing values while preserving original value_raw
        existing_vals = repo.list_values_for_definition(int(defn["id"]), connection=conn)
        for vrow in existing_vals:
            ok, slots, err = validate_custom_field_value(
                vrow.get("value_raw"), data_type, allowed_options=allowed_options
            )
            parsed_date = dt.date.fromisoformat(slots["value_date"]) if slots.get("value_date") else None
            repo.update_revalidated_value(
                int(vrow["id"]),
                value_text=slots.get("value_text"),
                value_number=slots.get("value_number"),
                value_date=parsed_date,
                value_datetime_iso=slots.get("value_datetime_iso"),
                value_bool=slots.get("value_bool"),
                validation_error=None if ok else err,
                now=ts,
                connection=conn,
            )

        reloaded = repo.find_definition_by_id(int(defn["id"]), now=ts, include_expired=True, connection=conn)
        if audit_callback is not None:
            audit_callback(
                getattr(user, "email", "admin"),
                "CUSTOM_FIELD_UPDATED",
                "custom_field_definition",
                defn["field_key"],
                "SUCCESS",
                f"type={data_type} status={status} monitoring={want_mon}",
                actor_id=getattr(user, "id", None),
            )
        return _format_definition_dict(reloaded or {**defn, **updates})


def deactivate_custom_field_mysql(
    *,
    pool: Any,
    user: Any,
    field_id: int,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    repo = CustomFieldRepository(pool=pool)
    ts = ensure_utc(now) or utc_now()
    with transaction(pool=pool) as conn:
        defn = repo.find_definition_by_id(field_id, now=ts, connection=conn)
        if defn is None:
            raise CustomFieldMySQLError("Custom field definition not found or expired.", 404)
        repo.archive_definition(field_id, now=ts, connection=conn)
        reloaded = repo.find_definition_by_id(field_id, now=ts, include_expired=True, connection=conn)
        return _format_definition_dict(reloaded or {**defn, "status": CUSTOM_FIELD_STATUS_ARCHIVED, "is_monitoring_enabled": False})


def get_custom_field_map_for_assets_mysql(
    *,
    pool: Any,
    asset_ids: Sequence[int],
    approved_only: bool = False,
    now: dt.datetime | None = None,
) -> dict[int, dict[str, Any]]:
    if not asset_ids:
        return {}
    repo = CustomFieldRepository(pool=pool)
    rows = repo.get_values_for_assets(asset_ids, approved_only=approved_only, now=now)
    out: dict[int, dict[str, Any]] = {}
    for row in rows:
        val = _typed_display_value(row)
        if val is None or val == "":
            continue
        out.setdefault(int(row["asset_id"]), {})[row["display_name"]] = val
    return out
