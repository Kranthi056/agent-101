"""Dashboard UI page routes and thin JSON APIs (Prompt 4).

Preserves all existing Prompt 2/3 backend rules:
- Single active workbook enforced (HTTP 423 with exact NO_ACTIVE_WORKBOOK_MESSAGE).
- Strict 10-day retention filtering via prevent_expired_record_access().
- Independent Domain and SSL status evaluation via status_service.
- Immutable original_domain_purchase_date preserved on all approvals.
- Honest "Not configured" states for pending Phase 5+ integrations
  (SSL active scanning, Gmail OAuth, WhatsApp/SMS, APScheduler, Gemini AI).
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from typing import Any

from flask import Blueprint, current_app, jsonify, render_template, request
from flask_login import current_user, login_required
from app.security.auth_user import ADMIN_ROLES, VIEW_ROLES
from app.services.comparison_service import (
    OPEN_PENDING_STATUSES as _CMP_OPEN_PENDING_STATUSES,
    build_pending_comparison_map,
    compare_field_change,
    is_self_approval as _cmp_is_self_approval,
    resolve_target_asset_field,
)
from app.services.status_service import (
    STATUS_ACTIVE,
    STATUS_EXPIRED,
    STATUS_RENEWAL_PROGRESS,
    STATUS_RENEWAL_UPCOMING,
    STATUS_UNKNOWN,
    compute_asset_statuses,
    get_configured_threshold_days,
    refresh_asset_status_fields,
)
from app.utils.security import require_roles
from app.utils.time_utils import IST, ensure_utc, to_ist_display, utc_now

dashboard_bp = Blueprint("dashboard", __name__)

_LEGACY_SQLITE_DEPS_LOADED = False


def _is_mysql_mode() -> bool:
    return current_app.config.get("DATABASE_BACKEND") == "mysql"


def _mysql_pool():
    pool = current_app.extensions.get("mysql_pool")
    if pool is None:
        raise RuntimeError("MySQL connection pool is not initialized. Refusing to fall back to SQLite.")
    return pool


def _user_has_permission_active(user: Any, permission: str) -> bool:
    if _is_mysql_mode():
        from app.services.authorization_mysql_service import user_has_permission as _uhp_mysql

        return _uhp_mysql(user, permission)
    return user_has_permission(user, permission)


def _load_legacy_sqlite_deps() -> None:
    """Lazily bind legacy SQLAlchemy/ORM symbols ONLY when running on SQLite backend."""
    global _LEGACY_SQLITE_DEPS_LOADED
    if _LEGACY_SQLITE_DEPS_LOADED:
        return
    from sqlalchemy import asc, desc, func, or_
    from sqlalchemy.exc import IntegrityError
    from app.extensions import db
    from app.models.access import AssetAccessAssignment
    from app.models.asset import Asset
    from app.models.audit import AuditLog
    from app.models.contact import AuthorisedContact, ContactVerificationChallenge
    from app.models.conversation import ConversationLog
    from app.models.monitoring import MonitoringLog
    from app.models.notification import NotificationLog
    from app.models.pending import (
        OPEN_PENDING_STATUSES,
        TERMINAL_PENDING_STATUSES,
        PendingStatus,
        PendingUpdate,
    )
    from app.models.renewal import RenewalEvent, RenewalType
    from app.models.setting import get_setting_value
    from app.models.workbook import WorkbookState
    from app.services.authorization_service import (
        ALLOWED_CONTACT_ROLES,
        PERM_APPROVE_UPDATES,
        PERM_SUBMIT_UPDATE,
        PERM_USE_AGENT,
        filter_assets_for_user,
        filter_pending_for_user,
        filter_renewals_for_user,
        get_permitted_asset_codes_for_user,
        user_can_access_asset,
        user_has_all_assets,
        user_has_permission,
    )
    from app.services.domain_renewal_service import (
        DomainRenewalError,
        approve_domain_renewal,
        cancel_domain_renewal,
        reject_domain_renewal,
    )
    from app.services.retention_service import (
        get_retention_overview,
        prevent_expired_record_access,
        record_audit_event,
        stamp_retention_fields,
    )
    from app.services.ssl_reader_service import SslReaderError, get_ssl_inventory
    from app.services.verification_service import (
        VerificationError,
        get_delivery_status_flags,
        normalize_email,
        normalize_phone,
        request_channel_verification,
        verify_email_token,
        verify_phone_otp,
    )
    from app.services.workbook_service import (
        NO_ACTIVE_WORKBOOK_MESSAGE,
        WorkbookError,
        get_active_workbook,
        get_status_snapshot,
        redact_workbook_summary_for_viewer,
        require_active_workbook,
    )

    globals().update(locals())
    _LEGACY_SQLITE_DEPS_LOADED = True


@dashboard_bp.before_request
def _ensure_dashboard_backend_deps():
    if not _is_mysql_mode():
        _load_legacy_sqlite_deps()

_ALLOWED_ASSET_SCOPE_MODES = {"ASSIGNED_ONLY", "ALL"}
_ALLOWED_ACCESS_LEVELS = {"READ", "SUBMIT", "MANAGE"}
_STATUS_ORDER = (
    STATUS_ACTIVE,
    STATUS_RENEWAL_UPCOMING,
    STATUS_RENEWAL_PROGRESS,
    STATUS_EXPIRED,
    STATUS_UNKNOWN,
)


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _clean_search_query(raw: str | None) -> str:
    return (raw or "").strip()[:200]


def _get_json_dict() -> tuple[dict[str, Any] | None, str | None]:
    raw = request.get_json(silent=True)
    if raw is None:
        return {}, None
    if not isinstance(raw, dict):
        return None, "Request body must be a JSON object."
    return raw, None


def _parse_strict_iso_date(raw: str | None) -> dt.date | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        return None
    try:
        return dt.date.fromisoformat(cleaned)
    except ValueError:
        return None


def _empty_status_counts() -> dict[str, int]:
    return {status: 0 for status in _STATUS_ORDER}


def _active_workbook_error(exc: WorkbookError):
    return jsonify({"error": str(exc), "has_active_workbook": False}), exc.status_code


def _serialize_asset_row(asset: Asset, statuses: dict[str, Any] | None = None) -> dict[str, Any]:
    computed = statuses or compute_asset_statuses(asset)
    dom = computed["domain"]
    ssl = computed["ssl"]
    return {
        "id": asset.id,
        "asset_id": asset.asset_id,
        "serial_number": asset.serial_number,
        "organisation": asset.organisation,
        "domain_or_subdomain": asset.domain_or_subdomain,
        "asset_type": asset.asset_type,
        "parent_domain_code": asset.parent_domain.asset_id if asset.parent_domain else None,
        "parent_domain_name": asset.parent_domain.domain_or_subdomain if asset.parent_domain else None,
        "parent_registered_root_domain": asset.parent_registered_root_domain,
        "record_owner": asset.record_owner,
        "verification_status": asset.verification_status or "Unverified",
        "verification_source": asset.verification_source,
        "last_independently_verified_at": to_ist_display(asset.last_independently_verified_at),
        # Domain (independent)
        "domain_registrar": asset.domain_registrar,
        "domain_purchase_date": asset.domain_purchase_date.isoformat() if asset.domain_purchase_date else None,
        "original_domain_purchase_date": asset.original_domain_purchase_date.isoformat()
        if asset.original_domain_purchase_date
        else None,
        "latest_domain_renewal_start_date": asset.latest_domain_renewal_start_date.isoformat()
        if asset.latest_domain_renewal_start_date
        else None,
        "domain_expiry_date": asset.domain_expiry_date.isoformat() if asset.domain_expiry_date else None,
        "domain_auto_renew": asset.domain_auto_renew or "UNKNOWN",
        "domain_renewal_status": asset.domain_renewal_status or "UNKNOWN",
        "domain_renewal_cost": float(asset.domain_renewal_cost)
        if asset.domain_renewal_cost is not None
        else None,
        "domain_purchase_cost": float(asset.domain_purchase_cost)
        if asset.domain_purchase_cost is not None
        else None,
        "domain_currency": asset.domain_currency,
        "dns_provider": asset.dns_provider,
        "domain_renewal_in_progress": bool(asset.domain_renewal_in_progress),
        "domain_verification_status": asset.domain_verification_status or "Unverified",
        "domain_status": dom["status"],
        "domain_days_remaining": dom["days_remaining"],
        "domain_urgency_warning": dom["urgency_warning"],
        "domain_urgency_label": dom["urgency_label"],
        # SSL (independent)
        "ssl_provider": asset.ssl_provider,
        "ssl_issue_date": asset.ssl_issue_date.isoformat() if asset.ssl_issue_date else None,
        "ssl_expiry_date": asset.ssl_expiry_date.isoformat() if asset.ssl_expiry_date else None,
        "ssl_cost": float(asset.ssl_cost) if asset.ssl_cost is not None else None,
        "ssl_currency": asset.ssl_currency,
        "ssl_auto_renew": asset.ssl_auto_renew,
        "ssl_issuer": asset.ssl_issuer,
        "ssl_subject": asset.ssl_subject,
        "ssl_serial_number": asset.ssl_serial_number,
        "ssl_fingerprint": asset.ssl_fingerprint,
        "ssl_san_names": asset.ssl_san_names,
        "ssl_hostname": asset.ssl_hostname,
        "ssl_type": asset.ssl_type,
        "ssl_renewal_in_progress": bool(asset.ssl_renewal_in_progress),
        "ssl_verification_status": asset.ssl_verification_status or "Unverified",
        "last_ssl_check": to_ist_display(asset.last_ssl_check),
        "ssl_check_status": asset.ssl_check_status,
        "ssl_status": ssl["status"],
        "ssl_days_remaining": ssl["days_remaining"],
        "ssl_urgency_warning": ssl["urgency_warning"],
        "ssl_urgency_label": ssl["urgency_label"],
        # Website & ops
        "website_system": asset.website_system,
        "website_url": asset.website_url,
        "environment": asset.environment,
        "hosting_provider": asset.hosting_provider,
        "server_ip": asset.server_ip,
        "website_status": asset.website_status,
        "primary_contact_email": asset.primary_contact_email,
        "secondary_contact_email": asset.secondary_contact_email,
        "contact_phone": asset.contact_phone,
        "monitoring_enabled": bool(asset.monitoring_enabled),
        "missing_fields": asset.missing_fields,
        "remarks": asset.remarks,
        "notes": asset.notes,
        "expires_at_display": to_ist_display(asset.expires_at),
    }


def _safe_int_param(name: str, default: int, minimum: int = 1, maximum: int = 200) -> int:
    raw = request.args.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return min(max(value, minimum), maximum)


# ---------------------------------------------------------------------------
# HTML Page Routes (11 pages; Workbook Management remains in workbooks_bp)
# ---------------------------------------------------------------------------


@dashboard_bp.route("/overview")
@login_required
def overview_page():
    return render_template("dashboard/overview.html", can_manage=current_user.role in ADMIN_ROLES)


@dashboard_bp.route("/assets")
@login_required
def assets_page():
    return render_template(
        "dashboard/assets.html",
        initial_query=request.args.get("q", "").strip(),
        can_manage=current_user.role in ADMIN_ROLES,
    )


@dashboard_bp.route("/pending")
@login_required
def pending_page():
    return render_template(
        "dashboard/pending.html",
        can_manage=current_user.role in ADMIN_ROLES,
        can_submit=_user_has_permission_active(current_user, "SUBMIT_UPDATE"),
        current_user_id=current_user.id,
    )


@dashboard_bp.route("/renewals")
@login_required
def renewals_page():
    return render_template("dashboard/renewals.html", can_manage=current_user.role in ADMIN_ROLES)


@dashboard_bp.route("/ssl")
@login_required
def ssl_page():
    return render_template(
        "dashboard/ssl.html",
        can_manage=current_user.role in ADMIN_ROLES,
        can_inspect=_user_has_permission_active(current_user, "SUBMIT_UPDATE"),
    )


@dashboard_bp.route("/domains")
@login_required
def domains_page():
    return render_template(
        "dashboard/domains.html",
        can_manage=current_user.role in ADMIN_ROLES,
        can_submit=_user_has_permission_active(current_user, "SUBMIT_UPDATE"),
        can_approve=_user_has_permission_active(current_user, "APPROVE_UPDATES"),
    )


@dashboard_bp.route("/chat")
@login_required
def chat_page():
    from flask import current_app
    from app.services.chat_processing_core import DEFAULT_GEMINI_CHAT_MODEL, resolve_gemini_model
    from app.services.gemini_chat_service import is_gemini_configured

    model = resolve_gemini_model(current_app.config.get("GEMINI_CHAT_MODEL", DEFAULT_GEMINI_CHAT_MODEL))
    return render_template(
        "dashboard/chat.html",
        can_manage=current_user.role in ADMIN_ROLES,
        can_send_messages=_user_has_permission_active(current_user, "USE_AGENT"),
        message_max_length=current_app.config.get("MESSAGE_MAX_LENGTH", 2000),
        ai_configured=is_gemini_configured(current_app.config.get("GEMINI_API_KEY", "")),
        chat_model=model,
    )


@dashboard_bp.route("/contacts")
@login_required
def contacts_page():
    if current_user.role not in ADMIN_ROLES:
        return render_template("dashboard/contacts.html", access_denied=True, can_manage=False), 403
    return render_template("dashboard/contacts.html", access_denied=False, can_manage=True)


@dashboard_bp.route("/notifications")
@login_required
def notifications_page():
    return render_template("dashboard/notifications.html", can_manage=current_user.role in ADMIN_ROLES)


@dashboard_bp.route("/audit")
@login_required
def audit_page():
    if current_user.role not in ADMIN_ROLES:
        return render_template("dashboard/audit.html", access_denied=True, can_manage=False), 403
    return render_template("dashboard/audit.html", access_denied=False, can_manage=True)


@dashboard_bp.route("/settings")
@login_required
def settings_page():
    return render_template("dashboard/settings.html", can_manage=current_user.role in ADMIN_ROLES)


# ---------------------------------------------------------------------------
# JSON APIs
# ---------------------------------------------------------------------------


@dashboard_bp.route("/api/dashboard/overview", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_overview():
    if _is_mysql_mode():
        from app.services.dashboard_mysql_service import get_overview_payload_mysql

        return jsonify(
            get_overview_payload_mysql(
                pool=_mysql_pool(),
                config=current_app.config,
                user=current_user,
                request_url=request.url,
            )
        )
    is_admin = current_user.role in ADMIN_ROLES
    threshold_days = get_configured_threshold_days()
    retention = get_retention_overview(include_counts=is_admin)
    snapshot = get_status_snapshot(include_admin_details=is_admin)
    active_wb = get_active_workbook()

    from flask import current_app
    from app.services.chat_processing_core import DEFAULT_GEMINI_CHAT_MODEL, resolve_gemini_model
    from app.services.gemini_chat_service import is_gemini_configured
    from app.services.monitoring_service import (
        get_scheduler_badge_text,
        get_scheduler_status_snapshot,
    )

    ai_cfg = is_gemini_configured(current_app.config.get("GEMINI_API_KEY", ""))
    chat_model = resolve_gemini_model(current_app.config.get("GEMINI_CHAT_MODEL", DEFAULT_GEMINI_CHAT_MODEL))
    scheduler_snap = get_scheduler_status_snapshot(current_user)
    integrations = {
        "ssl_monitoring": "Restricted Exact-Host (Port 443)",
        "scheduler": get_scheduler_badge_text(scheduler_snap),
        "scheduler_state": scheduler_snap.get("worker_state"),
        "scheduler_last_run_status": scheduler_snap.get("last_run_status"),
        "email_delivery": "Not configured",
        "whatsapp_sms": "Not configured",
        "gemini_ai": f"Configured ({chat_model})" if ai_cfg else "Not configured",
        "last_monitoring_run": scheduler_snap.get("last_run_display") or "Not recorded",
        "next_scheduled_run": scheduler_snap.get("next_scheduled_run_display") or "Not configured",
    }

    if active_wb is None:
        return jsonify(
            {
                "has_active_workbook": False,
                "message": NO_ACTIVE_WORKBOOK_MESSAGE,
                "system_state": snapshot.get("system_state", WorkbookState.NO_ACTIVE_WORKBOOK.value),
                "threshold_days": threshold_days,
                "retention": retention,
                "integrations": integrations,
                "summary": {
                    "total_assets": 0,
                    "domain_counts": _empty_status_counts(),
                    "ssl_counts": _empty_status_counts(),
                    "pending_open_count": 0,
                    "renewal_events_count": 0,
                    "domain_renewals_count": 0,
                    "ssl_renewals_count": 0,
                    "urgent_count": 0,
                },
                "upcoming_expiries": [],
                "recent_renewals": [],
                "recent_activity": [],
            }
        )

    assets = filter_assets_for_user(
        prevent_expired_record_access(Asset.query.filter_by(workbook_id=active_wb.id), Asset),
        current_user,
    ).all()

    domain_counts = _empty_status_counts()
    ssl_counts = _empty_status_counts()
    upcoming_items: list[dict[str, Any]] = []
    urgent_count = 0

    for asset in assets:
        computed = compute_asset_statuses(asset, threshold_days=threshold_days)
        d = computed["domain"]
        s = computed["ssl"]
        domain_counts[d["status"]] = domain_counts.get(d["status"], 0) + 1
        ssl_counts[s["status"]] = ssl_counts.get(s["status"], 0) + 1

        if d["urgency_warning"] or s["urgency_warning"]:
            urgent_count += 1

        if d["expiry_date"] and d["days_remaining"] is not None and d["days_remaining"] <= 60:
            upcoming_items.append(
                {
                    "asset_id": asset.asset_id,
                    "domain_or_subdomain": asset.domain_or_subdomain,
                    "organisation": asset.organisation,
                    "component": "DOMAIN",
                    "expiry_date": d["expiry_date"],
                    "days_remaining": d["days_remaining"],
                    "status": d["status"],
                    "urgency_warning": d["urgency_warning"],
                }
            )
        if s["expiry_date"] and s["days_remaining"] is not None and s["days_remaining"] <= 60:
            upcoming_items.append(
                {
                    "asset_id": asset.asset_id,
                    "domain_or_subdomain": asset.domain_or_subdomain,
                    "organisation": asset.organisation,
                    "component": "SSL",
                    "expiry_date": s["expiry_date"],
                    "days_remaining": s["days_remaining"],
                    "status": s["status"],
                    "urgency_warning": s["urgency_warning"],
                }
            )

    upcoming_items.sort(key=lambda item: (item["days_remaining"], item["domain_or_subdomain"].lower()))

    pending_open_count = filter_pending_for_user(
        prevent_expired_record_access(
            PendingUpdate.query.filter(
                PendingUpdate.workbook_id == active_wb.id,
                PendingUpdate.processing_status.in_(OPEN_PENDING_STATUSES),
            ),
            PendingUpdate,
        ),
        current_user,
    ).count()

    renewal_q = filter_renewals_for_user(
        prevent_expired_record_access(
            RenewalEvent.query.filter_by(workbook_id=active_wb.id), RenewalEvent
        ),
        current_user,
    )
    renewal_events_count = renewal_q.count()
    domain_renewals_count = renewal_q.filter_by(renewal_type=RenewalType.DOMAIN.value).count()
    ssl_renewals_count = renewal_q.filter_by(renewal_type=RenewalType.SSL.value).count()
    recent_renewals = [
        {
            "event_id": ev.event_id,
            "asset_code": ev.asset_code,
            "hostname": ev.hostname_or_root_domain,
            "renewal_type": ev.renewal_type,
            "effective_renewal_date": ev.effective_renewal_date.isoformat()
            if ev.effective_renewal_date
            else None,
            "new_expiry_date": ev.new_expiry_date.isoformat() if ev.new_expiry_date else None,
            "confirmation_status": ev.confirmation_status,
        }
        for ev in renewal_q.order_by(
            desc(RenewalEvent.effective_renewal_date), desc(RenewalEvent.created_at)
        )
        .limit(8)
        .all()
    ]

    recent_activity = []
    if current_user.role in ADMIN_ROLES:
        logs = (
            prevent_expired_record_access(AuditLog.query, AuditLog)
            .order_by(desc(AuditLog.timestamp))
            .limit(8)
            .all()
        )
        recent_activity = [
            {
                "action": log.action,
                "actor": log.actor_identity,
                "target_type": log.target_type,
                "summary": log.action_summary,
                "status": log.status,
                "timestamp_display": to_ist_display(log.timestamp),
            }
            for log in logs
        ]

    # Check if any real monitoring log exists strictly for the active workbook and permitted assets
    mon_q = prevent_expired_record_access(
        MonitoringLog.query.join(Asset, MonitoringLog.asset_id == Asset.id).filter(
            Asset.workbook_id == active_wb.id
        ),
        MonitoringLog,
    )
    if not user_has_all_assets(current_user):
        permitted_codes = get_permitted_asset_codes_for_user(current_user)
        mon_q = mon_q.filter(Asset.asset_id.in_(permitted_codes)) if permitted_codes else mon_q.filter(Asset.id == -1)
    latest_mon = mon_q.order_by(desc(MonitoringLog.check_timestamp)).first()
    if latest_mon is not None and integrations["last_monitoring_run"] == "Not recorded":
        integrations["last_monitoring_run"] = to_ist_display(latest_mon.check_timestamp)

    active_summary = active_wb.to_summary_dict()
    return jsonify(
        {
            "has_active_workbook": True,
            "active_workbook": active_summary if is_admin else redact_workbook_summary_for_viewer(active_summary),
            "system_state": snapshot.get("system_state", WorkbookState.ACTIVE.value),
            "threshold_days": threshold_days,
            "retention": retention,
            "integrations": integrations,
            "can_view_audit": is_admin,
            "summary": {
                "total_assets": len(assets),
                "domain_counts": domain_counts,
                "ssl_counts": ssl_counts,
                "pending_open_count": pending_open_count,
                "renewal_events_count": renewal_events_count,
                "domain_renewals_count": domain_renewals_count,
                "ssl_renewals_count": ssl_renewals_count,
                "urgent_count": urgent_count,
            },
            "upcoming_expiries": upcoming_items[:12],
            "recent_renewals": recent_renewals,
            "recent_activity": recent_activity,
        }
    )


@dashboard_bp.route("/api/assets", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_assets():
    if current_app.config.get("DATABASE_BACKEND") == "mysql" and "mysql_pool" in current_app.extensions:
        from app.services.asset_mysql_service import list_assets_mysql
        from app.services.workbook_mysql_service import WorkbookMySQLError, require_active_workbook_mysql

        pool = current_app.extensions["mysql_pool"]
        try:
            wb = require_active_workbook_mysql(pool=pool)
        except WorkbookMySQLError as exc:
            return jsonify({"has_active_workbook": False, "error": str(exc)}), exc.status_code
        return jsonify(
            list_assets_mysql(
                pool=pool,
                user=current_user,
                workbook_id=wb["id"],
                q=_clean_search_query(request.args.get("q")),
                organisation=request.args.get("organisation", "").strip(),
                domain_status=request.args.get("domain_status", "").strip(),
                ssl_status=request.args.get("ssl_status", "").strip(),
                asset_type=request.args.get("asset_type", "").strip(),
                sort_by=request.args.get("sort", "domain_or_subdomain").strip(),
                sort_dir=request.args.get("dir", "asc").strip().lower(),
                page=_safe_int_param("page", 1, 1, 10000),
                per_page=_safe_int_param("per_page", 25, 1, 100),
            )
        )

    try:
        wb = require_active_workbook()
    except WorkbookError as exc:
        return _active_workbook_error(exc)

    q = _clean_search_query(request.args.get("q"))
    org_filter = request.args.get("organisation", "").strip()
    domain_status_filter = request.args.get("domain_status", "").strip()
    ssl_status_filter = request.args.get("ssl_status", "").strip()
    asset_type_filter = request.args.get("asset_type", "").strip()
    sort_by = request.args.get("sort", "domain_or_subdomain").strip()
    sort_dir = request.args.get("dir", "asc").strip().lower()
    page = _safe_int_param("page", 1, 1, 10000)
    per_page = _safe_int_param("per_page", 25, 1, 100)

    base_asset_query = filter_assets_for_user(
        prevent_expired_record_access(Asset.query.filter_by(workbook_id=wb.id), Asset),
        current_user,
    )
    query = base_asset_query

    if q:
        pattern = f"%{_escape_like(q)}%"
        query = query.filter(
            or_(
                Asset.asset_id.ilike(pattern, escape="\\"),
                Asset.domain_or_subdomain.ilike(pattern, escape="\\"),
                Asset.organisation.ilike(pattern, escape="\\"),
                Asset.domain_registrar.ilike(pattern, escape="\\"),
                Asset.ssl_provider.ilike(pattern, escape="\\"),
                Asset.website_system.ilike(pattern, escape="\\"),
                Asset.parent_registered_root_domain.ilike(pattern, escape="\\"),
                Asset.record_owner.ilike(pattern, escape="\\"),
            )
        )
    if org_filter:
        query = query.filter(Asset.organisation == org_filter)
    if asset_type_filter:
        query = query.filter(Asset.asset_type == asset_type_filter)

    rows = query.all()

    from app.services.custom_field_service import get_custom_field_map_for_assets

    cf_map = get_custom_field_map_for_assets([a.id for a in rows], approved_only=True)

    # Collect filter facets strictly from assets permitted for the current user
    all_assets = base_asset_query.all()
    organisations = sorted({a.organisation for a in all_assets if a.organisation})
    asset_types = sorted({a.asset_type for a in all_assets if a.asset_type})

    threshold_days = get_configured_threshold_days()
    serialized: list[dict[str, Any]] = []
    for asset in rows:
        computed = compute_asset_statuses(asset, threshold_days=threshold_days)
        if domain_status_filter and computed["domain"]["status"] != domain_status_filter:
            continue
        if ssl_status_filter and computed["ssl"]["status"] != ssl_status_filter:
            continue
        row_data = _serialize_asset_row(asset, computed)
        row_data["custom_fields"] = cf_map.get(asset.id, {})
        serialized.append(row_data)

    # Allowlisted in-memory sorting (supports calculated status and null-last date sorting)
    sort_keys = {
        "asset_id": lambda r: (r["asset_id"] or "").lower(),
        "organisation": lambda r: (r["organisation"] or "").lower(),
        "domain_or_subdomain": lambda r: (r["domain_or_subdomain"] or "").lower(),
        "domain_expiry_date": lambda r: (r["domain_expiry_date"] is None, r["domain_expiry_date"] or ""),
        "ssl_expiry_date": lambda r: (r["ssl_expiry_date"] is None, r["ssl_expiry_date"] or ""),
        "domain_status": lambda r: r["domain_status"] or "",
        "ssl_status": lambda r: r["ssl_status"] or "",
    }
    key_fn = sort_keys.get(sort_by, sort_keys["domain_or_subdomain"])
    serialized.sort(key=key_fn, reverse=(sort_dir == "desc"))

    total = len(serialized)
    start = (page - 1) * per_page
    paged = serialized[start : start + per_page]

    return jsonify(
        {
            "has_active_workbook": True,
            "items": paged,
            "total": total,
            "page": page,
            "per_page": per_page,
            "total_pages": max(1, (total + per_page - 1) // per_page),
            "threshold_days": threshold_days,
            "facets": {
                "organisations": organisations,
                "asset_types": asset_types,
            },
        }
    )


@dashboard_bp.route("/api/assets/<asset_code>", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_asset_detail(asset_code: str):
    if current_app.config.get("DATABASE_BACKEND") == "mysql" and "mysql_pool" in current_app.extensions:
        from app.services.asset_mysql_service import AssetMySQLError, get_asset_detail_mysql
        from app.services.workbook_mysql_service import WorkbookMySQLError, require_active_workbook_mysql

        pool = current_app.extensions["mysql_pool"]
        try:
            wb = require_active_workbook_mysql(pool=pool)
            return jsonify(
                get_asset_detail_mysql(
                    pool=pool,
                    user=current_user,
                    workbook_id=wb["id"],
                    asset_code=asset_code,
                )
            )
        except WorkbookMySQLError as exc:
            return jsonify({"has_active_workbook": False, "error": str(exc)}), exc.status_code
        except AssetMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code

    try:
        wb = require_active_workbook()
    except WorkbookError as exc:
        return _active_workbook_error(exc)

    code = asset_code.strip()
    if not user_can_access_asset(current_user, code):
        return jsonify({"error": "Access denied for this asset."}), 403

    asset = prevent_expired_record_access(
        Asset.query.filter_by(workbook_id=wb.id, asset_id=code), Asset
    ).first()
    if asset is None:
        return jsonify({"error": "Asset not found in the active workbook."}), 404

    payload = _serialize_asset_row(asset)
    renewals = [
        r.to_dict()
        for r in prevent_expired_record_access(
            RenewalEvent.query.filter_by(workbook_id=wb.id, asset_code=asset.asset_id),
            RenewalEvent,
        )
        .order_by(desc(RenewalEvent.effective_renewal_date), desc(RenewalEvent.created_at))
        .limit(10)
        .all()
    ]
    pending = [
        p.to_dict()
        for p in prevent_expired_record_access(
            PendingUpdate.query.filter_by(workbook_id=wb.id, target_asset_code=asset.asset_id),
            PendingUpdate,
        )
        .order_by(desc(PendingUpdate.received_at))
        .limit(10)
        .all()
    ]
    from app.services.custom_field_service import get_custom_field_map_for_assets

    cf_map = get_custom_field_map_for_assets([asset.id], approved_only=True)
    payload["custom_fields"] = cf_map.get(asset.id, {})
    payload["recent_renewals"] = renewals
    payload["recent_pending"] = pending
    return jsonify({"asset": payload})


def _parse_ist_date_bound(raw: str, *, end_of_day: bool = False) -> dt.datetime | None:
    d = _parse_strict_iso_date(raw)
    if d is None:
        return None
    t = dt.time(23, 59, 59, 999999) if end_of_day else dt.time(0, 0, 0)
    return dt.datetime.combine(d, t, tzinfo=IST).astimezone(dt.timezone.utc)


def _enrich_pending_row(p: PendingUpdate, comp: dict[str, Any]) -> dict[str, Any]:
    d = p.to_dict()
    d["organisation"] = p.organisation or (p.asset.organisation if p.asset else None)
    d["hostname_or_domain"] = p.hostname_or_domain or (p.asset.domain_or_subdomain if p.asset else None)
    d["received_at_display"] = to_ist_display(p.received_at)
    d["reviewer_email"] = p.reviewer.email if p.reviewer else None
    d["evidence_reference"] = p.evidence_reference
    d["notes"] = p.notes
    d["comparison"] = comp
    d["current_verified_value"] = comp["current_verified_value"]
    d["snapshot_previous_value"] = comp["snapshot_previous_value"]
    d["proposed_display_value"] = comp["proposed_display_value"]
    d["source_classification"] = comp["source_classification"]
    d["source_label"] = comp["source_label"]
    d["source_badge_class"] = comp["source_badge_class"]
    d["pending_age_hours"] = comp["pending_age_hours"]
    d["pending_age_display"] = comp["pending_age_display"]
    d["is_stale_conflict"] = comp["is_stale_conflict"]
    d["has_conflicting_pending"] = comp["has_conflicting_pending"]
    d["conflicting_update_ids"] = comp["conflicting_update_ids"]
    d["has_conflict"] = comp["has_conflict"]
    d["conflict_reasons"] = comp["conflict_reasons"]
    d["is_blank_incoming"] = comp["is_blank_incoming"]
    d["creates_renewal_event"] = comp["creates_renewal_event"]
    d["requires_human_verification"] = comp["requires_human_verification"]
    d["is_self_approval"] = comp["is_self_approval"]
    d["approval_eligible"] = comp["approval_eligible"]
    d["approval_block_reason"] = comp["approval_block_reason"]
    d["can_cancel"] = comp["can_cancel"]
    d["can_approve"] = comp["approval_eligible"]
    d["can_reject"] = comp["can_reject"]
    d["can_clarify"] = comp["can_clarify"]
    return d


def _load_accessible_assets_map(wb_id: str, asset_codes: set[str]) -> dict[str, Asset]:
    if not asset_codes:
        return {}
    rows = prevent_expired_record_access(
        Asset.query.filter(Asset.workbook_id == wb_id, Asset.asset_id.in_(asset_codes)),
        Asset,
    ).all()
    return {a.asset_id: a for a in rows}


@dashboard_bp.route("/api/pending", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_pending_list():
    if _is_mysql_mode():
        pool = _mysql_pool()
        from app.repositories.asset_access_repository import AssetAccessRepository
        from app.repositories.asset_repository import AssetRepository
        from app.repositories.pending_update_repository import PendingUpdateRepository
        from app.services.authorization_mysql_service import (
            PERM_APPROVE_UPDATES as MYSQL_PERM_APPROVE,
            PERM_SUBMIT_UPDATE as MYSQL_PERM_SUBMIT,
            user_has_all_assets as user_has_all_assets_mysql,
            user_has_permission as user_has_permission_mysql,
        )
        from app.services.workbook_mysql_service import WorkbookMySQLError, require_active_workbook_mysql

        try:
            wb = require_active_workbook_mysql(pool=pool)
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc), "has_active_workbook": False}), exc.status_code

        wb_id = str(wb["id"])
        status_filter = request.args.get("status", "").strip()
        type_filter = request.args.get("update_type", "").upper().strip()
        source_filter = request.args.get("source_channel", "").strip()
        org_filter = request.args.get("organisation", "").strip()
        asset_filter = request.args.get("asset_id", "").strip()
        conflict_filter = request.args.get("has_conflict", "").strip().lower() in ("1", "true", "yes")
        q = _clean_search_query(request.args.get("q"))
        now = utc_now()

        all_assets_flag = user_has_all_assets_mysql(current_user)
        permitted_codes = (
            None
            if all_assets_flag
            else AssetAccessRepository(pool=pool).get_permitted_asset_codes_for_user(int(current_user.id), now=now)
        )
        all_rows = PendingUpdateRepository(pool=pool).list_by_workbook(
            wb_id, permitted_asset_codes=permitted_codes, now=now
        )
        all_codes = {str(r["target_asset_code"]) for r in all_rows if r.get("target_asset_code")}
        assets_list = AssetRepository(pool=pool).list_by_codes(wb_id, all_codes, now=now) if all_codes else []
        assets_by_code = {str(a["asset_id"]): a for a in assets_list}

        can_approve_any = user_has_permission_mysql(current_user, MYSQL_PERM_APPROVE)
        can_submit_any = user_has_permission_mysql(current_user, MYSQL_PERM_SUBMIT)
        open_rows = [r for r in all_rows if r.get("processing_status") in _CMP_OPEN_PENDING_STATUSES]

        comp_map = build_pending_comparison_map(
            all_rows,
            assets_by_code,
            open_rows,
            can_approve_permission=can_approve_any,
            can_submit_permission=can_submit_any,
            accessible_asset_codes=permitted_codes,
            has_all_assets=all_assets_flag,
            actor_user_id=current_user.id,
            actor_email=current_user.email,
            now_utc=now,
        )

        status_counts: dict[str, int] = {}
        conflict_count = 0
        orgs: set[str] = set()
        sources: set[str] = set()
        update_types: set[str] = set()
        asset_facets_map: dict[str, str] = {}
        filtered: list[dict] = []

        for r in all_rows:
            st = str(r.get("processing_status") or "")
            status_counts[st] = status_counts.get(st, 0) + 1
            comp = comp_map.get(r["id"], {})
            if comp.get("has_conflict"):
                conflict_count += 1
            if r.get("organisation"):
                orgs.add(str(r["organisation"]))
            if r.get("source_channel"):
                sources.add(str(r["source_channel"]))
            if r.get("update_type"):
                update_types.add(str(r["update_type"]))
            if r.get("target_asset_code"):
                code_str = str(r["target_asset_code"])
                asset_facets_map[code_str] = str(r.get("hostname_or_domain") or code_str)

            if status_filter and st != status_filter:
                continue
            if type_filter and str(r.get("update_type") or "").upper() != type_filter:
                continue
            if source_filter and str(r.get("source_channel") or "") != source_filter:
                continue
            if org_filter and str(r.get("organisation") or "") != org_filter:
                continue
            if asset_filter and str(r.get("target_asset_code") or "") != asset_filter:
                continue
            if conflict_filter and not comp.get("has_conflict"):
                continue
            if q:
                haystack = " ".join(
                    str(r.get(k) or "")
                    for k in ("update_id", "target_asset_code", "hostname_or_domain", "organisation", "field_name", "proposed_value", "sender_identity")
                ).lower()
                if q.lower() not in haystack:
                    continue
            filtered.append(r)

        page = max(1, int(request.args.get("page", 1) or 1))
        per_page = max(1, min(int(request.args.get("per_page", 25) or 25), 200))
        total = len(filtered)
        total_pages = max(1, (total + per_page - 1) // per_page)
        start = (page - 1) * per_page
        page_rows = filtered[start : start + per_page]
        items = [{**r, "comparison": comp_map.get(r["id"], {})} for r in page_rows]

        return jsonify(
            {
                "has_active_workbook": True,
                "items": items,
                "total": total,
                "page": page,
                "per_page": per_page,
                "total_pages": total_pages,
                "status_counts": status_counts,
                "conflict_count": conflict_count,
                "facets": {
                    "organisations": sorted(orgs),
                    "sources": sorted(sources),
                    "update_types": sorted(update_types),
                    "assets": [
                        {"asset_id": code, "domain_or_subdomain": dom}
                        for code, dom in sorted(asset_facets_map.items())
                    ],
                },
            }
        )

    try:
        wb = require_active_workbook()
    except WorkbookError as exc:
        return _active_workbook_error(exc)

    status_filter = request.args.get("status", "").strip()
    type_filter = request.args.get("update_type", "").upper().strip()
    source_filter = request.args.get("source_channel", "").strip()
    org_filter = request.args.get("organisation", "").strip()
    asset_filter = request.args.get("asset_id", "").strip()
    conflict_filter = request.args.get("has_conflict", "").strip().lower() in ("1", "true", "yes")
    date_from = _parse_ist_date_bound(request.args.get("date_from", ""), end_of_day=False)
    date_to = _parse_ist_date_bound(request.args.get("date_to", ""), end_of_day=True)
    q = _clean_search_query(request.args.get("q"))

    base_pending_query = filter_pending_for_user(
        prevent_expired_record_access(
            PendingUpdate.query.filter_by(workbook_id=wb.id), PendingUpdate
        ),
        current_user,
    )
    all_rows = base_pending_query.order_by(desc(PendingUpdate.received_at)).all()
    all_codes = {r.target_asset_code for r in all_rows if r.target_asset_code}
    assets_by_code = _load_accessible_assets_map(wb.id, all_codes)

    can_approve_any = user_has_permission(current_user, PERM_APPROVE_UPDATES)
    can_submit_any = user_has_permission(current_user, PERM_SUBMIT_UPDATE)
    all_assets_flag = user_has_all_assets(current_user)
    permitted_codes = None if all_assets_flag else get_permitted_asset_codes_for_user(current_user)
    open_rows = [r for r in all_rows if r.processing_status in OPEN_PENDING_STATUSES]

    now = utc_now()
    comp_map = build_pending_comparison_map(
        all_rows,
        assets_by_code,
        open_rows,
        can_approve_permission=can_approve_any,
        can_submit_permission=can_submit_any,
        accessible_asset_codes=permitted_codes,
        has_all_assets=all_assets_flag,
        actor_user_id=current_user.id,
        actor_email=current_user.email,
        now_utc=now,
    )

    status_counts: dict[str, int] = {}
    conflict_count = 0
    orgs: set[str] = set()
    sources: set[str] = set()
    update_types: set[str] = set()
    asset_facets_map: dict[str, str] = {}

    for row in all_rows:
        status_counts[row.processing_status] = status_counts.get(row.processing_status, 0) + 1
        c = comp_map.get(row.id)
        if c and c.get("has_conflict"):
            conflict_count += 1
        live_asset = assets_by_code.get(row.target_asset_code)
        org_val = (row.organisation or (live_asset.organisation if live_asset else "") or "").strip()
        if org_val:
            orgs.add(org_val)
        if (row.source_channel or "").strip():
            sources.add(row.source_channel.strip())
        if (row.update_type or "").strip():
            update_types.add(row.update_type.strip().upper())
        if row.target_asset_code:
            domain_lbl = (row.hostname_or_domain or (live_asset.domain_or_subdomain if live_asset else "") or "").strip()
            asset_facets_map[row.target_asset_code] = domain_lbl

    q_lower = q.lower() if q else ""
    filtered_rows: list[PendingUpdate] = []
    for row in all_rows:
        if status_filter and row.processing_status != status_filter:
            continue
        if type_filter and (row.update_type or "").upper() != type_filter:
            continue
        if source_filter and (row.source_channel or "").strip().lower() != source_filter.lower():
            continue
        live_asset = assets_by_code.get(row.target_asset_code)
        row_org = (row.organisation or (live_asset.organisation if live_asset else "") or "").strip()
        if org_filter and row_org.lower() != org_filter.lower():
            continue
        if asset_filter and (row.target_asset_code or "").lower() != asset_filter.lower():
            continue
        if conflict_filter and not comp_map[row.id]["has_conflict"]:
            continue
        rec_utc = ensure_utc(row.received_at)
        if date_from and (rec_utc is None or rec_utc < date_from):
            continue
        if date_to and (rec_utc is None or rec_utc > date_to):
            continue
        if q_lower:
            hay = " ".join(
                [
                    row.update_id or "",
                    row.target_asset_code or "",
                    row.hostname_or_domain or (live_asset.domain_or_subdomain if live_asset else "") or "",
                    row.sender_identity or "",
                    row.field_name or "",
                    row_org,
                    row.source_channel or "",
                    row.proposed_value or "",
                ]
            ).lower()
            if q_lower not in hay:
                continue
        filtered_rows.append(row)

    page = _safe_int_param("page", 1, 1, 1000)
    per_page = _safe_int_param("per_page", 25, 1, 100)
    total = len(filtered_rows)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    start_idx = (page - 1) * per_page
    page_rows = filtered_rows[start_idx : start_idx + per_page]

    items = [_enrich_pending_row(p, comp_map[p.id]) for p in page_rows]

    return jsonify(
        {
            "has_active_workbook": True,
            "items": items,
            "total": total,
            "page": page,
            "per_page": per_page,
            "total_pages": total_pages,
            "status_counts": status_counts,
            "conflict_count": conflict_count,
            "facets": {
                "organisations": sorted(orgs),
                "sources": sorted(sources),
                "update_types": sorted(update_types),
                "assets": [
                    {"asset_id": code, "domain_or_subdomain": dom}
                    for code, dom in sorted(asset_facets_map.items())
                ],
            },
        }
    )


@dashboard_bp.route("/api/pending/<int:pending_id>", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_pending_detail(pending_id: int):
    if _is_mysql_mode():
        pool = _mysql_pool()
        from app.repositories.asset_access_repository import AssetAccessRepository
        from app.repositories.asset_repository import AssetRepository
        from app.repositories.pending_update_repository import PendingUpdateRepository
        from app.services.authorization_mysql_service import (
            PERM_APPROVE_UPDATES as MYSQL_PERM_APPROVE,
            PERM_SUBMIT_UPDATE as MYSQL_PERM_SUBMIT,
            user_has_all_assets as user_has_all_assets_mysql,
            user_has_permission as user_has_permission_mysql,
        )
        from app.services.workbook_mysql_service import WorkbookMySQLError, require_active_workbook_mysql

        try:
            wb = require_active_workbook_mysql(pool=pool)
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc), "has_active_workbook": False}), exc.status_code

        wb_id = str(wb["id"])
        now = utc_now()
        pending_repo = PendingUpdateRepository(pool=pool)
        pending = pending_repo.find_by_id(pending_id, workbook_id=wb_id, now=now)
        if pending is None:
            return jsonify({"error": "Pending update not found in the active workbook."}), 404

        if not user_has_all_assets_mysql(current_user):
            if not AssetAccessRepository(pool=pool).user_has_asset_access(
                int(current_user.id), str(pending["target_asset_code"]), now=now
            ):
                return jsonify({"error": "You do not have access to this asset."}), 403

        asset_repo = AssetRepository(pool=pool)
        asset = None
        if pending.get("asset_id") is not None:
            asset = asset_repo.find_by_id(int(pending["asset_id"]), workbook_id=wb_id, now=now)
        if asset is None and pending.get("target_asset_code"):
            asset = asset_repo.find_by_code(wb_id, str(pending["target_asset_code"]), now=now)

        open_siblings = [
            sib
            for sib in pending_repo.list_open_for_workbook(wb_id, now=now)
            if str(sib.get("target_asset_code") or "") == str(pending.get("target_asset_code") or "")
        ]
        comp = compare_field_change(
            asset,
            pending,
            open_siblings,
            can_approve_permission=user_has_permission_mysql(current_user, MYSQL_PERM_APPROVE),
            can_submit_permission=user_has_permission_mysql(current_user, MYSQL_PERM_SUBMIT),
            has_asset_access=True,
            actor_user_id=current_user.id,
            actor_email=current_user.email,
            now_utc=now,
        )
        return jsonify(
            {
                "pending": {**pending, "comparison": comp},
                "comparison": comp,
                "competing_updates": comp.get("competing_updates", []),
            }
        )

    try:
        wb = require_active_workbook()
    except WorkbookError as exc:
        return _active_workbook_error(exc)

    pending = prevent_expired_record_access(
        PendingUpdate.query.filter_by(id=pending_id, workbook_id=wb.id), PendingUpdate
    ).first()
    if pending is None:
        return jsonify({"error": "Pending update not found in the active workbook."}), 404

    if not user_can_access_asset(current_user, pending.target_asset_code):
        return jsonify({"error": "You do not have access to this asset."}), 403

    asset = None
    if pending.asset_id is not None:
        asset = prevent_expired_record_access(
            Asset.query.filter_by(id=pending.asset_id, workbook_id=wb.id), Asset
        ).first()
    if asset is None and pending.target_asset_code:
        asset = prevent_expired_record_access(
            Asset.query.filter_by(asset_id=pending.target_asset_code, workbook_id=wb.id), Asset
        ).first()

    open_siblings = prevent_expired_record_access(
        PendingUpdate.query.filter(
            PendingUpdate.workbook_id == wb.id,
            PendingUpdate.target_asset_code == pending.target_asset_code,
            PendingUpdate.processing_status.in_(tuple(OPEN_PENDING_STATUSES)),
        ),
        PendingUpdate,
    ).all()

    comp = compare_field_change(
        asset,
        pending,
        open_siblings,
        can_approve_permission=user_has_permission(current_user, PERM_APPROVE_UPDATES),
        can_submit_permission=user_has_permission(current_user, PERM_SUBMIT_UPDATE),
        has_asset_access=True,
        actor_user_id=current_user.id,
        actor_email=current_user.email,
        now_utc=utc_now(),
    )
    enriched = _enrich_pending_row(pending, comp)
    if pending.source_channel == "SSL_READER" and isinstance(pending.extra_fields_json, dict):
        enriched["observed_metadata"] = {
            k: pending.extra_fields_json.get(k)
            for k in (
                "observed_issuer",
                "observed_subject",
                "observed_serial_number",
                "observed_fingerprint",
                "observed_san_names",
                "hostname_coverage_status",
                "verification_result",
            )
            if pending.extra_fields_json.get(k) is not None
        }

    return jsonify(
        {
            "pending": enriched,
            "comparison": comp,
            "competing_updates": comp["competing_updates"],
        }
    )


def _is_self_approval_pending(pending: PendingUpdate, user) -> bool:
    return _cmp_is_self_approval(pending, getattr(user, "id", None), getattr(user, "email", None))


def _cap_retention_to_parents(retention_meta: dict, *parents) -> dict:
    capped = ensure_utc(retention_meta["expires_at"])
    for parent in parents:
        p_exp = ensure_utc(getattr(parent, "expires_at", None))
        if p_exp is not None and (capped is None or p_exp < capped):
            capped = p_exp
    return {**retention_meta, "expires_at": capped}


def _apply_pending_field_to_asset(asset: Asset, pending: PendingUpdate, workbook=None) -> tuple[bool, str | None]:
    """Apply a verified update strictly to its targeted field without overwriting immutable history.

    Returns (created_renewal_event, error_message).
    """
    upd_type = (pending.update_type or "").upper().strip()
    field_norm = re.sub(r"[\s\-_/]+", "_", (pending.field_name or "").lower().strip())
    retention_meta = _cap_retention_to_parents(stamp_retention_fields(), workbook, asset, pending)
    default_eff_date = (pending.received_at or utc_now()).date()

    # Enforce strict update-type field allowlist & cross-type isolation
    _, field_allowed, field_err = resolve_target_asset_field(upd_type, pending.field_name)
    if not field_allowed:
        return False, field_err or f"Unrecognized {upd_type} field '{pending.field_name}'. No asset value was modified."

    if upd_type == "DOMAIN":
        prev_expiry = asset.domain_expiry_date
        prev_start = asset.latest_domain_renewal_start_date or asset.domain_purchase_date
        new_expiry = pending.parsed_expiry_date or _parse_strict_iso_date(pending.proposed_value)
        new_start = pending.parsed_renewal_start_date

        if "purchase" in field_norm or "original" in field_norm:
            if asset.original_domain_purchase_date is not None:
                return False, "original_domain_purchase_date is immutable and cannot be overwritten."
            candidate = _parse_strict_iso_date(pending.proposed_value) or new_start
            if candidate is None:
                return False, "A valid YYYY-MM-DD date is required."
            asset.original_domain_purchase_date = candidate
            if asset.domain_purchase_date is None:
                asset.domain_purchase_date = candidate
        elif "registrar" in field_norm:
            if not (pending.proposed_value or "").strip():
                return False, "Proposed registrar value is empty."
            asset.domain_registrar = pending.proposed_value.strip()[:200]
        elif "dns" in field_norm:
            if not (pending.proposed_value or "").strip():
                return False, "Proposed DNS provider value is empty."
            asset.dns_provider = pending.proposed_value.strip()[:200]
        elif "auto_renew" in field_norm:
            asset.domain_auto_renew = (pending.proposed_value or "").strip()[:32]
        elif "progress" in field_norm:
            asset.domain_renewal_in_progress = (pending.proposed_value or "").strip().lower() in (
                "yes",
                "true",
                "1",
                "in progress",
                "renewal progress",
            )
            if new_start:
                asset.latest_domain_renewal_start_date = new_start
        elif not field_norm or any(tok in field_norm for tok in ("expiry", "renew", "start", "date")):
            # Domain renewal / expiry update (strictly separate from SSL)
            if new_expiry is None and new_start is None:
                return False, "Domain renewal approval requires a valid YYYY-MM-DD expiry or start date."
            if new_start is not None:
                asset.latest_domain_renewal_start_date = new_start
            if new_expiry is not None:
                expiry_changed = prev_expiry != new_expiry
                asset.domain_expiry_date = new_expiry
                asset.domain_renewal_in_progress = False
                asset.domain_verification_status = "Verified"
                from app.services.monitoring_service import cancel_old_cycle_reminders

                cancel_old_cycle_reminders(asset.id, "DOMAIN", new_expiry)

                if expiry_changed or new_start is not None:
                    eff_date = new_start or default_eff_date
                    dup = RenewalEvent.query.filter_by(
                        workbook_id=asset.workbook_id,
                        asset_code=asset.asset_id,
                        renewal_type=RenewalType.DOMAIN.value,
                        effective_renewal_date=eff_date,
                        new_expiry_date=new_expiry,
                    ).first()
                    if dup is None:
                        db.session.add(
                            RenewalEvent(
                                event_id=f"RNW-{uuid.uuid4().hex[:8].upper()}",
                                workbook_id=asset.workbook_id,
                                asset_id=asset.id,
                                asset_code=asset.asset_id,
                                organisation=asset.organisation,
                                hostname_or_root_domain=asset.domain_or_subdomain,
                                asset_type=asset.asset_type,
                                renewal_type=RenewalType.DOMAIN.value,
                                previous_issue_or_start_date=prev_start,
                                previous_expiry_date=prev_expiry,
                                new_issue_or_start_date=new_start,
                                new_expiry_date=new_expiry,
                                effective_renewal_date=eff_date,
                                source_channel=pending.source_channel,
                                authorised_sender=pending.sender_identity,
                                verification_method="ADMIN_MANUAL_APPROVAL",
                                confirmation_status="CONFIRMED",
                                provider=asset.domain_registrar,
                                notes=f"Approved from {pending.update_id}",
                                **retention_meta,
                            )
                        )
                        return True, None
        else:
            return False, f"Unrecognized domain field '{pending.field_name}'. No asset value was modified."
        refresh_asset_status_fields(asset)
        return False, None

    if upd_type == "SSL":
        prev_expiry = asset.ssl_expiry_date
        prev_issue = asset.ssl_issue_date
        new_expiry = pending.parsed_expiry_date or _parse_strict_iso_date(pending.proposed_value)
        new_issue = pending.parsed_renewal_start_date

        if "provider" in field_norm:
            if not (pending.proposed_value or "").strip():
                return False, "Proposed SSL provider value is empty."
            asset.ssl_provider = pending.proposed_value.strip()[:200]
        elif "issuer" in field_norm:
            if not (pending.proposed_value or "").strip():
                return False, "Proposed SSL issuer value is empty."
            asset.ssl_issuer = pending.proposed_value.strip()[:255]
        elif "hostname" in field_norm:
            if not (pending.proposed_value or "").strip():
                return False, "Proposed SSL hostname value is empty."
            asset.ssl_hostname = pending.proposed_value.strip()[:255]
        elif "type" in field_norm:
            asset.ssl_type = (pending.proposed_value or "").strip()[:100]
        elif "auto_renew" in field_norm:
            asset.ssl_auto_renew = (pending.proposed_value or "").strip()[:32]
        elif "progress" in field_norm:
            asset.ssl_renewal_in_progress = (pending.proposed_value or "").strip().lower() in (
                "yes",
                "true",
                "1",
                "in progress",
                "renewal progress",
            )
        elif not field_norm or any(tok in field_norm for tok in ("expiry", "renew", "issue", "date")):
            # SSL renewal / expiry update (strictly separate from Domain)
            if new_expiry is None and new_issue is None:
                return False, "SSL renewal approval requires a valid YYYY-MM-DD expiry or issue date."
            if new_issue is not None:
                asset.ssl_issue_date = new_issue
            if new_expiry is not None:
                expiry_changed = prev_expiry != new_expiry
                asset.ssl_expiry_date = new_expiry
                asset.ssl_renewal_in_progress = False
                asset.ssl_verification_status = "Verified"
                from app.services.monitoring_service import cancel_old_cycle_reminders

                cancel_old_cycle_reminders(asset.id, "SSL", new_expiry)

                # Apply allowlisted observed SSL metadata from SSL_READER when approving
                extra = pending.extra_fields_json or {}
                if pending.source_channel == "SSL_READER" and isinstance(extra, dict):
                    if extra.get("observed_issuer"):
                        asset.ssl_issuer = str(extra["observed_issuer"]).strip()[:255]
                    if extra.get("observed_subject"):
                        asset.ssl_subject = str(extra["observed_subject"]).strip()[:255]
                    if extra.get("observed_serial_number"):
                        asset.ssl_serial_number = str(extra["observed_serial_number"]).strip()[:200]
                    if extra.get("observed_fingerprint"):
                        asset.ssl_fingerprint = str(extra["observed_fingerprint"]).strip()[:255]
                    sans = extra.get("observed_san_names")
                    if isinstance(sans, list) and sans:
                        asset.ssl_san_names = ", ".join(str(s).strip() for s in sans[:50] if str(s).strip())
                    elif isinstance(sans, str) and sans.strip():
                        asset.ssl_san_names = sans.strip()[:2000]

                if expiry_changed or new_issue is not None:
                    eff_date = new_issue or default_eff_date
                    dup = RenewalEvent.query.filter_by(
                        workbook_id=asset.workbook_id,
                        asset_code=asset.asset_id,
                        renewal_type=RenewalType.SSL.value,
                        effective_renewal_date=eff_date,
                        new_expiry_date=new_expiry,
                    ).first()
                    if dup is None:
                        db.session.add(
                            RenewalEvent(
                                event_id=f"RNW-{uuid.uuid4().hex[:8].upper()}",
                                workbook_id=asset.workbook_id,
                                asset_id=asset.id,
                                asset_code=asset.asset_id,
                                organisation=asset.organisation,
                                hostname_or_root_domain=asset.domain_or_subdomain,
                                asset_type=asset.asset_type,
                                renewal_type=RenewalType.SSL.value,
                                previous_issue_or_start_date=prev_issue,
                                previous_expiry_date=prev_expiry,
                                new_issue_or_start_date=new_issue,
                                new_expiry_date=new_expiry,
                                effective_renewal_date=eff_date,
                                source_channel=pending.source_channel,
                                authorised_sender=pending.sender_identity,
                                verification_method="ADMIN_MANUAL_APPROVAL",
                                confirmation_status="CONFIRMED",
                                provider=asset.ssl_provider,
                                notes=f"Approved from {pending.update_id}",
                                **retention_meta,
                            )
                        )
                        return True, None
        else:
            return False, f"Unrecognized SSL field '{pending.field_name}'. No asset value was modified."
        refresh_asset_status_fields(asset)
        return False, None

    if upd_type == "WEBSITE":
        if "url" in field_norm:
            asset.website_url = (pending.proposed_value or "").strip()[:500]
        elif "status" in field_norm:
            asset.website_status = (pending.proposed_value or "").strip()[:64]
        elif "hosting" in field_norm:
            asset.hosting_provider = (pending.proposed_value or "").strip()[:200]
        elif "system" in field_norm:
            asset.website_system = (pending.proposed_value or "").strip()[:255]
        else:
            note_val = f"{pending.field_name or 'Update'}: {(pending.proposed_value or '').strip()[:500]}"
            asset.notes = (f"{asset.notes}\n{note_val}" if asset.notes else note_val).strip()[:2000]
        return False, None

    # IDENTITY / OTHER: record confirmation without altering expiry or purchase history
    if "organisation" in field_norm and (pending.proposed_value or "").strip():
        asset.organisation = pending.proposed_value.strip()[:255]
    elif (pending.proposed_value or "").strip():
        note_val = f"[{pending.update_id}] {pending.field_name or upd_type}: {pending.proposed_value.strip()[:500]}"
        asset.notes = (f"{asset.notes}\n{note_val}" if asset.notes else note_val).strip()[:2000]
    return False, None


@dashboard_bp.route("/api/pending/<int:pending_id>/action", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_pending_action(pending_id: int):
    if _is_mysql_mode():
        pool = _mysql_pool()
        from app.services.audit_mysql_service import build_audit_callback
        from app.services.authorization_mysql_service import (
            PERM_APPROVE_UPDATES as MYSQL_PERM_APPROVE,
            user_has_permission as user_has_permission_mysql,
        )
        from app.services.pending_verification_mysql_service import (
            PendingVerificationError,
            apply_pending_action_mysql,
        )
        from app.services.workbook_mysql_service import WorkbookMySQLError, require_active_workbook_mysql

        try:
            wb = require_active_workbook_mysql(pool=pool)
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc), "has_active_workbook": False}), exc.status_code

        payload, json_err = _get_json_dict()
        if json_err:
            return jsonify({"error": json_err}), 400

        action = str(payload.get("action", "")).upper().strip()
        reason = str(payload.get("reason", "")).strip()
        expected_version = payload.get("expected_version")
        try:
            result = apply_pending_action_mysql(
                pool=pool,
                user=current_user,
                workbook_id=str(wb["id"]),
                pending_id=pending_id,
                action=action,
                reason=reason,
                expected_version=int(expected_version) if expected_version is not None else None,
                can_approve_permission=user_has_permission_mysql(current_user, MYSQL_PERM_APPROVE),
                audit_callback=build_audit_callback(pool),
            )
            return jsonify(result)
        except PendingVerificationError as exc:
            body = {"error": str(exc)}
            if exc.code:
                body["code"] = exc.code
            return jsonify(body), exc.status_code

    try:
        wb = require_active_workbook()
    except WorkbookError as exc:
        return _active_workbook_error(exc)

    payload, json_err = _get_json_dict()
    if json_err:
        return jsonify({"error": json_err}), 400

    action = str(payload.get("action", "")).upper().strip()
    reason = str(payload.get("reason", "")).strip()
    if action not in ("APPROVE", "REJECT", "CLARIFY", "CANCEL"):
        return jsonify({"error": "Invalid action. Expected APPROVE, REJECT, CLARIFY, or CANCEL."}), 400

    if action == "CANCEL":
        try:
            return jsonify(cancel_domain_renewal(current_user, pending_id, reason))
        except DomainRenewalError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), exc.status_code

    if not user_has_permission(current_user, PERM_APPROVE_UPDATES):
        return jsonify({"error": "Forbidden: only authorised reviewers can approve, reject, or request clarification."}), 403

    if action == "REJECT" and not reason:
        return jsonify({"error": "A rejection reason is required."}), 400

    now = utc_now()
    terminal_statuses = tuple(TERMINAL_PENDING_STATUSES)

    pending = prevent_expired_record_access(
        PendingUpdate.query.filter_by(id=pending_id, workbook_id=wb.id), PendingUpdate
    ).first()
    if pending is None:
        return jsonify({"error": "Pending update not found in the active workbook."}), 404

    if not user_can_access_asset(current_user, pending.target_asset_code):
        return jsonify({"error": "You do not have access to this asset."}), 403

    if pending.processing_status in terminal_statuses:
        return jsonify({"error": f"Update is already finalized ({pending.processing_status})."}), 409

    # Delegate DOMAIN expiry/renewal approvals and rejections to the canonical Prompt 7 service
    field_norm = re.sub(r"[\s\-_/]+", "_", (pending.field_name or "").lower().strip())
    is_domain_renewal = (pending.update_type or "").upper().strip() == "DOMAIN" and (
        not field_norm or field_norm == "domain_expiry_date"
    )
    if is_domain_renewal and action == "APPROVE":
        try:
            return jsonify(approve_domain_renewal(current_user, pending_id, allow_legacy_open=True))
        except DomainRenewalError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), exc.status_code
    if is_domain_renewal and action == "REJECT":
        try:
            return jsonify(reject_domain_renewal(current_user, pending_id, reason, allow_legacy_open=True))
        except DomainRenewalError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), exc.status_code

    # Enforce self-approval prevention on SSL and generic pending approvals as well
    if action == "APPROVE" and _is_self_approval_pending(pending, current_user):
        record_audit_event(
            current_user.email,
            "PENDING_APPROVAL_DENIED",
            "pending_update",
            pending.update_id,
            "DENIED",
            "Self-approval blocked: reviewer matches submitter.",
            actor_id=current_user.id,
        )
        db.session.commit()
        return jsonify(
            {
                "error": "You cannot approve your own pending update. Another authorised reviewer must approve it.",
                "code": "SELF_APPROVAL_FORBIDDEN",
            }
        ), 403

    # Atomic conditional status transition prevents concurrent double-approve / double-reject
    target_status = (
        PendingStatus.NEEDS_CLARIFICATION.value
        if action == "CLARIFY"
        else PendingStatus.REJECTED.value
        if action == "REJECT"
        else PendingStatus.APPLIED.value
    )
    update_values: dict[str, Any] = {
        "processing_status": target_status,
        "reviewer_id": current_user.id,
    }
    if action == "REJECT":
        update_values["rejection_reason"] = reason[:1000]
        update_values["confirmation_timestamp"] = now
    elif action == "APPROVE":
        update_values["confirmation_timestamp"] = now
    elif action == "CLARIFY" and reason:
        combined_notes = f"{pending.notes}\n{reason}" if pending.notes else reason
        update_values["notes"] = combined_notes.strip()[:2000]

    try:
        claimed = (
            PendingUpdate.query.filter(
                PendingUpdate.id == pending_id,
                PendingUpdate.workbook_id == wb.id,
                PendingUpdate.processing_status.notin_(terminal_statuses),
                PendingUpdate.expires_at > now,
                PendingUpdate.retention_status == "ACTIVE",
                PendingUpdate.scheduled_deletion_status != "DELETED",
            ).update(update_values, synchronize_session=False)
        )
        if claimed != 1:
            db.session.rollback()
            return jsonify({"error": "Update is already finalized or no longer available."}), 409

        # Refresh ORM object so serialized response matches claimed DB state
        db.session.expire(pending)
        pending = db.session.get(PendingUpdate, pending_id)

        if action == "CLARIFY":
            record_audit_event(
                current_user.email,
                "PENDING_CLARIFICATION_REQUESTED",
                "pending_update",
                pending.update_id,
                "SUCCESS",
                (reason or f"Marked {pending.update_id} for clarification")[:300],
                actor_id=current_user.id,
            )
            db.session.commit()
            return jsonify({"pending": pending.to_dict(), "message": "Marked as needing clarification."})

        if action == "REJECT":
            record_audit_event(
                current_user.email,
                "PENDING_REJECTED",
                "pending_update",
                pending.update_id,
                "SUCCESS",
                reason[:300],
                actor_id=current_user.id,
            )
            db.session.commit()
            return jsonify({"pending": pending.to_dict(), "message": "Pending update rejected."})

        # APPROVE: resolve target asset strictly within active workbook
        asset = None
        if pending.asset_id is not None:
            asset = prevent_expired_record_access(
                Asset.query.filter_by(id=pending.asset_id, workbook_id=wb.id), Asset
            ).first()
        if asset is None and pending.target_asset_code:
            asset = prevent_expired_record_access(
                Asset.query.filter_by(asset_id=pending.target_asset_code, workbook_id=wb.id), Asset
            ).first()
        if asset is None:
            db.session.rollback()
            return jsonify({"error": "Target asset could not be matched in the active workbook."}), 404

        # Unified comparison & stale-snapshot / blank-value / allowlist protection
        _, field_allowed, field_err = resolve_target_asset_field(pending.update_type or "OTHER", pending.field_name)
        if not field_allowed:
            db.session.rollback()
            return jsonify({"error": field_err or "Field is not permitted for this update type.", "code": "FIELD_NOT_ALLOWED"}), 400

        pre_comp = compare_field_change(
            asset,
            pending,
            [],
            can_approve_permission=True,
            has_asset_access=True,
            actor_user_id=current_user.id,
            actor_email=current_user.email,
            now_utc=now,
        )
        if pre_comp["is_blank_incoming"]:
            db.session.rollback()
            return jsonify(
                {
                    "error": "Incoming proposed value is blank; verified current record value was preserved.",
                    "code": "BLANK_INCOMING_VALUE",
                }
            ), 400

        # Stale SSL expiry conflict protection before applying SSL expiry approvals
        if (
            (pending.update_type or "").upper().strip() == "SSL"
            and (not field_norm or field_norm == "ssl_expiry_date")
        ):
            recorded_prev_date = pending.previous_expiry_date
            if recorded_prev_date is None and isinstance(pending.previous_value, str):
                recorded_prev_date = _parse_strict_iso_date(pending.previous_value)
            prev_was_empty = (
                pending.previous_expiry_date is None
                and (pending.previous_value or "").strip().lower() in ("not recorded", "unknown")
            )
            if recorded_prev_date is not None and asset.ssl_expiry_date != recorded_prev_date:
                db.session.rollback()
                return jsonify(
                    {
                        "error": (
                            f"Conflict: current verified SSL expiry ({asset.ssl_expiry_date.isoformat() if asset.ssl_expiry_date else 'Unknown'}) "
                            f"no longer matches submission snapshot ({recorded_prev_date.isoformat()})."
                        ),
                        "code": "STALE_SSL_EXPIRY_CONFLICT",
                    }
                ), 409
            if prev_was_empty and asset.ssl_expiry_date is not None:
                db.session.rollback()
                return jsonify(
                    {
                        "error": (
                            f"Conflict: current verified SSL expiry ({asset.ssl_expiry_date.isoformat()}) "
                            "was updated after this observation was queued."
                        ),
                        "code": "STALE_SSL_EXPIRY_CONFLICT",
                    }
                ), 409
        elif pre_comp["is_stale_conflict"] and not pre_comp["is_immutable_field"]:
            db.session.rollback()
            return jsonify(
                {
                    "error": pre_comp["stale_conflict_reason"] or "Conflict with current verified record.",
                    "code": "STALE_SNAPSHOT_CONFLICT",
                }
            ), 409

        created_event, err = _apply_pending_field_to_asset(asset, pending, workbook=wb)
        if err:
            db.session.rollback()
            return jsonify({"error": err}), 400

        refresh_asset_status_fields(asset)
        pending.asset_id = asset.id
        record_audit_event(
            current_user.email,
            "PENDING_APPROVED_APPLIED",
            "pending_update",
            pending.update_id,
            "SUCCESS",
            f"Applied {pending.update_type} update to {asset.asset_id}"
            + (" and logged renewal event" if created_event else ""),
            actor_id=current_user.id,
        )
        db.session.commit()
        return jsonify(
            {
                "pending": pending.to_dict(),
                "created_renewal_event": created_event,
                "message": "Update verified and applied to the active asset record.",
            }
        )
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "Duplicate renewal event or concurrent conflict prevented. No changes were saved."}), 409
    except Exception:
        db.session.rollback()
        return jsonify({"error": "Database transaction failed and was rolled back safely."}), 500


@dashboard_bp.route("/api/renewals", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_renewals():
    if _is_mysql_mode():
        from app.services.dashboard_mysql_service import get_renewals_payload_mysql

        data = get_renewals_payload_mysql(
            pool=_mysql_pool(),
            user=current_user,
            renewal_type=request.args.get("renewal_type", "").upper().strip(),
            q=_clean_search_query(request.args.get("q")),
            sort_dir=request.args.get("dir", "desc").strip().lower(),
            page=_safe_int_param("page", 1, 1, 1000),
            per_page=_safe_int_param("per_page", 25, 1, 100),
        )
        if not data.get("has_active_workbook", False):
            return jsonify(data), 423
        return jsonify(data)

    try:
        wb = require_active_workbook()
    except WorkbookError as exc:
        return _active_workbook_error(exc)

    renewal_type = request.args.get("renewal_type", "").upper().strip()
    q = _clean_search_query(request.args.get("q"))
    sort_dir = request.args.get("dir", "desc").strip().lower()

    base_renewal_query = filter_renewals_for_user(
        prevent_expired_record_access(
            RenewalEvent.query.filter_by(workbook_id=wb.id), RenewalEvent
        ),
        current_user,
    )
    query = base_renewal_query
    if renewal_type in (RenewalType.DOMAIN.value, RenewalType.SSL.value):
        query = query.filter(RenewalEvent.renewal_type == renewal_type)
    if q:
        pattern = f"%{_escape_like(q)}%"
        query = query.filter(
            or_(
                RenewalEvent.event_id.ilike(pattern, escape="\\"),
                RenewalEvent.asset_code.ilike(pattern, escape="\\"),
                RenewalEvent.organisation.ilike(pattern, escape="\\"),
                RenewalEvent.hostname_or_root_domain.ilike(pattern, escape="\\"),
                RenewalEvent.provider.ilike(pattern, escape="\\"),
                RenewalEvent.authorised_sender.ilike(pattern, escape="\\"),
            )
        )

    order_fn = asc if sort_dir == "asc" else desc
    page = _safe_int_param("page", 1, 1, 1000)
    per_page = _safe_int_param("per_page", 25, 1, 100)
    total = query.count()
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    rows = (
        query.order_by(order_fn(RenewalEvent.effective_renewal_date), order_fn(RenewalEvent.created_at))
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    items = []
    for ev in rows:
        d = ev.to_dict()
        d["organisation"] = ev.organisation or (ev.asset.organisation if ev.asset else None)
        d["hostname_or_root_domain"] = ev.hostname_or_root_domain or (
            ev.asset.domain_or_subdomain if ev.asset else None
        )
        d["asset_type"] = ev.asset_type
        d["previous_issue_or_start_date"] = (
            ev.previous_issue_or_start_date.isoformat() if ev.previous_issue_or_start_date else None
        )
        d["new_issue_or_start_date"] = (
            ev.new_issue_or_start_date.isoformat() if ev.new_issue_or_start_date else None
        )
        d["source_channel"] = ev.source_channel
        d["authorised_sender"] = ev.authorised_sender
        d["verification_method"] = ev.verification_method
        d["provider"] = ev.provider
        d["currency"] = ev.currency
        d["invoice_reference"] = ev.invoice_reference
        d["notes"] = ev.notes
        items.append(d)

    all_wb_renewals = base_renewal_query
    return jsonify(
        {
            "has_active_workbook": True,
            "items": items,
            "total": total,
            "page": page,
            "per_page": per_page,
            "total_pages": total_pages,
            "counts": {
                "all": all_wb_renewals.count(),
                "domain": all_wb_renewals.filter_by(renewal_type=RenewalType.DOMAIN.value).count(),
                "ssl": all_wb_renewals.filter_by(renewal_type=RenewalType.SSL.value).count(),
            },
            "retention_days": 10,
        }
    )


@dashboard_bp.route("/api/domains", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_domains():
    if _is_mysql_mode():
        from app.services.dashboard_mysql_service import get_domains_payload_mysql

        data = get_domains_payload_mysql(
            pool=_mysql_pool(),
            config=current_app.config,
            user=current_user,
            status_filter=request.args.get("status", "").strip(),
            q=_clean_search_query(request.args.get("q")),
        )
        if not data.get("has_active_workbook", False):
            return jsonify(data), 423
        return jsonify(data)

    try:
        wb = require_active_workbook()
    except WorkbookError as exc:
        return _active_workbook_error(exc)

    status_filter = request.args.get("status", "").strip()
    q = _clean_search_query(request.args.get("q"))
    threshold_days = get_configured_threshold_days()

    query = filter_assets_for_user(
        prevent_expired_record_access(Asset.query.filter_by(workbook_id=wb.id), Asset),
        current_user,
    )
    if q:
        pattern = f"%{_escape_like(q)}%"
        query = query.filter(
            or_(
                Asset.asset_id.ilike(pattern, escape="\\"),
                Asset.domain_or_subdomain.ilike(pattern, escape="\\"),
                Asset.organisation.ilike(pattern, escape="\\"),
                Asset.domain_registrar.ilike(pattern, escape="\\"),
                Asset.dns_provider.ilike(pattern, escape="\\"),
            )
        )

    counts = _empty_status_counts()
    items = []
    for asset in query.all():
        computed = compute_asset_statuses(asset, threshold_days=threshold_days)
        dom = computed["domain"]
        counts[dom["status"]] = counts.get(dom["status"], 0) + 1
        if status_filter and dom["status"] != status_filter:
            continue
        items.append(
            {
                "asset_id": asset.asset_id,
                "organisation": asset.organisation,
                "domain_or_subdomain": asset.domain_or_subdomain,
                "asset_type": asset.asset_type,
                "is_subdomain": bool(asset.parent_domain_id or "subdomain" in (asset.asset_type or "").lower()),
                "parent_domain_code": asset.parent_domain.asset_id if asset.parent_domain else None,
                "parent_domain_name": asset.parent_domain.domain_or_subdomain if asset.parent_domain else None,
                "domain_registrar": asset.domain_registrar,
                "dns_provider": asset.dns_provider,
                "original_domain_purchase_date": asset.original_domain_purchase_date.isoformat()
                if asset.original_domain_purchase_date
                else None,
                "latest_domain_renewal_start_date": asset.latest_domain_renewal_start_date.isoformat()
                if asset.latest_domain_renewal_start_date
                else None,
                "domain_expiry_date": dom["expiry_date"],
                "domain_renewal_cost": float(asset.domain_renewal_cost)
                if asset.domain_renewal_cost is not None
                else None,
                "domain_currency": asset.domain_currency,
                "domain_renewal_in_progress": bool(asset.domain_renewal_in_progress),
                "days_remaining": dom["days_remaining"],
                "status": dom["status"],
                "urgency_warning": dom["urgency_warning"],
                "urgency_label": dom["urgency_label"],
                "domain_auto_renew": asset.domain_auto_renew,
                "domain_verification_status": asset.domain_verification_status or "Unverified",
            }
        )

    items.sort(key=lambda r: (r["days_remaining"] is None, r["days_remaining"] if r["days_remaining"] is not None else 0))
    return jsonify(
        {
            "has_active_workbook": True,
            "can_submit": user_has_permission(current_user, PERM_SUBMIT_UPDATE),
            "can_approve": user_has_permission(current_user, PERM_APPROVE_UPDATES),
            "items": items,
            "counts": counts,
            "threshold_days": threshold_days,
        }
    )


@dashboard_bp.route("/api/ssl", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_ssl():
    filters = {
        "q": _clean_search_query(request.args.get("q")),
        "organisation": request.args.get("organisation", "").strip(),
        "status": request.args.get("status", "").strip(),
        "inspection_result": request.args.get("inspection_result", "").strip(),
        "expiring": request.args.get("expiring", "").strip(),
        "failed": request.args.get("failed", "").strip(),
    }
    if _is_mysql_mode():
        from app.services.dashboard_mysql_service import get_ssl_payload_mysql

        data = get_ssl_payload_mysql(
            pool=_mysql_pool(),
            config=current_app.config,
            user=current_user,
            filters=filters,
        )
        if not data.get("has_active_workbook", False):
            return jsonify(data), 423
        return jsonify(data)

    try:
        return jsonify(get_ssl_inventory(current_user, filters))
    except SslReaderError as exc:
        if exc.status_code == 423:
            return jsonify({"has_active_workbook": False, "error": str(exc)}), 423
        return jsonify({"error": str(exc), "code": exc.code}), exc.status_code


def _replace_contact_asset_assignments(
    contact: AuthorisedContact, asset_codes: list[str], access_level: str = "READ"
) -> list[str]:
    """Replace contact asset-level assignments strictly within the current transaction."""
    cleaned_codes = sorted({str(c).strip() for c in asset_codes if str(c).strip()})
    level = access_level if access_level in _ALLOWED_ACCESS_LEVELS else "READ"

    AssetAccessAssignment.query.filter_by(contact_id=contact.id).delete(
        synchronize_session=False
    )
    active_wb = get_active_workbook()
    asset_id_map: dict[str, int] = {}
    if active_wb is not None and cleaned_codes:
        matched = prevent_expired_record_access(
            Asset.query.filter(
                Asset.workbook_id == active_wb.id,
                Asset.asset_id.in_(cleaned_codes),
            ),
            Asset,
        ).all()
        asset_id_map = {a.asset_id: a.id for a in matched}

    ret_meta = stamp_retention_fields()
    parent_expiry = ensure_utc(contact.expires_at)
    if parent_expiry is not None:
        ret_meta["expires_at"] = min(ret_meta["expires_at"], parent_expiry)
    for code in cleaned_codes:
        db.session.add(
            AssetAccessAssignment(
                contact_id=contact.id,
                asset_id=asset_id_map.get(code),
                asset_code=code[:100],
                access_level=level,
                granted_by_user_id=current_user.id,
                **ret_meta,
            )
        )
    return cleaned_codes


@dashboard_bp.route("/api/contacts", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_contacts_list():
    if _is_mysql_mode():
        from app.services.contact_mysql_service import list_contacts_mysql

        return jsonify(list_contacts_mysql(pool=_mysql_pool(), config=current_app.config))

    rows = (
        prevent_expired_record_access(AuthorisedContact.query, AuthorisedContact)
        .order_by(desc(AuthorisedContact.created_at))
        .all()
    )
    return jsonify(
        {
            "items": [c.to_dict() for c in rows],
            "total": len(rows),
            "delivery_status": get_delivery_status_flags(),
        }
    )


@dashboard_bp.route("/api/contacts/<int:contact_id>", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_contacts_detail(contact_id: int):
    if _is_mysql_mode():
        from app.services.contact_mysql_service import ContactMySQLError, get_contact_detail_mysql

        try:
            return jsonify(
                get_contact_detail_mysql(
                    pool=_mysql_pool(), contact_id=contact_id, config=current_app.config
                )
            )
        except ContactMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code

    contact = prevent_expired_record_access(
        AuthorisedContact.query.filter_by(id=contact_id), AuthorisedContact
    ).first()
    if contact is None:
        return jsonify({"error": "Contact not found or expired."}), 404

    challenges = [
        ch.to_safe_dict()
        for ch in prevent_expired_record_access(
            ContactVerificationChallenge.query.filter_by(contact_id=contact.id),
            ContactVerificationChallenge,
        )
        .order_by(desc(ContactVerificationChallenge.created_at))
        .limit(10)
        .all()
    ]
    return jsonify(
        {
            "contact": contact.to_dict(),
            "challenges": challenges,
            "delivery_status": get_delivery_status_flags(),
        }
    )


@dashboard_bp.route("/api/contacts", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_contacts_create():
    payload, json_err = _get_json_dict()
    if json_err:
        return jsonify({"error": json_err}), 400

    if _is_mysql_mode():
        from app.services.contact_mysql_service import ContactMySQLError, create_contact_mysql

        try:
            return jsonify(
                create_contact_mysql(pool=_mysql_pool(), payload=payload, actor=current_user)
            ), 201
        except ContactMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code

    name = str(payload.get("contact_name", "")).strip()
    role = str(payload.get("role", "NOTIFY_ONLY")).upper().strip()
    scope_mode = str(payload.get("asset_scope_mode", "ASSIGNED_ONLY")).upper().strip()
    raw_assets = payload.get("assigned_assets", [])

    if not name:
        return jsonify({"error": "Contact name is required."}), 400
    if role not in ALLOWED_CONTACT_ROLES:
        return jsonify({"error": "Invalid contact role."}), 400
    if scope_mode not in _ALLOWED_ASSET_SCOPE_MODES:
        return jsonify({"error": "Invalid asset scope mode."}), 400
    if not isinstance(raw_assets, list):
        return jsonify({"error": "assigned_assets must be a list of asset IDs."}), 400

    try:
        email = normalize_email(payload.get("email_address"))
        phone = normalize_phone(payload.get("phone_number"))
    except VerificationError as exc:
        return jsonify({"error": str(exc)}), exc.status_code

    if not email and not phone:
        return jsonify({"error": "Provide at least an email address or phone number."}), 400

    if email and AuthorisedContact.query.filter(
        func.lower(AuthorisedContact.email_address) == email.lower()
    ).first():
        return jsonify({"error": "A contact with this email address already exists."}), 409
    if phone:
        compact_phone = phone.replace(" ", "")
        if AuthorisedContact.query.filter(
            or_(
                AuthorisedContact.phone_number == phone,
                func.replace(AuthorisedContact.phone_number, " ", "") == compact_phone,
            )
        ).first():
            return jsonify({"error": "A contact with this phone number already exists."}), 409

    email_opt_in = payload.get("email_notifications_enabled", False)
    if not isinstance(email_opt_in, bool):
        return jsonify({"error": "email_notifications_enabled must be a boolean."}), 400

    # Never auto-verify or auto-authorise unverified contact channels
    try:
        contact = AuthorisedContact(
            contact_name=name[:200],
            email_address=email,
            phone_number=phone,
            email_verified=False,
            phone_verified=False,
            role=role,
            asset_scope_mode=scope_mode,
            email_notifications_enabled=email_opt_in,
            is_active=True,
            verified_at=None,
            **stamp_retention_fields(),
        )
        db.session.add(contact)
        db.session.flush()
        if raw_assets:
            _replace_contact_asset_assignments(contact, raw_assets)
        record_audit_event(
            current_user.email,
            "CONTACT_CREATED",
            "authorised_contact",
            str(contact.id),
            "SUCCESS",
            f"Added contact '{contact.contact_name}' role={role} scope={scope_mode} (unverified)",
            actor_id=current_user.id,
        )
        db.session.commit()
        return jsonify({"contact": contact.to_dict()}), 201
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "A contact with this email address or phone number already exists."}), 409
    except Exception:
        db.session.rollback()
        return jsonify({"error": "Could not create contact due to a database error."}), 500


@dashboard_bp.route("/api/contacts/<int:contact_id>", methods=["PATCH"])
@require_roles(*ADMIN_ROLES)
def api_contacts_update(contact_id: int):
    if _is_mysql_mode():
        payload, json_err = _get_json_dict()
        if json_err:
            return jsonify({"error": json_err}), 400
        from app.services.contact_mysql_service import ContactMySQLError, update_contact_mysql

        try:
            return jsonify(
                update_contact_mysql(
                    pool=_mysql_pool(),
                    contact_id=contact_id,
                    payload=payload,
                    actor=current_user,
                )
            )
        except ContactMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code

    contact = prevent_expired_record_access(
        AuthorisedContact.query.filter_by(id=contact_id), AuthorisedContact
    ).first()
    if contact is None:
        return jsonify({"error": "Contact not found or expired."}), 404

    payload, json_err = _get_json_dict()
    if json_err:
        return jsonify({"error": json_err}), 400

    audit_actions: list[tuple[str, str]] = []

    if "contact_name" in payload:
        name = str(payload.get("contact_name", "")).strip()
        if not name:
            return jsonify({"error": "Contact name cannot be empty."}), 400
        contact.contact_name = name[:200]

    if "role" in payload:
        role = str(payload.get("role", "")).upper().strip()
        if role not in ALLOWED_CONTACT_ROLES:
            return jsonify({"error": "Invalid contact role."}), 400
        if role != contact.role:
            old_role = contact.role
            contact.role = role
            audit_actions.append(("ROLE_CHANGED", f"Role changed {old_role} -> {role}"))

    if "asset_scope_mode" in payload:
        scope_mode = str(payload.get("asset_scope_mode", "")).upper().strip()
        if scope_mode not in _ALLOWED_ASSET_SCOPE_MODES:
            return jsonify({"error": "Invalid asset scope mode."}), 400
        if scope_mode != contact.asset_scope_mode:
            old_scope = contact.asset_scope_mode
            contact.asset_scope_mode = scope_mode
            audit_actions.append(
                ("ASSET_ACCESS_UPDATED", f"Asset scope changed {old_scope} -> {scope_mode}")
            )

    if "email_notifications_enabled" in payload:
        opt_in = payload.get("email_notifications_enabled")
        if not isinstance(opt_in, bool):
            return jsonify({"error": "email_notifications_enabled must be a boolean."}), 400
        if opt_in != bool(contact.email_notifications_enabled):
            contact.email_notifications_enabled = opt_in
            audit_actions.append(
                ("EMAIL_NOTIFICATIONS_PREFERENCE", f"Email notifications set to {'ENABLED' if opt_in else 'DISABLED'}")
            )

    if "email_address" in payload:
        try:
            new_email = normalize_email(payload.get("email_address"))
        except VerificationError as exc:
            return jsonify({"error": str(exc)}), exc.status_code
        if new_email != contact.email_address:
            if contact.is_email_verified_authoritative:
                return (
                    jsonify(
                        {
                            "error": (
                                "Verified email cannot be overwritten directly. "
                                "Use the Replacement Identity workflow to verify the new email first."
                            )
                        }
                    ),
                    409,
                )
            if new_email and AuthorisedContact.query.filter(
                func.lower(AuthorisedContact.email_address) == new_email.lower(),
                AuthorisedContact.id != contact.id,
            ).first():
                return jsonify({"error": "Another contact already uses this email address."}), 409
            contact.email_address = new_email
            contact.email_verified = False
            contact.email_verified_at = None
            contact.pending_email = None
            ContactVerificationChallenge.query.filter(
                ContactVerificationChallenge.contact_id == contact.id,
                ContactVerificationChallenge.channel == "EMAIL",
                ContactVerificationChallenge.is_used.is_(False),
                ContactVerificationChallenge.is_invalidated.is_(False),
            ).update({"is_invalidated": True}, synchronize_session=False)
            audit_actions.append(("CONTACT_UPDATED", "Updated unverified email address"))

    if "phone_number" in payload:
        try:
            new_phone = normalize_phone(payload.get("phone_number"))
        except VerificationError as exc:
            return jsonify({"error": str(exc)}), exc.status_code
        if new_phone != contact.phone_number:
            if contact.is_phone_verified_authoritative:
                return (
                    jsonify(
                        {
                            "error": (
                                "Verified phone number cannot be overwritten directly. "
                                "Use the Replacement Identity workflow to verify the new number first."
                            )
                        }
                    ),
                    409,
                )
            if new_phone:
                compact_phone = new_phone.replace(" ", "")
                if AuthorisedContact.query.filter(
                    or_(
                        AuthorisedContact.phone_number == new_phone,
                        func.replace(AuthorisedContact.phone_number, " ", "") == compact_phone,
                    ),
                    AuthorisedContact.id != contact.id,
                ).first():
                    return jsonify({"error": "Another contact already uses this phone number."}), 409
            contact.phone_number = new_phone
            contact.phone_verified = False
            contact.phone_verified_at = None
            contact.pending_phone = None
            ContactVerificationChallenge.query.filter(
                ContactVerificationChallenge.contact_id == contact.id,
                ContactVerificationChallenge.channel == "PHONE",
                ContactVerificationChallenge.is_used.is_(False),
                ContactVerificationChallenge.is_invalidated.is_(False),
            ).update({"is_invalidated": True}, synchronize_session=False)
            audit_actions.append(("CONTACT_UPDATED", "Updated unverified phone number"))

    if not contact.email_address and not contact.phone_number:
        db.session.rollback()
        return jsonify({"error": "Contact must keep at least an email address or phone number."}), 400

    if "is_active" in payload:
        if not isinstance(payload.get("is_active"), bool):
            return jsonify({"error": "is_active must be a boolean."}), 400
        if contact.is_active and not payload["is_active"]:
            if contact.verified_channels:
                reason = str(payload.get("reason", "")).strip()
                if payload.get("confirmed") is not True or not reason:
                    return (
                        jsonify(
                            {
                                "error": "Disabling a verified contact requires explicit confirmation and a reason."
                            }
                        ),
                        400,
                    )
                audit_actions.append(("EMERGENCY_CONTACT_DISABLED", reason[:300]))
            ContactVerificationChallenge.query.filter(
                ContactVerificationChallenge.contact_id == contact.id,
                ContactVerificationChallenge.is_used.is_(False),
                ContactVerificationChallenge.is_invalidated.is_(False),
            ).update({"is_invalidated": True}, synchronize_session=False)
        contact.is_active = payload["is_active"]

    try:
        contact.updated_at = utc_now()
        if not audit_actions:
            audit_actions.append(("CONTACT_UPDATED", f"Updated contact '{contact.contact_name}'"))
        for action, summary in audit_actions:
            record_audit_event(
                current_user.email,
                action,
                "authorised_contact",
                str(contact.id),
                "SUCCESS",
                summary,
                actor_id=current_user.id,
            )
        db.session.commit()
        return jsonify({"contact": contact.to_dict()})
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "A contact with this email address or phone number already exists."}), 409
    except Exception:
        db.session.rollback()
        return jsonify({"error": "Could not update contact due to a database error."}), 500


@dashboard_bp.route("/api/contacts/<int:contact_id>/enable", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_contacts_enable(contact_id: int):
    if _is_mysql_mode():
        from app.services.contact_mysql_service import ContactMySQLError, enable_contact_mysql

        try:
            return jsonify(
                enable_contact_mysql(
                    pool=_mysql_pool(), contact_id=contact_id, actor=current_user
                )
            )
        except ContactMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code

    contact = prevent_expired_record_access(
        AuthorisedContact.query.filter_by(id=contact_id), AuthorisedContact
    ).first()
    if contact is None:
        return jsonify({"error": "Contact not found or expired."}), 404

    try:
        contact.is_active = True
        contact.updated_at = utc_now()
        record_audit_event(
            current_user.email,
            "CONTACT_ENABLED",
            "authorised_contact",
            str(contact.id),
            "SUCCESS",
            f"Enabled contact '{contact.contact_name}'",
            actor_id=current_user.id,
        )
        db.session.commit()
        return jsonify({"contact": contact.to_dict(), "message": "Contact enabled."})
    except Exception:
        db.session.rollback()
        return jsonify({"error": "Could not enable contact due to a database error."}), 500


@dashboard_bp.route("/api/contacts/<int:contact_id>/disable", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_contacts_disable(contact_id: int):
    if _is_mysql_mode():
        payload, json_err = _get_json_dict()
        if json_err:
            return jsonify({"error": json_err}), 400
        from app.services.contact_mysql_service import ContactMySQLError, disable_contact_mysql

        try:
            return jsonify(
                disable_contact_mysql(
                    pool=_mysql_pool(),
                    contact_id=contact_id,
                    payload=payload,
                    actor=current_user,
                )
            )
        except ContactMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code

    contact = prevent_expired_record_access(
        AuthorisedContact.query.filter_by(id=contact_id), AuthorisedContact
    ).first()
    if contact is None:
        return jsonify({"error": "Contact not found or expired."}), 404

    payload, json_err = _get_json_dict()
    if json_err:
        return jsonify({"error": json_err}), 400

    reason = str(payload.get("reason", "")).strip()
    is_verified_active = contact.is_active and bool(contact.verified_channels)
    if is_verified_active and (payload.get("confirmed") is not True or not reason):
        return (
            jsonify(
                {
                    "error": "Emergency disable of a verified contact requires explicit confirmation and a reason."
                }
            ),
            400,
        )

    try:
        contact.is_active = False
        contact.updated_at = utc_now()
        # Invalidate any open verification challenges so disabled contacts cannot verify mid-flight
        ContactVerificationChallenge.query.filter(
            ContactVerificationChallenge.contact_id == contact.id,
            ContactVerificationChallenge.is_used.is_(False),
            ContactVerificationChallenge.is_invalidated.is_(False),
        ).update({"is_invalidated": True}, synchronize_session=False)
        action = "EMERGENCY_CONTACT_DISABLED" if is_verified_active else "CONTACT_DISABLED"
        summary = (
            f"Emergency disabled verified contact '{contact.contact_name}': {reason[:240]}"
            if is_verified_active
            else f"Disabled contact '{contact.contact_name}'"
        )
        record_audit_event(
            current_user.email,
            action,
            "authorised_contact",
            str(contact.id),
            "SUCCESS",
            summary,
            actor_id=current_user.id,
        )
        db.session.commit()
        return jsonify({"contact": contact.to_dict(), "message": "Contact disabled."})
    except Exception:
        db.session.rollback()
        return jsonify({"error": "Could not disable contact due to a database error."}), 500


@dashboard_bp.route("/api/contacts/<int:contact_id>/assets", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_contacts_assign_assets(contact_id: int):
    if _is_mysql_mode():
        payload, json_err = _get_json_dict()
        if json_err:
            return jsonify({"error": json_err}), 400
        from app.services.contact_mysql_service import ContactMySQLError, assign_contact_assets_mysql

        try:
            return jsonify(
                assign_contact_assets_mysql(
                    pool=_mysql_pool(),
                    contact_id=contact_id,
                    payload=payload,
                    actor=current_user,
                )
            )
        except ContactMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code

    contact = prevent_expired_record_access(
        AuthorisedContact.query.filter_by(id=contact_id), AuthorisedContact
    ).first()
    if contact is None:
        return jsonify({"error": "Contact not found or expired."}), 404

    payload, json_err = _get_json_dict()
    if json_err:
        return jsonify({"error": json_err}), 400

    scope_mode = str(payload.get("asset_scope_mode", contact.asset_scope_mode)).upper().strip()
    if scope_mode not in _ALLOWED_ASSET_SCOPE_MODES:
        return jsonify({"error": "Invalid asset scope mode. Expected ASSIGNED_ONLY or ALL."}), 400

    raw_assets = payload.get("assigned_assets", [])
    if not isinstance(raw_assets, list):
        return jsonify({"error": "assigned_assets must be a list of asset codes."}), 400
    access_level = str(payload.get("access_level", "READ")).upper().strip()
    if access_level not in _ALLOWED_ACCESS_LEVELS:
        return jsonify({"error": "Invalid access level. Expected READ, SUBMIT, or MANAGE."}), 400

    try:
        contact.asset_scope_mode = scope_mode
        contact.updated_at = utc_now()
        assigned = _replace_contact_asset_assignments(contact, raw_assets, access_level=access_level)
        record_audit_event(
            current_user.email,
            "ASSET_ACCESS_UPDATED",
            "authorised_contact",
            str(contact.id),
            "SUCCESS",
            f"Updated scope={scope_mode}, assigned={len(assigned)} asset(s)",
            actor_id=current_user.id,
        )
        db.session.commit()
        return jsonify({"contact": contact.to_dict(), "assigned_assets": assigned})
    except Exception:
        db.session.rollback()
        return jsonify({"error": "Could not update asset assignments due to a database error."}), 500


@dashboard_bp.route("/api/contacts/<int:contact_id>/verify/request", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_contacts_verify_request(contact_id: int):
    if _is_mysql_mode():
        payload, json_err = _get_json_dict()
        if json_err:
            return jsonify({"error": json_err}), 400
        channel = str(payload.get("channel", "")).upper().strip()
        replacement_value = payload.get("replacement_value")
        if replacement_value is not None and not isinstance(replacement_value, str):
            return jsonify({"error": "replacement_value must be a string."}), 400
        from app.services.contact_mysql_service import (
            ContactMySQLError,
            request_channel_verification_mysql,
        )

        try:
            result = request_channel_verification_mysql(
                pool=_mysql_pool(),
                contact_id=contact_id,
                channel=channel,
                actor=current_user,
                config=current_app.config,
                replacement_value=replacement_value,
            )
            return jsonify(result), 201
        except ContactMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code

    contact = prevent_expired_record_access(
        AuthorisedContact.query.filter_by(id=contact_id), AuthorisedContact
    ).first()
    if contact is None:
        return jsonify({"error": "Contact not found or expired."}), 404

    payload, json_err = _get_json_dict()
    if json_err:
        return jsonify({"error": json_err}), 400

    channel = str(payload.get("channel", "")).upper().strip()
    replacement_value = payload.get("replacement_value")
    if replacement_value is not None and not isinstance(replacement_value, str):
        return jsonify({"error": "replacement_value must be a string."}), 400

    try:
        result = request_channel_verification(
            contact=contact,
            channel=channel,
            actor_email=current_user.email,
            actor_id=current_user.id,
            replacement_value=replacement_value,
        )
        return jsonify({**result, "contact": contact.to_dict()}), 201
    except VerificationError as exc:
        return jsonify({"error": str(exc)}), exc.status_code


@dashboard_bp.route("/api/contacts/<int:contact_id>/verify/phone", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_contacts_verify_phone(contact_id: int):
    if _is_mysql_mode():
        payload, json_err = _get_json_dict()
        if json_err:
            return jsonify({"error": json_err}), 400
        raw_otp = str(payload.get("otp", "")).strip()
        from app.services.contact_mysql_service import ContactMySQLError, verify_phone_otp_mysql

        try:
            return jsonify(
                verify_phone_otp_mysql(
                    pool=_mysql_pool(),
                    contact_id=contact_id,
                    raw_otp=raw_otp,
                    actor=current_user,
                    config=current_app.config,
                )
            )
        except ContactMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code

    contact = prevent_expired_record_access(
        AuthorisedContact.query.filter_by(id=contact_id), AuthorisedContact
    ).first()
    if contact is None:
        return jsonify({"error": "Contact not found or expired."}), 404

    payload, json_err = _get_json_dict()
    if json_err:
        return jsonify({"error": json_err}), 400

    raw_otp = str(payload.get("otp", "")).strip()
    try:
        updated = verify_phone_otp(
            contact=contact,
            raw_otp=raw_otp,
            actor_email=current_user.email,
            actor_id=current_user.id,
        )
        return jsonify({"contact": updated.to_dict(), "message": "Phone channel verified."})
    except VerificationError as exc:
        return jsonify({"error": str(exc)}), exc.status_code


@dashboard_bp.route("/verify/email/<token>", methods=["GET"])
def verify_email_confirm_page(token: str):
    """CSRF-protected confirmation page so automated link scanners never consume tokens on GET."""
    return render_template(
        "auth/verify_email.html",
        token=token.strip(),
        result=None,
        error=None,
    )


@dashboard_bp.route("/api/verify/email", methods=["POST"])
def api_verify_email():
    """Consume a single-use hashed email verification token (CSRF-protected POST)."""
    is_form = not request.is_json
    if is_form:
        raw_token = request.form.get("token", "").strip()
    else:
        payload, json_err = _get_json_dict()
        if json_err:
            return jsonify({"error": json_err}), 400
        raw_token = str(payload.get("token", "")).strip()

    if _is_mysql_mode():
        from app.services.contact_mysql_service import ContactMySQLError, verify_email_token_mysql

        try:
            contact_dict = verify_email_token_mysql(
                pool=_mysql_pool(),
                raw_token=raw_token,
                actor_email="email_token_holder",
                config=current_app.config,
            )
            cname = contact_dict.get("contact_name") or ""
            if is_form:
                return render_template(
                    "auth/verify_email.html",
                    token="",
                    result=f"Email address verified successfully for {cname}.",
                    error=None,
                )
            return jsonify(
                {
                    "verified": True,
                    "channel": "EMAIL",
                    "contact_name": cname,
                    "message": "Email address verified successfully.",
                }
            )
        except ContactMySQLError as exc:
            if is_form:
                return (
                    render_template(
                        "auth/verify_email.html",
                        token="",
                        result=None,
                        error=str(exc),
                    ),
                    exc.status_code,
                )
            return jsonify({"verified": False, "error": str(exc)}), exc.status_code

    try:
        contact = verify_email_token(raw_token, actor_email="email_token_holder")
        if is_form:
            return render_template(
                "auth/verify_email.html",
                token="",
                result=f"Email address verified successfully for {contact.contact_name}.",
                error=None,
            )
        return jsonify(
            {
                "verified": True,
                "channel": "EMAIL",
                "contact_name": contact.contact_name,
                "message": "Email address verified successfully.",
            }
        )
    except VerificationError as exc:
        if is_form:
            return (
                render_template(
                    "auth/verify_email.html",
                    token="",
                    result=None,
                    error=str(exc),
                ),
                exc.status_code,
            )
        return jsonify({"verified": False, "error": str(exc)}), exc.status_code


@dashboard_bp.route("/api/contacts/<int:contact_id>/activity", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_contacts_activity(contact_id: int):
    if _is_mysql_mode():
        from app.services.contact_mysql_service import ContactMySQLError, get_contact_activity_mysql

        try:
            return jsonify(get_contact_activity_mysql(pool=_mysql_pool(), contact_id=contact_id))
        except ContactMySQLError as exc:
            return jsonify({"error": str(exc)}), exc.status_code

    contact = prevent_expired_record_access(
        AuthorisedContact.query.filter_by(id=contact_id), AuthorisedContact
    ).first()
    if contact is None:
        return jsonify({"error": "Contact not found or expired."}), 404

    logs = (
        prevent_expired_record_access(
            AuditLog.query.filter_by(
                target_type="authorised_contact",
                target_id=str(contact.id),
            ),
            AuditLog,
        )
        .order_by(desc(AuditLog.timestamp))
        .limit(100)
        .all()
    )
    return jsonify(
        {
            "contact_id": contact.id,
            "contact_name": contact.contact_name,
            "items": [log.to_dict() for log in logs],
            "total": len(logs),
        }
    )


@dashboard_bp.route("/api/access/assets-catalog", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_access_assets_catalog():
    if _is_mysql_mode():
        from app.services.dashboard_mysql_service import get_access_assets_catalog_mysql

        return jsonify(get_access_assets_catalog_mysql(pool=_mysql_pool()))

    active_wb = get_active_workbook()
    if active_wb is None:
        return jsonify({"has_active_workbook": False, "items": []})

    assets = (
        prevent_expired_record_access(Asset.query.filter_by(workbook_id=active_wb.id), Asset)
        .order_by(asc(Asset.asset_id))
        .all()
    )
    return jsonify(
        {
            "has_active_workbook": True,
            "items": [
                {
                    "asset_id": a.asset_id,
                    "domain_or_subdomain": a.domain_or_subdomain,
                    "organisation": a.organisation,
                }
                for a in assets
            ],
        }
    )


@dashboard_bp.route("/api/notifications", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_notifications():
    summary_only = request.args.get("summary_only", "").strip() == "1"
    status_filter = request.args.get("status", "").upper().strip()
    channel_filter = request.args.get("channel", "").upper().strip()

    if _is_mysql_mode():
        from app.services.dashboard_mysql_service import get_notifications_payload_mysql

        return jsonify(
            get_notifications_payload_mysql(
                pool=_mysql_pool(),
                config=current_app.config,
                user=current_user,
                summary_only=summary_only,
                status_filter=status_filter,
                channel_filter=channel_filter,
                request_url=request.url,
            )
        )

    active_wb = get_active_workbook()
    counts = {"SENT": 0, "DELIVERED": 0, "FAILED": 0, "PENDING": 0, "CANCELLED": 0}
    if active_wb is None:
        summary = {
            "total": 0,
            "unread_count": 0,
            "counts": counts,
            "has_active_workbook": False,
            "email_configured": False,
            "sms_whatsapp_configured": False,
            "scheduler_configured": False,
        }
        return jsonify({"summary": summary} if summary_only else {"summary": summary, "items": []})

    base_q = prevent_expired_record_access(
        NotificationLog.query.join(Asset, NotificationLog.asset_id == Asset.id).filter(
            Asset.workbook_id == active_wb.id
        ),
        NotificationLog,
    )
    if not user_has_all_assets(current_user):
        permitted_codes = get_permitted_asset_codes_for_user(current_user)
        base_q = (
            base_q.filter(Asset.asset_id.in_(permitted_codes))
            if permitted_codes
            else base_q.filter(Asset.id == -1)
        )
    all_rows = base_q.all()
    for row in all_rows:
        st = (row.delivery_status or "PENDING").upper()
        counts[st] = counts.get(st, 0) + 1

    from app.services.gmail_oauth_service import get_gmail_status_snapshot
    from app.services.monitoring_service import get_scheduler_status_snapshot
    from app.services.push_delivery_service import get_push_status_snapshot

    gmail_snap = get_gmail_status_snapshot(current_user, include_admin_details=current_user.role in ADMIN_ROLES)
    email_live = bool(gmail_snap.get("status") == "CONNECTED" and gmail_snap.get("email_delivery_enabled"))
    sched_snap = get_scheduler_status_snapshot(current_user)
    push_snap = get_push_status_snapshot(
        current_user,
        include_admin_details=current_user.role in ADMIN_ROLES,
        request_url=request.url,
    )
    summary = {
        "total": len(all_rows),
        "unread_count": counts["PENDING"] + counts["FAILED"],
        "counts": counts,
        "has_active_workbook": True,
        "email_configured": email_live,
        "gmail_status": gmail_snap.get("status"),
        "push_configured": bool(push_snap.get("configured")),
        "push_status": push_snap.get("status"),
        "sms_whatsapp_configured": False,
        "scheduler_configured": bool(sched_snap.get("scheduler_enabled")),
        "scheduler_state": sched_snap.get("worker_state"),
    }
    if summary_only:
        return jsonify({"summary": summary})

    query = base_q
    if status_filter:
        query = query.filter(NotificationLog.delivery_status == status_filter)
    if channel_filter:
        query = query.filter(NotificationLog.channel == channel_filter)

    rows = query.order_by(desc(NotificationLog.created_at)).limit(200).all()
    items = []
    for n in rows:
        d = n.to_dict()
        d["asset_code"] = n.asset.asset_id if n.asset else None
        d["hostname"] = n.asset.domain_or_subdomain if n.asset else None
        d["created_at_display"] = to_ist_display(n.created_at)
        items.append(d)

    return jsonify({"summary": summary, "items": items})


@dashboard_bp.route("/api/audit", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_audit():
    tab = request.args.get("tab", "audit").strip().lower()
    q = _clean_search_query(request.args.get("q"))

    if _is_mysql_mode():
        from app.services.dashboard_mysql_service import get_audit_payload_mysql

        return jsonify(get_audit_payload_mysql(pool=_mysql_pool(), tab=tab, q=q))

    if tab == "conversations":
        query = prevent_expired_record_access(ConversationLog.query, ConversationLog)
        if q:
            pattern = f"%{_escape_like(q)}%"
            query = query.filter(ConversationLog.message_content.ilike(pattern, escape="\\"))
        rows = query.order_by(desc(ConversationLog.message_timestamp)).limit(250).all()
        items = []
        for c in rows:
            d = c.to_dict()
            d["contact_name"] = c.contact.contact_name if c.contact else None
            d["contact_email"] = c.contact.email_address if c.contact else None
            items.append(d)
        return jsonify({"tab": "conversations", "items": items, "total": len(items), "retention_days": 10})

    query = prevent_expired_record_access(AuditLog.query, AuditLog)
    if q:
        pattern = f"%{_escape_like(q)}%"
        query = query.filter(
            or_(
                AuditLog.actor_identity.ilike(pattern, escape="\\"),
                AuditLog.action.ilike(pattern, escape="\\"),
                AuditLog.target_type.ilike(pattern, escape="\\"),
                AuditLog.action_summary.ilike(pattern, escape="\\"),
            )
        )
    rows = query.order_by(desc(AuditLog.timestamp)).limit(250).all()
    return jsonify(
        {
            "tab": "audit",
            "items": [r.to_dict() for r in rows],
            "total": len(rows),
            "retention_days": 10,
        }
    )


@dashboard_bp.route("/api/settings", methods=["GET"])
@require_roles(*VIEW_ROLES)
def api_settings():
    if _is_mysql_mode():
        from app.services.dashboard_mysql_service import get_settings_payload_mysql

        return jsonify(
            get_settings_payload_mysql(
                pool=_mysql_pool(),
                config=current_app.config,
                user=current_user,
                request_url=request.url,
            )
        )
    is_admin = current_user.role in ADMIN_ROLES
    snapshot = get_status_snapshot(include_admin_details=is_admin)
    retention = get_retention_overview(include_counts=is_admin)
    from app.services.gmail_oauth_service import get_gmail_status_snapshot
    from app.services.monitoring_service import (
        get_scheduler_badge_text,
        get_scheduler_status_snapshot,
    )

    from app.services.push_delivery_service import get_push_status_snapshot

    delivery = get_delivery_status_flags()
    scheduler_snap = get_scheduler_status_snapshot(current_user)
    gmail_snap = get_gmail_status_snapshot(current_user, include_admin_details=is_admin)
    push_snap = get_push_status_snapshot(current_user, include_admin_details=is_admin, request_url=request.url)
    gmail_badge = {
        "CONNECTED": "Connected (Delivery Enabled)" if gmail_snap.get("email_delivery_enabled") else "Connected (Delivery Disabled)",
        "DISCONNECTED": "Disconnected",
        "REVOKED": "Revoked (Reconnect required)",
        "ERROR": "Error",
    }.get(gmail_snap.get("status"), "Not configured")
    push_badge = {
        "CONNECTED": "Connected (Active Subscription)",
        "NOT_CONFIGURED": "Not configured",
        "PERMISSION_DENIED": "Permission denied",
        "DISABLED": "Disabled",
        "EXPIRED": "Expired",
        "FAILED": "Failed",
    }.get(push_snap.get("status"), "Not configured")
    return jsonify(
        {
            "settings": {
                "expiry_warning_threshold_days": get_setting_value("expiry_warning_threshold_days", "15"),
                "retention_period_days": get_setting_value("retention_period_days", "10"),
                "default_timezone": get_setting_value("default_timezone", "Asia/Kolkata"),
                "daily_monitoring_time": get_setting_value("daily_monitoring_time", "09:00"),
                "workbook_active_state": get_setting_value(
                    "workbook_active_state", WorkbookState.NO_ACTIVE_WORKBOOK.value
                ),
            },
            "workbook": snapshot,
            "retention": retention,
            "scheduler": scheduler_snap,
            "gmail": gmail_snap,
            "push": push_snap,
            "integrations": {
                "ssl_active_scanning": "Restricted Exact-Host (Port 443)",
                "background_scheduler": get_scheduler_badge_text(scheduler_snap),
                "gmail_oauth": gmail_badge,
                "web_push": push_badge,
                "whatsapp_sms": "Not configured",
                "email_verification_delivery": "Configured" if delivery["email_provider_configured"] else "Not configured",
                "phone_verification_delivery": "Configured" if delivery["sms_provider_configured"] else "Not configured",
                "gemini_ai": "Not configured",
                "automated_backups": "Not configured",
            },
            "can_manage": current_user.role in ADMIN_ROLES,
            "user_role": current_user.role,
        }
    )


@dashboard_bp.route("/api/admin/health", methods=["GET"])
@require_roles(*ADMIN_ROLES)
def api_admin_health():
    """Additive admin-only operational health view across scheduler, workers, jobs, Gmail, Firebase, and Push."""
    if not _is_mysql_mode():
        return jsonify({"error": "Admin health endpoint requires DATABASE_BACKEND=mysql.", "code": "MYSQL_REQUIRED"}), 409
    from app.services.dashboard_mysql_service import get_admin_health_summary_mysql

    return jsonify(get_admin_health_summary_mysql(pool=_mysql_pool(), config=current_app.config))


@dashboard_bp.route("/api/chat", methods=["POST"])
@require_roles(*VIEW_ROLES)
def api_chat():
    if _is_mysql_mode():
        from app.services.chat_mysql_service import ChatMySQLError, intake_user_message_mysql
        from app.services.workbook_mysql_service import WorkbookMySQLError, require_active_workbook_mysql

        pool = _mysql_pool()
        try:
            require_active_workbook_mysql(pool=pool)
        except WorkbookMySQLError as exc:
            return jsonify({"error": str(exc), "has_active_workbook": False}), exc.status_code

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Request body must be a valid JSON object."}), 400
        try:
            result = intake_user_message_mysql(
                pool=pool,
                user=current_user,
                payload=payload,
                gemini_api_key=current_app.config.get("GEMINI_API_KEY", ""),
                gemini_model=current_app.config.get("GEMINI_CHAT_MODEL", "gemini-helium"),
                retention_days=int(current_app.config.get("RETENTION_DAYS", 10) or 10),
            )
            return jsonify({**result, "configured": bool(result.get("ai_configured"))}), 201
        except ChatMySQLError as exc:
            return jsonify({"configured": False, "error": str(exc), "outcome": exc.outcome}), exc.status_code

    from app.services.message_service import MessageError, intake_user_message, validate_request_size

    try:
        require_active_workbook()
    except WorkbookError as exc:
        return _active_workbook_error(exc)

    try:
        validate_request_size(request.content_length)
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Request body must be a valid JSON object."}), 400
        result = intake_user_message(current_user, payload)
        return jsonify({**result, "configured": False}), 201
    except MessageError as exc:
        return jsonify({"configured": False, "error": str(exc), "outcome": exc.outcome}), exc.status_code
