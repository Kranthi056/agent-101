"""Web Push notifications & Service Worker API blueprint (Prompt 12).

Security rules enforced:
- Private VAPID key & Fernet encryption key are never returned
- Strict CSRF protection on all mutations (via Flask-WTF)
- Strict ownership enforcement on read/update/delete subscription routes
- Strict JSON allowlists rejecting arbitrary owner overrides (`user_id`, `contact_id`)
- `/sw.js` served at root scope with `Service-Worker-Allowed: /` and `no-store`
"""

from __future__ import annotations

from flask import Blueprint, Response, current_app, jsonify, request
from flask_login import current_user

from app.models.user import ADMIN_ROLES, VIEW_ROLES
from app.services.push_delivery_service import (
    PushAccessError,
    PushConfigError,
    create_or_update_subscription,
    delete_subscription,
    get_push_delivery_counts,
    get_push_status_snapshot,
    get_vapid_config_readiness,
    list_push_deliveries,
    list_user_subscriptions,
    retry_push_delivery,
    set_subscription_enabled,
)
from app.utils.security import require_roles

push_notifications_bp = Blueprint("push_notifications", __name__)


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
    snap = get_push_status_snapshot(
        current_user,
        include_admin_details=is_admin,
        request_url=request.url,
    )
    return jsonify(snap)


@push_notifications_bp.route("/api/push/subscriptions", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_list_push_subscriptions():
    is_admin = current_user.role in ADMIN_ROLES
    include_all = is_admin and request.args.get("scope", "").strip().lower() == "all"
    subs = list_user_subscriptions(current_user, include_all_for_admin=include_all)
    return jsonify(
        {
            "items": [s.to_dict(include_owner_meta=include_all) for s in subs],
            "total": len(subs),
        }
    )


@push_notifications_bp.route("/api/push/subscriptions", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_create_push_subscription():
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"error": "Request body must be a valid JSON object.", "code": "INVALID_BODY"}), 400
    try:
        sub, created = create_or_update_subscription(
            current_user,
            payload,
            user_agent=request.headers.get("User-Agent"),
            request_url=request.url,
        )
        return jsonify({"subscription": sub.to_dict(), "created": created}), (201 if created else 200)
    except PushConfigError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code
    except PushAccessError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@push_notifications_bp.route("/api/push/subscriptions/<int:sub_id>", methods=["PATCH"])
@require_roles(*VIEW_ROLES)
def api_update_push_subscription(sub_id: int):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Request body must be a JSON object.", "code": "INVALID_BODY"}), 400
    allowed = {"is_enabled"}
    extra = sorted(k for k in payload.keys() if k not in allowed)
    if extra:
        return jsonify({"error": f"Unexpected field(s) rejected: {', '.join(extra)}.", "code": "UNEXPECTED_FIELD"}), 400
    if "is_enabled" not in payload or not isinstance(payload["is_enabled"], bool):
        return jsonify({"error": "is_enabled must be a boolean.", "code": "INVALID_FIELD"}), 400
    try:
        sub = set_subscription_enabled(current_user, sub_id, payload["is_enabled"])
        return jsonify({"subscription": sub.to_dict()})
    except PushAccessError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@push_notifications_bp.route("/api/push/subscriptions/<int:sub_id>", methods=["DELETE"])
@require_roles(*VIEW_ROLES)
def api_delete_push_subscription(sub_id: int):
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
    items = list_push_deliveries(current_user, status_filter=status_filter)
    counts = get_push_delivery_counts(current_user, include_all=is_admin)
    return jsonify(
        {
            "counts": counts,
            "items": [r.to_dict() for r in items],
            "can_retry": is_admin,
        }
    )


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
        return jsonify(
            {"error": f"Unexpected field(s) rejected: {', '.join(extra)}.", "code": "UNEXPECTED_FIELD"}
        ), 400
    ack = payload.get("acknowledge_duplicate_risk", False)
    if not isinstance(ack, bool):
        return jsonify({"error": "acknowledge_duplicate_risk must be a boolean.", "code": "INVALID_FIELD"}), 400
    try:
        rec = retry_push_delivery(current_user, delivery_id, acknowledge_duplicate_risk=ack)
        return jsonify({"delivery": rec.to_dict()})
    except PushAccessError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code
