"""Pure-PyMySQL domain registration renewal service (Phase 4.8.2 — zero SQLAlchemy imports).

Mirrors `app/services/domain_renewal_service.py` validation, security, and API contracts:
- Strictly manages domain registration renewal dates, registrar, cost, auto-renew, and references.
- Never modifies SSL certificate expiry dates or SSL renewal statuses.
- Never overwrites immutable `original_domain_purchase_date`.
- Treats subdomains conservatively: requires explicit confirmation of independent registration.
- Enforces RBAC, asset-scope restrictions, self-approval denial, atomic conditional claiming,
  stale-expiry snapshot protection, and duplicate renewal-event prevention.
- Preserves strict 10-day retention capped to parent workbook/user/asset expiry.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any, Mapping

from app.repositories.asset_repository import AssetRepository
from app.repositories.authorization_repository import AuthorizationRepository
from app.repositories.pending_update_repository import (
    TERMINAL_PENDING_STATUSES as REPO_TERMINAL_PENDING_STATUSES,
    PendingUpdateRepository,
)
from app.repositories.verification_repository import VerificationRepository
from app.repositories.workbook_repository import WorkbookRepository
from app.services.audit_mysql_service import record_audit_event_mysql
from app.services.authorization_mysql_service import (
    PERM_APPROVE_UPDATES,
    PERM_SUBMIT_UPDATE,
    get_permitted_asset_codes_for_user,
    user_can_access_asset,
    user_has_all_assets,
    user_has_permission,
)
from app.services.status_service import (
    DEFAULT_WARNING_THRESHOLD_DAYS,
    compute_asset_statuses,
    get_today_ist,
)
from app.utils.time_utils import compute_expiry, ensure_utc, to_ist_display, utc_now
from database.exceptions import DatabaseQueryError
from database.transaction import transaction

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{2,10}$")
_MAX_COST = Decimal("999999999.99")

_OPEN_PENDING_STATUSES = frozenset(
    {"RECEIVED", "PARSED", "NEEDS_CLARIFICATION", "PENDING_CONFIRMATION", "PENDING"}
)
_TERMINAL_PENDING_STATUSES = frozenset(REPO_TERMINAL_PENDING_STATUSES) | frozenset({"APPROVED"})

ALLOWED_SUBMISSION_FIELDS = frozenset(
    {
        "asset_id",
        "proposed_expiry_date",
        "renewal_date",
        "domain_registrar",
        "renewal_cost",
        "currency",
        "domain_auto_renew",
        "transaction_reference",
        "evidence_reference",
        "remarks",
        "mark_renewal_in_progress",
        "confirm_independent_registration",
    }
)

_ALLOWED_AUTO_RENEW_MAP = {
    "enabled": "Enabled",
    "on": "Enabled",
    "yes": "Enabled",
    "true": "Enabled",
    "disabled": "Disabled",
    "off": "Disabled",
    "no": "Disabled",
    "false": "Disabled",
    "unknown": "Unknown",
}


class DomainRenewalMySQLError(Exception):
    """Domain renewal workflow error with HTTP status and machine-readable code."""

    def __init__(self, message: str, status_code: int = 400, code: str = "INVALID_REQUEST"):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _clean_text(raw: Any, field_label: str, max_len: int) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise DomainRenewalMySQLError(f"{field_label} must be text.", 400, "INVALID_FIELD_TYPE")
    if "\x00" in raw:
        raise DomainRenewalMySQLError(f"{field_label} contains invalid characters.", 400, "INVALID_CHARACTER")
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", raw).strip()
    if not cleaned:
        return None
    if len(cleaned) > max_len:
        raise DomainRenewalMySQLError(
            f"{field_label} exceeds the maximum length of {max_len} characters.",
            400,
            "FIELD_TOO_LONG",
        )
    return cleaned


def _parse_iso_date(raw: Any, field_label: str, required: bool = False) -> dt.date | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if required:
            raise DomainRenewalMySQLError(f"{field_label} is required (YYYY-MM-DD).", 400, "MISSING_DATE")
        return None
    if isinstance(raw, dt.date) and not isinstance(raw, dt.datetime):
        return raw
    if not isinstance(raw, str):
        raise DomainRenewalMySQLError(f"{field_label} must be a YYYY-MM-DD string.", 400, "INVALID_DATE")
    cleaned = raw.strip()
    if not _ISO_DATE_RE.match(cleaned):
        raise DomainRenewalMySQLError(f"{field_label} must use YYYY-MM-DD format.", 400, "INVALID_DATE")
    try:
        return dt.date.fromisoformat(cleaned)
    except ValueError as exc:
        raise DomainRenewalMySQLError(f"{field_label} is not a valid calendar date.", 400, "INVALID_DATE") from exc


def _parse_optional_cost(raw: Any) -> Decimal | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, bool):
        raise DomainRenewalMySQLError("Renewal cost must be a non-negative number.", 400, "INVALID_COST")
    try:
        dec = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise DomainRenewalMySQLError("Renewal cost must be a valid decimal number.", 400, "INVALID_COST") from exc
    if not dec.is_finite() or dec < Decimal("0") or dec > _MAX_COST:
        raise DomainRenewalMySQLError("Renewal cost must be between 0 and 999,999,999.99.", 400, "INVALID_COST")
    return dec.quantize(Decimal("0.01"))


def _parse_optional_currency(raw: Any) -> str | None:
    cleaned = _clean_text(raw, "Currency", 10)
    if cleaned is None:
        return None
    upper = cleaned.upper()
    if not _CURRENCY_RE.match(upper):
        raise DomainRenewalMySQLError(
            "Currency must be a valid alphabetic code (e.g., INR, USD).", 400, "INVALID_CURRENCY"
        )
    return upper


def _parse_optional_auto_renew(raw: Any) -> str | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, bool):
        return "Enabled" if raw else "Disabled"
    cleaned = _clean_text(raw, "Auto-renew status", 32)
    if cleaned is None:
        return None
    mapped = _ALLOWED_AUTO_RENEW_MAP.get(cleaned.lower())
    if mapped is None:
        raise DomainRenewalMySQLError(
            "Auto-renew status must be Enabled, Disabled, Yes, No, or Unknown.",
            400,
            "INVALID_AUTO_RENEW",
        )
    return mapped


def _parse_bool(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in ("true", "1", "yes"):
            return True
        if val in ("false", "0", "no", ""):
            return False
    raise DomainRenewalMySQLError("Boolean flag must be true or false.", 400, "INVALID_BOOLEAN")


def _iso(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, (dt.datetime, dt.date)):
        return val.isoformat()
    text = str(val).strip()
    return text or None


def _is_subdomain_asset(asset: Mapping[str, Any]) -> bool:
    if asset.get("parent_domain_id") is not None:
        return True
    atype = str(asset.get("asset_type") or "").lower()
    return "subdomain" in atype


def _cap_expiry(base: dt.datetime, *parents: Any) -> dt.datetime:
    capped = ensure_utc(base) or compute_expiry(utc_now(), 10)
    for parent in parents:
        if parent is None:
            continue
        raw_exp = parent.get("expires_at") if isinstance(parent, Mapping) else getattr(parent, "expires_at", None)
        if raw_exp is None:
            continue
        p_utc = ensure_utc(raw_exp)
        if p_utc is not None and p_utc < capped:
            capped = p_utc
    return capped


def _is_user_active_non_expired(user: Any, now: dt.datetime) -> bool:
    if user is None or not getattr(user, "is_active", False):
        return False
    ret_status = str(getattr(user, "retention_status", "ACTIVE") or "ACTIVE").upper()
    del_status = str(getattr(user, "scheduled_deletion_status", "SCHEDULED") or "SCHEDULED").upper()
    if ret_status != "ACTIVE" or del_status == "DELETED":
        return False
    exp = getattr(user, "expires_at", None)
    if exp is not None:
        exp_utc = ensure_utc(exp)
        if exp_utc is not None and exp_utc <= now:
            return False
    return True


def _resolve_threshold_days(wb_repo: WorkbookRepository, config: Mapping[str, Any] | None = None, connection: Any | None = None) -> int:
    fallback = int((config or {}).get("EXPIRY_WARNING_THRESHOLD_DAYS", DEFAULT_WARNING_THRESHOLD_DAYS) or DEFAULT_WARNING_THRESHOLD_DAYS)
    try:
        raw = wb_repo.get_system_setting(
            "expiry_warning_threshold_days",
            default=str(fallback),
            connection=connection,
        )
        if raw is not None and str(raw).strip():
            return max(0, int(raw))
    except Exception:
        pass
    return max(0, fallback)


def _compute_statuses_for_row(asset_row: Mapping[str, Any], threshold_days: int) -> dict[str, Any]:
    return compute_asset_statuses(
        SimpleNamespace(
            domain_expiry_date=asset_row.get("domain_expiry_date"),
            domain_renewal_in_progress=bool(asset_row.get("domain_renewal_in_progress")),
            ssl_expiry_date=asset_row.get("ssl_expiry_date"),
            ssl_renewal_in_progress=bool(asset_row.get("ssl_renewal_in_progress")),
        ),
        threshold_days=threshold_days,
    )


def _serialize_pending(row: Mapping[str, Any]) -> dict[str, Any]:
    cost = row.get("proposed_renewal_cost")
    return {
        "id": int(row["id"]) if row.get("id") is not None else None,
        "update_id": row.get("update_id"),
        "workbook_id": row.get("workbook_id"),
        "asset_id": int(row["asset_id"]) if row.get("asset_id") is not None else None,
        "target_asset_code": row.get("target_asset_code"),
        "organisation": row.get("organisation"),
        "hostname_or_domain": row.get("hostname_or_domain"),
        "source_channel": row.get("source_channel"),
        "sender_identity": row.get("sender_identity"),
        "submitted_by_user_id": row.get("submitted_by_user_id"),
        "submitted_by_email": row.get("submitted_by_email"),
        "update_type": row.get("update_type"),
        "field_name": row.get("field_name"),
        "previous_value": row.get("previous_value"),
        "proposed_value": row.get("proposed_value"),
        "previous_expiry_date": _iso(row.get("previous_expiry_date")),
        "parsed_renewal_start_date": _iso(row.get("parsed_renewal_start_date")),
        "parsed_expiry_date": _iso(row.get("parsed_expiry_date")),
        "proposed_registrar": row.get("proposed_registrar"),
        "proposed_renewal_cost": float(cost) if cost is not None else None,
        "proposed_currency": row.get("proposed_currency"),
        "proposed_auto_renew": row.get("proposed_auto_renew"),
        "transaction_reference": row.get("transaction_reference"),
        "evidence_reference": row.get("evidence_reference"),
        "processing_status": row.get("processing_status"),
        "reviewer_id": row.get("reviewer_id"),
        "reviewer_email": row.get("reviewer_email"),
        "confirmation_timestamp": to_ist_display(row.get("confirmation_timestamp")) if row.get("confirmation_timestamp") else None,
        "rejection_reason": row.get("rejection_reason"),
        "cancelled_by_user_id": row.get("cancelled_by_user_id"),
        "cancelled_by_email": row.get("cancelled_by_email"),
        "cancelled_at": to_ist_display(row.get("cancelled_at")) if row.get("cancelled_at") else None,
        "cancellation_reason": row.get("cancellation_reason"),
        "notes": row.get("notes"),
        "received_at_display": to_ist_display(row.get("received_at")) if row.get("received_at") else None,
        "expires_at_display": to_ist_display(row.get("expires_at")) if row.get("expires_at") else None,
        "retention_status": row.get("retention_status"),
    }


def _serialize_renewal_event(row: Mapping[str, Any]) -> dict[str, Any]:
    cost = row.get("renewal_cost")
    return {
        "id": int(row["id"]) if row.get("id") is not None else None,
        "event_id": row.get("event_id"),
        "workbook_id": row.get("workbook_id"),
        "asset_id": int(row["asset_id"]) if row.get("asset_id") is not None else None,
        "asset_code": row.get("asset_code"),
        "organisation": row.get("organisation"),
        "hostname_or_root_domain": row.get("hostname_or_root_domain"),
        "asset_type": row.get("asset_type"),
        "renewal_type": row.get("renewal_type"),
        "previous_issue_or_start_date": _iso(row.get("previous_issue_or_start_date")),
        "previous_expiry_date": _iso(row.get("previous_expiry_date")),
        "new_issue_or_start_date": _iso(row.get("new_issue_or_start_date")),
        "new_expiry_date": _iso(row.get("new_expiry_date")),
        "effective_renewal_date": _iso(row.get("effective_renewal_date")),
        "source_channel": row.get("source_channel"),
        "authorised_sender": row.get("authorised_sender"),
        "verification_method": row.get("verification_method"),
        "confirmation_status": row.get("confirmation_status"),
        "provider": row.get("provider"),
        "renewal_cost": float(cost) if cost is not None else None,
        "currency": row.get("currency"),
        "invoice_reference": row.get("invoice_reference"),
        "pending_update_id": row.get("pending_update_id"),
        "related_update_code": row.get("related_update_code"),
        "approved_by_user_id": row.get("approved_by_user_id"),
        "approved_by_email": row.get("approved_by_email"),
        "approval_timestamp": to_ist_display(row.get("approval_timestamp")) if row.get("approval_timestamp") else None,
        "notes": row.get("notes"),
        "created_at_display": to_ist_display(row.get("created_at")) if row.get("created_at") else None,
        "expires_at_display": to_ist_display(row.get("expires_at")) if row.get("expires_at") else None,
        "retention_status": row.get("retention_status"),
    }


def _resolve_previous_expiry(pending: Mapping[str, Any]) -> dt.date | None:
    prev = pending.get("previous_expiry_date")
    if isinstance(prev, dt.datetime):
        return prev.date()
    if isinstance(prev, dt.date):
        return prev
    raw = str(pending.get("previous_value") or "").strip()
    if raw and _ISO_DATE_RE.match(raw):
        try:
            return dt.date.fromisoformat(raw)
        except ValueError:
            return None
    return None


def _is_self_approval(pending: Mapping[str, Any], reviewer: Any) -> bool:
    reviewer_id = getattr(reviewer, "id", None)
    sub_id = pending.get("submitted_by_user_id")
    if sub_id is not None and reviewer_id is not None and int(sub_id) == int(reviewer_id):
        return True
    sender = str(pending.get("sender_identity") or "").strip().lower()
    reviewer_email = str(getattr(reviewer, "email", "") or "").strip().lower()
    return bool(sender and reviewer_email and sender == reviewer_email)


def _is_duplicate_key_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "integrity" in exc.__class__.__name__.lower() or "1062" in msg or "duplicate entry" in msg


def _require_active_wb(wb_repo: WorkbookRepository, now: dt.datetime, connection: Any | None = None) -> dict[str, Any]:
    wb = wb_repo.get_active_workbook(now=now, connection=connection)
    if wb is None:
        raise DomainRenewalMySQLError(
            "No active workbook is imported. Upload and import a workbook first.",
            409,
            "NO_ACTIVE_WORKBOOK",
        )
    return wb


def _recompute_domain_in_progress(
    *,
    pool: Any,
    asset_repo: AssetRepository,
    pending_repo: PendingUpdateRepository,
    wb_repo: WorkbookRepository,
    asset: Mapping[str, Any] | None,
    finalized_pending_id: int,
    config: Mapping[str, Any] | None,
    now: dt.datetime,
    connection: Any,
) -> dict[str, Any] | None:
    if asset is None:
        return None
    wb_id = str(asset["workbook_id"])
    merged = dict(asset)
    if bool(asset.get("domain_renewal_in_progress")):
        other_open = [
            sib
            for sib in pending_repo.list_open_for_workbook(wb_id, now=now, connection=connection)
            if int(sib.get("id") or 0) != int(finalized_pending_id)
            and str(sib.get("target_asset_code") or "") == str(asset.get("asset_id") or "")
            and str(sib.get("update_type") or "").upper().strip() == "DOMAIN"
        ]
        if not other_open:
            merged["domain_renewal_in_progress"] = False
            asset_repo.update_approved_fields(
                int(asset["id"]),
                wb_id,
                {"domain_renewal_in_progress": False},
                preserve_immutable_purchase_date=True,
                now=now,
                connection=connection,
            )
    threshold_days = _resolve_threshold_days(wb_repo, config=config, connection=connection)
    statuses = _compute_statuses_for_row(merged, threshold_days)
    asset_repo.update_statuses(
        int(asset["id"]),
        wb_id,
        domain_renewal_status=statuses["domain"]["status"],
        ssl_renewal_status=statuses["ssl"]["status"],
        now=now,
        connection=connection,
    )
    return statuses["domain"]


def submit_domain_renewal_mysql(
    *,
    pool: Any,
    user: Any,
    payload: Mapping[str, Any],
    config: Mapping[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Create a PENDING domain renewal submission without modifying verified expiry dates."""
    ts = ensure_utc(now) or utc_now()
    if not _is_user_active_non_expired(user, ts):
        raise DomainRenewalMySQLError("Authenticated non-expired user required.", 401, "UNAUTHENTICATED")

    actor_id = getattr(user, "id", None)
    actor_email = str(getattr(user, "email", "") or "unknown")
    if not user_has_permission(user, PERM_SUBMIT_UPDATE):
        record_audit_event_mysql(
            pool=pool,
            actor_email=actor_email,
            action="DOMAIN_RENEWAL_SUBMIT_DENIED",
            entity_type="pending_update",
            entity_id=None,
            status="DENIED",
            summary=f"Role {getattr(user, 'role', '')} lacks SUBMIT_UPDATE permission.",
            actor_id=actor_id,
            now=ts,
        )
        raise DomainRenewalMySQLError(
            "You do not have permission to submit domain renewals.", 403, "INSUFFICIENT_ROLE"
        )

    if not isinstance(payload, Mapping):
        raise DomainRenewalMySQLError("Request body must be a JSON object.", 400, "INVALID_JSON")

    unexpected = set(payload.keys()) - ALLOWED_SUBMISSION_FIELDS
    if unexpected:
        raise DomainRenewalMySQLError(
            f"Unexpected or protected fields rejected: {', '.join(sorted(unexpected))}.",
            400,
            "UNEXPECTED_FIELDS",
        )

    asset_code = _clean_text(payload.get("asset_id"), "Asset ID", 100)
    if not asset_code:
        raise DomainRenewalMySQLError("Asset ID is required.", 400, "MISSING_ASSET_ID")

    wb_repo = WorkbookRepository(pool=pool)
    asset_repo = AssetRepository(pool=pool)
    pending_repo = PendingUpdateRepository(pool=pool)
    auth_repo = AuthorizationRepository(pool=pool)

    with transaction(pool=pool) as conn:
        wb = _require_active_wb(wb_repo, ts, connection=conn)
        if not user_can_access_asset(user, asset_code, repo=auth_repo, now=ts, connection=conn):
            record_audit_event_mysql(
                pool=pool,
                actor_email=actor_email,
                action="DOMAIN_RENEWAL_SUBMIT_DENIED",
                entity_type="asset",
                entity_id=asset_code,
                status="DENIED",
                summary="User lacks access scope for this domain asset.",
                actor_id=actor_id,
                now=ts,
                connection=conn,
            )
            raise DomainRenewalMySQLError(
                f"You do not have access to asset '{asset_code}'.", 403, "ASSET_ACCESS_DENIED"
            )

        asset = asset_repo.find_by_code(str(wb["id"]), asset_code, now=ts, connection=conn)
        if asset is None:
            raise DomainRenewalMySQLError(
                f"Asset '{asset_code}' was not found in the active workbook.", 404, "ASSET_NOT_FOUND"
            )

        proposed_expiry = _parse_iso_date(payload.get("proposed_expiry_date"), "Proposed expiry date", required=True)
        assert proposed_expiry is not None
        renewal_date = _parse_iso_date(payload.get("renewal_date"), "Renewal / transaction date", required=False)
        proposed_registrar = _clean_text(payload.get("domain_registrar"), "Domain registrar", 200)
        proposed_cost = _parse_optional_cost(payload.get("renewal_cost"))
        proposed_currency = _parse_optional_currency(payload.get("currency"))
        proposed_auto_renew = _parse_optional_auto_renew(payload.get("domain_auto_renew"))
        transaction_ref = _clean_text(payload.get("transaction_reference"), "Transaction / reference ID", 120)
        evidence_ref = _clean_text(payload.get("evidence_reference"), "Supporting evidence / reference", 500)
        remarks = _clean_text(payload.get("remarks"), "Submission remarks", 2000)
        mark_in_progress = _parse_bool(payload.get("mark_renewal_in_progress"), default=False)
        confirm_independent = _parse_bool(payload.get("confirm_independent_registration"), default=False)

        if _is_subdomain_asset(asset) and not confirm_independent:
            parent_label = ""
            if asset.get("parent_domain_id") is not None:
                parent_row = asset_repo.find_by_id(
                    int(asset["parent_domain_id"]), workbook_id=str(wb["id"]), now=ts, connection=conn
                )
                if parent_row:
                    parent_label = (
                        f" (parent root domain: {parent_row.get('domain_or_subdomain')} / {parent_row.get('asset_id')})"
                    )
            raise DomainRenewalMySQLError(
                f"'{asset.get('domain_or_subdomain')}' is recorded as a subdomain{parent_label}. "
                "Subdomains are not automatically treated as independently registered domains. "
                "Renew the parent root domain or explicitly confirm independent registration.",
                400,
                "SUBDOMAIN_CONFIRMATION_REQUIRED",
            )

        raw_prev = asset.get("domain_expiry_date")
        prev_expiry = raw_prev.date() if isinstance(raw_prev, dt.datetime) else raw_prev
        if isinstance(prev_expiry, str) and _ISO_DATE_RE.match(prev_expiry.strip()):
            prev_expiry = dt.date.fromisoformat(prev_expiry.strip())
        if prev_expiry is not None and proposed_expiry <= prev_expiry:
            raise DomainRenewalMySQLError(
                f"Proposed new expiry date ({proposed_expiry.isoformat()}) must be later than the "
                f"current verified domain expiry date ({prev_expiry.isoformat()}).",
                400,
                "INVALID_EXPIRY_PROGRESSION",
            )

        if proposed_cost is None and proposed_currency is not None:
            proposed_currency = None

        ret_exp = _cap_expiry(compute_expiry(ts, 10), wb, user, asset)
        update_code = f"UPD-{uuid.uuid4().hex[:8].upper()}"

        new_id = pending_repo.create_pending_update(
            {
                "update_id": update_code,
                "workbook_id": str(wb["id"]),
                "asset_id": int(asset["id"]),
                "target_asset_code": str(asset["asset_id"]),
                "organisation": asset.get("organisation"),
                "hostname_or_domain": asset.get("domain_or_subdomain"),
                "received_at": ts,
                "source_channel": "WEB_DASHBOARD",
                "sender_identity": actor_email,
                "submitted_by_user_id": actor_id,
                "update_type": "DOMAIN",
                "asset_type": asset.get("asset_type"),
                "field_name": "domain_expiry_date",
                "previous_value": prev_expiry.isoformat() if prev_expiry else None,
                "previous_expiry_date": prev_expiry,
                "proposed_value": proposed_expiry.isoformat(),
                "parsed_renewal_start_date": renewal_date,
                "parsed_expiry_date": proposed_expiry,
                "proposed_registrar": proposed_registrar,
                "proposed_renewal_cost": proposed_cost,
                "proposed_currency": proposed_currency,
                "proposed_auto_renew": proposed_auto_renew,
                "transaction_reference": transaction_ref,
                "evidence_reference": evidence_ref,
                "processing_status": "PENDING",
                "notes": remarks,
                "extra_fields_json": {
                    "workflow": "domain_renewal_v1",
                    "subdomain_independent_confirmed": confirm_independent if _is_subdomain_asset(asset) else False,
                },
                "created_at": ts,
                "expires_at": ret_exp,
            },
            now=ts,
            connection=conn,
        )

        merged_asset = dict(asset)
        threshold_days = _resolve_threshold_days(wb_repo, config=config, connection=conn)
        if mark_in_progress:
            updates: dict[str, Any] = {"domain_renewal_in_progress": True}
            if renewal_date is not None:
                updates["latest_domain_renewal_start_date"] = renewal_date
            asset_repo.update_approved_fields(
                int(asset["id"]),
                str(wb["id"]),
                updates,
                preserve_immutable_purchase_date=True,
                now=ts,
                connection=conn,
            )
            merged_asset.update(updates)
            statuses = _compute_statuses_for_row(merged_asset, threshold_days)
            asset_repo.update_statuses(
                int(asset["id"]),
                str(wb["id"]),
                domain_renewal_status=statuses["domain"]["status"],
                ssl_renewal_status=statuses["ssl"]["status"],
                now=ts,
                connection=conn,
            )
        else:
            statuses = _compute_statuses_for_row(merged_asset, threshold_days)

        record_audit_event_mysql(
            pool=pool,
            actor_email=actor_email,
            action="DOMAIN_RENEWAL_SUBMITTED",
            entity_type="pending_update",
            entity_id=update_code,
            status="SUCCESS",
            summary=(
                f"Submitted domain renewal for {asset['asset_id']} "
                f"({prev_expiry.isoformat() if prev_expiry else 'Unknown'} -> {proposed_expiry.isoformat()})"
            ),
            actor_id=actor_id,
            now=ts,
            connection=conn,
        )

        created = pending_repo.find_by_id(new_id, workbook_id=str(wb["id"]), now=ts, connection=conn)
        assert created is not None
        return {
            "pending": _serialize_pending(created),
            "domain_status": statuses["domain"],
            "message": (
                f"Domain renewal submitted ({update_code}) and awaiting reviewer approval. "
                "Verified domain expiry date was not modified."
            ),
        }


