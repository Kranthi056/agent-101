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
from typing import Any, Mapping

from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user

from app.security.auth_user import ADMIN_ROLES, VIEW_ROLES
from app.utils.security import require_roles

renewal_agent_bp = Blueprint("renewal_agent", __name__)


def _is_mysql_mode() -> bool:
    return current_app.config.get("DATABASE_BACKEND") == "mysql"


def _require_mysql_pool():
    pool = current_app.extensions.get("mysql_pool")
    if pool is None:
        raise RuntimeError(
            "DATABASE_BACKEND=mysql is active, but mysql_pool is not initialized. Refusing SQLite fallback."
        )
    return pool


def _serialize_case_safe(row: Mapping[str, Any], *, asset_code: str | None = None, include_admin_details: bool = False) -> dict[str, Any]:
    out = {
        "id": int(row["id"]) if row.get("id") is not None else None,
        "case_code": row.get("case_code"),
        "workbook_id": row.get("workbook_id"),
        "asset_id": int(row["asset_id"]) if row.get("asset_id") is not None else None,
        "asset_code": asset_code,
        "pending_update_id": row.get("pending_update_id"),
        "renewal_type": row.get("renewal_type"),
        "original_expiry_date": str(row["original_expiry_date"]) if row.get("original_expiry_date") else None,
        "claimed_renewal_date": str(row["claimed_renewal_date"]) if row.get("claimed_renewal_date") else None,
        "claimed_new_expiry_date": str(row["claimed_new_expiry_date"]) if row.get("claimed_new_expiry_date") else None,
        "expected_completion_date": str(row["expected_completion_date"]) if row.get("expected_completion_date") else None,
        "extracted_status": row.get("extracted_status"),
        "verification_status": row.get("verification_status"),
        "outcome_code": row.get("outcome_code"),
        "outcome_reason": row.get("outcome_reason"),
        "verification_source": row.get("verification_source"),
        "observed_expiry_date": str(row["observed_expiry_date"]) if row.get("observed_expiry_date") else None,
        "attempt_count": int(row.get("attempt_count") or 0),
        "max_attempts": int(row.get("max_attempts") or 5),
        "explanation": row.get("explanation"),
        "evidence_references": row.get("evidence_references_json") or [],
        "created_at": str(row["created_at"]) if row.get("created_at") else None,
        "updated_at": str(row["updated_at"]) if row.get("updated_at") else None,
        "expires_at": str(row["expires_at"]) if row.get("expires_at") else None,
        "retention_status": row.get("retention_status"),
    }
    if include_admin_details:
        out["contact_id"] = row.get("contact_id")
        out["latest_message_id"] = row.get("latest_message_id")
        out["observed_evidence"] = row.get("observed_evidence_json") or {}
    return out


def _serialize_incoming_message_admin(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]) if row.get("id") is not None else None,
        "gmail_message_id": row.get("gmail_message_id"),
        "gmail_thread_id": row.get("gmail_thread_id"),
        "sender_email": row.get("sender_email"),
        "subject": row.get("raw_subject"),
        "contact_id": row.get("contact_id"),
        "auth_result": row.get("auth_result"),
        "rejection_reason": row.get("rejection_reason"),
        "response_category": row.get("response_category"),
        "matched_workbook_id": row.get("matched_workbook_id"),
        "matched_asset_id": row.get("matched_asset_id"),
        "renewal_type": row.get("renewal_type"),
        "processing_status": row.get("processing_status"),
        "attachment_rejected_count": int(row.get("attachment_rejected_count") or 0),
        "received_at": str(row["received_at"]) if row.get("received_at") else None,
        "expires_at": str(row["expires_at"]) if row.get("expires_at") else None,
        "retention_status": row.get("retention_status"),
    }


