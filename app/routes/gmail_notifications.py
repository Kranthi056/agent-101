"""Flask Blueprint for Gmail API / OAuth 2.0 configuration and email delivery tracking (Prompt 11).

Strict security rules:
- OAuth initiation, callback, disconnect, config toggle, delivery ledger, and manual
  retry are strictly administrator-only (``ADMIN_ROLES``).
- All state-changing POST/PATCH routes enforce Flask-WTF CSRF protection.
- Strict JSON body validation rejects unexpected fields (no arbitrary recipient override!).
- No OAuth tokens, client secrets, or raw credentials are ever returned in responses.
"""

from __future__ import annotations

from urllib.parse import urlencode

from flask import Blueprint, jsonify, redirect, request, url_for
from flask_login import current_user

from app.models.user import ADMIN_ROLES, VIEW_ROLES
from app.services.email_delivery_service import (
    EmailDeliveryError,
    get_email_delivery_counts,
    get_email_worker_status_snapshot,
    list_email_deliveries,
    retry_email_delivery,
)
from app.services.gmail_oauth_service import (
    GmailOAuthError,
    disconnect_gmail,
    get_gmail_status_snapshot,
    handle_oauth_callback,
    initiate_oauth_flow,
    set_email_delivery_enabled,
    set_incoming_reply_enabled,
)
from app.services.workbook_service import get_active_workbook
from app.utils.security import require_roles

gmail_notifications_bp = Blueprint("gmail_notifications", __name__)


def _validate_empty_json_body() -> tuple[bool, tuple | None]:
    raw_body = request.get_data(cache=True, as_text=True) or ""
    if not raw_body.strip():
        return True, None
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return False, (
            jsonify({"error": "Request body must be an empty JSON object.", "code": "INVALID_BODY"}),
            400,
        )
    if payload:
        rejected = ", ".join(sorted(str(k) for k in payload.keys()))
        return False, (
            jsonify({"error": f"Unexpected field(s) rejected: {rejected}.", "code": "UNEXPECTED_FIELD"}),
            400,
        )
    return True, None


