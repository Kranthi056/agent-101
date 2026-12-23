"""Reusable comparison, classification, and conflict-detection service (Prompt 9).

Pure Python standard-library module so rules are cleanly shared across Flask routes,
services, and isolated unit tests without duplicating approval workflows.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
UTC = dt.timezone.utc

OPEN_PENDING_STATUSES: frozenset[str] = frozenset(
    {
        "RECEIVED",
        "PARSED",
        "NEEDS_CLARIFICATION",
        "PENDING_CONFIRMATION",
        "PENDING",
    }
)
TERMINAL_PENDING_STATUSES: frozenset[str] = frozenset(
    {
        "APPLIED",
        "APPROVED",
        "REJECTED",
        "VERIFIED",
        "CANCELLED",
    }
)

# Canonical update-type contracts enforcing strict domain/SSL isolation
UPDATE_TYPE_CONTRACTS: dict[str, dict[str, Any]] = {
    "DOMAIN": {
        "label": "Domain Record",
        "allowed_fields": frozenset(
            {
                "domain_expiry_date",
                "latest_domain_renewal_start_date",
                "domain_registrar",
                "dns_provider",
                "domain_auto_renew",
                "domain_renewal_in_progress",
                "original_domain_purchase_date",
            }
        ),
        "immutable_fields": frozenset({"original_domain_purchase_date"}),
        "renewal_event_fields": frozenset({"", "domain_expiry_date"}),
        "approval_workflow": "domain_renewal_service.approve_domain_renewal (for expiry) / dashboard.api_pending_action (other domain fields)",
        "rejection_workflow": "domain_renewal_service.reject_domain_renewal (for expiry) / dashboard.api_pending_action (other domain fields)",
        "cancel_allowed": True,
        "notes": "Strictly isolated from SSL fields. Rejecting/cancelling preserves verified domain expiry and clears renewal progress only if no other open domain renewal exists.",
    },
    "SSL": {
        "label": "SSL Certificate",
        "allowed_fields": frozenset(
            {
                "ssl_expiry_date",
                "ssl_issue_date",
                "ssl_provider",
                "ssl_issuer",
                "ssl_hostname",
                "ssl_type",
                "ssl_auto_renew",
                "ssl_renewal_in_progress",
            }
        ),
        "immutable_fields": frozenset({"original_domain_purchase_date"}),
        "renewal_event_fields": frozenset({"", "ssl_expiry_date"}),
        "approval_workflow": "dashboard.api_pending_action (SSL allowlist + stale snapshot + self-approval guard)",
        "rejection_workflow": "dashboard.api_pending_action (REJECT)",
        "cancel_allowed": False,
        "notes": "Strictly isolated from Domain fields and original_domain_purchase_date. SSL_READER metadata is allowlist-copied only on explicit approval.",
    },
    "WEBSITE": {
        "label": "Website Metadata",
        "allowed_fields": frozenset(
            {
                "website_url",
                "website_status",
                "hosting_provider",
                "website_system",
            }
        ),
        "immutable_fields": frozenset({"original_domain_purchase_date"}),
        "renewal_event_fields": frozenset(),
        "approval_workflow": "dashboard.api_pending_action (WEBSITE allowlist)",
        "rejection_workflow": "dashboard.api_pending_action (REJECT)",
        "cancel_allowed": False,
        "notes": "Does not alter Domain/SSL expiry dates or create RenewalEvents.",
    },
    "IDENTITY": {
        "label": "Asset Identity",
        "allowed_fields": frozenset({"organisation"}),
        "immutable_fields": frozenset({"original_domain_purchase_date"}),
        "renewal_event_fields": frozenset(),
        "approval_workflow": "dashboard.api_pending_action (IDENTITY allowlist)",
        "rejection_workflow": "dashboard.api_pending_action (REJECT)",
        "cancel_allowed": False,
        "notes": "Does not alter Domain/SSL expiry dates or create RenewalEvents.",
    },
    "OTHER": {
        "label": "Operational Update",
        "allowed_fields": frozenset(),
        "immutable_fields": frozenset({"original_domain_purchase_date"}),
        "renewal_event_fields": frozenset(),
        "approval_workflow": "dashboard.api_pending_action (recorded as verified note only)",
        "rejection_workflow": "dashboard.api_pending_action (REJECT)",
        "cancel_allowed": False,
        "notes": "Never mutates expiry dates or immutable purchase history; does not create RenewalEvents.",
    },
}

_EMPTY_SENTINELS = frozenset({"", "not recorded", "unknown", "none", "null", "n/a", "-"})

# Map normalized field names to canonical Asset attribute names for live Current reads
_ASSET_FIELD_MAP: dict[str, str] = {
    "domain_expiry_date": "domain_expiry_date",
    "latest_domain_renewal_start_date": "latest_domain_renewal_start_date",
    "domain_registrar": "domain_registrar",
    "dns_provider": "dns_provider",
    "domain_auto_renew": "domain_auto_renew",
    "domain_renewal_in_progress": "domain_renewal_in_progress",
    "original_domain_purchase_date": "original_domain_purchase_date",
    "ssl_expiry_date": "ssl_expiry_date",
    "ssl_issue_date": "ssl_issue_date",
    "ssl_provider": "ssl_provider",
    "ssl_issuer": "ssl_issuer",
    "ssl_hostname": "ssl_hostname",
    "ssl_type": "ssl_type",
    "ssl_auto_renew": "ssl_auto_renew",
    "ssl_renewal_in_progress": "ssl_renewal_in_progress",
    "website_url": "website_url",
    "website_status": "website_status",
    "hosting_provider": "hosting_provider",
    "website_system": "website_system",
    "organisation": "organisation",
}

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def normalize_field_name(field_name: str | None) -> str:
    return re.sub(r"[\s\-_/]+", "_", (field_name or "").lower().strip())


def parse_strict_iso_date(value: Any) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _ISO_DATE_RE.match(text):
        return None
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        return None


def _ensure_utc(ts: dt.datetime | None) -> dt.datetime | None:
    if ts is None:
        return None
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


def _format_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        if float(value).is_integer():
            return str(int(value))
        return f"{float(value):.2f}"
    text = str(value).strip()
    return text if text != "" else None


def _canonical_compare_token(value: Any) -> str | None:
    formatted = _format_value(value)
    if formatted is None:
        return None
    lower = formatted.lower().strip()
    if lower in _EMPTY_SENTINELS:
        return None
    return lower


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def classify_source_channel(source_channel: str | None, update_type: str | None = None) -> dict[str, str]:
    """Classify a pending update's provenance cleanly without guessing unverified channels."""
    raw = (source_channel or "").strip()
    upper = raw.upper()
    upd = (update_type or "").upper().strip()

    if upper == "SSL_READER" or "SSL_READER" in upper:
        return {
            "category": "SSL_READER",
            "label": "SSL Certificate Observation",
            "badge": "bg-info-subtle text-info-emphasis border",
        }
    if "WORKBOOK" in upper:
        return {
            "category": "WORKBOOK_IMPORT",
            "label": "Workbook Import",
            "badge": "bg-secondary-subtle text-secondary-emphasis border",
        }
    if upper in ("WEB_DASHBOARD", "DASHBOARD") or "WEB_DASHBOARD" in upper:
        if upd == "DOMAIN":
            return {
                "category": "DOMAIN_RENEWAL_SUBMISSION",
                "label": "Domain Renewal Submission",
                "badge": "bg-primary-subtle text-primary-emphasis border",
            }
        return {
            "category": "OPERATIONAL_UPDATE",
            "label": "Dashboard Update",
            "badge": "bg-primary-subtle text-primary-emphasis border",
        }
    if any(tok in upper for tok in ("EMAIL", "GMAIL", "SMS", "WHATSAPP", "CHAT", "MESSAGE")):
        return {
            "category": "MESSAGE_INTAKE",
            "label": f"Authorised Message ({raw or 'Channel'})",
            "badge": "bg-light text-dark border",
        }
    return {
        "category": "OTHER",
        "label": raw or "Other Operational Update",
        "badge": "bg-light text-secondary border",
    }


