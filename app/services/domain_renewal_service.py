"""Domain registration renewal submission, verification, approval, cancellation, and history service.

Scope (Prompt 7):
- Strictly manages domain registration renewal dates, registrar, cost, auto-renew, and references.
- Never modifies SSL certificate expiry dates or SSL renewal statuses.
- Never overwrites immutable original_domain_purchase_date.
- Treats subdomains conservatively: does not assume independent registration when linked to a parent domain.
- Never invents missing dates, payment amounts, transaction references, or historical renewal events.
- Enforces strict 10-day Option B retention on all pending records and approved renewal history events.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import desc, or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.asset import Asset
from app.models.pending import (
    OPEN_PENDING_STATUSES,
    TERMINAL_PENDING_STATUSES,
    PendingStatus,
    PendingUpdate,
)
from app.models.renewal import RenewalEvent, RenewalType
from app.services.authorization_service import (
    PERM_APPROVE_UPDATES,
    PERM_SUBMIT_UPDATE,
    filter_pending_for_user,
    filter_renewals_for_user,
    user_can_access_asset,
    user_has_permission,
)
from app.services.retention_service import (
    is_record_accessible,
    prevent_expired_record_access,
    record_audit_event,
    stamp_retention_fields,
)
from app.services.status_service import (
    compute_asset_statuses,
    get_today_ist,
    refresh_asset_status_fields,
)
from app.services.workbook_service import WorkbookError, require_active_workbook
from app.utils.time_utils import ensure_utc, utc_now

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{2,10}$")
_MAX_COST = Decimal("999999999.99")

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


class DomainRenewalError(Exception):
    """Domain renewal workflow error with HTTP status and machine-readable code."""

    def __init__(self, message: str, status_code: int = 400, code: str = "INVALID_REQUEST"):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _clean_text(raw: Any, field_label: str, max_len: int) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise DomainRenewalError(f"{field_label} must be text.", 400, "INVALID_FIELD_TYPE")
    if "\x00" in raw:
        raise DomainRenewalError(f"{field_label} contains invalid characters.", 400, "INVALID_CHARACTER")
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", raw).strip()
    if not cleaned:
        return None
    if len(cleaned) > max_len:
        raise DomainRenewalError(
            f"{field_label} exceeds the maximum length of {max_len} characters.",
            400,
            "FIELD_TOO_LONG",
        )
    return cleaned


def _parse_iso_date(raw: Any, field_label: str, required: bool = False) -> dt.date | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if required:
            raise DomainRenewalError(f"{field_label} is required (YYYY-MM-DD).", 400, "MISSING_DATE")
        return None
    if not isinstance(raw, str):
        raise DomainRenewalError(f"{field_label} must be a YYYY-MM-DD string.", 400, "INVALID_DATE")
    cleaned = raw.strip()
    if not _ISO_DATE_RE.match(cleaned):
        raise DomainRenewalError(f"{field_label} must use YYYY-MM-DD format.", 400, "INVALID_DATE")
    try:
        return dt.date.fromisoformat(cleaned)
    except ValueError as exc:
        raise DomainRenewalError(f"{field_label} is not a valid calendar date.", 400, "INVALID_DATE") from exc


def _parse_optional_cost(raw: Any) -> Decimal | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, bool):
        raise DomainRenewalError("Renewal cost must be a non-negative number.", 400, "INVALID_COST")
    try:
        dec = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise DomainRenewalError("Renewal cost must be a valid decimal number.", 400, "INVALID_COST") from exc
    if not dec.is_finite() or dec < Decimal("0") or dec > _MAX_COST:
        raise DomainRenewalError("Renewal cost must be between 0 and 999,999,999.99.", 400, "INVALID_COST")
    return dec.quantize(Decimal("0.01"))


def _parse_optional_currency(raw: Any) -> str | None:
    cleaned = _clean_text(raw, "Currency", 10)
    if cleaned is None:
        return None
    upper = cleaned.upper()
    if not _CURRENCY_RE.match(upper):
        raise DomainRenewalError("Currency must be a valid alphabetic code (e.g., INR, USD).", 400, "INVALID_CURRENCY")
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
        raise DomainRenewalError(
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
    raise DomainRenewalError("Boolean flag must be true or false.", 400, "INVALID_BOOLEAN")


def _cap_retention_to_parents(retention_meta: dict[str, Any], *parents) -> dict[str, Any]:
    capped_expiry = ensure_utc(retention_meta["expires_at"])
    for parent in parents:
        parent_exp = getattr(parent, "expires_at", None)
        if parent_exp is not None:
            p_utc = ensure_utc(parent_exp)
            if p_utc < capped_expiry:
                capped_expiry = p_utc
    retention_meta["expires_at"] = capped_expiry
    return retention_meta


def _is_subdomain_asset(asset: Asset) -> bool:
    if asset.parent_domain_id is not None:
        return True
    atype = (asset.asset_type or "").lower()
    return "subdomain" in atype


def _require_active_wb():
    try:
        return require_active_workbook()
    except WorkbookError as exc:
        raise DomainRenewalError(str(exc), exc.status_code, "NO_ACTIVE_WORKBOOK") from exc


def _resolve_previous_expiry(pending: PendingUpdate) -> dt.date | None:
    """Return the recorded previous verified expiry snapshot from a pending update."""
    if pending.previous_expiry_date is not None:
        return pending.previous_expiry_date
    raw = (pending.previous_value or "").strip()
    if raw and _ISO_DATE_RE.match(raw):
        try:
            return dt.date.fromisoformat(raw)
        except ValueError:
            return None
    return None


def _is_self_approval(pending: PendingUpdate, reviewer) -> bool:
    """Prevent reviewers from approving their own submissions."""
    if pending.submitted_by_user_id is not None and pending.submitted_by_user_id == reviewer.id:
        return True
    sender = (pending.sender_identity or "").strip().lower()
    reviewer_email = (getattr(reviewer, "email", "") or "").strip().lower()
    if sender and reviewer_email and sender == reviewer_email:
        return True
    return False


def submit_domain_renewal(user, payload: dict[str, Any]) -> dict[str, Any]:
    """Create a PENDING domain renewal submission without modifying verified expiry dates."""
    if user is None or not is_record_accessible(user):
        raise DomainRenewalError("Authenticated non-expired user required.", 401, "UNAUTHENTICATED")
    if not user_has_permission(user, PERM_SUBMIT_UPDATE):
        record_audit_event(
            getattr(user, "email", "unknown"),
            "DOMAIN_RENEWAL_SUBMIT_DENIED",
            "pending_update",
            None,
            "DENIED",
            f"Role {getattr(user, 'role', '')} lacks SUBMIT_UPDATE permission.",
            actor_id=getattr(user, "id", None),
        )
        db.session.commit()
        raise DomainRenewalError("You do not have permission to submit domain renewals.", 403, "INSUFFICIENT_ROLE")

    if not isinstance(payload, dict):
        raise DomainRenewalError("Request body must be a JSON object.", 400, "INVALID_JSON")

    unexpected = set(payload.keys()) - ALLOWED_SUBMISSION_FIELDS
    if unexpected:
        raise DomainRenewalError(
            f"Unexpected or protected fields rejected: {', '.join(sorted(unexpected))}.",
            400,
            "UNEXPECTED_FIELDS",
        )

    wb = _require_active_wb()

    asset_code = _clean_text(payload.get("asset_id"), "Asset ID", 100)
    if not asset_code:
        raise DomainRenewalError("Asset ID is required.", 400, "MISSING_ASSET_ID")

    if not user_can_access_asset(user, asset_code):
        record_audit_event(
            user.email,
            "DOMAIN_RENEWAL_SUBMIT_DENIED",
            "asset",
            asset_code,
            "DENIED",
            "User lacks access scope for this domain asset.",
            actor_id=user.id,
        )
        db.session.commit()
        raise DomainRenewalError(f"You do not have access to asset '{asset_code}'.", 403, "ASSET_ACCESS_DENIED")

    asset = prevent_expired_record_access(
        Asset.query.filter_by(workbook_id=wb.id, asset_id=asset_code), Asset
    ).first()
    if asset is None:
        raise DomainRenewalError(f"Asset '{asset_code}' was not found in the active workbook.", 404, "ASSET_NOT_FOUND")

    proposed_expiry = _parse_iso_date(payload.get("proposed_expiry_date"), "Proposed expiry date", required=True)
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

    # Subdomain safeguard: never automatically treat a subdomain as an independently registered domain.
    if _is_subdomain_asset(asset) and not confirm_independent:
        parent_label = (
            f" (parent root domain: {asset.parent_domain.domain_or_subdomain} / {asset.parent_domain.asset_id})"
            if asset.parent_domain
            else ""
        )
        raise DomainRenewalError(
            f"'{asset.domain_or_subdomain}' is recorded as a subdomain{parent_label}. "
            "Subdomains are not automatically treated as independently registered domains. "
            "Renew the parent root domain or explicitly confirm independent registration.",
            400,
            "SUBDOMAIN_CONFIRMATION_REQUIRED",
        )

    prev_expiry = asset.domain_expiry_date
    if prev_expiry is not None and proposed_expiry <= prev_expiry:
        raise DomainRenewalError(
            f"Proposed new expiry date ({proposed_expiry.isoformat()}) must be later than the "
            f"current verified domain expiry date ({prev_expiry.isoformat()}).",
            400,
            "INVALID_EXPIRY_PROGRESSION",
        )

    if proposed_cost is None and proposed_currency is not None:
        # Preserve currency only when cost is supplied; do not attach orphaned currency metadata
        proposed_currency = None

    retention_meta = _cap_retention_to_parents(stamp_retention_fields(), wb, user, asset)
    now = utc_now()

    pending = PendingUpdate(
        update_id=f"UPD-{uuid.uuid4().hex[:8].upper()}",
        workbook_id=wb.id,
        asset_id=asset.id,
        target_asset_code=asset.asset_id,
        organisation=asset.organisation,
        hostname_or_domain=asset.domain_or_subdomain,
        received_at=now,
        source_channel="WEB_DASHBOARD",
        sender_identity=user.email,
        submitted_by_user_id=user.id,
        update_type=RenewalType.DOMAIN.value,
        asset_type=asset.asset_type,
        field_name="domain_expiry_date",
        previous_value=prev_expiry.isoformat() if prev_expiry else None,
        previous_expiry_date=prev_expiry,
        proposed_value=proposed_expiry.isoformat(),
        parsed_renewal_start_date=renewal_date,
        parsed_expiry_date=proposed_expiry,
        proposed_registrar=proposed_registrar,
        proposed_renewal_cost=proposed_cost,
        proposed_currency=proposed_currency,
        proposed_auto_renew=proposed_auto_renew,
        transaction_reference=transaction_ref,
        evidence_reference=evidence_ref,
        processing_status=PendingStatus.PENDING.value,
        notes=remarks,
        extra_fields_json={
            "workflow": "domain_renewal_v1",
            "subdomain_independent_confirmed": confirm_independent if _is_subdomain_asset(asset) else False,
        },
        **retention_meta,
    )
    db.session.add(pending)

    # Optional: mark Renewal Progress WITHOUT changing verified domain_expiry_date
    if mark_in_progress:
        asset.domain_renewal_in_progress = True
        if renewal_date is not None:
            asset.latest_domain_renewal_start_date = renewal_date
        refresh_asset_status_fields(asset)

    record_audit_event(
        user.email,
        "DOMAIN_RENEWAL_SUBMITTED",
        "pending_update",
        pending.update_id,
        "SUCCESS",
        f"Submitted domain renewal for {asset.asset_id} ({prev_expiry.isoformat() if prev_expiry else 'Unknown'} -> {proposed_expiry.isoformat()})",
        actor_id=user.id,
    )
    db.session.commit()

    return {
        "pending": pending.to_dict(),
        "domain_status": compute_asset_statuses(asset)["domain"],
        "message": (
            f"Domain renewal submitted ({pending.update_id}) and awaiting reviewer approval. "
            "Verified domain expiry date was not modified."
        ),
    }


def _recompute_domain_in_progress_after_finalization(
    asset: Asset | None, finalized_pending_id: int
) -> dict[str, Any] | None:
    """Clear domain_renewal_in_progress only if no other open domain renewal exists for this asset.

    Always leaves verified domain_expiry_date and all SSL fields untouched.
    Returns freshly calculated domain status metadata when an asset is present.
    """
    if asset is None:
        return None
    if asset.domain_renewal_in_progress:
        now = utc_now()
        other_open = PendingUpdate.query.filter(
            PendingUpdate.workbook_id == asset.workbook_id,
            PendingUpdate.target_asset_code == asset.asset_id,
            PendingUpdate.update_type == RenewalType.DOMAIN.value,
            PendingUpdate.id != finalized_pending_id,
            PendingUpdate.processing_status.in_(OPEN_PENDING_STATUSES),
            PendingUpdate.expires_at > now,
            PendingUpdate.retention_status == "ACTIVE",
            PendingUpdate.scheduled_deletion_status != "DELETED",
        ).first()
        if other_open is None:
            asset.domain_renewal_in_progress = False
    statuses = refresh_asset_status_fields(asset)
    return statuses["domain"]


_recompute_domain_in_progress_after_cancel = _recompute_domain_in_progress_after_finalization


def approve_domain_renewal(user, pending_id: int, allow_legacy_open: bool = False) -> dict[str, Any]:
    """Atomically approve a PENDING domain renewal submission and create an immutable RenewalEvent."""
    if user is None or not is_record_accessible(user):
        raise DomainRenewalError("Authenticated non-expired user required.", 401, "UNAUTHENTICATED")
    if not user_has_permission(user, PERM_APPROVE_UPDATES):
        raise DomainRenewalError("Only authorised reviewers can approve domain renewals.", 403, "INSUFFICIENT_ROLE")

    wb = _require_active_wb()
    now = utc_now()

    pending = prevent_expired_record_access(
        PendingUpdate.query.filter_by(id=pending_id, workbook_id=wb.id), PendingUpdate
    ).first()
    if pending is None:
        raise DomainRenewalError("Pending domain renewal not found in the active workbook.", 404, "NOT_FOUND")

    if (pending.update_type or "").upper().strip() != RenewalType.DOMAIN.value:
        raise DomainRenewalError("Only DOMAIN renewal submissions can be approved via this workflow.", 400, "WRONG_UPDATE_TYPE")

    if not user_can_access_asset(user, pending.target_asset_code):
        raise DomainRenewalError("You do not have access to this domain asset.", 403, "ASSET_ACCESS_DENIED")

    if pending.processing_status in TERMINAL_PENDING_STATUSES:
        raise DomainRenewalError(
            f"Submission is already finalized ({pending.processing_status}) and cannot be approved again.",
            409,
            "ALREADY_FINALIZED",
        )

    valid_open = OPEN_PENDING_STATUSES if allow_legacy_open else frozenset({PendingStatus.PENDING.value})
    if pending.processing_status not in valid_open:
        raise DomainRenewalError(
            f"Submission status '{pending.processing_status}' is not eligible for approval.",
            409,
            "INVALID_STATE",
        )

    # Self-approval prevention
    if _is_self_approval(pending, user):
        record_audit_event(
            user.email,
            "DOMAIN_RENEWAL_APPROVAL_DENIED",
            "pending_update",
            pending.update_id,
            "DENIED",
            "Self-approval blocked: reviewer matches submitter.",
            actor_id=user.id,
        )
        db.session.commit()
        raise DomainRenewalError(
            "You cannot approve your own domain renewal submission. Another authorised reviewer must approve it.",
            403,
            "SELF_APPROVAL_FORBIDDEN",
        )

    try:
        # 1. Atomic conditional claim prevents concurrent double-approval / approval of rejected or cancelled records
        claimed = (
            PendingUpdate.query.filter(
                PendingUpdate.id == pending_id,
                PendingUpdate.workbook_id == wb.id,
                PendingUpdate.update_type == RenewalType.DOMAIN.value,
                PendingUpdate.processing_status.in_(valid_open),
                PendingUpdate.expires_at > now,
                PendingUpdate.retention_status == "ACTIVE",
                PendingUpdate.scheduled_deletion_status != "DELETED",
            ).update(
                {
                    "processing_status": PendingStatus.APPROVED.value,
                    "reviewer_id": user.id,
                    "confirmation_timestamp": now,
                },
                synchronize_session=False,
            )
        )
        if claimed != 1:
            db.session.rollback()
            raise DomainRenewalError(
                "Submission is already finalized, cancelled, expired, or modified concurrently.",
                409,
                "CONCURRENT_CONFLICT",
            )

        db.session.expire(pending)
        pending = db.session.get(PendingUpdate, pending_id)

        # 2. Confirm target asset belongs to the active workbook and is accessible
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
            raise DomainRenewalError("Target asset does not exist in the active workbook.", 404, "ASSET_NOT_FOUND")

        # 3. Stale submission protection: current verified expiry must still match snapshot at submission time
        recorded_prev = _resolve_previous_expiry(pending)
        if asset.domain_expiry_date != recorded_prev:
            db.session.rollback()
            raise DomainRenewalError(
                "Conflict: the asset's verified domain expiry date has changed since this submission was created "
                f"(recorded: {recorded_prev.isoformat() if recorded_prev else 'Unknown'}, "
                f"current: {asset.domain_expiry_date.isoformat() if asset.domain_expiry_date else 'Unknown'}). "
                "Please submit a fresh renewal review.",
                409,
                "STALE_EXPIRY_CONFLICT",
            )

        # 4. Validate proposed expiry date
        proposed_expiry = pending.parsed_expiry_date or _parse_iso_date(
            pending.proposed_value, "Proposed expiry date", required=True
        )
        if proposed_expiry is None:
            db.session.rollback()
            raise DomainRenewalError("A valid YYYY-MM-DD proposed expiry date is required.", 400, "INVALID_DATE")
        if recorded_prev is not None and proposed_expiry <= recorded_prev:
            db.session.rollback()
            raise DomainRenewalError(
                f"Proposed expiry date ({proposed_expiry.isoformat()}) must be later than the previous verified expiry ({recorded_prev.isoformat()}).",
                400,
                "INVALID_EXPIRY_PROGRESSION",
            )

        prev_start = asset.latest_domain_renewal_start_date or asset.domain_purchase_date

        # 5. Atomically update targeted domain fields only (NEVER touch original_domain_purchase_date or SSL fields)
        asset.domain_expiry_date = proposed_expiry
        asset.domain_renewal_in_progress = False
        asset.domain_verification_status = "Verified"
        if pending.parsed_renewal_start_date is not None:
            asset.latest_domain_renewal_start_date = pending.parsed_renewal_start_date
        if pending.proposed_registrar:
            asset.domain_registrar = pending.proposed_registrar[:200]
        if pending.proposed_renewal_cost is not None:
            asset.domain_renewal_cost = pending.proposed_renewal_cost
            if pending.proposed_currency:
                asset.domain_currency = pending.proposed_currency[:10]
        if pending.proposed_auto_renew:
            asset.domain_auto_renew = pending.proposed_auto_renew[:32]

        # 6. Record immutable DOMAIN RenewalEvent (never duplicate, strictly 10-day retained)
        eff_date = pending.parsed_renewal_start_date or get_today_ist()
        dup = RenewalEvent.query.filter(
            or_(
                RenewalEvent.pending_update_id == pending.id,
                (
                    (RenewalEvent.workbook_id == asset.workbook_id)
                    & (RenewalEvent.asset_code == asset.asset_id)
                    & (RenewalEvent.renewal_type == RenewalType.DOMAIN.value)
                    & (RenewalEvent.effective_renewal_date == eff_date)
                    & (RenewalEvent.new_expiry_date == proposed_expiry)
                ),
            )
        ).first()
        if dup is not None:
            db.session.rollback()
            raise DomainRenewalError(
                "A renewal history event already exists for this domain renewal.",
                409,
                "DUPLICATE_RENEWAL_EVENT",
            )

        event_retention = _cap_retention_to_parents(stamp_retention_fields(), wb, asset)
        renewal_event = RenewalEvent(
            event_id=f"RNW-{uuid.uuid4().hex[:8].upper()}",
            workbook_id=asset.workbook_id,
            asset_id=asset.id,
            asset_code=asset.asset_id,
            organisation=asset.organisation,
            hostname_or_root_domain=asset.domain_or_subdomain,
            asset_type=asset.asset_type,
            renewal_type=RenewalType.DOMAIN.value,
            previous_issue_or_start_date=prev_start,
            previous_expiry_date=recorded_prev,
            new_issue_or_start_date=pending.parsed_renewal_start_date,
            new_expiry_date=proposed_expiry,
            effective_renewal_date=eff_date,
            source_channel=pending.source_channel,
            authorised_sender=pending.sender_identity,
            verification_method="REVIEWER_APPROVAL",
            confirmation_status="CONFIRMED",
            provider=pending.proposed_registrar or asset.domain_registrar,
            renewal_cost=pending.proposed_renewal_cost,
            currency=pending.proposed_currency,
            invoice_reference=pending.transaction_reference or pending.evidence_reference,
            pending_update_id=pending.id,
            related_update_code=pending.update_id,
            approved_by_user_id=user.id,
            approved_by_email=user.email,
            approval_timestamp=now,
            notes=pending.notes or f"Approved from {pending.update_id}",
            **event_retention,
        )
        db.session.add(renewal_event)

        # 7. Cancel outdated PENDING DOMAIN reminders for previous expiry cycle (SSL untouched)
        from app.services.monitoring_service import cancel_old_cycle_reminders

        cancel_old_cycle_reminders(asset.id, "DOMAIN", proposed_expiry)

        # 8. Recalculate domain status independently of SSL
        statuses = refresh_asset_status_fields(asset)
        pending.asset_id = asset.id

        record_audit_event(
            user.email,
            "DOMAIN_RENEWAL_APPROVED",
            "pending_update",
            pending.update_id,
            "SUCCESS",
            f"Approved domain renewal for {asset.asset_id}: "
            f"{recorded_prev.isoformat() if recorded_prev else 'Unknown'} -> {proposed_expiry.isoformat()} (event {renewal_event.event_id})",
            actor_id=user.id,
        )
        db.session.commit()

        return {
            "pending": pending.to_dict(),
            "renewal_event": renewal_event.to_dict(),
            "domain_status": statuses["domain"],
            "created_renewal_event": True,
            "message": f"Domain renewal approved and applied ({renewal_event.event_id}).",
        }
    except DomainRenewalError:
        raise
    except IntegrityError as exc:
        db.session.rollback()
        raise DomainRenewalError(
            "Duplicate renewal event or concurrent conflict prevented. No changes were saved.",
            409,
            "INTEGRITY_CONFLICT",
        ) from exc
    except Exception as exc:
        db.session.rollback()
        raise DomainRenewalError(
            "Database transaction failed and was rolled back safely.",
            500,
            "TRANSACTION_FAILED",
        ) from exc


def reject_domain_renewal(user, pending_id: int, reason: str, allow_legacy_open: bool = False) -> dict[str, Any]:
    """Reject a pending domain renewal without modifying the verified expiry date or SSL fields."""
    if user is None or not is_record_accessible(user):
        raise DomainRenewalError("Authenticated non-expired user required.", 401, "UNAUTHENTICATED")
    if not user_has_permission(user, PERM_APPROVE_UPDATES):
        raise DomainRenewalError("Only authorised reviewers can reject domain renewals.", 403, "INSUFFICIENT_ROLE")

    cleaned_reason = _clean_text(reason, "Rejection reason", 1000)
    if not cleaned_reason:
        raise DomainRenewalError("A rejection reason is required.", 400, "MISSING_REASON")

    wb = _require_active_wb()
    now = utc_now()
    valid_open = OPEN_PENDING_STATUSES if allow_legacy_open else frozenset({PendingStatus.PENDING.value})

    pending = prevent_expired_record_access(
        PendingUpdate.query.filter_by(id=pending_id, workbook_id=wb.id), PendingUpdate
    ).first()
    if pending is None:
        raise DomainRenewalError("Pending domain renewal not found in the active workbook.", 404, "NOT_FOUND")
    if (pending.update_type or "").upper().strip() != RenewalType.DOMAIN.value:
        raise DomainRenewalError("Only DOMAIN renewal submissions can be rejected via this workflow.", 400, "WRONG_UPDATE_TYPE")
    if not user_can_access_asset(user, pending.target_asset_code):
        raise DomainRenewalError("You do not have access to this domain asset.", 403, "ASSET_ACCESS_DENIED")
    if pending.processing_status in TERMINAL_PENDING_STATUSES:
        raise DomainRenewalError(
            f"Submission is already finalized ({pending.processing_status}).",
            409,
            "ALREADY_FINALIZED",
        )
    if pending.processing_status not in valid_open:
        raise DomainRenewalError(
            f"Submission status '{pending.processing_status}' is not eligible for rejection.",
            409,
            "INVALID_STATE",
        )

    try:
        claimed = (
            PendingUpdate.query.filter(
                PendingUpdate.id == pending_id,
                PendingUpdate.workbook_id == wb.id,
                PendingUpdate.update_type == RenewalType.DOMAIN.value,
                PendingUpdate.processing_status.in_(valid_open),
                PendingUpdate.expires_at > now,
                PendingUpdate.retention_status == "ACTIVE",
                PendingUpdate.scheduled_deletion_status != "DELETED",
            ).update(
                {
                    "processing_status": PendingStatus.REJECTED.value,
                    "reviewer_id": user.id,
                    "confirmation_timestamp": now,
                    "rejection_reason": cleaned_reason,
                },
                synchronize_session=False,
            )
        )
        if claimed != 1:
            db.session.rollback()
            raise DomainRenewalError("Submission is already finalized or unavailable.", 409, "CONCURRENT_CONFLICT")

        db.session.expire(pending)
        pending = db.session.get(PendingUpdate, pending_id)

        asset = None
        if pending.asset_id is not None:
            asset = prevent_expired_record_access(
                Asset.query.filter_by(id=pending.asset_id, workbook_id=wb.id), Asset
            ).first()
        if asset is None and pending.target_asset_code:
            asset = prevent_expired_record_access(
                Asset.query.filter_by(asset_id=pending.target_asset_code, workbook_id=wb.id), Asset
            ).first()
        domain_status = _recompute_domain_in_progress_after_finalization(asset, pending.id)

        record_audit_event(
            user.email,
            "DOMAIN_RENEWAL_REJECTED",
            "pending_update",
            pending.update_id,
            "SUCCESS",
            cleaned_reason[:300],
            actor_id=user.id,
        )
        db.session.commit()
        return {
            "pending": pending.to_dict(),
            "domain_status": domain_status,
            "message": "Domain renewal submission rejected. Verified expiry date was preserved.",
        }
    except DomainRenewalError:
        raise
    except Exception as exc:
        db.session.rollback()
        raise DomainRenewalError(
            "Database transaction failed and was rolled back safely.",
            500,
            "TRANSACTION_FAILED",
        ) from exc


def cancel_domain_renewal(user, pending_id: int, reason: str | None = None) -> dict[str, Any]:
    """Cancel an open pending submission (submitter or authorised admin only)."""
    if user is None or not is_record_accessible(user):
        raise DomainRenewalError("Authenticated non-expired user required.", 401, "UNAUTHENTICATED")

    cleaned_reason = _clean_text(reason, "Cancellation reason", 1000) or "Cancelled by user."
    wb = _require_active_wb()
    now = utc_now()

    pending = prevent_expired_record_access(
        PendingUpdate.query.filter_by(id=pending_id, workbook_id=wb.id), PendingUpdate
    ).first()
    if pending is None:
        raise DomainRenewalError("Pending submission not found in the active workbook.", 404, "NOT_FOUND")
    if not user_can_access_asset(user, pending.target_asset_code):
        raise DomainRenewalError("You do not have access to this domain asset.", 403, "ASSET_ACCESS_DENIED")

    is_admin = user_has_permission(user, PERM_APPROVE_UPDATES)
    is_owner = (
        pending.submitted_by_user_id is not None and pending.submitted_by_user_id == user.id
    ) or (
        (pending.sender_identity or "").strip().lower() == (user.email or "").strip().lower()
        and user_has_permission(user, PERM_SUBMIT_UPDATE)
    )
    if not (is_admin or is_owner):
        raise DomainRenewalError(
            "Only the original submitter or an authorised administrator can cancel this submission.",
            403,
            "CANCEL_FORBIDDEN",
        )

    if pending.processing_status in TERMINAL_PENDING_STATUSES:
        raise DomainRenewalError(
            f"Submission is already finalized ({pending.processing_status}) and cannot be cancelled.",
            409,
            "ALREADY_FINALIZED",
        )

    try:
        claimed = (
            PendingUpdate.query.filter(
                PendingUpdate.id == pending_id,
                PendingUpdate.workbook_id == wb.id,
                PendingUpdate.processing_status.in_(OPEN_PENDING_STATUSES),
                PendingUpdate.expires_at > now,
                PendingUpdate.retention_status == "ACTIVE",
                PendingUpdate.scheduled_deletion_status != "DELETED",
            ).update(
                {
                    "processing_status": PendingStatus.CANCELLED.value,
                    "cancelled_by_user_id": user.id,
                    "cancelled_at": now,
                    "cancellation_reason": cleaned_reason,
                },
                synchronize_session=False,
            )
        )
        if claimed != 1:
            db.session.rollback()
            raise DomainRenewalError("Submission is already finalized or unavailable.", 409, "CONCURRENT_CONFLICT")

        db.session.expire(pending)
        pending = db.session.get(PendingUpdate, pending_id)

        asset = None
        if pending.asset_id is not None:
            asset = prevent_expired_record_access(
                Asset.query.filter_by(id=pending.asset_id, workbook_id=wb.id), Asset
            ).first()
        if asset is None and pending.target_asset_code:
            asset = prevent_expired_record_access(
                Asset.query.filter_by(asset_id=pending.target_asset_code, workbook_id=wb.id), Asset
            ).first()
        domain_status = None
        if (pending.update_type or "").upper().strip() == RenewalType.DOMAIN.value:
            domain_status = _recompute_domain_in_progress_after_finalization(asset, pending.id)

        record_audit_event(
            user.email,
            "DOMAIN_RENEWAL_CANCELLED",
            "pending_update",
            pending.update_id,
            "SUCCESS",
            cleaned_reason[:300],
            actor_id=user.id,
        )
        db.session.commit()
        return {
            "pending": pending.to_dict(),
            "domain_status": domain_status,
            "message": "Submission cancelled. Verified expiry date was preserved.",
        }
    except DomainRenewalError:
        raise
    except Exception as exc:
        db.session.rollback()
        raise DomainRenewalError(
            "Database transaction failed and was rolled back safely.",
            500,
            "TRANSACTION_FAILED",
        ) from exc


def _paginate_query(query, page: int = 1, per_page: int = 25):
    safe_page = max(1, int(page or 1))
    safe_per = max(1, min(100, int(per_page or 25)))
    total = query.count()
    total_pages = max(1, (total + safe_per - 1) // safe_per)
    safe_page = min(safe_page, total_pages)
    rows = query.offset((safe_page - 1) * safe_per).limit(safe_per).all()
    return rows, total, safe_page, safe_per, total_pages


def list_domain_renewal_submissions(
    user,
    status_filter: str = "",
    asset_code: str = "",
    page: int = 1,
    per_page: int = 25,
) -> dict[str, Any]:
    wb = _require_active_wb()
    query = filter_pending_for_user(
        prevent_expired_record_access(
            PendingUpdate.query.filter_by(workbook_id=wb.id, update_type=RenewalType.DOMAIN.value),
            PendingUpdate,
        ),
        user,
    )
    if status_filter:
        query = query.filter(PendingUpdate.processing_status == status_filter.upper().strip())
    if asset_code:
        query = query.filter(PendingUpdate.target_asset_code == asset_code.strip())
    ordered = query.order_by(desc(PendingUpdate.received_at))
    rows, total, safe_page, safe_per, total_pages = _paginate_query(ordered, page, per_page)
    items = [p.to_dict() for p in rows]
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


def get_domain_renewal_detail(user, pending_id: int) -> dict[str, Any]:
    wb = _require_active_wb()
    pending = prevent_expired_record_access(
        PendingUpdate.query.filter_by(id=pending_id, workbook_id=wb.id, update_type=RenewalType.DOMAIN.value),
        PendingUpdate,
    ).first()
    if pending is None:
        raise DomainRenewalError("Domain renewal submission not found.", 404, "NOT_FOUND")
    if not user_can_access_asset(user, pending.target_asset_code):
        raise DomainRenewalError("You do not have access to this domain asset.", 403, "ASSET_ACCESS_DENIED")
    return {"pending": pending.to_dict()}


def list_domain_renewal_history(
    user,
    asset_code: str = "",
    q: str = "",
    page: int = 1,
    per_page: int = 25,
) -> dict[str, Any]:
    wb = _require_active_wb()
    query = filter_renewals_for_user(
        prevent_expired_record_access(
            RenewalEvent.query.filter_by(workbook_id=wb.id, renewal_type=RenewalType.DOMAIN.value),
            RenewalEvent,
        ),
        user,
    )
    if asset_code:
        query = query.filter(RenewalEvent.asset_code == asset_code.strip())
    if q:
        esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{esc}%"
        query = query.filter(
            or_(
                RenewalEvent.event_id.ilike(pattern, escape="\\"),
                RenewalEvent.asset_code.ilike(pattern, escape="\\"),
                RenewalEvent.hostname_or_root_domain.ilike(pattern, escape="\\"),
                RenewalEvent.provider.ilike(pattern, escape="\\"),
                RenewalEvent.related_update_code.ilike(pattern, escape="\\"),
            )
        )
    ordered = query.order_by(desc(RenewalEvent.effective_renewal_date), desc(RenewalEvent.created_at))
    rows, total, safe_page, safe_per, total_pages = _paginate_query(ordered, page, per_page)
    items = []
    for ev in rows:
        d = ev.to_dict()
        d["organisation"] = ev.organisation or (ev.asset.organisation if ev.asset else None)
        d["hostname_or_root_domain"] = ev.hostname_or_root_domain or (
            ev.asset.domain_or_subdomain if ev.asset else None
        )
        d["asset_type"] = ev.asset_type
        d["source_channel"] = ev.source_channel
        d["authorised_sender"] = ev.authorised_sender
        d["verification_method"] = ev.verification_method
        d["notes"] = ev.notes
        items.append(d)
    return {
        "has_active_workbook": True,
        "items": items,
        "total": total,
        "page": safe_page,
        "per_page": safe_per,
        "total_pages": total_pages,
        "renewal_type": RenewalType.DOMAIN.value,
        "retention_days": 10,
    }
