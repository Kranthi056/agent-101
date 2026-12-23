"""Pure-stdlib Gmail notification helpers, email templates, and error classification (Prompt 11).

Zero Flask / SQLAlchemy / third-party imports so unit tests can verify OAuth state
validation, redirect URI checks, secret redaction, RFC-2822 header safety, email
rendering, retry backoff, and recipient eligibility directly in any Python 3.11+
environment.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import re
from datetime import date, datetime, timezone
from email.message import EmailMessage
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Minimum required Gmail scope — send only by default; incoming reply polling is an explicit opt-in reconnect
GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
DEFAULT_GMAIL_SCOPES: tuple[str, ...] = (GMAIL_SEND_SCOPE,)
INCOMING_GMAIL_SCOPES: tuple[str, ...] = (GMAIL_SEND_SCOPE, GMAIL_READONLY_SCOPE)
DEFAULT_GMAIL_CONNECTION_KEY = "primary_gmail"
DEFAULT_EMAIL_LEASE_KEY = "email_notification_delivery"
DEFAULT_DISPLAY_TIMEZONE = "Asia/Kolkata"

# Always-disallowed broader Gmail scopes (never permitted under any mode)
ALWAYS_FORBIDDEN_GMAIL_SCOPES: frozenset[str] = frozenset(
    {
        "https://mail.google.com/",
        "https://www.googleapis.com/auth/gmail.modify",
        "https://www.googleapis.com/auth/gmail.compose",
        "https://www.googleapis.com/auth/gmail.metadata",
        "https://www.googleapis.com/auth/gmail.insert",
    }
)

# Disallowed scopes when operating in default outgoing-only mode
FORBIDDEN_GMAIL_SCOPES: frozenset[str] = ALWAYS_FORBIDDEN_GMAIL_SCOPES | frozenset(
    {GMAIL_READONLY_SCOPE}
)

# Gmail OAuth integration states
GMAIL_STATUS_NOT_CONFIGURED = "NOT_CONFIGURED"
GMAIL_STATUS_CONNECTED = "CONNECTED"
GMAIL_STATUS_DISCONNECTED = "DISCONNECTED"
GMAIL_STATUS_REVOKED = "REVOKED"
GMAIL_STATUS_ERROR = "ERROR"

# Outbound email delivery states
DELIVERY_PENDING = "PENDING"
DELIVERY_PROCESSING = "PROCESSING"
DELIVERY_SENT = "SENT"
DELIVERY_RETRY = "RETRY"
DELIVERY_FAILED = "FAILED"
DELIVERY_CANCELLED = "CANCELLED"
DELIVERY_BLOCKED = "BLOCKED"

ALL_DELIVERY_STATES: frozenset[str] = frozenset(
    {
        DELIVERY_PENDING,
        DELIVERY_PROCESSING,
        DELIVERY_SENT,
        DELIVERY_RETRY,
        DELIVERY_FAILED,
        DELIVERY_CANCELLED,
        DELIVERY_BLOCKED,
    }
)

# Gmail error classifications
CLASS_RETRY = "RETRY"
CLASS_OAUTH_REVOKED = "OAUTH_REVOKED"
CLASS_FAILED = "FAILED"
CLASS_BLOCKED = "BLOCKED"
CLASS_UNCERTAIN = "UNCERTAIN"

_EMAIL_RE = re.compile(r"^[^@\s\r\n]+@[^@\s\r\n]+\.[^@\s\r\n]+$")
_HEADER_CONTROL_RE = re.compile(r"[\r\n\x00]")
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"ya29\.[A-Za-z0-9\-_]+"), "[REDACTED_TOKEN]"),
    (re.compile(r"1//[A-Za-z0-9\-_]+"), "[REDACTED_REFRESH_TOKEN]"),
    (re.compile(r"GOCSPX-[A-Za-z0-9\-_]+"), "[REDACTED_CLIENT_SECRET]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9\-_\.=]+"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(?i)((?:access|refresh|client|id)_?(?:token|secret)\s*[:=]\s*)['\"]?[^\s'\",}]+['\"]?"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(authorization\s*[:=]\s*)[^\r\n,;]+"), r"\1[REDACTED]"),
)

_RETRYABLE_REASONS = frozenset(
    {
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "quotaExceeded",
        "backendError",
        "internalError",
        "transientError",
    }
)
_REVOKED_REASONS = frozenset(
    {
        "authError",
        "invalid_grant",
        "insufficientPermissions",
        "unauthorized",
        "token_revoked",
        "token_expired",
    }
)


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _resolve_tz(tz_name: str = DEFAULT_DISPLAY_TIMEZONE) -> ZoneInfo:
    try:
        return ZoneInfo((tz_name or DEFAULT_DISPLAY_TIMEZONE).strip() or DEFAULT_DISPLAY_TIMEZONE)
    except ZoneInfoNotFoundError:
        return ZoneInfo(DEFAULT_DISPLAY_TIMEZONE)


def format_date_ist(d: date | str | None, tz_name: str = DEFAULT_DISPLAY_TIMEZONE) -> str:
    """Format an expiry date cleanly for renewal email copy."""
    if d is None:
        return "Not recorded"
    if isinstance(d, datetime):
        return _ensure_utc(d).astimezone(_resolve_tz(tz_name)).strftime("%Y-%m-%d %H:%M IST")
    if isinstance(d, date):
        return d.strftime("%d %b %Y")
    text = str(d).strip()
    if not text:
        return "Not recorded"
    try:
        return date.fromisoformat(text[:10]).strftime("%d %b %Y")
    except ValueError:
        return text[:32]


def hash_oauth_state(raw_state: str) -> str:
    """Return a SHA-256 hex digest so raw OAuth CSRF state tokens are never stored in DB."""
    return hashlib.sha256((raw_state or "").encode("utf-8")).hexdigest()


def verify_oauth_state_hash(raw_state: str | None, stored_hash: str | None) -> bool:
    """Constant-time check comparing a received OAuth state parameter against its stored hash."""
    if not raw_state or not stored_hash or len(raw_state) < 16 or len(raw_state) > 256:
        return False
    digest = hash_oauth_state(raw_state)
    return hmac.compare_digest(digest, stored_hash)


def validate_oauth_state_record(
    *,
    raw_state: str | None,
    stored_hash: str | None,
    state_expires_at: datetime | None,
    used_at: datetime | None,
    initiated_by_user_id: int | None,
    current_user_id: int | None,
    now_utc: datetime,
) -> tuple[bool, str]:
    """Validate single-use, unexpired, session-bound OAuth CSRF state."""
    if not verify_oauth_state_hash(raw_state, stored_hash):
        return False, "INVALID_OAUTH_STATE"
    if used_at is not None:
        return False, "OAUTH_STATE_ALREADY_USED"
    exp = _ensure_utc(state_expires_at)
    now = _ensure_utc(now_utc)
    if exp is None or now is None or exp <= now:
        return False, "OAUTH_STATE_EXPIRED"
    if initiated_by_user_id is None or current_user_id is None or int(initiated_by_user_id) != int(current_user_id):
        return False, "OAUTH_STATE_USER_MISMATCH"
    return True, "OK"


def validate_redirect_uri(uri: str | None, configured_uri: str | None = None) -> tuple[bool, str]:
    """Validate an OAuth redirect URI strictly against allowed schemes and configured value."""
    candidate = (uri or "").strip()
    if not candidate or _HEADER_CONTROL_RE.search(candidate):
        return False, "Redirect URI is missing or contains invalid characters."
    parsed = urlparse(candidate)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc:
        return False, "Redirect URI must be an absolute http(s) URL."
    if parsed.fragment:
        return False, "Redirect URI must not contain a URL fragment."
    if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1"}:
        return False, "Non-local OAuth redirect URIs must use HTTPS."
    if configured_uri is not None:
        expected = (configured_uri or "").strip()
        if not expected or not hmac.compare_digest(candidate, expected):
            return False, "Redirect URI does not match the configured OAuth redirect URI."
    return True, "OK"


def has_incoming_read_scope(scopes: list[str] | tuple[str, ...] | set[str] | None) -> bool:
    """Return True if the explicit read-only Gmail scope is present in granted scopes."""
    normalized = {str(s).strip() for s in (scopes or []) if str(s).strip()}
    return GMAIL_READONLY_SCOPE in normalized


def validate_granted_scopes(
    scopes: list[str] | tuple[str, ...] | set[str] | None,
    *,
    allow_incoming_read: bool = False,
) -> tuple[bool, str]:
    """Require gmail.send and reject broader Gmail scopes.

    ``gmail.readonly`` is rejected by default and permitted ONLY when
    ``allow_incoming_read=True`` (explicit administrator opt-in reconnect).
    """
    normalized = {str(s).strip() for s in (scopes or []) if str(s).strip()}
    if GMAIL_SEND_SCOPE not in normalized:
        return False, "MISSING_GMAIL_SEND_SCOPE"
    disallowed = ALWAYS_FORBIDDEN_GMAIL_SCOPES if allow_incoming_read else FORBIDDEN_GMAIL_SCOPES
    forbidden = normalized.intersection(disallowed)
    if forbidden:
        return False, "DISALLOWED_BROAD_GMAIL_SCOPE"
    return True, "OK"


def validate_safe_app_url(url: str | None) -> str | None:
    """Allow only clean http(s) dashboard links inside email bodies."""
    raw = (url or "").strip()
    if not raw or _HEADER_CONTROL_RE.search(raw):
        return None
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    if parsed.username or parsed.password:
        return None
    return raw.rstrip("/")


def is_valid_email_address(address: str | None) -> bool:
    raw = (address or "").strip()
    if not raw or len(raw) > 254 or _HEADER_CONTROL_RE.search(raw):
        return False
    return bool(_EMAIL_RE.match(raw))


def redact_secrets(text: str | None, max_length: int = 400) -> str:
    """Scrub OAuth tokens, client secrets, and Authorization headers from any error/log string."""
    if not text:
        return ""
    cleaned = str(text)
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_length]


def compute_retry_backoff_seconds(
    attempt_count: int,
    base_seconds: int = 60,
    max_seconds: int = 3600,
) -> int:
    """Bounded exponential backoff for temporary Gmail API failures."""
    attempts = max(int(attempt_count or 1), 1)
    base = max(int(base_seconds), 10)
    cap = max(int(max_seconds), base)
    delay = base * (2 ** min(attempts - 1, 10))
    return int(min(delay, cap))


def classify_gmail_error(
    status_code: int | None,
    error_reason: str | None = "",
    error_message: str | None = "",
) -> str:
    """Classify a Gmail API / OAuth failure into RETRY, OAUTH_REVOKED, or FAILED."""
    reason = (error_reason or "").strip()
    msg_lower = (error_message or "").lower()

    if reason in _REVOKED_REASONS or "invalid_grant" in msg_lower or "token has been expired or revoked" in msg_lower:
        return CLASS_OAUTH_REVOKED
    if status_code == 401:
        return CLASS_OAUTH_REVOKED
    if status_code == 429:
        return CLASS_RETRY
    if status_code is not None and 500 <= int(status_code) <= 599:
        return CLASS_RETRY
    if status_code == 403 and (reason in _RETRYABLE_REASONS or "quota" in msg_lower or "rate limit" in msg_lower):
        return CLASS_RETRY
    if status_code == 403 and ("insufficient" in msg_lower or "permission" in msg_lower):
        return CLASS_OAUTH_REVOKED
    if status_code is None and any(tok in msg_lower for tok in ("timeout", "timed out", "temporar", "connection reset", "unreachable")):
        return CLASS_RETRY
    if status_code in (400, 403, 404):
        return CLASS_FAILED
    return CLASS_FAILED


def evaluate_recipient_eligibility(
    *,
    email_address: str | None,
    email_verified: bool,
    email_verified_at: Any,
    is_active: bool,
    retention_status: str | None,
    is_expired: bool,
    email_notifications_enabled: bool,
    has_asset_access: bool,
    recipient_snapshot: str | None = None,
) -> tuple[bool, str]:
    """Pure eligibility check enforcing verified, active, opted-in, in-scope recipients."""
    if not email_address or not is_valid_email_address(email_address):
        return False, "INVALID_RECIPIENT_EMAIL"
    if (retention_status or "").upper() != "ACTIVE" or is_expired:
        return False, "EXPIRED_CONTACT"
    if not is_active:
        return False, "DISABLED_CONTACT"
    if not (email_verified and email_verified_at is not None):
        return False, "UNVERIFIED_EMAIL"
    if recipient_snapshot is not None and recipient_snapshot.strip().lower() != email_address.strip().lower():
        return False, "RECIPIENT_CHANGED_OR_PENDING_REPLACEMENT"
    if not email_notifications_enabled:
        return False, "EMAIL_NOTIFICATIONS_DISABLED"
    if not has_asset_access:
        return False, "ASSET_ACCESS_DENIED"
    return True, "ELIGIBLE"


def is_reminder_stage_eligible_for_email(
    notification_stage: str | None,
    reference_date_ist: date,
) -> tuple[bool, str]:
    """Prevent replaying stale prior-day OVERDUE_DAILY reminders into outbound email."""
    stage = (notification_stage or "").strip().upper()
    if not stage:
        return False, "MISSING_STAGE"
    if stage.startswith("OVERDUE_DAILY:"):
        date_part = stage.split(":", 1)[1].strip()[:10]
        try:
            stage_date = date.fromisoformat(date_part)
        except ValueError:
            return False, "INVALID_OVERDUE_STAGE_DATE"
        if stage_date < reference_date_ist:
            return False, "STALE_HISTORICAL_OVERDUE_STAGE"
        if stage_date > reference_date_ist:
            return False, "FUTURE_OVERDUE_STAGE"
    return True, "ELIGIBLE"


def does_cycle_match_asset_expiry(
    notification_type: str | None,
    expiry_cycle: str | None,
    domain_expiry_date: date | None,
    ssl_expiry_date: date | None,
) -> bool:
    """Confirm reminder expiry_cycle matches the asset's current verified Domain or SSL date."""
    kind = (notification_type or "").strip().upper()
    cycle = (expiry_cycle or "").strip()
    if kind == "DOMAIN_EXPIRY":
        if domain_expiry_date is None:
            return False
        return cycle == f"DOMAIN:{domain_expiry_date.isoformat()}"
    if kind == "SSL_EXPIRY":
        if ssl_expiry_date is None:
            return False
        return cycle == f"SSL:{ssl_expiry_date.isoformat()}"
    return False


