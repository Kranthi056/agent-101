"""Pure-stdlib core logic for Browser & Mobile Web Push notifications (Prompt 12).

Zero Flask, SQLAlchemy, cryptography, or pywebpush imports so unit tests run
in any Python 3.11+ environment without third-party packages.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import re
import socket
from datetime import date, datetime, timezone
from typing import Callable
from urllib.parse import unquote, urlparse

# Integration / UI status labels required by Prompt 12 / 12.1
PUSH_CONN_CONNECTED = "CONNECTED"
PUSH_CONN_NOT_CONFIGURED = "NOT_CONFIGURED"
PUSH_CONN_NOT_SUPPORTED = "NOT_SUPPORTED"
PUSH_CONN_PERMISSION_DENIED = "PERMISSION_DENIED"
PUSH_CONN_DISABLED = "DISABLED"
PUSH_CONN_EXPIRED = "EXPIRED"
PUSH_CONN_FAILED = "FAILED"

# Browser notification permission states
PERM_DEFAULT = "DEFAULT"
PERM_GRANTED = "GRANTED"
PERM_DENIED = "DENIED"
VALID_PERMISSION_STATES = frozenset({PERM_DEFAULT, PERM_GRANTED, PERM_DENIED})

# Subscription lifecycle states
SUB_STATUS_ACTIVE = "ACTIVE"
SUB_STATUS_DISABLED = "DISABLED"
SUB_STATUS_EXPIRED = "EXPIRED"
SUB_STATUS_REVOKED = "REVOKED"

# Delivery record states
PUSH_STATUS_PENDING = "PENDING"
PUSH_STATUS_PROCESSING = "PROCESSING"
PUSH_STATUS_SENT = "SENT"
PUSH_STATUS_RETRY = "RETRY"
PUSH_STATUS_FAILED = "FAILED"
PUSH_STATUS_EXPIRED = "EXPIRED"
PUSH_STATUS_BLOCKED = "BLOCKED"
PUSH_STATUS_CANCELLED = "CANCELLED"

ALLOWED_PUSH_RETRY_STATES = frozenset({PUSH_STATUS_FAILED, PUSH_STATUS_RETRY})
VALID_PUSH_NOTIFICATION_TYPES = frozenset(
    {
        "DOMAIN_EXPIRY",
        "SSL_EXPIRY",
        "RENEWAL_APPROVED",
        "WORKBOOK_STATUS",
        "MONITORING_STATUS",
    }
)

# Relative dashboard paths permitted in push notification click navigation
ALLOWED_TARGET_PATH_PREFIXES = (
    "/overview",
    "/assets",
    "/domains",
    "/ssl",
    "/pending",
    "/renewals",
    "/notifications",
    "/workbooks",
    "/settings",
)

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_KEY_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,256}={0,2}$")
_CONTROL_CHAR_RE = re.compile(r"[\r\n\x00-\x1f\x7f]")
_SECRET_PATTERNS = (
    re.compile(r"(p256dh|auth|private_key|vapid_private_key|token|secret)\s*[:=]\s*['\"]?[^\s,'\";]+", re.I),
    re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]+=*", re.I),
    re.compile(r"https://[A-Za-z0-9.-]+/[^\s'\"]{24,}", re.I),
)
_OVERDUE_DAILY_RE = re.compile(r"^OVERDUE_DAILY:(\d{4}-\d{2}-\d{2})$")


def hash_endpoint(endpoint: str) -> str:
    """Return a deterministic SHA-256 hex digest of a normalized push endpoint URL."""
    return hashlib.sha256((endpoint or "").strip().encode("utf-8")).hexdigest()


def is_https_url(url: str | None, *, allow_localhost_http: bool = False) -> bool:
    """Verify URL uses HTTPS (optionally allowing loopback HTTP in local development)."""
    if not url or _CONTROL_CHAR_RE.search(url):
        return False
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if scheme == "https":
        return True
    if allow_localhost_http and scheme == "http" and host in _LOCAL_HOSTS:
        return True
    return False


def validate_vapid_subject(subject: str | None) -> tuple[bool, str | None]:
    """Validate VAPID subject (`mailto:admin@example.com` or `https://...`)."""
    raw = (subject or "").strip()
    if not raw or _CONTROL_CHAR_RE.search(raw):
        return False, "VAPID_SUBJECT is missing or contains invalid characters."
    if raw.lower().startswith("mailto:"):
        addr = raw[7:].strip()
        if "@" not in addr or "." not in addr.split("@")[-1] or " " in addr:
            return False, "VAPID_SUBJECT mailto address is invalid."
        return True, None
    if is_https_url(raw, allow_localhost_http=False):
        return True, None
    return False, "VAPID_SUBJECT must start with 'mailto:' or 'https://'."


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Block any non-global address including IPv4-mapped IPv6, loopback, private, and link-local."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_blocked_ip(ip.ipv4_mapped)
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _is_blocked_ip_literal(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return _is_blocked_ip(ip)


def validate_push_endpoint(endpoint: str | None) -> tuple[bool, str | None]:
    """Strict SSRF-safe validation of a browser Web Push endpoint URL."""
    raw = (endpoint or "").strip()
    if not raw:
        return False, "Push endpoint is required."
    if len(raw) > 2048:
        return False, "Push endpoint URL exceeds maximum length."
    if _CONTROL_CHAR_RE.search(raw) or "\\" in raw or any(ch.isspace() for ch in raw):
        return False, "Push endpoint contains invalid characters."
    parsed = urlparse(raw)
    if (parsed.scheme or "").lower() != "https":
        return False, "Push endpoint must use HTTPS."
    if parsed.username or parsed.password:
        return False, "Push endpoint must not include embedded credentials."
    if parsed.fragment:
        return False, "Push endpoint must not contain a URL fragment."
    try:
        port = parsed.port
    except ValueError:
        return False, "Push endpoint contains an invalid port."
    if port is not None and port != 443:
        return False, "Push endpoint must use standard HTTPS port 443."
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "." not in host or ".." in host or "@" in host or " " in host:
        return False, "Push endpoint host is invalid."
    if host in _LOCAL_HOSTS or host.endswith(".local") or host.endswith(".internal"):
        return False, "Push endpoint host is not allowed."
    if _is_blocked_ip_literal(host):
        return False, "Push endpoint IP range is not allowed."
    return True, None


def resolve_and_validate_push_endpoint(
    endpoint: str | None,
    *,
    resolver: Callable[..., list] | None = None,
) -> tuple[bool, list[str], str | None]:
    """Validate push endpoint syntax AND verify every DNS-resolved IP is globally routable.

    Used immediately before outbound delivery to reject private/internal DNS records
    and mixed DNS rebinding answers.
    """
    ok, err = validate_push_endpoint(endpoint)
    if not ok:
        return False, [], err
    parsed = urlparse((endpoint or "").strip())
    host = (parsed.hostname or "").strip().lower().rstrip(".")

    # If hostname itself is a public IP literal, validate directly without DNS lookup
    try:
        literal_ip = ipaddress.ip_address(host.strip("[]"))
        if _is_blocked_ip(literal_ip):
            return False, [], "Push endpoint IP range is not allowed."
        return True, [str(literal_ip)], None
    except ValueError:
        pass

    dns_fn = resolver or socket.getaddrinfo
    try:
        infos = dns_fn(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        return False, [], f"Push endpoint DNS resolution failed: {redact_push_secrets(str(exc), max_len=120)}"
    if not infos:
        return False, [], "Push endpoint resolved to no IP addresses."

    validated_ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4] if len(info) > 4 else None
        raw_ip = sockaddr[0] if sockaddr else None
        if not raw_ip:
            continue
        try:
            ip_obj = ipaddress.ip_address(str(raw_ip).split("%", 1)[0])
        except ValueError:
            return False, [], "Push endpoint resolved to a malformed IP address."
        if _is_blocked_ip(ip_obj):
            return False, [], "Push endpoint resolved to a prohibited non-public IP address."
        ip_str = str(ip_obj)
        if ip_str not in seen:
            seen.add(ip_str)
            validated_ips.append(ip_str)

    if not validated_ips:
        return False, [], "Push endpoint resolved to no usable IP addresses."
    return True, validated_ips, None


def validate_base64url_key(value: str | None, *, min_bytes: int, max_bytes: int) -> bool:
    """Validate base64url-encoded Web Push key (`p256dh` or `auth`)."""
    raw = (value or "").strip()
    if not raw or not _KEY_TOKEN_RE.match(raw):
        return False
    padded = raw + "=" * ((4 - len(raw) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception:
        return False
    return min_bytes <= len(decoded) <= max_bytes


def validate_subscription_payload(payload: object) -> tuple[dict | None, str | None]:
    """Strictly validate a browser PushSubscription JSON payload.

    Rejects unexpected fields, arbitrary ownership overrides (`user_id`, `contact_id`),
    non-HTTPS endpoints, SSRF hosts, and malformed encryption keys.
    """
    if not isinstance(payload, dict):
        return None, "Request body must be a valid JSON object."
    allowed = {
        "endpoint",
        "keys",
        "expirationTime",
        "device_label",
        "browser_name",
        "platform_label",
        "permission_state",
        "is_enabled",
    }
    extra = sorted(k for k in payload.keys() if k not in allowed)
    if extra:
        return None, f"Unexpected or protected field(s) rejected: {', '.join(extra)}."

    endpoint = str(payload.get("endpoint") or "").strip()
    ok, err = validate_push_endpoint(endpoint)
    if not ok:
        return None, err

    keys = payload.get("keys")
    if not isinstance(keys, dict):
        return None, "Subscription keys object is required."
    extra_keys = sorted(k for k in keys.keys() if k not in {"p256dh", "auth"})
    if extra_keys:
        return None, f"Unexpected subscription key field(s): {', '.join(extra_keys)}."

    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    if not validate_base64url_key(p256dh, min_bytes=60, max_bytes=70):
        return None, "Invalid push subscription p256dh key."
    if not validate_base64url_key(auth, min_bytes=12, max_bytes=24):
        return None, "Invalid push subscription auth secret."

    expiration_dt: datetime | None = None
    exp_raw = payload.get("expirationTime")
    if exp_raw is not None:
        if isinstance(exp_raw, bool) or not isinstance(exp_raw, (int, float)):
            return None, "expirationTime must be a numeric epoch millisecond timestamp or null."
        if exp_raw < 0 or exp_raw > 4_102_444_800_000:
            return None, "expirationTime is out of supported range."
        expiration_dt = datetime.fromtimestamp(exp_raw / 1000.0, tz=timezone.utc)

    perm_state = str(payload.get("permission_state") or PERM_GRANTED).strip().upper()
    if perm_state not in VALID_PERMISSION_STATES:
        return None, "Invalid permission_state value."

    is_enabled = payload.get("is_enabled", True)
    if not isinstance(is_enabled, bool):
        return None, "is_enabled must be a boolean."

    device_label = sanitize_display_label(payload.get("device_label"), default="Browser Device", max_len=120)
    browser_name = sanitize_display_label(payload.get("browser_name"), default="Unknown Browser", max_len=64)
    platform_label = sanitize_display_label(payload.get("platform_label"), default="Unknown Platform", max_len=64)

    return {
        "endpoint": endpoint,
        "endpoint_hash": hash_endpoint(endpoint),
        "p256dh": p256dh,
        "auth": auth,
        "expiration_dt": expiration_dt,
        "device_label": device_label,
        "browser_name": browser_name,
        "platform_label": platform_label,
        "permission_state": perm_state,
        "is_enabled": is_enabled,
    }, None


def sanitize_display_label(value: object, *, default: str, max_len: int) -> str:
    if value is None:
        return default
    cleaned = _CONTROL_CHAR_RE.sub(" ", str(value)).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:max_len] if cleaned else default


def validate_safe_relative_url(target_url: str | None) -> str:
    """Restrict push click targets strictly to approved internal relative dashboard paths."""
    raw = (target_url or "").strip()
    if not raw or not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return "/notifications"
    if _CONTROL_CHAR_RE.search(raw):
        return "/notifications"
    decoded_lower = unquote(raw).lower()
    if decoded_lower.startswith("//") or "\\" in decoded_lower:
        return "/notifications"
    parsed = urlparse(raw)
    if parsed.scheme or parsed.netloc or parsed.username or parsed.password:
        return "/notifications"
    path = parsed.path or "/notifications"
    if "@" in path or ".." in path.split("/"):
        return "/notifications"
    if not any(path == p or path.startswith(p + "/") for p in ALLOWED_TARGET_PATH_PREFIXES):
        return "/notifications"
    if len(parsed.query) > 512:
        return path
    return f"{path}?{parsed.query}" if parsed.query else path


def redact_push_secrets(text: str | None, *, max_len: int = 450) -> str:
    """Strip subscription keys, bearer tokens, and raw push endpoint paths before logging/saving."""
    raw = _CONTROL_CHAR_RE.sub(" ", str(text or "")).strip()
    if not raw:
        return ""
    redacted = raw
    for pattern in _SECRET_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    return redacted[:max_len]


def compute_push_retry_backoff_seconds(
    attempt_count: int,
    *,
    base_seconds: int = 60,
    max_seconds: int = 3600,
) -> int:
    """Deterministic exponential backoff capped at `max_seconds`."""
    exp = max(0, int(attempt_count) - 1)
    delay = int(base_seconds) * (2 ** min(exp, 10))
    return min(max(delay, int(base_seconds)), int(max_seconds))


def classify_push_error(
    status_code: int | None,
    error_message: str | None = None,
    *,
    attempt_count: int = 1,
    max_attempts: int = 4,
) -> dict:
    """Classify Web Push HTTP/network outcomes into terminal, expired, or retryable states."""
    summary = redact_push_secrets(error_message or f"Push provider returned status {status_code}.")
    if status_code in (404, 410):
        return {
            "delivery_status": PUSH_STATUS_EXPIRED,
            "expire_subscription": True,
            "error_code": f"HTTP_{status_code}_SUBSCRIPTION_EXPIRED",
            "error_summary": summary or "Push subscription is no longer valid or has expired.",
            "retryable": False,
        }
    if status_code in (401, 403):
        return {
            "delivery_status": PUSH_STATUS_FAILED,
            "expire_subscription": False,
            "error_code": f"HTTP_{status_code}_VAPID_REJECTED",
            "error_summary": summary or "Push service rejected VAPID authentication.",
            "retryable": False,
        }
    if status_code in (301, 302, 303, 307, 308):
        return {
            "delivery_status": PUSH_STATUS_FAILED,
            "expire_subscription": False,
            "error_code": f"HTTP_{status_code}_REDIRECT_BLOCKED",
            "error_summary": "Push endpoint redirect blocked for SSRF protection.",
            "retryable": False,
        }
    if status_code == 413:
        return {
            "delivery_status": PUSH_STATUS_FAILED,
            "expire_subscription": False,
            "error_code": "HTTP_413_PAYLOAD_TOO_LARGE",
            "error_summary": summary or "Push payload exceeded provider size limit.",
            "retryable": False,
        }
    if status_code in (429, 500, 502, 503, 504) or status_code is None:
        can_retry = int(attempt_count) < int(max_attempts)
        return {
            "delivery_status": PUSH_STATUS_RETRY if can_retry else PUSH_STATUS_FAILED,
            "expire_subscription": False,
            "error_code": f"HTTP_{status_code}" if status_code is not None else "NETWORK_OR_TIMEOUT",
            "error_summary": summary or "Transient push delivery failure.",
            "retryable": can_retry,
        }
    return {
        "delivery_status": PUSH_STATUS_FAILED,
        "expire_subscription": False,
        "error_code": f"HTTP_{status_code}_REJECTED",
        "error_summary": summary or "Push delivery rejected by provider.",
        "retryable": False,
    }


def is_push_stage_eligible(notification_stage: str | None, reference_date_ist: date | None) -> bool:
    """Prevent stale prior-day `OVERDUE_DAILY:YYYY-MM-DD` reminders from replaying."""
    stage = (notification_stage or "").strip().upper()
    if not stage:
        return False
    match = _OVERDUE_DAILY_RE.match(stage)
    if match and reference_date_ist is not None:
        return match.group(1) == reference_date_ist.isoformat()
    return True


def does_push_cycle_match_asset(
    expiry_cycle: str | None,
    notification_type: str | None,
    live_domain_expiry: date | None,
    live_ssl_expiry: date | None,
) -> bool:
    """Ensure queued Domain/SSL expiry pushes match the asset's current live verified expiry."""
    ntype = (notification_type or "").strip().upper()
    cycle = (expiry_cycle or "").strip().upper()
    if ntype not in {"DOMAIN_EXPIRY", "SSL_EXPIRY"}:
        return True
    prefix = "DOMAIN:" if ntype == "DOMAIN_EXPIRY" else "SSL:"
    live_date = live_domain_expiry if ntype == "DOMAIN_EXPIRY" else live_ssl_expiry
    if live_date is None:
        return False
    return cycle == f"{prefix}{live_date.isoformat()}"


