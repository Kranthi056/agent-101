"""Phase 4.3 unit & mocked tests — SSRF, DNS rebinding, redirect safety, and website checks."""

from __future__ import annotations

import socket
import ssl
import unittest

from app.services.website_monitor_core import (
    AVAIL_AVAILABLE,
    AVAIL_CONNECTION_REFUSED,
    AVAIL_DNS_FAILURE,
    AVAIL_HTTP_ERROR,
    AVAIL_INVALID_URL,
    AVAIL_SKIPPED,
    AVAIL_TIMEOUT,
    AVAIL_TLS_FAILURE,
    AVAIL_UNSAFE_DESTINATION,
    check_website_availability,
    validate_website_url,
)


def _public_resolver(_host, _port, type=None):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", _port))]


class TestPhase43WebsiteMonitoring(unittest.TestCase):
    def test_url_validation_blocks_ssrf_targets(self):
        self.assertEqual(validate_website_url("").error_code, AVAIL_SKIPPED)
        self.assertEqual(validate_website_url("file:///etc/passwd").error_code, AVAIL_UNSAFE_DESTINATION)
        self.assertEqual(validate_website_url("ftp://example.com").error_code, AVAIL_UNSAFE_DESTINATION)
        self.assertEqual(validate_website_url("https://user:pass@example.com").error_code, AVAIL_UNSAFE_DESTINATION)
        self.assertEqual(validate_website_url("http://localhost/health").error_code, AVAIL_UNSAFE_DESTINATION)
        self.assertEqual(validate_website_url("http://127.0.0.1/").error_code, AVAIL_UNSAFE_DESTINATION)
        self.assertEqual(validate_website_url("http://10.0.0.1/").error_code, AVAIL_UNSAFE_DESTINATION)
        self.assertEqual(validate_website_url("http://169.254.169.254/latest/meta-data/").error_code, AVAIL_UNSAFE_DESTINATION)
        self.assertEqual(validate_website_url("http://metadata.google.internal/").error_code, AVAIL_UNSAFE_DESTINATION)
        self.assertEqual(validate_website_url("http://[::1]/").error_code, AVAIL_UNSAFE_DESTINATION)
        self.assertEqual(validate_website_url("http://service.internal/").error_code, AVAIL_UNSAFE_DESTINATION)
        self.assertEqual(validate_website_url("https://example.com:8443/").error_code, AVAIL_UNSAFE_DESTINATION)
        self.assertEqual(validate_website_url("https://bad host/").error_code, AVAIL_INVALID_URL)
        self.assertTrue(validate_website_url("https://example.com/status").valid)

    def test_blocks_dns_resolving_to_private_or_rebinding_peer(self):
        res_priv = check_website_availability(
            "https://example.com",
            resolver=lambda *_a, **_k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.10", 443))],
        )
        self.assertEqual(res_priv.availability_status, AVAIL_UNSAFE_DESTINATION)

        def rebinding_requester(*_a, **_k):
            raise PermissionError("Connected peer IP failed SSRF safety revalidation.")

        res_rebind = check_website_availability(
            "https://example.com",
            resolver=_public_resolver,
            requester=rebinding_requester,
        )
        self.assertEqual(res_rebind.availability_status, AVAIL_UNSAFE_DESTINATION)
        self.assertEqual(res_rebind.error_classification, "DNS_REBINDING_BLOCKED")

    def test_redirect_to_internal_ip_and_loops_blocked(self):
        def redirect_to_metadata(_val, _target, _timeout):
            return 302, "http://169.254.169.254/latest/meta-data/", "93.184.216.34"

        res = check_website_availability(
            "https://example.com",
            resolver=_public_resolver,
            requester=redirect_to_metadata,
        )
        self.assertEqual(res.availability_status, AVAIL_UNSAFE_DESTINATION)
        self.assertEqual(res.redirect_count, 1)

        def loop_requester(val, _target, _timeout):
            return 302, val.normalized_url, "93.184.216.34"

        res_loop = check_website_availability(
            "https://example.com",
            resolver=_public_resolver,
            requester=loop_requester,
        )
        self.assertEqual(res_loop.availability_status, AVAIL_UNSAFE_DESTINATION)
        self.assertEqual(res_loop.error_classification, "REDIRECT_LOOP")

        def chain_requester(val, _target, _timeout):
            return 302, f"https://example.com/hop/{val.path_and_query.count('hop') + 1}", "93.184.216.34"

        res_max = check_website_availability(
            "https://example.com",
            max_redirects=2,
            resolver=_public_resolver,
            requester=chain_requester,
        )
        self.assertEqual(res_max.error_classification, "TOO_MANY_REDIRECTS")

    def test_distinguishes_available_http_error_dns_timeout_tls_refused(self):
        self.assertEqual(
            check_website_availability(
                "https://example.com",
                resolver=_public_resolver,
                requester=lambda *_a: (200, None, "93.184.216.34"),
            ).availability_status,
            AVAIL_AVAILABLE,
        )
        r404 = check_website_availability(
            "https://example.com/missing",
            resolver=_public_resolver,
            requester=lambda *_a: (404, None, "93.184.216.34"),
        )
        self.assertEqual(r404.availability_status, AVAIL_HTTP_ERROR)
        self.assertEqual(r404.http_status_code, 404)

        self.assertEqual(
            check_website_availability(
                "https://nope.example",
                resolver=lambda *_a, **_k: (_ for _ in ()).throw(socket.gaierror()),
            ).availability_status,
            AVAIL_DNS_FAILURE,
        )
        self.assertEqual(
            check_website_availability(
                "https://example.com",
                resolver=_public_resolver,
                requester=lambda *_a: (_ for _ in ()).throw(socket.timeout()),
            ).availability_status,
            AVAIL_TIMEOUT,
        )
        self.assertEqual(
            check_website_availability(
                "https://example.com",
                resolver=_public_resolver,
                requester=lambda *_a: (_ for _ in ()).throw(ssl.SSLError("bad cert")),
            ).availability_status,
            AVAIL_TLS_FAILURE,
        )
        self.assertEqual(
            check_website_availability(
                "https://example.com",
                resolver=_public_resolver,
                requester=lambda *_a: (_ for _ in ()).throw(ConnectionRefusedError()),
            ).availability_status,
            AVAIL_CONNECTION_REFUSED,
        )


if __name__ == "__main__":
    unittest.main()
