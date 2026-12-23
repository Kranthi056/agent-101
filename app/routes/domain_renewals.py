"""Thin Flask routes for domain renewal submission, approval, rejection, cancellation, and history."""

from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user

from app.security.auth_user import ADMIN_ROLES, VIEW_ROLES
from app.utils.security import require_roles

domain_renewals_bp = Blueprint("domain_renewals", __name__)


def _is_mysql_mode() -> bool:
    return current_app.config.get("DATABASE_BACKEND") == "mysql"


def _require_mysql_pool():
    pool = current_app.extensions.get("mysql_pool")
    if pool is None:
        raise RuntimeError(
            "DATABASE_BACKEND=mysql is active, but mysql_pool is not initialized. Refusing SQLite fallback."
        )
    return pool


def _sqlite_domain_renewal_service():
    if _is_mysql_mode():
        raise RuntimeError("SQLite domain_renewal_service must never be imported in MySQL mode.")
    from app.services import domain_renewal_service

    return domain_renewal_service


def _parse_json_object() -> dict:
    raw = request.get_json(silent=True)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("Request body must be a valid JSON object.")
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
    status_filter = request.args.get("status", "").strip()
    asset_code = request.args.get("asset_id", "").strip()
    page = _safe_int("page", 1, 1, 1000)
    per_page = _safe_int("per_page", 25, 1, 100)
    if _is_mysql_mode():
        from app.services.domain_renewal_mysql_service import (
            DomainRenewalMySQLError,
            list_domain_renewal_submissions_mysql,
        )

        try:
            return jsonify(
                list_domain_renewal_submissions_mysql(
                    pool=_require_mysql_pool(),
                    user=current_user,
                    status_filter=status_filter,
                    asset_code=asset_code,
                    page=page,
                    per_page=per_page,
                )
            )
        except DomainRenewalMySQLError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), exc.status_code

    svc = _sqlite_domain_renewal_service()
    try:
        return jsonify(
            svc.list_domain_renewal_submissions(
                current_user,
                status_filter=status_filter,
                asset_code=asset_code,
                page=page,
                per_page=per_page,
            )
        )
    except svc.DomainRenewalError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@domain_renewals_bp.route("/api/domain-renewals", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_domain_renewals_submit():
    try:
        payload = _parse_json_object()
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "INVALID_JSON"}), 400
    if _is_mysql_mode():
        from app.services.domain_renewal_mysql_service import (
            DomainRenewalMySQLError,
            submit_domain_renewal_mysql,
        )

        try:
            result = submit_domain_renewal_mysql(
                pool=_require_mysql_pool(),
                user=current_user,
                payload=payload,
                config=current_app.config,
            )
            return jsonify(result), 201
        except DomainRenewalMySQLError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), exc.status_code

    svc = _sqlite_domain_renewal_service()
    try:
        result = svc.submit_domain_renewal(current_user, payload)
        return jsonify(result), 201
    except svc.DomainRenewalError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@domain_renewals_bp.route("/api/domain-renewals/<int:pending_id>", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_domain_renewals_detail(pending_id: int):
    if _is_mysql_mode():
        from app.services.domain_renewal_mysql_service import (
            DomainRenewalMySQLError,
            get_domain_renewal_detail_mysql,
        )

        try:
            return jsonify(
                get_domain_renewal_detail_mysql(
                    pool=_require_mysql_pool(),
                    user=current_user,
                    pending_id=pending_id,
                )
            )
        except DomainRenewalMySQLError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), exc.status_code

    svc = _sqlite_domain_renewal_service()
    try:
        return jsonify(svc.get_domain_renewal_detail(current_user, pending_id))
    except svc.DomainRenewalError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@domain_renewals_bp.route("/api/domain-renewals/<int:pending_id>/approve", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_domain_renewals_approve(pending_id: int):
    if _is_mysql_mode():
        from app.services.domain_renewal_mysql_service import (
            DomainRenewalMySQLError,
            approve_domain_renewal_mysql,
        )

        try:
            return jsonify(
                approve_domain_renewal_mysql(
                    pool=_require_mysql_pool(),
                    user=current_user,
                    pending_id=pending_id,
                    config=current_app.config,
                )
            )
        except DomainRenewalMySQLError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), exc.status_code

    svc = _sqlite_domain_renewal_service()
    try:
        return jsonify(svc.approve_domain_renewal(current_user, pending_id))
    except svc.DomainRenewalError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@domain_renewals_bp.route("/api/domain-renewals/<int:pending_id>/reject", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_domain_renewals_reject(pending_id: int):
    try:
        payload = _parse_json_object()
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "INVALID_JSON"}), 400
    reason = payload.get("reason", "")
    if _is_mysql_mode():
        from app.services.domain_renewal_mysql_service import (
            DomainRenewalMySQLError,
            reject_domain_renewal_mysql,
        )

        try:
            return jsonify(
                reject_domain_renewal_mysql(
                    pool=_require_mysql_pool(),
                    user=current_user,
                    pending_id=pending_id,
                    reason=reason,
                    config=current_app.config,
                )
            )
        except DomainRenewalMySQLError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), exc.status_code

    svc = _sqlite_domain_renewal_service()
    try:
        return jsonify(svc.reject_domain_renewal(current_user, pending_id, reason))
    except svc.DomainRenewalError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@domain_renewals_bp.route("/api/domain-renewals/<int:pending_id>/cancel", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_domain_renewals_cancel(pending_id: int):
    try:
        payload = _parse_json_object()
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "INVALID_JSON"}), 400
    reason = payload.get("reason")
    if _is_mysql_mode():
        from app.services.domain_renewal_mysql_service import (
            DomainRenewalMySQLError,
            cancel_domain_renewal_mysql,
        )

        try:
            return jsonify(
                cancel_domain_renewal_mysql(
                    pool=_require_mysql_pool(),
                    user=current_user,
                    pending_id=pending_id,
                    reason=reason,
                    config=current_app.config,
                )
            )
        except DomainRenewalMySQLError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), exc.status_code

    svc = _sqlite_domain_renewal_service()
    try:
        return jsonify(svc.cancel_domain_renewal(current_user, pending_id, reason))
    except svc.DomainRenewalError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


@domain_renewals_bp.route("/api/domain-renewals/history", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_domain_renewals_history():
    asset_code = request.args.get("asset_id", "").strip()
    q = request.args.get("q", "").strip()[:200]
    page = _safe_int("page", 1, 1, 1000)
    per_page = _safe_int("per_page", 25, 1, 100)
    if _is_mysql_mode():
        from app.services.domain_renewal_mysql_service import (
            DomainRenewalMySQLError,
            list_domain_renewal_history_mysql,
        )

        try:
            return jsonify(
                list_domain_renewal_history_mysql(
                    pool=_require_mysql_pool(),
                    user=current_user,
                    asset_code=asset_code,
                    q=q,
                    page=page,
                    per_page=per_page,
                )
            )
        except DomainRenewalMySQLError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), exc.status_code

    svc = _sqlite_domain_renewal_service()
    try:
        return jsonify(
            svc.list_domain_renewal_history(
                current_user,
                asset_code=asset_code,
                q=q,
                page=page,
                per_page=per_page,
            )
        )
    except svc.DomainRenewalError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code
