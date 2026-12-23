"""Canonical three-sheet column definitions and original two-sheet workbook migration service.

Supports:
1. New operational three-sheet workbook:
   - Current
   - Updated / Pending Verification
   - All Renewals / History
2. Original two-sheet source workbook:
   - Website & Domain List  (migrated cleanly into Current)
   - Notes                  (extracted as application guidance metadata)

Never invents missing dates, costs, providers, or historical renewal events.
Links subdomains to parent domains ONLY when the parent domain exists in the source data.
"""

from __future__ import annotations

import re
from typing import Any

SHEET_CURRENT = "Current"
SHEET_PENDING = "Updated / Pending Verification"
SHEET_RENEWALS = "All Renewals / History"
LEGACY_SHEET_MAIN = "Website & Domain List"
NOTES_SHEET_ALIASES = {"notes", "guidance", "instructions"}

REQUIRED_THREE_SHEETS = (SHEET_CURRENT, SHEET_PENDING, SHEET_RENEWALS)

# ---- Stable Canonical Export Column Ordering (Prompt 3 + Prompt 12.4 schema) ----
CURRENT_EXPORT_COLUMNS: list[str] = [
    "Asset ID",
    "Parent Domain ID",
    "Parent / Registered Root Domain",
    "S. No.",
    "Organisation",
    "Record Owner / Responsible Person",
    "Domain / Subdomain",
    "Type",
    "Domain Registrar",
    "Domain Purchase Date",
    "Domain Purchase Cost",
    "Domain Renewal Cost",
    "Domain Expiry Date",
    "Domain Auto-Renew",
    "Domain Expiry Notification",
    "Domain Renewal Status",
    "Latest Domain Renewal Start Date",
    "SSL Provider",
    "SSL Purchase / Issue Date",
    "SSL Cost",
    "SSL Expiry Date",
    "SSL Renewal Status",
    "Website / System",
    "Website URL",
    "Last SSL Check",
    "SSL Check Status",
    "Domain Verification Status",
    "SSL Verification Status",
    "Last Independently Verified",
    "Verification Status",
    "Verification Source",
    "Missing Fields",
    "Monitoring Enabled",
]

PENDING_EXPORT_COLUMNS: list[str] = [
    "Update ID",
    "Received Date/Time",
    "Source Channel",
    "Sender Identity",
    "Asset ID",
    "Organisation",
    "Domain / Hostname",
    "Asset Type",
    "Update Type",
    "Field Name",
    "Previous Value",
    "Proposed Value",
    "Renewal Start Date",
    "Proposed Expiry Date",
    "Evidence",
    "Processing Status",
    "Reviewer",
    "Confirmation Date",
    "Rejection Reason",
]

RENEWALS_EXPORT_COLUMNS: list[str] = [
    "Event ID",
    "Asset ID",
    "Organisation",
    "Domain / Hostname",
    "Asset Type",
    "Renewal Type",
    "Previous Issue / Start Date",
    "Previous Expiry Date",
    "New Issue / Start Date",
    "New Expiry Date",
    "Effective Renewal Date",
    "Source Channel",
    "Authorised Sender",
    "Verification Method",
    "Confirmation Status",
    "Renewal Cost",
    "Notes",
]

