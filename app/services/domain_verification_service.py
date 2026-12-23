"""Provider-independent authoritative Domain Registration verification adapters (Prompt 12.3).

Design invariants:
- NEVER invents registrar API endpoints, keys, or fake verification results.
- Default adapter (``UnconfiguredDomainAdapter``) honestly returns
  ``UNAVAILABLE`` so pending claims remain unverified and reminders keep firing.
- Optional ``RdapDomainAdapter`` is strictly opt-in via ``DOMAIN_RDAP_ENABLED=true``,
  uses only public HTTPS RDAP endpoints (no HTML crawling, no DNS-as-renewal-proof),
  and enforces SSRF/private-IP blocking before every outbound request.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import socket
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Protocol
from urllib import request as urllib_request
from urllib.parse import urlparse

from app.services.renewal_agent_core import extract_root_domain

logger = logging.getLogger(__name__)


@dataclass
class DomainVerificationResult:
    """Normalized outcome returned by any domain verification adapter."""

    status: str  # VERIFIED | UNAVAILABLE | INCONCLUSIVE | FAILED
    source_name: str
    verified_root_domain: str | None = None
    observed_expiry_date: date | None = None
    registrar: str | None = None
    checked_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    evidence: dict[str, Any] = field(default_factory=dict)
    error_summary: str | None = None


class DomainVerificationAdapter(Protocol):
    """Protocol implemented by registrar API, RDAP, or test adapters."""

    name: str

    def verify_domain_expiry(self, hostname: str) -> DomainVerificationResult: ...


class UnconfiguredDomainAdapter:
    """Honest default when no authoritative registrar/RDAP provider is configured."""

    name = "UNCONFIGURED"

    def verify_domain_expiry(self, hostname: str) -> DomainVerificationResult:
        root = extract_root_domain(hostname)
        return DomainVerificationResult(
            status="UNAVAILABLE",
            source_name=self.name,
            verified_root_domain=root,
            error_summary=(
                "No authoritative registrar API or RDAP domain verification source is configured."
            ),
        )


def _validate_public_https_url(url: str) -> tuple[bool, str]:
    """Allow only HTTPS URLs resolving strictly to globally routable IP addresses."""
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return False, "INVALID_URL"
    if parsed.scheme != "https" or not parsed.hostname:
        return False, "HTTPS_REQUIRED"
    if parsed.username or parsed.password or parsed.fragment:
        return False, "DISALLOWED_URL_COMPONENT"
    port = parsed.port or 443
    if port != 443:
        return False, "NON_STANDARD_PORT_BLOCKED"
    host = parsed.hostname.lower().rstrip(".")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return False, "LOOPBACK_OR_LOCAL_BLOCKED"
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        return False, "DNS_LOOKUP_FAILED"
    if not infos:
        return False, "DNS_EMPTY"
    for _fam, _type, _proto, _canon, sockaddr in infos:
        ip_str = sockaddr[0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False, "INVALID_IP"
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False, "NON_PUBLIC_IP_BLOCKED"
    return True, "OK"


class _NoRedirectHandler(urllib_request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("HTTP redirects are blocked for RDAP verification requests.")


def _parse_rdap_expiration(payload: dict[str, Any]) -> date | None:
    events = payload.get("events") or []
    if not isinstance(events, list):
        return None
    for ev in events:
        if not isinstance(ev, dict):
            continue
        action = str(ev.get("eventAction") or "").strip().lower()
        if action in {"expiration", "expire", "expiry"}:
            raw_date = str(ev.get("eventDate") or "").strip()
            if len(raw_date) >= 10:
                try:
                    return date.fromisoformat(raw_date[:10])
                except ValueError:
                    continue
    return None


def _parse_rdap_registrar(payload: dict[str, Any]) -> str | None:
    entities = payload.get("entities") or []
    if not isinstance(entities, list):
        return None
    for ent in entities:
        if not isinstance(ent, dict):
            continue
        roles = [str(r).lower() for r in (ent.get("roles") or [])]
        if "registrar" in roles:
            vcard = ent.get("vcardArray")
            if isinstance(vcard, list) and len(vcard) == 2 and isinstance(vcard[1], list):
                for item in vcard[1]:
                    if isinstance(item, list) and len(item) >= 4 and item[0] == "fn":
                        return str(item[3]).strip()[:160]
    return None


class RdapDomainAdapter:
    """Opt-in standards-based RDAP adapter using IANA DNS bootstrap (HTTPS only)."""

    name = "RDAP"

    def __init__(self, bootstrap_url: str = "https://data.iana.org/rdap/dns.json", timeout: float = 8.0):
        self.bootstrap_url = bootstrap_url
        self.timeout = max(2.0, min(float(timeout or 8.0), 20.0))

    def _fetch_json(self, url: str) -> dict[str, Any]:
        ok, reason = _validate_public_https_url(url)
        if not ok:
            raise ValueError(f"RDAP URL blocked ({reason}).")
        opener = urllib_request.build_opener(_NoRedirectHandler())
        req = urllib_request.Request(
            url,
            headers={"Accept": "application/rdap+json, application/json", "User-Agent": "RenewalAgent/1.0"},
            method="GET",
        )
        with opener.open(req, timeout=self.timeout) as resp:
            raw = resp.read(262_144)
        parsed = json.loads(raw.decode("utf-8", errors="ignore"))
        if not isinstance(parsed, dict):
            raise ValueError("RDAP response was not a JSON object.")
        return parsed

    def _resolve_rdap_base_for_domain(self, root_domain: str) -> str | None:
        tld = root_domain.rsplit(".", 1)[-1].lower()
        bootstrap = self._fetch_json(self.bootstrap_url)
        services = bootstrap.get("services") or []
        for entry in services:
            if not isinstance(entry, list) or len(entry) != 2:
                continue
            tlds, urls = entry
            if tld in {str(t).lower() for t in (tlds or [])}:
                for u in urls or []:
                    u_str = str(u).strip()
                    if u_str.startswith("https://"):
                        return u_str.rstrip("/")
        return None

    def verify_domain_expiry(self, hostname: str) -> DomainVerificationResult:
        root = extract_root_domain(hostname)
        if not root:
            return DomainVerificationResult(
                status="FAILED",
                source_name=self.name,
                error_summary="Invalid hostname; cannot derive registrable root domain.",
            )
        try:
            base = self._resolve_rdap_base_for_domain(root)
            if not base:
                return DomainVerificationResult(
                    status="UNAVAILABLE",
                    source_name=self.name,
                    verified_root_domain=root,
                    error_summary=f"No authoritative HTTPS RDAP endpoint found for .{root.rsplit('.', 1)[-1]}.",
                )
            data = self._fetch_json(f"{base}/domain/{root}")
            expiry = _parse_rdap_expiration(data)
            registrar = _parse_rdap_registrar(data)
            if expiry is None:
                return DomainVerificationResult(
                    status="INCONCLUSIVE",
                    source_name=self.name,
                    verified_root_domain=root,
                    registrar=registrar,
                    error_summary="RDAP response did not include an expiration event date.",
                )
            return DomainVerificationResult(
                status="VERIFIED",
                source_name=self.name,
                verified_root_domain=root,
                observed_expiry_date=expiry,
                registrar=registrar,
                evidence={
                    "source": self.name,
                    "rdap_base": base,
                    "ldh_name": str(data.get("ldhName") or root).lower(),
                    "registrar": registrar,
                    "observed_expiry_date": expiry.isoformat(),
                },
            )
        except Exception as exc:
            logger.info("RDAP domain verification failed for %s: %s", root, exc)
            return DomainVerificationResult(
                status="INCONCLUSIVE",
                source_name=self.name,
                verified_root_domain=root,
                error_summary=f"RDAP query could not complete ({type(exc).__name__}).",
            )


def get_configured_domain_adapter(app_config: dict[str, Any] | None = None) -> DomainVerificationAdapter:
    """Return the explicitly configured domain verification adapter, or unconfigured default."""
    cfg = app_config or {}
    provider = str(cfg.get("DOMAIN_VERIFICATION_PROVIDER") or "").strip().lower()
    rdap_enabled = bool(cfg.get("DOMAIN_RDAP_ENABLED", False))
    if provider == "rdap" or rdap_enabled:
        return RdapDomainAdapter(
            bootstrap_url=str(cfg.get("DOMAIN_RDAP_BOOTSTRAP_URL") or "https://data.iana.org/rdap/dns.json"),
            timeout=float(cfg.get("DOMAIN_RDAP_TIMEOUT_SECONDS") or 8.0),
        )
    return UnconfiguredDomainAdapter()
