"""Tests for Prompt 8 — Restricted SSL Certificate Reader.

Section A (pure stdlib unittest): runs directly with Python 3.11 without Flask/SQLAlchemy.
Section B (Flask/SQLAlchemy integration tests): runs under pytest when project venv is installed.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

try:
    from app.services.ssl_inspector import (
        OUTCOME_BLOCKED_NETWORK,
        OUTCOME_DNS_ERROR,
        OUTCOME_EXPIRED,
        OUTCOME_EXPIRING,
        OUTCOME_HOSTNAME_MISMATCH,
        OUTCOME_INVALID_CERT,
        OUTCOME_NOT_INSPECTED,
        OUTCOME_TLS_ERROR,
        OUTCOME_UNTRUSTED_CERT,
        OUTCOME_VALID,
        SslInspectionResult,
        evaluate_hostname_coverage,
        inspect_certificate_tls,
        is_ip_public_and_safe,
        match_hostname_pattern,
        resolve_and_validate_addresses,
        validate_exact_hostname,
    )
except ModuleNotFoundError:
    _SPEC = importlib.util.spec_from_file_location(
        "ssl_inspector",
        Path(__file__).resolve().parent.parent / "app" / "services" / "ssl_inspector.py",
    )
    assert _SPEC and _SPEC.loader
    _MOD = importlib.util.module_from_spec(_SPEC)
    import sys as _sys

    _sys.modules["ssl_inspector"] = _MOD
    _SPEC.loader.exec_module(_MOD)
    OUTCOME_BLOCKED_NETWORK = _MOD.OUTCOME_BLOCKED_NETWORK
    OUTCOME_DNS_ERROR = _MOD.OUTCOME_DNS_ERROR
    OUTCOME_EXPIRED = _MOD.OUTCOME_EXPIRED
    OUTCOME_EXPIRING = _MOD.OUTCOME_EXPIRING
    OUTCOME_HOSTNAME_MISMATCH = _MOD.OUTCOME_HOSTNAME_MISMATCH
    OUTCOME_INVALID_CERT = _MOD.OUTCOME_INVALID_CERT
    OUTCOME_NOT_INSPECTED = _MOD.OUTCOME_NOT_INSPECTED
    OUTCOME_TLS_ERROR = _MOD.OUTCOME_TLS_ERROR
    OUTCOME_UNTRUSTED_CERT = _MOD.OUTCOME_UNTRUSTED_CERT
    OUTCOME_VALID = _MOD.OUTCOME_VALID
    SslInspectionResult = _MOD.SslInspectionResult
    evaluate_hostname_coverage = _MOD.evaluate_hostname_coverage
    inspect_certificate_tls = _MOD.inspect_certificate_tls
    is_ip_public_and_safe = _MOD.is_ip_public_and_safe
    match_hostname_pattern = _MOD.match_hostname_pattern
    resolve_and_validate_addresses = _MOD.resolve_and_validate_addresses
    validate_exact_hostname = _MOD.validate_exact_hostname


def _fake_addrinfo(ip_list: list[str]):
    def _resolver(_host, _port, type=socket.SOCK_STREAM):
        out = []
        for ip in ip_list:
            fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr = (ip, 443, 0, 0) if fam == socket.AF_INET6 else (ip, 443)
            out.append((fam, type, 0, "", sockaddr))
        return out

    return _resolver


class TestSslInspectorStdlib(unittest.TestCase):
    """Pure standard-library security, validation, and TLS tests."""

    def test_valid_exact_hostnames_normalized(self):
        res = validate_exact_hostname("  Portal.Example.COM  ")
        self.assertTrue(res.valid)
        self.assertEqual(res.hostname, "portal.example.com")

    def test_rejects_urls_paths_queries_credentials_ports_ips_and_wildcards(self):
        bad_targets = [
            None,
            "",
            "   ",
            "https://example.com",
            "http://example.com",
            "example.com/path",
            "example.com?foo=bar",
            "example.com#section",
            "user:pass@example.com",
            "example.com:443",
            "example.com:8443",
            "*.example.com",
            "127.0.0.1",
            "8.8.8.8",
            "::1",
            ".example.com",
            "example.com.",
            "example..com",
            "-bad.example.com",
            "bad-.example.com",
            "bad host.example.com",
            "bad\nhost.example.com",
            "a" * 64 + ".example.com",
            ("a." * 128) + "com",
            "barehost",
        ]
        for raw in bad_targets:
            with self.subTest(raw=raw):
                res = validate_exact_hostname(raw)
                self.assertFalse(res.valid, f"Expected rejection for {raw!r}")
                self.assertIn(
                    res.error_code,
                    {OUTCOME_BLOCKED_NETWORK, OUTCOME_INVALID_CERT, OUTCOME_NOT_INSPECTED},
                )

    def test_ip_safety_blocks_non_public_and_ipv4_mapped(self):
        blocked = [
            "127.0.0.1",
            "127.255.255.254",
            "10.0.0.1",
            "172.16.0.1",
            "172.31.255.255",
            "192.168.1.10",
            "169.254.169.254",
            "0.0.0.0",
            "224.0.0.1",
            "240.0.0.1",
            "::1",
            "::",
            "fc00::1",
            "fe80::1",
            "ff02::1",
            "::ffff:127.0.0.1",
            "::ffff:10.0.0.5",
            "::ffff:169.254.169.254",
            "not-an-ip",
        ]
        for ip in blocked:
            with self.subTest(ip=ip):
                self.assertFalse(is_ip_public_and_safe(ip), f"Should block {ip}")

    def test_ip_safety_allows_public_unicast(self):
        allowed = ["93.184.216.34", "1.1.1.1", "2606:2800:220:1:248:1893:25c8:1946"]
        for ip in allowed:
            with self.subTest(ip=ip):
                self.assertTrue(is_ip_public_and_safe(ip), f"Should allow {ip}")

    def test_dns_rebinding_mixed_answer_blocked(self):
        targets, code, msg = resolve_and_validate_addresses(
            "example.com",
            resolver=_fake_addrinfo(["93.184.216.34", "127.0.0.1"]),
        )
        self.assertEqual(targets, [])
        self.assertEqual(code, OUTCOME_BLOCKED_NETWORK)
        self.assertIn("non-public", msg.lower())

    def test_internal_override_requires_explicit_allowlist(self):
        targets, code, _ = resolve_and_validate_addresses(
            "other.local",
            allow_internal_targets=True,
            allowed_internal_hosts=frozenset({"approved.local"}),
            resolver=_fake_addrinfo(["127.0.0.1"]),
        )
        self.assertEqual(targets, [])
        self.assertEqual(code, OUTCOME_BLOCKED_NETWORK)

        ok_targets, ok_code, _ = resolve_and_validate_addresses(
            "approved.local",
            allow_internal_targets=True,
            allowed_internal_hosts=frozenset({"approved.local"}),
            resolver=_fake_addrinfo(["127.0.0.1"]),
        )
        self.assertIsNone(ok_code)
        self.assertEqual(ok_targets[0][3], "127.0.0.1")

    def test_dns_failure_not_treated_as_expired(self):
        def _fail_dns(_host, _port, type=socket.SOCK_STREAM):
            raise socket.gaierror(socket.EAI_NONAME, "Name not known")

        res = inspect_certificate_tls("nonexistent.example.com", resolver=_fail_dns)
        self.assertEqual(res.check_status, OUTCOME_DNS_ERROR)
        self.assertIsNone(res.certificate_expiry_date)

    def test_hostname_coverage_strict_rfc6125(self):
        self.assertTrue(match_hostname_pattern("api.example.com", "api.example.com"))
        self.assertTrue(match_hostname_pattern("api.example.com", "*.example.com"))
        self.assertFalse(match_hostname_pattern("a.b.example.com", "*.example.com"))
        self.assertFalse(match_hostname_pattern("example.com", "*.example.com"))
        self.assertFalse(match_hostname_pattern("api.example.com", "a*.example.com"))
        self.assertFalse(match_hostname_pattern("api.example.com", "*"))

        covered, status = evaluate_hostname_coverage("api.example.com", ["*.example.com"], None)
        self.assertTrue(covered)
        self.assertEqual(status, "WILDCARD_MATCH")

        covered, status = evaluate_hostname_coverage("api.example.com", ["other.example.com"], "api.example.com")
        self.assertFalse(covered)
        self.assertEqual(status, "MISMATCH")

    def test_controlled_local_tls_server_outcomes(self):
        if not shutil.which("openssl"):
            self.skipTest("openssl binary not available in container")

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cert_path = tmp / "server.pem"
            key_path = tmp / "server.key"

            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(key_path),
                    "-out",
                    str(cert_path),
                    "-days",
                    "30",
                    "-subj",
                    "/CN=valid.local/O=Test Org",
                    "-addext",
                    "subjectAltName=DNS:valid.local",
                    "-addext",
                    "basicConstraints=critical,CA:TRUE",
                    "-addext",
                    "keyUsage=critical,keyCertSign,digitalSignature",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

            srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv_sock.bind(("127.0.0.1", 0))
            port = srv_sock.getsockname()[1]
            srv_sock.listen(5)
            srv_sock.settimeout(0.5)
            stop_evt = threading.Event()

            def _serve():
                while not stop_evt.is_set():
                    try:
                        conn, _ = srv_sock.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    try:
                        with ctx.wrap_socket(conn, server_side=True) as tls_conn:
                            tls_conn.settimeout(0.3)
                            try:
                                tls_conn.recv(1)
                            except OSError:
                                pass
                    except ssl.SSLError:
                        pass
                    except OSError:
                        pass
                    finally:
                        try:
                            conn.close()
                        except OSError:
                            pass

            th = threading.Thread(target=_serve, daemon=True)
            th.start()
            try:
                resolver = _fake_addrinfo(["127.0.0.1"])
                allowed = frozenset({"valid.local", "wrong.local"})

                # 1. Valid trusted cert (using test CA)
                ok = inspect_certificate_tls(
                    "valid.local",
                    port=port,
                    allow_internal_targets=True,
                    allowed_internal_hosts=allowed,
                    cafile=str(cert_path),
                    resolver=resolver,
                    threshold_days=15,
                )
                self.assertEqual(ok.check_status, OUTCOME_VALID)
                self.assertTrue(ok.hostname_verified)
                self.assertEqual(ok.hostname_coverage_status, "EXACT_MATCH")
                self.assertIsNotNone(ok.certificate_expiry_date)
                self.assertIsNotNone(ok.certificate_fingerprint)

                # 2. Expiring threshold check (threshold=60 makes 30-day cert EXPIRING)
                expiring = inspect_certificate_tls(
                    "valid.local",
                    port=port,
                    allow_internal_targets=True,
                    allowed_internal_hosts=allowed,
                    cafile=str(cert_path),
                    resolver=resolver,
                    threshold_days=60,
                )
                self.assertEqual(expiring.check_status, OUTCOME_EXPIRING)

                # 3. Expired relative to future IST date
                future_date = dt.date.today() + dt.timedelta(days=120)
                expired = inspect_certificate_tls(
                    "valid.local",
                    port=port,
                    allow_internal_targets=True,
                    allowed_internal_hosts=allowed,
                    cafile=str(cert_path),
                    resolver=resolver,
                    reference_date=future_date,
                )
                self.assertEqual(expired.check_status, OUTCOME_EXPIRED)

                # 4. Self-signed untrusted cert (without test CA)
                untrusted = inspect_certificate_tls(
                    "valid.local",
                    port=port,
                    allow_internal_targets=True,
                    allowed_internal_hosts=allowed,
                    resolver=resolver,
                )
                self.assertEqual(untrusted.check_status, OUTCOME_UNTRUSTED_CERT)

                # 5. Hostname mismatch (using test CA but wrong hostname)
                mismatch = inspect_certificate_tls(
                    "wrong.local",
                    port=port,
                    allow_internal_targets=True,
                    allowed_internal_hosts=allowed,
                    cafile=str(cert_path),
                    resolver=resolver,
                )
                self.assertEqual(mismatch.check_status, OUTCOME_HOSTNAME_MISMATCH)
                self.assertFalse(mismatch.hostname_verified)
                self.assertEqual(mismatch.hostname_coverage_status, "MISMATCH")

                # 6. Loopback blocked when internal override is OFF (production default)
                blocked = inspect_certificate_tls(
                    "valid.local",
                    port=port,
                    cafile=str(cert_path),
                    resolver=resolver,
                )
                self.assertEqual(blocked.check_status, OUTCOME_BLOCKED_NETWORK)
            finally:
                stop_evt.set()
                srv_sock.close()
                th.join(timeout=2.0)

            # 7. Closed port returns TLS_ERROR (never treated as EXPIRED)
            refused = inspect_certificate_tls(
                "valid.local",
                port=port,
                allow_internal_targets=True,
                allowed_internal_hosts=frozenset({"valid.local"}),
                resolver=_fake_addrinfo(["127.0.0.1"]),
            )
            self.assertEqual(refused.check_status, OUTCOME_TLS_ERROR)
            self.assertIsNone(refused.certificate_expiry_date)


# ---- Section B: Flask / SQLAlchemy Integration Tests (run via pytest when Flask is installed) ----
try:
    import pytest
    from app import create_app
    from app.extensions import db
    from app.models.access import AssetAccessAssignment
    from app.models.asset import Asset
    from app.models.monitoring import MonitoringLog
    from app.models.pending import PendingUpdate
    from app.models.renewal import RenewalEvent
    from app.models.user import User, UserRole
    from app.models.workbook import Workbook, WorkbookState
    from app.services.retention_service import stamp_retention_fields
    from app.services.ssl_reader_service import _IN_FLIGHT_KEYS, SslReaderError, inspect_asset_ssl
    from app.services.workbook_service import NO_ACTIVE_WORKBOOK_MESSAGE
    from app.utils.time_utils import utc_now

    FLASK_TESTS_AVAILABLE = True
except Exception:  # pragma: no cover - stdlib-only container fallback
    FLASK_TESTS_AVAILABLE = False


if FLASK_TESTS_AVAILABLE:

    @pytest.fixture()
    def ssl_app():
        app = create_app("testing")
        app.config["SKIP_AUTO_PURGE_BEFORE_REQUEST"] = True
        with app.app_context():
            db.create_all()
            meta = stamp_retention_fields()
            wb = Workbook(
                id="wb-ssl-test-1",
                original_filename="ssl_test.xlsx",
                sha256_hash="abc123",
                state=WorkbookState.ACTIVE.value,
                validation_status="PASSED",
                import_status="IMPORTED",
                is_active=True,
                **meta,
            )
            db.session.add(wb)

            admin = User(
                email="admin@test.example",
                full_name="Admin User",
                role=UserRole.ADMIN.value,
                is_active=True,
                **stamp_retention_fields(),
            )
            admin.set_password("StrongPass!123")
            verifier = User(
                email="verifier@test.example",
                full_name="Verifier User",
                role=UserRole.VERIFIER.value,
                is_active=True,
                **stamp_retention_fields(),
            )
            verifier.set_password("StrongPass!123")
            viewer = User(
                email="viewer@test.example",
                full_name="Viewer User",
                role=UserRole.VIEWER.value,
                is_active=True,
                **stamp_retention_fields(),
            )
            viewer.set_password("StrongPass!123")
            db.session.add_all([admin, verifier, viewer])
            db.session.flush()

            a1 = Asset(
                asset_id="AST-SSL-1",
                workbook_id=wb.id,
                organisation="Alpha Org",
                domain_or_subdomain="alpha.example.com",
                ssl_hostname="alpha.example.com",
                domain_expiry_date=dt.date.today() + dt.timedelta(days=200),
                ssl_expiry_date=dt.date.today() + dt.timedelta(days=10),
                ssl_fingerprint="AA:BB:CC",
                **stamp_retention_fields(),
            )
            a2 = Asset(
                asset_id="AST-SSL-2",
                workbook_id=wb.id,
                organisation="Beta Org",
                domain_or_subdomain="beta.example.com",
                ssl_hostname="beta.example.com",
                domain_expiry_date=dt.date.today() + dt.timedelta(days=150),
                ssl_expiry_date=dt.date.today() + dt.timedelta(days=60),
                **stamp_retention_fields(),
            )
            db.session.add_all([a1, a2])
            db.session.flush()

            db.session.add(
                AssetAccessAssignment(
                    user_id=verifier.id,
                    asset_id=a1.id,
                    asset_code=a1.asset_id,
                    access_level="SUBMIT",
                    **stamp_retention_fields(),
                )
            )
            db.session.commit()
            yield app, wb, admin, verifier, viewer, a1, a2
            _IN_FLIGHT_KEYS.clear()
            db.session.remove()
            db.drop_all()

    def test_changed_cert_queues_pending_without_modifying_verified_expiry_or_domain(ssl_app):
        _app, _wb, admin, _verifier, _viewer, a1, _a2 = ssl_app
        orig_ssl_exp = a1.ssl_expiry_date
        orig_dom_exp = a1.domain_expiry_date
        observed_exp = orig_ssl_exp + dt.timedelta(days=90)

        def _fake_inspector(*_args, **_kwargs):
            return SslInspectionResult(
                hostname="alpha.example.com",
                check_status=OUTCOME_VALID,
                verification_result="TRUSTED_VALID",
                checked_at_utc=utc_now(),
                certificate_issuer="Test CA",
                certificate_subject="alpha.example.com",
                certificate_fingerprint="DD:EE:FF",
                certificate_issue_date=dt.date.today(),
                certificate_expiry_date=observed_exp,
                days_remaining=100,
                hostname_verified=True,
                hostname_coverage_status="EXACT_MATCH",
            )

        res = inspect_asset_ssl(admin, "AST-SSL-1", inspector_fn=_fake_inspector)
        assert res["pending_review_queued"] is True
        assert res["observed_expiry_date"] == observed_exp.isoformat()
        assert res["verified_ssl_expiry_date"] == orig_ssl_exp.isoformat()

        db.session.refresh(a1)
        assert a1.ssl_expiry_date == orig_ssl_exp
        assert a1.domain_expiry_date == orig_dom_exp
        assert RenewalEvent.query.count() == 0
        assert PendingUpdate.query.filter_by(source_channel="SSL_READER", processing_status="PENDING").count() == 1

        # Deduplicated on repeat inspection
        res2 = inspect_asset_ssl(admin, "AST-SSL-1", inspector_fn=_fake_inspector)
        assert res2["pending_update_code"] == res["pending_update_code"]
        assert PendingUpdate.query.filter_by(source_channel="SSL_READER").count() == 1

    def test_failed_inspection_preserves_verified_ssl_expiry(ssl_app):
        _app, _wb, admin, _verifier, _viewer, a1, _a2 = ssl_app
        orig_ssl_exp = a1.ssl_expiry_date

        def _fail_inspector(*_args, **_kwargs):
            return SslInspectionResult(
                hostname="alpha.example.com",
                check_status=OUTCOME_TLS_ERROR,
                verification_result="TLS_ERROR",
                checked_at_utc=utc_now(),
                error_message="TLS connection timed out.",
            )

        res = inspect_asset_ssl(admin, "AST-SSL-1", inspector_fn=_fail_inspector)
        assert res["check_status"] == OUTCOME_TLS_ERROR
        assert res["pending_review_queued"] is False
        db.session.refresh(a1)
        assert a1.ssl_expiry_date == orig_ssl_exp
        assert a1.ssl_check_status == OUTCOME_TLS_ERROR
        assert MonitoringLog.query.filter_by(asset_id=a1.id, check_status=OUTCOME_TLS_ERROR).count() == 1

    def test_authorization_and_asset_scope(ssl_app):
        _app, _wb, _admin, verifier, viewer, _a1, _a2 = ssl_app

        with pytest.raises(SslReaderError) as exc_viewer:
            inspect_asset_ssl(viewer, "AST-SSL-1")
        assert exc_viewer.value.status_code == 403

        with pytest.raises(SslReaderError) as exc_unassigned:
            inspect_asset_ssl(verifier, "AST-SSL-2")
        assert exc_unassigned.value.status_code == 403

    def test_duplicate_inflight_rejected(ssl_app):
        _app, wb, admin, _verifier, _viewer, _a1, _a2 = ssl_app
        _IN_FLIGHT_KEYS.add((str(wb.id), "AST-SSL-1"))
        try:
            with pytest.raises(SslReaderError) as exc:
                inspect_asset_ssl(admin, "AST-SSL-1")
            assert exc.value.status_code == 409
            assert exc.value.code == "INSPECTION_IN_PROGRESS"
        finally:
            _IN_FLIGHT_KEYS.discard((str(wb.id), "AST-SSL-1"))

    def test_no_active_workbook_returns_423(ssl_app):
        _app, wb, admin, _verifier, _viewer, _a1, _a2 = ssl_app
        wb.is_active = False
        wb.state = WorkbookState.DELETED.value
        db.session.commit()
        with pytest.raises(SslReaderError) as exc:
            inspect_asset_ssl(admin, "AST-SSL-1")
        assert exc.value.status_code == 423
        assert NO_ACTIVE_WORKBOOK_MESSAGE in str(exc.value)

    def test_ssl_pending_rejected_by_domain_renewal_service(ssl_app):
        from app.services.domain_renewal_service import (
            DomainRenewalError,
            approve_domain_renewal,
            cancel_domain_renewal,
            reject_domain_renewal,
        )

        _app, wb, admin, verifier, _viewer, a1, _a2 = ssl_app
        ssl_pending = PendingUpdate(
            update_id="UPD-SSL-ISO-1",
            workbook_id=wb.id,
            asset_id=a1.id,
            target_asset_code=a1.asset_id,
            source_channel="SSL_READER",
            sender_identity=verifier.email,
            submitted_by_user_id=verifier.id,
            update_type="SSL",
            field_name="ssl_expiry_date",
            previous_value=a1.ssl_expiry_date.isoformat(),
            previous_expiry_date=a1.ssl_expiry_date,
            proposed_value=(a1.ssl_expiry_date + dt.timedelta(days=90)).isoformat(),
            parsed_expiry_date=a1.ssl_expiry_date + dt.timedelta(days=90),
            processing_status="PENDING",
            **stamp_retention_fields(),
        )
        db.session.add(ssl_pending)
        db.session.commit()

        for fn in (
            lambda: approve_domain_renewal(admin, ssl_pending.id, allow_legacy_open=True),
            lambda: reject_domain_renewal(admin, ssl_pending.id, "wrong type", allow_legacy_open=True),
            lambda: cancel_domain_renewal(verifier, ssl_pending.id, "wrong type"),
        ):
            with pytest.raises(DomainRenewalError) as exc:
                fn()
            assert exc.value.status_code == 400
            assert exc.value.code == "WRONG_UPDATE_TYPE"

    def test_ssl_approval_isolation_self_approval_stale_and_allowlist(ssl_app):
        from app.routes.dashboard import _apply_pending_field_to_asset, _is_self_approval_pending

        _app, wb, admin, verifier, _viewer, a1, _a2 = ssl_app
        orig_dom_exp = a1.domain_expiry_date
        orig_purchase = a1.original_domain_purchase_date
        new_ssl_exp = a1.ssl_expiry_date + dt.timedelta(days=90)

        ssl_pending = PendingUpdate(
            update_id="UPD-SSL-APP-1",
            workbook_id=wb.id,
            asset_id=a1.id,
            target_asset_code=a1.asset_id,
            source_channel="SSL_READER",
            sender_identity=verifier.email,
            submitted_by_user_id=verifier.id,
            update_type="SSL",
            field_name="ssl_expiry_date",
            previous_value=a1.ssl_expiry_date.isoformat(),
            previous_expiry_date=a1.ssl_expiry_date,
            proposed_value=new_ssl_exp.isoformat(),
            parsed_expiry_date=new_ssl_exp,
            extra_fields_json={
                "observed_issuer": "Verified CA",
                "observed_subject": "alpha.example.com",
                "observed_serial_number": "12:34:56",
                "observed_fingerprint": "FF:EE:DD",
                "observed_san_names": ["alpha.example.com"],
            },
            processing_status="PENDING",
            **stamp_retention_fields(),
        )
        db.session.add(ssl_pending)
        db.session.commit()

        assert _is_self_approval_pending(ssl_pending, verifier) is True
        assert _is_self_approval_pending(ssl_pending, admin) is False

        created_event, err = _apply_pending_field_to_asset(a1, ssl_pending, workbook=wb)
        assert err is None
        assert created_event is True
        assert a1.ssl_expiry_date == new_ssl_exp
        assert a1.ssl_issuer == "Verified CA"
        assert a1.ssl_fingerprint == "FF:EE:DD"
        assert a1.domain_expiry_date == orig_dom_exp
        assert a1.original_domain_purchase_date == orig_purchase

        # Unrecognized cross-domain field on SSL pending update is rejected
        bad_ssl = PendingUpdate(
            update_id="UPD-SSL-BAD-1",
            workbook_id=wb.id,
            asset_id=a1.id,
            target_asset_code=a1.asset_id,
            source_channel="SSL_READER",
            update_type="SSL",
            field_name="domain_expiry_date",
            proposed_value="2030-01-01",
            processing_status="PENDING",
            **stamp_retention_fields(),
        )
        created_bad, err_bad = _apply_pending_field_to_asset(a1, bad_ssl, workbook=wb)
        assert created_bad is False
        assert err_bad is not None and "Unrecognized SSL field" in err_bad
        assert a1.domain_expiry_date == orig_dom_exp

    def test_legacy_monitoring_log_visible_and_workbook_delete_cascades(ssl_app):
        from app.services.ssl_reader_service import get_asset_ssl_logs

        _app, wb, admin, _verifier, _viewer, a1, _a2 = ssl_app
        legacy_log = MonitoringLog(
            workbook_id=None,  # Pre-0007 legacy row
            asset_id=a1.id,
            hostname=a1.ssl_hostname,
            check_status="OK",
            **stamp_retention_fields(),
        )
        db.session.add(legacy_log)
        db.session.commit()

        logs_res = get_asset_ssl_logs(admin, a1.asset_id)
        assert any(row["id"] == legacy_log.id for row in logs_res["logs"])

        # Deleting workbook cascades Asset and MonitoringLog cleanly
        db.session.delete(wb)
        db.session.commit()
        assert MonitoringLog.query.filter_by(asset_id=a1.id).count() == 0


if __name__ == "__main__":
    unittest.main()
