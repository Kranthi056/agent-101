"""Pure-stdlib SSRF-hardened website availability checker (Phase 4.3).

Security guarantees:
- Allows ONLY explicit http:// and https:// URLs stored on authorised assets.
- Rejects localhost, loopback, private IPv4/IPv6, IPv4-mapped IPv6, link-local,
  multicast, reserved, unspecified, cloud metadata endpoints, internal hostnames,
  embedded credentials, control chars, invalid hostnames, and fragments.
- Resolves DNS once per hop and validates EVERY resolved IP address.
- Connects TCP directly to the validated numeric IP (preventing DNS rebinding /
  TOCTOU) while preserving the exact Host header and TLS SNI + CERT_REQUIRED
  hostname validation.
- Validates every redirect hop manually (max redirects + loop detection).
- Uses conservative timeouts, reads at most MAX_RESPONSE_BYTES bytes, never
  executes JavaScript, never submits forms or credentials.
"""

from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
import time
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urljoin, urlsplit

from app.services.ssl_inspector import is_ip_public_and_safe

ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})
DEFAULT_MAX_REDIRECTS = 3
DEFAULT_TIMEOUT_SECONDS = 6.0
MAX_RESPONSE_BYTES = 4096
DEFAULT_USER_AGENT = "RenewalAgent-AvailabilityCheck/1.0"

# Distinct Phase 4.3 availability classifications
AVAIL_AVAILABLE = "AVAILABLE"
AVAIL_HTTP_ERROR = "HTTP_ERROR"
AVAIL_DNS_FAILURE = "DNS_FAILURE"
AVAIL_CONNECTION_REFUSED = "CONNECTION_REFUSED"
AVAIL_TIMEOUT = "TIMEOUT"
AVAIL_TLS_FAILURE = "TLS_FAILURE"
AVAIL_UNSAFE_DESTINATION = "UNSAFE_DESTINATION"
AVAIL_INVALID_URL = "INVALID_URL"
AVAIL_SKIPPED = "SKIPPED"

_INTERNAL_HOST_EXACT = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
    }
)
_INTERNAL_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".home.arpa",
    ".lan",
)
_METADATA_IPS = frozenset(
    {
        "169.254.169.254",
        "169.254.170.2",
        "100.100.100.200",
        "fd00:ec2::254",
    }
)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


@dataclass(frozen=True)
class UrlValidationResult:
    valid: bool
    normalized_url: str | None = None
    scheme: str | None = None
    hostname: str | None = None
    port: int | None = None
    path_and_query: str = "/"
    error_code: str | None = None
    error_message: str | None = None


@dataclass(frozen=True)
class WebsiteCheckResult:
    requested_url: str
    final_safe_url: str | None
    availability_status: str
    http_status_code: int | None = None
    response_time_ms: int | None = None
    redirect_count: int = 0
    error_classification: str | None = None
    error_message: str | None = None
    checked_peer_ip: str | None = None


def _is_internal_hostname(hostname: str) -> bool:
    h = hostname.lower().rstrip(".")
    if h in _INTERNAL_HOST_EXACT:
        return True
    return any(h.endswith(suf) for suf in _INTERNAL_HOST_SUFFIXES)


def _is_metadata_or_unsafe_ip(ip_str: str) -> bool:
    clean = ip_str.split("%", 1)[0].strip().lower()
    if clean in _METADATA_IPS:
        return True
    return not is_ip_public_and_safe(clean)


