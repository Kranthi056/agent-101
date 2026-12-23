"""Excel (.xlsx) validation and parsing service supporting:
1. New three-sheet operational workbook: Current, Updated / Pending Verification, All Renewals / History
2. Original two-sheet source workbook: Website & Domain List (+ optional Notes guidance sheet)

Never executes macros/formulas and never invents missing dates, costs, providers, or renewals.
"""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from app.services.workbook_mapping_service import (
    CURRENT_HEADER_ALIASES,
    LEGACY_SHEET_MAIN,
    PENDING_HEADER_ALIASES,
    RENEWALS_HEADER_ALIASES,
    REQUIRED_THREE_SHEETS,
    SHEET_CURRENT,
    SHEET_PENDING,
    SHEET_RENEWALS,
    compute_missing_fields,
    detect_workbook_format,
    generate_asset_id,
    normalize_header,
    resolve_parent_domain_links,
)
from app.services.workbook_schema_core import (
    AUTO_RENEW_UNKNOWN,
    DOMAIN_STATUS_RENEWAL_PROGRESS,
    DOMAIN_STATUS_UNKNOWN,
    extract_registered_root_domain,
    normalize_domain_auto_renew,
    normalize_domain_renewal_status,
    split_combined_domain_auto_renew_and_status,
)
from app.utils.security import UnsafeFileError, validate_xlsx_archive_safety

ALLOWED_UPDATE_TYPES = {"DOMAIN", "SSL", "WEBSITE", "IDENTITY", "OTHER"}
ALLOWED_RENEWAL_TYPES = {"DOMAIN", "SSL"}
# Pure-stdlib mirror of app.models.pending.PendingStatus / ALLOWED_PENDING_STATUSES (keeps parser ORM-free)
_PENDING_STATUS_CONFIRMATION = "PENDING_CONFIRMATION"
_PENDING_STATUS_VERIFIED = "VERIFIED"
_PENDING_STATUS_APPLIED = "APPLIED"
ALLOWED_PENDING_STATUSES = frozenset(
    {
        "RECEIVED",
        "PARSED",
        "NEEDS_CLARIFICATION",
        _PENDING_STATUS_CONFIRMATION,
        "PENDING",
        _PENDING_STATUS_VERIFIED,
        "APPROVED",
        "REJECTED",
        _PENDING_STATUS_APPLIED,
        "CANCELLED",
    }
)

_DATE_FORMATS = (
    "%Y-%m-%d",
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%Y/%m/%d",
    "%d %b %Y",
    "%d %B %Y",
)

_UNKNOWN_MARKERS = {"", "n/a", "na", "none", "null", "unknown", "tbd", "-"}


def _is_row_empty(values: tuple[Any, ...]) -> bool:
    return all(v is None or str(v).strip() == "" for v in values)


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text != "" else None


def _parse_date_value(value: Any) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, dt.datetime):
        return value.date().isoformat(), None
    if isinstance(value, dt.date):
        return value.isoformat(), None
    text = str(value).strip()
    if text.lower() in _UNKNOWN_MARKERS:
        return None, None
    for fmt in _DATE_FORMATS:
        try:
            return dt.datetime.strptime(text, fmt).date().isoformat(), None
        except ValueError:
            continue
    return None, f"Invalid date value '{text}'. Expected YYYY-MM-DD or DD/MM/YYYY."


def _parse_cost_value(value: Any) -> tuple[float | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, (int, float, Decimal)):
        num = float(value)
        if num < 0:
            return None, f"Cost cannot be negative ({value})."
        return round(num, 2), None
    text = str(value).strip()
    if text.lower() in _UNKNOWN_MARKERS:
        return None, None
    cleaned = re.sub(r"[^\d.\-]", "", text.replace(",", ""))
    if not cleaned:
        return None, f"Invalid numeric cost '{text}'."
    try:
        dec = Decimal(cleaned)
        if dec < 0:
            return None, f"Cost cannot be negative ('{text}')."
        return float(dec.quantize(Decimal("0.01"))), None
    except InvalidOperation:
        return None, f"Invalid numeric cost '{text}'."


def _parse_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"yes", "y", "true", "1", "enabled"}


