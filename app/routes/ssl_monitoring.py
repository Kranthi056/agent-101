"""Thin Flask routes for manual restricted exact-hostname SSL certificate inspection."""

from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user

from app.security.auth_user import VIEW_ROLES
from app.utils.security import require_roles

ssl_monitoring_bp = Blueprint("ssl_monitoring", __name__)


def _is_mysql_mode() -> bool:
    return str(current_app.config.get("DATABASE_BACKEND") or "sqlite").strip().lower() == "mysql"


def _safe_int(name: str, default: int, minimum: int = 1, maximum: int = 100) -> int:
    raw = request.args.get(name, "").strip()
    try:
        return min(max(int(raw), minimum), maximum)
    except (TypeError, ValueError):
        return default


@ssl_monitoring_bp.route("/api/ssl/<string:asset_code>/inspect", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_ssl_inspect(asset_code: str):
    """Trigger a restricted TLS certificate inspection for the asset's recorded exact hostname.

    Note: Intentionally ignores any hostname, URL, or port supplied in the request body.
    """
    if _is_mysql_mode():
        from database.pool import get_pool
        from app.repositories.asset_repository import AssetRepository
        from app.repositories.authorization_repository import AuthorizationRepository
        from app.repositories.workbook_repository import WorkbookRepository
        from app.services.authorization_mysql_service import (
            PERM_SUBMIT_UPDATE,
            user_has_all_assets,
            user_has_permission,
        )
        from app.services.domain_ssl_monitoring_mysql_service import check_ssl_for_asset_mysql

        if not user_has_permission(current_user, PERM_SUBMIT_UPDATE):
            return jsonify({"error": "Permission denied.", "code": "FORBIDDEN"}), 403
        pool = get_pool()
        wb = WorkbookRepository(pool).get_active_workbook()
        if not wb:
            return jsonify({"error": "No active workbook.", "code": "NO_ACTIVE_WORKBOOK"}), 423
        clean_code = (asset_code or "").strip()
        if not user_has_all_assets(current_user):
            if clean_code not in AuthorizationRepository(pool).get_permitted_asset_codes_for_user(int(current_user.id)):
                return jsonify({"error": "You do not have access to inspect this asset.", "code": "ASSET_ACCESS_DENIED"}), 403
        asset = AssetRepository(pool).find_by_code(str(wb["id"]), clean_code)
        if not asset:
            return jsonify({"error": f"Asset '{clean_code}' not found.", "code": "ASSET_NOT_FOUND"}), 404
        result = check_ssl_for_asset_mysql(
            pool,
            workbook_id=str(wb["id"]),
            asset_pk=int(asset["id"]),
            requested_by_user_id=int(current_user.id),
            app_config=current_app.config,
        )
        return jsonify(result), 200

    from app.services.ssl_reader_service import SslReaderError, inspect_asset_ssl

    try:
        return jsonify(inspect_asset_ssl(current_user, asset_code)), 200
    except SslReaderError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@ssl_monitoring_bp.route("/api/ssl/<string:asset_code>/logs", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_ssl_asset_logs(asset_code: str):
    limit = _safe_int("limit", 25, 1, 100)
    if _is_mysql_mode():
        from database.pool import get_pool
        from app.repositories.asset_repository import AssetRepository
        from app.repositories.authorization_repository import AuthorizationRepository
        from app.repositories.monitoring_repository import MonitoringRepository
        from app.repositories.workbook_repository import WorkbookRepository
        from app.services.authorization_mysql_service import (
            PERM_VIEW_ASSETS,
            user_has_all_assets,
            user_has_permission,
        )
        from app.services.monitoring_core import TYPE_SSL_INSPECT
        from app.services.monitoring_mysql_service import _serialize_log

        if not user_has_permission(current_user, PERM_VIEW_ASSETS):
            return jsonify({"error": "Permission denied.", "code": "FORBIDDEN"}), 403
        pool = get_pool()
        wb = WorkbookRepository(pool).get_active_workbook()
        if not wb:
            return jsonify({"error": "No active workbook.", "code": "NO_ACTIVE_WORKBOOK"}), 423
        clean_code = (asset_code or "").strip()
        if not user_has_all_assets(current_user):
            if clean_code not in AuthorizationRepository(pool).get_permitted_asset_codes_for_user(int(current_user.id)):
                return jsonify({"error": "You do not have access to this asset.", "code": "ASSET_ACCESS_DENIED"}), 403
        asset = AssetRepository(pool).find_by_code(str(wb["id"]), clean_code)
        if not asset:
            return jsonify({"error": f"Asset '{clean_code}' not found.", "code": "ASSET_NOT_FOUND"}), 404
        rows = MonitoringRepository(pool).list_logs_for_asset(
            int(asset["id"]), monitoring_type=TYPE_SSL_INSPECT, workbook_id=str(wb["id"]), limit=limit
        )
        return jsonify({"asset_id": clean_code, "hostname": asset.get("ssl_hostname") or asset.get("domain_or_subdomain"), "logs": [_serialize_log(r) for r in rows]}), 200

    from app.services.ssl_reader_service import SslReaderError, get_asset_ssl_logs

    try:
        return jsonify(get_asset_ssl_logs(current_user, asset_code, limit=limit)), 200
    except SslReaderError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code
