"""Pure-stdlib workbook schema normalization, combined status splitting,
registered-root-domain extraction, and dynamic custom-field validation (Prompt 12.4).

Strictly preserves source values without inventing missing dates, costs, providers,
or independent verification claims.
"""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# Canonical enum values for separated Domain Auto-Renew & Domain Renewal Status
# ---------------------------------------------------------------------------

AUTO_RENEW_YES = "YES"
AUTO_RENEW_NO = "NO"
AUTO_RENEW_UNKNOWN = "UNKNOWN"
ALLOWED_DOMAIN_AUTO_RENEW: frozenset[str] = frozenset({AUTO_RENEW_YES, AUTO_RENEW_NO, AUTO_RENEW_UNKNOWN})

DOMAIN_STATUS_ACTIVE = "ACTIVE"
DOMAIN_STATUS_RENEWAL_PROGRESS = "RENEWAL_PROGRESS"
DOMAIN_STATUS_RENEWAL_UPCOMING = "RENEWAL_UPCOMING"
DOMAIN_STATUS_EXPIRED = "EXPIRED"
DOMAIN_STATUS_UNKNOWN = "UNKNOWN"
ALLOWED_DOMAIN_RENEWAL_STATUS: frozenset[str] = frozenset(
    {
        DOMAIN_STATUS_ACTIVE,
        DOMAIN_STATUS_RENEWAL_PROGRESS,
        DOMAIN_STATUS_RENEWAL_UPCOMING,
        DOMAIN_STATUS_EXPIRED,
        DOMAIN_STATUS_UNKNOWN,
    }
)

# Common multi-label public suffixes (stdlib fallback — no external network lookup).
_MULTILABEL_PUBLIC_SUFFIXES: frozenset[str] = frozenset(
    {
        # India
        "co.in", "net.in", "org.in", "ac.in", "edu.in", "gov.in", "res.in", "gen.in", "firm.in", "ind.in",
        # United Kingdom
        "co.uk", "org.uk", "ac.uk", "gov.uk", "net.uk", "me.uk", "plc.uk", "ltd.uk", "sch.uk",
        # Australia / NZ
        "com.au", "net.au", "org.au", "edu.au", "gov.au", "asn.au", "id.au",
        "co.nz", "net.nz", "org.nz", "ac.nz", "govt.nz", "edu.nz",
        # Other common multi-label ccSLDs
        "com.sg", "org.sg", "edu.sg", "gov.sg", "net.sg",
        "com.br", "org.br", "edu.br", "gov.br", "net.br",
        "co.za", "org.za", "ac.za", "gov.za", "net.za",
        "co.jp", "or.jp", "ac.jp", "go.jp", "ne.jp",
        "com.hk", "org.hk", "edu.hk", "gov.hk", "net.hk",
        "com.my", "org.my", "edu.my", "gov.my", "net.my",
        "com.ph", "org.ph", "edu.ph", "gov.ph", "net.ph",
        "co.id", "or.id", "ac.id", "go.id", "web.id",
        "co.ae", "org.ae", "ac.ae", "gov.ae", "net.ae",
        "com.sa", "org.sa", "edu.sa", "gov.sa", "net.sa",
        "com.pk", "org.pk", "edu.pk", "gov.pk", "net.pk",
        "com.bd", "org.bd", "edu.bd", "gov.bd", "net.bd",
        "com.cn", "org.cn", "edu.cn", "gov.cn", "net.cn",
        "com.mx", "org.mx", "edu.mx", "gob.mx", "net.mx",
        "com.tr", "org.tr", "edu.tr", "gov.tr", "net.tr",
    }
)

_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_IPV4_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")


def normalize_hostname(raw: str | None) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if not text:
        return None
    if "://" in text:
        parsed = urlparse(text)
        text = (parsed.hostname or "").strip().lower()
    # Strip trailing dot and optional accidental path/port suffix
    text = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if ":" in text and not text.startswith("["):
        text = text.split(":", 1)[0]
    text = text.rstrip(".")
    return text or None


def extract_registered_root_domain(raw_hostname: str | None) -> str | None:
    """Conservatively derive the registered root domain (eTLD+1) using multi-label suffixes.

    Examples:
        iae.education -> iae.education
        nba.iae.education -> iae.education
        nirf-analyzer.iae.education -> iae.education
        admissions.rsat.in -> rsat.in
        kupa.kabconsultants.com -> kabconsultants.com
        portal.college.edu.in -> college.edu.in
    Returns None for IP literals, single-label hosts, or malformed hostnames.
    """
    host = normalize_hostname(raw_hostname)
    if not host or "." not in host or _IPV4_RE.fullmatch(host) or ":" in host:
        return None
    if host.startswith("*."):
        host = host[2:]
    labels = host.split(".")
    if len(labels) < 2:
        return None
    if any(not _HOSTNAME_LABEL_RE.fullmatch(lbl) for lbl in labels):
        return None

    last_two = ".".join(labels[-2:])
    if last_two in _MULTILABEL_PUBLIC_SUFFIXES:
        if len(labels) >= 3:
            return ".".join(labels[-3:])
        # Bare public suffix like "co.in" has no registrable root
        return None
    return last_two


