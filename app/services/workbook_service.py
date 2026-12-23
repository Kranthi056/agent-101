"""Workbook lifecycle orchestration service aligned with Prompt 3 schema & status engine."""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import shutil
import uuid
from pathlib import Path
from typing import Any

from flask import current_app
from openpyxl import Workbook as OpenPyXLWorkbook
from werkzeug.datastructures import FileStorage

from app.extensions import db
from app.models.asset import Asset
from app.models.pending import PendingStatus, PendingUpdate
from app.models.renewal import RenewalEvent
from app.models.workbook import (
    Workbook,
    WorkbookGuidance,
    WorkbookState,
    WorkbookStatusHistory,
)
from app.models.setting import set_system_workbook_state
from app.services.push_delivery_service import purge_workbook_push_deliveries
from app.services.retention_service import (
    clear_scheduler_lease_workbook_references,
    delete_workbook_storage_files,
    prevent_expired_record_access,
    purge_expired_data,
    record_audit_event,
    stamp_retention_fields,
)
from app.services.status_service import refresh_asset_status_fields
from app.services.workbook_mapping_service import (
    CURRENT_EXPORT_COLUMNS,
    PENDING_EXPORT_COLUMNS,
    RENEWALS_EXPORT_COLUMNS,
    SHEET_CURRENT,
    SHEET_PENDING,
    SHEET_RENEWALS,
)
from app.services.workbook_merge_service import (
    build_merge_preview,
    build_replacement_preview,
)
from app.services.workbook_validation_service import validate_and_parse_workbook
from app.utils.security import (
    UnsafeFileError,
    resolve_confined_path,
    sanitize_display_filename,
    sanitize_excel_cell,
)
from app.utils.time_utils import utc_now

NO_ACTIVE_WORKBOOK_MESSAGE = "No active sheet is available. Please upload the current workbook to continue."
_WORKBOOK_DELETE_HOOKS: list = []


class WorkbookError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def register_workbook_delete_hook(hook) -> None:
    if hook not in _WORKBOOK_DELETE_HOOKS:
        _WORKBOOK_DELETE_HOOKS.append(hook)
    from app.services.retention_service import register_workbook_expiry_hook

    register_workbook_expiry_hook(hook)


def _record_state_transition(
    workbook: Workbook,
    to_state: str,
    action: str,
    actor_email: str,
    message: str = "",
) -> None:
    from_state = workbook.state
    workbook.state = to_state
    meta = stamp_retention_fields()
    db.session.add(
        WorkbookStatusHistory(
            workbook_id=workbook.id,
            from_state=from_state,
            to_state=to_state,
            action=action,
            actor_email=actor_email,
            message=message[:500],
            **meta,
        )
    )


def _parse_iso_date(value: str | None) -> dt.date | None:
    return dt.date.fromisoformat(value) if value else None


def _build_asset_model(workbook_id: str, row: dict, retention_meta: dict) -> Asset:
    purchase_dt = _parse_iso_date(row.get("domain_purchase_date"))
    asset = Asset(
        workbook_id=workbook_id,
        asset_id=row["asset_id"],
        serial_number=row.get("serial_number"),
        organisation=row.get("organisation"),
        domain_or_subdomain=row["domain_or_subdomain"],
        asset_type=row.get("asset_type"),
        domain_registrar=row.get("domain_registrar"),
        domain_purchase_date=purchase_dt,
        original_domain_purchase_date=purchase_dt,
        domain_purchase_cost=row.get("domain_purchase_cost"),
        domain_renewal_cost=row.get("domain_renewal_cost"),
        latest_domain_renewal_start_date=_parse_iso_date(row.get("latest_domain_renewal_start_date")),
        domain_expiry_date=_parse_iso_date(row.get("domain_expiry_date")),
        domain_auto_renew=row.get("domain_auto_renew") or "UNKNOWN",
        domain_renewal_status=row.get("domain_renewal_status") or "UNKNOWN",
        domain_expiry_notification=row.get("domain_expiry_notification"),
        domain_renewal_in_progress=bool(row.get("domain_renewal_in_progress", False)),
        parent_registered_root_domain=row.get("parent_registered_root_domain"),
        record_owner=row.get("record_owner"),
        ssl_provider=row.get("ssl_provider"),
        ssl_issue_date=_parse_iso_date(row.get("ssl_issue_date")),
        ssl_cost=row.get("ssl_cost"),
        ssl_expiry_date=_parse_iso_date(row.get("ssl_expiry_date")),
        ssl_hostname=row.get("ssl_hostname"),
        ssl_renewal_in_progress=bool(row.get("ssl_renewal_in_progress", False)),
        website_system=row.get("website_system"),
        website_url=row.get("website_url"),
        domain_verification_status="Unverified",
        ssl_verification_status="Unverified",
        verification_status="Unverified",
        verification_source=row.get("verification_source"),
        last_independently_verified_at=None,
        ssl_check_status=row.get("ssl_check_status"),
        monitoring_enabled=bool(row.get("monitoring_enabled", False)),
        missing_fields=row.get("missing_fields"),
        notes=row.get("notes"),
        extra_fields_json=row.get("extra_fields") or {},
        **retention_meta,
    )
    refresh_asset_status_fields(asset)
    return asset