def evaluate_push_recipient_eligibility(
    *,
    subscription_status: str,
    subscription_enabled: bool,
    permission_state: str,
    subscription_expired: bool,
    owner_active: bool,
    owner_not_expired: bool,
    contact_verified: bool | None = None,
    contact_opted_in: bool | None = None,
    asset_allowed: bool = True,
) -> tuple[bool, str | None]:
    """Central eligibility decision enforced both at enqueue and again before send."""
    if not owner_not_expired:
        return False, "OWNER_EXPIRED"
    if not owner_active:
        return False, "OWNER_DISABLED"
    if contact_verified is False:
        return False, "CONTACT_UNVERIFIED"
    if contact_opted_in is False:
        return False, "CONTACT_OPTED_OUT"
    if subscription_expired or subscription_status == SUB_STATUS_EXPIRED:
        return False, "SUBSCRIPTION_EXPIRED"
    if subscription_status != SUB_STATUS_ACTIVE:
        return False, f"SUBSCRIPTION_{subscription_status}"
    if not subscription_enabled:
        return False, "SUBSCRIPTION_DISABLED"
    if permission_state != PERM_GRANTED:
        return False, f"PERMISSION_{permission_state}"
    if not asset_allowed:
        return False, "ASSET_SCOPE_DENIED"
    return True, None