def resolve_target_asset_field(update_type: str, field_name: str | None) -> tuple[str | None, bool, str | None]:
    """Resolve canonical Asset attribute for (update_type, field_name) enforcing strict isolation.

    Returns (asset_attr_name, is_allowed, validation_error).
    """
    upd_type = (update_type or "OTHER").upper().strip()
    field_norm = normalize_field_name(field_name)

    if field_norm == "renewal_event":
        return (
            None,
            False,
            "Merge-staged renewal events must be verified with structured start and expiry date fields before applying.",
        )

    if upd_type == "DOMAIN":
        if any(tok in field_norm for tok in ("ssl", "cert", "tls", "website", "hosting", "organisation", "organization")):
            return None, False, f"Unrecognized domain field '{field_name}'. No asset value was modified."
        if "purchase" in field_norm or "original" in field_norm:
            return "original_domain_purchase_date", True, None
        if "registrar" in field_norm:
            return "domain_registrar", True, None
        if "dns" in field_norm:
            return "dns_provider", True, None
        if "auto_renew" in field_norm:
            return "domain_auto_renew", True, None
        if "progress" in field_norm:
            return "domain_renewal_in_progress", True, None
        if not field_norm or any(tok in field_norm for tok in ("expiry", "renew", "start", "date")):
            if "start" in field_norm and "expiry" not in field_norm:
                return "latest_domain_renewal_start_date", True, None
            return "domain_expiry_date", True, None
        return None, False, f"Unrecognized domain field '{field_name}'. No asset value was modified."

    if upd_type == "SSL":
        if any(tok in field_norm for tok in ("domain", "registrar", "dns", "purchase", "original", "website", "hosting", "organisation", "organization")):
            return None, False, f"Unrecognized SSL field '{field_name}'. No asset value was modified."
        if "provider" in field_norm:
            return "ssl_provider", True, None
        if "issuer" in field_norm:
            return "ssl_issuer", True, None
        if "hostname" in field_norm:
            return "ssl_hostname", True, None
        if "type" in field_norm:
            return "ssl_type", True, None
        if "auto_renew" in field_norm:
            return "ssl_auto_renew", True, None
        if "progress" in field_norm:
            return "ssl_renewal_in_progress", True, None
        if not field_norm or any(tok in field_norm for tok in ("expiry", "renew", "issue", "date")):
            if "issue" in field_norm and "expiry" not in field_norm:
                return "ssl_issue_date", True, None
            return "ssl_expiry_date", True, None
        return None, False, f"Unrecognized SSL field '{field_name}'. No asset value was modified."

    if upd_type == "WEBSITE":
        if "url" in field_norm:
            return "website_url", True, None
        if "status" in field_norm:
            return "website_status", True, None
        if "hosting" in field_norm:
            return "hosting_provider", True, None
        if "system" in field_norm:
            return "website_system", True, None
        return "notes", True, None

    if upd_type == "IDENTITY":
        if "organisation" in field_norm:
            return "organisation", True, None
        return "notes", True, None

    # OTHER: safe operational note only (never mutates expiry or immutable fields)
    if "organisation" in field_norm:
        return "organisation", True, None
    return "notes", True, None


