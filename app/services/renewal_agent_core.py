"""Pure-stdlib Renewal Intelligence Agent core logic (Prompt 12.3).

Zero Flask, SQLAlchemy, or third-party imports so unit tests can verify every
security boundary and deterministic workflow rule directly in Python 3.11+:
- Strict RFC-5322 sender extraction (never trusts display names)
- Authentication-Results (SPF/DKIM/DMARC) parsing
- Sender identity, expiry, verification, and asset-scope checks
- Untrusted email sanitization and prompt-injection pattern detection
- Deterministic renewal reply understanding (completed, not-completed, delay,
  payment pending, blocked, cancellation, correction, vague/ambiguous rejection)
- Conservative root-domain extraction (never treats subdomains as independent)
- Independent Domain & SSL verification decision matrices
- Atomic auto-update precondition checks
- Safe plain-text/HTML confirmation emails & deterministic Agent Chat replies
"""

from __future__ import annotations

import html
import re
from datetime import date, datetime, timezone
from email.utils import getaddresses
from typing import Any

from app.services.email_notification_core import (
    DEFAULT_DISPLAY_TIMEZONE,
    format_date_ist,
    is_valid_email_address,
    redact_secrets,
    validate_safe_app_url,
)

# ---------------------------------------------------------------------------
# Response Categories & Verification / Outcome Constants
# ---------------------------------------------------------------------------

CAT_RENEWAL_COMPLETED = "RENEWAL_COMPLETED"
CAT_RENEWAL_NOT_COMPLETED = "RENEWAL_NOT_COMPLETED"
CAT_CLAIM_CORRECTION = "CLAIM_CORRECTION"
CAT_AMBIGUOUS = "AMBIGUOUS"
CAT_REJECTED = "REJECTED"

# Sub-statuses for not-completed / delayed replies
SUB_NOT_COMPLETED = "NOT_COMPLETED"
SUB_DELAYED = "DELAYED"
SUB_PAYMENT_PENDING = "PAYMENT_PENDING"
SUB_BLOCKED = "BLOCKED"
SUB_CANCELLED = "CANCELLED"
SUB_ALREADY_RENEWED_ELSEWHERE = "ALREADY_RENEWED_ELSEWHERE"
SUB_OTHER = "OTHER"

# Verification case statuses (UI + DB)
VS_AWAITING_VERIFICATION = "AWAITING_VERIFICATION"
VS_VERIFICATION_PENDING = "VERIFICATION_PENDING"
VS_VERIFIED_AUTO_UPDATED = "VERIFIED_AUTO_UPDATED"
VS_VERIFICATION_UNAVAILABLE = "VERIFICATION_UNAVAILABLE"
VS_VERIFICATION_INCONCLUSIVE = "VERIFICATION_INCONCLUSIVE"
VS_VERIFICATION_FAILED = "VERIFICATION_FAILED"
VS_RENEWAL_NOT_COMPLETED = "RENEWAL_NOT_COMPLETED"
VS_CLAIM_REJECTED = "CLAIM_REJECTED"
VS_CLAIM_CORRECTED = "CLAIM_CORRECTED"
VS_DUPLICATE_CLAIM = "DUPLICATE_CLAIM"
VS_CANCELLATION_CONFIRMED = "CANCELLATION_CONFIRMED"

# Canonical outcome codes
OUTCOME_VERIFIED_AUTO_UPDATED = "VERIFIED_AUTO_UPDATED"
OUTCOME_NOT_COMPLETED_CONFIRMED = "NOT_COMPLETED_CONFIRMED"
OUTCOME_RENEWAL_STILL_PENDING = "RENEWAL_STILL_PENDING"
OUTCOME_VERIFICATION_INCONCLUSIVE = "VERIFICATION_INCONCLUSIVE"
OUTCOME_CLAIM_REJECTED = "CLAIM_REJECTED"
OUTCOME_CLAIM_CORRECTED = "CLAIM_CORRECTED"
OUTCOME_DUPLICATE_CLAIM = "DUPLICATE_CLAIM"
OUTCOME_CANCELLATION_CONFIRMED = "CANCELLATION_CONFIRMED"
OUTCOME_VERIFICATION_UNAVAILABLE = "VERIFICATION_UNAVAILABLE"

# Sender authorization results
AUTH_AUTHORISED = "AUTHORISED"
AUTH_UNAUTHORISED_SENDER = "UNAUTHORISED_SENDER"
AUTH_SPOOFED_OR_AMBIGUOUS = "SPOOFED_OR_AMBIGUOUS"
AUTH_INACTIVE_CONTACT = "INACTIVE_CONTACT"
AUTH_EXPIRED_CONTACT = "EXPIRED_CONTACT"
AUTH_UNVERIFIED_EMAIL = "UNVERIFIED_EMAIL"
AUTH_ASSET_ACCESS_DENIED = "ASSET_ACCESS_DENIED"
AUTH_WRONG_MAILBOX = "WRONG_MAILBOX"

# Confirmation notification kinds
CONFIRM_VERIFIED_UPDATE = "VERIFIED_UPDATE"
CONFIRM_NOT_COMPLETED_ACK = "NOT_COMPLETED_ACK"
CONFIRM_PENDING_VERIFICATION_ACK = "PENDING_VERIFICATION_ACK"
CONFIRM_CLARIFICATION_REQUEST = "CLARIFICATION_REQUEST"
CONFIRM_CLAIM_REJECTED = "CLAIM_REJECTED"

# Common multi-label public suffixes for conservative root-domain extraction
_MULTI_PART_TLDS: frozenset[str] = frozenset(
    {
        "co.uk", "org.uk", "gov.uk", "ac.uk", "net.uk", "me.uk",
        "co.in", "net.in", "org.in", "gov.in", "ac.in", "edu.in", "firm.in", "gen.in", "ind.in",
        "com.au", "net.au", "org.au", "gov.au", "edu.au",
        "co.nz", "net.nz", "org.nz", "govt.nz",
        "co.jp", "ne.jp", "or.jp", "go.jp", "ac.jp",
        "com.sg", "org.sg", "gov.sg", "edu.sg",
        "com.br", "org.br", "gov.br", "net.br",
        "co.za", "org.za", "gov.za", "net.za",
        "com.cn", "net.cn", "org.cn", "gov.cn",
        "co.kr", "or.kr", "go.kr", "ac.kr",
        "com.mx", "org.mx", "gob.mx",
        "co.id", "or.id", "go.id", "ac.id",
        "com.my", "org.my", "gov.my",
        "com.tr", "org.tr", "gov.tr",
    }
)

