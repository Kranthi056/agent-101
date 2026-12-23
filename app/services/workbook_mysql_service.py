"""Pure-PyMySQL workbook lifecycle service (Phase 3 — zero SQLAlchemy imports).

Mirrors `app/services/workbook_service.py` using `WorkbookRepository`, `AssetRepository`,
`PendingUpdateRepository`, `VerificationRepository`, and `custom_field_mysql_service`.
Uses lazy imports for `openpyxl` and `app.utils.security` so stdlib-only unit tests run
cleanly without Flask/openpyxl installed.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import re
import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping, Sequence

from app.repositories.asset_repository import AssetRepository
from app.repositories.pending_update_repository import PendingUpdateRepository
from app.repositories.verification_repository import VerificationRepository
from app.repositories.workbook_repository import WorkbookRepository
from app.services.custom_field_mysql_service import (
    get_approved_custom_field_definitions_mysql,
    get_custom_field_map_for_assets_mysql,
    sync_detected_custom_fields_for_assets_mysql,
)
from app.services.status_service import compute_asset_statuses
from app.services.workbook_mapping_service import (
    CURRENT_EXPORT_COLUMNS,
    PENDING_EXPORT_COLUMNS,
    RENEWALS_EXPORT_COLUMNS,
    SHEET_CURRENT,
    SHEET_PENDING,
    SHEET_RENEWALS,
)
from app.utils.time_utils import compute_expiry, ensure_utc, to_ist_display, utc_now
from database.transaction import transaction

NO_ACTIVE_WORKBOOK_MESSAGE = "No active sheet is available. Please upload the current workbook to continue."
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


class WorkbookMySQLError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _sanitize_excel_cell(value: Any) -> Any:
    if value is None or isinstance(value, (int, float, bool, dt.date, dt.datetime)):
        return value
    text = str(value)
    if text and text[0] in _FORMULA_PREFIXES:
        return "'" + text
    return text


def _sanitize_display_filename(filename: str) -> str:
    base = Path(filename or "workbook.xlsx").name
    cleaned = re.sub(r"[^\w.\- ()]", "_", base).strip()
    return cleaned[:200] or "workbook.xlsx"


def _parse_iso_date(value: Any) -> dt.date | None:
    if value is None:
        return None
    if isinstance(value, dt.date):
        return value if not isinstance(value, dt.datetime) else value.date()
    text = str(value).strip()
    return dt.date.fromisoformat(text) if text else None


def _iso(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, (dt.date, dt.datetime)):
        return val.isoformat()
    return str(val)


def workbook_to_summary_dict(wb: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": wb["id"],
        "original_filename": wb["original_filename"],
        "state": wb["state"],
        "workbook_status": wb["state"],
        "validation_status": wb["validation_status"],
        "import_status": wb["import_status"],
        "is_active": bool(wb.get("is_active")),
        "source_format": wb.get("source_format") or "three_sheet",
        "sheet_names": list(wb.get("sheet_names_json") or []),
        "current_row_count": int(wb.get("current_row_count") or 0),
        "pending_row_count": int(wb.get("pending_row_count") or 0),
        "renewal_row_count": int(wb.get("renewal_row_count") or 0),
        "validation_summary": dict(wb.get("validation_summary_json") or {}),
        "last_import_summary": dict(wb.get("last_import_summary_json") or {}),
        "uploaded_by": wb.get("uploaded_by"),
        "uploaded_at_display": to_ist_display(wb.get("uploaded_at")) if isinstance(wb.get("uploaded_at"), dt.datetime) else None,
        "imported_at_display": to_ist_display(wb.get("imported_at")) if isinstance(wb.get("imported_at"), dt.datetime) else None,
        "expires_at_display": to_ist_display(wb.get("expires_at")) if isinstance(wb.get("expires_at"), dt.datetime) else None,
        "retention_status": wb.get("retention_status") or "ACTIVE",
        "deletion_status": wb.get("deletion_status") or "NOT_DELETED",
    }


def redact_workbook_summary_for_viewer(summary: dict[str, Any] | None) -> dict[str, Any] | None:
    if summary is None:
        return None
    return {
        "id": summary.get("id"),
        "original_filename": summary.get("original_filename"),
        "state": summary.get("state"),
        "workbook_status": summary.get("workbook_status"),
        "is_active": summary.get("is_active"),
        "expires_at_display": summary.get("expires_at_display"),
        "retention_status": summary.get("retention_status"),
    }


def _compute_sha256(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _compare_val(val: Any) -> Any:
    from decimal import Decimal

    if isinstance(val, dt.datetime):
        return val.isoformat()
    if isinstance(val, dt.date):
        return val.isoformat()
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float, Decimal)):
        return float(val)
    text = str(val).strip()
    return text if text != "" else None


def _get_threshold_days(
    pool: Any,
    *,
    explicit: int | None = None,
    connection: Any | None = None,
) -> int:
    from app.services.status_service import DEFAULT_WARNING_THRESHOLD_DAYS

    if explicit is not None:
        return max(0, int(explicit))
    try:
        raw = WorkbookRepository(pool=pool).get_system_setting(
            "expiry_warning_threshold_days",
            default=str(DEFAULT_WARNING_THRESHOLD_DAYS),
            connection=connection,
        )
        return max(0, int(raw)) if raw is not None else DEFAULT_WARNING_THRESHOLD_DAYS
    except (TypeError, ValueError):
        return DEFAULT_WARNING_THRESHOLD_DAYS


def build_replacement_preview_dict(
    existing_assets: Sequence[Mapping[str, Any]],
    existing_pending: Sequence[Mapping[str, Any]],
    existing_renewals: Sequence[Mapping[str, Any]],
    incoming_parsed: Mapping[str, Any],
) -> dict[str, Any]:
    """Dict-compatible replacement preview matching `workbook_merge_service.build_replacement_preview`."""
    old_map = {str(a["asset_id"]): a for a in existing_assets}
    new_map = {str(r["asset_id"]): r for r in incoming_parsed.get("current", [])}
    added = sorted(set(new_map) - set(old_map))
    removed = sorted(set(old_map) - set(new_map))
    changed: list[dict[str, Any]] = []
    for aid in sorted(set(old_map) & set(new_map)):
        a, r = old_map[aid], new_map[aid]
        diffs: list[dict[str, Any]] = []
        for field in (
            "organisation",
            "domain_or_subdomain",
            "domain_registrar",
            "domain_expiry_date",
            "ssl_provider",
            "ssl_expiry_date",
            "website_system",
        ):
            ov = _compare_val(a.get(field))
            nv = _compare_val(r.get(field))
            if ov != nv:
                diffs.append({"field": field, "old": ov, "new": nv})
        if diffs:
            changed.append({"asset_id": aid, "changes": diffs})
    return {
        "existing_counts": {
            "current": len(existing_assets),
            "pending": len(existing_pending),
            "renewals": len(existing_renewals),
        },
        "incoming_counts": {
            "current": len(incoming_parsed.get("current", [])),
            "pending": len(incoming_parsed.get("pending", [])),
            "renewals": len(incoming_parsed.get("renewals", [])),
        },
        "added_asset_ids": added[:50],
        "removed_asset_ids": removed[:50],
        "changed_assets": changed[:50],
        "added_count": len(added),
        "removed_count": len(removed),
        "changed_count": len(changed),
    }


def build_merge_preview_dict(
    existing_assets: Sequence[Mapping[str, Any]],
    existing_renewals: Sequence[Mapping[str, Any]],
    incoming_parsed: Mapping[str, Any],
) -> dict[str, Any]:
    """Dict-compatible merge preview matching `workbook_merge_service.build_merge_preview`."""
    old_map = {str(a["asset_id"]): a for a in existing_assets}
    existing_event_ids = {str(r["event_id"]) for r in existing_renewals}
    new_assets: list[str] = []
    safe_fills: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    potential_clears: list[dict[str, Any]] = []
    merge_fields = (
        "organisation",
        "domain_or_subdomain",
        "asset_type",
        "domain_registrar",
        "domain_purchase_date",
        "domain_purchase_cost",
        "domain_renewal_cost",
        "domain_expiry_date",
        "domain_auto_renew",
        "ssl_provider",
        "ssl_issue_date",
        "ssl_cost",
        "ssl_expiry_date",
        "website_system",
        "website_url",
        "notes",
    )
    for row in incoming_parsed.get("current", []):
        aid = str(row["asset_id"])
        if aid not in old_map:
            new_assets.append(aid)
            continue
        asset = old_map[aid]
        for field in merge_fields:
            if field == "domain_purchase_date" and asset.get("original_domain_purchase_date") is not None:
                continue
            ov = _compare_val(asset.get(field))
            nv = _compare_val(row.get(field))
            if ov is None and nv is not None:
                safe_fills.append({"asset_id": aid, "field": field, "new": nv})
            elif ov is not None and nv is None:
                potential_clears.append({"asset_id": aid, "field": field, "existing": ov})
            elif ov != nv:
                conflicts.append({"asset_id": aid, "field": field, "existing": ov, "incoming": nv})

    inc_renewals = incoming_parsed.get("renewals", [])
    duplicate_events = [r["event_id"] for r in inc_renewals if str(r["event_id"]) in existing_event_ids]
    new_renewal_events = [r["event_id"] for r in inc_renewals if str(r["event_id"]) not in existing_event_ids]
    return {
        "new_assets": new_assets,
        "safe_fills": safe_fills[:100],
        "conflicts": conflicts[:100],
        "potential_clears": potential_clears[:100],
        "new_pending_count": len(incoming_parsed.get("pending", [])),
        "duplicate_renewal_events": duplicate_events,
        "staged_renewal_events": new_renewal_events,
        "counts": {
            "new_assets": len(new_assets),
            "safe_fills": len(safe_fills),
            "conflicts": len(conflicts),
            "potential_clears": len(potential_clears),
            "duplicate_renewals": len(duplicate_events),
            "staged_renewals": len(new_renewal_events),
        },
    }


def _build_asset_payload(
    workbook_id: str,
    row: Mapping[str, Any],
    created_at: dt.datetime,
    expires_at: dt.datetime,
    *,
    threshold_days: int = 15,
) -> dict[str, Any]:
    purchase_dt = _parse_iso_date(row.get("domain_purchase_date"))
    dom_exp = _parse_iso_date(row.get("domain_expiry_date"))
    ssl_exp = _parse_iso_date(row.get("ssl_expiry_date"))
    dom_prog = bool(row.get("domain_renewal_in_progress", False))
    ssl_prog = bool(row.get("ssl_renewal_in_progress", False))

    computed = compute_asset_statuses(
        SimpleNamespace(
            domain_expiry_date=dom_exp,
            domain_renewal_in_progress=dom_prog,
            ssl_expiry_date=ssl_exp,
            ssl_renewal_in_progress=ssl_prog,
        ),
        threshold_days=threshold_days,
    )
    return {
        "workbook_id": workbook_id,
        "asset_id": row["asset_id"],
        "serial_number": row.get("serial_number"),
        "organisation": row.get("organisation"),
        "domain_or_subdomain": row["domain_or_subdomain"],
        "asset_type": row.get("asset_type"),
        "parent_registered_root_domain": row.get("parent_registered_root_domain"),
        "record_owner": row.get("record_owner"),
        "domain_registrar": row.get("domain_registrar"),
        "domain_purchase_date": purchase_dt,
        "original_domain_purchase_date": purchase_dt,
        "domain_purchase_cost": row.get("domain_purchase_cost"),
        "domain_renewal_cost": row.get("domain_renewal_cost"),
        "latest_domain_renewal_start_date": _parse_iso_date(row.get("latest_domain_renewal_start_date")),
        "domain_expiry_date": dom_exp,
        "domain_auto_renew": row.get("domain_auto_renew") or "UNKNOWN",
        "domain_renewal_status": computed["domain"]["status"],
        "domain_expiry_notification": row.get("domain_expiry_notification"),
        "domain_renewal_in_progress": dom_prog,
        "ssl_provider": row.get("ssl_provider"),
        "ssl_issue_date": _parse_iso_date(row.get("ssl_issue_date")),
        "ssl_cost": row.get("ssl_cost"),
        "ssl_expiry_date": ssl_exp,
        "ssl_renewal_status": computed["ssl"]["status"],
        "ssl_hostname": row.get("ssl_hostname"),
        "ssl_renewal_in_progress": ssl_prog,
        "website_system": row.get("website_system"),
        "website_url": row.get("website_url"),
        # Uploaded rows are NEVER independently verified on upload
        "domain_verification_status": "Unverified",
        "ssl_verification_status": "Unverified",
        "verification_status": "Unverified",
        "verification_source": row.get("verification_source"),
        "last_independently_verified_at": None,
        "ssl_check_status": row.get("ssl_check_status"),
        "monitoring_enabled": bool(row.get("monitoring_enabled", False)),
        "missing_fields": row.get("missing_fields"),
        "notes": row.get("notes"),
        "extra_fields_json": dict(row.get("extra_fields") or {}),
        "created_at": created_at,
        "updated_at": created_at,
        "expires_at": expires_at,
        "retention_status": "ACTIVE",
        "scheduled_deletion_status": "SCHEDULED",
    }


def _persist_parsed_rows_mysql(
    *,
    pool: Any,
    workbook: Mapping[str, Any],
    parsed_data: Mapping[str, Any],
    guidance_entries: Sequence[Mapping[str, Any]],
    connection: Any,
    now: dt.datetime,
) -> dict[str, int]:
    wb_id = str(workbook["id"])
    created_at = ensure_utc(workbook.get("created_at")) or now
    expires_at = ensure_utc(workbook.get("expires_at")) or compute_expiry(created_at)

    asset_repo = AssetRepository(pool=pool)
    pending_repo = PendingUpdateRepository(pool=pool)
    ver_repo = VerificationRepository(pool=pool)
    wb_repo = WorkbookRepository(pool=pool)

    threshold_days = _get_threshold_days(pool, connection=connection)
    asset_lookup: dict[str, dict[str, Any]] = {}
    extra_pairs: list[tuple[Mapping[str, Any], dict[str, Any]]] = []

    for row in parsed_data.get("current", []):
        payload = _build_asset_payload(wb_id, row, created_at, expires_at, threshold_days=threshold_days)
        new_id = asset_repo.create_asset(payload, now=now, connection=connection)
        rec = {**payload, "id": new_id}
        asset_lookup[str(row["asset_id"])] = rec
        if row.get("extra_fields"):
            extra_pairs.append((rec, dict(row["extra_fields"])))

    for row in parsed_data.get("current", []):
        parent_code = row.get("parent_domain_code")
        if parent_code and parent_code in asset_lookup:
            child = asset_lookup[str(row["asset_id"])]
            parent = asset_lookup[str(parent_code)]
            if child["id"] != parent["id"]:
                asset_repo.set_parent_domain_id(
                    int(child["id"]), wb_id, int(parent["id"]), now=now, connection=connection
                )

    cf_stats = {"detected_definitions_created": 0, "values_stored": 0}
    if extra_pairs:
        cf_stats = sync_detected_custom_fields_for_assets_mysql(
            pool=pool,
            workbook=workbook,
            asset_rows=extra_pairs,
            source_sheet=SHEET_CURRENT,
            connection=connection,
            now=now,
        )

    for row in parsed_data.get("pending", []):
        code = str(row["target_asset_code"])
        target = asset_lookup.get(code)
        raw_status = str(row.get("processing_status") or "PENDING_CONFIRMATION").upper()
        # Never allow uploaded pending rows to enter as VERIFIED/APPLIED/APPROVED
        if raw_status in ("VERIFIED", "APPLIED", "APPROVED"):
            raw_status = "PENDING_CONFIRMATION"
        pending_repo.create_pending_update(
            {
                "update_id": row.get("update_id") or f"UPD-{uuid.uuid4().hex[:8].upper()}",
                "workbook_id": wb_id,
                "asset_id": target["id"] if target else None,
                "target_asset_code": code,
                "organisation": row.get("organisation") or (target.get("organisation") if target else None),
                "hostname_or_domain": row.get("hostname_or_domain") or (target.get("domain_or_subdomain") if target else None),
                "asset_type": row.get("asset_type") or (target.get("asset_type") if target else None),
                "source_channel": row.get("source_channel") or "WORKBOOK_UPLOAD",
                "sender_identity": row.get("sender_identity"),
                "update_type": row["update_type"],
                "field_name": row.get("field_name"),
                "previous_value": row.get("previous_value"),
                "proposed_value": row.get("proposed_value"),
                "parsed_renewal_start_date": _parse_iso_date(row.get("parsed_renewal_start_date")),
                "parsed_expiry_date": _parse_iso_date(row.get("parsed_expiry_date")),
                "evidence_reference": row.get("evidence_reference"),
                "processing_status": raw_status,
                "rejection_reason": row.get("rejection_reason"),
                "notes": row.get("notes"),
                "extra_fields_json": dict(row.get("extra_fields") or {}),
                "received_at": created_at,
                "created_at": created_at,
                "expires_at": expires_at,
            },
            now=now,
            connection=connection,
        )

    for row in parsed_data.get("renewals", []):
        code = str(row["asset_code"])
        target = asset_lookup.get(code)
        ver_repo.create_renewal_event(
            {
                "event_id": row["event_id"],
                "workbook_id": wb_id,
                "asset_id": target["id"] if target else None,
                "asset_code": code,
                "organisation": row.get("organisation") or (target.get("organisation") if target else None),
                "hostname_or_root_domain": row.get("hostname_or_root_domain") or (target.get("domain_or_subdomain") if target else None),
                "asset_type": row.get("asset_type") or (target.get("asset_type") if target else None),
                "renewal_type": row["renewal_type"],
                "previous_issue_or_start_date": _parse_iso_date(row.get("previous_issue_or_start_date")),
                "previous_expiry_date": _parse_iso_date(row.get("previous_expiry_date")),
                "new_issue_or_start_date": _parse_iso_date(row.get("new_issue_or_start_date")),
                "new_expiry_date": _parse_iso_date(row.get("new_expiry_date")),
                "effective_renewal_date": _parse_iso_date(row["effective_renewal_date"]),
                "source_channel": row.get("source_channel"),
                "authorised_sender": row.get("authorised_sender"),
                "verification_method": row.get("verification_method"),
                "confirmation_status": row.get("confirmation_status") or "RECORDED",
                "provider": row.get("provider"),
                "renewal_cost": row.get("renewal_cost"),
                "currency": row.get("currency"),
                "invoice_reference": row.get("invoice_reference"),
                "notes": row.get("notes"),
                "extra_fields_json": dict(row.get("extra_fields") or {}),
                "created_at": created_at,
                "expires_at": expires_at,
            },
            now=now,
            connection=connection,
        )

    if guidance_entries:
        wb_repo.add_guidance_entries(wb_id, guidance_entries, expires_at=expires_at, now=now, connection=connection)

    return {
        "current_imported": len(parsed_data.get("current", [])),
        "pending_imported": len(parsed_data.get("pending", [])),
        "renewals_imported": len(parsed_data.get("renewals", [])),
        "guidance_imported": len(guidance_entries),
        "custom_fields_detected": cf_stats["detected_definitions_created"],
        "custom_field_values_stored": cf_stats["values_stored"],
    }


def _record_transition(
    wb_repo: WorkbookRepository,
    wb: Mapping[str, Any],
    to_state: str,
    action: str,
    actor_email: str,
    *,
    message: str = "",
    now: dt.datetime,
    connection: Any,
) -> None:
    exp = ensure_utc(wb.get("expires_at")) or compute_expiry(now)
    wb_repo.add_status_history(
        workbook_id=str(wb["id"]),
        from_state=str(wb.get("state") or ""),
        to_state=to_state,
        action=action,
        actor_email=actor_email,
        message=message,
        expires_at=exp,
        now=now,
        connection=connection,
    )


def get_active_workbook_mysql(*, pool: Any, now: dt.datetime | None = None) -> dict[str, Any] | None:
    return WorkbookRepository(pool=pool).get_active_workbook(now=now)


def require_active_workbook_mysql(*, pool: Any, now: dt.datetime | None = None) -> dict[str, Any]:
    wb = get_active_workbook_mysql(pool=pool, now=now)
    if wb is None:
        raise WorkbookMySQLError(NO_ACTIVE_WORKBOOK_MESSAGE, status_code=423)
    return wb


def get_workbook_by_id_mysql(*, pool: Any, workbook_id: str, now: dt.datetime | None = None) -> dict[str, Any]:
    wb = WorkbookRepository(pool=pool).find_by_id(workbook_id, now=now)
    if wb is None:
        raise WorkbookMySQLError("Workbook not found or has expired under the 10-day retention policy.", 404)
    return wb


def get_status_snapshot_mysql(
    *,
    pool: Any,
    include_admin_details: bool = True,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    wb_repo = WorkbookRepository(pool=pool)
    ts = now or utc_now()
    active_wb = wb_repo.get_active_workbook(now=ts)
    active_summary = workbook_to_summary_dict(active_wb) if active_wb else None
    if not include_admin_details:
        return {
            "has_active_workbook": active_wb is not None,
            "system_state": active_wb["state"] if active_wb else "NO_ACTIVE_WORKBOOK",
            "message": None if active_wb else NO_ACTIVE_WORKBOOK_MESSAGE,
            "active_workbook": redact_workbook_summary_for_viewer(active_summary),
            "upload_history": [],
            "processing_history": [],
            "guidance_entries": [],
        }

    recent = wb_repo.list_recent(limit=20, now=ts)
    history = wb_repo.list_status_history(limit=25, now=ts)
    guidance = wb_repo.list_guidance_entries(str(active_wb["id"]), now=ts) if active_wb else []
    return {
        "has_active_workbook": active_wb is not None,
        "system_state": active_wb["state"] if active_wb else "NO_ACTIVE_WORKBOOK",
        "message": None if active_wb else NO_ACTIVE_WORKBOOK_MESSAGE,
        "active_workbook": active_summary,
        "upload_history": [workbook_to_summary_dict(w) for w in recent],
        "processing_history": history,
        "guidance_entries": guidance,
    }


def get_preview_payload_mysql(*, pool: Any, workbook_id: str, now: dt.datetime | None = None) -> dict[str, Any]:
    wb = get_workbook_by_id_mysql(pool=pool, workbook_id=workbook_id, now=now)
    payload = wb.get("parsed_payload_json") or {}
    parsed = payload.get("parsed_data") or {"current": [], "pending": [], "renewals": []}
    return {
        "workbook": workbook_to_summary_dict(wb),
        "validation": dict(wb.get("validation_summary_json") or {}),
        "sample_rows": {
            "current": list(parsed.get("current", []))[:25],
            "pending": list(parsed.get("pending", []))[:25],
            "renewals": list(parsed.get("renewals", []))[:25],
        },
        "guidance_entries": list(payload.get("guidance_entries", []))[:50],
    }


def _promote_file(staging_dir: Path | None, active_dir: Path | None, stored_filename: str | None) -> tuple[Path, Path] | None:
    if not stored_filename or not staging_dir or not active_dir:
        return None
    from app.utils.security import resolve_confined_path

    staging_path = resolve_confined_path(staging_dir, stored_filename)
    active_dir.mkdir(parents=True, exist_ok=True)
    active_path = resolve_confined_path(active_dir, stored_filename)
    if staging_path.exists():
        shutil.move(str(staging_path), str(active_path))
        return (staging_path, active_path)
    return None


def _revert_file(moved: tuple[Path, Path] | None) -> None:
    if not moved:
        return
    staging_path, active_path = moved
    try:
        if active_path.exists() and not staging_path.exists():
            shutil.move(str(active_path), str(staging_path))
    except OSError:
        pass


def upload_and_validate_mysql(
    *,
    pool: Any,
    file_storage: Any,
    actor_email: str,
    staging_dir: Path,
    allowed_extensions: Sequence[str] = (".xlsx",),
    max_uncompressed_bytes: int = 50 * 1024 * 1024,
    max_entries: int = 2000,
    max_rows_per_sheet: int = 5000,
    validator_fn: Callable[..., dict[str, Any]] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    if not file_storage or not getattr(file_storage, "filename", None):
        raise WorkbookMySQLError("No workbook file was provided.", 400)
    ext = Path(file_storage.filename).suffix.lower()
    if ext not in allowed_extensions:
        raise WorkbookMySQLError("Only .xlsx Excel workbooks are permitted.", 400)

    from app.utils.security import UnsafeFileError, resolve_confined_path

    display_name = _sanitize_display_filename(file_storage.filename)
    workbook_id = str(uuid.uuid4())
    stored_filename = f"{workbook_id}.xlsx"
    staging_dir.mkdir(parents=True, exist_ok=True)
    try:
        dest_path = resolve_confined_path(staging_dir, stored_filename)
    except UnsafeFileError as exc:
        raise WorkbookMySQLError(str(exc), 400) from exc

    file_storage.save(str(dest_path))
    file_size = dest_path.stat().st_size
    if file_size == 0:
        dest_path.unlink(missing_ok=True)
        raise WorkbookMySQLError("Uploaded file is empty.", 400)

    if validator_fn is None:
        from app.services.workbook_validation_service import validate_and_parse_workbook

        validator_fn = validate_and_parse_workbook

    result = validator_fn(
        dest_path,
        max_uncompressed_bytes=max_uncompressed_bytes,
        max_entries=max_entries,
        max_rows_per_sheet=max_rows_per_sheet,
    )

    ts = ensure_utc(now) or utc_now()
    exp = compute_expiry(ts)
    is_valid = bool(result.get("is_valid"))
    final_state = "READY_FOR_IMPORT" if is_valid else "VALIDATION_FAILED"
    summary = {
        "is_valid": is_valid,
        "source_format": result.get("source_format"),
        "headers": result.get("headers", {}),
        "valid_counts": result.get("valid_counts", {}),
        "invalid_counts": result.get("invalid_counts", {}),
        "errors": result.get("errors", []),
        "warnings": result.get("warnings", []),
        "missing_info": result.get("missing_info", []),
        "duplicates": result.get("duplicates", []),
        "unknown_columns": result.get("unknown_columns", []),
        "guidance_count": len(result.get("guidance_entries", [])),
    }
    wb_repo = WorkbookRepository(pool=pool)
    with transaction(pool=pool) as conn:
        wb_data = {
            "id": workbook_id,
            "original_filename": display_name,
            "stored_filename": stored_filename,
            "storage_scope": "staging",
            "sha256_hash": _compute_sha256(dest_path),
            "file_size_bytes": file_size,
            "state": final_state,
            "validation_status": "PASSED" if is_valid else "FAILED",
            "import_status": "NOT_IMPORTED",
            "is_active": False,
            "source_format": result.get("source_format", "invalid"),
            "sheet_names_json": result.get("sheet_names", []),
            "current_row_count": int(result.get("row_counts", {}).get("current", 0)),
            "pending_row_count": int(result.get("row_counts", {}).get("pending", 0)),
            "renewal_row_count": int(result.get("row_counts", {}).get("renewals", 0)),
            "validation_summary_json": summary,
            "parsed_payload_json": (
                {
                    "parsed_data": result.get("parsed_data", {}),
                    "guidance_entries": result.get("guidance_entries", []),
                }
                if is_valid
                else None
            ),
            "uploaded_by": actor_email,
            "uploaded_at": ts,
            "created_at": ts,
            "expires_at": exp,
        }
        wb_repo.create_workbook(wb_data, now=ts, connection=conn)
        _record_transition(wb_repo, wb_data, "VALIDATING", "UPLOAD", actor_email, message=f"Uploaded {display_name}", now=ts, connection=conn)
        _record_transition(wb_repo, {**wb_data, "state": "VALIDATING"}, final_state, "VALIDATE", actor_email, now=ts, connection=conn)
        return wb_repo.find_by_id(workbook_id, now=ts, include_expired=True, connection=conn) or wb_data


def revalidate_workbook_mysql(
    *,
    pool: Any,
    workbook_id: str,
    actor_email: str,
    staging_dir: Path,
    max_uncompressed_bytes: int = 50 * 1024 * 1024,
    max_entries: int = 2000,
    max_rows_per_sheet: int = 5000,
    validator_fn: Callable[..., dict[str, Any]] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    wb = get_workbook_by_id_mysql(pool=pool, workbook_id=workbook_id, now=now)
    if not wb.get("stored_filename") or wb.get("storage_scope") != "staging":
        raise WorkbookMySQLError("Only staged workbooks can be re-validated.", 400)
    from app.utils.security import resolve_confined_path

    dest_path = resolve_confined_path(staging_dir, str(wb["stored_filename"]))
    if not dest_path.exists():
        raise WorkbookMySQLError("Staged workbook file is no longer available.", 404)

    if validator_fn is None:
        from app.services.workbook_validation_service import validate_and_parse_workbook

        validator_fn = validate_and_parse_workbook

    result = validator_fn(
        dest_path,
        max_uncompressed_bytes=max_uncompressed_bytes,
        max_entries=max_entries,
        max_rows_per_sheet=max_rows_per_sheet,
    )
    ts = ensure_utc(now) or utc_now()
    is_valid = bool(result.get("is_valid"))
    final_state = "READY_FOR_IMPORT" if is_valid else "VALIDATION_FAILED"
    summary = {
        "is_valid": is_valid,
        "source_format": result.get("source_format"),
        "headers": result.get("headers", {}),
        "valid_counts": result.get("valid_counts", {}),
        "invalid_counts": result.get("invalid_counts", {}),
        "errors": result.get("errors", []),
        "warnings": result.get("warnings", []),
        "missing_info": result.get("missing_info", []),
        "duplicates": result.get("duplicates", []),
        "unknown_columns": result.get("unknown_columns", []),
        "guidance_count": len(result.get("guidance_entries", [])),
    }
    wb_repo = WorkbookRepository(pool=pool)
    with transaction(pool=pool) as conn:
        wb_repo.update_validation_result(
            workbook_id,
            source_format=result.get("source_format", "invalid"),
            sheet_names=result.get("sheet_names", []),
            current_row_count=int(result.get("row_counts", {}).get("current", 0)),
            pending_row_count=int(result.get("row_counts", {}).get("pending", 0)),
            renewal_row_count=int(result.get("row_counts", {}).get("renewals", 0)),
            validation_status="PASSED" if is_valid else "FAILED",
            validation_summary=summary,
            parsed_payload=(
                {"parsed_data": result.get("parsed_data", {}), "guidance_entries": result.get("guidance_entries", [])}
                if is_valid
                else None
            ),
            state=final_state,
            connection=conn,
        )
        _record_transition(wb_repo, wb, final_state, "REVALIDATE", actor_email, now=ts, connection=conn)
        return wb_repo.find_by_id(workbook_id, now=ts, include_expired=True, connection=conn) or wb


def initial_import_mysql(
    *,
    pool: Any,
    workbook_id: str,
    actor_email: str,
    confirmed: bool = False,
    staging_dir: Path | None = None,
    active_dir: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    if not confirmed:
        raise WorkbookMySQLError("Explicit administrator confirmation is required before import.", 400)
    ts = ensure_utc(now) or utc_now()
    if get_active_workbook_mysql(pool=pool, now=ts) is not None:
        raise WorkbookMySQLError("An active workbook already exists. Use Replace or Merge instead.", 409)

    wb = get_workbook_by_id_mysql(pool=pool, workbook_id=workbook_id, now=ts)
    if wb.get("validation_status") != "PASSED" or wb.get("state") != "READY_FOR_IMPORT":
        raise WorkbookMySQLError("Workbook has not passed validation and cannot be imported.", 400)
    payload = wb.get("parsed_payload_json")
    if not payload:
        raise WorkbookMySQLError("Parsed workbook preview data is missing. Please re-upload.", 400)

    moved: tuple[Path, Path] | None = None
    wb_repo = WorkbookRepository(pool=pool)
    try:
        with transaction(pool=pool) as conn:
            counts = _persist_parsed_rows_mysql(
                pool=pool,
                workbook=wb,
                parsed_data=payload["parsed_data"],
                guidance_entries=payload.get("guidance_entries", []),
                connection=conn,
                now=ts,
            )
            moved = _promote_file(staging_dir, active_dir, wb.get("stored_filename"))
            summary = {"mode": "INITIAL_IMPORT", "source_format": wb.get("source_format"), **counts}
            wb_repo.activate_workbook(
                workbook_id,
                storage_scope="active",
                last_import_summary=summary,
                imported_at=ts,
                connection=conn,
            )
            wb_repo.set_system_workbook_state("ACTIVE", now=ts, connection=conn)
            _record_transition(wb_repo, wb, "ACTIVE", "INITIAL_IMPORT", actor_email, message="Set as active workbook.", now=ts, connection=conn)
            return wb_repo.find_by_id(workbook_id, now=ts, include_expired=True, connection=conn) or {**wb, "is_active": True, "state": "ACTIVE"}
    except WorkbookMySQLError:
        _revert_file(moved)
        raise
    except Exception as exc:
        _revert_file(moved)
        raise WorkbookMySQLError(f"Initial import failed and was rolled back: {exc}", 500) from exc


def preview_replace_mysql(*, pool: Any, workbook_id: str, now: dt.datetime | None = None) -> dict[str, Any]:
    ts = now or utc_now()
    active_wb = require_active_workbook_mysql(pool=pool, now=ts)
    incoming_wb = get_workbook_by_id_mysql(pool=pool, workbook_id=workbook_id, now=ts)
    if incoming_wb["id"] == active_wb["id"]:
        raise WorkbookMySQLError("Uploaded workbook is already the active workbook.", 400)
    if incoming_wb.get("validation_status") != "PASSED" or not incoming_wb.get("parsed_payload_json"):
        raise WorkbookMySQLError("Replacement workbook must pass validation before preview.", 400)

    wb_id = str(active_wb["id"])
    assets = AssetRepository(pool=pool).list_by_workbook(wb_id, now=ts)
    pending = PendingUpdateRepository(pool=pool).list_by_workbook(wb_id, now=ts)
    renewals = VerificationRepository(pool=pool).list_renewal_events_by_workbook(wb_id, now=ts)
    return {
        "active_workbook": workbook_to_summary_dict(active_wb),
        "incoming_workbook": workbook_to_summary_dict(incoming_wb),
        "diff": build_replacement_preview_dict(
            assets, pending, renewals, incoming_wb["parsed_payload_json"]["parsed_data"]
        ),
    }


def replace_active_workbook_mysql(
    *,
    pool: Any,
    workbook_id: str,
    actor_email: str,
    confirmed: bool = False,
    staging_dir: Path | None = None,
    active_dir: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Deactivate old workbook BEFORE activating replacement (satisfies uq_workbooks_single_active)."""
    if not confirmed:
        raise WorkbookMySQLError("Explicit confirmation is required to replace the active workbook.", 400)
    ts = ensure_utc(now) or utc_now()
    old_wb = require_active_workbook_mysql(pool=pool, now=ts)
    new_wb = get_workbook_by_id_mysql(pool=pool, workbook_id=workbook_id, now=ts)
    if new_wb["id"] == old_wb["id"]:
        raise WorkbookMySQLError("Cannot replace active workbook with itself.", 400)
    if new_wb.get("validation_status") != "PASSED" or not new_wb.get("parsed_payload_json"):
        raise WorkbookMySQLError("Replacement workbook has not passed validation.", 400)

    old_id = str(old_wb["id"])
    old_file_name = old_wb.get("stored_filename")
    moved: tuple[Path, Path] | None = None
    wb_repo = WorkbookRepository(pool=pool)
    asset_repo = AssetRepository(pool=pool)
    pending_repo = PendingUpdateRepository(pool=pool)
    ver_repo = VerificationRepository(pool=pool)

    try:
        with transaction(pool=pool) as conn:
            # 1) Deactivate old workbook FIRST so generated unique active_slot is freed
            wb_repo.deactivate_workbook(old_id, state="REPLACED", import_status="REPLACED", connection=conn)
            _record_transition(wb_repo, old_wb, "REPLACED", "REPLACED", actor_email, now=ts, connection=conn)

            # 2) Clear replaced workbook child rows
            pending_repo.delete_by_workbook(old_id, connection=conn)
            ver_repo.delete_renewals_by_workbook(old_id, connection=conn)
            asset_repo.delete_by_workbook(old_id, connection=conn)
            wb_repo.delete_guidance_by_workbook(old_id, connection=conn)

            # 3) Persist new workbook rows and activate
            payload = new_wb["parsed_payload_json"]
            counts = _persist_parsed_rows_mysql(
                pool=pool,
                workbook=new_wb,
                parsed_data=payload["parsed_data"],
                guidance_entries=payload.get("guidance_entries", []),
                connection=conn,
                now=ts,
            )
            moved = _promote_file(staging_dir, active_dir, new_wb.get("stored_filename"))
            summary = {"mode": "REPLACE_ACTIVE_WORKBOOK", "replaced_workbook_id": old_id, **counts}
            wb_repo.activate_workbook(
                str(new_wb["id"]),
                storage_scope="active",
                last_import_summary=summary,
                imported_at=ts,
                connection=conn,
            )
            wb_repo.set_system_workbook_state("ACTIVE", now=ts, connection=conn)
            _record_transition(wb_repo, new_wb, "ACTIVE", "REPLACE_COMPLETE", actor_email, now=ts, connection=conn)
            reloaded = wb_repo.find_by_id(str(new_wb["id"]), now=ts, include_expired=True, connection=conn)
    except WorkbookMySQLError:
        _revert_file(moved)
        raise
    except Exception as exc:
        _revert_file(moved)
        raise WorkbookMySQLError(f"Workbook replacement failed and was rolled back: {exc}", 500) from exc

    if old_file_name and active_dir:
        try:
            from app.utils.security import UnsafeFileError, resolve_confined_path

            resolve_confined_path(active_dir, str(old_file_name)).unlink(missing_ok=True)
        except (UnsafeFileError, OSError):
            pass

    return reloaded or {**new_wb, "is_active": True, "state": "ACTIVE"}


