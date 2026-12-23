"""Workbook replacement diff and merge preview/conflict analysis service.

Matches strictly on stable asset_id — never approximate names.
Protects original_domain_purchase_date from silent modification.
"""

from __future__ import annotations

from typing import Any

from app.models.asset import Asset
from app.models.pending import PendingUpdate
from app.models.renewal import RenewalEvent

COMPARABLE_ASSET_FIELDS = (
    "serial_number",
    "organisation",
    "domain_or_subdomain",
    "asset_type",
    "domain_registrar",
    "original_domain_purchase_date",
    "domain_purchase_cost",
    "domain_renewal_cost",
    "latest_domain_renewal_start_date",
    "domain_expiry_date",
    "domain_auto_renew",
    "domain_renewal_status",
    "domain_expiry_notification",
    "parent_registered_root_domain",
    "record_owner",
    "ssl_provider",
    "ssl_issue_date",
    "ssl_cost",
    "ssl_expiry_date",
    "ssl_hostname",
    "website_system",
    "website_url",
    "domain_verification_status",
    "ssl_verification_status",
    "verification_status",
    "verification_source",
    "monitoring_enabled",
    "notes",
)


def _norm(value: Any) -> Any:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return round(float(value), 2)
    text = str(value).strip()
    return text if text != "" else None


def _asset_to_comp(asset: Asset) -> dict[str, Any]:
    out = {"asset_id": asset.asset_id}
    for f in COMPARABLE_ASSET_FIELDS:
        out[f] = _norm(getattr(asset, f, None))
    return out


def build_replacement_preview(
    active_assets: list[Asset],
    active_pending: list[PendingUpdate],
    active_renewals: list[RenewalEvent],
    incoming_parsed: dict[str, list[dict]],
) -> dict[str, Any]:
    existing_map = {a.asset_id: _asset_to_comp(a) for a in active_assets}
    incoming_map = {row["asset_id"]: row for row in incoming_parsed.get("current", [])}

    added, updated, disappearing, conflicts, missing_values = [], [], [], [], []

    for asset_id, inc in incoming_map.items():
        if asset_id not in existing_map:
            added.append({"asset_id": asset_id, "domain_or_subdomain": inc.get("domain_or_subdomain")})
            continue
        ext = existing_map[asset_id]
        field_changes = []
        for field in COMPARABLE_ASSET_FIELDS:
            old_val = ext.get(field)
            new_val = _norm(inc.get(field))
            if old_val == new_val:
                continue
            if old_val is not None and new_val is None:
                missing_values.append({"asset_id": asset_id, "field": field, "existing_value": old_val})
            elif field == "original_domain_purchase_date" and old_val is not None and new_val != old_val:
                conflicts.append(
                    {
                        "asset_id": asset_id,
                        "field": field,
                        "existing_value": old_val,
                        "incoming_value": new_val,
                        "reason": "Original domain purchase date is immutable.",
                    }
                )
            elif old_val is not None and new_val is not None:
                conflicts.append(
                    {
                        "asset_id": asset_id,
                        "field": field,
                        "existing_value": old_val,
                        "incoming_value": new_val,
                        "reason": "Value differs from current verified record.",
                    }
                )
            field_changes.append({"field": field, "old": old_val, "new": new_val})
        if field_changes:
            updated.append({"asset_id": asset_id, "domain_or_subdomain": inc.get("domain_or_subdomain"), "changes": field_changes})

    for asset_id, ext in existing_map.items():
        if asset_id not in incoming_map:
            disappearing.append({"asset_id": asset_id, "domain_or_subdomain": ext.get("domain_or_subdomain")})

    return {
        "mode": "REPLACE",
        "added_count": len(added),
        "updated_count": len(updated),
        "disappearing_count": len(disappearing),
        "conflict_count": len(conflicts),
        "missing_value_count": len(missing_values),
        "added": added,
        "updated": updated,
        "disappearing": disappearing,
        "conflicts": conflicts,
        "missing_values": missing_values,
        "incoming_pending_count": len(incoming_parsed.get("pending", [])),
        "incoming_renewal_count": len(incoming_parsed.get("renewals", [])),
        "existing_pending_count": len(active_pending),
        "existing_renewal_count": len(active_renewals),
        "consequences": [
            "The current active workbook and its linked records will be replaced.",
            "The previous workbook will NOT remain available as a fallback.",
            f"{len(disappearing)} existing asset(s) absent from the new workbook will be removed.",
            f"{len(conflicts)} field conflict(s) require review before confirmation.",
        ],
    }


def build_merge_preview(
    active_assets: list[Asset],
    active_renewals: list[RenewalEvent],
    incoming_parsed: dict[str, list[dict]],
) -> dict[str, Any]:
    existing_map = {a.asset_id: _asset_to_comp(a) for a in active_assets}
    existing_event_ids = {r.event_id for r in active_renewals}

    new_records, changed_records, conflicts, blank_incoming, duplicate_events = [], [], [], [], []

    for inc in incoming_parsed.get("current", []):
        asset_id = inc["asset_id"]
        if asset_id not in existing_map:
            new_records.append(
                {
                    "asset_id": asset_id,
                    "domain_or_subdomain": inc.get("domain_or_subdomain"),
                    "organisation": inc.get("organisation"),
                }
            )
            continue

        ext = existing_map[asset_id]
        fills = []
        for field in COMPARABLE_ASSET_FIELDS:
            old_val = ext.get(field)
            new_val = _norm(inc.get(field))
            if old_val == new_val:
                continue
            if old_val is None and new_val is not None:
                fills.append({"field": field, "old": None, "new": new_val})
            elif old_val is not None and new_val is None:
                blank_incoming.append({"asset_id": asset_id, "field": field, "existing_value": old_val})
            else:
                is_immutable = field == "original_domain_purchase_date"
                conflicts.append(
                    {
                        "asset_id": asset_id,
                        "field": field,
                        "existing_value": old_val,
                        "incoming_value": new_val,
                        "reason": (
                            "Original domain purchase date is immutable."
                            if is_immutable
                            else "Existing non-blank value conflicts with incoming value."
                        ),
                        "immutable": is_immutable,
                    }
                )
        if fills:
            changed_records.append(
                {
                    "asset_id": asset_id,
                    "domain_or_subdomain": ext.get("domain_or_subdomain"),
                    "fills": fills,
                }
            )

    for ev in incoming_parsed.get("renewals", []):
        if ev["event_id"] in existing_event_ids:
            duplicate_events.append(ev["event_id"])

    return {
        "mode": "MERGE",
        "new_record_count": len(new_records),
        "changed_record_count": len(changed_records),
        "conflict_count": len(conflicts),
        "blank_incoming_count": len(blank_incoming),
        "new_records": new_records,
        "changed_records": changed_records,
        "conflicts": conflicts,
        "blank_incoming": blank_incoming,
        "incoming_pending_count": len(incoming_parsed.get("pending", [])),
        "incoming_renewal_count": len(incoming_parsed.get("renewals", [])),
        "duplicate_renewal_event_ids": duplicate_events,
        "policy_note": (
            "Existing values are preserved when incoming cells are blank unless explicitly approved "
            "for clearing. Conflicts require explicit selection. Uploaded pending updates and "
            "renewal events are never auto-approved."
        ),
    }