def _build_header_lookup(aliases: dict[str, list[str]]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for canonical, names in aliases.items():
        lookup[normalize_header(canonical)] = canonical
        for alias in names:
            lookup[normalize_header(alias)] = canonical
    return lookup


def _map_headers(
    header_row: tuple[Any, ...],
    aliases: dict[str, list[str]],
    required_fields: tuple[str, ...],
    sheet_name: str,
) -> tuple[dict[int, str], list[str], list[str], list[dict]]:
    lookup = _build_header_lookup(aliases)
    col_map: dict[int, str] = {}
    raw_headers: list[str] = []
    unknown_columns: list[str] = []
    errors: list[dict] = []

    for idx, cell_val in enumerate(header_row):
        header_text = "" if cell_val is None else str(cell_val).strip()
        if not header_text:
            continue
        raw_headers.append(header_text)
        canonical = lookup.get(normalize_header(header_text))
        if canonical:
            if canonical in col_map.values():
                errors.append(
                    {
                        "sheet": sheet_name,
                        "row": 1,
                        "field": header_text,
                        "message": f"Duplicate column header mapping to '{canonical}'.",
                    }
                )
            else:
                col_map[idx] = canonical
        else:
            unknown_columns.append(header_text)

    present = set(col_map.values())
    for req in required_fields:
        if req not in present:
            errors.append(
                {
                    "sheet": sheet_name,
                    "row": 1,
                    "field": req,
                    "message": f"Missing required column '{req}' in worksheet '{sheet_name}'.",
                }
            )
    return col_map, raw_headers, unknown_columns, errors


def validate_and_parse_workbook(
    file_path: Path,
    max_uncompressed_bytes: int = 50 * 1024 * 1024,
    max_entries: int = 500,
    max_rows_per_sheet: int = 10_000,
) -> dict[str, Any]:
    errors: list[dict] = []
    warnings: list[dict] = []
    missing_info: list[dict] = []
    duplicates: list[dict] = []
    unknown_columns_by_sheet: dict[str, list[str]] = {}
    headers_by_sheet: dict[str, list[str]] = {}
    guidance_entries: list[dict] = []
    parsed_data = {"current": [], "pending": [], "renewals": []}
    row_counts = {"current": 0, "pending": 0, "renewals": 0}
    valid_counts = {"current": 0, "pending": 0, "renewals": 0}
    invalid_counts = {"current": 0, "pending": 0, "renewals": 0}

    try:
        validate_xlsx_archive_safety(
            file_path,
            max_uncompressed_bytes=max_uncompressed_bytes,
            max_entries=max_entries,
        )
    except UnsafeFileError as exc:
        return {
            "is_valid": False,
            "source_format": "invalid",
            "sheet_names": [],
            "headers": {},
            "row_counts": row_counts,
            "valid_counts": valid_counts,
            "invalid_counts": invalid_counts,
            "errors": [{"sheet": "File", "row": 0, "field": "file", "message": str(exc)}],
            "warnings": [],
            "missing_info": [],
            "duplicates": [],
            "unknown_columns": {},
            "guidance_entries": [],
            "parsed_data": parsed_data,
        }

    try:
        wb_values = load_workbook(filename=str(file_path), read_only=True, data_only=True)
        wb_formulas = load_workbook(filename=str(file_path), read_only=True, data_only=False)
    except (InvalidFileException, OSError, KeyError, ValueError) as exc:
        return {
            "is_valid": False,
            "source_format": "invalid",
            "sheet_names": [],
            "headers": {},
            "row_counts": row_counts,
            "valid_counts": valid_counts,
            "invalid_counts": invalid_counts,
            "errors": [
                {
                    "sheet": "File",
                    "row": 0,
                    "field": "file",
                    "message": f"Unable to open Excel workbook: {exc}",
                }
            ],
            "warnings": [],
            "missing_info": [],
            "duplicates": [],
            "unknown_columns": {},
            "guidance_entries": [],
            "parsed_data": parsed_data,
        }

    try:
        actual_sheets = list(wb_values.sheetnames)
        source_format, operational_sheets, notes_sheets, unexpected_sheets = detect_workbook_format(
            actual_sheets
        )

        # Extract Notes content as application guidance (never a 4th operational sheet)
        for ns in notes_sheets:
            warnings.append(
                {
                    "sheet": ns,
                    "message": (
                        f"Worksheet '{ns}' extracted as application guidance metadata "
                        "(not a fourth operational worksheet)."
                    ),
                }
            )
            ws_notes = wb_values[ns]
            for row_idx, row in enumerate(ws_notes.iter_rows(values_only=True), start=1):
                if _is_row_empty(row):
                    continue
                text = " | ".join(str(c).strip() for c in row if c is not None and str(c).strip() != "")
                if text:
                    guidance_entries.append(
                        {"source_sheet": ns, "row_number": row_idx, "content": text}
                    )

        if source_format == "invalid":
            missing_three = [s for s in REQUIRED_THREE_SHEETS if s not in operational_sheets]
            for ms in missing_three:
                errors.append(
                    {
                        "sheet": ms,
                        "row": 0,
                        "field": "worksheet",
                        "message": f"Required worksheet '{ms}' is missing or misnamed.",
                    }
                )
            for us in unexpected_sheets:
                errors.append(
                    {
                        "sheet": us,
                        "row": 0,
                        "field": "worksheet",
                        "message": (
                            f"Unexpected worksheet '{us}'. Accepted formats: three-sheet "
                            "(Current, Updated / Pending Verification, All Renewals / History) "
                            "or legacy two-sheet (Website & Domain List + Notes)."
                        ),
                    }
                )
            return {
                "is_valid": False,
                "source_format": source_format,
                "sheet_names": actual_sheets,
                "headers": headers_by_sheet,
                "row_counts": row_counts,
                "valid_counts": valid_counts,
                "invalid_counts": invalid_counts,
                "errors": errors,
                "warnings": warnings,
                "missing_info": missing_info,
                "duplicates": duplicates,
                "unknown_columns": unknown_columns_by_sheet,
                "guidance_entries": guidance_entries,
                "parsed_data": parsed_data,
            }

        is_legacy = source_format == "legacy_two_sheet"
        if is_legacy:
            warnings.append(
                {
                    "sheet": operational_sheets[0],
                    "message": (
                        "Legacy two-sheet workbook detected ('Website & Domain List'). "
                        "Records will be mapped to Current, empty Pending Verification and "
                        "All Renewals / History sheets will be initialized, and no historical "
                        "renewal events will be invented."
                    ),
                }
            )

        # Warn on formulas (never executed)
        for s_name in operational_sheets:
            ws_f = wb_formulas[s_name]
            formula_count = 0
            for row_idx, row in enumerate(ws_f.iter_rows(values_only=True), start=1):
                if row_idx > max_rows_per_sheet + 1:
                    break
                for cell in row:
                    if isinstance(cell, str) and cell.startswith("="):
                        formula_count += 1
            if formula_count > 0:
                warnings.append(
                    {
                        "sheet": s_name,
                        "message": (
                            f"{formula_count} formula cell(s) detected in '{s_name}'. "
                            "Formulas are never executed; cached values are used."
                        ),
                    }
                )

        # ---- Parse Current (or legacy "Website & Domain List") ----
        current_sheet_name = operational_sheets[0] if is_legacy else SHEET_CURRENT
        ws_current = wb_values[current_sheet_name]
        current_rows = list(ws_current.iter_rows(max_row=max_rows_per_sheet + 2, values_only=True))
        required_current = ("domain_or_subdomain",) if is_legacy else ("asset_id", "domain_or_subdomain")

        if len(current_rows) > max_rows_per_sheet + 1:
            errors.append(
                {
                    "sheet": current_sheet_name,
                    "row": 0,
                    "field": "rows",
                    "message": f"Worksheet exceeds maximum allowed rows ({max_rows_per_sheet}).",
                }
            )
        elif not current_rows or _is_row_empty(current_rows[0]):
            errors.append(
                {
                    "sheet": current_sheet_name,
                    "row": 1,
                    "field": "headers",
                    "message": f"Worksheet '{current_sheet_name}' is missing a header row.",
                }
            )
        else:
            col_map, raw_hdrs, unknown_cols, hdr_errors = _map_headers(
                current_rows[0], CURRENT_HEADER_ALIASES, required_current, current_sheet_name
            )
            headers_by_sheet[SHEET_CURRENT] = raw_hdrs
            if unknown_cols:
                unknown_columns_by_sheet[current_sheet_name] = unknown_cols
                warnings.append(
                    {
                        "sheet": current_sheet_name,
                        "message": f"Unknown column(s) preserved as extra metadata: {', '.join(unknown_cols)}",
                    }
                )
            errors.extend(hdr_errors)

            if not hdr_errors:
                seen_asset_ids: dict[str, int] = {}
                auto_idx = 0
                for row_num, raw_row in enumerate(current_rows[1:], start=2):
                    if _is_row_empty(raw_row):
                        continue
                    row_counts["current"] += 1
                    row_errors: list[dict] = []
                    record: dict[str, Any] = {}
                    extra_fields: dict[str, Any] = {}

                    for idx, header_text in enumerate(current_rows[0]):
                        if header_text is None or str(header_text).strip() == "":
                            continue
                        val = raw_row[idx] if idx < len(raw_row) else None
                        if idx in col_map:
                            record[col_map[idx]] = val
                        elif val is not None and str(val).strip() != "":
                            extra_fields[str(header_text).strip()] = str(val).strip()

                    asset_id = _clean_text(record.get("asset_id"))
                    if not asset_id and is_legacy:
                        auto_idx += 1
                        asset_id = generate_asset_id(auto_idx)

                    domain_or_sub = _clean_text(record.get("domain_or_subdomain"))
                    if not asset_id:
                        row_errors.append(
                            {
                                "sheet": current_sheet_name,
                                "row": row_num,
                                "field": "asset_id",
                                "message": "Missing required unique Asset ID.",
                            }
                        )
                    elif asset_id in seen_asset_ids:
                        duplicates.append(
                            {
                                "sheet": current_sheet_name,
                                "row": row_num,
                                "identifier": asset_id,
                                "message": f"Duplicate Asset ID '{asset_id}' (first seen row {seen_asset_ids[asset_id]}).",
                            }
                        )
                        row_errors.append(
                            {
                                "sheet": current_sheet_name,
                                "row": row_num,
                                "field": "asset_id",
                                "message": f"Duplicate Asset ID '{asset_id}'.",
                            }
                        )
                    else:
                        seen_asset_ids[asset_id] = row_num

                    if not domain_or_sub:
                        row_errors.append(
                            {
                                "sheet": current_sheet_name,
                                "row": row_num,
                                "field": "domain_or_subdomain",
                                "message": "Missing required Domain / Subdomain.",
                            }
                        )

                    parsed_dates: dict[str, str | None] = {}
                    for d_field in (
                        "domain_purchase_date",
                        "latest_domain_renewal_start_date",
                        "domain_expiry_date",
                        "ssl_issue_date",
                        "ssl_expiry_date",
                    ):
                        parsed_date, d_err = _parse_date_value(record.get(d_field))
                        if d_err:
                            row_errors.append(
                                {
                                    "sheet": current_sheet_name,
                                    "row": row_num,
                                    "field": d_field,
                                    "message": d_err,
                                }
                            )
                        parsed_dates[d_field] = parsed_date

                    parsed_costs: dict[str, float | None] = {}
                    for c_field in ("domain_purchase_cost", "domain_renewal_cost", "ssl_cost"):
                        parsed_cost, c_err = _parse_cost_value(record.get(c_field))
                        if c_err:
                            row_errors.append(
                                {
                                    "sheet": current_sheet_name,
                                    "row": row_num,
                                    "field": c_field,
                                    "message": c_err,
                                }
                            )
                        parsed_costs[c_field] = parsed_cost

                    if asset_id and parsed_dates["domain_expiry_date"] is None:
                        missing_info.append(
                            {
                                "sheet": current_sheet_name,
                                "row": row_num,
                                "asset_id": asset_id,
                                "field": "domain_expiry_date",
                                "message": "Domain expiry date is blank — status remains Unknown.",
                            }
                        )
                    if asset_id and parsed_dates["ssl_expiry_date"] is None:
                        missing_info.append(
                            {
                                "sheet": current_sheet_name,
                                "row": row_num,
                                "asset_id": asset_id,
                                "field": "ssl_expiry_date",
                                "message": "SSL expiry date is blank — status remains Unknown.",
                            }
                        )

                    if row_errors:
                        invalid_counts["current"] += 1
                        errors.extend(row_errors)
                    else:
                        valid_counts["current"] += 1
                        clean_host = domain_or_sub.lower().rstrip(".") if domain_or_sub else None
                        raw_combined = record.get("domain_auto_renew_and_status")
                        raw_auto = record.get("domain_auto_renew")
                        raw_dom_status_cell = record.get("domain_renewal_status")
                        if raw_combined is not None and str(raw_combined).strip() != "":
                            split_info = split_combined_domain_auto_renew_and_status(raw_combined)
                            # Preserve exact original combined string for full auditability
                            extra_fields.setdefault(
                                "Original Domain Auto-Renew and Status",
                                split_info["original_combined_value"],
                            )
                            norm_auto_renew = (
                                normalize_domain_auto_renew(raw_auto)
                                if _clean_text(raw_auto)
                                else split_info["domain_auto_renew"]
                            )
                            norm_dom_status = (
                                normalize_domain_renewal_status(raw_dom_status_cell)
                                if _clean_text(raw_dom_status_cell)
                                else split_info["domain_renewal_status"]
                            )
                        else:
                            norm_auto_renew = normalize_domain_auto_renew(raw_auto) if _clean_text(raw_auto) else AUTO_RENEW_UNKNOWN
                            norm_dom_status = (
                                normalize_domain_renewal_status(raw_dom_status_cell)
                                if _clean_text(raw_dom_status_cell)
                                else DOMAIN_STATUS_UNKNOWN
                            )
                        raw_ssl_status = (_clean_text(record.get("ssl_renewal_status")) or "").lower()
                        explicit_root = _clean_text(record.get("parent_registered_root_domain"))
                        root_domain = (
                            explicit_root.lower().rstrip(".")
                            if explicit_root
                            else extract_registered_root_domain(clean_host)
                        )
                        # NEVER mark imported workbook rows as independently verified on upload
                        item = {
                            "asset_id": asset_id,
                            "parent_domain_code": _clean_text(record.get("parent_domain_code")),
                            "parent_registered_root_domain": root_domain,
                            "serial_number": _clean_text(record.get("serial_number")),
                            "organisation": _clean_text(record.get("organisation")),
                            "record_owner": _clean_text(record.get("record_owner")),
                            "domain_or_subdomain": clean_host,
                            "asset_type": _clean_text(record.get("asset_type")),
                            "domain_registrar": _clean_text(record.get("domain_registrar")),
                            "domain_purchase_date": parsed_dates["domain_purchase_date"],
                            "original_domain_purchase_date": parsed_dates["domain_purchase_date"],
                            "domain_purchase_cost": parsed_costs["domain_purchase_cost"],
                            "domain_renewal_cost": parsed_costs["domain_renewal_cost"],
                            "latest_domain_renewal_start_date": parsed_dates["latest_domain_renewal_start_date"],
                            "domain_expiry_date": parsed_dates["domain_expiry_date"],
                            "domain_auto_renew": norm_auto_renew,
                            "domain_renewal_status": norm_dom_status,
                            "domain_expiry_notification": _clean_text(record.get("domain_expiry_notification")),
                            "domain_renewal_in_progress": norm_dom_status == DOMAIN_STATUS_RENEWAL_PROGRESS,
                            "ssl_provider": _clean_text(record.get("ssl_provider")),
                            "ssl_issue_date": parsed_dates["ssl_issue_date"],
                            "ssl_cost": parsed_costs["ssl_cost"],
                            "ssl_expiry_date": parsed_dates["ssl_expiry_date"],
                            "ssl_hostname": (_clean_text(record.get("ssl_hostname")) or clean_host),
                            "ssl_renewal_in_progress": "progress" in raw_ssl_status,
                            "website_system": _clean_text(record.get("website_system")),
                            "website_url": _clean_text(record.get("website_url")),
                            "domain_verification_status": "Unverified",
                            "ssl_verification_status": "Unverified",
                            "verification_status": "Unverified",
                            "verification_source": _clean_text(record.get("verification_source")),
                            "last_independently_verified_at": None,
                            "ssl_check_status": _clean_text(record.get("ssl_check_status")),
                            "monitoring_enabled": _parse_bool_flag(record.get("monitoring_enabled")),
                            "notes": _clean_text(record.get("notes")),
                            "extra_fields": extra_fields,
                        }
                        item["missing_fields"] = compute_missing_fields(item)
                        parsed_data["current"].append(item)

                # Link subdomains to parent domains strictly when parent exists in workbook
                resolve_parent_domain_links(parsed_data["current"])

        # ---- Parse Sheet 2 & Sheet 3 (only for three_sheet format; left empty on legacy migration) ----
        if not is_legacy:
            # Sheet 2: Updated / Pending Verification
            ws_pending = wb_values[SHEET_PENDING]
            pending_rows = list(ws_pending.iter_rows(max_row=max_rows_per_sheet + 2, values_only=True))
            if not pending_rows or _is_row_empty(pending_rows[0]):
                errors.append(
                    {
                        "sheet": SHEET_PENDING,
                        "row": 1,
                        "field": "headers",
                        "message": f"Worksheet '{SHEET_PENDING}' is missing a header row.",
                    }
                )
            else:
                col_map, raw_hdrs, unknown_cols, hdr_errors = _map_headers(
                    pending_rows[0],
                    PENDING_HEADER_ALIASES,
                    ("target_asset_code", "update_type"),
                    SHEET_PENDING,
                )
                headers_by_sheet[SHEET_PENDING] = raw_hdrs
                if unknown_cols:
                    unknown_columns_by_sheet[SHEET_PENDING] = unknown_cols
                errors.extend(hdr_errors)

                if not hdr_errors:
                    seen_update_ids: dict[str, int] = {}
                    for row_num, raw_row in enumerate(pending_rows[1:], start=2):
                        if _is_row_empty(raw_row):
                            continue
                        row_counts["pending"] += 1
                        row_errors = []
                        record = {}
                        extra_fields = {}
                        for idx, header_text in enumerate(pending_rows[0]):
                            if header_text is None or str(header_text).strip() == "":
                                continue
                            val = raw_row[idx] if idx < len(raw_row) else None
                            if idx in col_map:
                                record[col_map[idx]] = val
                            elif val is not None and str(val).strip() != "":
                                extra_fields[str(header_text).strip()] = str(val).strip()

                        update_id = _clean_text(record.get("update_id"))
                        target_code = _clean_text(record.get("target_asset_code"))
                        update_type = (_clean_text(record.get("update_type")) or "").upper()
                        raw_status = (_clean_text(record.get("processing_status")) or "PENDING_CONFIRMATION").upper()

                        if update_id:
                            if update_id in seen_update_ids:
                                duplicates.append(
                                    {
                                        "sheet": SHEET_PENDING,
                                        "row": row_num,
                                        "identifier": update_id,
                                        "message": f"Duplicate Update ID '{update_id}'.",
                                    }
                                )
                                row_errors.append(
                                    {
                                        "sheet": SHEET_PENDING,
                                        "row": row_num,
                                        "field": "update_id",
                                        "message": f"Duplicate Update ID '{update_id}'.",
                                    }
                                )
                            seen_update_ids[update_id] = row_num

                        if not target_code:
                            row_errors.append(
                                {
                                    "sheet": SHEET_PENDING,
                                    "row": row_num,
                                    "field": "target_asset_code",
                                    "message": "Missing target Asset ID.",
                                }
                            )
                        if update_type not in ALLOWED_UPDATE_TYPES:
                            row_errors.append(
                                {
                                    "sheet": SHEET_PENDING,
                                    "row": row_num,
                                    "field": "update_type",
                                    "message": f"Invalid Update Type '{update_type}'.",
                                }
                            )

                        # Uploaded records can NEVER self-verify or self-apply
                        if raw_status in (_PENDING_STATUS_VERIFIED, _PENDING_STATUS_APPLIED, "APPROVED"):
                            warnings.append(
                                {
                                    "sheet": SHEET_PENDING,
                                    "message": (
                                        f"Row {row_num} ({target_code or 'unknown'}) marked '{raw_status}' "
                                        "was downgraded to PENDING_CONFIRMATION."
                                    ),
                                }
                            )
                            status_val = _PENDING_STATUS_CONFIRMATION
                        elif raw_status in ALLOWED_PENDING_STATUSES:
                            status_val = raw_status
                        else:
                            status_val = _PENDING_STATUS_CONFIRMATION

                        start_date, s_err = _parse_date_value(record.get("parsed_renewal_start_date"))
                        if s_err:
                            row_errors.append({"sheet": SHEET_PENDING, "row": row_num, "field": "parsed_renewal_start_date", "message": s_err})
                        exp_date, e_err = _parse_date_value(record.get("parsed_expiry_date"))
                        if e_err:
                            row_errors.append({"sheet": SHEET_PENDING, "row": row_num, "field": "parsed_expiry_date", "message": e_err})

                        if row_errors:
                            invalid_counts["pending"] += 1
                            errors.extend(row_errors)
                        else:
                            valid_counts["pending"] += 1
                            parsed_data["pending"].append(
                                {
                                    "update_id": update_id,
                                    "target_asset_code": target_code,
                                    "organisation": _clean_text(record.get("organisation")),
                                    "hostname_or_domain": _clean_text(record.get("hostname_or_domain")),
                                    "asset_type": _clean_text(record.get("asset_type")),
                                    "source_channel": _clean_text(record.get("source_channel")) or "WORKBOOK_UPLOAD",
                                    "sender_identity": _clean_text(record.get("sender_identity")),
                                    "update_type": update_type,
                                    "field_name": _clean_text(record.get("field_name")),
                                    "previous_value": _clean_text(record.get("previous_value")),
                                    "proposed_value": _clean_text(record.get("proposed_value")),
                                    "parsed_renewal_start_date": start_date,
                                    "parsed_expiry_date": exp_date,
                                    "evidence_reference": _clean_text(record.get("evidence_reference")),
                                    "processing_status": status_val,
                                    "rejection_reason": _clean_text(record.get("rejection_reason")),
                                    "notes": _clean_text(record.get("notes")),
                                    "extra_fields": extra_fields,
                                }
                            )

            # Sheet 3: All Renewals / History
            ws_renewals = wb_values[SHEET_RENEWALS]
            renewal_rows = list(ws_renewals.iter_rows(max_row=max_rows_per_sheet + 2, values_only=True))
            if not renewal_rows or _is_row_empty(renewal_rows[0]):
                errors.append(
                    {
                        "sheet": SHEET_RENEWALS,
                        "row": 1,
                        "field": "headers",
                        "message": f"Worksheet '{SHEET_RENEWALS}' is missing a header row.",
                    }
                )
            else:
                col_map, raw_hdrs, unknown_cols, hdr_errors = _map_headers(
                    renewal_rows[0],
                    RENEWALS_HEADER_ALIASES,
                    ("event_id", "asset_code", "renewal_type", "effective_renewal_date"),
                    SHEET_RENEWALS,
                )
                headers_by_sheet[SHEET_RENEWALS] = raw_hdrs
                if unknown_cols:
                    unknown_columns_by_sheet[SHEET_RENEWALS] = unknown_cols
                errors.extend(hdr_errors)

                if not hdr_errors:
                    seen_event_ids: dict[str, int] = {}
                    for row_num, raw_row in enumerate(renewal_rows[1:], start=2):
                        if _is_row_empty(raw_row):
                            continue
                        row_counts["renewals"] += 1
                        row_errors = []
                        record = {}
                        extra_fields = {}
                        for idx, header_text in enumerate(renewal_rows[0]):
                            if header_text is None or str(header_text).strip() == "":
                                continue
                            val = raw_row[idx] if idx < len(raw_row) else None
                            if idx in col_map:
                                record[col_map[idx]] = val
                            elif val is not None and str(val).strip() != "":
                                extra_fields[str(header_text).strip()] = str(val).strip()

                        event_id = _clean_text(record.get("event_id"))
                        asset_code = _clean_text(record.get("asset_code"))
                        renewal_type = (_clean_text(record.get("renewal_type")) or "").upper()

                        if not event_id:
                            row_errors.append({"sheet": SHEET_RENEWALS, "row": row_num, "field": "event_id", "message": "Missing unique Event ID."})
                        elif event_id in seen_event_ids:
                            duplicates.append({"sheet": SHEET_RENEWALS, "row": row_num, "identifier": event_id, "message": f"Duplicate Event ID '{event_id}'."})
                            row_errors.append({"sheet": SHEET_RENEWALS, "row": row_num, "field": "event_id", "message": f"Duplicate Event ID '{event_id}'."})
                        else:
                            seen_event_ids[event_id] = row_num

                        if not asset_code:
                            row_errors.append({"sheet": SHEET_RENEWALS, "row": row_num, "field": "asset_code", "message": "Missing Asset ID reference."})
                        if renewal_type not in ALLOWED_RENEWAL_TYPES:
                            row_errors.append({"sheet": SHEET_RENEWALS, "row": row_num, "field": "renewal_type", "message": "Renewal Type must be DOMAIN or SSL."})

                        eff_date, eff_err = _parse_date_value(record.get("effective_renewal_date"))
                        if eff_err or not eff_date:
                            row_errors.append({"sheet": SHEET_RENEWALS, "row": row_num, "field": "effective_renewal_date", "message": eff_err or "Missing valid Effective Renewal Date."})

                        prev_start, ps_err = _parse_date_value(record.get("previous_issue_or_start_date"))
                        if ps_err:
                            row_errors.append({"sheet": SHEET_RENEWALS, "row": row_num, "field": "previous_issue_or_start_date", "message": ps_err})
                        prev_exp, pe_err = _parse_date_value(record.get("previous_expiry_date"))
                        if pe_err:
                            row_errors.append({"sheet": SHEET_RENEWALS, "row": row_num, "field": "previous_expiry_date", "message": pe_err})
                        new_start, ns_err = _parse_date_value(record.get("new_issue_or_start_date"))
                        if ns_err:
                            row_errors.append({"sheet": SHEET_RENEWALS, "row": row_num, "field": "new_issue_or_start_date", "message": ns_err})
                        new_exp, ne_err = _parse_date_value(record.get("new_expiry_date"))
                        if ne_err:
                            row_errors.append({"sheet": SHEET_RENEWALS, "row": row_num, "field": "new_expiry_date", "message": ne_err})

                        cost_val, c_err = _parse_cost_value(record.get("renewal_cost"))
                        if c_err:
                            row_errors.append({"sheet": SHEET_RENEWALS, "row": row_num, "field": "renewal_cost", "message": c_err})

                        if row_errors:
                            invalid_counts["renewals"] += 1
                            errors.extend(row_errors)
                        else:
                            valid_counts["renewals"] += 1
                            parsed_data["renewals"].append(
                                {
                                    "event_id": event_id,
                                    "asset_code": asset_code,
                                    "organisation": _clean_text(record.get("organisation")),
                                    "hostname_or_root_domain": _clean_text(record.get("hostname_or_root_domain")),
                                    "asset_type": _clean_text(record.get("asset_type")),
                                    "renewal_type": renewal_type,
                                    "previous_issue_or_start_date": prev_start,
                                    "previous_expiry_date": prev_exp,
                                    "new_issue_or_start_date": new_start,
                                    "new_expiry_date": new_exp,
                                    "effective_renewal_date": eff_date,
                                    "source_channel": _clean_text(record.get("source_channel")),
                                    "authorised_sender": _clean_text(record.get("authorised_sender")),
                                    "verification_method": _clean_text(record.get("verification_method")),
                                    "confirmation_status": _clean_text(record.get("confirmation_status")) or "RECORDED",
                                    "provider": _clean_text(record.get("provider")),
                                    "renewal_cost": cost_val,
                                    "currency": _clean_text(record.get("currency")),
                                    "invoice_reference": _clean_text(record.get("invoice_reference")),
                                    "notes": _clean_text(record.get("notes")),
                                    "extra_fields": extra_fields,
                                }
                            )

        return {
            "is_valid": len(errors) == 0,
            "source_format": source_format,
            "sheet_names": actual_sheets,
            "operational_sheets": operational_sheets,
            "headers": headers_by_sheet,
            "row_counts": row_counts,
            "valid_counts": valid_counts,
            "invalid_counts": invalid_counts,
            "errors": errors,
            "warnings": warnings,
            "missing_info": missing_info,
            "duplicates": duplicates,
            "unknown_columns": unknown_columns_by_sheet,
            "guidance_entries": guidance_entries,
            "parsed_data": parsed_data,
        }
    finally:
        wb_values.close()
        wb_formulas.close()
