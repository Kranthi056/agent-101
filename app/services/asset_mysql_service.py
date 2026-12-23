"""Pure-PyMySQL asset management service (Phase 3 — zero SQLAlchemy imports).

Preserves:
- Role-based & per-asset access scoping (`AssetAccessRepository`).
- Independent domain and SSL expiry status calculation using Asia/Kolkata calendar date
  and configurable inclusive warning threshold (default: 15 days).
- Exact `/api/assets` and `/api/assets/<asset_code>` JSON contracts.
- Immutable `original_domain_purchase_date` once set.
- Multi-label registered root domain relationship validation.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from typing import Any, Mapping

from app.repositories.asset_access_repository import AssetAccessRepository
from app.repositories.asset_relationship_repository import AssetRelationshipRepository
from app.repositories.asset_repository import AssetRepository
from app.repositories.pending_update_repository import PendingUpdateRepository
from app.repositories.verification_repository import VerificationRepository
from app.repositories.workbook_repository import WorkbookRepository
from app.services.custom_field_mysql_service import get_custom_field_map_for_assets_mysql
from app.services.status_service import DEFAULT_WARNING_THRESHOLD_DAYS, compute_asset_statuses
from app.services.workbook_schema_core import extract_registered_root_domain
from app.utils.time_utils import to_ist_display, utc_now
from database.transaction import transaction

ADMIN_ROLES = frozenset({"SUPER_ADMIN", "ADMIN"})


class AssetMySQLError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _iso(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, (dt.date, dt.datetime)):
        return val.isoformat()
    return str(val)


def _num(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _get_threshold_days(pool: Any, explicit: int | None = None) -> int:
    if explicit is not None:
        return max(0, int(explicit))
    wb_repo = WorkbookRepository(pool=pool)
    raw = wb_repo.get_system_setting("expiry_warning_threshold_days", default=str(DEFAULT_WARNING_THRESHOLD_DAYS))
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_WARNING_THRESHOLD_DAYS


def _is_admin(user: Any) -> bool:
    return bool(user is not None and getattr(user, "role", None) in ADMIN_ROLES)


def _get_permitted_codes_for_user(pool: Any, user: Any, now: dt.datetime | None = None) -> set[str] | None:
    """Return None for admins (unrestricted), or explicit set of permitted asset_codes."""
    if _is_admin(user):
        return None
    uid = getattr(user, "id", None)
    if uid is None:
        return set()
    return AssetAccessRepository(pool=pool).get_permitted_asset_codes_for_user(int(uid), now=now)


def serialize_asset_row_mysql(
    asset: Mapping[str, Any],
    computed: dict[str, Any] | None = None,
    *,
    threshold_days: int = DEFAULT_WARNING_THRESHOLD_DAYS,
    reference_date: dt.date | None = None,
) -> dict[str, Any]:
    if computed is None:
        proxy = SimpleNamespace(
            domain_expiry_date=asset.get("domain_expiry_date"),
            domain_renewal_in_progress=bool(asset.get("domain_renewal_in_progress")),
            ssl_expiry_date=asset.get("ssl_expiry_date"),
            ssl_renewal_in_progress=bool(asset.get("ssl_renewal_in_progress")),
        )
        computed = compute_asset_statuses(proxy, threshold_days=threshold_days, reference_date=reference_date)

    dom = computed["domain"]
    ssl = computed["ssl"]
    return {
        "id": asset.get("id"),
        "asset_id": asset.get("asset_id"),
        "serial_number": asset.get("serial_number"),
        "organisation": asset.get("organisation"),
        "domain_or_subdomain": asset.get("domain_or_subdomain"),
        "asset_type": asset.get("asset_type"),
        "parent_domain_id": asset.get("parent_domain_id"),
        "parent_registered_root_domain": asset.get("parent_registered_root_domain"),
        "record_owner": asset.get("record_owner"),
        "domain_registrar": asset.get("domain_registrar"),
        "domain_purchase_date": _iso(asset.get("domain_purchase_date")),
        "original_domain_purchase_date": _iso(asset.get("original_domain_purchase_date")),
        "domain_purchase_cost": _num(asset.get("domain_purchase_cost")),
        "domain_renewal_cost": _num(asset.get("domain_renewal_cost")),
        "latest_domain_renewal_start_date": _iso(asset.get("latest_domain_renewal_start_date")),
        "domain_expiry_date": _iso(asset.get("domain_expiry_date")),
        "domain_auto_renew": asset.get("domain_auto_renew"),
        "domain_expiry_notification": asset.get("domain_expiry_notification"),
        "domain_renewal_in_progress": bool(asset.get("domain_renewal_in_progress")),
        "domain_status": dom["status"],
        "domain_days_remaining": dom["days_remaining"],
        "domain_urgency_warning": dom["urgency_warning"],
        "domain_urgency_label": dom["urgency_label"],
        "ssl_provider": asset.get("ssl_provider"),
        "ssl_issue_date": _iso(asset.get("ssl_issue_date")),
        "ssl_cost": _num(asset.get("ssl_cost")),
        "ssl_expiry_date": _iso(asset.get("ssl_expiry_date")),
        "ssl_hostname": asset.get("ssl_hostname"),
        "ssl_renewal_in_progress": bool(asset.get("ssl_renewal_in_progress")),
        "ssl_status": ssl["status"],
        "ssl_days_remaining": ssl["days_remaining"],
        "ssl_urgency_warning": ssl["urgency_warning"],
        "ssl_urgency_label": ssl["urgency_label"],
        "website_system": asset.get("website_system"),
        "website_url": asset.get("website_url"),
        "last_ssl_check": to_ist_display(asset.get("last_ssl_check")) if isinstance(asset.get("last_ssl_check"), dt.datetime) else asset.get("last_ssl_check"),
        "ssl_check_status": asset.get("ssl_check_status"),
        "domain_verification_status": asset.get("domain_verification_status") or "Unverified",
        "ssl_verification_status": asset.get("ssl_verification_status") or "Unverified",
        "verification_status": asset.get("verification_status") or "Unverified",
        "verification_source": asset.get("verification_source"),
        "last_independently_verified_at": to_ist_display(asset.get("last_independently_verified_at")) if isinstance(asset.get("last_independently_verified_at"), dt.datetime) else asset.get("last_independently_verified_at"),
        "monitoring_enabled": bool(asset.get("monitoring_enabled")),
        "missing_fields": asset.get("missing_fields"),
        "notes": asset.get("notes"),
        "extra_fields": dict(asset.get("extra_fields_json") or {}),
    }


def list_assets_mysql(
    *,
    pool: Any,
    user: Any,
    workbook_id: str,
    q: str = "",
    organisation: str = "",
    domain_status: str = "",
    ssl_status: str = "",
    asset_type: str = "",
    sort_by: str = "domain_or_subdomain",
    sort_dir: str = "asc",
    page: int = 1,
    per_page: int = 25,
    threshold_days: int | None = None,
    reference_date: dt.date | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Return exact `/api/assets` response contract scoped strictly to user permissions."""
    ts = now or utc_now()
    permitted = _get_permitted_codes_for_user(pool, user, now=ts)
    asset_repo = AssetRepository(pool=pool)

    all_permitted = asset_repo.list_by_workbook(
        workbook_id,
        permitted_asset_codes=permitted,
        now=ts,
    )
    organisations = sorted({str(a["organisation"]) for a in all_permitted if a.get("organisation")})
    asset_types = sorted({str(a["asset_type"]) for a in all_permitted if a.get("asset_type")})

    rows = asset_repo.list_by_workbook(
        workbook_id,
        search=q or None,
        organisation=organisation or None,
        asset_type=asset_type or None,
        permitted_asset_codes=permitted,
        now=ts,
    )
    cf_map = get_custom_field_map_for_assets_mysql(
        pool=pool,
        asset_ids=[int(a["id"]) for a in rows if a.get("id") is not None],
        approved_only=True,
        now=ts,
    )
    eff_threshold = _get_threshold_days(pool, threshold_days)

    serialized: list[dict[str, Any]] = []
    for asset in rows:
        row_data = serialize_asset_row_mysql(
            asset,
            threshold_days=eff_threshold,
            reference_date=reference_date,
        )
        if domain_status and row_data["domain_status"] != domain_status:
            continue
        if ssl_status and row_data["ssl_status"] != ssl_status:
            continue
        row_data["custom_fields"] = cf_map.get(int(asset["id"]), {})
        serialized.append(row_data)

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
    serialized.sort(key=key_fn, reverse=(str(sort_dir).lower() == "desc"))

    safe_page = max(1, int(page))
    safe_per_page = max(1, min(int(per_page), 100))
    total = len(serialized)
    start = (safe_page - 1) * safe_per_page

    return {
        "has_active_workbook": True,
        "items": serialized[start : start + safe_per_page],
        "total": total,
        "page": safe_page,
        "per_page": safe_per_page,
        "total_pages": max(1, (total + safe_per_page - 1) // safe_per_page),
        "threshold_days": eff_threshold,
        "facets": {
            "organisations": organisations,
            "asset_types": asset_types,
        },
    }


def get_asset_detail_mysql(
    *,
    pool: Any,
    user: Any,
    workbook_id: str,
    asset_code: str,
    threshold_days: int | None = None,
    reference_date: dt.date | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Return exact `/api/assets/<asset_code>` payload with RBAC check & retention-scoped history."""
    ts = now or utc_now()
    code = (asset_code or "").strip()
    if not _is_admin(user):
        uid = getattr(user, "id", None)
        if uid is None or not AssetAccessRepository(pool=pool).user_has_asset_access(int(uid), code, now=ts):
            raise AssetMySQLError("Access denied for this asset.", 403)

    asset_repo = AssetRepository(pool=pool)
    asset = asset_repo.find_by_code(workbook_id, code, now=ts)
    if asset is None:
        raise AssetMySQLError("Asset not found in the active workbook.", 404)

    eff_threshold = _get_threshold_days(pool, threshold_days)
    payload = serialize_asset_row_mysql(asset, threshold_days=eff_threshold, reference_date=reference_date)
    cf_map = get_custom_field_map_for_assets_mysql(
        pool=pool,
        asset_ids=[int(asset["id"])],
        approved_only=True,
        now=ts,
    )
    renewals = VerificationRepository(pool=pool).list_renewal_events_by_asset(
        workbook_id, asset["asset_id"], limit=10, now=ts
    )
    pending = PendingUpdateRepository(pool=pool).list_by_asset_code(
        workbook_id, asset["asset_id"], limit=10, now=ts
    )
    payload["custom_fields"] = cf_map.get(int(asset["id"]), {})
    payload["recent_renewals"] = [
        {**r, "effective_renewal_date": _iso(r.get("effective_renewal_date")), "new_expiry_date": _iso(r.get("new_expiry_date"))}
        for r in renewals
    ]
    payload["recent_pending"] = [
        {**p, "received_at": _iso(p.get("received_at")), "parsed_expiry_date": _iso(p.get("parsed_expiry_date"))}
        for p in pending
    ]
    return {"asset": payload}


def link_asset_parent_mysql(
    *,
    pool: Any,
    user: Any,
    workbook_id: str,
    child_asset_pk: int,
    parent_asset_pk: int,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    if not _is_admin(user):
        raise AssetMySQLError("Administrator permissions required to modify asset relationships.", 403)
    ts = now or utc_now()
    rel_repo = AssetRelationshipRepository(pool=pool)
    with transaction(pool=pool) as conn:
        rel_repo.set_parent_domain_link(
            child_asset_pk,
            parent_asset_pk,
            workbook_id,
            require_matching_root_domain=True,
            now=ts,
            connection=conn,
        )
        return rel_repo.get_parent_and_children(child_asset_pk, workbook_id, now=ts, connection=conn)


def update_asset_fields_mysql(
    *,
    pool: Any,
    user: Any,
    workbook_id: str,
    asset_code: str,
    updates: Mapping[str, Any],
    expected_version: int | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    if not _is_admin(user):
        raise AssetMySQLError("Administrator permissions required to update asset fields.", 403)
    ts = now or utc_now()
    asset_repo = AssetRepository(pool=pool)
    with transaction(pool=pool) as conn:
        asset = asset_repo.find_by_code(workbook_id, asset_code, now=ts, connection=conn)
        if asset is None:
            raise AssetMySQLError("Asset not found in the active workbook.", 404)
        clean = dict(updates)
        if "domain_or_subdomain" in clean and clean["domain_or_subdomain"]:
            clean["parent_registered_root_domain"] = extract_registered_root_domain(str(clean["domain_or_subdomain"]))
        # Enforce immutable original_domain_purchase_date
        if asset.get("original_domain_purchase_date") is not None:
            clean.pop("original_domain_purchase_date", None)
            clean.pop("domain_purchase_date", None)
        changed = asset_repo.update_approved_fields(
            int(asset["id"]),
            workbook_id,
            clean,
            expected_version=expected_version,
            preserve_immutable_purchase_date=True,
            now=ts,
            connection=conn,
        )
        if expected_version is not None and changed == 0:
            raise AssetMySQLError("Asset was modified concurrently; please reload and try again.", 409)
        reloaded = asset_repo.find_by_id(int(asset["id"]), workbook_id=workbook_id, now=ts, connection=conn)
        eff_threshold = _get_threshold_days(pool)
        return serialize_asset_row_mysql(reloaded or asset, threshold_days=eff_threshold)
