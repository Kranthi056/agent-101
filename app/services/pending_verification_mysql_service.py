"""Pure-PyMySQL pending update approval, rejection, and clarification service (Phase 3).

Preserves:
- Atomic conditional status claim (prevents concurrent double-approve / double-reject).
- Self-approval prevention (`comparison_service.is_self_approval`).
- Blank-incoming & stale-snapshot protection (`comparison_service.compare_field_change`).
- Strict domain/SSL field isolation via allowlisted `resolve_target_asset_field`.
- Immutable `original_domain_purchase_date`.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Callable

from app.repositories.asset_access_repository import AssetAccessRepository
from app.repositories.asset_repository import AssetRepository
from app.repositories.pending_update_repository import (
    TERMINAL_PENDING_STATUSES,
    PendingUpdateRepository,
)
from app.repositories.verification_repository import VerificationRepository
from app.repositories.workbook_repository import WorkbookRepository
from app.services.comparison_service import (
    compare_field_change,
    is_self_approval,
    resolve_target_asset_field,
)
from app.services.status_service import DEFAULT_WARNING_THRESHOLD_DAYS, compute_asset_statuses
from app.utils.time_utils import IST, compute_expiry, ensure_utc, utc_now
from database.transaction import transaction

ADMIN_ROLES = frozenset({"SUPER_ADMIN", "ADMIN"})


class PendingVerificationError(ValueError):
    def __init__(self, message: str, status_code: int = 400, code: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _parse_iso_date(raw: Any) -> dt.date | None:
    if raw is None:
        return None
    if isinstance(raw, dt.date):
        return raw if not isinstance(raw, dt.datetime) else raw.date()
    text = str(raw).strip()
    if not text:
        return None
    return dt.date.fromisoformat(text)


def _user_can_access_asset(pool: Any, user: Any, asset_code: str, now: dt.datetime) -> bool:
    if getattr(user, "role", None) in ADMIN_ROLES:
        return True
    uid = getattr(user, "id", None)
    if uid is None:
        return False
    return AssetAccessRepository(pool=pool).user_has_asset_access(int(uid), asset_code, now=now)


def apply_pending_action_mysql(
    *,
    pool: Any,
    user: Any,
    workbook_id: str,
    pending_id: int,
    action: str,
    reason: str = "",
    expected_version: int | None = None,
    can_approve_permission: bool = True,
    audit_callback: Callable[..., None] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Execute APPROVE, REJECT, CLARIFY, or CANCEL atomically against MySQL repositories."""
    act = (action or "").strip().upper()
    clean_reason = (reason or "").strip()
    if act not in ("APPROVE", "REJECT", "CLARIFY", "CANCEL"):
        raise PendingVerificationError(
            "Invalid action. Expected APPROVE, REJECT, CLARIFY, or CANCEL.", 400
        )
    if act != "CANCEL" and not can_approve_permission:
        raise PendingVerificationError(
            "Forbidden: only authorised reviewers can approve, reject, or request clarification.",
            403,
        )
    if act == "REJECT" and not clean_reason:
        raise PendingVerificationError("A rejection reason is required.", 400)

    ts = ensure_utc(now) or utc_now()
    pending_repo = PendingUpdateRepository(pool=pool)
    asset_repo = AssetRepository(pool=pool)

    with transaction(pool=pool) as conn:
        pending = pending_repo.find_by_id(pending_id, workbook_id=workbook_id, now=ts, connection=conn)
        if pending is None:
            raise PendingVerificationError("Pending update not found in the active workbook.", 404)

        if not _user_can_access_asset(pool, user, str(pending["target_asset_code"]), ts):
            raise PendingVerificationError("You do not have access to this asset.", 403)

        if pending["processing_status"] in TERMINAL_PENDING_STATUSES:
            raise PendingVerificationError(
                f"Update is already finalized ({pending['processing_status']}).",
                409,
            )

        actor_id = getattr(user, "id", None)
        actor_email = getattr(user, "email", "") or ""
        if act == "CANCEL":
            submitter_id = pending.get("submitted_by_user_id")
            is_submitter = actor_id is not None and submitter_id is not None and int(actor_id) == int(submitter_id)
            if not (is_submitter or can_approve_permission):
                raise PendingVerificationError(
                    "Only the submitter or an authorised reviewer can cancel this pending update.",
                    403,
                    code="FORBIDDEN",
                )
            cancel_updates: dict[str, Any] = {
                "processing_status": "CANCELLED",
                "reviewer_id": actor_id,
                "confirmation_timestamp": ts,
            }
            if clean_reason:
                cancel_updates["rejection_reason"] = clean_reason[:1000]
            claimed = pending_repo.atomic_claim_status(
                pending_id,
                workbook_id,
                updates=cancel_updates,
                expected_version=expected_version,
                now=ts,
                connection=conn,
            )
            if claimed != 1:
                raise PendingVerificationError(
                    "Update is already finalized or no longer available.",
                    409,
                )
            upd_type_cancel = str(pending.get("update_type") or "").upper().strip()
            if upd_type_cancel in ("DOMAIN", "SSL"):
                asset = None
                if pending.get("asset_id") is not None:
                    asset = asset_repo.find_by_id(int(pending["asset_id"]), workbook_id=workbook_id, now=ts, connection=conn)
                if asset is None and pending.get("target_asset_code"):
                    asset = asset_repo.find_by_code(workbook_id, str(pending["target_asset_code"]), now=ts, connection=conn)
                if asset is not None:
                    open_siblings = [
                        sib
                        for sib in pending_repo.list_open_for_workbook(workbook_id, now=ts, connection=conn)
                        if int(sib.get("id") or 0) != int(pending_id)
                        and str(sib.get("target_asset_code") or "") == str(pending.get("target_asset_code") or "")
                        and str(sib.get("update_type") or "").upper().strip() == upd_type_cancel
                    ]
                    if not open_siblings:
                        flag_field = (
                            "domain_renewal_in_progress"
                            if upd_type_cancel == "DOMAIN"
                            else "ssl_renewal_in_progress"
                        )
                        asset_repo.update_approved_fields(
                            int(asset["id"]),
                            workbook_id,
                            {flag_field: False},
                            preserve_immutable_purchase_date=True,
                            now=ts,
                            connection=conn,
                        )
            if audit_callback:
                audit_callback(
                    actor_email,
                    "PENDING_CANCELLED",
                    "pending_update",
                    pending["update_id"],
                    "SUCCESS",
                    f"Cancelled {upd_type_cancel or 'PENDING'} update for {pending['target_asset_code']}",
                    actor_id=actor_id,
                )
            reloaded = pending_repo.find_by_id(pending_id, workbook_id=workbook_id, now=ts, connection=conn)
            return {
                "pending": reloaded or {**pending, **cancel_updates},
                "message": "Pending update cancelled.",
            }

        if act == "APPROVE" and is_self_approval(pending, actor_user_id=actor_id, actor_email=actor_email):
            if audit_callback:
                audit_callback(
                    actor_email,
                    "PENDING_APPROVAL_DENIED",
                    "pending_update",
                    pending["update_id"],
                    "DENIED",
                    "Self-approval blocked: reviewer matches submitter.",
                    actor_id=actor_id,
                )
            raise PendingVerificationError(
                "You cannot approve your own pending update. Another authorised reviewer must approve it.",
                403,
                code="SELF_APPROVAL_FORBIDDEN",
            )

        target_status = (
            "NEEDS_CLARIFICATION"
            if act == "CLARIFY"
            else "REJECTED"
            if act == "REJECT"
            else "APPLIED"
        )
        claim_updates: dict[str, Any] = {
            "processing_status": target_status,
            "reviewer_id": actor_id,
        }
        if act == "REJECT":
            claim_updates["rejection_reason"] = clean_reason[:1000]
            claim_updates["confirmation_timestamp"] = ts
        elif act == "APPROVE":
            claim_updates["confirmation_timestamp"] = ts
        elif act == "CLARIFY" and clean_reason:
            prev_notes = pending.get("notes") or ""
            claim_updates["notes"] = (f"{prev_notes}\n{clean_reason}" if prev_notes else clean_reason).strip()[:2000]

        claimed = pending_repo.atomic_claim_status(
            pending_id,
            workbook_id,
            updates=claim_updates,
            expected_version=expected_version,
            now=ts,
            connection=conn,
        )
        if claimed != 1:
            raise PendingVerificationError(
                "Update is already finalized or no longer available.",
                409,
            )

        if act == "CLARIFY":
            if audit_callback:
                audit_callback(
                    actor_email,
                    "PENDING_CLARIFICATION_REQUESTED",
                    "pending_update",
                    pending["update_id"],
                    "SUCCESS",
                    f"Requested clarification for {pending['target_asset_code']}",
                    actor_id=actor_id,
                )
            reloaded = pending_repo.find_by_id(pending_id, workbook_id=workbook_id, now=ts, connection=conn)
            return {"pending": reloaded or {**pending, **claim_updates}, "message": "Marked as needing clarification."}

        if act == "REJECT":
            if audit_callback:
                audit_callback(
                    actor_email,
                    "PENDING_REJECTED",
                    "pending_update",
                    pending["update_id"],
                    "SUCCESS",
                    f"Rejected update for {pending['target_asset_code']}",
                    actor_id=actor_id,
                )
            reloaded = pending_repo.find_by_id(pending_id, workbook_id=workbook_id, now=ts, connection=conn)
            return {"pending": reloaded or {**pending, **claim_updates}, "message": "Pending update rejected."}

        # APPROVE: resolve target asset within active workbook
        asset = None
        if pending.get("asset_id") is not None:
            asset = asset_repo.find_by_id(int(pending["asset_id"]), workbook_id=workbook_id, now=ts, connection=conn)
        if asset is None and pending.get("target_asset_code"):
            asset = asset_repo.find_by_code(workbook_id, str(pending["target_asset_code"]), now=ts, connection=conn)
        if asset is None:
            raise PendingVerificationError("Target asset could not be matched in the active workbook.", 404)

        target_field, allowed, err = resolve_target_asset_field(
            pending.get("update_type") or "OTHER", pending.get("field_name")
        )
        if not allowed:
            raise PendingVerificationError(
                err or "Field is not permitted for this update type.",
                400,
                code="FIELD_NOT_ALLOWED",
            )

        open_siblings = [
            sib
            for sib in pending_repo.list_open_for_workbook(workbook_id, now=ts, connection=conn)
            if int(sib.get("id") or 0) != int(pending_id)
            and str(sib.get("target_asset_code") or "") == str(pending.get("target_asset_code") or "")
        ]
        comp = compare_field_change(
            asset,
            pending,
            open_siblings,
            can_approve_permission=True,
            has_asset_access=True,
            actor_user_id=actor_id,
            actor_email=actor_email,
            now_utc=ts,
        )
        if comp["is_blank_incoming"]:
            raise PendingVerificationError(
                "Incoming value is blank and cannot overwrite an existing asset field.",
                400,
                code="BLANK_INCOMING_VALUE",
            )
        if comp["is_stale_conflict"]:
            raise PendingVerificationError(
                "Asset value changed since this pending update was created; please review the conflict.",
                409,
                code="STALE_SNAPSHOT_CONFLICT",
            )

        # Immutable original_domain_purchase_date guard
        if target_field in ("original_domain_purchase_date", "domain_purchase_date") and asset.get("original_domain_purchase_date") is not None:
            raise PendingVerificationError(
                "original_domain_purchase_date is immutable once recorded.",
                409,
                code="IMMUTABLE_FIELD",
            )

        asset_updates: dict[str, Any] = {}
        proposed = pending.get("proposed_value")
        upd_type = (pending.get("update_type") or "").upper().strip()

        new_date_val: dt.date | None = None
        if target_field and target_field.endswith("_date"):
            parsed_d = pending.get("parsed_expiry_date") if "expiry" in target_field else pending.get("parsed_renewal_start_date")
            new_date_val = _parse_iso_date(parsed_d if parsed_d is not None else proposed)
            asset_updates[target_field] = new_date_val
        elif target_field:
            asset_updates[target_field] = proposed

        other_open_same_type = any(
            str(sib.get("update_type") or "").upper().strip() == upd_type
            for sib in open_siblings
        )

        # Maintain strict domain/SSL independence; clear in-progress flag only if no other open renewal exists
        if upd_type == "SSL":
            asset_updates["ssl_verification_status"] = "Verified"
            if not other_open_same_type:
                asset_updates["ssl_renewal_in_progress"] = False
        elif upd_type == "DOMAIN":
            asset_updates["domain_verification_status"] = "Verified"
            if not other_open_same_type:
                asset_updates["domain_renewal_in_progress"] = False

        created_renewal_event_id: int | None = None
        if asset_updates:
            asset_updates["last_independently_verified_at"] = ts
            asset_updates["verification_status"] = "Verified"
            asset_repo.update_approved_fields(
                int(asset["id"]),
                workbook_id,
                asset_updates,
                preserve_immutable_purchase_date=True,
                now=ts,
                connection=conn,
            )
            wb_repo = WorkbookRepository(pool=pool)
            raw_thresh = wb_repo.get_system_setting(
                "expiry_warning_threshold_days",
                default=str(DEFAULT_WARNING_THRESHOLD_DAYS),
                connection=conn,
            )
            try:
                eff_threshold = max(0, int(raw_thresh)) if raw_thresh is not None else DEFAULT_WARNING_THRESHOLD_DAYS
            except (TypeError, ValueError):
                eff_threshold = DEFAULT_WARNING_THRESHOLD_DAYS

            merged_asset = {**asset, **asset_updates}
            from types import SimpleNamespace

            computed = compute_asset_statuses(
                SimpleNamespace(
                    domain_expiry_date=merged_asset.get("domain_expiry_date"),
                    domain_renewal_in_progress=bool(merged_asset.get("domain_renewal_in_progress")),
                    ssl_expiry_date=merged_asset.get("ssl_expiry_date"),
                    ssl_renewal_in_progress=bool(merged_asset.get("ssl_renewal_in_progress")),
                ),
                threshold_days=eff_threshold,
            )
            asset_repo.update_statuses(
                int(asset["id"]),
                workbook_id,
                domain_renewal_status=computed["domain"]["status"],
                ssl_renewal_status=computed["ssl"]["status"],
                now=ts,
                connection=conn,
            )

            # Record RenewalEvent for approved DOMAIN or SSL expiry renewals (10-day retention applies)
            if upd_type in ("DOMAIN", "SSL") and target_field in ("domain_expiry_date", "ssl_expiry_date") and new_date_val is not None:
                prev_exp = asset.get("domain_expiry_date") if upd_type == "DOMAIN" else asset.get("ssl_expiry_date")
                prev_start = (
                    asset.get("latest_domain_renewal_start_date")
                    if upd_type == "DOMAIN"
                    else asset.get("ssl_issue_date")
                )
                new_start = _parse_iso_date(pending.get("parsed_renewal_start_date"))
                ev_exp = ensure_utc(asset.get("expires_at")) or compute_expiry(ts, 10)
                ver_repo = VerificationRepository(pool=pool)
                created_renewal_event_id = ver_repo.create_renewal_event(
                    {
                        "event_id": f"REN-{uuid.uuid4().hex[:8].upper()}",
                        "workbook_id": workbook_id,
                        "asset_id": int(asset["id"]),
                        "asset_code": str(asset["asset_id"]),
                        "organisation": asset.get("organisation"),
                        "hostname_or_root_domain": asset.get("domain_or_subdomain"),
                        "asset_type": asset.get("asset_type"),
                        "renewal_type": upd_type,
                        "previous_issue_or_start_date": prev_start,
                        "previous_expiry_date": prev_exp,
                        "new_issue_or_start_date": new_start,
                        "new_expiry_date": new_date_val,
                        "effective_renewal_date": new_start or (ensure_utc(ts) or utc_now()).astimezone(IST).date(),
                        "source_channel": pending.get("source_channel") or "MANUAL_REVIEW",
                        "authorised_sender": pending.get("sender_identity"),
                        "verification_method": "MANUAL_REVIEWER_APPROVAL",
                        "confirmation_status": "CONFIRMED",
                        "provider": asset.get("domain_registrar") if upd_type == "DOMAIN" else asset.get("ssl_provider"),
                        "renewal_cost": pending.get("proposed_renewal_cost"),
                        "currency": pending.get("proposed_currency"),
                        "invoice_reference": pending.get("transaction_reference"),
                        "pending_update_id": int(pending_id),
                        "related_update_code": pending.get("update_id"),
                        "approved_by_user_id": actor_id,
                        "approved_by_email": actor_email,
                        "approval_timestamp": ts,
                        "notes": clean_reason or pending.get("notes"),
                        "created_at": ts,
                        "expires_at": ev_exp,
                    },
                    now=ts,
                    connection=conn,
                )

        if audit_callback:
            audit_callback(
                actor_email,
                "PENDING_APPROVED",
                "pending_update",
                pending["update_id"],
                "SUCCESS",
                f"Applied {upd_type} update to {asset['asset_id']}",
                actor_id=actor_id,
            )
        reloaded_pending = pending_repo.find_by_id(pending_id, workbook_id=workbook_id, now=ts, connection=conn)
        reloaded_asset = asset_repo.find_by_id(int(asset["id"]), workbook_id=workbook_id, now=ts, connection=conn)
        return {
            "pending": reloaded_pending or {**pending, **claim_updates},
            "asset": reloaded_asset or asset,
            "renewal_event_id": created_renewal_event_id,
            "message": "Pending update approved and applied.",
        }