def approve_domain_renewal_mysql(
    *,
    pool: Any,
    user: Any,
    pending_id: int,
    allow_legacy_open: bool = False,
    config: Mapping[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Atomically approve a PENDING domain renewal submission and create a RenewalEvent."""
    ts = ensure_utc(now) or utc_now()
    if not _is_user_active_non_expired(user, ts):
        raise DomainRenewalMySQLError("Authenticated non-expired user required.", 401, "UNAUTHENTICATED")
    if not user_has_permission(user, PERM_APPROVE_UPDATES):
        raise DomainRenewalMySQLError(
            "Only authorised reviewers can approve domain renewals.", 403, "INSUFFICIENT_ROLE"
        )

    actor_id = getattr(user, "id", None)
    actor_email = str(getattr(user, "email", "") or "")
    wb_repo = WorkbookRepository(pool=pool)
    asset_repo = AssetRepository(pool=pool)
    pending_repo = PendingUpdateRepository(pool=pool)
    ver_repo = VerificationRepository(pool=pool)
    auth_repo = AuthorizationRepository(pool=pool)

    try:
        with transaction(pool=pool) as conn:
            wb = _require_active_wb(wb_repo, ts, connection=conn)
            wb_id = str(wb["id"])
            pending = pending_repo.find_by_id(pending_id, workbook_id=wb_id, now=ts, connection=conn)
            if pending is None:
                raise DomainRenewalMySQLError(
                    "Pending domain renewal not found in the active workbook.", 404, "NOT_FOUND"
                )
            if str(pending.get("update_type") or "").upper().strip() != "DOMAIN":
                raise DomainRenewalMySQLError(
                    "Only DOMAIN renewal submissions can be approved via this workflow.",
                    400,
                    "WRONG_UPDATE_TYPE",
                )
            if not user_can_access_asset(user, str(pending.get("target_asset_code") or ""), repo=auth_repo, now=ts, connection=conn):
                raise DomainRenewalMySQLError(
                    "You do not have access to this domain asset.", 403, "ASSET_ACCESS_DENIED"
                )
            cur_status = str(pending.get("processing_status") or "").upper().strip()
            if cur_status in _TERMINAL_PENDING_STATUSES:
                raise DomainRenewalMySQLError(
                    f"Submission is already finalized ({cur_status}) and cannot be approved again.",
                    409,
                    "ALREADY_FINALIZED",
                )
            valid_open = _OPEN_PENDING_STATUSES if allow_legacy_open else frozenset({"PENDING"})
            if cur_status not in valid_open:
                raise DomainRenewalMySQLError(
                    f"Submission status '{cur_status}' is not eligible for approval.",
                    409,
                    "INVALID_STATE",
                )

            if _is_self_approval(pending, user):
                record_audit_event_mysql(
                    pool=pool,
                    actor_email=actor_email,
                    action="DOMAIN_RENEWAL_APPROVAL_DENIED",
                    entity_type="pending_update",
                    entity_id=str(pending.get("update_id") or pending_id),
                    status="DENIED",
                    summary="Self-approval blocked: reviewer matches submitter.",
                    actor_id=actor_id,
                    now=ts,
                    connection=conn,
                )
                raise DomainRenewalMySQLError(
                    "You cannot approve your own domain renewal submission. Another authorised reviewer must approve it.",
                    403,
                    "SELF_APPROVAL_FORBIDDEN",
                )

            claimed = pending_repo.atomic_claim_status(
                pending_id,
                wb_id,
                updates={
                    "processing_status": "APPROVED",
                    "reviewer_id": actor_id,
                    "confirmation_timestamp": ts,
                },
                terminal_statuses=tuple(_TERMINAL_PENDING_STATUSES),
                now=ts,
                connection=conn,
            )
            if claimed != 1:
                raise DomainRenewalMySQLError(
                    "Submission is already finalized, cancelled, expired, or modified concurrently.",
                    409,
                    "CONCURRENT_CONFLICT",
                )

            asset = None
            if pending.get("asset_id") is not None:
                asset = asset_repo.find_by_id(int(pending["asset_id"]), workbook_id=wb_id, now=ts, connection=conn)
            if asset is None and pending.get("target_asset_code"):
                asset = asset_repo.find_by_code(wb_id, str(pending["target_asset_code"]), now=ts, connection=conn)
            if asset is None:
                raise DomainRenewalMySQLError(
                    "Target asset does not exist in the active workbook.", 404, "ASSET_NOT_FOUND"
                )

            recorded_prev = _resolve_previous_expiry(pending)
            raw_cur_exp = asset.get("domain_expiry_date")
            cur_exp = raw_cur_exp.date() if isinstance(raw_cur_exp, dt.datetime) else raw_cur_exp
            if cur_exp != recorded_prev:
                raise DomainRenewalMySQLError(
                    "Conflict: the asset's verified domain expiry date has changed since this submission was created "
                    f"(recorded: {recorded_prev.isoformat() if recorded_prev else 'Unknown'}, "
                    f"current: {cur_exp.isoformat() if cur_exp else 'Unknown'}). "
                    "Please submit a fresh renewal review.",
                    409,
                    "STALE_EXPIRY_CONFLICT",
                )

            proposed_expiry = _parse_iso_date(
                pending.get("parsed_expiry_date") or pending.get("proposed_value"),
                "Proposed expiry date",
                required=True,
            )
            assert proposed_expiry is not None
            if recorded_prev is not None and proposed_expiry <= recorded_prev:
                raise DomainRenewalMySQLError(
                    f"Proposed expiry date ({proposed_expiry.isoformat()}) must be later than the previous verified expiry ({recorded_prev.isoformat()}).",
                    400,
                    "INVALID_EXPIRY_PROGRESSION",
                )

            # Duplicate renewal-event safeguard
            eff_date = _parse_iso_date(pending.get("parsed_renewal_start_date"), "Renewal date", required=False) or get_today_ist()
            existing_events = ver_repo.list_renewal_events_by_asset(
                wb_id, str(asset["asset_id"]), limit=100, now=ts, connection=conn
            )
            for ev in existing_events:
                if ev.get("pending_update_id") == int(pending_id):
                    raise DomainRenewalMySQLError(
                        "A renewal history event already exists for this domain renewal.",
                        409,
                        "DUPLICATE_RENEWAL_EVENT",
                    )
                if (
                    str(ev.get("renewal_type") or "").upper() == "DOMAIN"
                    and ev.get("effective_renewal_date") == eff_date
                    and ev.get("new_expiry_date") == proposed_expiry
                ):
                    raise DomainRenewalMySQLError(
                        "A renewal history event already exists for this domain renewal.",
                        409,
                        "DUPLICATE_RENEWAL_EVENT",
                    )

            # Update strictly DOMAIN fields (never touch original_domain_purchase_date or SSL fields)
            asset_updates: dict[str, Any] = {
                "domain_expiry_date": proposed_expiry,
                "domain_renewal_in_progress": False,
                "domain_verification_status": "Verified",
                "last_independently_verified_at": ts,
            }
            parsed_start = _parse_iso_date(pending.get("parsed_renewal_start_date"), "Renewal date", required=False)
            if parsed_start is not None:
                asset_updates["latest_domain_renewal_start_date"] = parsed_start
            if pending.get("proposed_registrar"):
                asset_updates["domain_registrar"] = str(pending["proposed_registrar"])[:200]
            if pending.get("proposed_renewal_cost") is not None:
                asset_updates["domain_renewal_cost"] = pending["proposed_renewal_cost"]
                if pending.get("proposed_currency"):
                    asset_updates["domain_currency"] = str(pending["proposed_currency"])[:10]
            if pending.get("proposed_auto_renew"):
                asset_updates["domain_auto_renew"] = str(pending["proposed_auto_renew"])[:32]

            asset_repo.update_approved_fields(
                int(asset["id"]),
                wb_id,
                asset_updates,
                preserve_immutable_purchase_date=True,
                now=ts,
                connection=conn,
            )

            merged = {**asset, **asset_updates}
            threshold_days = _resolve_threshold_days(wb_repo, config=config, connection=conn)
            statuses = _compute_statuses_for_row(merged, threshold_days)
            asset_repo.update_statuses(
                int(asset["id"]),
                wb_id,
                domain_renewal_status=statuses["domain"]["status"],
                ssl_renewal_status=statuses["ssl"]["status"],
                now=ts,
                connection=conn,
            )

            event_code = f"RNW-{uuid.uuid4().hex[:8].upper()}"
            event_exp = _cap_expiry(compute_expiry(ts, 10), wb, asset)
            prev_start = asset.get("latest_domain_renewal_start_date") or asset.get("domain_purchase_date")
            ver_repo.create_renewal_event(
                {
                    "event_id": event_code,
                    "workbook_id": wb_id,
                    "asset_id": int(asset["id"]),
                    "asset_code": str(asset["asset_id"]),
                    "organisation": asset.get("organisation"),
                    "hostname_or_root_domain": asset.get("domain_or_subdomain"),
                    "asset_type": asset.get("asset_type"),
                    "renewal_type": "DOMAIN",
                    "previous_issue_or_start_date": prev_start,
                    "previous_expiry_date": recorded_prev,
                    "new_issue_or_start_date": parsed_start,
                    "new_expiry_date": proposed_expiry,
                    "effective_renewal_date": eff_date,
                    "source_channel": pending.get("source_channel") or "WEB_DASHBOARD",
                    "authorised_sender": pending.get("sender_identity"),
                    "verification_method": "REVIEWER_APPROVAL",
                    "confirmation_status": "CONFIRMED",
                    "provider": pending.get("proposed_registrar") or asset.get("domain_registrar"),
                    "renewal_cost": pending.get("proposed_renewal_cost"),
                    "currency": pending.get("proposed_currency"),
                    "invoice_reference": pending.get("transaction_reference") or pending.get("evidence_reference"),
                    "pending_update_id": int(pending_id),
                    "related_update_code": pending.get("update_id"),
                    "approved_by_user_id": actor_id,
                    "approved_by_email": actor_email,
                    "approval_timestamp": ts,
                    "notes": pending.get("notes") or f"Approved from {pending.get('update_id')}",
                    "created_at": ts,
                    "expires_at": event_exp,
                },
                now=ts,
                connection=conn,
            )

            record_audit_event_mysql(
                pool=pool,
                actor_email=actor_email,
                action="DOMAIN_RENEWAL_APPROVED",
                entity_type="pending_update",
                entity_id=str(pending.get("update_id") or pending_id),
                status="SUCCESS",
                summary=(
                    f"Approved domain renewal for {asset['asset_id']}: "
                    f"{recorded_prev.isoformat() if recorded_prev else 'Unknown'} -> {proposed_expiry.isoformat()} (event {event_code})"
                ),
                actor_id=actor_id,
                now=ts,
                connection=conn,
            )

            reloaded_pending = pending_repo.find_by_id(pending_id, workbook_id=wb_id, now=ts, connection=conn)
            reloaded_event = ver_repo.find_renewal_event_by_event_id(wb_id, event_code, now=ts, connection=conn)
            return {
                "pending": _serialize_pending(reloaded_pending or {**pending, "processing_status": "APPROVED"}),
                "renewal_event": _serialize_renewal_event(reloaded_event or {"event_id": event_code, "renewal_type": "DOMAIN"}),
                "domain_status": statuses["domain"],
                "created_renewal_event": True,
                "message": f"Domain renewal approved and applied ({event_code}).",
            }
    except DomainRenewalMySQLError:
        raise
    except DatabaseQueryError as exc:
        if _is_duplicate_key_error(exc):
            raise DomainRenewalMySQLError(
                "Duplicate renewal event or concurrent conflict prevented. No changes were saved.",
                409,
                "INTEGRITY_CONFLICT",
            ) from exc
        raise DomainRenewalMySQLError(
            "Database transaction failed and was rolled back safely.",
            500,
            "TRANSACTION_FAILED",
        ) from exc


def reject_domain_renewal_mysql(
    *,
    pool: Any,
    user: Any,
    pending_id: int,
    reason: str,
    allow_legacy_open: bool = False,
    config: Mapping[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Reject a pending domain renewal without modifying verified expiry or SSL fields."""
    ts = ensure_utc(now) or utc_now()
    if not _is_user_active_non_expired(user, ts):
        raise DomainRenewalMySQLError("Authenticated non-expired user required.", 401, "UNAUTHENTICATED")
    if not user_has_permission(user, PERM_APPROVE_UPDATES):
        raise DomainRenewalMySQLError(
            "Only authorised reviewers can reject domain renewals.", 403, "INSUFFICIENT_ROLE"
        )
    cleaned_reason = _clean_text(reason, "Rejection reason", 1000)
    if not cleaned_reason:
        raise DomainRenewalMySQLError("A rejection reason is required.", 400, "MISSING_REASON")

    actor_id = getattr(user, "id", None)
    actor_email = str(getattr(user, "email", "") or "")
    wb_repo = WorkbookRepository(pool=pool)
    asset_repo = AssetRepository(pool=pool)
    pending_repo = PendingUpdateRepository(pool=pool)
    auth_repo = AuthorizationRepository(pool=pool)

    with transaction(pool=pool) as conn:
        wb = _require_active_wb(wb_repo, ts, connection=conn)
        wb_id = str(wb["id"])
        pending = pending_repo.find_by_id(pending_id, workbook_id=wb_id, now=ts, connection=conn)
        if pending is None:
            raise DomainRenewalMySQLError(
                "Pending domain renewal not found in the active workbook.", 404, "NOT_FOUND"
            )
        if str(pending.get("update_type") or "").upper().strip() != "DOMAIN":
            raise DomainRenewalMySQLError(
                "Only DOMAIN renewal submissions can be rejected via this workflow.", 400, "WRONG_UPDATE_TYPE"
            )
        if not user_can_access_asset(user, str(pending.get("target_asset_code") or ""), repo=auth_repo, now=ts, connection=conn):
            raise DomainRenewalMySQLError(
                "You do not have access to this domain asset.", 403, "ASSET_ACCESS_DENIED"
            )
        cur_status = str(pending.get("processing_status") or "").upper().strip()
        if cur_status in _TERMINAL_PENDING_STATUSES:
            raise DomainRenewalMySQLError(
                f"Submission is already finalized ({cur_status}).", 409, "ALREADY_FINALIZED"
            )
        valid_open = _OPEN_PENDING_STATUSES if allow_legacy_open else frozenset({"PENDING"})
        if cur_status not in valid_open:
            raise DomainRenewalMySQLError(
                f"Submission status '{cur_status}' is not eligible for rejection.", 409, "INVALID_STATE"
            )

        claimed = pending_repo.atomic_claim_status(
            pending_id,
            wb_id,
            updates={
                "processing_status": "REJECTED",
                "reviewer_id": actor_id,
                "confirmation_timestamp": ts,
                "rejection_reason": cleaned_reason,
            },
            terminal_statuses=tuple(_TERMINAL_PENDING_STATUSES),
            now=ts,
            connection=conn,
        )
        if claimed != 1:
            raise DomainRenewalMySQLError(
                "Submission is already finalized or unavailable.", 409, "CONCURRENT_CONFLICT"
            )

        asset = None
        if pending.get("asset_id") is not None:
            asset = asset_repo.find_by_id(int(pending["asset_id"]), workbook_id=wb_id, now=ts, connection=conn)
        if asset is None and pending.get("target_asset_code"):
            asset = asset_repo.find_by_code(wb_id, str(pending["target_asset_code"]), now=ts, connection=conn)
        domain_status = _recompute_domain_in_progress(
            pool=pool,
            asset_repo=asset_repo,
            pending_repo=pending_repo,
            wb_repo=wb_repo,
            asset=asset,
            finalized_pending_id=pending_id,
            config=config,
            now=ts,
            connection=conn,
        )
        record_audit_event_mysql(
            pool=pool,
            actor_email=actor_email,
            action="DOMAIN_RENEWAL_REJECTED",
            entity_type="pending_update",
            entity_id=str(pending.get("update_id") or pending_id),
            status="SUCCESS",
            summary=cleaned_reason[:300],
            actor_id=actor_id,
            now=ts,
            connection=conn,
        )
        reloaded = pending_repo.find_by_id(pending_id, workbook_id=wb_id, now=ts, connection=conn)
        return {
            "pending": _serialize_pending(reloaded or {**pending, "processing_status": "REJECTED", "rejection_reason": cleaned_reason}),
            "domain_status": domain_status,
            "message": "Domain renewal submission rejected. Verified expiry date was preserved.",
        }


def cancel_domain_renewal_mysql(
    *,
    pool: Any,
    user: Any,
    pending_id: int,
    reason: str | None = None,
    config: Mapping[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Cancel an open pending submission (submitter or authorised admin only)."""
    ts = ensure_utc(now) or utc_now()
    if not _is_user_active_non_expired(user, ts):
        raise DomainRenewalMySQLError("Authenticated non-expired user required.", 401, "UNAUTHENTICATED")

    cleaned_reason = _clean_text(reason, "Cancellation reason", 1000) or "Cancelled by user."
    actor_id = getattr(user, "id", None)
    actor_email = str(getattr(user, "email", "") or "")
    wb_repo = WorkbookRepository(pool=pool)
    asset_repo = AssetRepository(pool=pool)
    pending_repo = PendingUpdateRepository(pool=pool)
    auth_repo = AuthorizationRepository(pool=pool)

    with transaction(pool=pool) as conn:
        wb = _require_active_wb(wb_repo, ts, connection=conn)
        wb_id = str(wb["id"])
        pending = pending_repo.find_by_id(pending_id, workbook_id=wb_id, now=ts, connection=conn)
        if pending is None:
            raise DomainRenewalMySQLError(
                "Pending submission not found in the active workbook.", 404, "NOT_FOUND"
            )
        if not user_can_access_asset(user, str(pending.get("target_asset_code") or ""), repo=auth_repo, now=ts, connection=conn):
            raise DomainRenewalMySQLError(
                "You do not have access to this domain asset.", 403, "ASSET_ACCESS_DENIED"
            )

        is_admin = user_has_permission(user, PERM_APPROVE_UPDATES)
        sub_id = pending.get("submitted_by_user_id")
        is_owner = (
            actor_id is not None and sub_id is not None and int(sub_id) == int(actor_id)
        ) or (
            str(pending.get("sender_identity") or "").strip().lower() == actor_email.strip().lower()
            and user_has_permission(user, PERM_SUBMIT_UPDATE)
        )
        if not (is_admin or is_owner):
            raise DomainRenewalMySQLError(
                "Only the original submitter or an authorised administrator can cancel this submission.",
                403,
                "CANCEL_FORBIDDEN",
            )

        cur_status = str(pending.get("processing_status") or "").upper().strip()
        if cur_status in _TERMINAL_PENDING_STATUSES:
            raise DomainRenewalMySQLError(
                f"Submission is already finalized ({cur_status}) and cannot be cancelled.",
                409,
                "ALREADY_FINALIZED",
            )

        claimed = pending_repo.atomic_claim_status(
            pending_id,
            wb_id,
            updates={
                "processing_status": "CANCELLED",
                "cancelled_by_user_id": actor_id,
                "cancelled_at": ts,
                "cancellation_reason": cleaned_reason,
            },
            terminal_statuses=tuple(_TERMINAL_PENDING_STATUSES),
            now=ts,
            connection=conn,
        )
        if claimed != 1:
            raise DomainRenewalMySQLError(
                "Submission is already finalized or unavailable.", 409, "CONCURRENT_CONFLICT"
            )

        asset = None
        if pending.get("asset_id") is not None:
            asset = asset_repo.find_by_id(int(pending["asset_id"]), workbook_id=wb_id, now=ts, connection=conn)
        if asset is None and pending.get("target_asset_code"):
            asset = asset_repo.find_by_code(wb_id, str(pending["target_asset_code"]), now=ts, connection=conn)
        domain_status = None
        if str(pending.get("update_type") or "").upper().strip() == "DOMAIN":
            domain_status = _recompute_domain_in_progress(
                pool=pool,
                asset_repo=asset_repo,
                pending_repo=pending_repo,
                wb_repo=wb_repo,
                asset=asset,
                finalized_pending_id=pending_id,
                config=config,
                now=ts,
                connection=conn,
            )
        record_audit_event_mysql(
            pool=pool,
            actor_email=actor_email,
            action="DOMAIN_RENEWAL_CANCELLED",
            entity_type="pending_update",
            entity_id=str(pending.get("update_id") or pending_id),
            status="SUCCESS",
            summary=cleaned_reason[:300],
            actor_id=actor_id,
            now=ts,
            connection=conn,
        )
        reloaded = pending_repo.find_by_id(pending_id, workbook_id=wb_id, now=ts, connection=conn)
        return {
            "pending": _serialize_pending(reloaded or {**pending, "processing_status": "CANCELLED"}),
            "domain_status": domain_status,
            "message": "Submission cancelled. Verified expiry date was preserved.",
        }


def list_domain_renewal_submissions_mysql(
    *,
    pool: Any,
    user: Any,
    status_filter: str = "",
    asset_code: str = "",
    page: int = 1,
    per_page: int = 25,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    ts = ensure_utc(now) or utc_now()
    wb = _require_active_wb(WorkbookRepository(pool=pool), ts)
    permitted: set[str] | None = None
    if not user_has_all_assets(user):
        permitted = get_permitted_asset_codes_for_user(user, repo=AuthorizationRepository(pool=pool), now=ts)

    rows = PendingUpdateRepository(pool=pool).list_by_workbook(
        str(wb["id"]),
        status=status_filter.strip().upper() or None,
        update_type="DOMAIN",
        permitted_asset_codes=permitted,
        now=ts,
    )
    if asset_code.strip():
        target = asset_code.strip()
        rows = [r for r in rows if str(r.get("target_asset_code") or "") == target]

    safe_per = max(1, min(100, int(per_page or 25)))
    total = len(rows)
    total_pages = max(1, (total + safe_per - 1) // safe_per)
    safe_page = min(max(1, int(page or 1)), total_pages)
    start = (safe_page - 1) * safe_per
    items = [_serialize_pending(r) for r in rows[start : start + safe_per]]
    return {
        "has_active_workbook": True,
        "items": items,
        "total": total,
        "page": safe_page,
        "per_page": safe_per,
        "total_pages": total_pages,
        "can_submit": user_has_permission(user, PERM_SUBMIT_UPDATE),
        "can_approve": user_has_permission(user, PERM_APPROVE_UPDATES),
    }


def get_domain_renewal_detail_mysql(
    *,
    pool: Any,
    user: Any,
    pending_id: int,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    ts = ensure_utc(now) or utc_now()
    wb = _require_active_wb(WorkbookRepository(pool=pool), ts)
    pending = PendingUpdateRepository(pool=pool).find_by_id(pending_id, workbook_id=str(wb["id"]), now=ts)
    if pending is None or str(pending.get("update_type") or "").upper().strip() != "DOMAIN":
        raise DomainRenewalMySQLError("Domain renewal submission not found.", 404, "NOT_FOUND")
    if not user_can_access_asset(user, str(pending.get("target_asset_code") or ""), repo=AuthorizationRepository(pool=pool), now=ts):
        raise DomainRenewalMySQLError("You do not have access to this domain asset.", 403, "ASSET_ACCESS_DENIED")
    return {"pending": _serialize_pending(pending)}


def list_domain_renewal_history_mysql(
    *,
    pool: Any,
    user: Any,
    asset_code: str = "",
    q: str = "",
    page: int = 1,
    per_page: int = 25,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    ts = ensure_utc(now) or utc_now()
    wb = _require_active_wb(WorkbookRepository(pool=pool), ts)
    rows = VerificationRepository(pool=pool).list_renewal_events_by_workbook(str(wb["id"]), now=ts)
    rows = [r for r in rows if str(r.get("renewal_type") or "").upper() == "DOMAIN"]

    if not user_has_all_assets(user):
        permitted = get_permitted_asset_codes_for_user(user, repo=AuthorizationRepository(pool=pool), now=ts)
        rows = [r for r in rows if str(r.get("asset_code") or "") in permitted]
    if asset_code.strip():
        target = asset_code.strip()
        rows = [r for r in rows if str(r.get("asset_code") or "") == target]
    if q.strip():
        needle = q.strip().lower()[:200]
        rows = [
            r
            for r in rows
            if any(
                needle in str(r.get(k) or "").lower()
                for k in ("event_id", "asset_code", "hostname_or_root_domain", "provider", "related_update_code")
            )
        ]

    rows.sort(
        key=lambda r: (
            str(r.get("effective_renewal_date") or ""),
            str(r.get("created_at") or ""),
        ),
        reverse=True,
    )
    safe_per = max(1, min(100, int(per_page or 25)))
    total = len(rows)
    total_pages = max(1, (total + safe_per - 1) // safe_per)
    safe_page = min(max(1, int(page or 1)), total_pages)
    start = (safe_page - 1) * safe_per
    items = [_serialize_renewal_event(r) for r in rows[start : start + safe_per]]
    return {
        "has_active_workbook": True,
        "items": items,
        "total": total,
        "page": safe_page,
        "per_page": safe_per,
        "total_pages": total_pages,
        "renewal_type": "DOMAIN",
        "retention_days": 10,
    }
