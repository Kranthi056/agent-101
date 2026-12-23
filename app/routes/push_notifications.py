"""Web Push & FCM notifications Blueprint (Prompt 12 / Phase 4.7).

Zero top-level SQLAlchemy imports. Supports both:
- `DATABASE_BACKEND=mysql` via pure-PyMySQL `push_mysql_service`
- Legacy SQLite backend via lazy imports preserving 100% existing behavior
"""

from __future__ import annotations

from flask import Blueprint, Response, current_app, jsonify, request
from flask_login import current_user

from app.security.auth_user import ADMIN_ROLES, VIEW_ROLES
from app.utils.security import require_roles

push_notifications_bp = Blueprint("push_notifications", __name__)


def _is_mysql_mode() -> bool:
    return current_app.config.get("DATABASE_BACKEND") == "mysql"


def _mysql_pool():
    pool = current_app.extensions.get("mysql_pool")
    if pool is None:
        raise RuntimeError("MySQL connection pool is not initialized. Refusing to fall back to SQLite.")
    return pool


@push_notifications_bp.route("/sw.js", methods=["GET"])
def service_worker_js():
    """Serve the Web Push Service Worker from the origin root for full dashboard scope."""
    sw_path = f"{current_app.static_folder}/js/sw.js"
    try:
        with open(sw_path, "r", encoding="utf-8") as fh:
            body = fh.read()
    except OSError:
        return Response("/* service worker unavailable */", status=404, mimetype="application/javascript")
    resp = Response(body, status=200, mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


@push_notifications_bp.route("/api/push/config", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_push_config():
    if _is_mysql_mode():
        from app.services.push_mysql_service import get_vapid_config_readiness_mysql

        readiness = get_vapid_config_readiness_mysql(current_app.config, request_url=request.url)
        return jsonify(
            {
                "configured": readiness["configured"],
                "ready": readiness["ready"],
                "https_ok": readiness["https_ok"],
                "pywebpush_installed": readiness["pywebpush_installed"],
                "fcm_configured": readiness["fcm_configured"],
                "public_key": readiness["public_key"],
                "reason": readiness["reason"],
                "status": "CONNECTED" if readiness["ready"] else readiness["status"],
            }
        )

    from app.services.push_delivery_service import get_vapid_config_readiness

    readiness = get_vapid_config_readiness(request_url=request.url)
    return jsonify(
        {
            "configured": readiness["configured"],
            "ready": readiness["ready"],
            "https_ok": readiness["https_ok"],
            "pywebpush_installed": readiness["pywebpush_installed"],
            "public_key": readiness["public_key"],
            "reason": readiness["reason"],
            "status": "CONNECTED" if readiness["ready"] else "NOT_CONFIGURED",
        }
    )


@push_notifications_bp.route("/api/push/status", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_push_status():
    is_admin = current_user.role in ADMIN_ROLES
    if _is_mysql_mode():
        from app.services.push_mysql_service import get_push_status_snapshot_mysql

        return jsonify(
            get_push_status_snapshot_mysql(
                pool=_mysql_pool(),
                config=current_app.config,
                user=current_user,
                include_admin_details=is_admin,
                request_url=request.url,
            )
        )

    from app.services.push_delivery_service import get_push_status_snapshot

    return jsonify(
        get_push_status_snapshot(current_user, include_admin_details=is_admin, request_url=request.url)
    )


@push_notifications_bp.route("/api/push/subscriptions", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_list_push_subscriptions():
    is_admin = current_user.role in ADMIN_ROLES
    include_all = is_admin and request.args.get("scope", "").strip().lower() == "all"
    if _is_mysql_mode():
        from app.repositories.notification_repository import NotificationRepository, serialize_subscription_safe

        rows = NotificationRepository(pool=_mysql_pool()).list_subscriptions(
            user_id=int(current_user.id),
            include_all=include_all,
        )
        return jsonify({"items": [serialize_subscription_safe(r, include_owner_meta=include_all) for r in rows], "total": len(rows)})

    from app.services.push_delivery_service import list_user_subscriptions

    subs = list_user_subscriptions(current_user, include_all_for_admin=include_all)
    return jsonify({"items": [s.to_dict(include_owner_meta=include_all) for s in subs], "total": len(subs)})


@push_notifications_bp.route("/api/push/subscriptions", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_create_push_subscription():
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"error": "Request body must be a valid JSON object.", "code": "INVALID_BODY"}), 400
    if _is_mysql_mode():
        from app.services.push_mysql_service import PushMySQLError, register_web_push_subscription_mysql

        try:
            sub, created = register_web_push_subscription_mysql(
                pool=_mysql_pool(),
                config=current_app.config,
                user=current_user,
                payload=payload,
                user_agent=request.headers.get("User-Agent"),
            )
            return jsonify({"subscription": sub, "created": created}), (201 if created else 200)
        except PushMySQLError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), exc.status_code

    from app.services.push_delivery_service import PushAccessError, PushConfigError, create_or_update_subscription

    try:
        sub, created = create_or_update_subscription(
            current_user, payload, user_agent=request.headers.get("User-Agent"), request_url=request.url
        )
        return jsonify({"subscription": sub.to_dict(), "created": created}), (201 if created else 200)
    except (PushConfigError, PushAccessError) as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@push_notifications_bp.route("/api/push/fcm-tokens", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_register_fcm_token():
    """Additive endpoint registering a Firebase Cloud Messaging (FCM) device token."""
    if not _is_mysql_mode():
        return jsonify({"error": "FCM token registration requires DATABASE_BACKEND=mysql.", "code": "MYSQL_REQUIRED"}), 409
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"error": "Request body must be a valid JSON object.", "code": "INVALID_BODY"}), 400
    from app.services.push_mysql_service import PushMySQLError, register_fcm_token_mysql

    try:
        sub, created = register_fcm_token_mysql(
            pool=_mysql_pool(),
            config=current_app.config,
            user=current_user,
            payload=payload,
        )
        return jsonify({"subscription": sub, "created": created}), (201 if created else 200)
    except PushMySQLError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@push_notifications_bp.route("/api/push/subscriptions/<int:sub_id>", methods=["PATCH"])
@require_roles(*VIEW_ROLES)
def api_update_push_subscription(sub_id: int):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Request body must be a JSON object.", "code": "INVALID_BODY"}), 400
    extra = sorted(k for k in payload.keys() if k != "is_enabled")
    if extra:
        return jsonify({"error": f"Unexpected field(s) rejected: {', '.join(extra)}.", "code": "UNEXPECTED_FIELD"}), 400
    if "is_enabled" not in payload or not isinstance(payload["is_enabled"], bool):
        return jsonify({"error": "is_enabled must be a boolean.", "code": "INVALID_FIELD"}), 400

    if _is_mysql_mode():
        from app.repositories.notification_repository import NotificationRepository, serialize_subscription_safe

        repo = NotificationRepository(pool=_mysql_pool())
        sub = repo.get_subscription_by_id(sub_id)
        if sub is None:
            return jsonify({"error": "Push subscription not found.", "code": "NOT_FOUND"}), 404
        if current_user.role not in ADMIN_ROLES and sub.get("user_id") != int(current_user.id):
            return jsonify({"error": "Access denied for this subscription.", "code": "FORBIDDEN"}), 403
        repo.set_subscription_enabled(sub_id, payload["is_enabled"])
        return jsonify({"subscription": serialize_subscription_safe(repo.get_subscription_by_id(sub_id) or sub)})

    from app.services.push_delivery_service import PushAccessError, set_subscription_enabled

    try:
        sub = set_subscription_enabled(current_user, sub_id, payload["is_enabled"])
        return jsonify({"subscription": sub.to_dict()})
    except PushAccessError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@push_notifications_bp.route("/api/push/subscriptions/<int:sub_id>", methods=["DELETE"])
@require_roles(*VIEW_ROLES)
def api_delete_push_subscription(sub_id: int):
    if _is_mysql_mode():
        from app.repositories.notification_repository import NotificationRepository

        repo = NotificationRepository(pool=_mysql_pool())
        sub = repo.get_subscription_by_id(sub_id)
        if sub is None:
            return jsonify({"error": "Push subscription not found.", "code": "NOT_FOUND"}), 404
        if current_user.role not in ADMIN_ROLES and sub.get("user_id") != int(current_user.id):
            return jsonify({"error": "Access denied for this subscription.", "code": "FORBIDDEN"}), 403
        repo.delete_subscription(sub_id)
        return jsonify({"deleted": True, "id": sub_id})

    from app.services.push_delivery_service import PushAccessError, delete_subscription

    try:
        delete_subscription(current_user, sub_id)
        return jsonify({"deleted": True, "id": sub_id})
    except PushAccessError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@push_notifications_bp.route("/api/push/deliveries", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_list_push_deliveries():
    is_admin = current_user.role in ADMIN_ROLES
    status_filter = request.args.get("status", "").strip().upper()
    if _is_mysql_mode():
        from app.repositories.notification_repository import NotificationRepository, serialize_push_delivery_safe

        repo = NotificationRepository(pool=_mysql_pool())
        rows = repo.list_deliveries(user_id=int(current_user.id), include_all=is_admin, status_filter=status_filter)
        counts = repo.count_deliveries_by_status(user_id=int(current_user.id), include_all=is_admin)
        return jsonify({"counts": counts, "items": [serialize_push_delivery_safe(r) for r in rows], "can_retry": is_admin})

    from app.services.push_delivery_service import get_push_delivery_counts, list_push_deliveries

    items = list_push_deliveries(current_user, status_filter=status_filter)
    counts = get_push_delivery_counts(current_user, include_all=is_admin)
    return jsonify({"counts": counts, "items": [r.to_dict() for r in items], "can_retry": is_admin})


@push_notifications_bp.route("/api/push/deliveries/<int:delivery_id>/retry", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_retry_push_delivery(delivery_id: int):
    payload = request.get_json(silent=True)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        return jsonify({"error": "Request body must be a JSON object.", "code": "INVALID_BODY"}), 400
    extra = sorted(k for k in payload.keys() if k != "acknowledge_duplicate_risk")
    if extra:
        return jsonify({"error": f"Unexpected field(s) rejected: {', '.join(extra)}.", "code": "UNEXPECTED_FIELD"}), 400
    ack = payload.get("acknowledge_duplicate_risk", False)
    if not isinstance(ack, bool):
        return jsonify({"error": "acknowledge_duplicate_risk must be a boolean.", "code": "INVALID_FIELD"}), 400

    if _is_mysql_mode():
        from app.services.push_mysql_service import PushMySQLError, retry_push_delivery_mysql

        try:
            rec = retry_push_delivery_mysql(
                pool=_mysql_pool(),
                admin_user=current_user,
                delivery_id=delivery_id,
                acknowledge_duplicate_risk=ack,
            )
            return jsonify({"delivery": rec})
        except PushMySQLError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), exc.status_code

    from app.services.push_delivery_service import PushAccessError, retry_push_delivery

    try:
        rec = retry_push_delivery(current_user, delivery_id, acknowledge_duplicate_risk=ack)
        return jsonify({"delivery": rec.to_dict()})
    except PushAccessError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@push_notifications_bp.route("/api/notifications/preferences", methods=["GET", "PATCH"])
@require_roles(*VIEW_ROLES)
def api_notification_preferences():
    """Additive endpoint for per-user notification channel & event preferences."""
    if not _is_mysql_mode():
        return jsonify({"error": "Notification preferences endpoint requires DATABASE_BACKEND=mysql.", "code": "MYSQL_REQUIRED"}), 409
    from app.repositories.notification_repository import NotificationRepository, serialize_user_preferences
    from app.services.push_mysql_service import PushMySQLError, update_user_preferences_mysql

    if request.method == "GET":
        row = NotificationRepository(pool=_mysql_pool()).get_user_preferences(int(current_user.id))
        return jsonify({"preferences": serialize_user_preferences(row, user_id=int(current_user.id))})

    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"error": "Request body must be a JSON object.", "code": "INVALID_BODY"}), 400
    try:
        prefs = update_user_preferences_mysql(
            pool=_mysql_pool(),
            config=current_app.config,
            user=current_user,
            payload=payload,
        )
        return jsonify({"preferences": prefs})
    except PushMySQLError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code