def is_subdomain_of_root(raw_hostname: str | None, root_domain: str | None = None) -> bool:
    host = normalize_hostname(raw_hostname)
    root = normalize_hostname(root_domain) if root_domain else extract_registered_root_domain(host)
    if not host or not root:
        return False
    return host != root and host.endswith("." + root)


# ---------------------------------------------------------------------------
# Separate Domain Auto-Renew and Domain Renewal Status
# ---------------------------------------------------------------------------

def normalize_domain_auto_renew(raw: Any) -> str:
    """Map raw auto-renew text strictly to YES, NO, or UNKNOWN."""
    if isinstance(raw, bool):
        return AUTO_RENEW_YES if raw else AUTO_RENEW_NO
    if raw is None:
        return AUTO_RENEW_UNKNOWN
    text = re.sub(r"\s+", " ", str(raw).strip().lower())
    if not text or text in {"n/a", "na", "none", "null", "unknown", "tbd", "-"}:
        return AUTO_RENEW_UNKNOWN
    if text in {"yes", "y", "true", "1", "on", "enabled", "auto", "auto-renew", "auto renew", "auto-renew on", "auto renew on"}:
        return AUTO_RENEW_YES
    if text in {"no", "n", "false", "0", "off", "disabled", "manual", "auto-renew off", "auto renew off", "auto-renew disabled"}:
        return AUTO_RENEW_NO
    if "auto" in text and any(w in text for w in ("off", "disabled", "no", "manual")):
        return AUTO_RENEW_NO
    if "auto" in text and any(w in text for w in ("on", "enabled", "yes")):
        return AUTO_RENEW_YES
    return AUTO_RENEW_UNKNOWN


def normalize_domain_renewal_status(raw: Any) -> str:
    """Map raw domain renewal status strictly to canonical uppercase enum values."""
    if raw is None:
        return DOMAIN_STATUS_UNKNOWN
    text = re.sub(r"[\s-]+", "_", str(raw).strip().upper())
    if not text or text in {"N/A", "NA", "NONE", "NULL", "UNKNOWN", "TBD", "_"}:
        return DOMAIN_STATUS_UNKNOWN
    if text in ALLOWED_DOMAIN_RENEWAL_STATUS:
        return text
    if "EXPIRED" in text or "OVERDUE" in text or "LAPSED" in text:
        return DOMAIN_STATUS_EXPIRED
    if "PROGRESS" in text or "PENDING" in text or "INITIATED" in text or "PROCESSING" in text:
        return DOMAIN_STATUS_RENEWAL_PROGRESS
    if "UPCOMING" in text or "EXPIRING" in text or "DUE_SOON" in text or "DUE" in text:
        return DOMAIN_STATUS_RENEWAL_UPCOMING
    if "ACTIVE" in text or "VALID" in text or "RENEWED" in text or "OK" in text:
        return DOMAIN_STATUS_ACTIVE
    return DOMAIN_STATUS_UNKNOWN