def render_push_payload(
    *,
    notification_type: str,
    notification_stage: str,
    hostname: str | None = None,
    asset_code: str | None = None,
    expiry_date_iso: str | None = None,
    custom_title: str | None = None,
    custom_body: str | None = None,
    target_url: str | None = None,
    tag_seed: str | None = None,
) -> dict:
    """Build a safe, concise Web Push notification payload with zero secrets."""
    ntype = (notification_type or "").strip().upper()
    stage = (notification_stage or "").strip().upper()
    host = sanitize_display_label(hostname or asset_code, default="Website Asset", max_len=100)
    is_overdue = stage.startswith("OVERDUE_DAILY:")
    is_day_zero = stage == "0D"

    if custom_title and custom_body:
        title = sanitize_display_label(custom_title, default="Renewal Alert", max_len=120)
        body = sanitize_display_label(custom_body, default="Review your authorised dashboard.", max_len=240)
        default_url = "/notifications"
    elif ntype == "DOMAIN_EXPIRY":
        if is_overdue:
            title = f"Overdue Domain Renewal: {host}"
            body = f"Domain expiry ({expiry_date_iso or 'overdue'}) requires immediate renewal action."
        elif is_day_zero:
            title = f"Domain Expires Today: {host}"
            body = f"Domain expires today ({expiry_date_iso or 'today'}). Review renewal status."
        else:
            title = f"Domain Expiry Reminder ({stage}): {host}"
            body = f"Domain expires on {expiry_date_iso or 'soon'}. Check Domain Records."
        default_url = "/domains"
    elif ntype == "SSL_EXPIRY":
        if is_overdue:
            title = f"Overdue SSL Certificate: {host}"
            body = f"SSL certificate ({expiry_date_iso or 'overdue'}) requires urgent attention."
        elif is_day_zero:
            title = f"SSL Expires Today: {host}"
            body = f"SSL certificate expires today ({expiry_date_iso or 'today'}). Check SSL Monitoring."
        else:
            title = f"SSL Expiry Reminder ({stage}): {host}"
            body = f"SSL certificate expires on {expiry_date_iso or 'soon'}. Check SSL Monitoring."
        default_url = "/ssl"
    elif ntype == "RENEWAL_APPROVED":
        title = f"Renewal Approved: {host}"
        body = f"Verified renewal update recorded ({expiry_date_iso or 'updated'})."
        default_url = "/renewals"
    elif ntype == "WORKBOOK_STATUS":
        title = "Workbook Status Updated"
        body = sanitize_display_label(custom_body, default="Review active workbook status.", max_len=240)
        default_url = "/workbooks"
    elif ntype == "MONITORING_STATUS":
        title = "Monitoring Status Update"
        body = sanitize_display_label(custom_body, default="Review latest monitoring run results.", max_len=240)
        default_url = "/overview"
    else:
        title = "Renewal Intelligence Alert"
        body = f"An authorised alert was recorded for {host}."
        default_url = "/notifications"

    safe_url = validate_safe_relative_url(target_url or default_url)
    raw_tag = tag_seed or f"{ntype}:{asset_code or host}:{stage}"
    safe_tag = re.sub(r"[^A-Za-z0-9:._-]", "_", raw_tag)[:64]

    return {
        "title": title,
        "body": body,
        "url": safe_url,
        "tag": safe_tag,
        "notification_type": ntype or "SYSTEM",
        "notification_stage": stage or "EVENT",
    }
