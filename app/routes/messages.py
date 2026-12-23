"""Thin Flask routes for authenticated message intake and conversation management (Prompt 6 + Phase 4.4).

Zero top-level SQLAlchemy imports so MySQL mode remains completely isolated from ORM runtime paths.
"""

from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user

from app.security.auth_user import ADMIN_ROLES, VIEW_ROLES
from app.services.chat_processing_core import DEFAULT_GEMINI_CHAT_MODEL, resolve_gemini_model
from app.services.gemini_chat_service import is_gemini_configured
from app.utils.security import require_roles

messages_bp = Blueprint("messages", __name__)


def _mysql_pool():
    if current_app.config.get("DATABASE_BACKEND") == "mysql":
        return current_app.extensions.get("mysql_pool")
    return None


def _ai_flags() -> tuple[bool, str]:
    api_key = current_app.config.get("GEMINI_API_KEY", "")
    model = resolve_gemini_model(current_app.config.get("GEMINI_CHAT_MODEL", DEFAULT_GEMINI_CHAT_MODEL))
    return is_gemini_configured(api_key), model


def _parse_json_object(max_bytes: int | None = None):
    limit = int(max_bytes or current_app.config.get("MESSAGE_REQUEST_MAX_BYTES", 32768))
    if request.content_length is not None and request.content_length > limit:
        raise ValueError(f"Request payload exceeds the maximum allowed size ({limit} bytes).")
    raw = request.get_json(silent=True)
    if raw is None or not isinstance(raw, dict):
        raise ValueError("Request body must be a valid JSON object.")
    return raw


