"""Restricted exact-hostname SSL/TLS certificate inspector (Python stdlib only).

Safety guarantees:
- Accepts only exact RFC 1035/1123 DNS hostnames (rejects URLs, paths, query strings,
  embedded credentials, arbitrary ports, whitespace, control characters, and IP literals).
- Resolves DNS once and validates EVERY resulting IP address before connecting.
- Blocks loopback, private, link-local, multicast, reserved, unspecified, and any
  non-global address (including IPv4-mapped IPv6 addresses) unless an explicit,
  separately approved internal-target configuration permits the exact hostname.
- Connects TCP directly to the validated numeric IP (preventing DNS rebinding / TOCTOU)
  while passing the exact hostname for TLS SNI and certificate hostname verification.
- Never follows HTTP redirects, never sends HTTP requests, and never retrieves page
  content, cookies, private keys, or credentials.
- Never silently treats a failed TLS connection as an expired certificate.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import os
import re
import socket
import ssl
import tempfile
from dataclasses import dataclass, field
from typing import Callable
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
UTC = dt.timezone.utc

DEFAULT_TLS_PORT = 443
DEFAULT_TIMEOUT_SECONDS = 5.0
DEFAULT_EXPIRING_THRESHOLD_DAYS = 15

# Canonical inspection outcome codes
OUTCOME_VALID = "VALID"
OUTCOME_EXPIRING = "EXPIRING"
OUTCOME_EXPIRED = "EXPIRED"
OUTCOME_HOSTNAME_MISMATCH = "HOSTNAME_MISMATCH"
OUTCOME_UNTRUSTED_CERT = "UNTRUSTED_CERT"
OUTCOME_INVALID_CERT = "INVALID_CERT"
OUTCOME_TLS_ERROR = "TLS_ERROR"
OUTCOME_DNS_ERROR = "DNS_ERROR"
OUTCOME_BLOCKED_NETWORK = "BLOCKED_NETWORK"
OUTCOME_NOT_INSPECTED = "NOT_INSPECTED"

TRUSTED_OUTCOMES = frozenset({OUTCOME_VALID, OUTCOME_EXPIRING, OUTCOME_EXPIRED})
FAILED_OUTCOMES = frozenset(
    {
        OUTCOME_HOSTNAME_MISMATCH,
        OUTCOME_UNTRUSTED_CERT,
        OUTCOME_INVALID_CERT,
        OUTCOME_TLS_ERROR,
        OUTCOME_DNS_ERROR,
        OUTCOME_BLOCKED_NETWORK,
    }
)

# Hostname validation regex: ASCII DNS labels separated by dots
_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class HostnameValidationResult:
    valid: bool
    hostname: str | None = None
    error_code: str | None = None
    error_message: str | None = None


@dataclass(frozen=True)
class SslInspectionResult:
    hostname: str | None
    check_status: str
    verification_result: str
    checked_at_utc: dt.datetime
    certificate_issuer: str | None = None
    certificate_subject: str | None = None
    certificate_serial_number: str | None = None
    certificate_fingerprint: str | None = None
    certificate_san_names: list[str] = field(default_factory=list)
    certificate_issue_date: dt.date | None = None
    certificate_expiry_date: dt.date | None = None
    days_remaining: int | None = None
    hostname_verified: bool | None = None
    hostname_coverage_status: str = "UNKNOWN"
    error_message: str | None = None

    @property
    def is_trusted_inspection(self) -> bool:
        return self.check_status in TRUSTED_OUTCOMES

    @property
    def is_failed_inspection(self) -> bool:
        return self.check_status in FAILED_OUTCOMES

    @property
    def san_names_text(self) -> str | None:
        if not self.certificate_san_names:
            return None
        return ", ".join(self.certificate_san_names[:50])


def validate_exact_hostname(raw_hostname: str | None) -> HostnameValidationResult:
    """Strictly validate an exact DNS hostname from a Current asset record.

    Rejects URLs, paths, query strings, fragments, embedded credentials, ports,
    whitespace, control chars, IP literals, wildcards, and malformed DNS labels.
    """
    if raw_hostname is None:
        return HostnameValidationResult(
            valid=False,
            error_code=OUTCOME_NOT_INSPECTED,
            error_message="No hostname is recorded for this asset.",
        )

    candidate = str(raw_hostname).strip()
    if not candidate:
        return HostnameValidationResult(
            valid=False,
            error_code=OUTCOME_NOT_INSPECTED,
            error_message="No hostname is recorded for this asset.",
        )

    if _CONTROL_CHAR_RE.search(candidate) or any(ch.isspace() for ch in candidate):
        return HostnameValidationResult(
            valid=False,
            error_code=OUTCOME_INVALID_CERT,
            error_message="Recorded hostname contains invalid whitespace or control characters.",
        )

    # Reject URLs, schemes, paths, queries, fragments, embedded credentials, ports, wildcards
    forbidden_tokens = ("://", "/", "\\", "?", "#", "@", ":", "*", "[", "]")
    if any(tok in candidate for tok in forbidden_tokens):
        return HostnameValidationResult(
            valid=False,
            error_code=OUTCOME_BLOCKED_NETWORK,
            error_message=(
                "Recorded target must be a bare exact hostname (URLs, paths, ports, "
                "credentials, queries, and wildcards are not permitted)."
            ),
        )

    # Strip trailing root dot is intentionally rejected to preserve exact recorded form
    if candidate.startswith(".") or candidate.endswith("."):
        return HostnameValidationResult(
            valid=False,
            error_code=OUTCOME_INVALID_CERT,
            error_message="Recorded hostname is malformed (leading or trailing dot).",
        )

    lowered = candidate.lower()

    # Reject IP literals (IPv4 or IPv6)
    try:
        ipaddress.ip_address(lowered)
        return HostnameValidationResult(
            valid=False,
            error_code=OUTCOME_BLOCKED_NETWORK,
            error_message="Direct IP address literals are not permitted; an exact DNS hostname is required.",
        )
    except ValueError:
        pass

    if len(lowered) > 253:
        return HostnameValidationResult(
            valid=False,
            error_code=OUTCOME_INVALID_CERT,
            error_message="Recorded hostname exceeds maximum DNS length (253 characters).",
        )

    labels = lowered.split(".")
    if len(labels) < 2 and lowered != "localhost":
        return HostnameValidationResult(
            valid=False,
            error_code=OUTCOME_INVALID_CERT,
            error_message="Recorded hostname must be a fully qualified domain name.",
        )

    for label in labels:
        if not label or not _HOSTNAME_LABEL_RE.match(label):
            return HostnameValidationResult(
                valid=False,
                error_code=OUTCOME_INVALID_CERT,
                error_message="Recorded hostname contains an invalid DNS label.",
            )

    return HostnameValidationResult(valid=True, hostname=lowered)


def is_ip_public_and_safe(ip_str: str) -> bool:
    """Return True strictly for globally routable unicast public IPv4/IPv6 addresses."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped

    if (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return False

    return bool(addr.is_global)


def _extract_ip_from_sockaddr(sockaddr) -> str | None:
    if not sockaddr or not isinstance(sockaddr, tuple):
        return None
    raw = str(sockaddr[0])
    # Strip IPv6 zone identifier if present (e.g., fe80::1%eth0)
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    return raw


def resolve_and_validate_addresses(
    hostname: str,
    port: int = DEFAULT_TLS_PORT,
    allow_internal_targets: bool = False,
    allowed_internal_hosts: frozenset[str] = frozenset(),
    resolver: Callable | None = None,
) -> tuple[list[tuple[int, int, int, str]], str | None, str | None]:
    """Resolve DNS for hostname and enforce public IP safety on ALL returned addresses.

    Returns (validated_targets, error_code, sanitized_error_message).
    """
    resolve_fn = resolver or socket.getaddrinfo
    try:
        raw_results = resolve_fn(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return [], OUTCOME_DNS_ERROR, "DNS resolution failed for the recorded hostname."
    except OSError:
        return [], OUTCOME_DNS_ERROR, "DNS lookup could not be completed for the recorded hostname."

    if not raw_results:
        return [], OUTCOME_DNS_ERROR, "DNS returned no addresses for the recorded hostname."

    internal_override_allowed = bool(
        allow_internal_targets and hostname.lower() in {h.lower() for h in allowed_internal_hosts}
    )

    validated: list[tuple[int, int, int, str]] = []
    seen_ips: set[str] = set()
    for family, socktype, proto, _canonname, sockaddr in raw_results:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        ip_str = _extract_ip_from_sockaddr(sockaddr)
        if not ip_str:
            continue
        if not is_ip_public_and_safe(ip_str) and not internal_override_allowed:
            return (
                [],
                OUTCOME_BLOCKED_NETWORK,
                "Inspection blocked by network safety policy (resolved destination is non-public).",
            )
        if ip_str not in seen_ips:
            seen_ips.add(ip_str)
            validated.append((family, socktype, proto, ip_str))

    if not validated:
        return [], OUTCOME_DNS_ERROR, "DNS returned no usable IP addresses for the recorded hostname."

    return validated, None, None


def _format_dn(dn_tuples) -> str | None:
    """Format an X.509 subject/issuer tuple from stdlib getpeercert() concisely."""
    if not dn_tuples:
        return None
    parts: list[str] = []
    cn: str | None = None
    org: str | None = None
    for rdn in dn_tuples:
        for key, value in rdn:
            k = str(key).lower()
            v = str(value).strip()
            if k == "commonname" and v:
                cn = v
            elif k == "organizationname" and v:
                org = v
            elif v:
                parts.append(f"{key}={v}")
    if cn and org:
        return f"{cn} ({org})"[:255]
    if cn:
        return cn[:255]
    if org:
        return org[:255]
    return ", ".join(parts)[:255] if parts else None


def _parse_cert_datetime(raw_value: str | None) -> dt.datetime | None:
    if not raw_value:
        return None
    for fmt in ("%b %d %H:%M:%S %Y %Z", "%b  %d %H:%M:%S %Y %Z"):
        try:
            parsed = dt.datetime.strptime(raw_value.strip(), fmt)
            return parsed.replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _extract_san_dns_names(cert_dict: dict | None) -> list[str]:
    if not cert_dict:
        return []
    sans: list[str] = []
    for kind, value in cert_dict.get("subjectAltName", ()):
        if str(kind).upper() == "DNS" and value:
            cleaned = str(value).strip().lower()
            if cleaned and cleaned not in sans:
                sans.append(cleaned)
    return sans


def match_hostname_pattern(hostname: str, pattern: str) -> bool:
    """Strict RFC 6125 DNS matching supporting only a single leftmost wildcard label."""
    host = hostname.strip().lower()
    pat = pattern.strip().lower()
    if not host or not pat:
        return False
    if "*" not in pat:
        return host == pat

    # Only allow exact "*.example.com" leftmost wildcard (at least 3 labels)
    pat_labels = pat.split(".")
    host_labels = host.split(".")
    if pat_labels[0] != "*" or len(pat_labels) < 3:
        return False
    if any("*" in lbl for lbl in pat_labels[1:]):
        return False
    if len(host_labels) != len(pat_labels):
        return False
    return host_labels[1:] == pat_labels[1:] and bool(host_labels[0])


def evaluate_hostname_coverage(hostname: str, san_names: list[str], subject_cn: str | None) -> tuple[bool, str]:
    """Check whether certificate SANs (or legacy CN when no SANs exist) cover the exact hostname."""
    if san_names:
        for pat in san_names:
            if pat == hostname.lower():
                return True, "EXACT_MATCH"
        for pat in san_names:
            if match_hostname_pattern(hostname, pat):
                return True, "WILDCARD_MATCH"
        return False, "MISMATCH"

    if subject_cn:
        cn_clean = subject_cn.split(" (", 1)[0].strip().lower()
        if cn_clean == hostname.lower():
            return True, "CN_EXACT_MATCH"
        if match_hostname_pattern(hostname, cn_clean):
            return True, "CN_WILDCARD_MATCH"
        return False, "MISMATCH"

    return False, "NO_SAN_OR_CN"


def _compute_fingerprint(der_bytes: bytes | None) -> str | None:
    if not der_bytes:
        return None
    digest = hashlib.sha256(der_bytes).hexdigest().upper()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def _decode_der_cert_metadata(der_bytes: bytes | None) -> dict:
    """Safely decode X.509 metadata from DER bytes using CPython stdlib helper.

    Used strictly for diagnostic metadata extraction on unverified/mismatched/expired
    certificates; never alters the verification failure status.
    """
    if not der_bytes:
        return {}
    decoder = getattr(getattr(ssl, "_ssl", None), "_test_decode_cert", None)
    if not callable(decoder):
        return {}
    pem = ssl.DER_cert_to_PEM_cert(der_bytes)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False, encoding="ascii") as tmp:
            os.chmod(tmp.name, 0o600)
            tmp.write(pem)
            tmp_path = tmp.name
        decoded = decoder(tmp_path)
        return decoded if isinstance(decoded, dict) else {}
    except Exception:
        return {}
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _extract_subject_cn(cert_dict: dict | None) -> str | None:
    if not cert_dict:
        return None
    for rdn in cert_dict.get("subject", ()):
        for key, value in rdn:
            if str(key).lower() == "commonname" and value:
                return str(value).strip()
    return None


def _classify_verify_error(exc: ssl.SSLCertVerificationError) -> tuple[str, str]:
    msg = (getattr(exc, "verify_message", "") or str(exc)).lower()
    code = getattr(exc, "verify_code", None)

    if "mismatch" in msg or "doesn't match" in msg or code in (62, 63, 64):
        return OUTCOME_HOSTNAME_MISMATCH, "Certificate does not cover the exact recorded hostname."
    if "expired" in msg or code == 10:
        return OUTCOME_EXPIRED, "Presented TLS certificate has expired."
    if "not yet valid" in msg or code == 9:
        return OUTCOME_INVALID_CERT, "Presented TLS certificate is not yet valid."
    if (
        "self-signed" in msg
        or "self signed" in msg
        or "unable to get local issuer" in msg
        or "unable to verify the first certificate" in msg
        or "unknown ca" in msg
        or code in (18, 19, 20, 21, 27)
    ):
        return OUTCOME_UNTRUSTED_CERT, "Certificate chain could not be verified against trusted root CAs."
    return OUTCOME_INVALID_CERT, "TLS certificate verification failed."


def _connect_and_probe_unverified_der(
    target: tuple[int, int, int, str],
    hostname: str,
    port: int,
    timeout: float,
    allowed_ips: set[str],
    allow_internal_override: bool,
) -> bytes | None:
    """Read-only DER metadata probe against the SAME already-validated IP.

    Used ONLY after a strict CERT_REQUIRED verification error so users can inspect
    issuer/expiry/SAN/fingerprint metadata while keeping the check marked failed/unverified.
    """
    family, socktype, proto, target_ip = target
    raw_sock: socket.socket | None = None
    tls_sock: ssl.SSLSocket | None = None
    try:
        raw_sock = socket.socket(family, socktype, proto)
        raw_sock.settimeout(timeout)
        raw_sock.connect((target_ip, port))
        peer_ip = _extract_ip_from_sockaddr(raw_sock.getpeername())
        if not peer_ip or peer_ip not in allowed_ips:
            return None
        if not allow_internal_override and not is_ip_public_and_safe(peer_ip):
            return None

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        tls_sock = ctx.wrap_socket(raw_sock, server_hostname=hostname)
        raw_sock = None
        return tls_sock.getpeercert(binary_form=True)
    except Exception:
        return None
    finally:
        if tls_sock is not None:
            try:
                tls_sock.close()
            except OSError:
                pass
        if raw_sock is not None:
            try:
                raw_sock.close()
            except OSError:
                pass


def _build_metadata_fields(
    cert_dict: dict | None,
    der_bytes: bytes | None,
    hostname: str,
    reference_date: dt.date,
) -> dict:
    issuer = _format_dn(cert_dict.get("issuer")) if cert_dict else None
    subject = _format_dn(cert_dict.get("subject")) if cert_dict else None
    serial = str(cert_dict.get("serialNumber", "")).strip() or None if cert_dict else None
    san_names = _extract_san_dns_names(cert_dict)
    subject_cn = _extract_subject_cn(cert_dict)
    not_before_dt = _parse_cert_datetime(cert_dict.get("notBefore")) if cert_dict else None
    not_after_dt = _parse_cert_datetime(cert_dict.get("notAfter")) if cert_dict else None
    issue_date = not_before_dt.astimezone(IST).date() if not_before_dt else None
    expiry_date = not_after_dt.astimezone(IST).date() if not_after_dt else None
    days_remaining = (expiry_date - reference_date).days if expiry_date is not None else None
    covered, coverage_status = evaluate_hostname_coverage(hostname, san_names, subject_cn)
    return {
        "certificate_issuer": issuer,
        "certificate_subject": subject,
        "certificate_serial_number": serial[:200] if serial else None,
        "certificate_fingerprint": _compute_fingerprint(der_bytes),
        "certificate_san_names": san_names,
        "certificate_issue_date": issue_date,
        "certificate_expiry_date": expiry_date,
        "days_remaining": days_remaining,
        "hostname_covered": covered,
        "hostname_coverage_status": coverage_status,
    }


def inspect_certificate_tls(
    raw_hostname: str | None,
    *,
    port: int = DEFAULT_TLS_PORT,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    allow_internal_targets: bool = False,
    allowed_internal_hosts: frozenset[str] = frozenset(),
    cafile: str | None = None,
    cadata: str | None = None,
    resolver: Callable | None = None,
    threshold_days: int = DEFAULT_EXPIRING_THRESHOLD_DAYS,
    reference_date: dt.date | None = None,
) -> SslInspectionResult:
    """Inspect TLS certificate metadata for an exact recorded hostname without HTTP requests."""
    checked_at = dt.datetime.now(UTC)
    today_ist = reference_date or checked_at.astimezone(IST).date()
    effective_timeout = max(1.0, min(float(timeout), 15.0))
    effective_threshold = max(0, int(threshold_days))

    if int(port) <= 0 or int(port) > 65535:
        return SslInspectionResult(
            hostname=None,
            check_status=OUTCOME_BLOCKED_NETWORK,
            verification_result="BLOCKED_INVALID_PORT",
            checked_at_utc=checked_at,
            hostname_verified=False,
            hostname_coverage_status="UNKNOWN",
            error_message="Invalid port specified for SSL inspection.",
        )

    hv = validate_exact_hostname(raw_hostname)
    if not hv.valid or not hv.hostname:
        return SslInspectionResult(
            hostname=None,
            check_status=hv.error_code or OUTCOME_NOT_INSPECTED,
            verification_result=hv.error_code or OUTCOME_NOT_INSPECTED,
            checked_at_utc=checked_at,
            hostname_verified=False if hv.error_code != OUTCOME_NOT_INSPECTED else None,
            hostname_coverage_status="UNKNOWN",
            error_message=hv.error_message,
        )

    hostname = hv.hostname
    internal_override_allowed = bool(
        allow_internal_targets and hostname in {h.lower() for h in allowed_internal_hosts}
    )

    targets, err_code, err_msg = resolve_and_validate_addresses(
        hostname,
        port=int(port),
        allow_internal_targets=allow_internal_targets,
        allowed_internal_hosts=allowed_internal_hosts,
        resolver=resolver,
    )
    if err_code or not targets:
        return SslInspectionResult(
            hostname=hostname,
            check_status=err_code or OUTCOME_DNS_ERROR,
            verification_result=err_code or OUTCOME_DNS_ERROR,
            checked_at_utc=checked_at,
            hostname_verified=False,
            hostname_coverage_status="UNKNOWN",
            error_message=err_msg or "DNS resolution failed for the recorded hostname.",
        )

    allowed_ips = {t[3] for t in targets}
    last_tls_error: str | None = None

    for target in targets:
        family, socktype, proto, target_ip = target
        raw_sock: socket.socket | None = None
        tls_sock: ssl.SSLSocket | None = None
        try:
            raw_sock = socket.socket(family, socktype, proto)
            raw_sock.settimeout(effective_timeout)
            # Connect directly to validated numeric IP to prevent DNS rebinding / TOCTOU
            raw_sock.connect((target_ip, int(port)))

            peer_ip = _extract_ip_from_sockaddr(raw_sock.getpeername())
            if not peer_ip or peer_ip not in allowed_ips:
                return SslInspectionResult(
                    hostname=hostname,
                    check_status=OUTCOME_BLOCKED_NETWORK,
                    verification_result="BLOCKED_PEER_MISMATCH",
                    checked_at_utc=checked_at,
                    hostname_verified=False,
                    hostname_coverage_status="UNKNOWN",
                    error_message="Inspection blocked because connected peer did not match the validated destination.",
                )
            if not internal_override_allowed and not is_ip_public_and_safe(peer_ip):
                return SslInspectionResult(
                    hostname=hostname,
                    check_status=OUTCOME_BLOCKED_NETWORK,
                    verification_result=OUTCOME_BLOCKED_NETWORK,
                    checked_at_utc=checked_at,
                    hostname_verified=False,
                    hostname_coverage_status="UNKNOWN",
                    error_message="Inspection blocked by network safety policy (non-public destination).",
                )

            ctx = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH, cafile=cafile, cadata=cadata)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.check_hostname = True
            ctx.verify_mode = ssl.CERT_REQUIRED

            tls_sock = ctx.wrap_socket(raw_sock, server_hostname=hostname)
            raw_sock = None

            cert_dict = tls_sock.getpeercert(binary_form=False) or {}
            der_bytes = tls_sock.getpeercert(binary_form=True)
            meta = _build_metadata_fields(cert_dict, der_bytes, hostname, today_ist)

            expiry_date = meta["certificate_expiry_date"]
            days_left = meta["days_remaining"]
            if expiry_date is None or days_left is None:
                return SslInspectionResult(
                    hostname=hostname,
                    check_status=OUTCOME_INVALID_CERT,
                    verification_result="MISSING_EXPIRY",
                    checked_at_utc=checked_at,
                    certificate_issuer=meta["certificate_issuer"],
                    certificate_subject=meta["certificate_subject"],
                    certificate_serial_number=meta["certificate_serial_number"],
                    certificate_fingerprint=meta["certificate_fingerprint"],
                    certificate_san_names=meta["certificate_san_names"],
                    certificate_issue_date=meta["certificate_issue_date"],
                    certificate_expiry_date=None,
                    days_remaining=None,
                    hostname_verified=bool(meta["hostname_covered"]),
                    hostname_coverage_status=meta["hostname_coverage_status"],
                    error_message="Certificate did not provide a readable expiry timestamp.",
                )

            if days_left < 0:
                status = OUTCOME_EXPIRED
                v_result = "EXPIRED_VERIFIED_CHAIN"
            elif days_left <= effective_threshold:
                status = OUTCOME_EXPIRING
                v_result = "EXPIRING_SOON"
            else:
                status = OUTCOME_VALID
                v_result = "TRUSTED_VALID"

            return SslInspectionResult(
                hostname=hostname,
                check_status=status,
                verification_result=v_result,
                checked_at_utc=checked_at,
                certificate_issuer=meta["certificate_issuer"],
                certificate_subject=meta["certificate_subject"],
                certificate_serial_number=meta["certificate_serial_number"],
                certificate_fingerprint=meta["certificate_fingerprint"],
                certificate_san_names=meta["certificate_san_names"],
                certificate_issue_date=meta["certificate_issue_date"],
                certificate_expiry_date=expiry_date,
                days_remaining=days_left,
                hostname_verified=True,
                hostname_coverage_status=meta["hostname_coverage_status"],
                error_message=None,
            )

        except ssl.SSLCertVerificationError as exc:
            outcome, safe_msg = _classify_verify_error(exc)
            der_bytes = _connect_and_probe_unverified_der(
                target, hostname, int(port), effective_timeout, allowed_ips, internal_override_allowed
            )
            cert_dict = _decode_der_cert_metadata(der_bytes)
            meta = _build_metadata_fields(cert_dict, der_bytes, hostname, today_ist)
            # Re-check exact hostname mismatch explicitly when decoded SANs are present
            if cert_dict and not meta["hostname_covered"] and outcome == OUTCOME_INVALID_CERT:
                outcome = OUTCOME_HOSTNAME_MISMATCH
                safe_msg = "Certificate does not cover the exact recorded hostname."

            return SslInspectionResult(
                hostname=hostname,
                check_status=outcome,
                verification_result=outcome,
                checked_at_utc=checked_at,
                certificate_issuer=meta["certificate_issuer"],
                certificate_subject=meta["certificate_subject"],
                certificate_serial_number=meta["certificate_serial_number"],
                certificate_fingerprint=meta["certificate_fingerprint"],
                certificate_san_names=meta["certificate_san_names"],
                certificate_issue_date=meta["certificate_issue_date"],
                certificate_expiry_date=meta["certificate_expiry_date"],
                days_remaining=meta["days_remaining"],
                hostname_verified=False if outcome == OUTCOME_HOSTNAME_MISMATCH else (
                    bool(meta["hostname_covered"]) if cert_dict else None
                ),
                hostname_coverage_status=meta["hostname_coverage_status"] if cert_dict else (
                    "MISMATCH" if outcome == OUTCOME_HOSTNAME_MISMATCH else "UNKNOWN"
                ),
                error_message=safe_msg,
            )
        except socket.timeout:
            last_tls_error = "TLS connection timed out before a certificate could be inspected."
        except ConnectionRefusedError:
            last_tls_error = "TLS connection was refused on port 443."
        except ssl.SSLError:
            last_tls_error = "TLS handshake failed before certificate metadata could be verified."
        except OSError:
            last_tls_error = "Network connection failed while reaching the recorded hostname."
        finally:
            if tls_sock is not None:
                try:
                    tls_sock.close()
                except OSError:
                    pass
            if raw_sock is not None:
                try:
                    raw_sock.close()
                except OSError:
                    pass

    return SslInspectionResult(
        hostname=hostname,
        check_status=OUTCOME_TLS_ERROR,
        verification_result=OUTCOME_TLS_ERROR,
        checked_at_utc=checked_at,
        hostname_verified=None,
        hostname_coverage_status="UNKNOWN",
        error_message=last_tls_error or "TLS connection failed.",
    )