def _build_pending_model(
    workbook_id: str,
    row: dict,
    asset_lookup: dict[str, Asset],
    retention_meta: dict,
) -> PendingUpdate:
    code = row["target_asset_code"]
    target = asset_lookup.get(code)
    return PendingUpdate(
        workbook_id=workbook_id,
        asset_id=target.id if target else None,
        target_asset_code=code,
        update_id=row.get("update_id") or f"UPD-{uuid.uuid4().hex[:8].upper()}",
        organisation=row.get("organisation") or (target.organisation if target else None),
        hostname_or_domain=row.get("hostname_or_domain") or (target.domain_or_subdomain if target else None),
        asset_type=row.get("asset_type") or (target.asset_type if target else None),
        source_channel=row.get("source_channel") or "WORKBOOK_UPLOAD",
        sender_identity=row.get("sender_identity"),
        update_type=row["update_type"],
        field_name=row.get("field_name"),
        previous_value=row.get("previous_value"),
        proposed_value=row.get("proposed_value"),
        parsed_renewal_start_date=_parse_iso_date(row.get("parsed_renewal_start_date")),
        parsed_expiry_date=_parse_iso_date(row.get("parsed_expiry_date")),
        evidence_reference=row.get("evidence_reference"),
        processing_status=row.get("processing_status") or PendingStatus.PENDING_CONFIRMATION.value,
        rejection_reason=row.get("rejection_reason"),
        notes=row.get("notes"),
        extra_fields_json=row.get("extra_fields") or {},
        **retention_meta,
    )


def _build_renewal_model(
    workbook_id: str,
    row: dict,
    asset_lookup: dict[str, Asset],
    retention_meta: dict,
) -> RenewalEvent:
    code = row["asset_code"]
    target = asset_lookup.get(code)
    return RenewalEvent(
        workbook_id=workbook_id,
        asset_id=target.id if target else None,
        event_id=row["event_id"],
        asset_code=code,
        organisation=row.get("organisation") or (target.organisation if target else None),
        hostname_or_root_domain=row.get("hostname_or_root_domain")
        or (target.domain_or_subdomain if target else None),
        asset_type=row.get("asset_type") or (target.asset_type if target else None),
        renewal_type=row["renewal_type"],
        previous_issue_or_start_date=_parse_iso_date(row.get("previous_issue_or_start_date")),
        previous_expiry_date=_parse_iso_date(row.get("previous_expiry_date")),
        new_issue_or_start_date=_parse_iso_date(row.get("new_issue_or_start_date")),
        new_expiry_date=_parse_iso_date(row.get("new_expiry_date")),
        effective_renewal_date=_parse_iso_date(row["effective_renewal_date"]),
        source_channel=row.get("source_channel"),
        authorised_sender=row.get("authorised_sender"),
        verification_method=row.get("verification_method"),
        confirmation_status=row.get("confirmation_status") or "RECORDED",
        provider=row.get("provider"),
        renewal_cost=row.get("renewal_cost"),
        currency=row.get("currency"),
        invoice_reference=row.get("invoice_reference"),
        notes=row.get("notes"),
        extra_fields_json=row.get("extra_fields") or {},
        **retention_meta,
    )


def get_active_workbook() -> Workbook | None:
    purge_expired_data()
    now = utc_now()
    return Workbook.query.filter(
        Workbook.is_active.is_(True),
        Workbook.state == WorkbookState.ACTIVE.value,
        Workbook.expires_at > now,
        Workbook.retention_status == "ACTIVE",
        Workbook.deletion_status == "NOT_DELETED",
    ).first()


def require_active_workbook() -> Workbook:
    wb = get_active_workbook()
    if wb is None:
        raise WorkbookError(NO_ACTIVE_WORKBOOK_MESSAGE, status_code=423)
    return wb


def get_ai_context_assets() -> list[Asset]:
    """Return ONLY active, non-expired assets for Gemini context; blocks expired/deleted data."""
    active_wb = require_active_workbook()
    query = Asset.query.filter_by(workbook_id=active_wb.id)
    return prevent_expired_record_access(query, Asset).all()


def get_workbook_by_id(workbook_id: str) -> Workbook:
    purge_expired_data()
    now = utc_now()
    wb = Workbook.query.filter(
        Workbook.id == workbook_id,
        Workbook.expires_at > now,
        Workbook.retention_status == "ACTIVE",
    ).first()
    if wb is None:
        raise WorkbookError("Workbook not found or has expired under the 10-day retention policy.", 404)
    return wb