@gmail_notifications_bp.route("/api/gmail/status", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_gmail_status():
    is_admin = current_user.role in ADMIN_ROLES
    status = get_gmail_status_snapshot(current_user, include_admin_details=is_admin)
    worker = get_email_worker_status_snapshot()
    if is_admin:
        active_wb = get_active_workbook()
        counts = (
            get_email_delivery_counts(workbook_id=active_wb.id)
            if active_wb is not None
            else get_email_delivery_counts(workbook_id="__none__")
        )
    else:
        counts = None
    return jsonify(
        {
            "gmail": status,
            "worker": worker,
            "delivery_counts": counts,
            "can_manage": is_admin,
        }
    )


@gmail_notifications_bp.route("/api/gmail/oauth/start", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_gmail_oauth_start():
    ok, err_resp = _validate_empty_json_body()
    if not ok:
        return err_resp
    try:
        result = initiate_oauth_flow(current_user, include_incoming_read=False)
        return jsonify(result), 200
    except GmailOAuthError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@gmail_notifications_bp.route("/api/gmail/oauth/start-incoming", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_gmail_oauth_start_incoming():
    """Explicit admin opt-in reconnect requesting gmail.send + gmail.readonly only."""
    ok, err_resp = _validate_empty_json_body()
    if not ok:
        return err_resp
    try:
        result = initiate_oauth_flow(current_user, include_incoming_read=True)
        return jsonify(result), 200
    except GmailOAuthError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@gmail_notifications_bp.route("/api/gmail/oauth/callback", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_gmail_oauth_callback():
    raw_state = request.args.get("state")
    code = request.args.get("code")
    oauth_error = request.args.get("error")
    scope_param = request.args.get("scope", "")
    granted_scopes = [s for s in scope_param.split() if s] if scope_param else None

    try:
        handle_oauth_callback(
            current_user,
            raw_state=raw_state,
            code=code,
            error=oauth_error,
            granted_scopes=granted_scopes,
            callback_url=request.url,
        )
        qs = urlencode({"gmail": "connected"})
        return redirect(f"{url_for('dashboard.settings_page')}?{qs}")
    except GmailOAuthError as exc:
        # Never leak raw codes/tokens into redirect URLs; only pass safe machine code
        qs = urlencode({"gmail": "error", "code": exc.code})
        return redirect(f"{url_for('dashboard.settings_page')}?{qs}")


@gmail_notifications_bp.route("/api/gmail/disconnect", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_gmail_disconnect():
    ok, err_resp = _validate_empty_json_body()
    if not ok:
        return err_resp
    try:
        status = disconnect_gmail(current_user)
        return jsonify({"gmail": status, "message": "Gmail disconnected and stored credentials removed."}), 200
    except GmailOAuthError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@gmail_notifications_bp.route("/api/gmail/config", methods=["PATCH"])
@require_roles(*ADMIN_ROLES)
def api_gmail_config():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Request body must be a JSON object.", "code": "INVALID_BODY"}), 400
    allowed_keys = {"email_delivery_enabled"}
    extra = sorted(set(payload.keys()) - allowed_keys)
    if extra:
        return (
            jsonify(
                {
                    "error": f"Unexpected field(s) rejected: {', '.join(extra)}.",
                    "code": "UNEXPECTED_FIELD",
                }
            ),
            400,
        )
    if "email_delivery_enabled" not in payload or not isinstance(payload["email_delivery_enabled"], bool):
        return (
            jsonify(
                {
                    "error": "email_delivery_enabled must be provided as a boolean.",
                    "code": "INVALID_BODY",
                }
            ),
            400,
        )
    try:
        status = set_email_delivery_enabled(current_user, payload["email_delivery_enabled"])
        return jsonify({"gmail": status}), 200
    except GmailOAuthError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@gmail_notifications_bp.route("/api/gmail/incoming-config", methods=["PATCH"])
@require_roles(*ADMIN_ROLES)
def api_gmail_incoming_config():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Request body must be a JSON object.", "code": "INVALID_BODY"}), 400
    allowed_keys = {"incoming_reply_enabled"}
    extra = sorted(set(payload.keys()) - allowed_keys)
    if extra:
        return (
            jsonify(
                {
                    "error": f"Unexpected field(s) rejected: {', '.join(extra)}.",
                    "code": "UNEXPECTED_FIELD",
                }
            ),
            400,
        )
    if "incoming_reply_enabled" not in payload or not isinstance(payload["incoming_reply_enabled"], bool):
        return (
            jsonify(
                {
                    "error": "incoming_reply_enabled must be provided as a boolean.",
                    "code": "INVALID_BODY",
                }
            ),
            400,
        )
    try:
        status = set_incoming_reply_enabled(current_user, payload["incoming_reply_enabled"])
        return jsonify({"gmail": status}), 200
    except GmailOAuthError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@gmail_notifications_bp.route("/api/gmail/deliveries", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_gmail_deliveries():
    status_filter = request.args.get("status", "").strip().upper()
    notification_type = request.args.get("type", "").strip().upper()
    try:
        limit = int(request.args.get("limit", 100))
    except (TypeError, ValueError):
        limit = 100
    data = list_email_deliveries(
        status_filter=status_filter,
        notification_type=notification_type,
        limit=limit,
        include_admin_fields=True,
    )
    data["gmail"] = get_gmail_status_snapshot(current_user, include_admin_details=True)
    data["worker"] = get_email_worker_status_snapshot()
    return jsonify(data), 200


@gmail_notifications_bp.route("/api/gmail/deliveries/<int:delivery_id>/retry", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_gmail_delivery_retry(delivery_id: int):
    raw_body = request.get_data(cache=True, as_text=True) or ""
    ack = False
    if raw_body.strip():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Request body must be a JSON object.", "code": "INVALID_BODY"}), 400
        allowed_keys = {"acknowledge_duplicate_risk"}
        extra = sorted(set(payload.keys()) - allowed_keys)
        if extra:
            return (
                jsonify(
                    {
                        "error": f"Unexpected field(s) rejected: {', '.join(extra)}. Arbitrary recipients are not allowed.",
                        "code": "UNEXPECTED_FIELD",
                    }
                ),
                400,
            )
        if "acknowledge_duplicate_risk" in payload:
            if not isinstance(payload["acknowledge_duplicate_risk"], bool):
                return (
                    jsonify(
                        {
                            "error": "acknowledge_duplicate_risk must be a boolean.",
                            "code": "INVALID_BODY",
                        }
                    ),
                    400,
                )
            ack = payload["acknowledge_duplicate_risk"]

    try:
        updated = retry_email_delivery(current_user, delivery_id, acknowledge_duplicate_risk=ack)
        return jsonify({"delivery": updated}), 200
    except EmailDeliveryError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code