def _compute_days_remaining(expiry_date: date | None, reference_date_ist: date | None) -> int | None:
    if expiry_date is None or reference_date_ist is None:
        return None
    return (expiry_date - reference_date_ist).days


def render_renewal_email(
    *,
    notification_type: str,
    notification_stage: str,
    organisation: str | None,
    hostname: str | None,
    asset_code: str | None,
    expiry_date: date | str | None,
    reference_date_ist: date | None = None,
    app_base_url: str | None = None,
    tz_name: str = DEFAULT_DISPLAY_TIMEZONE,
) -> dict[str, str]:
    """Build concise, safe plain-text and HTML email templates for renewal reminders.

    Never claims a renewal is completed, never leaks secrets or unrelated data,
    and strictly identifies Domain Registration vs SSL Certificate expiry.
    """
    kind = (notification_type or "").strip().upper()
    is_ssl = kind == "SSL_EXPIRY"
    subject_kind = "SSL Certificate" if is_ssl else "Domain Registration"
    stage = (notification_stage or "").strip().upper()

    org_clean = _HEADER_CONTROL_RE.sub(" ", (organisation or "Not recorded")).strip()[:160]
    host_clean = _HEADER_CONTROL_RE.sub(" ", (hostname or asset_code or "Not recorded")).strip()[:200]
    code_clean = _HEADER_CONTROL_RE.sub(" ", (asset_code or "Not recorded")).strip()[:64]

    parsed_exp: date | None = None
    if isinstance(expiry_date, date) and not isinstance(expiry_date, datetime):
        parsed_exp = expiry_date
    elif isinstance(expiry_date, str) and expiry_date.strip():
        try:
            parsed_exp = date.fromisoformat(expiry_date.strip()[:10])
        except ValueError:
            parsed_exp = None

    exp_display = format_date_ist(parsed_exp or expiry_date, tz_name)
    days_left = _compute_days_remaining(parsed_exp, reference_date_ist)

    if stage.startswith("OVERDUE_DAILY") or (days_left is not None and days_left < 0):
        overdue_days = abs(days_left) if days_left is not None else None
        status_label = f"Overdue ({overdue_days} day(s))" if overdue_days is not None else "Overdue"
        subject = f"[OVERDUE] {subject_kind} Expiry — {host_clean}"
        intro = (
            f"This is an automated overdue reminder that the {subject_kind.lower()} "
            f"recorded for {host_clean} has passed its verified expiry date."
        )
        duration_line = f"{overdue_days} day(s) overdue" if overdue_days is not None else "Overdue"
    elif stage == "0D_EXPIRY" or days_left == 0:
        status_label = "Expires Today"
        subject = f"[EXPIRES TODAY] {subject_kind} — {host_clean}"
        intro = (
            f"This is an automated reminder that the {subject_kind.lower()} "
            f"recorded for {host_clean} reaches its verified expiry date today."
        )
        duration_line = "0 days remaining (expires today)"
    else:
        status_label = "Renewal Upcoming"
        day_label = f"{days_left} day(s) remaining" if days_left is not None else stage
        subject = f"[Renewal Reminder] {subject_kind} — {host_clean} ({day_label})"
        intro = (
            f"This is an automated reminder that the {subject_kind.lower()} "
            f"recorded for {host_clean} is approaching its verified expiry date."
        )
        duration_line = day_label

    safe_url = validate_safe_app_url(app_base_url)
    dashboard_path = "/ssl" if is_ssl else "/domains"
    link_url = f"{safe_url}{dashboard_path}" if safe_url else None

    text_lines = [
        intro,
        "",
        f"Notification Type: {subject_kind}",
        f"Status: {status_label}",
        f"Organisation: {org_clean}",
        f"Domain / Hostname: {host_clean}",
        f"Asset ID: {code_clean}",
        f"Verified Expiry Date (IST): {exp_display}",
        f"Duration: {duration_line}",
        f"Reminder Stage: {stage}",
        "",
        "Please verify the renewal status and submit confirmation through the approved workflow before updating records.",
        "Note: This reminder does not confirm or complete a renewal automatically.",
    ]
    if link_url:
        text_lines.extend(["", f"Dashboard: {link_url}"])
    text_body = "\n".join(text_lines)

    esc_intro = html.escape(intro)
    esc_kind = html.escape(subject_kind)
    esc_status = html.escape(status_label)
    esc_org = html.escape(org_clean)
    esc_host = html.escape(host_clean)
    esc_code = html.escape(code_clean)
    esc_exp = html.escape(exp_display)
    esc_dur = html.escape(duration_line)
    esc_stage = html.escape(stage)
    link_html = (
        f'<p style="margin:16px 0 0 0;"><a href="{html.escape(link_url, quote=True)}" '
        'style="color:#0d6efd;text-decoration:none;font-weight:600;">Open Dashboard</a></p>'
        if link_url
        else ""
    )
    html_body = (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#212529;line-height:1.5;max-width:600px;">'
        f'<p style="margin:0 0 12px 0;">{esc_intro}</p>'
        '<table style="border-collapse:collapse;width:100%;font-size:13px;border:1px solid #dee2e6;">'
        f'<tr><th align="left" style="padding:8px;background:#f8f9fa;border-bottom:1px solid #dee2e6;width:40%;">Notification Type</th><td style="padding:8px;border-bottom:1px solid #dee2e6;">{esc_kind}</td></tr>'
        f'<tr><th align="left" style="padding:8px;background:#f8f9fa;border-bottom:1px solid #dee2e6;">Status</th><td style="padding:8px;border-bottom:1px solid #dee2e6;">{esc_status}</td></tr>'
        f'<tr><th align="left" style="padding:8px;background:#f8f9fa;border-bottom:1px solid #dee2e6;">Organisation</th><td style="padding:8px;border-bottom:1px solid #dee2e6;">{esc_org}</td></tr>'
        f'<tr><th align="left" style="padding:8px;background:#f8f9fa;border-bottom:1px solid #dee2e6;">Domain / Hostname</th><td style="padding:8px;border-bottom:1px solid #dee2e6;">{esc_host}</td></tr>'
        f'<tr><th align="left" style="padding:8px;background:#f8f9fa;border-bottom:1px solid #dee2e6;">Asset ID</th><td style="padding:8px;border-bottom:1px solid #dee2e6;">{esc_code}</td></tr>'
        f'<tr><th align="left" style="padding:8px;background:#f8f9fa;border-bottom:1px solid #dee2e6;">Verified Expiry Date (IST)</th><td style="padding:8px;border-bottom:1px solid #dee2e6;">{esc_exp}</td></tr>'
        f'<tr><th align="left" style="padding:8px;background:#f8f9fa;border-bottom:1px solid #dee2e6;">Duration</th><td style="padding:8px;border-bottom:1px solid #dee2e6;">{esc_dur}</td></tr>'
        f'<tr><th align="left" style="padding:8px;background:#f8f9fa;">Reminder Stage</th><td style="padding:8px;">{esc_stage}</td></tr>'
        "</table>"
        '<p style="margin:14px 0 0 0;color:#495057;font-size:12px;">'
        "Please verify renewal status through the approved workflow. This message does not indicate that a renewal has been completed."
        "</p>"
        f"{link_html}"
        "</div>"
    )
    return {"subject": subject[:180], "text_body": text_body, "html_body": html_body}


def build_rfc2822_message(
    *,
    recipient_email: str,
    subject: str,
    text_body: str,
    html_body: str,
    sender_email: str | None = None,
) -> str:
    """Build a header-safe RFC-2822 message and return base64url-encoded raw Gmail payload."""
    if not is_valid_email_address(recipient_email):
        raise ValueError("Invalid recipient email address.")
    if _HEADER_CONTROL_RE.search(subject or ""):
        raise ValueError("Email subject contains disallowed control characters.")
    if sender_email is not None and sender_email.strip():
        if not is_valid_email_address(sender_email):
            raise ValueError("Invalid sender email address.")

    msg = EmailMessage()
    msg["To"] = recipient_email.strip()
    if sender_email and sender_email.strip():
        msg["From"] = sender_email.strip()
    msg["Subject"] = subject.strip()[:180]
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    raw_bytes = msg.as_bytes()
    return base64.urlsafe_b64encode(raw_bytes).decode("ascii")