def preview_merge_mysql(*, pool: Any, workbook_id: str, now: dt.datetime | None = None) -> dict[str, Any]:
    ts = now or utc_now()
    active_wb = require_active_workbook_mysql(pool=pool, now=ts)
    incoming_wb = get_workbook_by_id_mysql(pool=pool, workbook_id=workbook_id, now=ts)
    if incoming_wb["id"] == active_wb["id"]:
        raise WorkbookMySQLError("Cannot merge the active workbook into itself.", 400)
    if incoming_wb.get("validation_status") != "PASSED" or not incoming_wb.get("parsed_payload_json"):
        raise WorkbookMySQLError("Merge workbook must pass validation before preview.", 400)

    wb_id = str(active_wb["id"])
    assets = AssetRepository(pool=pool).list_by_workbook(wb_id, now=ts)
    renewals = VerificationRepository(pool=pool).list_renewal_events_by_workbook(wb_id, now=ts)
    return {
        "active_workbook": workbook_to_summary_dict(active_wb),
        "incoming_workbook": workbook_to_summary_dict(incoming_wb),
        "diff": build_merge_preview_dict(
            assets, renewals, incoming_wb["parsed_payload_json"]["parsed_data"]
        ),
    }


def execute_merge_mysql(
    *,
    pool: Any,
    workbook_id: str,
    actor_email: str,
    confirmed: bool = False,
    accept_conflicts: Mapping[str, str] | None = None,
    clear_fields: Sequence[str] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    if not confirmed:
        raise WorkbookMySQLError("Explicit confirmation is required to merge workbooks.", 400)
    ts = ensure_utc(now) or utc_now()
    active_wb = require_active_workbook_mysql(pool=pool, now=ts)
    incoming_wb = get_workbook_by_id_mysql(pool=pool, workbook_id=workbook_id, now=ts)
    if incoming_wb["id"] == active_wb["id"]:
        raise WorkbookMySQLError("Cannot merge the active workbook into itself.", 400)
    if incoming_wb.get("validation_status") != "PASSED" or not incoming_wb.get("parsed_payload_json"):
        raise WorkbookMySQLError("Merge workbook has not passed validation.", 400)

    wb_id = str(active_wb["id"])
    active_created = ensure_utc(active_wb.get("created_at")) or ts
    active_exp = ensure_utc(active_wb.get("expires_at")) or compute_expiry(active_created)
    conflict_choices = dict(accept_conflicts or {})
    clear_set = set(clear_fields or ())
    parsed = incoming_wb["parsed_payload_json"]["parsed_data"]

    wb_repo = WorkbookRepository(pool=pool)
    asset_repo = AssetRepository(pool=pool)
    pending_repo = PendingUpdateRepository(pool=pool)
    ver_repo = VerificationRepository(pool=pool)

    stats = {
        "assets_added": 0,
        "fields_filled": 0,
        "conflicts_resolved_incoming": 0,
        "conflicts_kept_existing": 0,
        "fields_cleared": 0,
        "pending_added": 0,
        "renewals_skipped_duplicate": 0,
        "renewals_staged_pending": 0,
        "custom_fields_detected": 0,
        "custom_field_values_stored": 0,
    }

    with transaction(pool=pool) as conn:
        threshold_days = _get_threshold_days(pool, connection=conn)
        existing_assets = {
            str(a["asset_id"]): a for a in asset_repo.list_by_workbook(wb_id, now=ts, connection=conn)
        }
        existing_event_ids = {
            str(r["event_id"]) for r in ver_repo.list_renewal_events_by_workbook(wb_id, now=ts, connection=conn)
        }
        extra_pairs: list[tuple[Mapping[str, Any], dict[str, Any]]] = []

        for row in parsed.get("current", []):
            aid = str(row["asset_id"])
            if aid not in existing_assets:
                payload = _build_asset_payload(
                    wb_id, row, active_created, active_exp, threshold_days=threshold_days
                )
                new_id = asset_repo.create_asset(payload, now=ts, connection=conn)
                existing_assets[aid] = {**payload, "id": new_id}
                stats["assets_added"] += 1
                if row.get("extra_fields"):
                    extra_pairs.append((existing_assets[aid], dict(row["extra_fields"])))
                continue

            asset = existing_assets[aid]
            updates: dict[str, Any] = {}
            for field, inc_val in row.items():
                if field in ("asset_id", "extra_fields", "parent_domain_code", "missing_fields"):
                    continue
                # Immutable original_domain_purchase_date protection
                if field in ("original_domain_purchase_date", "domain_purchase_date") and asset.get("original_domain_purchase_date") is not None:
                    continue
                cur_val = asset.get(field)
                cur_cmp = _compare_val(cur_val)
                inc_cmp = _compare_val(inc_val)
                key = f"{aid}.{field}"
                target_val = _parse_iso_date(inc_val) if field.endswith("_date") else inc_val
                if cur_cmp is None and inc_cmp is not None:
                    updates[field] = target_val
                    stats["fields_filled"] += 1
                elif cur_cmp is not None and inc_cmp is None:
                    if key in clear_set:
                        updates[field] = None
                        stats["fields_cleared"] += 1
                elif cur_cmp != inc_cmp:
                    if conflict_choices.get(key, "existing") == "incoming":
                        updates[field] = target_val
                        stats["conflicts_resolved_incoming"] += 1
                    else:
                        stats["conflicts_kept_existing"] += 1
            if updates:
                asset_repo.update_approved_fields(
                    int(asset["id"]), wb_id, updates, preserve_immutable_purchase_date=True, now=ts, connection=conn
                )
                asset.update(updates)
            if row.get("extra_fields"):
                extra_pairs.append((asset, dict(row["extra_fields"])))

        # Resolve and link parent_domain_id relationships across merged + existing assets
        for row in parsed.get("current", []):
            parent_code = row.get("parent_domain_code")
            if not parent_code:
                continue
            aid = str(row["asset_id"])
            child = existing_assets.get(aid)
            parent = existing_assets.get(str(parent_code))
            if child and parent and int(child["id"]) != int(parent["id"]):
                if child.get("parent_domain_id") != int(parent["id"]):
                    asset_repo.set_parent_domain_id(
                        int(child["id"]), wb_id, int(parent["id"]), now=ts, connection=conn
                    )
                    child["parent_domain_id"] = int(parent["id"])

        if extra_pairs:
            cf_stats = sync_detected_custom_fields_for_assets_mysql(
                pool=pool,
                workbook=active_wb,
                asset_rows=extra_pairs,
                source_sheet=SHEET_CURRENT,
                connection=conn,
                now=ts,
            )
            stats["custom_fields_detected"] = cf_stats["detected_definitions_created"]
            stats["custom_field_values_stored"] = cf_stats["values_stored"]

        # Uploaded pending rows are always forced to PENDING_CONFIRMATION
        for row in parsed.get("pending", []):
            code = str(row["target_asset_code"])
            target = existing_assets.get(code)
            pending_repo.create_pending_update(
                {
                    "update_id": row.get("update_id") or f"UPD-{uuid.uuid4().hex[:8].upper()}",
                    "workbook_id": wb_id,
                    "asset_id": target["id"] if target else None,
                    "target_asset_code": code,
                    "update_type": row["update_type"],
                    "field_name": row.get("field_name"),
                    "previous_value": row.get("previous_value"),
                    "proposed_value": row.get("proposed_value"),
                    "source_channel": row.get("source_channel") or "WORKBOOK_UPLOAD",
                    "sender_identity": row.get("sender_identity"),
                    "processing_status": "PENDING_CONFIRMATION",
                    "notes": row.get("notes"),
                    "created_at": ts,
                    "received_at": ts,
                    "expires_at": active_exp,
                },
                now=ts,
                connection=conn,
            )
            stats["pending_added"] += 1

        # Merged renewal events are staged for manual verification (never auto-confirmed)
        for row in parsed.get("renewals", []):
            if str(row["event_id"]) in existing_event_ids:
                stats["renewals_skipped_duplicate"] += 1
                continue
            code = str(row["asset_code"])
            target = existing_assets.get(code)
            pending_repo.create_pending_update(
                {
                    "update_id": f"MRG-{uuid.uuid4().hex[:8].upper()}",
                    "workbook_id": wb_id,
                    "asset_id": target["id"] if target else None,
                    "target_asset_code": code,
                    "update_type": row["renewal_type"],
                    "field_name": "renewal_event",
                    "previous_value": None,
                    "proposed_value": f"{row['event_id']} | {row['effective_renewal_date']} | {row.get('new_expiry_date') or ''}",
                    "source_channel": "MERGE_UPLOAD",
                    "sender_identity": actor_email,
                    "processing_status": "PENDING_CONFIRMATION",
                    "notes": row.get("notes") or "Staged from workbook merge; requires manual verification.",
                    "created_at": ts,
                    "received_at": ts,
                    "expires_at": active_exp,
                },
                now=ts,
                connection=conn,
            )
            stats["renewals_staged_pending"] += 1

        wb_repo.update_row_counts(
            wb_id,
            current_row_count=asset_repo.count_by_workbook(wb_id, now=ts, connection=conn),
            pending_row_count=pending_repo.count_by_workbook(wb_id, now=ts, connection=conn),
            renewal_row_count=ver_repo.count_renewals_by_workbook(wb_id, now=ts, connection=conn),
            last_import_summary={"mode": "MERGE", "source_workbook": incoming_wb["original_filename"], **stats},
            connection=conn,
        )
        wb_repo.update_state(
            str(incoming_wb["id"]),
            state="IMPORTED",
            import_status="MERGED",
            clear_parsed_payload=True,
            connection=conn,
        )
        _record_transition(wb_repo, incoming_wb, "IMPORTED", "MERGED", actor_email, now=ts, connection=conn)
        return wb_repo.find_by_id(wb_id, now=ts, include_expired=True, connection=conn) or active_wb


def cancel_staged_workbook_mysql(
    *,
    pool: Any,
    workbook_id: str,
    actor_email: str,
    staging_dir: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    ts = ensure_utc(now) or utc_now()
    wb = get_workbook_by_id_mysql(pool=pool, workbook_id=workbook_id, now=ts)
    if wb.get("is_active"):
        raise WorkbookMySQLError("Cannot cancel the active workbook. Use Delete Active Workbook instead.", 400)
    wb_repo = WorkbookRepository(pool=pool)
    with transaction(pool=pool) as conn:
        wb_repo.update_storage(
            workbook_id,
            storage_scope="deleted",
            stored_filename=None,
            deletion_status="DELETED",
            deleted_at=ts,
            connection=conn,
        )
        wb_repo.update_state(
            workbook_id,
            state="DELETED",
            import_status="CANCELLED",
            clear_parsed_payload=True,
            connection=conn,
        )
        _record_transition(wb_repo, wb, "DELETED", "CANCEL", actor_email, now=ts, connection=conn)
        reloaded = wb_repo.find_by_id(workbook_id, now=ts, include_expired=True, connection=conn)
    if staging_dir and wb.get("stored_filename"):
        try:
            from app.utils.security import UnsafeFileError, resolve_confined_path

            resolve_confined_path(staging_dir, str(wb["stored_filename"])).unlink(missing_ok=True)
        except (UnsafeFileError, OSError):
            pass
    return reloaded or {**wb, "state": "DELETED", "import_status": "CANCELLED"}


def delete_active_workbook_mysql(
    *,
    pool: Any,
    actor_email: str,
    confirmed: bool = False,
    staging_dir: Path | None = None,
    active_dir: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    if not confirmed:
        raise WorkbookMySQLError("Explicit confirmation is required to delete the active workbook.", 400)
    ts = ensure_utc(now) or utc_now()
    active_wb = require_active_workbook_mysql(pool=pool, now=ts)
    wb_id = str(active_wb["id"])
    wb_name = str(active_wb["original_filename"])
    wb_file = active_wb.get("stored_filename")

    wb_repo = WorkbookRepository(pool=pool)
    asset_repo = AssetRepository(pool=pool)
    pending_repo = PendingUpdateRepository(pool=pool)
    ver_repo = VerificationRepository(pool=pool)

    with transaction(pool=pool) as conn:
        counts = {
            "assets_deleted": asset_repo.count_by_workbook(wb_id, include_expired=True, connection=conn),
            "pending_deleted": pending_repo.count_by_workbook(wb_id, include_expired=True, connection=conn),
            "renewals_deleted": ver_repo.count_renewals_by_workbook(wb_id, include_expired=True, connection=conn),
            "files_removed": 0,
        }
        wb_repo.delete_workbook(wb_id, connection=conn)
        wb_repo.set_system_workbook_state("NO_ACTIVE_WORKBOOK", now=ts, connection=conn)

    if wb_file:
        for base in (staging_dir, active_dir):
            if not base:
                continue
            try:
                from app.utils.security import UnsafeFileError, resolve_confined_path

                target = resolve_confined_path(base, str(wb_file))
                if target.exists() and target.is_file():
                    target.unlink()
                    counts["files_removed"] += 1
            except (UnsafeFileError, OSError):
                pass

    return {
        "deleted_workbook_id": wb_id,
        "deleted_workbook_name": wb_name,
        "system_state": "NO_ACTIVE_WORKBOOK",
        "message": NO_ACTIVE_WORKBOOK_MESSAGE,
        **counts,
    }


def _asset_to_export_row(
    asset: Mapping[str, Any],
    cf_values: Mapping[str, Any],
    *,
    parent_code_by_pk: Mapping[int, str] | None = None,
    threshold_days: int = 15,
) -> dict[str, Any]:
    dom_exp = asset.get("domain_expiry_date")
    ssl_exp = asset.get("ssl_expiry_date")
    computed = compute_asset_statuses(
        SimpleNamespace(
            domain_expiry_date=dom_exp,
            domain_renewal_in_progress=bool(asset.get("domain_renewal_in_progress")),
            ssl_expiry_date=ssl_exp,
            ssl_renewal_in_progress=bool(asset.get("ssl_renewal_in_progress")),
        ),
        threshold_days=threshold_days,
    )
    parent_pk = asset.get("parent_domain_id")
    parent_code = ""
    if parent_pk is not None and parent_code_by_pk:
        parent_code = parent_code_by_pk.get(int(parent_pk), "")
    # Legacy parity: prefer immutable original_domain_purchase_date, fallback to domain_purchase_date
    purchase_date_val = asset.get("original_domain_purchase_date") or asset.get("domain_purchase_date")
    # Legacy parity: Domain Renewal Status exported as UPPER_SNAKE_CASE
    dom_status_export = str(computed["domain"]["status"] or "").upper().replace(" ", "_")

    row = {
        "Asset ID": asset.get("asset_id"),
        "Parent Domain ID": parent_code,
        "Parent / Registered Root Domain": asset.get("parent_registered_root_domain"),
        "S. No.": asset.get("serial_number"),
        "Organisation": asset.get("organisation"),
        "Record Owner / Responsible Person": asset.get("record_owner"),
        "Domain / Subdomain": asset.get("domain_or_subdomain"),
        "Type": asset.get("asset_type"),
        "Domain Registrar": asset.get("domain_registrar"),
        "Domain Purchase Date": _iso(purchase_date_val),
        "Domain Purchase Cost": asset.get("domain_purchase_cost"),
        "Domain Renewal Cost": asset.get("domain_renewal_cost"),
        "Domain Expiry Date": _iso(dom_exp),
        "Domain Auto-Renew": asset.get("domain_auto_renew"),
        "Domain Expiry Notification": asset.get("domain_expiry_notification"),
        "Domain Renewal Status": dom_status_export,
        "Latest Domain Renewal Start Date": _iso(asset.get("latest_domain_renewal_start_date")),
        "SSL Provider": asset.get("ssl_provider"),
        "SSL Purchase / Issue Date": _iso(asset.get("ssl_issue_date")),
        "SSL Cost": asset.get("ssl_cost"),
        "SSL Expiry Date": _iso(ssl_exp),
        "SSL Renewal Status": computed["ssl"]["status"],
        "Website / System": asset.get("website_system"),
        "Website URL": asset.get("website_url"),
        "Last SSL Check": to_ist_display(asset.get("last_ssl_check")) if isinstance(asset.get("last_ssl_check"), dt.datetime) else asset.get("last_ssl_check"),
        "SSL Check Status": asset.get("ssl_check_status"),
        "Domain Verification Status": asset.get("domain_verification_status") or "Unverified",
        "SSL Verification Status": asset.get("ssl_verification_status") or "Unverified",
        "Last Independently Verified": to_ist_display(asset.get("last_independently_verified_at")) if isinstance(asset.get("last_independently_verified_at"), dt.datetime) else asset.get("last_independently_verified_at"),
        "Verification Status": asset.get("verification_status") or "Unverified",
        "Verification Source": asset.get("verification_source"),
        "Missing Fields": asset.get("missing_fields"),
        "Monitoring Enabled": "Yes" if asset.get("monitoring_enabled") else "No",
    }
    row.update(cf_values)
    return row


def export_active_workbook_mysql(*, pool: Any, now: dt.datetime | None = None) -> tuple[io.BytesIO, str]:
    """Export canonical 3-sheet workbook via lazy openpyxl import with formula-injection protection."""
    from openpyxl import Workbook as OpenPyXLWorkbook
    from app.repositories.user_repository import UserRepository

    ts = now or utc_now()
    active_wb = require_active_workbook_mysql(pool=pool, now=ts)
    wb_id = str(active_wb["id"])
    threshold_days = _get_threshold_days(pool)
    assets = AssetRepository(pool=pool).list_by_workbook(wb_id, now=ts)
    pending = PendingUpdateRepository(pool=pool).list_by_workbook(wb_id, now=ts)
    renewals = VerificationRepository(pool=pool).list_renewal_events_by_workbook(wb_id, now=ts)

    parent_code_by_pk = {
        int(a["id"]): str(a["asset_id"])
        for a in assets
        if a.get("id") is not None and a.get("asset_id") is not None
    }
    reviewer_ids = {int(p["reviewer_id"]) for p in pending if p.get("reviewer_id") is not None}
    reviewer_email_by_id = (
        UserRepository(pool=pool).find_emails_by_ids(list(reviewer_ids)) if reviewer_ids else {}
    )

    approved_defs = get_approved_custom_field_definitions_mysql(pool=pool, now=ts)
    custom_cols = [d["display_name"] for d in approved_defs if d["display_name"] not in CURRENT_EXPORT_COLUMNS]
    export_current_cols = [*CURRENT_EXPORT_COLUMNS, *custom_cols]
    cf_map = get_custom_field_map_for_assets_mysql(
        pool=pool, asset_ids=[int(a["id"]) for a in assets], approved_only=True, now=ts
    )

    xl = OpenPyXLWorkbook()
    ws_current = xl.active
    ws_current.title = SHEET_CURRENT
    ws_current.append(export_current_cols)
    for asset in assets:
        row_dict = _asset_to_export_row(
            asset,
            cf_map.get(int(asset["id"]), {}),
            parent_code_by_pk=parent_code_by_pk,
            threshold_days=threshold_days,
        )
        ws_current.append([_sanitize_excel_cell(row_dict.get(col)) for col in export_current_cols])

    ws_pending = xl.create_sheet(title=SHEET_PENDING)
    ws_pending.append(PENDING_EXPORT_COLUMNS)
    for p in pending:
        rid = p.get("reviewer_id")
        reviewer_email = reviewer_email_by_id.get(int(rid), "") if rid is not None else ""
        p_row = {
            "Update ID": p.get("update_id"),
            "Received Date/Time": to_ist_display(p.get("received_at")) if isinstance(p.get("received_at"), dt.datetime) else p.get("received_at"),
            "Source Channel": p.get("source_channel"),
            "Sender Identity": p.get("sender_identity"),
            "Asset ID": p.get("target_asset_code"),
            "Organisation": p.get("organisation"),
            "Domain / Hostname": p.get("hostname_or_domain"),
            "Asset Type": p.get("asset_type"),
            "Update Type": p.get("update_type"),
            "Field Name": p.get("field_name"),
            "Previous Value": p.get("previous_value"),
            "Proposed Value": p.get("proposed_value"),
            "Renewal Start Date": _iso(p.get("parsed_renewal_start_date")),
            "Proposed Expiry Date": _iso(p.get("parsed_expiry_date")),
            "Evidence": p.get("evidence_reference"),
            "Processing Status": p.get("processing_status"),
            "Reviewer": reviewer_email,
            "Confirmation Date": to_ist_display(p.get("confirmation_timestamp")) if isinstance(p.get("confirmation_timestamp"), dt.datetime) else p.get("confirmation_timestamp"),
            "Rejection Reason": p.get("rejection_reason"),
        }
        ws_pending.append([_sanitize_excel_cell(p_row.get(col)) for col in PENDING_EXPORT_COLUMNS])

    ws_renewals = xl.create_sheet(title=SHEET_RENEWALS)
    ws_renewals.append(RENEWALS_EXPORT_COLUMNS)
    for ev in renewals:
        ev_row = {
            "Event ID": ev.get("event_id"),
            "Asset ID": ev.get("asset_code"),
            "Organisation": ev.get("organisation"),
            "Domain / Hostname": ev.get("hostname_or_root_domain"),
            "Asset Type": ev.get("asset_type"),
            "Renewal Type": ev.get("renewal_type"),
            "Previous Issue / Start Date": _iso(ev.get("previous_issue_or_start_date")),
            "Previous Expiry Date": _iso(ev.get("previous_expiry_date")),
            "New Issue / Start Date": _iso(ev.get("new_issue_or_start_date")),
            "New Expiry Date": _iso(ev.get("new_expiry_date")),
            "Effective Renewal Date": _iso(ev.get("effective_renewal_date")),
            "Source Channel": ev.get("source_channel"),
            "Authorised Sender": ev.get("authorised_sender"),
            "Verification Method": ev.get("verification_method"),
            "Confirmation Status": ev.get("confirmation_status"),
            "Renewal Cost": ev.get("renewal_cost"),
            "Notes": ev.get("notes"),
        }
        ws_renewals.append([_sanitize_excel_cell(ev_row.get(col)) for col in RENEWALS_EXPORT_COLUMNS])

    buf = io.BytesIO()
    xl.save(buf)
    buf.seek(0)
    return buf, f"export_{_sanitize_display_filename(active_wb['original_filename'])}"
