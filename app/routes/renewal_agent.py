"""Flask Blueprint for Prompt 12.3 Renewal Intelligence Agent APIs.

Security rules:
- All routes require authenticated roles; mutating/admin routes require ``ADMIN_ROLES``.
- Non-admin users only see verification cases for assets within their permitted scope,
  and never see raw email headers/body or other contacts' private email addresses.
- Manual Agent Chat submissions enter the exact same deterministic pipeline and NEVER
  bypass independent verification before updating Current.
"""

from __future__ import annotations

import uuid

from flask import Blueprint, jsonify, request
from flask_login import current_user

from app.models.contact import AuthorisedContact
from app.models.user import ADMIN_ROLES, VIEW_ROLES
from app.services.authorization_service import PERM_USE_AGENT, user_has_permission
from app.services.incoming_gmail_service import process_incoming_renewal_message
from app.services.renewal_agent_service import (
    get_verification_case_detail_for_user,
    list_incoming_messages_for_admin,
    list_verification_cases_for_user,
    verify_case_by_id,
)
from app.utils.security import require_roles

renewal_agent_bp = Blueprint("renewal_agent", __name__)


@renewal_agent_bp.route("/api/renewal-agent/cases", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_renewal_agent_cases():
    status_filter = request.args.get("status", "").strip().upper()
    renewal_type = request.args.get("type", "").strip().upper()
    try:
        limit = int(request.args.get("limit", 100))
    except (TypeError, ValueError):
        limit = 100
    data = list_verification_cases_for_user(
        current_user,
        status_filter=status_filter,
        renewal_type=renewal_type,
        limit=limit,
    )
    data["can_manage"] = current_user.role in ADMIN_ROLES
    return jsonify(data), 200


@renewal_agent_bp.route("/api/renewal-agent/cases/<int:case_id>", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_renewal_agent_case_detail(case_id: int):
    detail = get_verification_case_detail_for_user(current_user, case_id)
    if detail is None:
        return jsonify({"error": "Verification case not found or not accessible.", "code": "NOT_FOUND"}), 404
    return jsonify({"case": detail}), 200


@renewal_agent_bp.route("/api/renewal-agent/cases/<int:case_id>/reverify", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_renewal_agent_case_reverify(case_id: int):
    try:
        result = verify_case_by_id(case_id)
        return jsonify({"result": result}), 200
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "NOT_FOUND"}), 404
    except Exception:
        return jsonify({"error": "Verification attempt failed.", "code": "VERIFICATION_ERROR"}), 500


@renewal_agent_bp.route("/api/renewal-agent/messages", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_renewal_agent_messages():
    try:
        limit = int(request.args.get("limit", 100))
    except (TypeError, ValueError):
        limit = 100
    return jsonify(list_incoming_messages_for_admin(limit=limit)), 200


@renewal_agent_bp.route("/api/renewal-agent/chat-submit", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_renewal_agent_chat_submit():
    if not user_has_permission(current_user, PERM_USE_AGENT):
        return jsonify({"error": "Permission required to submit renewal updates.", "code": "FORBIDDEN"}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Request body must be a JSON object.", "code": "INVALID_BODY"}), 400
    body_text = str(payload.get("message") or "").strip()
    subject = str(payload.get("subject") or "Renewal Agent Submission").strip()[:200]
    if not body_text:
        return jsonify({"error": "message is required.", "code": "MISSING_MESSAGE"}), 400
    if len(body_text) > 4000:
        return jsonify({"error": "message exceeds 4000 characters.", "code": "MESSAGE_TOO_LONG"}), 400

    # Resolve matching verified AuthorisedContact for the signed-in user's email if present
    user_email = str(getattr(current_user, "email", "") or "").strip().lower()
    contact = AuthorisedContact.query.filter_by(email_address=user_email).first() if user_email else None

    result = process_incoming_renewal_message(
        gmail_message_id=f"chat-{uuid.uuid4().hex}",
        gmail_thread_id=str(payload.get("thread_id") or "")[:128] or None,
        from_header=user_email,
        subject=subject,
        body_text=body_text,
        source_channel="AGENT_CHAT",
        forced_contact=contact,
        skip_header_auth=True,
    )
    return jsonify(result), 200