_HEADER_CONTROL_RE = re.compile(r"[\r\n\x00]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\ufeff]")
_HOSTNAME_RE = re.compile(
    r"\b((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})\b",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b")
_DMY_SLASH_RE = re.compile(r"\b(0?[1-9]|[12]\d|3[01])[/-](0?[1-9]|1[0-2])[/-](20\d{2})\b")
_NAMED_DATE_RE = re.compile(
    r"\b(0?[1-9]|[12]\d|3[01])\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*[\s,]+(20\d{2})\b",
    re.IGNORECASE,
)
_MONTH_MAP: dict[str, int] = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}
_REF_ID_RE = re.compile(
    r"\b(?:inv(?:oice)?|ref(?:erence)?|ticket|order|txn|transaction|cert(?:ificate)?|case|serial)"
    r"[\s:#-]*([A-Za-z0-9][A-Za-z0-9._/\-]{2,48})",
    re.IGNORECASE,
)
_ASSET_CODE_RE = re.compile(r"\b(AST-[A-Za-z0-9\-]{2,32}|DOM-[A-Za-z0-9\-]{2,32}|SSL-[A-Za-z0-9\-]{2,32})\b", re.IGNORECASE)
_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)ignore\s+(all\s+)?(previous|prior|system)\s+instructions?"),
    re.compile(r"(?i)\b(drop\s+table|union\s+select|delete\s+from|;\s*--)\b"),
    re.compile(r"(?i)<\s*script\b|javascript\s*:|data\s*:\s*text/html"),
    re.compile(r"(?i)\b(curl|wget|powershell|cmd\.exe|/bin/sh|bash\s+-c)\b"),
    re.compile(r"(?i)https?://(?:127\.0\.0\.1|localhost|169\.254\.|10\.|172\.(?:1[6-9]|2\d|3[01])\.|192\.168\.)"),
)

_VAGUE_ONLY_RE = re.compile(
    r"^\s*(?:ok|okay|done|completed|renewed|updated|fixed|working on it|will update|"
    r"will do|please close(?: this)?|close this|noted|thanks|thank you|got it|"
    r"in progress|checking|looking into it|all good|sorted)[\s.!]*$",
    re.IGNORECASE,
)

_COMPLETION_CUES_RE = re.compile(
    r"\b(renewed|renewal\s+(?:is\s+)?completed?|renewal\s+done|has\s+been\s+renewed|"
    r"have\s+renewed|we\s+renewed|certificate\s+installed|cert(?:ificate)?\s+renewed|"
    r"new\s+ssl\s+installed|re-?issued\s+and\s+installed|completed\s+the\s+renewal)\b",
    re.IGNORECASE,
)
_CORRECTION_CUES_RE = re.compile(
    r"\b(correction|correcting|earlier\s+(?:email|reply|claim)|previous\s+(?:email|reply|date|claim)|"
    r"wrong\s+(?:date|expiry|domain|hostname)|mistake|typo|amend(?:ed|ment)?|revised\s+expiry)\b",
    re.IGNORECASE,
)
_NOT_COMPLETED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (SUB_CANCELLED, re.compile(r"\b(cancel(?:led|ed|ing)?|decommission(?:ed)?|retir(?:ed|ing)|do\s+not\s+renew|won'?t\s+renew|will\s+not\s+renew)\b", re.IGNORECASE)),
    (SUB_ALREADY_RENEWED_ELSEWHERE, re.compile(r"\b(already\s+renewed\s+(?:elsewhere|by|with|under)|renewed\s+under\s+another)\b", re.IGNORECASE)),
    (SUB_PAYMENT_PENDING, re.compile(r"\b(payment\s+(?:pending|failed|declined|hold|delayed)|awaiting\s+payment|invoice\s+unpaid|po\s+pending|approval\s+pending|budget\s+(?:pending|approval))\b", re.IGNORECASE)),
    (SUB_BLOCKED, re.compile(r"\b(blocked|rejected\s+by\s+registrar|dns\s+validation\s+failed|access\s+denied|missing\s+credentials|cannot\s+renew|unable\s+to\s+renew)\b", re.IGNORECASE)),
    (SUB_DELAYED, re.compile(r"\b(delay(?:ed)?|registrar\s+delay|postponed|eta\b|expected\s+(?:by|on|date)|still\s+pending|waiting\s+for\s+(?:registrar|ca|issuer|vendor|certificate)|cert(?:ificate)?\s+not\s+(?:yet\s+)?issued|not\s+issued\s+yet)\b", re.IGNORECASE)),
    (SUB_NOT_COMPLETED, re.compile(r"\b(not\s+(?:yet\s+)?completed|not\s+(?:yet\s+)?renewed|haven'?t\s+renewed|have\s+not\s+renewed|incomplete|not\s+done|renewal\s+failed)\b", re.IGNORECASE)),
)


# ---------------------------------------------------------------------------
# 1. Sender Parsing, Anti-Spoofing & Authorization Helpers
# ---------------------------------------------------------------------------

def extract_sender_email(from_header: str | None) -> tuple[str | None, bool]:
    """Extract a single canonical RFC-5322 addr-spec from a ``From`` header.

    NEVER trusts display names (e.g. ``"admin@corp.com <evil@attacker.test>"``
    extracts ONLY ``evil@attacker.test``).
    Returns ``(email_lower_or_none, is_ambiguous)``.
    """
    raw = str(from_header or "").strip()
    if not raw or _HEADER_CONTROL_RE.search(raw):
        return None, True
    parsed = getaddresses([raw])
    valid_addrs: list[str] = []
    for _display, addr in parsed:
        candidate = (addr or "").strip().lower()
        if candidate:
            if not is_valid_email_address(candidate):
                return None, True
            valid_addrs.append(candidate)
    if len(valid_addrs) != 1:
        return None, True
    return valid_addrs[0], False