# Header alias lookup maps (supports both original 2-sheet & new 3-sheet exports)
CURRENT_HEADER_ALIASES: dict[str, list[str]] = {
    "asset_id": ["asset id", "asset_id", "id", "record id", "website id"],
    "parent_domain_code": ["parent domain id", "parent_domain_id", "parent domain"],
    "parent_registered_root_domain": [
        "parent / registered root domain",
        "parent/registered root domain",
        "parent_registered_root_domain",
        "registered root domain",
        "registered root",
        "parent root domain",
    ],
    "serial_number": ["s. no.", "s.no.", "s no", "sr no", "serial number", "serial_number", "#"],
    "organisation": ["organisation", "organization", "department", "department / owner", "department_or_owner", "owner"],
    "record_owner": [
        "record owner / responsible person",
        "record owner/responsible person",
        "record owner",
        "responsible person",
        "record_owner",
        "asset owner",
    ],
    "domain_or_subdomain": [
        "domain / subdomain",
        "domain/subdomain",
        "domain_or_subdomain",
        "domain",
        "subdomain",
        "root_domain",
        "root domain",
        "hostname",
        "domain name",
    ],
    "asset_type": ["type", "asset type", "asset_type", "category"],
    "domain_registrar": ["domain registrar", "domain_registrar", "registrar", "domain provider"],
    "domain_purchase_date": ["domain purchase date", "domain_purchase_date", "purchase date", "original domain purchase date", "registration date"],
    "domain_purchase_cost": ["domain purchase cost", "domain_purchase_cost", "purchase cost"],
    "domain_renewal_cost": ["domain renewal cost", "domain_renewal_cost", "domain cost"],
    "domain_expiry_date": ["domain expiry date", "domain_expiry_date", "domain expiry", "domain expiration"],
    "domain_auto_renew": ["domain auto-renew", "domain auto renew", "domain_auto_renew", "auto renew"],
    "domain_auto_renew_and_status": [
        "domain auto-renew and status",
        "domain auto renew and status",
        "domain auto-renew & status",
        "domain auto renew & status",
        "auto-renew and status",
        "auto renew and status",
    ],
    "domain_expiry_notification": ["domain expiry notification", "domain_expiry_notification", "notification"],
    "domain_renewal_status": ["domain renewal status", "domain_renewal_status", "domain status"],
    "latest_domain_renewal_start_date": ["latest domain renewal start date", "latest_domain_renewal_start_date", "renewal start date"],
    "ssl_provider": ["ssl provider", "ssl_provider", "ca", "certificate provider"],
    "ssl_issue_date": ["ssl purchase / issue date", "ssl purchase/issue date", "ssl issue date", "ssl_issue_date", "ssl valid from", "ssl_valid_from"],
    "ssl_cost": ["ssl cost", "ssl_cost", "ssl renewal cost", "ssl_renewal_cost"],
    "ssl_expiry_date": ["ssl expiry date", "ssl_expiry_date", "ssl expiry", "certificate expiry"],
    "ssl_renewal_status": ["ssl renewal status", "ssl_renewal_status", "ssl status"],
    "website_system": ["website / system", "website/system", "website_system", "asset name", "asset_name", "website name", "system"],
    "website_url": ["website url", "website_url", "url", "site url"],
    "last_ssl_check": ["last ssl check", "last_ssl_check"],
    "ssl_check_status": ["ssl check status", "ssl_check_status"],
    "domain_verification_status": ["domain verification status", "domain_verification_status"],
    "ssl_verification_status": ["ssl verification status", "ssl_verification_status"],
    "last_independently_verified_at": [
        "last independently verified",
        "last_independently_verified",
        "last_independently_verified_at",
    ],
    "verification_status": ["verification status", "verification_status"],
    "verification_source": ["verification source", "verification_source"],
    "missing_fields": ["missing fields", "missing_fields"],
    "monitoring_enabled": ["monitoring enabled", "monitoring_enabled", "monitoring"],
    "ssl_hostname": ["ssl hostname", "ssl_hostname"],
    "notes": ["notes", "note", "remarks"],
}

PENDING_HEADER_ALIASES: dict[str, list[str]] = {
    "update_id": ["update id", "update_id", "id"],
    "received_at": ["received date/time", "received_at", "received date"],
    "source_channel": ["source channel", "source_channel", "source"],
    "sender_identity": ["sender identity", "sender_identity", "submitted by", "submitted_by"],
    "target_asset_code": ["asset id", "asset_id", "target asset id", "target_asset_id", "target_asset_code"],
    "organisation": ["organisation", "organization"],
    "hostname_or_domain": ["domain / hostname", "domain/hostname", "hostname_or_domain", "domain"],
    "asset_type": ["asset type", "asset_type"],
    "update_type": ["update type", "update_type", "type"],
    "field_name": ["field name", "field_name", "field"],
    "previous_value": ["previous value", "previous_value", "original value", "original_value"],
    "proposed_value": ["proposed value", "proposed_value", "new value"],
    "parsed_renewal_start_date": ["renewal start date", "parsed_renewal_start_date"],
    "parsed_expiry_date": ["proposed expiry date", "parsed_expiry_date"],
    "evidence_reference": ["evidence", "evidence_reference"],
    "processing_status": ["processing status", "processing_status", "status"],
    "reviewer": ["reviewer", "reviewed by"],
    "confirmation_timestamp": ["confirmation date", "confirmation_timestamp"],
    "rejection_reason": ["rejection reason", "rejection_reason"],
    "notes": ["notes", "note", "remarks"],
}