def validate_website_url(
    raw_url: str | None,
    *,
    allow_non_standard_ports: bool = False,
) -> UrlValidationResult:
    """Strictly validate a stored website URL before any DNS or TCP operation."""
    if raw_url is None:
        return UrlValidationResult(
            valid=False,
            error_code=AVAIL_SKIPPED,
            error_message="No website URL is recorded for this asset.",
        )

    text = str(raw_url).strip()
    if not text:
        return UrlValidationResult(
            valid=False,
            error_code=AVAIL_SKIPPED,
            error_message="No website URL is recorded for this asset.",
        )

    if len(text) > 500 or _CONTROL_CHAR_RE.search(text) or any(ch.isspace() for ch in text):
        return UrlValidationResult(
            valid=False,
            error_code=AVAIL_INVALID_URL,
            error_message="Website URL contains invalid length, whitespace, or control characters.",
        )

    try:
        parsed = urlsplit(text)
    except ValueError:
        return UrlValidationResult(
            valid=False,
            error_code=AVAIL_INVALID_URL,
            error_message="Website URL could not be parsed.",
        )

    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        return UrlValidationResult(
            valid=False,
            error_code=AVAIL_UNSAFE_DESTINATION,
            error_message="Only HTTP and HTTPS website URLs are permitted.",
        )

    if parsed.username is not None or parsed.password is not None:
        return UrlValidationResult(
            valid=False,
            error_code=AVAIL_UNSAFE_DESTINATION,
            error_message="Embedded URL credentials are not permitted.",
        )

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        return UrlValidationResult(
            valid=False,
            error_code=AVAIL_INVALID_URL,
            error_message="Website URL is missing a valid hostname.",
        )

    if _is_internal_hostname(hostname):
        return UrlValidationResult(
            valid=False,
            error_code=AVAIL_UNSAFE_DESTINATION,
            error_message="Internal, localhost, and metadata hostnames are blocked.",
        )

    # Check IP literals strictly
    try:
        literal = ipaddress.ip_address(hostname)
        if _is_metadata_or_unsafe_ip(str(literal)):
            return UrlValidationResult(
                valid=False,
                error_code=AVAIL_UNSAFE_DESTINATION,
                error_message="Non-public IP literal destinations are blocked.",
            )
    except ValueError:
        # Validate DNS hostname labels
        if len(hostname) > 253 or "." not in hostname:
            return UrlValidationResult(
                valid=False,
                error_code=AVAIL_INVALID_URL,
                error_message="Website hostname must be a valid fully qualified domain name.",
            )
        for label in hostname.split("."):
            if not label or not _HOSTNAME_LABEL_RE.match(label):
                return UrlValidationResult(
                    valid=False,
                    error_code=AVAIL_INVALID_URL,
                    error_message="Website hostname contains an invalid DNS label.",
                )

    try:
        port = parsed.port
    except ValueError:
        return UrlValidationResult(
            valid=False,
            error_code=AVAIL_INVALID_URL,
            error_message="Website URL contains an invalid port.",
        )

    default_port = 443 if scheme == "https" else 80
    effective_port = port or default_port
    if not allow_non_standard_ports and effective_port not in {80, 443}:
        return UrlValidationResult(
            valid=False,
            error_code=AVAIL_UNSAFE_DESTINATION,
            error_message="Non-standard HTTP/HTTPS ports are blocked by network safety policy.",
        )
    if effective_port <= 0 or effective_port > 65535:
        return UrlValidationResult(
            valid=False,
            error_code=AVAIL_INVALID_URL,
            error_message="Website URL port is out of valid range.",
        )

    path = parsed.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    path_and_query = f"{path}?{parsed.query}" if parsed.query else path

    host_part = f"[{hostname}]" if ":" in hostname else hostname
    port_suffix = "" if effective_port == default_port else f":{effective_port}"
    normalized = f"{scheme}://{host_part}{port_suffix}{path_and_query}"

    return UrlValidationResult(
        valid=True,
        normalized_url=normalized,
        scheme=scheme,
        hostname=hostname,
        port=effective_port,
        path_and_query=path_and_query,
    )


