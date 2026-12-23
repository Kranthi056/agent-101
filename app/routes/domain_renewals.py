"""Thin Flask routes for domain renewal submission, approval, rejection, cancellation, and history."""

from __future__ import annotations

from flask import Blueprint, jsonify, request
from flask_login import current_user

from app.models.user import ADMIN_ROLES, VIEW_ROLES
from app.services.domain_renewal_service import (
    DomainRenewalError,
    approve_domain_renewal,
    cancel_domain_renewal,
    get_domain_renewal_detail,
    list_domain_renewal_history,
    list_domain_renewal_submissions,
    reject_domain_renewal,
    submit_domain_renewal,
)
from app.utils.security import require_roles

domain_renewals_bp = Blueprint("domain_renewals", __name__)


def _parse_json_object() -> dict:
    raw = request.get_json(silent=True)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise DomainRenewalError("Request body must be a valid JSON object.", 400, "INVALID_JSON")
    return raw


def _safe_int(name: str, default: int, minimum: int = 1, maximum: int = 100) -> int:
    raw = request.args.get(name, "").strip()
    try:
        return min(max(int(raw), minimum), maximum)
    except (TypeError, ValueError):
        return default


@domain_renewals_bp.route("/api/domain-renewals/pending", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_domain_renewals_pending():
    try:
        status_filter = request.args.get("status", "").strip()
        asset_code = request.args.get("asset_id", "").strip()
        page = _safe_int("page", 1, 1, 1000)
        per_page = _safe_int("per_page", 25, 1, 100)
        return jsonify(
            list_domain_renewal_submissions(
                current_user,
                status_filter=status_filter,
                asset_code=asset_code,
                page=page,
                per_page=per_page,
            )
        )
    except DomainRenewalError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@domain_renewals_bp.route("/api/domain-renewals", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_domain_renewals_submit():
    try:
        payload = _parse_json_object()
        result = submit_domain_renewal(current_user, payload)
        return jsonify(result), 201
    except DomainRenewalError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@domain_renewals_bp.route("/api/domain-renewals/<int:pending_id>", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_domain_renewals_detail(pending_id: int):
    try:
        return jsonify(get_domain_renewal_detail(current_user, pending_id))
    except DomainRenewalError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@domain_renewals_bp.route("/api/domain-renewals/<int:pending_id>/approve", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_domain_renewals_approve(pending_id: int):
    try:
        return jsonify(approve_domain_renewal(current_user, pending_id))
    except DomainRenewalError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@domain_renewals_bp.route("/api/domain-renewals/<int:pending_id>/reject", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_domain_renewals_reject(pending_id: int):
    try:
        payload = _parse_json_object()
        reason = payload.get("reason", "")
        return jsonify(reject_domain_renewal(current_user, pending_id, reason))
    except DomainRenewalError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@domain_renewals_bp.route("/api/domain-renewals/<int:pending_id>/cancel", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_domain_renewals_cancel(pending_id: int):
    try:
        payload = _parse_json_object()
        reason = payload.get("reason")
        return jsonify(cancel_domain_renewal(current_user, pending_id, reason))
    except DomainRenewalError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@domain_renewals_bp.route("/api/domain-renewals/history", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_domain_renewals_history():
    try:
        asset_code = request.args.get("asset_id", "").strip()
        q = request.args.get("q", "").strip()[:200]
        page = _safe_int("page", 1, 1, 1000)
        per_page = _safe_int("per_page", 25, 1, 100)
        return jsonify(
            list_domain_renewal_history(
                current_user,
                asset_code=asset_code,
                q=q,
                page=page,
                per_page=per_page,
            )
        )
    except DomainRenewalError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code
