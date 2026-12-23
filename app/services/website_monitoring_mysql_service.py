"""Phase 4.3 — Pure-PyMySQL Website Availability Monitoring service (zero SQLAlchemy).

Enforces:
- Strictly checks ONLY the `website_url` stored on an active workbook asset record.
- Never accepts arbitrary user-supplied URLs or crawls sites/subdomains.
- Deduplicates checks per `(workbook_id, asset_id, run_id_or_day)` so multiple
  users sharing access to an asset do not trigger repeated requests.
- Persists idempotent results in `monitoring_logs` capped to 10-day retention.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from typing import Any, Mapping

from app.repositories.asset_repository import AssetRepository
from app.repositories.monitoring_repository import MonitoringRepository
from app.repositories.workbook_repository import WorkbookRepository
from app.services.monitoring_core import SOURCE_MANUAL
from app.services.website_monitor_core import (
    AVAIL_AVAILABLE,
    AVAIL_SKIPPED,
    DEFAULT_MAX_REDIRECTS,
    DEFAULT_TIMEOUT_SECONDS,
    WebsiteCheckResult,
    check_website_availability,
)
from app.utils.time_utils import IST, ensure_utc, utc_now
from database.transaction import transaction

TYPE_WEBSITE_AVAILABILITY = "WEBSITE_AVAILABILITY"


def _cap_expiry(*candidates: dt.datetime | None) -> dt.datetime:
    base = utc_now() + dt.timedelta(days=10)
    valid = [ensure_utc(c) for c in candidates if c is not None]
    return min(valid) if valid else base


def _make_idem_key(workbook_id: str, asset_pk: int, url: str, scope: str) -> str:
    raw = f"{TYPE_WEBSITE_AVAILABILITY}:{workbook_id}:{asset_pk}:{url}:{scope}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:64]


def check_website_for_asset_mysql(
    pool: Any,
    *,
    workbook_id: str,
    asset_pk: int,
    run_id: str | None = None,
    trigger_source: str = SOURCE_MANUAL,
    requested_by_user_id: int | None = None,
    app_config: Mapping[str, Any] | None = None,
    checker_fn: Any | None = None,
    include_phase4_columns: bool = True,
) -> dict[str, Any]:
    """Run one SSRF-safe availability check for the asset's stored website_url."""
    wb_repo = WorkbookRepository(pool)
    asset_repo = AssetRepository(pool)
    mon_repo = MonitoringRepository(pool)

    wb = wb_repo.find_by_id(workbook_id)
    if not wb or not wb.get("is_active") or str(wb.get("state") or "").upper() != "ACTIVE":
        return {"skipped": True, "error_code": "NO_ACTIVE_WORKBOOK", "error_message": "No active workbook."}

    asset = asset_repo.find_by_id(asset_pk, workbook_id=workbook_id)
    if not asset:
        return {"skipped": True, "error_code": "ASSET_NOT_FOUND", "error_message": "Asset not found or expired."}

    stored_url = str(asset.get("website_url") or "").strip()
    now = utc_now()
    today_ist = now.astimezone(IST).date()
    cfg = dict(app_config or {})

    timeout = float(cfg.get("WEBSITE_CHECK_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS))
    max_redirects = int(cfg.get("WEBSITE_CHECK_MAX_REDIRECTS", DEFAULT_MAX_REDIRECTS))

    if not stored_url:
        result = WebsiteCheckResult(
            requested_url="",
            final_safe_url=None,
            availability_status=AVAIL_SKIPPED,
            error_classification="NO_WEBSITE_URL",
            error_message="No website URL is recorded for this asset.",
        )
    else:
        run_check = checker_fn or check_website_availability
        result = run_check(stored_url, timeout=timeout, max_redirects=max_redirects)

    scope = run_id or today_ist.isoformat()
    idem_key = _make_idem_key(workbook_id, int(asset["id"]), stored_url, scope)
    exp_ts = _cap_expiry(now + dt.timedelta(days=10), wb.get("expires_at"), asset.get("expires_at"))

    with transaction(pool) as conn:
        log_id, inserted = mon_repo.insert_observation_log(
            {
                "run_id": run_id,
                "monitoring_type": TYPE_WEBSITE_AVAILABILITY,
                "trigger_source": trigger_source,
                "workbook_id": workbook_id,
                "asset_id": int(asset["id"]),
                "hostname": str(asset.get("domain_or_subdomain") or "not-recorded")[:255],
                "started_at": now,
                "completed_at": utc_now(),
                "check_timestamp": now,
                "check_status": result.availability_status,
                "verification_result": result.availability_status,
                "requested_by_user_id": requested_by_user_id,
                "error_message": result.error_message,
                "expires_at": exp_ts,
                "idempotency_key": idem_key,
                "observation_source": "HTTP_AVAILABILITY",
                "confidence_status": "CONFIRMED" if result.availability_status == AVAIL_AVAILABLE else "UNAVAILABLE",
                "requested_url": stored_url or None,
                "final_safe_url": result.final_safe_url,
                "http_status_code": result.http_status_code,
                "response_time_ms": result.response_time_ms,
                "availability_status": result.availability_status,
                "error_classification": result.error_classification,
                "redirect_count": result.redirect_count,
            },
            include_phase4_columns=include_phase4_columns,
            now=now,
            connection=conn,
        )

    return {
        "asset_id": str(asset["asset_id"]),
        "requested_url": stored_url or None,
        "final_safe_url": result.final_safe_url,
        "availability_status": result.availability_status,
        "http_status_code": result.http_status_code,
        "response_time_ms": result.response_time_ms,
        "redirect_count": result.redirect_count,
        "error_classification": result.error_classification,
        "error_message": result.error_message,
        "log_id": log_id,
        "inserted": inserted,
    }
