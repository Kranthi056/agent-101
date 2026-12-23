"""Dynamic custom workbook field detection, definition, storage, and lookup service (Prompt 12.4).

Strict rules:
- Unknown Excel columns are NEVER silently discarded.
- No dynamic SQL ALTER TABLE calls are ever executed.
- Newly detected columns start as DETECTED_UNMAPPED with monitoring disabled.
- Date/datetime custom fields NEVER trigger expiry monitoring automatically without
  explicit administrator approval, monitoring purpose, verification method, and notification rules.
- All definitions and values inherit the strict 10-day retention policy.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from app.extensions import db
from app.models.asset import Asset
from app.models.custom_field import AssetCustomFieldValue, CustomFieldDefinition
from app.services.retention_service import prevent_expired_record_access, record_audit_event, stamp_retention_fields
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
from app.utils.time_utils import ensure_utc, utc_now


class CustomFieldError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _cap_expiry(base_exp: dt.datetime, *candidates: dt.datetime | None) -> dt.datetime:
    vals = [ensure_utc(c) for c in candidates if c is not None]
    if not vals:
        return base_exp
    return min([base_exp, *vals])


def sync_detected_custom_fields_for_assets(
    workbook,
    asset_rows: list[tuple[Asset, dict[str, Any]]],
    *,
    source_sheet: str = "Current",
) -> dict[str, Any]:
    """Register unfamiliar Excel headers and store per-asset values without discarding anything."""
    now = utc_now()
    ret_meta = stamp_retention_fields(now)
    wb_exp = ensure_utc(getattr(workbook, "expires_at", None))
    base_exp = _cap_expiry(ret_meta["expires_at"], wb_exp)

    # Collect unique custom headers and sample values across imported rows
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
    defs_by_hdr: dict[str, CustomFieldDefinition] = {}

    for hdr, samples in header_samples.items():
        key = make_custom_field_key(hdr)
        defn = CustomFieldDefinition.query.filter_by(field_key=key).first()
        if defn is None:
            defn = CustomFieldDefinition(
                field_key=key,
                original_header=hdr[:200],
                display_name=hdr[:200],
                description=None,
                data_type="text",
                allowed_options_json=[],
                status=CUSTOM_FIELD_STATUS_DETECTED,
                source_sheet=source_sheet[:120],
                sample_values_json=samples,
                is_monitoring_enabled=False,
                monitoring_purpose=None,
                verification_method=None,
                notification_rules_json={},
                created_at=now,
                updated_at=now,
                expires_at=base_exp,
                retention_status="ACTIVE",
                scheduled_deletion_status="SCHEDULED",
            )
            db.session.add(defn)
            db.session.flush()
            created_defs += 1
        elif samples:
            merged = list(defn.sample_values_json or [])
            for s in samples:
                if s not in merged and len(merged) < 5:
                    merged.append(s)
            defn.sample_values_json = merged
        defs_by_hdr[hdr] = defn

    # Persist per-asset values into typed EAV slots
    for asset, extra in asset_rows:
        if not isinstance(extra, dict):
            continue
        asset_exp = _cap_expiry(base_exp, ensure_utc(getattr(asset, "expires_at", None)))
        for raw_hdr, raw_val in extra.items():
            hdr = str(raw_hdr or "").strip()
            defn = defs_by_hdr.get(hdr)
            if defn is None:
                continue
            ok, slots, err = validate_custom_field_value(
                raw_val, defn.data_type, allowed_options=list(defn.allowed_options_json or [])
            )
            existing = AssetCustomFieldValue.query.filter_by(
                asset_id=asset.id, field_definition_id=defn.id
            ).first()
            parsed_date = dt.date.fromisoformat(slots["value_date"]) if slots.get("value_date") else None
            if existing is None:
                row = AssetCustomFieldValue(
                    workbook_id=workbook.id,
                    asset_id=asset.id,
                    field_definition_id=defn.id,
                    value_text=slots.get("value_text"),
                    value_number=slots.get("value_number"),
                    value_date=parsed_date,
                    value_datetime_iso=slots.get("value_datetime_iso"),
                    value_bool=slots.get("value_bool"),
                    value_raw=slots.get("value_raw") if slots.get("value_raw") is not None else (str(raw_val).strip() if raw_val is not None else None),
                    validation_error=None if ok else err,
                    created_at=now,
                    updated_at=now,
                    expires_at=_cap_expiry(asset_exp, ensure_utc(defn.expires_at)),
                    retention_status="ACTIVE",
                    scheduled_deletion_status="SCHEDULED",
                )
                db.session.add(row)
                stored_values += 1
            else:
                existing.value_text = slots.get("value_text")
                existing.value_number = slots.get("value_number")
                existing.value_date = parsed_date
                existing.value_datetime_iso = slots.get("value_datetime_iso")
                existing.value_bool = slots.get("value_bool")
                existing.value_raw = slots.get("value_raw") if slots.get("value_raw") is not None else (str(raw_val).strip() if raw_val is not None else None)
                existing.validation_error = None if ok else err
                existing.updated_at = now

    return {"detected_definitions_created": created_defs, "values_stored": stored_values}


def list_custom_field_definitions(*, include_archived: bool = False) -> list[dict[str, Any]]:
    q = prevent_expired_record_access(CustomFieldDefinition.query, CustomFieldDefinition)
    if not include_archived:
        q = q.filter(CustomFieldDefinition.status != CUSTOM_FIELD_STATUS_ARCHIVED)
    rows = q.order_by(CustomFieldDefinition.status.asc(), CustomFieldDefinition.display_name.asc()).all()
    return [r.to_dict() for r in rows]


def get_approved_custom_field_definitions() -> list[dict[str, Any]]:
    rows = (
        prevent_expired_record_access(CustomFieldDefinition.query, CustomFieldDefinition)
        .filter(CustomFieldDefinition.status == CUSTOM_FIELD_STATUS_APPROVED)
        .order_by(CustomFieldDefinition.display_name.asc())
        .all()
    )
    return [r.to_dict() for r in rows]


def define_or_update_custom_field(
    user,
    payload: dict[str, Any],
    *,
    field_id: int | None = None,
) -> dict[str, Any]:
    """Create or update a custom field definition with strict type & monitoring opt-in checks."""
    if not isinstance(payload, dict):
        raise CustomFieldError("Payload must be a JSON object.", 400)

    if field_id is not None:
        defn = prevent_expired_record_access(
            CustomFieldDefinition.query.filter_by(id=field_id), CustomFieldDefinition
        ).first()
        if defn is None:
            raise CustomFieldError("Custom field definition not found or expired.", 404)
    else:
        raw_hdr = str(payload.get("original_header") or payload.get("display_name") or "").strip()
        if not raw_hdr:
            raise CustomFieldError("display_name or original_header is required.", 400)
        key = make_custom_field_key(raw_hdr)
        defn = CustomFieldDefinition.query.filter_by(field_key=key).first()
        if defn is None:
            meta = stamp_retention_fields()
            defn = CustomFieldDefinition(
                field_key=key,
                original_header=raw_hdr[:200],
                display_name=raw_hdr[:200],
                source_sheet=str(payload.get("source_sheet") or "Current")[:120],
                status=CUSTOM_FIELD_STATUS_DETECTED,
                **meta,
            )
            db.session.add(defn)

    if "display_name" in payload:
        dn = str(payload.get("display_name") or "").strip()
        if not dn:
            raise CustomFieldError("display_name cannot be empty.", 400)
        defn.display_name = dn[:200]
    if "description" in payload:
        defn.description = str(payload.get("description") or "").strip()[:1000] or None
    if "data_type" in payload:
        dt_val = str(payload.get("data_type") or "text").strip().lower()
        if dt_val not in CUSTOM_FIELD_TYPES:
            raise CustomFieldError(f"Unsupported data_type '{dt_val}'.", 400)
        defn.data_type = dt_val
    if "allowed_options" in payload:
        opts = payload.get("allowed_options")
        if not isinstance(opts, list):
            raise CustomFieldError("allowed_options must be a list of strings.", 400)
        defn.allowed_options_json = [str(o).strip()[:100] for o in opts if str(o).strip()][:50]
    if "status" in payload:
        st = str(payload.get("status") or "").strip().upper()
        if st not in ALLOWED_CUSTOM_FIELD_STATUSES:
            raise CustomFieldError(f"Unsupported status '{st}'.", 400)
        defn.status = st

    if "monitoring_purpose" in payload:
        defn.monitoring_purpose = str(payload.get("monitoring_purpose") or "").strip()[:255] or None
    if "verification_method" in payload:
        defn.verification_method = str(payload.get("verification_method") or "").strip()[:120] or None
    if "notification_rules" in payload:
        rules = payload.get("notification_rules")
        if rules is not None and not isinstance(rules, dict):
            raise CustomFieldError("notification_rules must be a JSON object.", 400)
        defn.notification_rules_json = rules or {}

    # Strict opt-in gate: never auto-enable monitoring for date/datetime custom fields
    want_mon = bool(payload.get("is_monitoring_enabled", defn.is_monitoring_enabled))
    if want_mon:
        ok, err = can_enable_custom_field_monitoring(
            data_type=defn.data_type,
            status=defn.status,
            monitoring_purpose=defn.monitoring_purpose,
            verification_method=defn.verification_method,
            notification_rules=defn.notification_rules_json,
        )
        if not ok:
            raise CustomFieldError(err, 400)
        defn.is_monitoring_enabled = True
    else:
        defn.is_monitoring_enabled = False

    defn.defined_by_user_id = getattr(user, "id", None)
    defn.updated_at = utc_now()
    db.session.flush()

    # Re-validate existing stored values against updated data_type/options
    existing_vals = AssetCustomFieldValue.query.filter_by(field_definition_id=defn.id).all()
    for row in existing_vals:
        ok, slots, err = validate_custom_field_value(
            row.value_raw, defn.data_type, allowed_options=list(defn.allowed_options_json or [])
        )
        row.value_text = slots.get("value_text")
        row.value_number = slots.get("value_number")
        row.value_date = dt.date.fromisoformat(slots["value_date"]) if slots.get("value_date") else None
        row.value_datetime_iso = slots.get("value_datetime_iso")
        row.value_bool = slots.get("value_bool")
        row.validation_error = None if ok else err
        row.updated_at = utc_now()

    record_audit_event(
        getattr(user, "email", "admin"),
        "CUSTOM_FIELD_UPDATED",
        "custom_field_definition",
        defn.field_key,
        "SUCCESS",
        f"type={defn.data_type} status={defn.status} monitoring={defn.is_monitoring_enabled}",
        actor_id=getattr(user, "id", None),
    )
    db.session.commit()
    return defn.to_dict()


def get_custom_field_map_for_assets(asset_ids: list[int], *, approved_only: bool = False) -> dict[int, dict[str, Any]]:
    """Return {asset_id: {display_name: typed_value}} for retained custom field values."""
    if not asset_ids:
        return {}
    rows = (
        prevent_expired_record_access(AssetCustomFieldValue.query, AssetCustomFieldValue)
        .filter(AssetCustomFieldValue.asset_id.in_(asset_ids))
        .all()
    )
    out: dict[int, dict[str, Any]] = {}
    for row in rows:
        defn = row.definition
        if defn is None or defn.retention_status != "ACTIVE":
            continue
        if approved_only and defn.status != CUSTOM_FIELD_STATUS_APPROVED:
            continue
        if not approved_only and defn.status == CUSTOM_FIELD_STATUS_ARCHIVED:
            continue
        val = row.typed_display_value()
        if val is None or val == "":
            continue
        out.setdefault(row.asset_id, {})[defn.display_name] = val
    return out
