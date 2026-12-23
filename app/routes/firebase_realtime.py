"""Flask Blueprint for Firebase Auth custom-token bridge & RTDB real-time endpoints (Phase 4.6).

Zero SQLAlchemy imports. MySQL remains authoritative for authentication, roles, and revocation.
"""

from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user

from app.security.auth_user import ADMIN_ROLES, VIEW_ROLES
from app.services.firebase_service import (
    FirebaseServiceError,
    get_firebase_status_snapshot,
    get_public_firebase_web_config,
    issue_custom_token_for_mysql_user,
    revoke_firebase_user,
    update_user_presence_mysql,
)
from app.utils.security import require_roles

firebase_realtime_bp = Blueprint("firebase_realtime", __name__)


def _mysql_pool():
    return current_app.extensions.get("mysql_pool")


@firebase_realtime_bp.route("/api/firebase/status", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_firebase_status():
    is_admin = current_user.role in ADMIN_ROLES
    return jsonify(
        get_firebase_status_snapshot(
            pool=_mysql_pool(),
            config=current_app.config,
            include_admin_details=is_admin,
        )
    )


@firebase_realtime_bp.route("/api/firebase/config", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_firebase_public_config():
    return jsonify(get_public_firebase_web_config(current_app.config))


@firebase_realtime_bp.route("/api/firebase/custom-token", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_firebase_custom_token():
    if current_app.config.get("DATABASE_BACKEND") != "mysql":
        return jsonify({"error": "Firebase custom-token bridge requires DATABASE_BACKEND=mysql.", "code": "MYSQL_REQUIRED"}), 409
    pool = _mysql_pool()
    if pool is None:
        return jsonify({"error": "MySQL pool unavailable.", "code": "DB_UNAVAILABLE"}), 503
    try:
        result = issue_custom_token_for_mysql_user(pool=pool, config=current_app.config, user=current_user)
        return jsonify(result), 200
    except FirebaseServiceError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@firebase_realtime_bp.route("/api/firebase/presence", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_firebase_presence():
    if current_app.config.get("DATABASE_BACKEND") != "mysql":
        return jsonify({"error": "Presence sync requires DATABASE_BACKEND=mysql.", "code": "MYSQL_REQUIRED"}), 409
    pool = _mysql_pool()
    if pool is None:
        return jsonify({"error": "MySQL pool unavailable.", "code": "DB_UNAVAILABLE"}), 503
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or "state" not in payload:
        return jsonify({"error": "JSON body with 'state' is required.", "code": "INVALID_BODY"}), 400
    extra = sorted(set(payload.keys()) - {"state"})
    if extra:
        return jsonify({"error": f"Unexpected field(s) rejected: {', '.join(extra)}.", "code": "UNEXPECTED_FIELD"}), 400
    try:
        res = update_user_presence_mysql(
            pool=pool,
            config=current_app.config,
            user=current_user,
            raw_state=str(payload["state"]),
        )
        return jsonify(res), 200
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "INVALID_STATE"}), 400
    except FirebaseServiceError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@firebase_realtime_bp.route("/api/firebase/revoke", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_firebase_revoke():
    if current_app.config.get("DATABASE_BACKEND") != "mysql":
        return jsonify({"error": "Firebase revocation requires DATABASE_BACKEND=mysql.", "code": "MYSQL_REQUIRED"}), 409
    pool = _mysql_pool()
    if pool is None:
        return jsonify({"error": "MySQL pool unavailable.", "code": "DB_UNAVAILABLE"}), 503
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or "user_id" not in payload:
        return jsonify({"error": "JSON body with 'user_id' is required.", "code": "INVALID_BODY"}), 400
    extra = sorted(set(payload.keys()) - {"user_id"})
    if extra:
        return jsonify({"error": f"Unexpected field(s) rejected: {', '.join(extra)}.", "code": "UNEXPECTED_FIELD"}), 400
    try:
        target_id = int(payload["user_id"])
    except (TypeError, ValueError):
        return jsonify({"error": "user_id must be an integer.", "code": "INVALID_USER_ID"}), 400
    res = revoke_firebase_user(pool=pool, config=current_app.config, target_user_id=target_id, actor_user=current_user)
    return jsonify(res), 200