def redact_workbook_summary_for_viewer(summary: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return minimal active-workbook status without global counts, validation details, or uploader identity."""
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


def get_status_snapshot(include_admin_details: bool = True) -> dict[str, Any]:
    active_wb = get_active_workbook()
    active_summary = active_wb.to_summary_dict() if active_wb else None
    if not include_admin_details:
        return {
            "has_active_workbook": active_wb is not None,
            "system_state": active_wb.state if active_wb else WorkbookState.NO_ACTIVE_WORKBOOK.value,
            "message": None if active_wb else NO_ACTIVE_WORKBOOK_MESSAGE,
            "active_workbook": redact_workbook_summary_for_viewer(active_summary),
            "upload_history": [],
            "processing_history": [],
            "guidance_entries": [],
        }

    now = utc_now()
    recent = (
        Workbook.query.filter(Workbook.expires_at > now, Workbook.retention_status == "ACTIVE")
        .order_by(Workbook.uploaded_at.desc())
        .limit(20)
        .all()
    )
    history_rows = (
        WorkbookStatusHistory.query.filter(
            WorkbookStatusHistory.expires_at > now, WorkbookStatusHistory.retention_status == "ACTIVE"
        )
        .order_by(WorkbookStatusHistory.created_at.desc())
        .limit(25)
        .all()
    )
    guidance = [g.to_dict() for g in active_wb.guidance_entries] if active_wb else []

    return {
        "has_active_workbook": active_wb is not None,
        "system_state": active_wb.state if active_wb else WorkbookState.NO_ACTIVE_WORKBOOK.value,
        "message": None if active_wb else NO_ACTIVE_WORKBOOK_MESSAGE,
        "active_workbook": active_summary,
        "upload_history": [w.to_summary_dict() for w in recent],
        "processing_history": [h.to_dict() for h in history_rows],
        "guidance_entries": guidance,
    }


def _compute_sha256(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def upload_and_validate(file_storage: FileStorage, actor_email: str) -> Workbook:
    purge_expired_data()
    if not file_storage or not file_storage.filename:
        raise WorkbookError("No workbook file was provided.", 400)
    ext = Path(file_storage.filename).suffix.lower()
    if ext not in current_app.config["ALLOWED_EXTENSIONS"]:
        raise WorkbookError("Only .xlsx Excel workbooks are permitted.", 400)

    display_name = sanitize_display_filename(file_storage.filename)
    workbook_id = str(uuid.uuid4())
    stored_filename = f"{workbook_id}.xlsx"
    staging_dir = Path(current_app.config["UPLOAD_STAGING_DIR"])
    staging_dir.mkdir(parents=True, exist_ok=True)
    try:
        dest_path = resolve_confined_path(staging_dir, stored_filename)
    except UnsafeFileError as exc:
        raise WorkbookError(str(exc), 400) from exc

    file_storage.save(str(dest_path))
    file_size = dest_path.stat().st_size
    if file_size == 0:
        dest_path.unlink(missing_ok=True)
        raise WorkbookError("Uploaded file is empty.", 400)

    retention_meta = stamp_retention_fields()
    wb = Workbook(
        id=workbook_id,
        original_filename=display_name,
        stored_filename=stored_filename,
        storage_scope="staging",
        sha256_hash=_compute_sha256(dest_path),
        file_size_bytes=file_size,
        state=WorkbookState.UPLOADED.value,
        validation_status="PENDING",
        import_status="NOT_IMPORTED",
        is_active=False,
        uploaded_by=actor_email,
        uploaded_at=retention_meta["created_at"],
        **retention_meta,
    )
    db.session.add(wb)
    _record_state_transition(wb, WorkbookState.VALIDATING.value, "UPLOAD", actor_email, f"Uploaded {display_name}")

    result = validate_and_parse_workbook(
        dest_path,
        max_uncompressed_bytes=current_app.config["MAX_ZIP_UNCOMPRESSED_BYTES"],
        max_entries=current_app.config["MAX_ZIP_ENTRIES"],
        max_rows_per_sheet=current_app.config["MAX_ROWS_PER_SHEET"],
    )

    wb.source_format = result.get("source_format", "invalid")
    wb.sheet_names_json = result["sheet_names"]
    wb.current_row_count = result["row_counts"]["current"]
    wb.pending_row_count = result["row_counts"]["pending"]
    wb.renewal_row_count = result["row_counts"]["renewals"]
    wb.validation_summary_json = {
        "is_valid": result["is_valid"],
        "source_format": result.get("source_format"),
        "headers": result["headers"],
        "valid_counts": result["valid_counts"],
        "invalid_counts": result["invalid_counts"],
        "errors": result["errors"],
        "warnings": result["warnings"],
        "missing_info": result["missing_info"],
        "duplicates": result["duplicates"],
        "unknown_columns": result["unknown_columns"],
        "guidance_count": len(result["guidance_entries"]),
    }

    if result["is_valid"]:
        wb.validation_status = "PASSED"
        wb.parsed_payload_json = {
            "parsed_data": result["parsed_data"],
            "guidance_entries": result["guidance_entries"],
        }
        _record_state_transition(
            wb,
            WorkbookState.READY_FOR_IMPORT.value,
            "VALIDATE",
            actor_email,
            f"Validated ({wb.source_format}) and ready for review.",
        )
        record_audit_event(actor_email, "WORKBOOK_VALIDATED", "workbook", wb.id, "SUCCESS", display_name)
    else:
        wb.validation_status = "FAILED"
        wb.parsed_payload_json = None
        _record_state_transition(
            wb,
            WorkbookState.VALIDATION_FAILED.value,
            "VALIDATE",
            actor_email,
            f"Validation failed with {len(result['errors'])} error(s).",
        )
        record_audit_event(
            actor_email,
            "WORKBOOK_VALIDATION_FAILED",
            "workbook",
            wb.id,
            "FAILED",
            f"{display_name}: {len(result['errors'])} error(s)",
        )

    db.session.commit()
    return wb


def revalidate_workbook(workbook_id: str, actor_email: str) -> Workbook:
    wb = get_workbook_by_id(workbook_id)
    if not wb.stored_filename or wb.storage_scope != "staging":
        raise WorkbookError("Only staged workbooks can be re-validated.", 400)
    dest_path = resolve_confined_path(Path(current_app.config["UPLOAD_STAGING_DIR"]), wb.stored_filename)
    if not dest_path.exists():
        raise WorkbookError("Staged workbook file is no longer available.", 404)

    _record_state_transition(wb, WorkbookState.VALIDATING.value, "REVALIDATE", actor_email)
    result = validate_and_parse_workbook(
        dest_path,
        max_uncompressed_bytes=current_app.config["MAX_ZIP_UNCOMPRESSED_BYTES"],
        max_entries=current_app.config["MAX_ZIP_ENTRIES"],
        max_rows_per_sheet=current_app.config["MAX_ROWS_PER_SHEET"],
    )
    wb.source_format = result.get("source_format", "invalid")
    wb.sheet_names_json = result["sheet_names"]
    wb.current_row_count = result["row_counts"]["current"]
    wb.pending_row_count = result["row_counts"]["pending"]
    wb.renewal_row_count = result["row_counts"]["renewals"]
    wb.validation_summary_json = {
        "is_valid": result["is_valid"],
        "source_format": result.get("source_format"),
        "headers": result["headers"],
        "valid_counts": result["valid_counts"],
        "invalid_counts": result["invalid_counts"],
        "errors": result["errors"],
        "warnings": result["warnings"],
        "missing_info": result["missing_info"],
        "duplicates": result["duplicates"],
        "unknown_columns": result["unknown_columns"],
        "guidance_count": len(result["guidance_entries"]),
    }
    if result["is_valid"]:
        wb.validation_status = "PASSED"
        wb.parsed_payload_json = {
            "parsed_data": result["parsed_data"],
            "guidance_entries": result["guidance_entries"],
        }
        _record_state_transition(wb, WorkbookState.READY_FOR_IMPORT.value, "REVALIDATE", actor_email)
    else:
        wb.validation_status = "FAILED"
        wb.parsed_payload_json = None
        _record_state_transition(wb, WorkbookState.VALIDATION_FAILED.value, "REVALIDATE", actor_email)
    db.session.commit()
    return wb


def get_preview_payload(workbook_id: str) -> dict[str, Any]:
    wb = get_workbook_by_id(workbook_id)
    payload = wb.parsed_payload_json or {}
    parsed = payload.get("parsed_data") or {"current": [], "pending": [], "renewals": []}
    return {
        "workbook": wb.to_summary_dict(),
        "validation": wb.validation_summary_json or {},
        "sample_rows": {
            "current": parsed.get("current", [])[:25],
            "pending": parsed.get("pending", [])[:25],
            "renewals": parsed.get("renewals", [])[:25],
        },
        "guidance_entries": payload.get("guidance_entries", [])[:50],
    }


def _promote_staged_file_to_active(wb: Workbook) -> tuple[Path, Path] | None:
    if not wb.stored_filename:
        return None
    staging_path = resolve_confined_path(Path(current_app.config["UPLOAD_STAGING_DIR"]), wb.stored_filename)
    active_dir = Path(current_app.config["ACTIVE_WORKBOOK_DIR"])
    active_dir.mkdir(parents=True, exist_ok=True)
    active_path = resolve_confined_path(active_dir, wb.stored_filename)
    moved_pair: tuple[Path, Path] | None = None
    if staging_path.exists():
        shutil.move(str(staging_path), str(active_path))
        moved_pair = (staging_path, active_path)
    wb.storage_scope = "active"
    return moved_pair


def _revert_promoted_file(moved_pair: tuple[Path, Path] | None) -> None:
    if not moved_pair:
        return
    staging_path, active_path = moved_pair
    try:
        if active_path.exists() and not staging_path.exists():
            shutil.move(str(active_path), str(staging_path))
    except OSError:
        pass


def _persist_parsed_rows(wb: Workbook, parsed_data: dict, guidance_entries: list) -> dict[str, int]:
    from app.services.custom_field_service import sync_detected_custom_fields_for_assets

    meta = stamp_retention_fields(wb.created_at)
    asset_lookup: dict[str, Asset] = {}
    extra_pairs: list[tuple[Asset, dict[str, Any]]] = []

    for row in parsed_data.get("current", []):
        asset = _build_asset_model(wb.id, row, meta)
        db.session.add(asset)
        asset_lookup[asset.asset_id] = asset
        if row.get("extra_fields"):
            extra_pairs.append((asset, row.get("extra_fields") or {}))
    db.session.flush()

    # Resolve self-referential parent_domain_id links (only when parent exists in workbook)
    for row in parsed_data.get("current", []):
        parent_code = row.get("parent_domain_code")
        if parent_code and parent_code in asset_lookup:
            child = asset_lookup[row["asset_id"]]
            parent = asset_lookup[parent_code]
            if child.id != parent.id:
                child.parent_domain_id = parent.id

    cf_stats = {"detected_definitions_created": 0, "values_stored": 0}
    if extra_pairs:
        cf_stats = sync_detected_custom_fields_for_assets(wb, extra_pairs, source_sheet=SHEET_CURRENT)

    for row in parsed_data.get("pending", []):
        db.session.add(_build_pending_model(wb.id, row, asset_lookup, meta))

    for row in parsed_data.get("renewals", []):
        db.session.add(_build_renewal_model(wb.id, row, asset_lookup, meta))

    for entry in guidance_entries:
        db.session.add(
            WorkbookGuidance(
                workbook_id=wb.id,
                source_sheet=entry["source_sheet"],
                row_number=entry["row_number"],
                content=entry["content"],
                **meta,
            )
        )

    return {
        "current_imported": len(parsed_data.get("current", [])),
        "pending_imported": len(parsed_data.get("pending", [])),
        "renewals_imported": len(parsed_data.get("renewals", [])),
        "guidance_imported": len(guidance_entries),
        "custom_fields_detected": cf_stats["detected_definitions_created"],
        "custom_field_values_stored": cf_stats["values_stored"],
    }


def initial_import(workbook_id: str, actor_email: str, confirmed: bool = False) -> Workbook:
    if not confirmed:
        raise WorkbookError("Explicit administrator confirmation is required before import.", 400)
    if get_active_workbook() is not None:
        raise WorkbookError("An active workbook already exists. Use Replace or Merge instead.", 409)

    wb = get_workbook_by_id(workbook_id)
    if wb.validation_status != "PASSED" or wb.state != WorkbookState.READY_FOR_IMPORT.value:
        raise WorkbookError("Workbook has not passed validation and cannot be imported.", 400)
    payload = wb.parsed_payload_json
    if not payload:
        raise WorkbookError("Parsed workbook preview data is missing. Please re-upload.", 400)

    moved_pair: tuple[Path, Path] | None = None
    try:
        counts = _persist_parsed_rows(wb, payload["parsed_data"], payload.get("guidance_entries", []))
        wb.imported_at = utc_now()
        wb.import_status = "IMPORTED"
        wb.is_active = True
        wb.last_import_summary_json = {"mode": "INITIAL_IMPORT", "source_format": wb.source_format, **counts}
        _record_state_transition(wb, WorkbookState.IMPORTED.value, "INITIAL_IMPORT", actor_email)
        _record_state_transition(wb, WorkbookState.ACTIVE.value, "ACTIVATE", actor_email, "Set as active workbook.")
        set_system_workbook_state(WorkbookState.ACTIVE.value)
        moved_pair = _promote_staged_file_to_active(wb)
        record_audit_event(actor_email, "WORKBOOK_INITIAL_IMPORT", "workbook", wb.id, "SUCCESS", wb.original_filename)
        db.session.commit()
        return wb
    except Exception as exc:
        db.session.rollback()
        _revert_promoted_file(moved_pair)
        raise WorkbookError(f"Initial import failed and was rolled back: {exc}", 500) from exc


def preview_replace(workbook_id: str) -> dict[str, Any]:
    active_wb = require_active_workbook()
    incoming_wb = get_workbook_by_id(workbook_id)
    if incoming_wb.id == active_wb.id:
        raise WorkbookError("Uploaded workbook is already the active workbook.", 400)
    if incoming_wb.validation_status != "PASSED" or not incoming_wb.parsed_payload_json:
        raise WorkbookError("Replacement workbook must pass validation before preview.", 400)
    return {
        "active_workbook": active_wb.to_summary_dict(),
        "incoming_workbook": incoming_wb.to_summary_dict(),
        "diff": build_replacement_preview(
            active_wb.assets,
            active_wb.pending_updates,
            active_wb.renewal_events,
            incoming_wb.parsed_payload_json["parsed_data"],
        ),
    }


def replace_active_workbook(workbook_id: str, actor_email: str, confirmed: bool = False) -> Workbook:
    if not confirmed:
        raise WorkbookError("Explicit confirmation is required to replace the active workbook.", 400)
    old_wb = require_active_workbook()
    new_wb = get_workbook_by_id(workbook_id)
    if new_wb.id == old_wb.id:
        raise WorkbookError("Cannot replace active workbook with itself.", 400)
    if new_wb.validation_status != "PASSED" or not new_wb.parsed_payload_json:
        raise WorkbookError("Replacement workbook has not passed validation.", 400)

    old_file_name = old_wb.stored_filename
    moved_pair: tuple[Path, Path] | None = None
    try:
        _record_state_transition(old_wb, WorkbookState.REPLACEMENT_PENDING.value, "REPLACE_START", actor_email)
        old_wb.is_active = False
        old_wb.import_status = "REPLACED"
        old_wb.parsed_payload_json = None
        old_wb.storage_scope = "deleted"
        old_wb.stored_filename = None
        _record_state_transition(old_wb, WorkbookState.REPLACED.value, "REPLACED", actor_email)
        # Flush deactivation before setting new workbook is_active=True (satisfies partial unique index!)
        db.session.flush()

        PendingUpdate.query.filter_by(workbook_id=old_wb.id).delete(synchronize_session=False)
        RenewalEvent.query.filter_by(workbook_id=old_wb.id).delete(synchronize_session=False)
        Asset.query.filter_by(workbook_id=old_wb.id).delete(synchronize_session=False)
        WorkbookGuidance.query.filter_by(workbook_id=old_wb.id).delete(synchronize_session=False)
        purge_workbook_push_deliveries(old_wb.id)
        clear_scheduler_lease_workbook_references([old_wb.id])

        payload = new_wb.parsed_payload_json
        counts = _persist_parsed_rows(new_wb, payload["parsed_data"], payload.get("guidance_entries", []))
        new_wb.imported_at = utc_now()
        new_wb.import_status = "IMPORTED"
        new_wb.is_active = True
        new_wb.last_import_summary_json = {
            "mode": "REPLACE_ACTIVE_WORKBOOK",
            "replaced_workbook_id": old_wb.id,
            **counts,
        }
        _record_state_transition(new_wb, WorkbookState.ACTIVE.value, "REPLACE_COMPLETE", actor_email)
        set_system_workbook_state(WorkbookState.ACTIVE.value)
        record_audit_event(
            actor_email,
            "WORKBOOK_REPLACED",
            "workbook",
            new_wb.id,
            "SUCCESS",
            f"Replaced {old_wb.original_filename} with {new_wb.original_filename}",
        )
        db.session.flush()
        moved_pair = _promote_staged_file_to_active(new_wb)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        _revert_promoted_file(moved_pair)
        raise WorkbookError(f"Workbook replacement failed and was rolled back: {exc}", 500) from exc

    if old_file_name:
        try:
            old_path = resolve_confined_path(Path(current_app.config["ACTIVE_WORKBOOK_DIR"]), old_file_name)
            old_path.unlink(missing_ok=True)
        except UnsafeFileError:
            pass
    return new_wb


def preview_merge(workbook_id: str) -> dict[str, Any]:
    active_wb = require_active_workbook()
    incoming_wb = get_workbook_by_id(workbook_id)
    if incoming_wb.id == active_wb.id:
        raise WorkbookError("Cannot merge the active workbook into itself.", 400)
    if incoming_wb.validation_status != "PASSED" or not incoming_wb.parsed_payload_json:
        raise WorkbookError("Merge workbook must pass validation before preview.", 400)
    return {
        "active_workbook": active_wb.to_summary_dict(),
        "incoming_workbook": incoming_wb.to_summary_dict(),
        "diff": build_merge_preview(
            active_wb.assets,
            active_wb.renewal_events,
            incoming_wb.parsed_payload_json["parsed_data"],
        ),
    }


def execute_merge(
    workbook_id: str,
    actor_email: str,
    confirmed: bool = False,
    accept_conflicts: dict[str, str] | None = None,
    clear_fields: list[str] | None = None,
) -> Workbook:
    if not confirmed:
        raise WorkbookError("Explicit confirmation is required to merge workbooks.", 400)
    active_wb = require_active_workbook()
    incoming_wb = get_workbook_by_id(workbook_id)
    if incoming_wb.id == active_wb.id:
        raise WorkbookError("Cannot merge the active workbook into itself.", 400)
    if incoming_wb.validation_status != "PASSED" or not incoming_wb.parsed_payload_json:
        raise WorkbookError("Merge workbook has not passed validation.", 400)

    accept_conflicts = accept_conflicts or {}
    clear_set = set(clear_fields or [])
    parsed = incoming_wb.parsed_payload_json["parsed_data"]
    meta = stamp_retention_fields(active_wb.created_at)

    existing_assets = {a.asset_id: a for a in active_wb.assets}
    existing_event_ids = {r.event_id for r in active_wb.renewal_events}
    extra_pairs: list[tuple[Asset, dict[str, Any]]] = []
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

    try:
        for row in parsed.get("current", []):
            asset_id = row["asset_id"]
            if asset_id not in existing_assets:
                new_asset = _build_asset_model(active_wb.id, row, meta)
                db.session.add(new_asset)
                existing_assets[asset_id] = new_asset
                stats["assets_added"] += 1
                if row.get("extra_fields"):
                    extra_pairs.append((new_asset, row.get("extra_fields") or {}))
                continue

            asset = existing_assets[asset_id]
            for field, inc_val in row.items():
                if field in ("asset_id", "extra_fields", "parent_domain_code", "missing_fields"):
                    continue
                if field in ("original_domain_purchase_date", "domain_purchase_date") and asset.original_domain_purchase_date is not None:
                    continue

                cur_val = getattr(asset, field, None)
                cur_norm = cur_val.isoformat() if isinstance(cur_val, dt.date) else cur_val
                key = f"{asset_id}.{field}"
                target_val = _parse_iso_date(inc_val) if field.endswith("_date") else inc_val

                if cur_val is None and inc_val is not None:
                    setattr(asset, field, target_val)
                    stats["fields_filled"] += 1
                elif cur_val is not None and inc_val is None:
                    if key in clear_set:
                        setattr(asset, field, None)
                        stats["fields_cleared"] += 1
                elif cur_norm != inc_val:
                    if accept_conflicts.get(key, "existing") == "incoming":
                        setattr(asset, field, target_val)
                        stats["conflicts_resolved_incoming"] += 1
                    else:
                        stats["conflicts_kept_existing"] += 1
            if row.get("extra_fields"):
                extra_pairs.append((asset, row.get("extra_fields") or {}))
            refresh_asset_status_fields(asset)

        db.session.flush()

        for row in parsed.get("current", []):
            parent_code = row.get("parent_domain_code")
            if parent_code and parent_code in existing_assets and row["asset_id"] in existing_assets:
                child = existing_assets[row["asset_id"]]
                parent = existing_assets[parent_code]
                if child.id != parent.id and child.parent_domain_id is None:
                    child.parent_domain_id = parent.id

        if extra_pairs:
            from app.services.custom_field_service import sync_detected_custom_fields_for_assets

            cf_stats = sync_detected_custom_fields_for_assets(active_wb, extra_pairs, source_sheet=SHEET_CURRENT)
            stats["custom_fields_detected"] = cf_stats["detected_definitions_created"]
            stats["custom_field_values_stored"] = cf_stats["values_stored"]

        for row in parsed.get("pending", []):
            forced = dict(row)
            forced["processing_status"] = PendingStatus.PENDING_CONFIRMATION.value
            db.session.add(_build_pending_model(active_wb.id, forced, existing_assets, meta))
            stats["pending_added"] += 1

        for row in parsed.get("renewals", []):
            if row["event_id"] in existing_event_ids:
                stats["renewals_skipped_duplicate"] += 1
                continue
            staged = {
                "update_id": f"MRG-{uuid.uuid4().hex[:8].upper()}",
                "target_asset_code": row["asset_code"],
                "update_type": row["renewal_type"],
                "field_name": "renewal_event",
                "previous_value": None,
                "proposed_value": f"{row['event_id']} | {row['effective_renewal_date']} | {row.get('new_expiry_date') or ''}",
                "source_channel": "MERGE_UPLOAD",
                "sender_identity": actor_email,
                "processing_status": PendingStatus.PENDING_CONFIRMATION.value,
                "notes": row.get("notes") or "Staged from workbook merge; requires manual verification.",
            }
            db.session.add(_build_pending_model(active_wb.id, staged, existing_assets, meta))
            stats["renewals_staged_pending"] += 1

        active_wb.current_row_count = Asset.query.filter_by(workbook_id=active_wb.id).count()
        active_wb.pending_row_count = PendingUpdate.query.filter_by(workbook_id=active_wb.id).count()
        active_wb.renewal_row_count = RenewalEvent.query.filter_by(workbook_id=active_wb.id).count()
        active_wb.last_import_summary_json = {"mode": "MERGE", "source_workbook": incoming_wb.original_filename, **stats}

        incoming_wb.import_status = "MERGED"
        incoming_wb.parsed_payload_json = None
        _record_state_transition(incoming_wb, WorkbookState.IMPORTED.value, "MERGED", actor_email)
        record_audit_event(actor_email, "WORKBOOK_MERGED", "workbook", active_wb.id, "SUCCESS", incoming_wb.original_filename)
        db.session.commit()
        return active_wb
    except Exception as exc:
        db.session.rollback()
        raise WorkbookError(f"Workbook merge failed and was rolled back: {exc}", 500) from exc


def cancel_staged_workbook(workbook_id: str, actor_email: str) -> Workbook:
    wb = get_workbook_by_id(workbook_id)
    if wb.is_active:
        raise WorkbookError("Cannot cancel the active workbook. Use Delete Active Workbook instead.", 400)
    delete_workbook_storage_files(wb)
    wb.stored_filename = None
    wb.storage_scope = "deleted"
    wb.parsed_payload_json = None
    wb.import_status = "CANCELLED"
    wb.deletion_status = "DELETED"
    wb.deleted_at = utc_now()
    _record_state_transition(wb, WorkbookState.DELETED.value, "CANCEL", actor_email)
    record_audit_event(actor_email, "WORKBOOK_UPLOAD_CANCELLED", "workbook", wb.id, "SUCCESS", wb.original_filename)
    db.session.commit()
    return wb


def delete_active_workbook(actor_email: str, confirmed: bool = False) -> dict[str, Any]:
    if not confirmed:
        raise WorkbookError("Explicit confirmation is required to delete the active workbook.", 400)
    active_wb = require_active_workbook()
    wb_id = active_wb.id
    wb_name = active_wb.original_filename
    wb_stored_filename = active_wb.stored_filename
    counts = {
        "assets_deleted": Asset.query.filter_by(workbook_id=wb_id).count(),
        "pending_deleted": PendingUpdate.query.filter_by(workbook_id=wb_id).count(),
        "renewals_deleted": RenewalEvent.query.filter_by(workbook_id=wb_id).count(),
        "files_removed": 0,
    }
    try:
        _record_state_transition(active_wb, WorkbookState.DELETION_PENDING.value, "DELETE_START", actor_email)
        clear_scheduler_lease_workbook_references([wb_id])
        purge_workbook_push_deliveries(wb_id)
        db.session.delete(active_wb)
        set_system_workbook_state(WorkbookState.NO_ACTIVE_WORKBOOK.value)
        record_audit_event(
            actor_email,
            "WORKBOOK_DELETED",
            "workbook",
            wb_id,
            "SUCCESS",
            f"Deleted active workbook '{wb_name}'. System set to NO_ACTIVE_WORKBOOK.",
        )
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        raise WorkbookError(f"Active workbook deletion failed and was rolled back: {exc}", 500) from exc

    # Remove stored files and cancel scheduled hooks only after DB commit succeeds
    if wb_stored_filename:
        for scope_dir in (
            current_app.config["UPLOAD_STAGING_DIR"],
            current_app.config["ACTIVE_WORKBOOK_DIR"],
        ):
            try:
                target = resolve_confined_path(Path(scope_dir), wb_stored_filename)
                if target.exists() and target.is_file():
                    target.unlink()
                    counts["files_removed"] += 1
            except (UnsafeFileError, OSError):
                pass
    for hook in _WORKBOOK_DELETE_HOOKS:
        hook(wb_id)

    return {
        "deleted_workbook_id": wb_id,
        "deleted_workbook_name": wb_name,
        "system_state": WorkbookState.NO_ACTIVE_WORKBOOK.value,
        "message": NO_ACTIVE_WORKBOOK_MESSAGE,
        **counts,
    }


def export_active_workbook() -> tuple[io.BytesIO, str]:
    """Export strictly 3 operational sheets using stable canonical Prompt 3 + 12.4 column ordering."""
    from app.services.custom_field_service import (
        get_approved_custom_field_definitions,
        get_custom_field_map_for_assets,
    )

    active_wb = require_active_workbook()
    excel_wb = OpenPyXLWorkbook()

    approved_defs = get_approved_custom_field_definitions()
    custom_cols = [d["display_name"] for d in approved_defs if d["display_name"] not in CURRENT_EXPORT_COLUMNS]
    export_current_cols = [*CURRENT_EXPORT_COLUMNS, *custom_cols]
    cf_map = get_custom_field_map_for_assets([a.id for a in active_wb.assets], approved_only=True)

    ws_current = excel_wb.active
    ws_current.title = SHEET_CURRENT
    ws_current.append(export_current_cols)
    for asset in active_wb.assets:
        refresh_asset_status_fields(asset)
        row_dict = asset.to_export_dict()
        asset_cfs = cf_map.get(asset.id, {})
        for col in custom_cols:
            row_dict[col] = asset_cfs.get(col, "")
        ws_current.append([sanitize_excel_cell(row_dict.get(col)) for col in export_current_cols])

    ws_pending = excel_wb.create_sheet(title=SHEET_PENDING)
    ws_pending.append(PENDING_EXPORT_COLUMNS)
    for upd in active_wb.pending_updates:
        row_dict = upd.to_export_dict()
        ws_pending.append([sanitize_excel_cell(row_dict.get(col)) for col in PENDING_EXPORT_COLUMNS])

    ws_renewals = excel_wb.create_sheet(title=SHEET_RENEWALS)
    ws_renewals.append(RENEWALS_EXPORT_COLUMNS)
    sorted_renewals = sorted(
        active_wb.renewal_events,
        key=lambda r: (r.effective_renewal_date or dt.date.min, r.created_at),
    )
    for ev in sorted_renewals:
        row_dict = ev.to_export_dict()
        ws_renewals.append([sanitize_excel_cell(row_dict.get(col)) for col in RENEWALS_EXPORT_COLUMNS])

    buffer = io.BytesIO()
    excel_wb.save(buffer)
    buffer.seek(0)
    return buffer, f"export_{sanitize_display_filename(active_wb.original_filename)}"