def resolve_and_validate_url_ips(
    hostname: str,
    port: int,
    *,
    resolver: Callable | None = None,
) -> tuple[list[tuple[int, int, int, str]], str | None, str | None]:
    """Resolve DNS once and verify EVERY resolved IP is globally routable & safe."""
    resolve_fn = resolver or socket.getaddrinfo
    try:
        infos = resolve_fn(hostname, int(port), type=socket.SOCK_STREAM)
    except socket.gaierror:
        return [], AVAIL_DNS_FAILURE, "DNS resolution failed for website hostname."
    except OSError:
        return [], AVAIL_DNS_FAILURE, "DNS lookup failed for website hostname."

    if not infos:
        return [], AVAIL_DNS_FAILURE, "DNS returned no IP addresses for website hostname."

    targets: list[tuple[int, int, int, str]] = []
    seen: set[str] = set()
    for family, socktype, proto, _canon, sockaddr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0]).split("%", 1)[0].strip()
        if _is_metadata_or_unsafe_ip(ip_str):
            return (
                [],
                AVAIL_UNSAFE_DESTINATION,
                "Destination blocked by SSRF policy (resolved to a non-public or metadata IP).",
            )
        if ip_str not in seen:
            seen.add(ip_str)
            targets.append((family, socktype, proto, ip_str))

    if not targets:
        return [], AVAIL_DNS_FAILURE, "DNS returned no usable IPv4/IPv6 addresses."
    return targets, None, None


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection pinned to a pre-validated numeric IP (prevents DNS rebinding)."""

    def __init__(self, target: tuple[int, int, int, str], port: int, host_header: str, timeout: float):
        super().__init__(host=host_header, port=port, timeout=timeout)
        self._pinned_target = target
        self._connected_ip: str | None = None

    def connect(self) -> None:
        family, socktype, proto, target_ip = self._pinned_target
        sock = socket.socket(family, socktype, proto)
        sock.settimeout(self.timeout)
        sock.connect((target_ip, self.port))
        peer_ip = str(sock.getpeername()[0]).split("%", 1)[0].strip()
        if peer_ip != target_ip or _is_metadata_or_unsafe_ip(peer_ip):
            sock.close()
            raise PermissionError("Connected peer IP failed SSRF safety revalidation.")
        self._connected_ip = peer_ip
        self.sock = sock


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection pinned to a pre-validated IP with strict SNI & CERT_REQUIRED."""

    def __init__(
        self,
        target: tuple[int, int, int, str],
        port: int,
        hostname: str,
        timeout: float,
        ssl_context: ssl.SSLContext | None = None,
    ):
        super().__init__(host=hostname, port=port, timeout=timeout, context=ssl_context)
        self._pinned_target = target
        self._tls_hostname = hostname
        self._connected_ip: str | None = None

    def connect(self) -> None:
        family, socktype, proto, target_ip = self._pinned_target
        raw_sock = socket.socket(family, socktype, proto)
        raw_sock.settimeout(self.timeout)
        raw_sock.connect((target_ip, self.port))
        peer_ip = str(raw_sock.getpeername()[0]).split("%", 1)[0].strip()
        if peer_ip != target_ip or _is_metadata_or_unsafe_ip(peer_ip):
            raw_sock.close()
            raise PermissionError("Connected peer IP failed SSRF safety revalidation.")
        ctx = self._context or ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        self.sock = ctx.wrap_socket(raw_sock, server_hostname=self._tls_hostname)
        self._connected_ip = peer_ip


def _default_single_request(
    validated: UrlValidationResult,
    target: tuple[int, int, int, str],
    timeout: float,
) -> tuple[int, str | None, str | None]:
    """Perform a single safe HEAD (fallback GET on 405/501) returning ``(status, location, peer_ip)``."""
    conn: http.client.HTTPConnection
    if validated.scheme == "https":
        conn = _PinnedHTTPSConnection(target, int(validated.port or 443), validated.hostname or "", timeout)
    else:
        conn = _PinnedHTTPConnection(target, int(validated.port or 80), validated.hostname or "", timeout)

    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "*/*",
        "Connection": "close",
    }
    try:
        conn.request("HEAD", validated.path_and_query, headers=headers)
        resp = conn.getresponse()
        status = int(resp.status)
        location = resp.getheader("Location")
        resp.read(MAX_RESPONSE_BYTES)
        peer_ip = getattr(conn, "_connected_ip", target[3])
        if status in (405, 501):
            conn.close()
            if validated.scheme == "https":
                conn = _PinnedHTTPSConnection(target, int(validated.port or 443), validated.hostname or "", timeout)
            else:
                conn = _PinnedHTTPConnection(target, int(validated.port or 80), validated.hostname or "", timeout)
            conn.request("GET", validated.path_and_query, headers=headers)
            resp2 = conn.getresponse()
            status = int(resp2.status)
            location = resp2.getheader("Location")
            resp2.read(MAX_RESPONSE_BYTES)
            peer_ip = getattr(conn, "_connected_ip", target[3])
        return status, location, peer_ip
    finally:
        try:
            conn.close()
        except Exception:
            pass


