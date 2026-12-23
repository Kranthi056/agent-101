"""Thin Flask Blueprint exposing scheduler status, run history, jobs, and monitoring checks."""

from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user

from app.security.auth_user import VIEW_ROLES
from app.utils.security import require_roles

monitoring_bp = Blueprint("monitoring", __name__)


def _is_mysql_mode() -> bool:
    return str(current_app.config.get("DATABASE_BACKEND") or "sqlite").strip().lower() == "mysql"


def _get_mysql_pool():
    from database.pool import get_pool

    return get_pool()


def _reject_unexpected_body_fields() -> tuple | None:
    raw_body = request.get_data(cache=True, as_text=True) or ""
    if raw_body.strip():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return (
                jsonify({"error": "Request body must be an empty JSON object.", "code": "INVALID_BODY"}),
                400,
            )
        if payload:
            rejected = ", ".join(sorted(str(k) for k in payload.keys()))
            return (
                jsonify(
                    {
                        "error": (
                            f"Unexpected field(s) rejected ({rejected}). Monitoring runs strictly "
                            "inspect authorised active Current asset records only."
                        ),
                        "code": "UNEXPECTED_FIELD",
                    }
                ),
                400,
            )
    return None


@monitoring_bp.route("/api/monitoring/status", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_monitoring_status():
    if _is_mysql_mode():
        from app.services.monitoring_mysql_service import get_scheduler_status_mysql

        return jsonify(get_scheduler_status_mysql(_get_mysql_pool(), current_user, app_config=current_app.config))

    from app.services.monitoring_service import get_scheduler_status_snapshot

    return jsonify(get_scheduler_status_snapshot(current_user))


@monitoring_bp.route("/api/monitoring/runs", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_monitoring_runs():
    try:
        limit = int(request.args.get("limit", 25))
    except (TypeError, ValueError):
        limit = 25

    if _is_mysql_mode():
        from app.services.monitoring_mysql_service import MonitoringMySQLError, list_monitoring_runs_mysql

        try:
            return jsonify(list_monitoring_runs_mysql(_get_mysql_pool(), current_user, limit=limit))
        except MonitoringMySQLError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), exc.status_code

    from app.services.monitoring_service import MonitoringError, list_monitoring_runs

    try:
        return jsonify(list_monitoring_runs(current_user, limit=limit))
    except MonitoringError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@monitoring_bp.route("/api/monitoring/runs/<run_id>", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_monitoring_run_detail(run_id: str):
    if _is_mysql_mode():
        from app.services.monitoring_mysql_service import MonitoringMySQLError, get_monitoring_run_detail_mysql

        try:
            return jsonify(get_monitoring_run_detail_mysql(_get_mysql_pool(), current_user, run_id))
        except MonitoringMySQLError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), exc.status_code

    from app.services.monitoring_service import MonitoringError, get_monitoring_run_detail

    try:
        return jsonify(get_monitoring_run_detail(current_user, run_id))
    except MonitoringError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@monitoring_bp.route("/api/monitoring/run", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_monitoring_run_manual():
    rejected = _reject_unexpected_body_fields()
    if rejected is not None:
        return rejected

    if _is_mysql_mode():
        from app.services.monitoring_mysql_service import MonitoringMySQLError, trigger_manual_monitoring_mysql

        try:
            return jsonify(
                trigger_manual_monitoring_mysql(_get_mysql_pool(), current_user, app_config=current_app.config)
            ), 202
        except MonitoringMySQLError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), exc.status_code

    from app.services.monitoring_service import MonitoringError, trigger_manual_monitoring_run

    try:
        return jsonify(trigger_manual_monitoring_run(current_user)), 200
    except MonitoringError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@monitoring_bp.route("/api/monitoring/assets/<string:asset_code>/observations", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_monitoring_asset_observations(asset_code: str):
    if not _is_mysql_mode():
        return jsonify({"error": "Observations endpoint requires DATABASE_BACKEND=mysql.", "code": "MYSQL_ONLY"}), 501

    from app.services.monitoring_mysql_service import MonitoringMySQLError, get_asset_observations_mysql

    try:
        limit = min(max(int(request.args.get("limit", 25)), 1), 100)
    except (TypeError, ValueError):
        limit = 25
    try:
        return jsonify(get_asset_observations_mysql(_get_mysql_pool(), current_user, asset_code, limit=limit)), 200
    except MonitoringMySQLError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@monitoring_bp.route("/api/monitoring/website/<string:asset_code>/check", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_monitoring_website_check(asset_code: str):
    rejected = _reject_unexpected_body_fields()
    if rejected is not None:
        return rejected

    if not _is_mysql_mode():
        return jsonify({"error": "Website check endpoint requires DATABASE_BACKEND=mysql.", "code": "MYSQL_ONLY"}), 501

    from app.repositories.asset_repository import AssetRepository
    from app.repositories.authorization_repository import AuthorizationRepository
    from app.repositories.workbook_repository import WorkbookRepository
    from app.services.authorization_mysql_service import (
        PERM_SUBMIT_UPDATE,
        user_has_all_assets,
        user_has_permission,
    )
    from app.services.website_monitoring_mysql_service import check_website_for_asset_mysql

    if not user_has_permission(current_user, PERM_SUBMIT_UPDATE):
        return jsonify({"error": "Permission denied.", "code": "FORBIDDEN"}), 403

    pool = _get_mysql_pool()
    wb = WorkbookRepository(pool).get_active_workbook()
    if not wb:
        return jsonify({"error": "No active workbook.", "code": "NO_ACTIVE_WORKBOOK"}), 423

    clean_code = (asset_code or "").strip()
    if not user_has_all_assets(current_user):
        if clean_code not in AuthorizationRepository(pool).get_permitted_asset_codes_for_user(int(current_user.id)):
            return jsonify({"error": "You do not have access to this asset.", "code": "ASSET_ACCESS_DENIED"}), 403

    asset = AssetRepository(pool).find_by_code(str(wb["id"]), clean_code)
    if not asset:
        return jsonify({"error": "Asset not found in active workbook.", "code": "ASSET_NOT_FOUND"}), 404

    result = check_website_for_asset_mysql(
        pool,
        workbook_id=str(wb["id"]),
        asset_pk=int(asset["id"]),
        requested_by_user_id=int(current_user.id),
        app_config=current_app.config,
    )
    return jsonify(result), 200


@monitoring_bp.route("/api/monitoring/jobs", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_monitoring_jobs():
    if not _is_mysql_mode():
        return jsonify({"error": "Background jobs endpoint requires DATABASE_BACKEND=mysql.", "code": "MYSQL_ONLY"}), 501

    from app.services.monitoring_mysql_service import MonitoringMySQLError, list_jobs_admin_mysql

    try:
        limit = min(max(int(request.args.get("limit", 50)), 1), 200)
    except (TypeError, ValueError):
        limit = 50
    try:
        return jsonify(
            list_jobs_admin_mysql(
                _get_mysql_pool(),
                current_user,
                status=request.args.get("status"),
                job_type=request.args.get("job_type"),
                run_id=request.args.get("run_id"),
                limit=limit,
            )
        ), 200
    except MonitoringMySQLError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@monitoring_bp.route("/api/monitoring/jobs/<string:job_uid>/requeue", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_monitoring_job_requeue(job_uid: str):
    if not _is_mysql_mode():
        return jsonify({"error": "Background jobs endpoint requires DATABASE_BACKEND=mysql.", "code": "MYSQL_ONLY"}), 501

    from app.services.monitoring_mysql_service import MonitoringMySQLError, admin_requeue_job_mysql

    try:
        return jsonify(admin_requeue_job_mysql(_get_mysql_pool(), current_user, job_uid)), 200
    except MonitoringMySQLError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@monitoring_bp.route("/api/monitoring/jobs/<string:job_uid>/cancel", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_monitoring_job_cancel(job_uid: str):
    if not _is_mysql_mode():
        return jsonify({"error": "Background jobs endpoint requires DATABASE_BACKEND=mysql.", "code": "MYSQL_ONLY"}), 501

    from app.services.monitoring_mysql_service import MonitoringMySQLError, admin_cancel_job_mysql

    body = request.get_json(silent=True) or {}
    reason = str(body.get("reason") or "").strip()[:300] or None
    try:
        return jsonify(admin_cancel_job_mysql(_get_mysql_pool(), current_user, job_uid, reason=reason)), 200
    except MonitoringMySQLError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code