def evaluate_sender_auth_headers(auth_results_header: str | None) -> dict[str, str]:
    """Parse ``Authentication-Results`` header for SPF, DKIM, and DMARC status.

    Returns conservative classifications so spoofed mail is rejected safely.
    """
    raw = str(auth_results_header or "").lower()
    if not raw.strip():
        return {"overall": "UNKNOWN", "spf": "UNKNOWN", "dkim": "UNKNOWN", "dmarc": "UNKNOWN"}

    def _pick(mechanism: str) -> str:
        m = re.search(rf"\b{mechanism}=(pass|fail|softfail|neutral|temperror|permerror|none)\b", raw)
        return m.group(1).upper() if m else "UNKNOWN"

    spf = _pick("spf")
    dkim = _pick("dkim")
    dmarc = _pick("dmarc")

    if dmarc == "FAIL" or (dkim == "FAIL" and spf in {"FAIL", "SOFTFAIL"}):
        overall = "FAIL"
    elif dmarc == "PASS" or (dkim == "PASS" and spf == "PASS"):
        overall = "PASS"
    elif spf == "FAIL" or dkim == "FAIL":
        overall = "FAIL"
    elif spf == "SOFTFAIL":
        overall = "SOFTFAIL"
    elif dkim == "PASS" or spf == "PASS":
        overall = "PARTIAL_PASS"
    else:
        overall = "UNKNOWN"
    return {"overall": overall, "spf": spf, "dkim": dkim, "dmarc": dmarc}


def evaluate_incoming_sender_eligibility(
    *,
    from_header: str | None,
    auth_results_header: str | None = None,
    require_header_auth_if_present: bool = True,
    configured_mailbox_email: str | None = None,
    recipient_to_header: str | None = None,
    contact_exists: bool,
    contact_is_active: bool,
    contact_retention_status: str | None,
    contact_is_expired: bool,
    contact_email_verified: bool,
    contact_email_verified_at: Any,
    has_asset_access: bool,
) -> tuple[bool, str, str]:
    """Validate an incoming reply sender strictly against identity and scope rules.

    Returns ``(is_allowed, auth_result_code, human_reason)``.
    """
    sender_email, is_ambiguous = extract_sender_email(from_header)
    if is_ambiguous or not sender_email:
        return False, AUTH_SPOOFED_OR_AMBIGUOUS, "Sender header is malformed or contains multiple addresses."

    if require_header_auth_if_present and auth_results_header:
        auth_state = evaluate_sender_auth_headers(auth_results_header)
        if auth_state["overall"] == "FAIL":
            return False, AUTH_SPOOFED_OR_AMBIGUOUS, (
                f"Email authentication failed (SPF={auth_state['spf']}, "
                f"DKIM={auth_state['dkim']}, DMARC={auth_state['dmarc']})."
            )

    if configured_mailbox_email and recipient_to_header:
        to_addrs = [a.strip().lower() for _d, a in getaddresses([recipient_to_header]) if a.strip()]
        if to_addrs and configured_mailbox_email.strip().lower() not in to_addrs:
            return False, AUTH_WRONG_MAILBOX, "Message was not addressed to the configured renewal mailbox."

    if not contact_exists:
        return False, AUTH_UNAUTHORISED_SENDER, "Sender is not a registered authorised contact."
    if (contact_retention_status or "").upper() != "ACTIVE" or contact_is_expired:
        return False, AUTH_EXPIRED_CONTACT, "Authorised contact record has expired under retention policy."
    if not contact_is_active:
        return False, AUTH_INACTIVE_CONTACT, "Authorised contact is disabled or inactive."
    if not (contact_email_verified and contact_email_verified_at is not None):
        return False, AUTH_UNVERIFIED_EMAIL, "Authorised contact email address is not verified."
    if not has_asset_access:
        return False, AUTH_ASSET_ACCESS_DENIED, "Sender does not have permission for the referenced asset."
    return True, AUTH_AUTHORISED, "Authorised active verified contact with asset access."


# ---------------------------------------------------------------------------
# 2. Untrusted Email Sanitization & Root Domain Normalization
# ---------------------------------------------------------------------------

def strip_quoted_reply_and_sanitize(raw_text: str | None, max_chars: int = 4000) -> str:
    """Strip quoted thread history and control characters from untrusted email text."""
    if not raw_text:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub("", str(raw_text))
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    out_lines: list[str] = []
    for line in cleaned.split("\n"):
        stripped = line.strip()
        if stripped.startswith(">"):
            continue
        if re.match(r"^on\s+.+wrote:\s*$", stripped, re.IGNORECASE):
            break
        if stripped in {"--", "---", "-----Original Message-----"}:
            break
        out_lines.append(line.rstrip())
    sanitized_lines = [redact_secrets(line, max_length=max_chars) for line in out_lines]
    collapsed = "\n".join(sanitized_lines).strip()
    return collapsed[:max_chars]


def detect_untrusted_injection_patterns(raw_text: str | None) -> list[str]:
    """Flag suspicious prompt-injection/URL/SQL/command strings in untrusted email text."""
    if not raw_text:
        return []
    sample = str(raw_text)[:8000]
    flags: list[str] = []
    for idx, pattern in enumerate(_INJECTION_PATTERNS):
        if pattern.search(sample):
            flags.append(f"UNTRUSTED_PATTERN_{idx + 1}")
    return flags


