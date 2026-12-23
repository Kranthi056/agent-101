"""Thin Flask routes and JSON API endpoints for Workbook Management."""

from __future__ import annotations

from pathlib import Path

from flask import Blueprint, current_app, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from app.security.auth_user import ADMIN_ROLES, VIEW_ROLES
from app.utils.security import require_roles

workbooks_bp = Blueprint("workbooks", __name__)


def _is_mysql_mode() -> bool:
    return current_app.config.get("DATABASE_BACKEND") == "mysql"


def _mysql_pool():
    """Return active MySQL pool when MySQL backend is enabled, failing closed if missing."""
    if not _is_mysql_mode():
        return None
    pool = current_app.extensions.get("mysql_pool")
    if pool is None:
        raise RuntimeError(
            "DATABASE_BACKEND=mysql is active, but mysql_pool is not initialized. Refusing SQLite fallback."
        )
    return pool


def _sqlite_workbook_service():
    if _is_mysql_mode():
        raise RuntimeError("SQLite workbook_service must never be imported in MySQL mode.")
    from app.services import workbook_service

    return workbook_service


def _sqlite_retention_service():
    if _is_mysql_mode():
        raise RuntimeError("SQLite retention_service must never be imported in MySQL mode.")
    from app.services import retention_service

    return retention_service


@workbooks_bp.route("/")
@login_required
def root_redirect():
    return redirect(url_for("dashboard.overview_page"))


@workbooks_bp.route("/workbooks")
@login_required
def workbooks_page():
    is_admin = current_user.role in ADMIN_ROLES
    pool = _mysql_pool()
    if pool is not None:
        from app.services.retention_mysql_service import get_retention_overview_mysql
        from app.services.workbook_mysql_service import get_status_snapshot_mysql

        snapshot = get_status_snapshot_mysql(pool=pool, include_admin_details=is_admin)
        retention = get_retention_overview_mysql(
            pool=pool,
            include_counts=is_admin,
            include_auth_extensions=bool(current_app.config.get("MYSQL_AUTH_EXTENSIONS_ENABLED", False)),
            display_timezone=current_app.config.get("DISPLAY_TIMEZONE", "Asia/Kolkata"),
        )
    else:
        wb_svc = _sqlite_workbook_service()
        ret_svc = _sqlite_retention_service()
        snapshot = wb_svc.get_status_snapshot(include_admin_details=is_admin)
        retention = ret_svc.get_retention_overview(include_counts=is_admin)
    return render_template(
        "pages/workbooks.html",
        snapshot=snapshot,
        retention=retention,
        can_manage=is_admin,
    )


def _handle_workbook_error(exc):
    return jsonify({"error": str(exc)}), exc.status_code