@messages_bp.route("/api/conversations", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_conversations_list():
    q = request.args.get("q", "").strip()
    asset_code = request.args.get("asset_code", "").strip() or None
    pool = _mysql_pool()
    if pool is not None:
        from app.services.authorization_mysql_service import PERM_USE_AGENT, user_has_permission
        from app.services.chat_mysql_service import ChatMySQLError, list_conversations_mysql

        try:
            items = list_conversations_mysql(pool=pool, user=current_user, q=q, asset_code=asset_code)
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
        except ChatMySQLError as exc:
            return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code

    from app.services.authorization_service import PERM_USE_AGENT, user_has_permission
    from app.services.message_service import MessageError, list_conversations_for_user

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
    pool = _mysql_pool()
    if pool is not None:
        from app.services.chat_mysql_service import ChatMySQLError, intake_user_message_mysql

        try:
            payload = _parse_json_object()
            result = intake_user_message_mysql(
                pool=pool,
                user=current_user,
                payload=payload,
                gemini_api_key=current_app.config.get("GEMINI_API_KEY", ""),
                gemini_model=current_app.config.get("GEMINI_CHAT_MODEL", DEFAULT_GEMINI_CHAT_MODEL),
                max_message_len=int(current_app.config.get("MESSAGE_MAX_LENGTH", 2000)),
                max_attempts=int(current_app.config.get("CHAT_JOB_MAX_ATTEMPTS", 3)),
                retention_days=int(current_app.config.get("RETENTION_DAYS", 10)),
            )
            return jsonify(result), 201
        except ChatMySQLError as exc:
            return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    from app.services.message_service import MessageError, intake_user_message

    try:
        payload = _parse_json_object()
        result = intake_user_message(current_user, payload)
        return jsonify(result), 201
    except MessageError as exc:
        return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@messages_bp.route("/api/conversations/<conversation_uid>", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_conversations_detail(conversation_uid: str):
    pool = _mysql_pool()
    if pool is not None:
        from app.services.chat_mysql_service import ChatMySQLError, get_conversation_detail_mysql

        try:
            detail = get_conversation_detail_mysql(
                pool=pool,
                user=current_user,
                conversation_uid=conversation_uid,
                gemini_api_key=current_app.config.get("GEMINI_API_KEY", ""),
                gemini_model=current_app.config.get("GEMINI_CHAT_MODEL", DEFAULT_GEMINI_CHAT_MODEL),
            )
            return jsonify(detail)
        except ChatMySQLError as exc:
            return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code

    from app.services.message_service import MessageError, get_conversation_detail_for_user

    try:
        detail = get_conversation_detail_for_user(current_user, conversation_uid)
        return jsonify(detail)
    except MessageError as exc:
        return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code


@messages_bp.route("/api/conversations/<conversation_uid>/messages", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_conversations_messages_list(conversation_uid: str):
    pool = _mysql_pool()
    if pool is not None:
        from app.services.chat_mysql_service import ChatMySQLError, get_conversation_detail_mysql

        try:
            detail = get_conversation_detail_mysql(
                pool=pool,
                user=current_user,
                conversation_uid=conversation_uid,
                gemini_api_key=current_app.config.get("GEMINI_API_KEY", ""),
                gemini_model=current_app.config.get("GEMINI_CHAT_MODEL", DEFAULT_GEMINI_CHAT_MODEL),
            )
            return jsonify(
                {
                    "conversation_uid": detail["conversation"]["conversation_uid"],
                    "items": detail["messages"],
                    "total": len(detail["messages"]),
                    "ai_configured": detail.get("ai_configured", False),
                    "chat_model": detail.get("chat_model"),
                }
            )
        except ChatMySQLError as exc:
            return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code

    from app.services.message_service import MessageError, get_conversation_detail_for_user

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
    pool = _mysql_pool()
    if pool is not None:
        from app.services.chat_mysql_service import ChatMySQLError, intake_user_message_mysql

        try:
            payload = _parse_json_object()
            result = intake_user_message_mysql(
                pool=pool,
                user=current_user,
                payload=payload,
                conversation_uid=conversation_uid,
                gemini_api_key=current_app.config.get("GEMINI_API_KEY", ""),
                gemini_model=current_app.config.get("GEMINI_CHAT_MODEL", DEFAULT_GEMINI_CHAT_MODEL),
                max_message_len=int(current_app.config.get("MESSAGE_MAX_LENGTH", 2000)),
                max_attempts=int(current_app.config.get("CHAT_JOB_MAX_ATTEMPTS", 3)),
                retention_days=int(current_app.config.get("RETENTION_DAYS", 10)),
            )
            return jsonify(result), 201
        except ChatMySQLError as exc:
            return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    from app.services.message_service import MessageError, intake_user_message

    try:
        payload = _parse_json_object()
        result = intake_user_message(current_user, payload, conversation_uid=conversation_uid)
        return jsonify(result), 201
    except MessageError as exc:
        return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@messages_bp.route("/api/conversations/<conversation_uid>", methods=["DELETE"])
@require_roles(*VIEW_ROLES)
def api_conversations_delete(conversation_uid: str):
    pool = _mysql_pool()
    if pool is not None:
        from app.services.chat_mysql_service import ChatMySQLError, delete_conversation_mysql

        try:
            result = delete_conversation_mysql(pool=pool, user=current_user, conversation_uid=conversation_uid)
            return jsonify(result)
        except ChatMySQLError as exc:
            return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code

    from app.services.message_service import MessageError, delete_conversation_for_user

    try:
        result = delete_conversation_for_user(current_user, conversation_uid)
        return jsonify(result)
    except MessageError as exc:
        return jsonify({"error": str(exc), "outcome": exc.outcome}), exc.status_code


@messages_bp.route("/api/chat-monitor/summary", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_chat_monitor_summary():
    pool = _mysql_pool()
    if pool is not None:
        from app.services.chat_mysql_service import get_chat_monitor_snapshot_mysql

        return jsonify(
            get_chat_monitor_snapshot_mysql(
                pool=pool,
                gemini_api_key=current_app.config.get("GEMINI_API_KEY", ""),
                gemini_model=current_app.config.get("GEMINI_CHAT_MODEL", DEFAULT_GEMINI_CHAT_MODEL),
            )
        )

    from app.services.chat_job_service import get_chat_monitor_snapshot

    return jsonify(get_chat_monitor_snapshot())


@messages_bp.route("/api/chat-monitor/jobs/<job_uid>/retry", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_chat_monitor_retry(job_uid: str):
    pool = _mysql_pool()
    if pool is not None:
        from app.services.chat_mysql_service import retry_chat_job_mysql

        try:
            job = retry_chat_job_mysql(
                pool=pool,
                job_uid=job_uid,
                actor_email=current_user.email,
                actor_id=current_user.id,
                gemini_api_key=current_app.config.get("GEMINI_API_KEY", ""),
            )
            return jsonify({"job": job, "retried": True})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 404

    from app.services.chat_job_service import retry_chat_job_by_uid

    try:
        job = retry_chat_job_by_uid(job_uid, current_user.email)
        return jsonify({"job": job, "retried": True})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404