RENEWALS_HEADER_ALIASES: dict[str, list[str]] = {
    "event_id": ["event id", "event_id", "renewal id", "id"],
    "asset_code": ["asset id", "asset_id", "asset_code"],
    "organisation": ["organisation", "organization"],
    "hostname_or_root_domain": ["domain / hostname", "domain/hostname", "hostname_or_root_domain", "domain"],
    "asset_type": ["asset type", "asset_type"],
    "renewal_type": ["renewal type", "renewal_type", "event type", "event_type", "type"],
    "previous_issue_or_start_date": ["previous issue / start date", "previous_issue_or_start_date"],
    "previous_expiry_date": ["previous expiry date", "previous_expiry_date"],
    "new_issue_or_start_date": ["new issue / start date", "new_issue_or_start_date"],
    "new_expiry_date": ["new expiry date", "new_expiry_date"],
    "effective_renewal_date": ["effective renewal date", "effective_renewal_date", "renewal date", "renewal_date"],
    "source_channel": ["source channel", "source_channel"],
    "authorised_sender": ["authorised sender", "authorized sender", "authorised_sender", "approved by", "approved_by"],
    "verification_method": ["verification method", "verification_method"],
    "confirmation_status": ["confirmation status", "confirmation_status", "approval status", "approval_status"],
    "renewal_cost": ["renewal cost", "renewal_cost", "cost", "amount"],
    "provider": ["provider", "registrar", "ssl issuer"],
    "currency": ["currency"],
    "invoice_reference": ["invoice reference", "invoice_reference"],
    "notes": ["notes", "note", "remarks"],
}


def normalize_header(raw: Any) -> str:
    if raw is None:
        return ""
    return re.sub(r"\s+", " ", str(raw).strip().lower())


def detect_workbook_format(sheet_names: list[str]) -> tuple[str, list[str], list[str], list[str]]:
    """Classify uploaded workbook as 'three_sheet', 'legacy_two_sheet', or 'invalid'.

    Returns (format_kind, operational_sheets, notes_sheets, unexpected_sheets).
    """
    notes_sheets = [s for s in sheet_names if normalize_header(s) in NOTES_SHEET_ALIASES]
    non_notes = [s for s in sheet_names if s not in notes_sheets]

    # Exact three-sheet operational format
    if set(non_notes) == set(REQUIRED_THREE_SHEETS) and len(non_notes) == 3:
        return "three_sheet", non_notes, notes_sheets, []

    # Original two-sheet source format: "Website & Domain List" (+ optional "Notes")
    legacy_matches = [s for s in non_notes if normalize_header(s) == normalize_header(LEGACY_SHEET_MAIN)]
    if len(legacy_matches) == 1 and len(non_notes) == 1:
        return "legacy_two_sheet", legacy_matches, notes_sheets, []

    unexpected = [
        s for s in non_notes if s not in REQUIRED_THREE_SHEETS and normalize_header(s) != normalize_header(LEGACY_SHEET_MAIN)
    ]
    return "invalid", non_notes, notes_sheets, unexpected


def compute_missing_fields(record: dict[str, Any]) -> str:
    """List key blank fields without ever inventing missing values."""
    tracked = (
        ("domain_registrar", "Domain Registrar"),
        ("domain_purchase_date", "Domain Purchase Date"),
        ("domain_expiry_date", "Domain Expiry Date"),
        ("ssl_provider", "SSL Provider"),
        ("ssl_expiry_date", "SSL Expiry Date"),
        ("website_url", "Website URL"),
    )
    missing = [label for key, label in tracked if not record.get(key)]
    return ", ".join(missing)


def generate_asset_id(index: int) -> str:
    """Generate deterministic internal Asset ID during original two-sheet migration."""
    return f"AST-{index:03d}"


def resolve_parent_domain_links(current_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Populate parent_registered_root_domain and link subdomains to parent domains.

    Uses multi-label suffix extraction (never assumes 2 labels). Links parent_domain_code
    ONLY when the parent domain exists in the source data. Never invents domain expiry dates.
    """
    from app.services.workbook_schema_core import extract_registered_root_domain

    by_host: dict[str, str] = {}
    for row in current_rows:
        host = (row.get("domain_or_subdomain") or "").strip().lower().rstrip(".")
        if host:
            by_host[host] = row["asset_id"]
            if not row.get("parent_registered_root_domain"):
                row["parent_registered_root_domain"] = extract_registered_root_domain(host)

    for row in current_rows:
        explicit = row.get("parent_domain_code")
        if explicit:
            continue
        host = (row.get("domain_or_subdomain") or "").strip().lower().rstrip(".")
        if not host or "." not in host:
            continue
        parts = host.split(".")
        for i in range(1, len(parts) - 1):
            candidate = ".".join(parts[i:])
            if candidate in by_host and by_host[candidate] != row["asset_id"]:
                row["parent_domain_code"] = by_host[candidate]
                break
    return current_rows