def compute_pending_age(received_at: dt.datetime | None, now_utc: dt.datetime | None = None) -> tuple[float | None, str]:
    rec = _ensure_utc(received_at)
    if rec is None:
        return None, "Not recorded"
    now = _ensure_utc(now_utc) or dt.datetime.now(UTC)
    delta_seconds = max(0.0, (now - rec).total_seconds())
    hours = round(delta_seconds / 3600.0, 1)
    if delta_seconds < 3600:
        mins = max(1, int(delta_seconds // 60))
        return hours, f"{mins}m"
    if delta_seconds < 86400:
        return hours, f"{int(delta_seconds // 3600)}h"
    days = int(delta_seconds // 86400)
    rem_hours = int((delta_seconds % 86400) // 3600)
    return hours, f"{days}d {rem_hours}h" if rem_hours else f"{days}d"


def is_self_approval(pending: Any, actor_user_id: int | None, actor_email: str | None) -> bool:
    sub_uid = _get_field(pending, "submitted_by_user_id")
    if sub_uid is not None and actor_user_id is not None and sub_uid == actor_user_id:
        return True
    sender = str(_get_field(pending, "sender_identity") or "").strip().lower()
    actor = str(actor_email or "").strip().lower()
    return bool(sender and actor and sender == actor)


def compare_field_change(
    asset: Any,
    pending: Any,
    competing_open_records: list[Any] | None = None,
    *,
    can_approve_permission: bool = False,
    can_submit_permission: bool = False,
    has_asset_access: bool = True,
    actor_user_id: int | None = None,
    actor_email: str | None = None,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Compare one PendingUpdate against the live verified Current Asset record.

    Enforces update-type field allowlists, detects blank incoming values, stale snapshot
    conflicts, competing open pending updates, immutable-field protection, and exact
    approval/cancellation eligibility.
    """
    upd_type = str(_get_field(pending, "update_type") or "OTHER").upper().strip()
    raw_field_name = _get_field(pending, "field_name")
    field_norm = normalize_field_name(raw_field_name)
    status = str(_get_field(pending, "processing_status") or "").upper().strip()
    is_terminal = status in TERMINAL_PENDING_STATUSES
    is_open = status in OPEN_PENDING_STATUSES

    pending_id = _get_field(pending, "id")
    update_id = _get_field(pending, "update_id")
    target_asset_code = _get_field(pending, "target_asset_code")
    source_channel = _get_field(pending, "source_channel")
    source_info = classify_source_channel(source_channel, upd_type)
    contract = UPDATE_TYPE_CONTRACTS.get(upd_type, UPDATE_TYPE_CONTRACTS["OTHER"])

    asset_attr, is_field_allowed, field_error = resolve_target_asset_field(upd_type, raw_field_name)
    is_immutable_field = asset_attr == "original_domain_purchase_date"

    # Canonical live Current verified value from Sheet 1 (never falls back across Domain/SSL)
    current_raw = _get_field(asset, asset_attr) if (asset is not None and asset_attr) else None
    current_display = _format_value(current_raw)

    # Snapshot recorded when pending update was queued
    prev_expiry = _get_field(pending, "previous_expiry_date")
    prev_value_raw = _get_field(pending, "previous_value")
    snapshot_raw = prev_expiry if prev_expiry is not None else prev_value_raw
    snapshot_display = _format_value(snapshot_raw)

    # Incoming / proposed value
    parsed_expiry = _get_field(pending, "parsed_expiry_date")
    parsed_start = _get_field(pending, "parsed_renewal_start_date")
    proposed_raw = _get_field(pending, "proposed_value")
    proposed_display = _format_value(parsed_expiry if parsed_expiry is not None else proposed_raw)

    # Blank incoming value must never silently clear verified Current data
    is_date_expiry_target = asset_attr in ("domain_expiry_date", "ssl_expiry_date")
    is_blank_incoming = (
        _canonical_compare_token(proposed_display) is None
        and (not is_date_expiry_target or parse_strict_iso_date(parsed_start) is None)
    )

    # RenewalEvent creation rule
    creates_renewal_event = False
    if upd_type in ("DOMAIN", "SSL") and asset_attr in ("domain_expiry_date", "ssl_expiry_date"):
        candidate_expiry = parse_strict_iso_date(parsed_expiry) or parse_strict_iso_date(proposed_raw)
        if candidate_expiry is not None:
            current_date = parse_strict_iso_date(current_raw)
            creates_renewal_event = (current_date != candidate_expiry) or (parse_strict_iso_date(parsed_start) is not None)

    # Value-difference detection (does NOT assume every difference is a valid renewal)
    curr_token = _canonical_compare_token(current_display)
    prop_token = _canonical_compare_token(proposed_display)
    has_value_difference = (
        curr_token != prop_token
        if (asset is not None and asset_attr not in (None, "notes"))
        else (prop_token is not None)
    )

    # Conflict detection
    conflict_reasons: list[str] = []
    is_stale_conflict = False
    stale_conflict_reason: str | None = None

    if is_open and asset is not None:
        if is_date_expiry_target:
            recorded_prev_date = parse_strict_iso_date(prev_expiry) or parse_strict_iso_date(prev_value_raw)
            prev_was_empty = (
                prev_expiry is None
                and str(prev_value_raw or "").strip().lower() in ("not recorded", "unknown")
            )
            live_date = parse_strict_iso_date(current_raw)
            if recorded_prev_date is not None and live_date != recorded_prev_date:
                is_stale_conflict = True
                stale_conflict_reason = (
                    f"Live verified {asset_attr} ({live_date.isoformat() if live_date else 'Unknown'}) "
                    f"no longer matches submission snapshot ({recorded_prev_date.isoformat()})."
                )
                conflict_reasons.append(stale_conflict_reason)
            elif prev_was_empty and live_date is not None:
                is_stale_conflict = True
                stale_conflict_reason = (
                    f"Live verified {asset_attr} ({live_date.isoformat()}) was updated after this item was queued."
                )
                conflict_reasons.append(stale_conflict_reason)
        elif is_immutable_field and current_raw is not None:
            # Overwriting an existing original_domain_purchase_date is strictly prohibited
            if prop_token is not None and prop_token != curr_token:
                is_stale_conflict = True
                stale_conflict_reason = "original_domain_purchase_date is immutable and cannot be overwritten."
                conflict_reasons.append(stale_conflict_reason)
        elif asset_attr and asset_attr != "notes":
            snap_token = _canonical_compare_token(snapshot_display)
            if snap_token is not None and curr_token != snap_token:
                is_stale_conflict = True
                stale_conflict_reason = (
                    f"Live verified {asset_attr} ({current_display or 'Not recorded'}) "
                    f"differs from submission snapshot ({snapshot_display})."
                )
                conflict_reasons.append(stale_conflict_reason)

    # Competing open pending updates targeting the same (asset, resolved_field)
    competing_ids: list[str] = []
    competing_details: list[dict[str, Any]] = []
    if is_open and competing_open_records:
        for other in competing_open_records:
            other_id = _get_field(other, "id")
            other_update_id = _get_field(other, "update_id")
            if pending_id is not None and other_id == pending_id:
                continue
            if update_id and other_update_id == update_id:
                continue
            other_code = _get_field(other, "target_asset_code")
            if other_code != target_asset_code:
                continue
            other_status = str(_get_field(other, "processing_status") or "").upper().strip()
            if other_status not in OPEN_PENDING_STATUSES:
                continue
            other_type = str(_get_field(other, "update_type") or "OTHER").upper().strip()
            other_attr, _, _ = resolve_target_asset_field(other_type, _get_field(other, "field_name"))
            if other_type == upd_type and other_attr == asset_attr and asset_attr != "notes":
                other_prop = _format_value(
                    _get_field(other, "parsed_expiry_date") or _get_field(other, "proposed_value")
                )
                competing_ids.append(str(other_update_id))
                competing_details.append(
                    {
                        "id": other_id,
                        "update_id": other_update_id,
                        "processing_status": other_status,
                        "source_channel": _get_field(other, "source_channel"),
                        "proposed_value": other_prop,
                        "sender_identity": _get_field(other, "sender_identity"),
                    }
                )

    has_conflicting_pending = len(competing_ids) > 0
    if has_conflicting_pending:
        conflict_reasons.append(
            f"{len(competing_ids)} other open pending update(s) target the same field: {', '.join(competing_ids[:5])}."
        )

    if is_open and is_blank_incoming:
        conflict_reasons.append(
            "Incoming proposed value is blank; verified current value will be preserved (cannot approve blank overwrite)."
        )

    if is_open and not is_field_allowed and field_error:
        conflict_reasons.append(field_error)

    if is_open and asset is None:
        conflict_reasons.append("Target asset is not linked to an active Sheet 1 record.")

    # Pending age
    received_at = _get_field(pending, "received_at")
    age_hours, age_display = compute_pending_age(received_at, now_utc=now_utc)

    # Approval & cancellation eligibility
    self_submit = is_self_approval(pending, actor_user_id, actor_email)
    is_owner = (
        (_get_field(pending, "submitted_by_user_id") is not None and _get_field(pending, "submitted_by_user_id") == actor_user_id)
        or (
            bool(str(_get_field(pending, "sender_identity") or "").strip())
            and str(_get_field(pending, "sender_identity") or "").strip().lower() == str(actor_email or "").strip().lower()
            and can_submit_permission
        )
    )

    approval_eligible = False
    approval_block_reason: str | None = None
    if is_terminal:
        approval_block_reason = f"Already finalized ({status})."
    elif not can_approve_permission:
        approval_block_reason = "Requires APPROVE_UPDATES permission."
    elif not has_asset_access:
        approval_block_reason = "No access to this asset."
    elif self_submit:
        approval_block_reason = "Self-approval forbidden: another authorised reviewer must approve."
    elif asset is None:
        approval_block_reason = "Target asset not found in the active workbook."
    elif not is_field_allowed:
        approval_block_reason = field_error or "Field is not permitted for this update type."
    elif is_immutable_field and current_raw is not None:
        approval_block_reason = "original_domain_purchase_date is immutable and cannot be overwritten."
    elif is_blank_incoming:
        approval_block_reason = "Blank incoming value cannot clear or replace a verified record."
    elif is_stale_conflict:
        approval_block_reason = stale_conflict_reason or "Snapshot conflict with live verified record."
    elif is_date_expiry_target and parse_strict_iso_date(parsed_expiry or proposed_raw) is None and parse_strict_iso_date(parsed_start) is None:
        approval_block_reason = "A valid YYYY-MM-DD expiry or start date is required before approval."
    else:
        approval_eligible = True

    # Cancellation is strictly DOMAIN-only (mirrors cancel_domain_renewal)
    can_cancel = (
        not is_terminal
        and upd_type == "DOMAIN"
        and has_asset_access
        and (can_approve_permission or is_owner)
    )

    return {
        "update_id": update_id,
        "asset_code": target_asset_code,
        "update_type": upd_type,
        "update_type_label": contract["label"],
        "field_name": raw_field_name,
        "normalized_field_name": field_norm,
        "target_asset_field": asset_attr,
        "is_field_allowed": is_field_allowed,
        "is_immutable_field": is_immutable_field,
        "current_verified_value": current_display,
        "snapshot_previous_value": snapshot_display,
        "proposed_display_value": proposed_display,
        "has_value_difference": has_value_difference,
        "is_blank_incoming": is_blank_incoming,
        "source_channel": source_channel,
        "source_classification": source_info["category"],
        "source_label": source_info["label"],
        "source_badge_class": source_info["badge"],
        "requires_human_verification": is_open,
        "creates_renewal_event": creates_renewal_event,
        "is_stale_conflict": is_stale_conflict,
        "stale_conflict_reason": stale_conflict_reason,
        "has_conflicting_pending": has_conflicting_pending,
        "conflicting_update_ids": competing_ids,
        "conflicting_updates_count": len(competing_ids),
        "competing_updates": competing_details,
        "has_conflict": bool(conflict_reasons),
        "conflict_reasons": conflict_reasons,
        "pending_age_hours": age_hours,
        "pending_age_display": age_display,
        "is_self_approval": self_submit,
        "approval_eligible": approval_eligible,
        "approval_block_reason": approval_block_reason,
        "can_cancel": can_cancel,
        "can_reject": not is_terminal and can_approve_permission and has_asset_access,
        "can_clarify": not is_terminal and can_approve_permission and has_asset_access,
        "is_terminal": is_terminal,
        "approval_workflow_note": contract["notes"],
    }


def build_pending_comparison_map(
    pending_rows: list[Any],
    assets_by_code: dict[str, Any],
    all_open_rows: list[Any],
    *,
    can_approve_permission: bool = False,
    can_submit_permission: bool = False,
    accessible_asset_codes: set[str] | None = None,
    has_all_assets: bool = False,
    actor_user_id: int | None = None,
    actor_email: str | None = None,
    now_utc: dt.datetime | None = None,
) -> dict[Any, dict[str, Any]]:
    """Build comparison dicts keyed by pending row id without N+1 queries."""
    open_by_asset: dict[str, list[Any]] = {}
    for row in all_open_rows:
        code = str(_get_field(row, "target_asset_code") or "")
        if code:
            open_by_asset.setdefault(code, []).append(row)

    result: dict[Any, dict[str, Any]] = {}
    for row in pending_rows:
        row_id = _get_field(row, "id")
        code = str(_get_field(row, "target_asset_code") or "")
        asset = assets_by_code.get(code)
        asset_access = has_all_assets or (
            accessible_asset_codes is not None and code in accessible_asset_codes
        )
        result[row_id] = compare_field_change(
            asset,
            row,
            open_by_asset.get(code, []),
            can_approve_permission=can_approve_permission,
            can_submit_permission=can_submit_permission,
            has_asset_access=asset_access,
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            now_utc=now_utc,
        )
    return result