def split_combined_domain_auto_renew_and_status(raw: Any) -> dict[str, Any]:
    """Safely split legacy 'Domain Auto-Renew and Status' text without inventing renewal proof.

    Critical invariant: enabling auto-renew NEVER implies renewal succeeded or is ACTIVE.
    Preserves the exact original raw text for auditability.
    """
    original = None if raw is None else str(raw).strip()
    if not original:
        return {
            "domain_auto_renew": AUTO_RENEW_UNKNOWN,
            "domain_renewal_status": DOMAIN_STATUS_UNKNOWN,
            "renewal_in_progress": False,
            "original_combined_value": None,
        }

    low = re.sub(r"\s+", " ", original.lower())
    # Detect auto-renew indicator
    auto_renew = AUTO_RENEW_UNKNOWN
    if re.search(r"\b(auto[\s-]?renew\s*(?:is\s*)?(?:off|disabled|no)|manual(?:\s+renewal)?|no\s+auto[\s-]?renew)\b", low):
        auto_renew = AUTO_RENEW_NO
    elif re.search(r"\b(auto[\s-]?renew\s*(?:is\s*)?(?:on|enabled|yes)|auto[\s-]?renewed?)\b", low):
        auto_renew = AUTO_RENEW_YES
    elif low in {"yes", "on", "enabled"}:
        auto_renew = AUTO_RENEW_YES
    elif low in {"no", "off", "disabled"}:
        auto_renew = AUTO_RENEW_NO

    # Split separators like '/', '|', '-', ';', ',' to inspect status token separately
    parts = [p.strip() for p in re.split(r"[/|;,()]+|\s+-\s+", low) if p.strip()]
    status = DOMAIN_STATUS_UNKNOWN
    # Check status phrases across segments (prioritize most specific / urgent)
    for phrase in (low, *parts):
        if re.search(r"\b(expired|overdue|lapsed)\b", phrase):
            status = DOMAIN_STATUS_EXPIRED
            break
        if re.search(r"\b(renewal\s+progress|in\s+progress|progress|pending|processing|initiated)\b", phrase):
            status = DOMAIN_STATUS_RENEWAL_PROGRESS
            break
        if re.search(r"\b(renewal\s+upcoming|upcoming|expiring(?:\s+soon)?|due\s+soon)\b", phrase):
            status = DOMAIN_STATUS_RENEWAL_UPCOMING
            break
        if re.search(r"\b(active|valid|current)\b", phrase):
            status = DOMAIN_STATUS_ACTIVE
            # Don't break early if a later segment says "renewal upcoming" or "expired"

    return {
        "domain_auto_renew": auto_renew,
        "domain_renewal_status": status,
        "renewal_in_progress": status == DOMAIN_STATUS_RENEWAL_PROGRESS,
        "original_combined_value": original,
    }


def format_domain_status_display(status_code: str | None) -> str:
    """Convert internal canonical code to readable label (preserving compatibility)."""
    mapping = {
        DOMAIN_STATUS_ACTIVE: "Active",
        DOMAIN_STATUS_RENEWAL_PROGRESS: "Renewal Progress",
        DOMAIN_STATUS_RENEWAL_UPCOMING: "Renewal Upcoming",
        DOMAIN_STATUS_EXPIRED: "Expired",
        DOMAIN_STATUS_UNKNOWN: "Unknown",
    }
    return mapping.get((status_code or "").strip().upper(), "Unknown")


# ---------------------------------------------------------------------------
# Dynamic Custom-Field Types & Validation (no schema migrations per column)
# ---------------------------------------------------------------------------

CUSTOM_FIELD_TYPES: frozenset[str] = frozenset(
    {"text", "number", "decimal", "date", "datetime", "boolean", "url", "currency", "select"}
)

CUSTOM_FIELD_STATUS_DETECTED = "DETECTED_UNMAPPED"
CUSTOM_FIELD_STATUS_APPROVED = "APPROVED"
CUSTOM_FIELD_STATUS_ARCHIVED = "ARCHIVED"
ALLOWED_CUSTOM_FIELD_STATUSES: frozenset[str] = frozenset(
    {CUSTOM_FIELD_STATUS_DETECTED, CUSTOM_FIELD_STATUS_APPROVED, CUSTOM_FIELD_STATUS_ARCHIVED}
)

_FIELD_KEY_RE = re.compile(r"[^a-z0-9]+")
_DATE_FMTS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%d %b %Y", "%d %B %Y")
_DATETIME_FMTS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%d-%m-%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
)


def make_custom_field_key(raw_header: str) -> str:
    """Derive a stable slug key from an Excel column header."""
    cleaned = _FIELD_KEY_RE.sub("_", str(raw_header or "").strip().lower()).strip("_")
    return (cleaned or "custom_field")[:100]


