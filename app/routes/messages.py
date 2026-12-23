"""Thin Flask routes for authenticated message intake and conversation management (Prompt 6)."""

from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user

from app.models.user import ADMIN_ROLES, VIEW_ROLES
from app.services.authorization_service import PERM_USE_AGENT, user_has_permission
from app.services.chat_job_service import get_chat_monitor_snapshot, retry_chat_job_by_uid
from app.services.chat_processing_core import DEFAULT_GEMINI_CHAT_MODEL, resolve_gemini_model
from app.services.gemini_chat_service import is_gemini_configured
from app.services.message_service import (
    MessageError,
    delete_conversation_for_user,
    get_conversation_detail_for_user,
    intake_user_message,
    list_conversations_for_user,
    validate_request_size,
)
from app.utils.security import require_roles

messages_bp = Blueprint("messages", __name__)


def _ai_flags() -> tuple[bool, str]:
    api_key = current_app.config.get("GEMINI_API_KEY", "")
    model = resolve_gemini_model(current_app.config.get("GEMINI_CHAT_MODEL", DEFAULT_GEMINI_CHAT_MODEL))
    return is_gemini_configured(api_key), model


def _parse_json_object():
    validate_request_size(request.content_length)
    raw = request.get_json(silent=True)
    if raw is None or not isinstance(raw, dict):
        raise MessageError("Request body must be a valid JSON object.", 400)
    return raw


@messages_bp.route("/api/conversations", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_conversations_list():
    q = request.args.get("q", "").strip()
    asset_code = request.args.get("asset_code", "").strip() or None
    try:
        items = list_conversations_for_user(current_user, q=q, asset_code=asset_code)
        ai_cfg, chat_model = _ai_flags()
        return jsonify(
            {
                "items": items,
                "total": len(items),
                "can_send": user_has_permission(current_user, PERM_USE_AGENT),
                "ai_configured": ai_cfg,
                "chat_model": chat_model,
                "retention_days": 10,
            }
        )
    except MessageError as exc:
        return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code


@messages_bp.route("/api/conversations", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_conversations_create():
    try:
        payload = _parse_json_object()
        result = intake_user_message(current_user, payload)
        return jsonify(result), 201
    except MessageError as exc:
        return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code


@messages_bp.route("/api/conversations/<conversation_uid>", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_conversations_detail(conversation_uid: str):
    try:
        detail = get_conversation_detail_for_user(current_user, conversation_uid)
        return jsonify(detail)
    except MessageError as exc:
        return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code


@messages_bp.route("/api/conversations/<conversation_uid>/messages", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_conversations_messages_list(conversation_uid: str):
    try:
        detail = get_conversation_detail_for_user(current_user, conversation_uid)
        return jsonify(
            {
                "conversation_uid": detail["conversation"]["conversation_uid"],
                "items": detail["messages"],
                "total": len(detail["messages"]),
                "ai_configured": detail.get("ai_configured", False),
                "chat_model": detail.get("chat_model"),
            }
        )
    except MessageError as exc:
        return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code


@messages_bp.route("/api/conversations/<conversation_uid>/messages", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_conversations_messages_create(conversation_uid: str):
    try:
        payload = _parse_json_object()
        result = intake_user_message(current_user, payload, conversation_uid=conversation_uid)
        return jsonify(result), 201
    except MessageError as exc:
        return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code


@messages_bp.route("/api/conversations/<conversation_uid>", methods=["DELETE"])
@require_roles(*VIEW_ROLES)
def api_conversations_delete(conversation_uid: str):
    try:
        result = delete_conversation_for_user(current_user, conversation_uid)
        return jsonify(result)
    except MessageError as exc:
        return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code


@messages_bp.route("/api/chat-monitor/summary", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_chat_monitor_summary():
    return jsonify(get_chat_monitor_snapshot())


@messages_bp.route("/api/chat-monitor/jobs/<job_uid>/retry", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_chat_monitor_retry(job_uid: str):
    try:
        job = retry_chat_job_by_uid(job_uid, current_user.email)
        return jsonify({"job": job, "retried": True})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404
