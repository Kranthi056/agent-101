"""Pure-PyMySQL dashboard integration & admin health service (Phase 4.8).

Zero SQLAlchemy imports. Connects all Phase 4.1–4.7 services to the existing
dashboard API contracts with honest status differentiation:
NOT_CONFIGURED, CONFIGURED, CONNECTED, DISCONNECTED, ERROR, LAST_SYNC_FAILED, PENDING.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from typing import Any, Mapping

from app.repositories.asset_access_repository import AssetAccessRepository
from app.repositories.asset_repository import AssetRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.background_job_repository import BackgroundJobRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.gmail_repository import GmailRepository
from app.repositories.monitoring_repository import MonitoringRepository
from app.repositories.notification_repository import NotificationRepository
from app.repositories.pending_update_repository import PendingUpdateRepository
from app.repositories.verification_repository import VerificationRepository
from app.repositories.workbook_repository import WorkbookRepository
from app.security.auth_user import ADMIN_ROLES
from app.services.authorization_mysql_service import (
    PERM_APPROVE_UPDATES,
    PERM_SUBMIT_UPDATE,
    user_has_all_assets,
    user_has_permission,
)
from app.services.chat_mysql_service import get_chat_monitor_snapshot_mysql
from app.services.chat_processing_core import DEFAULT_GEMINI_CHAT_MODEL, resolve_gemini_model
from app.services.firebase_service import get_firebase_status_snapshot
from app.services.gemini_chat_service import is_gemini_configured
from app.services.gmail_mysql_service import (
    get_email_worker_status_snapshot_mysql,
    get_gmail_status_snapshot_mysql,
)
from app.services.push_mysql_service import get_push_status_snapshot_mysql
from app.services.ssl_inspector import OUTCOME_NOT_INSPECTED
from app.services.status_service import (
    DEFAULT_WARNING_THRESHOLD_DAYS,
    STATUS_ACTIVE,
    STATUS_EXPIRED,
    STATUS_RENEWAL_PROGRESS,
    STATUS_RENEWAL_UPCOMING,
    STATUS_UNKNOWN,
    compute_asset_statuses,
)
from app.utils.time_utils import ensure_utc, to_ist_display, utc_now


def _iso_date_or_str(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, (dt.datetime, dt.date)):
        return val.isoformat()
    text = str(val).strip()
    return text or None


def _asset_to_ns(row: Mapping[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        domain_expiry_date=row.get("domain_expiry_date"),
        domain_renewal_in_progress=bool(row.get("domain_renewal_in_progress")),
        ssl_expiry_date=row.get("ssl_expiry_date"),
        ssl_renewal_in_progress=bool(row.get("ssl_renewal_in_progress")),
    )


def _get_threshold_days_mysql(pool: Any, config: Mapping[str, Any], wb_repo: WorkbookRepository | None = None) -> int:
    fallback = int(config.get("EXPIRY_WARNING_THRESHOLD_DAYS", DEFAULT_WARNING_THRESHOLD_DAYS) or DEFAULT_WARNING_THRESHOLD_DAYS)
    try:
        raw = (wb_repo or WorkbookRepository(pool=pool)).get_system_setting("expiry_warning_threshold_days")
        if raw is not None and str(raw).strip():
            return max(0, int(raw))
    except Exception:
        pass
    return max(0, fallback)


def _get_scheduler_badge_text(sched: Mapping[str, Any]) -> str:
    state = str(sched.get("worker_state") or "DISCONNECTED").upper()
    if state == "CONNECTED":
        return "Connected (Active Lease)"
    if state == "ERROR":
        return "Error"
    return "Disconnected"


def _empty_status_counts() -> dict[str, int]:
    return {
        STATUS_ACTIVE: 0,
        STATUS_RENEWAL_UPCOMING: 0,
        STATUS_RENEWAL_PROGRESS: 0,
        STATUS_EXPIRED: 0,
        STATUS_UNKNOWN: 0,
    }


def _get_scheduler_snapshot_mysql(pool: Any) -> dict[str, Any]:
    now = utc_now()
    lease = MonitoringRepository(pool=pool).get_lease("daily_monitoring")
    if not lease:
        return {
            "scheduler_enabled": False,
            "worker_state": "DISCONNECTED",
            "last_run_status": "PENDING",
            "last_run_display": None,
            "next_scheduled_run_display": None,
            "lease_live": False,
        }
    exp = ensure_utc(lease.get("lease_expires_at"))
    state = str(lease.get("worker_state") or "STOPPED").upper()
    live = bool(state == "RUNNING" and exp is not None and exp > now)
    mapped_state = "CONNECTED" if live else ("ERROR" if state == "FAILED" else "DISCONNECTED")
    return {
        "scheduler_enabled": live,
        "worker_state": mapped_state,
        "raw_worker_state": state,
        "last_run_status": lease.get("last_run_status") or "PENDING",
        "last_run_display": to_ist_display(lease.get("last_run_at")) if lease.get("last_run_at") else None,
        "next_scheduled_run_display": to_ist_display(lease.get("next_scheduled_run_at")) if lease.get("next_scheduled_run_at") else None,
        "lease_live": live,
    }


def _build_integrations_map_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    user: Any,
    request_url: str | None = None,
) -> dict[str, Any]:
    is_admin = getattr(user, "role", None) in ADMIN_ROLES
    sched = _get_scheduler_snapshot_mysql(pool)
    gmail = get_gmail_status_snapshot_mysql(pool=pool, config=config, include_admin_details=is_admin)
    fb = get_firebase_status_snapshot(pool=pool, config=config, include_admin_details=is_admin)
    push = get_push_status_snapshot_mysql(
        pool=pool,
        config=config,
        user=user,
        include_admin_details=is_admin,
        request_url=request_url,
    )
    ai_cfg = is_gemini_configured(config.get("GEMINI_API_KEY", ""))
    chat_model = resolve_gemini_model(config.get("GEMINI_CHAT_MODEL", DEFAULT_GEMINI_CHAT_MODEL))
    chat_snap = get_chat_monitor_snapshot_mysql(
        pool=pool,
        gemini_api_key=config.get("GEMINI_API_KEY", ""),
        gemini_model=chat_model,
    )

    gmail_status = gmail.get("status", "NOT_CONFIGURED")
    if gmail.get("last_sync_status") == "LAST_SYNC_FAILED" and gmail_status == "CONNECTED":
        gmail_effective = "LAST_SYNC_FAILED"
    else:
        gmail_effective = gmail_status

    return {
        "ssl_monitoring": "Restricted Exact-Host (Port 443)",
        "scheduler": sched["worker_state"],
        "scheduler_state": sched["worker_state"],
        "scheduler_last_run_status": sched["last_run_status"],
        "email_delivery": gmail_effective,
        "gmail_status": gmail_effective,
        "firebase_realtime": fb.get("status", "NOT_CONFIGURED"),
        "web_push": push.get("status", "NOT_CONFIGURED"),
        "fcm": "CONFIGURED" if fb.get("fcm_configured") else "NOT_CONFIGURED",
        "gemini_ai": "CONFIGURED" if ai_cfg else "NOT_CONFIGURED",
        "gemini_model": chat_model,
        "ai_worker_state": (chat_snap.get("worker") or {}).get("state", "STOPPED"),
        "whatsapp_sms": "NOT_CONFIGURED",
        "last_monitoring_run": sched["last_run_display"] or "PENDING",
        "next_scheduled_run": sched["next_scheduled_run_display"] or "NOT_CONFIGURED",
        "details": {
            "gmail": gmail,
            "firebase": fb,
            "push": push,
            "chat": chat_snap if is_admin else {"ai_configured": ai_cfg, "model": chat_model},
            "scheduler": sched,
        },
    }


def _filter_assets_for_user_mysql(pool: Any, user: Any, assets: list[dict[str, Any]], now) -> list[dict[str, Any]]:
    if user_has_all_assets(user):
        return assets
    permitted = AssetAccessRepository(pool=pool).get_permitted_asset_codes_for_user(int(user.id), now=now)
    return [a for a in assets if str(a.get("asset_id") or "") in permitted]


def get_overview_payload_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    user: Any,
    request_url: str | None = None,
) -> dict[str, Any]:
    now = utc_now()
    is_admin = getattr(user, "role", None) in ADMIN_ROLES
    wb_repo = WorkbookRepository(pool=pool)
    threshold_days = _get_threshold_days_mysql(pool, config, wb_repo=wb_repo)
    active_wb = wb_repo.get_active_workbook(now=now)
    integrations = _build_integrations_map_mysql(pool=pool, config=config, user=user, request_url=request_url)
    retention = {"retention_days": int(config.get("RETENTION_DAYS", 10) or 10), "backend": "mysql"}

    if active_wb is None:
        return {
            "has_active_workbook": False,
            "message": "No active workbook is currently uploaded.",
            "system_state": "NO_ACTIVE_WORKBOOK",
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

    wb_id = str(active_wb["id"])
    all_assets = AssetRepository(pool=pool).list_by_workbook(wb_id, now=now)
    all_assets_flag = user_has_all_assets(user)
    permitted_codes = (
        None
        if all_assets_flag
        else AssetAccessRepository(pool=pool).get_permitted_asset_codes_for_user(int(user.id), now=now)
    )
    assets = (
        all_assets
        if all_assets_flag
        else [a for a in all_assets if str(a.get("asset_id") or "") in (permitted_codes or set())]
    )

    domain_counts = _empty_status_counts()
    ssl_counts = _empty_status_counts()
    upcoming: list[dict[str, Any]] = []
    urgent = 0

    for a in assets:
        st = compute_asset_statuses(_asset_to_ns(a), threshold_days=threshold_days)
        d_status = st["domain"]["status"]
        s_status = st["ssl"]["status"]
        domain_counts[d_status] = domain_counts.get(d_status, 0) + 1
        ssl_counts[s_status] = ssl_counts.get(s_status, 0) + 1
        if d_status in {STATUS_EXPIRED, STATUS_RENEWAL_UPCOMING} or s_status in {STATUS_EXPIRED, STATUS_RENEWAL_UPCOMING}:
            urgent += 1
            upcoming.append(
                {
                    "asset_id": a.get("asset_id"),
                    "domain_or_subdomain": a.get("domain_or_subdomain"),
                    "organisation": a.get("organisation"),
                    "domain_status": d_status,
                    "ssl_status": s_status,
                    "domain_expiry_date": _iso_date_or_str(a.get("domain_expiry_date")),
                    "ssl_expiry_date": _iso_date_or_str(a.get("ssl_expiry_date")),
                }
            )

    open_pending = PendingUpdateRepository(pool=pool).list_open_for_workbook(wb_id, now=now)
    if not all_assets_flag:
        open_pending = [
            p for p in open_pending if str(p.get("target_asset_code") or "") in (permitted_codes or set())
        ]
    pending_open_count = len(open_pending)

    renewal_rows = VerificationRepository(pool=pool).list_renewal_events_by_workbook(wb_id, now=now)
    if not all_assets_flag:
        renewal_rows = [
            ev for ev in renewal_rows if str(ev.get("asset_code") or "") in (permitted_codes or set())
        ]
    domain_renewals_count = sum(1 for ev in renewal_rows if str(ev.get("renewal_type") or "").upper() == "DOMAIN")
    ssl_renewals_count = sum(1 for ev in renewal_rows if str(ev.get("renewal_type") or "").upper() == "SSL")
    recent_sorted = sorted(
        renewal_rows,
        key=lambda ev: (
            str(ev.get("effective_renewal_date") or ""),
            str(ev.get("created_at") or ""),
        ),
        reverse=True,
    )[:10]
    recent_renewals = [
        {
            "event_id": ev.get("event_id"),
            "asset_code": ev.get("asset_code"),
            "organisation": ev.get("organisation"),
            "hostname_or_root_domain": ev.get("hostname_or_root_domain"),
            "renewal_type": ev.get("renewal_type"),
            "effective_renewal_date": _iso_date_or_str(ev.get("effective_renewal_date")),
            "new_expiry_date": _iso_date_or_str(ev.get("new_expiry_date")),
            "confirmation_status": ev.get("confirmation_status"),
        }
        for ev in recent_sorted
    ]

    recent_activity = []
    if is_admin:
        for log in AuditLogRepository(pool=pool).list_recent(limit=10, now=now):
            recent_activity.append(
                {
                    "id": log.get("id"),
                    "actor_identity": log.get("actor_identity"),
                    "action": log.get("action"),
                    "target_type": log.get("target_type"),
                    "status": log.get("status"),
                    "action_summary": log.get("action_summary"),
                    "timestamp_display": to_ist_display(log.get("timestamp")) if log.get("timestamp") else None,
                }
            )

    return {
        "has_active_workbook": True,
        "system_state": "ACTIVE",
        "threshold_days": threshold_days,
        "retention": retention,
        "integrations": integrations,
        "summary": {
            "total_assets": len(assets),
            "domain_counts": domain_counts,
            "ssl_counts": ssl_counts,
            "pending_open_count": pending_open_count,
            "renewal_events_count": len(renewal_rows),
            "domain_renewals_count": domain_renewals_count,
            "ssl_renewals_count": ssl_renewals_count,
            "urgent_count": urgent,
        },
        "upcoming_expiries": upcoming[:20],
        "recent_renewals": recent_renewals,
        "recent_activity": recent_activity,
    }


def get_assets_payload_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    user: Any,
    q: str = "",
) -> dict[str, Any]:
    now = utc_now()
    wb_repo = WorkbookRepository(pool=pool)
    active_wb = wb_repo.get_active_workbook(now=now)
    if active_wb is None:
        return {"has_active_workbook": False, "items": [], "total": 0}
    threshold_days = _get_threshold_days_mysql(pool, config, wb_repo=wb_repo)
    rows = _filter_assets_for_user_mysql(pool, user, AssetRepository(pool=pool).list_by_workbook(str(active_wb["id"]), now=now), now)
    term = (q or "").strip().lower()
    if term:
        rows = [
            r
            for r in rows
            if term in str(r.get("asset_id") or "").lower()
            or term in str(r.get("domain_or_subdomain") or "").lower()
            or term in str(r.get("organisation") or "").lower()
        ]
    items = []
    for a in rows:
        st = compute_asset_statuses(_asset_to_ns(a), threshold_days=threshold_days)
        items.append(
            {
                "id": a.get("id"),
                "asset_id": a.get("asset_id"),
                "organisation": a.get("organisation"),
                "domain_or_subdomain": a.get("domain_or_subdomain"),
                "asset_type": a.get("asset_type"),
                "domain_expiry_date": _iso_date_or_str(a.get("domain_expiry_date")),
                "ssl_expiry_date": _iso_date_or_str(a.get("ssl_expiry_date")),
                "domain_status": st["domain"]["status"],
                "ssl_status": st["ssl"]["status"],
                "domain_days_remaining": st["domain"]["days_remaining"],
                "ssl_days_remaining": st["ssl"]["days_remaining"],
                "website_status": a.get("website_status"),
            }
        )
    return {"has_active_workbook": True, "items": items, "total": len(items)}


def get_renewals_payload_mysql(
    *,
    pool: Any,
    user: Any,
    renewal_type: str = "",
    q: str = "",
    sort_dir: str = "desc",
    page: int = 1,
    per_page: int = 25,
) -> dict[str, Any]:
    now = utc_now()
    active_wb = WorkbookRepository(pool=pool).get_active_workbook(now=now)
    if active_wb is None:
        return {
            "has_active_workbook": False,
            "error": "No active workbook is currently uploaded.",
        }
    wb_id = str(active_wb["id"])
    all_rows = VerificationRepository(pool=pool).list_renewal_events_by_workbook(wb_id, now=now)
    all_assets_flag = user_has_all_assets(user)
    if not all_assets_flag:
        permitted = AssetAccessRepository(pool=pool).get_permitted_asset_codes_for_user(int(user.id), now=now)
        all_rows = [ev for ev in all_rows if str(ev.get("asset_code") or "") in permitted]

    domain_count = sum(1 for ev in all_rows if str(ev.get("renewal_type") or "").upper() == "DOMAIN")
    ssl_count = sum(1 for ev in all_rows if str(ev.get("renewal_type") or "").upper() == "SSL")

    # Map assets for fallback organisation / hostname fields matching legacy SQLite contract
    assets_by_code = {
        str(a.get("asset_id") or ""): a
        for a in AssetRepository(pool=pool).list_by_workbook(wb_id, now=now)
    }

    filtered = all_rows
    rtype = (renewal_type or "").upper().strip()
    if rtype in ("DOMAIN", "SSL"):
        filtered = [ev for ev in filtered if str(ev.get("renewal_type") or "").upper() == rtype]

    term = (q or "").strip().lower()
    if term:
        filtered = [
            ev
            for ev in filtered
            if any(
                term in str(ev.get(k) or "").lower()
                for k in (
                    "event_id",
                    "asset_code",
                    "organisation",
                    "hostname_or_root_domain",
                    "provider",
                    "authorised_sender",
                )
            )
        ]

    reverse = (sort_dir or "desc").strip().lower() != "asc"
    filtered = sorted(
        filtered,
        key=lambda ev: (
            str(ev.get("effective_renewal_date") or ""),
            str(ev.get("created_at") or ""),
        ),
        reverse=reverse,
    )

    total = len(filtered)
    per_page_safe = max(1, min(int(per_page or 25), 100))
    total_pages = max(1, (total + per_page_safe - 1) // per_page_safe)
    page_safe = max(1, min(int(page or 1), total_pages))
    slice_rows = filtered[(page_safe - 1) * per_page_safe : page_safe * per_page_safe]

    items = []
    for ev in slice_rows:
        linked = assets_by_code.get(str(ev.get("asset_code") or ""))
        items.append(
            {
                "id": ev.get("id"),
                "event_id": ev.get("event_id"),
                "workbook_id": ev.get("workbook_id"),
                "asset_id": ev.get("asset_id"),
                "asset_code": ev.get("asset_code"),
                "organisation": ev.get("organisation") or (linked.get("organisation") if linked else None),
                "hostname_or_root_domain": ev.get("hostname_or_root_domain")
                or (linked.get("domain_or_subdomain") if linked else None),
                "asset_type": ev.get("asset_type"),
                "renewal_type": ev.get("renewal_type"),
                "previous_issue_or_start_date": _iso_date_or_str(ev.get("previous_issue_or_start_date")),
                "previous_expiry_date": _iso_date_or_str(ev.get("previous_expiry_date")),
                "new_issue_or_start_date": _iso_date_or_str(ev.get("new_issue_or_start_date")),
                "new_expiry_date": _iso_date_or_str(ev.get("new_expiry_date")),
                "effective_renewal_date": _iso_date_or_str(ev.get("effective_renewal_date")),
                "source_channel": ev.get("source_channel"),
                "authorised_sender": ev.get("authorised_sender"),
                "verification_method": ev.get("verification_method"),
                "confirmation_status": ev.get("confirmation_status"),
                "provider": ev.get("provider"),
                "renewal_cost": float(ev["renewal_cost"]) if ev.get("renewal_cost") is not None else None,
                "currency": ev.get("currency"),
                "invoice_reference": ev.get("invoice_reference"),
                "pending_update_id": ev.get("pending_update_id"),
                "related_update_code": ev.get("related_update_code"),
                "approved_by_email": ev.get("approved_by_email"),
                "approval_timestamp": _iso_date_or_str(ev.get("approval_timestamp")),
                "notes": ev.get("notes"),
                "created_at": _iso_date_or_str(ev.get("created_at")),
                "expires_at": _iso_date_or_str(ev.get("expires_at")),
            }
        )

    return {
        "has_active_workbook": True,
        "items": items,
        "total": total,
        "page": page_safe,
        "per_page": per_page_safe,
        "total_pages": total_pages,
        "counts": {
            "all": len(all_rows),
            "domain": domain_count,
            "ssl": ssl_count,
        },
        "retention_days": 10,
    }


def get_domains_payload_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    user: Any,
    status_filter: str = "",
    q: str = "",
) -> dict[str, Any]:
    now = utc_now()
    wb_repo = WorkbookRepository(pool=pool)
    active_wb = wb_repo.get_active_workbook(now=now)
    if active_wb is None:
        return {"has_active_workbook": False, "error": "No active workbook is currently uploaded."}

    wb_id = str(active_wb["id"])
    threshold_days = _get_threshold_days_mysql(pool, config, wb_repo=wb_repo)
    all_assets = AssetRepository(pool=pool).list_by_workbook(wb_id, now=now)
    by_pk = {int(a["id"]): a for a in all_assets if a.get("id") is not None}
    rows = _filter_assets_for_user_mysql(pool, user, all_assets, now)

    term = (q or "").strip().lower()
    if term:
        rows = [
            a
            for a in rows
            if any(
                term in str(a.get(k) or "").lower()
                for k in ("asset_id", "domain_or_subdomain", "organisation", "domain_registrar", "dns_provider")
            )
        ]

    counts = _empty_status_counts()
    items: list[dict[str, Any]] = []
    sf = (status_filter or "").strip()
    for asset in rows:
        computed = compute_asset_statuses(_asset_to_ns(asset), threshold_days=threshold_days)
        dom = computed["domain"]
        counts[dom["status"]] = counts.get(dom["status"], 0) + 1
        if sf and dom["status"] != sf:
            continue
        parent = by_pk.get(int(asset["parent_domain_id"])) if asset.get("parent_domain_id") else None
        items.append(
            {
                "asset_id": asset.get("asset_id"),
                "organisation": asset.get("organisation"),
                "domain_or_subdomain": asset.get("domain_or_subdomain"),
                "asset_type": asset.get("asset_type"),
                "is_subdomain": bool(
                    asset.get("parent_domain_id") or "subdomain" in str(asset.get("asset_type") or "").lower()
                ),
                "parent_domain_code": parent.get("asset_id") if parent else None,
                "parent_domain_name": parent.get("domain_or_subdomain") if parent else None,
                "domain_registrar": asset.get("domain_registrar"),
                "dns_provider": asset.get("dns_provider"),
                "original_domain_purchase_date": _iso_date_or_str(asset.get("original_domain_purchase_date")),
                "latest_domain_renewal_start_date": _iso_date_or_str(asset.get("latest_domain_renewal_start_date")),
                "domain_expiry_date": dom["expiry_date"],
                "domain_renewal_cost": float(asset["domain_renewal_cost"])
                if asset.get("domain_renewal_cost") is not None
                else None,
                "domain_currency": asset.get("domain_currency"),
                "domain_renewal_in_progress": bool(asset.get("domain_renewal_in_progress")),
                "days_remaining": dom["days_remaining"],
                "status": dom["status"],
                "urgency_warning": dom["urgency_warning"],
                "urgency_label": dom["urgency_label"],
                "domain_auto_renew": asset.get("domain_auto_renew"),
                "domain_verification_status": asset.get("domain_verification_status") or "Unverified",
            }
        )

    items.sort(key=lambda r: (r["days_remaining"] is None, r["days_remaining"] if r["days_remaining"] is not None else 0))
    return {
        "has_active_workbook": True,
        "can_submit": user_has_permission(user, PERM_SUBMIT_UPDATE),
        "can_approve": user_has_permission(user, PERM_APPROVE_UPDATES),
        "items": items,
        "counts": counts,
        "threshold_days": threshold_days,
    }


def _serialize_monitoring_log_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "run_id": row.get("run_id"),
        "workbook_id": row.get("workbook_id"),
        "asset_id": row.get("asset_id"),
        "hostname": row.get("hostname"),
        "monitoring_type": row.get("monitoring_type"),
        "trigger_source": row.get("trigger_source"),
        "check_timestamp": _iso_date_or_str(row.get("check_timestamp")),
        "check_status": row.get("check_status"),
        "calculated_status": row.get("calculated_status"),
        "days_remaining": row.get("days_remaining"),
        "certificate_issuer": row.get("certificate_issuer"),
        "certificate_subject": row.get("certificate_subject"),
        "certificate_serial_number": row.get("certificate_serial_number"),
        "certificate_fingerprint": row.get("certificate_fingerprint"),
        "certificate_san_names": row.get("certificate_san_names"),
        "certificate_issue_date": _iso_date_or_str(row.get("certificate_issue_date")),
        "certificate_expiry_date": _iso_date_or_str(row.get("certificate_expiry_date")),
        "hostname_verified": row.get("hostname_verified"),
        "hostname_coverage_status": row.get("hostname_coverage_status"),
        "verification_result": row.get("verification_result"),
        "observed_change_detected": bool(row.get("observed_change_detected", False)),
        "pending_update_id": row.get("pending_update_id"),
        "error_message": row.get("error_message"),
    }


def _redact_run_for_user_mysql(run_row: Mapping[str, Any], user: Any) -> dict[str, Any]:
    out = dict(run_row)
    for k in ("started_at", "completed_at", "created_at", "expires_at"):
        if k in out:
            out[k] = _iso_date_or_str(out.get(k))
    if getattr(user, "role", None) not in ADMIN_ROLES:
        out.pop("error_message", None)
    return out


def get_ssl_payload_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    user: Any,
    filters: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    now = utc_now()
    f = filters or {}
    wb_repo = WorkbookRepository(pool=pool)
    active_wb = wb_repo.get_active_workbook(now=now)
    if active_wb is None:
        return {"has_active_workbook": False, "error": "No active workbook is currently uploaded."}

    wb_id = str(active_wb["id"])
    threshold_days = _get_threshold_days_mysql(pool, config, wb_repo=wb_repo)
    all_assets = AssetRepository(pool=pool).list_by_workbook(wb_id, now=now)
    all_assets_flag = user_has_all_assets(user)
    permitted_codes = (
        None
        if all_assets_flag
        else AssetAccessRepository(pool=pool).get_permitted_asset_codes_for_user(int(user.id), now=now)
    )
    assets = (
        all_assets
        if all_assets_flag
        else [a for a in all_assets if str(a.get("asset_id") or "") in (permitted_codes or set())]
    )
    permitted_pks = None if all_assets_flag else [int(a["id"]) for a in assets if a.get("id") is not None]

    mon_repo = MonitoringRepository(pool=pool)
    all_logs = mon_repo.list_logs_for_workbook(wb_id, permitted_asset_pks=permitted_pks, limit=250, now=now)
    latest_ssl_by_asset: dict[int, dict[str, Any]] = {}
    for lg in all_logs:
        if str(lg.get("monitoring_type") or "").upper() in ("SSL", "SSL_INSPECTION", "SSL_INSPECT"):
            aid = lg.get("asset_id")
            if aid is not None and int(aid) not in latest_ssl_by_asset:
                latest_ssl_by_asset[int(aid)] = lg

    open_pending = PendingUpdateRepository(pool=pool).list_open_for_workbook(wb_id, now=now)
    open_ssl_pending_asset_ids = {
        int(p["asset_id"])
        for p in open_pending
        if p.get("asset_id") is not None and str(p.get("update_type") or "").upper() == "SSL"
    }

    q_lower = str(f.get("q") or "").strip().lower()
    org_filter = str(f.get("organisation") or "").strip()
    status_filter = str(f.get("status") or "").strip()
    res_filter = str(f.get("inspection_result") or "").upper().strip()
    expiring_only = str(f.get("expiring") or "").strip().lower() in ("1", "true", "yes")
    failed_only = str(f.get("failed") or "").strip().lower() in ("1", "true", "yes")

    counts = _empty_status_counts()
    inspection_counts: dict[str, int] = {}
    organisations = sorted({str(a["organisation"]) for a in assets if a.get("organisation")})
    items: list[dict[str, Any]] = []

    for asset in assets:
        aid = int(asset["id"])
        latest = latest_ssl_by_asset.get(aid)
        ssl_info = compute_asset_statuses(_asset_to_ns(asset), threshold_days=threshold_days)["ssl"]
        counts[ssl_info["status"]] = counts.get(ssl_info["status"], 0) + 1
        last_outcome = str(
            (latest.get("check_status") if latest else None)
            or asset.get("ssl_check_status")
            or OUTCOME_NOT_INSPECTED
        ).upper()
        inspection_counts[last_outcome] = inspection_counts.get(last_outcome, 0) + 1

        if org_filter and str(asset.get("organisation") or "") != org_filter:
            continue
        if status_filter and ssl_info["status"] != status_filter:
            continue
        if res_filter and last_outcome != res_filter:
            continue
        if expiring_only and ssl_info["status"] not in (STATUS_RENEWAL_UPCOMING, STATUS_EXPIRED):
            continue
        if failed_only and last_outcome not in (
            "HOSTNAME_MISMATCH",
            "UNTRUSTED_CERT",
            "INVALID_CERT",
            "TLS_ERROR",
            "DNS_ERROR",
            "BLOCKED_NETWORK",
            "FAILED",
        ):
            continue
        if q_lower:
            hay = " ".join(
                str(x or "")
                for x in (
                    asset.get("asset_id"),
                    asset.get("organisation"),
                    asset.get("domain_or_subdomain"),
                    asset.get("ssl_hostname"),
                    asset.get("ssl_provider"),
                    asset.get("ssl_issuer"),
                    latest.get("certificate_issuer") if latest else "",
                    latest.get("certificate_subject") if latest else "",
                )
            ).lower()
            if q_lower not in hay:
                continue

        items.append(
            {
                "asset_id": asset.get("asset_id"),
                "organisation": asset.get("organisation"),
                "domain_or_subdomain": asset.get("domain_or_subdomain"),
                "ssl_hostname": asset.get("ssl_hostname") or asset.get("domain_or_subdomain"),
                "ssl_provider": asset.get("ssl_provider"),
                "ssl_issuer": asset.get("ssl_issuer"),
                "ssl_subject": asset.get("ssl_subject"),
                "ssl_serial_number": asset.get("ssl_serial_number"),
                "ssl_fingerprint": asset.get("ssl_fingerprint"),
                "ssl_san_names": asset.get("ssl_san_names"),
                "ssl_type": asset.get("ssl_type"),
                "ssl_issue_date": _iso_date_or_str(asset.get("ssl_issue_date")),
                "ssl_expiry_date": ssl_info["expiry_date"],
                "days_remaining": ssl_info["days_remaining"],
                "status": ssl_info["status"],
                "urgency_warning": ssl_info["urgency_warning"],
                "ssl_auto_renew": asset.get("ssl_auto_renew"),
                "ssl_verification_status": asset.get("ssl_verification_status") or "Unverified",
                "last_ssl_check": to_ist_display(asset.get("last_ssl_check")) if asset.get("last_ssl_check") else None,
                "ssl_check_status": asset.get("ssl_check_status") or OUTCOME_NOT_INSPECTED,
                "last_inspection_result": last_outcome,
                "verification_result": latest.get("verification_result") if latest else None,
                "hostname_verified": latest.get("hostname_verified") if latest else None,
                "hostname_coverage_status": latest.get("hostname_coverage_status") if latest else None,
                "observed_issuer": latest.get("certificate_issuer") if latest else None,
                "observed_subject": latest.get("certificate_subject") if latest else None,
                "observed_expiry_date": _iso_date_or_str(latest.get("certificate_expiry_date")) if latest else None,
                "observed_fingerprint": latest.get("certificate_fingerprint") if latest else None,
                "observed_serial_number": latest.get("certificate_serial_number") if latest else None,
                "observed_san_names": latest.get("certificate_san_names") if latest else None,
                "last_error_message": latest.get("error_message") if latest else None,
                "observed_change_pending": aid in open_ssl_pending_asset_ids,
                "monitoring_enabled": bool(asset.get("monitoring_enabled")),
            }
        )

    items.sort(key=lambda r: (r["days_remaining"] is None, r["days_remaining"] if r["days_remaining"] is not None else 0))
    sched = _get_scheduler_snapshot_mysql(pool)
    recent_runs = [_redact_run_for_user_mysql(r, user) for r in mon_repo.list_runs(workbook_id=wb_id, limit=10, now=now)]
    can_run = user_has_permission(user, PERM_SUBMIT_UPDATE)

    return {
        "has_active_workbook": True,
        "items": items,
        "counts": counts,
        "inspection_counts": inspection_counts,
        "facets": {
            "organisations": organisations,
            "inspection_results": sorted(
                {
                    "VALID",
                    "EXPIRING",
                    "EXPIRED",
                    "HOSTNAME_MISMATCH",
                    "UNTRUSTED_CERT",
                    "INVALID_CERT",
                    "TLS_ERROR",
                    "DNS_ERROR",
                    "BLOCKED_NETWORK",
                    "NOT_INSPECTED",
                }
            ),
        },
        "monitoring_logs": [_serialize_monitoring_log_dict(lg) for lg in all_logs[:50]],
        "monitoring_runs": recent_runs,
        "can_inspect": can_run,
        "can_run_monitoring": can_run,
        "monitoring_configured": True,
        "reader_mode": "RESTRICTED_EXACT_HOST",
        "scheduler_status": _get_scheduler_badge_text(sched),
        "scheduler": sched,
        "threshold_days": threshold_days,
    }


def get_access_assets_catalog_mysql(*, pool: Any) -> dict[str, Any]:
    now = utc_now()
    active_wb = WorkbookRepository(pool=pool).get_active_workbook(now=now)
    if active_wb is None:
        return {"has_active_workbook": False, "items": []}
    assets = AssetRepository(pool=pool).list_by_workbook(str(active_wb["id"]), now=now)
    assets.sort(key=lambda a: str(a.get("asset_id") or ""))
    return {
        "has_active_workbook": True,
        "items": [
            {
                "asset_id": a.get("asset_id"),
                "domain_or_subdomain": a.get("domain_or_subdomain"),
                "organisation": a.get("organisation"),
            }
            for a in assets
        ],
    }


def get_notifications_payload_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    user: Any,
    summary_only: bool = False,
    status_filter: str = "",
    channel_filter: str = "",
    request_url: str | None = None,
) -> dict[str, Any]:
    is_admin = getattr(user, "role", None) in ADMIN_ROLES
    push_repo = NotificationRepository(pool=pool)
    counts = push_repo.count_deliveries_by_status(user_id=int(user.id), include_all=is_admin)
    gmail = get_gmail_status_snapshot_mysql(pool=pool, config=config, include_admin_details=is_admin)
    push = get_push_status_snapshot_mysql(pool=pool, config=config, user=user, include_admin_details=is_admin, request_url=request_url)
    sched = _get_scheduler_snapshot_mysql(pool)
    summary = {
        "total": counts.get("total", 0),
        "unread_count": counts.get("PENDING", 0) + counts.get("FAILED", 0),
        "counts": counts,
        "has_active_workbook": WorkbookRepository(pool=pool).get_active_workbook() is not None,
        "email_configured": bool(gmail.get("status") == "CONNECTED" and gmail.get("email_delivery_enabled")),
        "gmail_status": gmail.get("status"),
        "push_configured": bool(push.get("configured")),
        "push_status": push.get("status"),
        "sms_whatsapp_configured": False,
        "scheduler_configured": sched["scheduler_enabled"],
        "scheduler_state": sched["worker_state"],
    }
    if summary_only:
        return {"summary": summary}
    rows = push_repo.list_deliveries(
        user_id=int(user.id),
        include_all=is_admin,
        status_filter=status_filter,
        channel_filter=channel_filter,
        limit=200,
    )
    return {"summary": summary, "items": rows}


def get_audit_payload_mysql(*, pool: Any, tab: str = "audit", q: str = "") -> dict[str, Any]:
    now = utc_now()
    if tab == "conversations":
        rows = ConversationRepository(pool=pool).list_conversations_for_owner(
            owner_user_id=0,
            is_admin=True,
            q=q or None,
            now=now,
        )
        return {"tab": "conversations", "items": rows, "total": len(rows), "retention_days": 10}
    rows = AuditLogRepository(pool=pool).list_recent(limit=250, now=now)
    term = (q or "").strip().lower()
    if term:
        rows = [
            r
            for r in rows
            if term in str(r.get("actor_identity") or "").lower()
            or term in str(r.get("action") or "").lower()
            or term in str(r.get("action_summary") or "").lower()
        ]
    return {"tab": "audit", "items": rows, "total": len(rows), "retention_days": 10}


def get_settings_payload_mysql(
    *,
    pool: Any,
    config: dict[str, Any],
    user: Any,
    request_url: str | None = None,
) -> dict[str, Any]:
    is_admin = getattr(user, "role", None) in ADMIN_ROLES
    integrations = _build_integrations_map_mysql(pool=pool, config=config, user=user, request_url=request_url)
    wb = WorkbookRepository(pool=pool).get_active_workbook()
    return {
        "settings": {
            "expiry_warning_threshold_days": str(config.get("EXPIRY_WARNING_THRESHOLD_DAYS", 15)),
            "retention_period_days": str(config.get("RETENTION_DAYS", 10)),
            "default_timezone": "Asia/Kolkata",
            "daily_monitoring_time": str(config.get("DAILY_MONITORING_TIME_IST", "09:00")),
            "workbook_active_state": "ACTIVE" if wb is not None else "NO_ACTIVE_WORKBOOK",
        },
        "workbook": {"has_active_workbook": wb is not None},
        "retention": {"retention_days": int(config.get("RETENTION_DAYS", 10) or 10), "backend": "mysql"},
        "scheduler": integrations["details"]["scheduler"],
        "gmail": integrations["details"]["gmail"],
        "firebase": integrations["details"]["firebase"],
        "push": integrations["details"]["push"],
        "integrations": {
            "ssl_active_scanning": "Restricted Exact-Host (Port 443)",
            "background_scheduler": integrations["scheduler"],
            "gmail_oauth": integrations["gmail_status"],
            "firebase_realtime": integrations["firebase_realtime"],
            "web_push": integrations["web_push"],
            "fcm": integrations["fcm"],
            "whatsapp_sms": "NOT_CONFIGURED",
            "gemini_ai": integrations["gemini_ai"],
            "automated_backups": "NOT_CONFIGURED",
        },
        "can_manage": is_admin,
        "user_role": getattr(user, "role", None),
    }


def get_admin_health_summary_mysql(*, pool: Any, config: dict[str, Any]) -> dict[str, Any]:
    """Comprehensive admin-only operational health overview across all Phase 4.1–4.7 systems."""
    bg_repo = BackgroundJobRepository(pool=pool)
    failed_jobs = bg_repo.list_jobs(status="FAILED", limit=25)
    queued_jobs = bg_repo.list_jobs(status="QUEUED", limit=25)
    email_worker = get_email_worker_status_snapshot_mysql(pool=pool)
    email_counts = GmailRepository(pool=pool).count_deliveries_by_status()
    push_counts = NotificationRepository(pool=pool).count_deliveries_by_status(include_all=True)
    chat_snap = get_chat_monitor_snapshot_mysql(
        pool=pool,
        gemini_api_key=config.get("GEMINI_API_KEY", ""),
        gemini_model=config.get("GEMINI_CHAT_MODEL", DEFAULT_GEMINI_CHAT_MODEL),
    )
    return {
        "scheduler": _get_scheduler_snapshot_mysql(pool),
        "email_worker": email_worker,
        "email_deliveries": email_counts,
        "push_deliveries": push_counts,
        "chat": chat_snap,
        "background_jobs": {
            "failed_count": len(failed_jobs),
            "queued_count": len(queued_jobs),
            "recent_failed": failed_jobs[:10],
        },
        "gmail": get_gmail_status_snapshot_mysql(pool=pool, config=config, include_admin_details=True),
        "firebase": get_firebase_status_snapshot(pool=pool, config=config, include_admin_details=True),
    }