@workbooks_bp.route("/api/workbooks/status", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_status():
    is_admin = current_user.role in ADMIN_ROLES
    pool = _mysql_pool()
    if pool is not None:
        from app.services.retention_mysql_service import get_retention_overview_mysql
        from app.services.workbook_mysql_service import get_status_snapshot_mysql

        snapshot = get_status_snapshot_mysql(pool=pool, include_admin_details=is_admin)
        snapshot["retention"] = get_retention_overview_mysql(
            pool=pool,
            include_counts=is_admin,
            include_auth_extensions=bool(current_app.config.get("MYSQL_AUTH_EXTENSIONS_ENABLED", False)),
            display_timezone=current_app.config.get("DISPLAY_TIMEZONE", "Asia/Kolkata"),
        )
    else:
        wb_svc = _sqlite_workbook_service()
        ret_svc = _sqlite_retention_service()
        snapshot = wb_svc.get_status_snapshot(include_admin_details=is_admin)
        snapshot["retention"] = ret_svc.get_retention_overview(include_counts=is_admin)
    return jsonify(snapshot)


@workbooks_bp.route("/api/workbooks/guard-check", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_guard_check():
    """Verify active workbook availability for sheet-dependent agent/monitoring operations."""
    pool = _mysql_pool()
    if pool is not None:
        from app.services.workbook_mysql_service import WorkbookMySQLError, require_active_workbook_mysql

        try:
            wb = require_active_workbook_mysql(pool=pool)
            return jsonify({"available": True, "active_workbook_id": wb["id"], "filename": wb["original_filename"]})
        except WorkbookMySQLError as exc:
            return jsonify({"available": False, "error": str(exc)}), exc.status_code
    wb_svc = _sqlite_workbook_service()
    try:
        wb = wb_svc.require_active_workbook()
        return jsonify({"available": True, "active_workbook_id": wb.id, "filename": wb.original_filename})
    except wb_svc.WorkbookError as exc:
        return jsonify({"available": False, "error": str(exc)}), exc.status_code


@workbooks_bp.route("/api/workbooks/upload", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_upload():
    file_storage = request.files.get("file")
    pool = _mysql_pool()
    if pool is not None:
        from app.services.workbook_mysql_service import (
            WorkbookMySQLError,
            get_preview_payload_mysql,
            upload_and_validate_mysql,
            workbook_to_summary_dict,
        )

        try:
            wb = upload_and_validate_mysql(
                pool=pool,
                file_storage=file_storage,
                actor_email=current_user.email,
                staging_dir=Path(current_app.config["UPLOAD_STAGING_DIR"]),
                allowed_extensions=current_app.config["ALLOWED_EXTENSIONS"],
                max_uncompressed_bytes=current_app.config["MAX_ZIP_UNCOMPRESSED_BYTES"],
                max_entries=current_app.config["MAX_ZIP_ENTRIES"],
                max_rows_per_sheet=current_app.config["MAX_ROWS_PER_SHEET"],
            )
            from app.services.audit_mysql_service import record_audit_event_mysql

            record_audit_event_mysql(
                pool=pool,
                actor_email=current_user.email,
                action="WORKBOOK_UPLOADED",
                entity_type="workbook",
                entity_id=str(wb["id"]),
                status="SUCCESS" if wb["validation_status"] == "PASSED" else "WARNING",
                summary=f"Uploaded workbook '{wb.get('original_filename')}' ({wb['validation_status']})",
                actor_id=current_user.id,
            )
            status_code = 201 if wb["validation_status"] == "PASSED" else 422
            return jsonify(
                {
                    "workbook": workbook_to_summary_dict(wb),
                    "preview": get_preview_payload_mysql(pool=pool, workbook_id=wb["id"]),
                }
            ), status_code
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code
    wb_svc = _sqlite_workbook_service()
    try:
        wb = wb_svc.upload_and_validate(file_storage, current_user.email)
        status_code = 201 if wb.validation_status == "PASSED" else 422
        return jsonify({"workbook": wb.to_summary_dict(), "preview": wb_svc.get_preview_payload(wb.id)}), status_code
    except wb_svc.WorkbookError as exc:
        return _handle_workbook_error(exc)


@workbooks_bp.route("/api/workbooks/<workbook_id>/preview", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_preview(workbook_id: str):
    pool = _mysql_pool()
    if pool is not None:
        from app.services.workbook_mysql_service import WorkbookMySQLError, get_preview_payload_mysql

        try:
            return jsonify(get_preview_payload_mysql(pool=pool, workbook_id=workbook_id))
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code
    wb_svc = _sqlite_workbook_service()
    try:
        return jsonify(wb_svc.get_preview_payload(workbook_id))
    except wb_svc.WorkbookError as exc:
        return _handle_workbook_error(exc)


@workbooks_bp.route("/api/workbooks/<workbook_id>/validation", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_validation(workbook_id: str):
    pool = _mysql_pool()
    if pool is not None:
        from app.services.workbook_mysql_service import WorkbookMySQLError, get_workbook_by_id_mysql

        try:
            wb = get_workbook_by_id_mysql(pool=pool, workbook_id=workbook_id)
            return jsonify(
                {
                    "workbook_id": wb["id"],
                    "filename": wb["original_filename"],
                    "state": wb["state"],
                    "validation_status": wb["validation_status"],
                    "validation_summary": wb.get("validation_summary_json") or {},
                }
            )
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code
    wb_svc = _sqlite_workbook_service()
    try:
        wb = wb_svc.get_workbook_by_id(workbook_id)
        return jsonify(
            {
                "workbook_id": wb.id,
                "filename": wb.original_filename,
                "state": wb.state,
                "validation_status": wb.validation_status,
                "validation_summary": wb.validation_summary_json or {},
            }
        )
    except wb_svc.WorkbookError as exc:
        return _handle_workbook_error(exc)


@workbooks_bp.route("/api/workbooks/<workbook_id>/validate", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_validate(workbook_id: str):
    pool = _mysql_pool()
    if pool is not None:
        from app.services.workbook_mysql_service import (
            WorkbookMySQLError,
            revalidate_workbook_mysql,
            workbook_to_summary_dict,
        )

        try:
            wb = revalidate_workbook_mysql(
                pool=pool,
                workbook_id=workbook_id,
                actor_email=current_user.email,
                staging_dir=Path(current_app.config["UPLOAD_STAGING_DIR"]),
                max_uncompressed_bytes=current_app.config["MAX_ZIP_UNCOMPRESSED_BYTES"],
                max_entries=current_app.config["MAX_ZIP_ENTRIES"],
                max_rows_per_sheet=current_app.config["MAX_ROWS_PER_SHEET"],
            )
            return jsonify(
                {
                    "workbook": workbook_to_summary_dict(wb),
                    "validation": wb.get("validation_summary_json") or {},
                }
            )
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code
    wb_svc = _sqlite_workbook_service()
    try:
        wb = wb_svc.revalidate_workbook(workbook_id, current_user.email)
        return jsonify({"workbook": wb.to_summary_dict(), "validation": wb.validation_summary_json or {}})
    except wb_svc.WorkbookError as exc:
        return _handle_workbook_error(exc)


@workbooks_bp.route("/api/workbooks/<workbook_id>/import", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_initial_import(workbook_id: str):
    payload = request.get_json(silent=True) or {}
    confirmed = bool(payload.get("confirmed", False))
    pool = _mysql_pool()
    if pool is not None:
        from app.services.workbook_mysql_service import (
            WorkbookMySQLError,
            get_status_snapshot_mysql,
            initial_import_mysql,
            workbook_to_summary_dict,
        )

        try:
            wb = initial_import_mysql(
                pool=pool,
                workbook_id=workbook_id,
                actor_email=current_user.email,
                confirmed=confirmed,
                staging_dir=Path(current_app.config["UPLOAD_STAGING_DIR"]),
                active_dir=Path(current_app.config["ACTIVE_WORKBOOK_DIR"]),
            )
            return jsonify(
                {
                    "workbook": workbook_to_summary_dict(wb),
                    "status": get_status_snapshot_mysql(pool=pool),
                }
            )
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code
    wb_svc = _sqlite_workbook_service()
    try:
        wb = wb_svc.initial_import(workbook_id, current_user.email, confirmed=confirmed)
        return jsonify({"workbook": wb.to_summary_dict(), "status": wb_svc.get_status_snapshot()})
    except wb_svc.WorkbookError as exc:
        return _handle_workbook_error(exc)


@workbooks_bp.route("/api/workbooks/<workbook_id>/replace/preview", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_replace_preview(workbook_id: str):
    pool = _mysql_pool()
    if pool is not None:
        from app.services.workbook_mysql_service import WorkbookMySQLError, preview_replace_mysql

        try:
            return jsonify(preview_replace_mysql(pool=pool, workbook_id=workbook_id))
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code
    wb_svc = _sqlite_workbook_service()
    try:
        return jsonify(wb_svc.preview_replace(workbook_id))
    except wb_svc.WorkbookError as exc:
        return _handle_workbook_error(exc)


@workbooks_bp.route("/api/workbooks/<workbook_id>/replace", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_replace(workbook_id: str):
    payload = request.get_json(silent=True) or {}
    confirmed = bool(payload.get("confirmed", False))
    pool = _mysql_pool()
    if pool is not None:
        from app.services.workbook_mysql_service import (
            WorkbookMySQLError,
            get_status_snapshot_mysql,
            replace_active_workbook_mysql,
            workbook_to_summary_dict,
        )

        try:
            wb = replace_active_workbook_mysql(
                pool=pool,
                workbook_id=workbook_id,
                actor_email=current_user.email,
                confirmed=confirmed,
                staging_dir=Path(current_app.config["UPLOAD_STAGING_DIR"]),
                active_dir=Path(current_app.config["ACTIVE_WORKBOOK_DIR"]),
            )
            return jsonify(
                {
                    "workbook": workbook_to_summary_dict(wb),
                    "status": get_status_snapshot_mysql(pool=pool),
                }
            )
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code
    wb_svc = _sqlite_workbook_service()
    try:
        wb = wb_svc.replace_active_workbook(workbook_id, current_user.email, confirmed=confirmed)
        return jsonify({"workbook": wb.to_summary_dict(), "status": wb_svc.get_status_snapshot()})
    except wb_svc.WorkbookError as exc:
        return _handle_workbook_error(exc)


@workbooks_bp.route("/api/workbooks/<workbook_id>/merge/preview", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_merge_preview(workbook_id: str):
    pool = _mysql_pool()
    if pool is not None:
        from app.services.workbook_mysql_service import WorkbookMySQLError, preview_merge_mysql

        try:
            return jsonify(preview_merge_mysql(pool=pool, workbook_id=workbook_id))
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code
    wb_svc = _sqlite_workbook_service()
    try:
        return jsonify(wb_svc.preview_merge(workbook_id))
    except wb_svc.WorkbookError as exc:
        return _handle_workbook_error(exc)


@workbooks_bp.route("/api/workbooks/<workbook_id>/merge", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_merge(workbook_id: str):
    payload = request.get_json(silent=True) or {}
    confirmed = bool(payload.get("confirmed", False))
    accept_conflicts = payload.get("accept_conflicts") if isinstance(payload.get("accept_conflicts"), dict) else {}
    clear_fields = payload.get("clear_fields") if isinstance(payload.get("clear_fields"), list) else []
    pool = _mysql_pool()
    if pool is not None:
        from app.services.workbook_mysql_service import (
            WorkbookMySQLError,
            execute_merge_mysql,
            get_status_snapshot_mysql,
            workbook_to_summary_dict,
        )

        try:
            wb = execute_merge_mysql(
                pool=pool,
                workbook_id=workbook_id,
                actor_email=current_user.email,
                confirmed=confirmed,
                accept_conflicts=accept_conflicts,
                clear_fields=clear_fields,
            )
            return jsonify(
                {
                    "workbook": workbook_to_summary_dict(wb),
                    "status": get_status_snapshot_mysql(pool=pool),
                }
            )
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code
    wb_svc = _sqlite_workbook_service()
    try:
        wb = wb_svc.execute_merge(
            workbook_id,
            current_user.email,
            confirmed=confirmed,
            accept_conflicts=accept_conflicts,
            clear_fields=clear_fields,
        )
        return jsonify({"workbook": wb.to_summary_dict(), "status": wb_svc.get_status_snapshot()})
    except wb_svc.WorkbookError as exc:
        return _handle_workbook_error(exc)


@workbooks_bp.route("/api/workbooks/<workbook_id>/cancel", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_cancel(workbook_id: str):
    pool = _mysql_pool()
    if pool is not None:
        from app.services.workbook_mysql_service import (
            WorkbookMySQLError,
            cancel_staged_workbook_mysql,
            get_status_snapshot_mysql,
            workbook_to_summary_dict,
        )

        try:
            wb = cancel_staged_workbook_mysql(
                pool=pool,
                workbook_id=workbook_id,
                actor_email=current_user.email,
                staging_dir=Path(current_app.config["UPLOAD_STAGING_DIR"]),
            )
            return jsonify(
                {
                    "workbook": workbook_to_summary_dict(wb),
                    "status": get_status_snapshot_mysql(pool=pool),
                }
            )
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code
    wb_svc = _sqlite_workbook_service()
    try:
        wb = wb_svc.cancel_staged_workbook(workbook_id, current_user.email)
        return jsonify({"workbook": wb.to_summary_dict(), "status": wb_svc.get_status_snapshot()})
    except wb_svc.WorkbookError as exc:
        return _handle_workbook_error(exc)


@workbooks_bp.route("/api/workbooks/active/export", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_export_active():
    pool = _mysql_pool()
    if pool is not None:
        from app.services.workbook_mysql_service import WorkbookMySQLError, export_active_workbook_mysql

        try:
            buffer, export_name = export_active_workbook_mysql(pool=pool)
            return send_file(
                buffer,
                as_attachment=True,
                download_name=export_name,
                mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code
    wb_svc = _sqlite_workbook_service()
    try:
        buffer, export_name = wb_svc.export_active_workbook()
        return send_file(
            buffer,
            as_attachment=True,
            download_name=export_name,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except wb_svc.WorkbookError as exc:
        return _handle_workbook_error(exc)


@workbooks_bp.route("/api/workbooks/active", methods=["DELETE"])
@require_roles(*ADMIN_ROLES)
def api_delete_active():
    payload = request.get_json(silent=True) or {}
    confirmed = bool(payload.get("confirmed", False))
    pool = _mysql_pool()
    if pool is not None:
        from app.services.workbook_mysql_service import WorkbookMySQLError, delete_active_workbook_mysql

        try:
            result = delete_active_workbook_mysql(
                pool=pool,
                actor_email=current_user.email,
                confirmed=confirmed,
                staging_dir=Path(current_app.config["UPLOAD_STAGING_DIR"]),
                active_dir=Path(current_app.config["ACTIVE_WORKBOOK_DIR"]),
            )
            from app.services.audit_mysql_service import record_audit_event_mysql

            record_audit_event_mysql(
                pool=pool,
                actor_email=current_user.email,
                action="WORKBOOK_DELETED",
                entity_type="workbook",
                entity_id=str(result.get("deleted_workbook_id") or ""),
                status="SUCCESS",
                summary=f"Deleted active workbook '{result.get('deleted_workbook_name') or ''}'",
                actor_id=current_user.id,
            )
            return jsonify(result)
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code
    wb_svc = _sqlite_workbook_service()
    try:
        result = wb_svc.delete_active_workbook(current_user.email, confirmed=confirmed)
        return jsonify(result)
    except wb_svc.WorkbookError as exc:
        return _handle_workbook_error(exc)


@workbooks_bp.route("/api/retention/purge", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_purge_expired():
    pool = _mysql_pool()
    if pool is not None:
        from app.services.audit_mysql_service import record_audit_event_mysql
        from app.services.retention_mysql_service import (
            get_retention_overview_mysql,
            purge_expired_data_mysql,
        )

        include_ext = bool(current_app.config.get("MYSQL_AUTH_EXTENSIONS_ENABLED", False))
        storage_dirs = [
            Path(current_app.config["UPLOAD_STAGING_DIR"]),
            Path(current_app.config["ACTIVE_WORKBOOK_DIR"]),
            Path(current_app.config["BACKUP_DIR"]),
        ]
        if current_app.config.get("ATTACHMENTS_DIR"):
            storage_dirs.append(Path(current_app.config["ATTACHMENTS_DIR"]))
        counts = purge_expired_data_mysql(
            pool=pool,
            include_auth_extensions=include_ext,
            storage_dirs=storage_dirs,
        )
        record_audit_event_mysql(
            pool=pool,
            actor_email=current_user.email,
            action="RETENTION_PURGE",
            entity_type="system",
            entity_id="retention",
            status="SUCCESS",
            summary=f"Manual MySQL retention purge completed (total_db_purged={counts.get('total_db_purged', 0)})",
            actor_id=current_user.id,
        )
        overview = get_retention_overview_mysql(
            pool=pool,
            include_counts=True,
            include_auth_extensions=include_ext,
            display_timezone=current_app.config.get("DISPLAY_TIMEZONE", "Asia/Kolkata"),
        )
        return jsonify({"purged": counts, "retention": overview})

    ret_svc = _sqlite_retention_service()
    counts = ret_svc.purge_expired_data()
    return jsonify({"purged": counts, "retention": ret_svc.get_retention_overview()})


@workbooks_bp.route("/api/custom-fields", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_custom_fields_list():
    from app.services.workbook_mapping_service import CURRENT_EXPORT_COLUMNS

    include_archived = request.args.get("include_archived", "false").lower() == "true"
    is_admin = current_user.role in ADMIN_ROLES
    pool = _mysql_pool()
    if pool is not None:
        from app.services.custom_field_mysql_service import list_custom_field_definitions_mysql

        defs = list_custom_field_definitions_mysql(
            pool=pool,
            include_archived=include_archived and is_admin,
        )
    else:
        from app.services.custom_field_service import list_custom_field_definitions

        defs = list_custom_field_definitions(include_archived=include_archived and is_admin)
    if not is_admin:
        defs = [d for d in defs if d.get("status") == "APPROVED"]
    return jsonify(
        {
            "standard_fields": CURRENT_EXPORT_COLUMNS,
            "custom_fields": defs,
            "unmapped_fields": [d for d in defs if d.get("status") == "DETECTED_UNMAPPED"],
            "can_manage": is_admin,
        }
    )


@workbooks_bp.route("/api/custom-fields", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_custom_fields_create():
    payload = request.get_json(silent=True)
    pool = _mysql_pool()
    if pool is not None:
        from app.services.custom_field_mysql_service import (
            CustomFieldMySQLError,
            define_or_update_custom_field_mysql,
        )

        try:
            defn = define_or_update_custom_field_mysql(pool=pool, user=current_user, payload=payload or {})
            return jsonify({"field": defn}), 201
        except CustomFieldMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code

    from app.services.custom_field_service import CustomFieldError, define_or_update_custom_field

    try:
        defn = define_or_update_custom_field(current_user, payload or {})
        return jsonify({"field": defn}), 201
    except CustomFieldError as exc:
        return jsonify({"error": str(exc)}), exc.status_code


@workbooks_bp.route("/api/custom-fields/<int:field_id>", methods=["PATCH", "PUT"])
@require_roles(*ADMIN_ROLES)
def api_custom_fields_update(field_id: int):
    payload = request.get_json(silent=True)
    pool = _mysql_pool()
    if pool is not None:
        from app.services.custom_field_mysql_service import (
            CustomFieldMySQLError,
            define_or_update_custom_field_mysql,
        )

        try:
            defn = define_or_update_custom_field_mysql(
                pool=pool,
                user=current_user,
                payload=payload or {},
                field_id=field_id,
            )
            return jsonify({"field": defn})
        except CustomFieldMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code

    from app.services.custom_field_service import CustomFieldError, define_or_update_custom_field

    try:
        defn = define_or_update_custom_field(current_user, payload or {}, field_id=field_id)
        return jsonify({"field": defn})
    except CustomFieldError as exc:
        return jsonify({"error": str(exc)}), exc.status_code