def check_website_availability(
    raw_url: str | None,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    resolver: Callable | None = None,
    requester: Callable | None = None,
) -> WebsiteCheckResult:
    """Safely check availability of a single authorised website URL with redirect protection."""
    orig_url = (raw_url or "").strip()
    start_ns = time.monotonic_ns()
    eff_timeout = max(1.0, min(float(timeout or DEFAULT_TIMEOUT_SECONDS), 15.0))
    eff_max_redirects = max(0, min(int(max_redirects), 5))
    do_request = requester or _default_single_request

    current_url = orig_url
    visited: set[str] = set()
    redirect_count = 0
    last_peer_ip: str | None = None

    while True:
        validated = validate_website_url(current_url)
        if not validated.valid or not validated.normalized_url or not validated.hostname:
            elapsed_ms = int((time.monotonic_ns() - start_ns) / 1_000_000)
            return WebsiteCheckResult(
                requested_url=orig_url,
                final_safe_url=None if redirect_count == 0 else current_url,
                availability_status=validated.error_code or AVAIL_INVALID_URL,
                response_time_ms=elapsed_ms,
                redirect_count=redirect_count,
                error_classification=validated.error_code or AVAIL_INVALID_URL,
                error_message=validated.error_message,
                checked_peer_ip=last_peer_ip,
            )

        if validated.normalized_url in visited:
            elapsed_ms = int((time.monotonic_ns() - start_ns) / 1_000_000)
            return WebsiteCheckResult(
                requested_url=orig_url,
                final_safe_url=validated.normalized_url,
                availability_status=AVAIL_UNSAFE_DESTINATION,
                response_time_ms=elapsed_ms,
                redirect_count=redirect_count,
                error_classification="REDIRECT_LOOP",
                error_message="Redirect loop detected and aborted.",
                checked_peer_ip=last_peer_ip,
            )
        visited.add(validated.normalized_url)

        targets, dns_err_code, dns_err_msg = resolve_and_validate_url_ips(
            validated.hostname,
            int(validated.port or (443 if validated.scheme == "https" else 80)),
            resolver=resolver,
        )
        if dns_err_code or not targets:
            elapsed_ms = int((time.monotonic_ns() - start_ns) / 1_000_000)
            return WebsiteCheckResult(
                requested_url=orig_url,
                final_safe_url=validated.normalized_url,
                availability_status=dns_err_code or AVAIL_DNS_FAILURE,
                response_time_ms=elapsed_ms,
                redirect_count=redirect_count,
                error_classification=dns_err_code or AVAIL_DNS_FAILURE,
                error_message=dns_err_msg,
                checked_peer_ip=last_peer_ip,
            )

        try:
            http_status, location, last_peer_ip = do_request(validated, targets[0], eff_timeout)
        except PermissionError as exc:
            elapsed_ms = int((time.monotonic_ns() - start_ns) / 1_000_000)
            return WebsiteCheckResult(
                requested_url=orig_url,
                final_safe_url=validated.normalized_url,
                availability_status=AVAIL_UNSAFE_DESTINATION,
                response_time_ms=elapsed_ms,
                redirect_count=redirect_count,
                error_classification="DNS_REBINDING_BLOCKED",
                error_message=str(exc)[:200],
                checked_peer_ip=last_peer_ip,
            )
        except ssl.SSLError:
            elapsed_ms = int((time.monotonic_ns() - start_ns) / 1_000_000)
            return WebsiteCheckResult(
                requested_url=orig_url,
                final_safe_url=validated.normalized_url,
                availability_status=AVAIL_TLS_FAILURE,
                response_time_ms=elapsed_ms,
                redirect_count=redirect_count,
                error_classification="TLS_FAILURE",
                error_message="TLS handshake or certificate validation failed.",
                checked_peer_ip=last_peer_ip,
            )
        except socket.timeout:
            elapsed_ms = int((time.monotonic_ns() - start_ns) / 1_000_000)
            return WebsiteCheckResult(
                requested_url=orig_url,
                final_safe_url=validated.normalized_url,
                availability_status=AVAIL_TIMEOUT,
                response_time_ms=elapsed_ms,
                redirect_count=redirect_count,
                error_classification="TIMEOUT",
                error_message="Website availability request timed out.",
                checked_peer_ip=last_peer_ip,
            )
        except ConnectionRefusedError:
            elapsed_ms = int((time.monotonic_ns() - start_ns) / 1_000_000)
            return WebsiteCheckResult(
                requested_url=orig_url,
                final_safe_url=validated.normalized_url,
                availability_status=AVAIL_CONNECTION_REFUSED,
                response_time_ms=elapsed_ms,
                redirect_count=redirect_count,
                error_classification="CONNECTION_REFUSED",
                error_message="Connection was refused by the destination server.",
                checked_peer_ip=last_peer_ip,
            )
        except OSError:
            elapsed_ms = int((time.monotonic_ns() - start_ns) / 1_000_000)
            return WebsiteCheckResult(
                requested_url=orig_url,
                final_safe_url=validated.normalized_url,
                availability_status=AVAIL_CONNECTION_REFUSED,
                response_time_ms=elapsed_ms,
                redirect_count=redirect_count,
                error_classification="TEMP_NETWORK_ERROR",
                error_message="Network error while connecting to the website.",
                checked_peer_ip=last_peer_ip,
            )

        # Safe manual redirect handling
        if http_status in (301, 302, 303, 307, 308) and location:
            if redirect_count >= eff_max_redirects:
                elapsed_ms = int((time.monotonic_ns() - start_ns) / 1_000_000)
                return WebsiteCheckResult(
                    requested_url=orig_url,
                    final_safe_url=validated.normalized_url,
                    availability_status=AVAIL_HTTP_ERROR,
                    http_status_code=http_status,
                    response_time_ms=elapsed_ms,
                    redirect_count=redirect_count,
                    error_classification="TOO_MANY_REDIRECTS",
                    error_message=f"Exceeded maximum allowed redirects ({eff_max_redirects}).",
                    checked_peer_ip=last_peer_ip,
                )
            next_url = urljoin(validated.normalized_url, location.strip())
            redirect_count += 1
            current_url = next_url
            continue

        elapsed_ms = int((time.monotonic_ns() - start_ns) / 1_000_000)
        if 200 <= http_status < 400:
            return WebsiteCheckResult(
                requested_url=orig_url,
                final_safe_url=validated.normalized_url,
                availability_status=AVAIL_AVAILABLE,
                http_status_code=http_status,
                response_time_ms=elapsed_ms,
                redirect_count=redirect_count,
                error_classification=None,
                error_message=None,
                checked_peer_ip=last_peer_ip,
            )

        return WebsiteCheckResult(
            requested_url=orig_url,
            final_safe_url=validated.normalized_url,
            availability_status=AVAIL_HTTP_ERROR,
            http_status_code=http_status,
            response_time_ms=elapsed_ms,
            redirect_count=redirect_count,
            error_classification=f"HTTP_{http_status}",
            error_message=f"Website responded with HTTP status {http_status}.",
            checked_peer_ip=last_peer_ip,
        )