@renewal_agent_bp.route("/api/renewal-agent/cases", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_renewal_agent_cases():
    status_filter = request.args.get("status", "").strip().upper()
    renewal_type = request.args.get("type", "").strip().upper()
    try:
        limit = max(1, min(int(request.args.get("limit", 100)), 500))
    except (TypeError, ValueError):
        limit = 100

    if _is_mysql_mode():
        from app.repositories.asset_repository import AssetRepository
        from app.repositories.authorization_repository import AuthorizationRepository
        from app.repositories.verification_repository import VerificationRepository
        from app.repositories.workbook_repository import WorkbookRepository
        from app.services.authorization_mysql_service import (
            get_permitted_asset_codes_for_user,
            user_has_all_assets,
        )

        pool = _require_mysql_pool()
        active_wb = WorkbookRepository(pool=pool).get_active_workbook()
        if active_wb is None:
            return jsonify({"items": [], "total": 0, "has_active_workbook": False, "can_manage": current_user.role in ADMIN_ROLES}), 200

        wb_id = str(active_wb["id"])
        assets = AssetRepository(pool=pool).list_by_workbook(wb_id)
        asset_code_by_id = {int(a["id"]): str(a["asset_id"]) for a in assets if a.get("id") is not None}
        is_admin = current_user.role in ADMIN_ROLES
        permitted = None if user_has_all_assets(current_user) else get_permitted_asset_codes_for_user(
            current_user, repo=AuthorizationRepository(pool=pool)
        )

        rows = VerificationRepository(pool=pool).list_cases_by_workbook(
            wb_id,
            status_filter=status_filter or None,
            renewal_type=renewal_type or None,
            limit=limit,
        )
        items = []
        for row in rows:
            code = asset_code_by_id.get(int(row["asset_id"])) if row.get("asset_id") is not None else None
            if permitted is not None and (code is None or code not in permitted):
                continue
            items.append(_serialize_case_safe(row, asset_code=code, include_admin_details=is_admin))
        return jsonify({"items": items, "total": len(items), "has_active_workbook": True, "can_manage": is_admin}), 200

    from app.services.renewal_agent_service import list_verification_cases_for_user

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
    if _is_mysql_mode():
        from app.repositories.asset_repository import AssetRepository
        from app.repositories.authorization_repository import AuthorizationRepository
        from app.repositories.verification_repository import VerificationRepository
        from app.repositories.workbook_repository import WorkbookRepository
        from app.services.authorization_mysql_service import user_can_access_asset

        pool = _require_mysql_pool()
        active_wb = WorkbookRepository(pool=pool).get_active_workbook()
        if active_wb is None:
            return jsonify({"error": "Verification case not found or not accessible.", "code": "NOT_FOUND"}), 404
        row = VerificationRepository(pool=pool).find_case_by_id(case_id)
        if row is None or str(row.get("workbook_id")) != str(active_wb["id"]):
            return jsonify({"error": "Verification case not found or not accessible.", "code": "NOT_FOUND"}), 404
        asset = AssetRepository(pool=pool).find_by_id(int(row["asset_id"]), workbook_id=str(active_wb["id"])) if row.get("asset_id") is not None else None
        asset_code = str(asset["asset_id"]) if asset else None
        if not user_can_access_asset(current_user, asset_code, repo=AuthorizationRepository(pool=pool)):
            return jsonify({"error": "Verification case not found or not accessible.", "code": "NOT_FOUND"}), 404
        return jsonify(
            {
                "case": _serialize_case_safe(
                    row,
                    asset_code=asset_code,
                    include_admin_details=current_user.role in ADMIN_ROLES,
                )
            }
        ), 200

    from app.services.renewal_agent_service import get_verification_case_detail_for_user

    detail = get_verification_case_detail_for_user(current_user, case_id)
    if detail is None:
        return jsonify({"error": "Verification case not found or not accessible.", "code": "NOT_FOUND"}), 404
    return jsonify({"case": detail}), 200


@renewal_agent_bp.route("/api/renewal-agent/cases/<int:case_id>/reverify", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_renewal_agent_case_reverify(case_id: int):
    if _is_mysql_mode():
        _require_mysql_pool()
        return jsonify(
            {
                "error": (
                    "Automated Renewal Agent case re-verification is not configured in MySQL mode yet. "
                    "Use the monitoring worker or pending-verification review workflow."
                ),
                "code": "NOT_CONFIGURED",
                "status": "NOT_CONFIGURED",
                "case_id": case_id,
            }
        ), 501

    from app.services.renewal_agent_service import verify_case_by_id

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
        limit = max(1, min(int(request.args.get("limit", 100)), 500))
    except (TypeError, ValueError):
        limit = 100

    if _is_mysql_mode():
        from app.repositories.verification_repository import VerificationRepository

        pool = _require_mysql_pool()
        rows = VerificationRepository(pool=pool).list_incoming_messages(limit=limit)
        items = [_serialize_incoming_message_admin(r) for r in rows]
        return jsonify({"items": items, "total": len(items)}), 200

    from app.services.renewal_agent_service import list_incoming_messages_for_admin

    return jsonify(list_incoming_messages_for_admin(limit=limit)), 200


@renewal_agent_bp.route("/api/renewal-agent/chat-submit", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_renewal_agent_chat_submit():
    if _is_mysql_mode():
        from app.services.authorization_mysql_service import (
            PERM_USE_AGENT as MYSQL_PERM_USE_AGENT,
            user_has_permission as mysql_user_has_permission,
        )

        _require_mysql_pool()
        if not mysql_user_has_permission(current_user, MYSQL_PERM_USE_AGENT):
            return jsonify({"error": "Permission required to submit renewal updates.", "code": "FORBIDDEN"}), 403
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Request body must be a JSON object.", "code": "INVALID_BODY"}), 400
        body_text = str(payload.get("message") or "").strip()
        if not body_text:
            return jsonify({"error": "message is required.", "code": "MISSING_MESSAGE"}), 400
        if len(body_text) > 4000:
            return jsonify({"error": "message exceeds 4000 characters.", "code": "MESSAGE_TOO_LONG"}), 400
        return jsonify(
            {
                "error": (
                    "Automated chat-to-verification-case parsing is not configured in MySQL mode yet. "
                    "Submit structured domain renewals via /api/domain-renewals or AI chat via /api/messages."
                ),
                "code": "NOT_CONFIGURED",
                "status": "NOT_CONFIGURED",
            }
        ), 501

    from app.models.contact import AuthorisedContact
    from app.services.authorization_service import PERM_USE_AGENT, user_has_permission
    from app.services.incoming_gmail_service import process_incoming_renewal_message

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