def validate_custom_field_value(
    raw_value: Any,
    data_type: str,
    *,
    allowed_options: list[str] | None = None,
) -> tuple[bool, dict[str, Any], str | None]:
    """Validate and type-coerce a custom field cell value into typed storage slots.

    Returns (ok, typed_slots, error_message).
    """
    dtype = (data_type or "text").strip().lower()
    if dtype not in CUSTOM_FIELD_TYPES:
        return False, {}, f"Unsupported custom field data type '{data_type}'."

    empty_slots = {
        "value_text": None,
        "value_number": None,
        "value_date": None,
        "value_datetime_iso": None,
        "value_bool": None,
        "value_raw": None,
    }
    if raw_value is None:
        return True, empty_slots, None
    raw_str = str(raw_value).strip()
    if not raw_str:
        return True, empty_slots, None
    if len(raw_str) > 2000:
        return False, empty_slots, "Custom field value exceeds 2000 characters."

    slots = dict(empty_slots)
    slots["value_raw"] = raw_str

    if dtype == "text":
        slots["value_text"] = raw_str
        return True, slots, None

    if dtype == "number":
        cleaned = raw_str.replace(",", "")
        try:
            num = int(Decimal(cleaned))
            if Decimal(cleaned) != Decimal(num):
                return False, slots, f"Expected whole number, got '{raw_str}'."
            slots["value_number"] = float(num)
            slots["value_text"] = str(num)
            return True, slots, None
        except (InvalidOperation, ValueError):
            return False, slots, f"Invalid number '{raw_str}'."

    if dtype in {"decimal", "currency"}:
        cleaned = re.sub(r"[^\d.\-]", "", raw_str.replace(",", ""))
        if not cleaned:
            return False, slots, f"Invalid {dtype} value '{raw_str}'."
        try:
            dec = Decimal(cleaned).quantize(Decimal("0.01"))
            slots["value_number"] = float(dec)
            slots["value_text"] = raw_str
            return True, slots, None
        except InvalidOperation:
            return False, slots, f"Invalid {dtype} value '{raw_str}'."

    if dtype == "date":
        if isinstance(raw_value, dt.datetime):
            d = raw_value.date()
            slots["value_date"] = d.isoformat()
            slots["value_text"] = d.isoformat()
            return True, slots, None
        if isinstance(raw_value, dt.date):
            slots["value_date"] = raw_value.isoformat()
            slots["value_text"] = raw_value.isoformat()
            return True, slots, None
        for fmt in _DATE_FMTS:
            try:
                d = dt.datetime.strptime(raw_str, fmt).date()
                slots["value_date"] = d.isoformat()
                slots["value_text"] = d.isoformat()
                return True, slots, None
            except ValueError:
                continue
        return False, slots, f"Invalid date '{raw_str}'."

    if dtype == "datetime":
        if isinstance(raw_value, dt.datetime):
            iso = raw_value.replace(microsecond=0).isoformat()
            slots["value_datetime_iso"] = iso
            slots["value_date"] = raw_value.date().isoformat()
            slots["value_text"] = iso
            return True, slots, None
        candidate = raw_str.rstrip("Z")
        try:
            parsed_dt = dt.datetime.fromisoformat(candidate)
            iso = parsed_dt.replace(microsecond=0).isoformat()
            slots["value_datetime_iso"] = iso
            slots["value_date"] = parsed_dt.date().isoformat()
            slots["value_text"] = iso
            return True, slots, None
        except ValueError:
            pass
        for fmt in _DATETIME_FMTS:
            try:
                parsed_dt = dt.datetime.strptime(raw_str, fmt)
                iso = parsed_dt.isoformat()
                slots["value_datetime_iso"] = iso
                slots["value_date"] = parsed_dt.date().isoformat()
                slots["value_text"] = iso
                return True, slots, None
            except ValueError:
                continue
        return False, slots, f"Invalid date/time '{raw_str}'."

    if dtype == "boolean":
        low = raw_str.lower()
        if low in {"yes", "y", "true", "1", "enabled", "on"}:
            slots["value_bool"] = True
            slots["value_text"] = "true"
            return True, slots, None
        if low in {"no", "n", "false", "0", "disabled", "off"}:
            slots["value_bool"] = False
            slots["value_text"] = "false"
            return True, slots, None
        return False, slots, f"Invalid boolean '{raw_str}'."

    if dtype == "url":
        parsed = urlparse(raw_str)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            return False, slots, f"Invalid URL '{raw_str}'. Must use http:// or https://."
        slots["value_text"] = raw_str
        return True, slots, None

    if dtype == "select":
        opts = [str(o).strip() for o in (allowed_options or []) if str(o).strip()]
        if opts and raw_str not in opts:
            low_map = {o.lower(): o for o in opts}
            if raw_str.lower() in low_map:
                slots["value_text"] = low_map[raw_str.lower()]
                return True, slots, None
            return False, slots, f"Value '{raw_str}' is not in allowed options: {', '.join(opts)}."
        slots["value_text"] = raw_str
        return True, slots, None

    return False, slots, f"Unhandled data type '{dtype}'."


def can_enable_custom_field_monitoring(
    *,
    data_type: str,
    status: str,
    monitoring_purpose: str | None,
    verification_method: str | None,
    notification_rules: dict[str, Any] | None,
) -> tuple[bool, str]:
    """Ensure a custom date/datetime field NEVER becomes monitored without explicit admin config."""
    if (status or "").upper() != CUSTOM_FIELD_STATUS_APPROVED:
        return False, "Custom field must be APPROVED before monitoring can be enabled."
    if (data_type or "").lower() not in {"date", "datetime"}:
        return False, "Only date or datetime custom fields can be configured for expiry monitoring."
    if not (monitoring_purpose or "").strip():
        return False, "Explicit monitoring purpose is required before enabling scheduler monitoring."
    if not (verification_method or "").strip():
        return False, "Explicit verification method is required before enabling scheduler monitoring."
    if not isinstance(notification_rules, dict) or not notification_rules:
        return False, "Explicit notification rules are required before enabling scheduler monitoring."
    return True, "OK"