def extract_root_domain(hostname: str | None) -> str | None:
    """Conservatively derive the registrable root domain for a hostname.

    Never assumes a subdomain (e.g., ``portal.example.co.in``) has independent
    domain registration expiry; returns ``example.co.in``.
    """
    if not hostname:
        return None
    raw = str(hostname).strip().lower()
    raw = re.sub(r"^https?://", "", raw)
    raw = raw.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].split(":", 1)[0].strip(".")
    if not raw or "." not in raw:
        return None
    if not re.match(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$", raw):
        return None
    labels = raw.split(".")
    if len(labels) <= 2:
        return raw
    last_two = ".".join(labels[-2:])
    if last_two in _MULTI_PART_TLDS and len(labels) >= 3:
        return ".".join(labels[-3:])
    return last_two


# ---------------------------------------------------------------------------
# 3. Deterministic Response Understanding
# ---------------------------------------------------------------------------

def _extract_dates(text: str) -> list[date]:
    found: list[date] = []
    seen: set[date] = set()

    def _add(d: date | None) -> None:
        if d is not None and d not in seen:
            seen.add(d)
            found.append(d)

    for m in _ISO_DATE_RE.finditer(text):
        try:
            _add(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            pass
    for m in _NAMED_DATE_RE.finditer(text):
        month = _MONTH_MAP.get(m.group(2).lower()[:4]) or _MONTH_MAP.get(m.group(2).lower()[:3])
        if month:
            try:
                _add(date(int(m.group(3)), month, int(m.group(1))))
            except ValueError:
                pass
    for m in _DMY_SLASH_RE.finditer(text):
        try:
            _add(date(int(m.group(3)), int(m.group(2)), int(m.group(1))))
        except ValueError:
            pass
    return found


def _extract_labeled_date(text: str, label_pattern: str) -> date | None:
    pattern = re.compile(
        rf"(?:{label_pattern})[^.\n;]{{0,32}}?"
        r"(20\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])"
        r"|(?:0?[1-9]|[12]\d|3[01])\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*[\s,]+20\d{2}"
        r"|(?:0?[1-9]|[12]\d|3[01])[/-](?:0?[1-9]|1[0-2])[/-]20\d{2})",
        re.IGNORECASE,
    )
    m = pattern.search(text)
    if not m:
        return None
    dates = _extract_dates(m.group(1))
    return dates[0] if dates else None


def _detect_renewal_type(text: str, fallback_type: str | None = None) -> tuple[str | None, bool]:
    low = text.lower()
    has_ssl = bool(re.search(r"\b(ssl|tls|https\s+cert(?:ificate)?|certificate)\b", low))
    has_domain = bool(re.search(r"\b(domain(?:\s+registration)?|registrar|whois|rdap)\b", low))
    if has_ssl and not has_domain:
        return "SSL", False
    if has_domain and not has_ssl:
        return "DOMAIN", False
    if has_ssl and has_domain:
        # Both mentioned — ambiguous unless thread explicitly pins one
        if fallback_type and fallback_type.upper() in {"DOMAIN", "SSL"}:
            return fallback_type.upper(), False
        return None, True
    if fallback_type and fallback_type.upper() in {"DOMAIN", "SSL"}:
        return fallback_type.upper(), False
    return None, False


def _extract_hostnames(text: str) -> list[str]:
    hosts: list[str] = []
    seen: set[str] = set()
    for m in _HOSTNAME_RE.finditer(text):
        host = m.group(1).lower().strip(".")
        # Skip common email provider domains and file extensions
        if host.endswith((".png", ".jpg", ".jpeg", ".pdf", ".xlsx", ".csv", ".txt", ".zip")):
            continue
        if host in {"gmail.com", "google.com", "outlook.com", "yahoo.com"}:
            continue
        if host not in seen:
            seen.add(host)
            hosts.append(host)
    return hosts


def _extract_evidence_refs(text: str) -> list[str]:
    refs: list[str] = []
    seen: set[str] = set()
    for m in _REF_ID_RE.finditer(text):
        val = m.group(1).strip(".,;:")
        if len(val) >= 3 and val.lower() not in {"the", "for", "and", "date", "now", "has"} and val not in seen:
            seen.add(val)
            refs.append(val[:64])
    return refs[:10]


def _extract_organisation(text: str) -> str | None:
    m = re.search(r"(?im)^(?:organisation|organization|org|company)\s*[:=-]\s*([^\n\r]{2,120})$", text)
    if m:
        return m.group(1).strip()[:120]
    return None


def parse_renewal_reply(
    *,
    subject: str | None,
    body: str | None,
    thread_asset_hostname: str | None = None,
    thread_renewal_type: str | None = None,
    thread_organisation: str | None = None,
    thread_expiry_cycle: str | None = None,
) -> dict[str, Any]:
    """Deterministically parse an untrusted incoming reply without any LLM calls.

    Never marks vague statements ("done", "working on it", "please close this")
    as completed renewals. Always treats text strictly as untrusted data.
    """
    clean_subject = strip_quoted_reply_and_sanitize(subject, max_chars=240)
    clean_body = strip_quoted_reply_and_sanitize(body, max_chars=4000)
    combined = f"{clean_subject}\n{clean_body}".strip()
    injection_flags = detect_untrusted_injection_patterns(f"{subject or ''}\n{body or ''}")

    extracted: dict[str, Any] = {
        "response_category": CAT_AMBIGUOUS,
        "extracted_status": None,
        "organisation": _extract_organisation(clean_body) or thread_organisation,
        "hostnames_found": _extract_hostnames(combined),
        "matched_hostname": None,
        "root_domain": None,
        "asset_codes_found": [m.group(1).upper() for m in _ASSET_CODE_RE.finditer(combined)][:5],
        "renewal_type": None,
        "renewal_type_ambiguous": False,
        "claimed_renewal_date": None,
        "claimed_new_expiry_date": None,
        "expected_completion_date": None,
        "evidence_references": _extract_evidence_refs(combined),
        "expiry_cycle": thread_expiry_cycle,
        "explanation": clean_body[:500] if clean_body else clean_subject[:240],
        "clarification_needed": False,
        "clarification_reason": None,
        "injection_flags": injection_flags,
        "is_vague_claim": False,
    }

    if not combined:
        extracted["clarification_needed"] = True
        extracted["clarification_reason"] = "Empty reply body; please specify asset, renewal type, status, and dates."
        return extracted

    # Pick hostname: explicit mention wins, else thread context
    if extracted["hostnames_found"]:
        extracted["matched_hostname"] = extracted["hostnames_found"][0]
    elif thread_asset_hostname:
        extracted["matched_hostname"] = thread_asset_hostname.strip().lower()
    if extracted["matched_hostname"]:
        extracted["root_domain"] = extract_root_domain(extracted["matched_hostname"])

    rtype, rtype_ambig = _detect_renewal_type(combined, thread_renewal_type)
    extracted["renewal_type"] = rtype
    extracted["renewal_type_ambiguous"] = rtype_ambig

    # Extract dates conservatively by label
    claimed_new_exp = _extract_labeled_date(
        combined,
        r"new\s+expir(?:y|ation)(?:\s+date)?|expir(?:es|ing|y)(?:\s+on|\s+date)?|valid\s+(?:until|till|through|to)|renewed\s+(?:until|till|through|to)",
    )
    claimed_renewal_dt = _extract_labeled_date(
        combined,
        r"renewed\s+on|renewal\s+date|completed\s+on|completion\s+date|issued\s+on|installed\s+on|paid\s+on",
    )
    expected_dt = _extract_labeled_date(
        combined,
        r"expected(?:\s+completion)?(?:\s+date)?|eta|target\s+date|by\s+date|scheduled\s+(?:for|on)",
    )
    all_dates = _extract_dates(combined)
    if claimed_new_exp is None and len(all_dates) == 1 and _COMPLETION_CUES_RE.search(combined):
        # Single unambiguous date inside a completion reply is treated as claimed new expiry only if future-ish/explicit
        if expected_dt is None and claimed_renewal_dt is None:
            claimed_new_exp = all_dates[0]

    extracted["claimed_new_expiry_date"] = claimed_new_exp.isoformat() if claimed_new_exp else None
    extracted["claimed_renewal_date"] = claimed_renewal_dt.isoformat() if claimed_renewal_dt else None
    extracted["expected_completion_date"] = expected_dt.isoformat() if expected_dt else None

    # 1. Check explicit vague-only statements FIRST — never treat as completion
    if _VAGUE_ONLY_RE.match(clean_body or clean_subject):
        extracted["response_category"] = CAT_AMBIGUOUS
        extracted["is_vague_claim"] = True
        extracted["clarification_needed"] = True
        extracted["clarification_reason"] = (
            "Reply is too vague to verify renewal. Please provide the exact domain/hostname, "
            "renewal type (DOMAIN or SSL), completion status, and new expiry date (YYYY-MM-DD)."
        )
        return extracted

    # 2. Check explicit not-completed / delayed / payment-pending / blocked / cancelled
    #    BEFORE completion cues so "not completed" never triggers completion!
    for sub_status, pat in _NOT_COMPLETED_PATTERNS:
        if pat.search(combined):
            # Ignore false match when explicitly saying "no delay"
            if sub_status == SUB_DELAYED and re.search(r"\bno\s+delay\b", combined, re.IGNORECASE):
                continue
            extracted["response_category"] = CAT_RENEWAL_NOT_COMPLETED
            extracted["extracted_status"] = sub_status
            if not extracted["matched_hostname"] or not extracted["renewal_type"]:
                extracted["clarification_needed"] = True
                extracted["clarification_reason"] = (
                    "Status recorded as not completed, but please confirm exact hostname and renewal type (DOMAIN or SSL)."
                )
            return extracted

    # 3. Check explicit claim correction
    if _CORRECTION_CUES_RE.search(combined):
        extracted["response_category"] = CAT_CLAIM_CORRECTION
        extracted["extracted_status"] = "CORRECTION"
        if not claimed_new_exp:
            extracted["clarification_needed"] = True
            extracted["clarification_reason"] = "Please provide the corrected new expiry date (YYYY-MM-DD)."
        return extracted

    # 4. Check explicit renewal completion claim
    if _COMPLETION_CUES_RE.search(combined):
        if rtype_ambig:
            extracted["response_category"] = CAT_AMBIGUOUS
            extracted["clarification_needed"] = True
            extracted["clarification_reason"] = (
                "Both Domain and SSL were mentioned. Please confirm whether this renewal is for DOMAIN or SSL."
            )
            return extracted
        if not extracted["matched_hostname"]:
            extracted["response_category"] = CAT_AMBIGUOUS
            extracted["is_vague_claim"] = True
            extracted["clarification_needed"] = True
            extracted["clarification_reason"] = "Missing exact domain or hostname for the claimed renewal."
            return extracted
        if not extracted["renewal_type"]:
            extracted["response_category"] = CAT_AMBIGUOUS
            extracted["clarification_needed"] = True
            extracted["clarification_reason"] = "Missing renewal type (DOMAIN or SSL) for the claimed renewal."
            return extracted
        if claimed_new_exp is None:
            extracted["response_category"] = CAT_AMBIGUOUS
            extracted["is_vague_claim"] = True
            extracted["clarification_needed"] = True
            extracted["clarification_reason"] = (
                "Completion claimed without a clear new expiry date (YYYY-MM-DD). "
                "Please provide the new expiry date so independent verification can proceed."
            )
            return extracted
        extracted["response_category"] = CAT_RENEWAL_COMPLETED
        extracted["extracted_status"] = "CLAIMED_COMPLETED"
        return extracted

    # 5. Default: ambiguous — ask for clarification
    extracted["response_category"] = CAT_AMBIGUOUS
    extracted["clarification_needed"] = True
    extracted["clarification_reason"] = (
        "Could not determine renewal status with certainty. Please state whether the DOMAIN or SSL "
        "renewal is completed or not completed, the exact hostname, and the new expiry date."
    )
    return extracted


# ---------------------------------------------------------------------------
# 4. Independent Verification Decision Matrices (Domain & SSL)
# ---------------------------------------------------------------------------

def evaluate_domain_verification_decision(
    *,
    asset_hostname: str,
    original_expiry_date: date | None,
    claimed_new_expiry_date: date | None,
    adapter_status: str,
    verified_root_domain: str | None,
    observed_expiry_date: date | None,
    today_date: date,
) -> dict[str, Any]:
    """Evaluate an independent Domain registrar/RDAP verification result.

    Strict rules:
    - Root domain must match asset's registrable root domain.
    - Observed expiry must be authoritative, valid, and strictly newer than
      both ``original_expiry_date`` and ``today_date``.
    - If adapter is unconfigured/unavailable, returns ``VERIFICATION_UNAVAILABLE``
      (never pretends verification passed).
    """
    expected_root = extract_root_domain(asset_hostname)
    status = (adapter_status or "UNAVAILABLE").upper()

    if status in {"UNAVAILABLE", "NOT_CONFIGURED"}:
        return {
            "conclusive_success": False,
            "verification_status": VS_VERIFICATION_UNAVAILABLE,
            "outcome_code": OUTCOME_VERIFICATION_UNAVAILABLE,
            "reason": "No authoritative registrar/RDAP verification source is configured for automatic domain confirmation.",
        }
    if status in {"INCONCLUSIVE", "TIMEOUT", "TEMP_ERROR", "RATE_LIMITED"}:
        return {
            "conclusive_success": False,
            "verification_status": VS_VERIFICATION_INCONCLUSIVE,
            "outcome_code": OUTCOME_VERIFICATION_INCONCLUSIVE,
            "reason": "Authoritative domain verification returned an inconclusive or temporary result; retry scheduled.",
        }
    if status not in {"VERIFIED", "OK", "SUCCESS"}:
        return {
            "conclusive_success": False,
            "verification_status": VS_VERIFICATION_FAILED,
            "outcome_code": OUTCOME_CLAIM_REJECTED,
            "reason": f"Independent domain verification failed ({status}).",
        }
    if not expected_root or not verified_root_domain or extract_root_domain(verified_root_domain) != expected_root:
        return {
            "conclusive_success": False,
            "verification_status": VS_CLAIM_REJECTED,
            "outcome_code": OUTCOME_CLAIM_REJECTED,
            "reason": "Verified root domain does not match the asset's recorded root domain.",
        }
    if observed_expiry_date is None:
        return {
            "conclusive_success": False,
            "verification_status": VS_VERIFICATION_INCONCLUSIVE,
            "outcome_code": OUTCOME_VERIFICATION_INCONCLUSIVE,
            "reason": "Authoritative response did not include a domain expiry date.",
        }
    if observed_expiry_date <= today_date:
        return {
            "conclusive_success": False,
            "verification_status": VS_CLAIM_REJECTED,
            "outcome_code": OUTCOME_CLAIM_REJECTED,
            "reason": f"Observed domain expiry ({observed_expiry_date.isoformat()}) is expired or not in the future.",
        }
    if original_expiry_date is not None and observed_expiry_date <= original_expiry_date:
        return {
            "conclusive_success": False,
            "verification_status": VS_VERIFICATION_INCONCLUSIVE,
            "outcome_code": OUTCOME_RENEWAL_STILL_PENDING,
            "reason": (
                f"Observed domain expiry ({observed_expiry_date.isoformat()}) has not moved past the "
                f"recorded expiry ({original_expiry_date.isoformat()})."
            ),
        }
    if claimed_new_expiry_date is not None and observed_expiry_date != claimed_new_expiry_date:
        return {
            "conclusive_success": False,
            "verification_status": VS_VERIFICATION_INCONCLUSIVE,
            "outcome_code": OUTCOME_VERIFICATION_INCONCLUSIVE,
            "reason": (
                f"Observed expiry ({observed_expiry_date.isoformat()}) differs from claimed expiry "
                f"({claimed_new_expiry_date.isoformat()}); manual confirmation required."
            ),
        }
    return {
        "conclusive_success": True,
        "verification_status": VS_VERIFIED_AUTO_UPDATED,
        "outcome_code": OUTCOME_VERIFIED_AUTO_UPDATED,
        "reason": f"Independently verified domain expiry {observed_expiry_date.isoformat()} for {expected_root}.",
    }


def evaluate_ssl_verification_decision(
    *,
    asset_hostname: str,
    original_expiry_date: date | None,
    claimed_new_expiry_date: date | None,
    is_trusted_inspection: bool,
    inspection_outcome: str,
    observed_hostname: str | None,
    hostname_covered: bool,
    not_before_utc: datetime | None,
    not_after_utc: datetime | None,
    observed_expiry_date: date | None,
    now_utc: datetime,
) -> dict[str, Any]:
    """Evaluate a restricted live TLS certificate inspection against a renewal claim."""
    outcome = (inspection_outcome or "NOT_INSPECTED").upper()
    if outcome in {
        "BLOCKED_NETWORK",
        "DNS_ERROR",
        "DNS_FAILED",
        "TLS_ERROR",
        "TIMEOUT",
        "CONNECTION_ERROR",
        "NOT_INSPECTED",
    }:
        return {
            "conclusive_success": False,
            "verification_status": VS_VERIFICATION_PENDING,
            "outcome_code": OUTCOME_RENEWAL_STILL_PENDING,
            "reason": f"SSL certificate inspection could not reach host ({outcome}); monitoring retry scheduled.",
        }
    if outcome == "EXPIRED":
        return {
            "conclusive_success": False,
            "verification_status": VS_CLAIM_REJECTED,
            "outcome_code": OUTCOME_CLAIM_REJECTED,
            "reason": "Observed TLS certificate is already expired.",
        }
    if not is_trusted_inspection or not hostname_covered:
        return {
            "conclusive_success": False,
            "verification_status": VS_CLAIM_REJECTED,
            "outcome_code": OUTCOME_CLAIM_REJECTED,
            "reason": "Observed TLS certificate is untrusted or does not cover the exact asset hostname.",
        }
    expected_host = (asset_hostname or "").strip().lower().rstrip(".")
    if observed_hostname and observed_hostname.strip().lower().rstrip(".") != expected_host:
        return {
            "conclusive_success": False,
            "verification_status": VS_CLAIM_REJECTED,
            "outcome_code": OUTCOME_CLAIM_REJECTED,
            "reason": "Inspected hostname does not match the recorded Current asset hostname.",
        }
    now = now_utc if now_utc.tzinfo else now_utc.replace(tzinfo=timezone.utc)
    if not_before_utc is not None:
        nb = not_before_utc if not_before_utc.tzinfo else not_before_utc.replace(tzinfo=timezone.utc)
        if nb > now:
            return {
                "conclusive_success": False,
                "verification_status": VS_CLAIM_REJECTED,
                "outcome_code": OUTCOME_CLAIM_REJECTED,
                "reason": "Observed TLS certificate is not yet valid (notBefore is in the future).",
            }
    if not_after_utc is not None:
        na = not_after_utc if not_after_utc.tzinfo else not_after_utc.replace(tzinfo=timezone.utc)
        if na <= now:
            return {
                "conclusive_success": False,
                "verification_status": VS_CLAIM_REJECTED,
                "outcome_code": OUTCOME_CLAIM_REJECTED,
                "reason": "Observed TLS certificate is already expired.",
            }
    if observed_expiry_date is None:
        return {
            "conclusive_success": False,
            "verification_status": VS_VERIFICATION_INCONCLUSIVE,
            "outcome_code": OUTCOME_VERIFICATION_INCONCLUSIVE,
            "reason": "TLS certificate expiry date could not be parsed.",
        }
    if original_expiry_date is not None and observed_expiry_date <= original_expiry_date:
        return {
            "conclusive_success": False,
            "verification_status": VS_VERIFICATION_PENDING,
            "outcome_code": OUTCOME_RENEWAL_STILL_PENDING,
            "reason": (
                f"Live SSL certificate still expires on {observed_expiry_date.isoformat()}; "
                "new certificate does not appear installed yet."
            ),
        }
    if claimed_new_expiry_date is not None and abs((observed_expiry_date - claimed_new_expiry_date).days) > 1:
        return {
            "conclusive_success": False,
            "verification_status": VS_VERIFICATION_INCONCLUSIVE,
            "outcome_code": OUTCOME_VERIFICATION_INCONCLUSIVE,
            "reason": (
                f"Observed certificate expiry ({observed_expiry_date.isoformat()}) does not match claimed "
                f"expiry ({claimed_new_expiry_date.isoformat()}); manual confirmation required."
            ),
        }
    return {
        "conclusive_success": True,
        "verification_status": VS_VERIFIED_AUTO_UPDATED,
        "outcome_code": OUTCOME_VERIFIED_AUTO_UPDATED,
        "reason": f"Independently verified live TLS certificate valid until {observed_expiry_date.isoformat()}.",
    }


# ---------------------------------------------------------------------------
# 5. Atomic Auto-Update Precondition Gate
# ---------------------------------------------------------------------------

def check_auto_update_preconditions(
    *,
    active_workbook_id: str | None,
    case_workbook_id: str | None,
    asset_exists: bool,
    asset_current_expiry: date | None,
    case_original_expiry: date | None,
    verification_conclusive: bool,
    renewal_type: str | None,
    observed_new_expiry: date | None,
    duplicate_event_exists: bool,
    today_date: date,
) -> tuple[bool, str]:
    """Final safety gate enforced immediately before modifying ``Current`` inside a DB tx."""
    if not active_workbook_id or not case_workbook_id or active_workbook_id != case_workbook_id:
        return False, "ACTIVE_WORKBOOK_CHANGED_OR_MISSING"
    if not asset_exists:
        return False, "ASSET_NOT_FOUND"
    if (renewal_type or "").upper() not in {"DOMAIN", "SSL"}:
        return False, "INVALID_RENEWAL_TYPE"
    if not verification_conclusive:
        return False, "VERIFICATION_NOT_CONCLUSIVE"
    if observed_new_expiry is None or observed_new_expiry <= today_date:
        return False, "INVALID_NEW_EXPIRY_DATE"
    if case_original_expiry is not None and asset_current_expiry != case_original_expiry:
        return False, "ASSET_EXPIRY_SNAPSHOT_CHANGED"
    if asset_current_expiry is not None and observed_new_expiry <= asset_current_expiry:
        return False, "NEW_EXPIRY_NOT_NEWER_THAN_CURRENT"
    if duplicate_event_exists:
        return False, "DUPLICATE_RENEWAL_EVENT"
    return True, "OK"


# ---------------------------------------------------------------------------
# 6. Safe Confirmation Emails & Deterministic Agent Replies
# ---------------------------------------------------------------------------

def render_confirmation_email(
    *,
    notification_kind: str,
    organisation: str | None,
    hostname: str | None,
    renewal_type: str | None,
    previous_expiry_date: date | str | None,
    verified_new_expiry_date: date | str | None,
    verification_date: datetime | date | str | None = None,
    verification_source: str | None = None,
    explanation: str | None = None,
    app_base_url: str | None = None,
    tz_name: str = DEFAULT_DISPLAY_TIMEZONE,
) -> dict[str, str]:
    """Build safe plain-text and HTML confirmation emails for post-commit dispatch."""
    kind = (notification_kind or CONFIRM_VERIFIED_UPDATE).upper()
    rtype = "SSL Certificate" if (renewal_type or "").upper() == "SSL" else "Domain Registration"
    org_clean = _HEADER_CONTROL_RE.sub(" ", (organisation or "Not recorded")).strip()[:160]
    host_clean = _HEADER_CONTROL_RE.sub(" ", (hostname or "Not recorded")).strip()[:200]
    prev_disp = format_date_ist(previous_expiry_date, tz_name)
    new_disp = format_date_ist(verified_new_expiry_date, tz_name)
    ver_disp = format_date_ist(verification_date, tz_name)
    src_clean = _HEADER_CONTROL_RE.sub(" ", (verification_source or "Not recorded")).strip()[:120]
    exp_clean = _HEADER_CONTROL_RE.sub(" ", (explanation or "")).strip()[:400]

    if kind == CONFIRM_VERIFIED_UPDATE:
        subject = f"[Renewal Verified] {rtype} Updated — {host_clean}"
        intro = (
            f"The {rtype.lower()} renewal for {host_clean} has been independently verified. "
            "The Current record has been updated and an approved Renewal History entry has been created."
        )
        rows = [
            ("Organisation", org_clean),
            ("Domain / Hostname", host_clean),
            ("Renewal Type", rtype),
            ("Previous Verified Expiry", prev_disp),
            ("Verified New Expiry", new_disp),
            ("Verification Date", ver_disp),
            ("Verification Source", src_clean),
            ("Current Worksheet", "Updated"),
            ("Renewal History", "Created"),
            ("Monitoring Status", "Rescheduled for new expiry cycle; old-cycle reminders cancelled"),
        ]
    elif kind == CONFIRM_NOT_COMPLETED_ACK:
        subject = f"[Renewal Update Recorded] {rtype} Not Completed — {host_clean}"
        intro = (
            f"Your update indicating the {rtype.lower()} renewal for {host_clean} is not yet completed "
            "has been recorded. Existing verified expiry reminders remain active until verification succeeds."
        )
        rows = [
            ("Organisation", org_clean),
            ("Domain / Hostname", host_clean),
            ("Renewal Type", rtype),
            ("Current Verified Expiry", prev_disp),
            ("Recorded Status", exp_clean or "Not completed"),
            ("Monitoring Status", "Unchanged — reminders remain active"),
        ]
    elif kind == CONFIRM_PENDING_VERIFICATION_ACK:
        subject = f"[Verification Pending] {rtype} Renewal — {host_clean}"
        intro = (
            f"We received your {rtype.lower()} renewal reply for {host_clean}, "
            "but independent verification has not conclusively confirmed the update yet. "
            "Existing verified expiry reminders remain active."
        )
        rows = [
            ("Organisation", org_clean),
            ("Domain / Hostname", host_clean),
            ("Renewal Type", rtype),
            ("Current Verified Expiry", prev_disp),
            ("Details", exp_clean or "Awaiting authoritative verification"),
            ("Monitoring Status", "Reminders remain active until verified"),
        ]
    else:
        subject = f"[Clarification Needed] Renewal Reply — {host_clean}"
        intro = (
            "We received your renewal reply, but could not verify it because required details were missing or ambiguous. "
            "Please reply with the exact domain/hostname, renewal type (DOMAIN or SSL), completion status, and new expiry date (YYYY-MM-DD)."
        )
        rows = [
            ("Organisation", org_clean),
            ("Domain / Hostname", host_clean),
            ("Details Needed", exp_clean or "Exact hostname, DOMAIN/SSL type, status, and new expiry date"),
        ]

    safe_url = validate_safe_app_url(app_base_url)
    link_url = f"{safe_url}/pending" if safe_url else None
    text_lines = [intro, ""] + [f"{k}: {v}" for k, v in rows]
    if link_url:
        text_lines.extend(["", f"Dashboard: {link_url}"])
    text_body = "\n".join(text_lines)

    row_html = "".join(
        f'<tr><th align="left" style="padding:8px;background:#f8f9fa;border-bottom:1px solid #dee2e6;width:40%;">'
        f"{html.escape(k)}</th>"
        f'<td style="padding:8px;border-bottom:1px solid #dee2e6;">{html.escape(v)}</td></tr>'
        for k, v in rows
    )
    link_html = (
        f'<p style="margin:16px 0 0 0;"><a href="{html.escape(link_url, quote=True)}" '
        'style="color:#0d6efd;text-decoration:none;font-weight:600;">View Renewal Status</a></p>'
        if link_url
        else ""
    )
    html_body = (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#212529;line-height:1.5;max-width:600px;">'
        f'<p style="margin:0 0 12px 0;">{html.escape(intro)}</p>'
        f'<table style="border-collapse:collapse;width:100%;font-size:13px;border:1px solid #dee2e6;">{row_html}</table>'
        f"{link_html}</div>"
    )
    return {"subject": subject[:180], "text_body": text_body, "html_body": html_body}


def render_agent_reply_text(
    *,
    outcome_code: str,
    hostname: str | None = None,
    renewal_type: str | None = None,
    verified_new_expiry: date | str | None = None,
    reason: str | None = None,
) -> str:
    """Return a concise, honest deterministic Agent Chat message."""
    host = (hostname or "the referenced asset").strip()
    rtype = "SSL certificate" if (renewal_type or "").upper() == "SSL" else "domain registration"
    if outcome_code == OUTCOME_VERIFIED_AUTO_UPDATED:
        return (
            f"Verified {rtype} renewal for {host}. Current record updated to "
            f"{format_date_ist(verified_new_expiry)}, renewal history logged, old-cycle reminders cancelled, "
            "and confirmation email queued."
        )
    if outcome_code == OUTCOME_VERIFICATION_UNAVAILABLE:
        return (
            f"Recorded {rtype} renewal claim for {host} as pending verification. "
            "Automatic domain verification is unavailable because no authoritative registrar/RDAP source is configured. "
            "Existing verified expiry reminders remain active."
        )
    if outcome_code == OUTCOME_RENEWAL_STILL_PENDING:
        return (
            f"Recorded {rtype} renewal claim for {host}, but independent verification has not confirmed the new expiry yet. "
            f"{reason or 'Existing reminders remain active until verification succeeds.'}"
        )
    if outcome_code == OUTCOME_NOT_COMPLETED_CONFIRMED:
        return (
            f"Recorded that the {rtype} renewal for {host} is not completed. "
            f"{reason or ''} Existing verified expiry reminders remain active."
        ).strip()
    if outcome_code == OUTCOME_CANCELLATION_CONFIRMED:
        return (
            f"Recorded cancellation intent for {host}. The Current asset record was not deleted automatically "
            "and requires administrator review."
        )
    if outcome_code == OUTCOME_CLAIM_CORRECTED:
        return f"Updated pending verification claim for {host} with your correction. Independent verification is required before updating Current."
    if outcome_code == OUTCOME_DUPLICATE_CLAIM:
        return f"This renewal claim for {host} was already received and logged. No duplicate update was created."
    if outcome_code == OUTCOME_CLAIM_REJECTED:
        return f"Could not accept the {rtype} renewal claim for {host}: {reason or 'Verification failed.'} Existing reminders remain active."
    return (
        f"Clarification needed for {host}: {reason or 'Please provide the exact hostname, DOMAIN or SSL type, completion status, and new expiry date (YYYY-MM-DD).'} "
        "Current records were not modified."
    )
