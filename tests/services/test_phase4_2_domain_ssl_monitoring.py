"""Phase 4.2 unit & mocked tests — domain eligibility, independent statuses, RDAP, and SSL."""

from __future__ import annotations

import datetime as dt
import unittest
from unittest.mock import patch

from app.services.domain_ssl_monitoring_mysql_service import (
    check_domain_for_asset_mysql,
    check_ssl_for_asset_mysql,
)
from app.services.domain_verification_service import (
    DomainVerificationResult,
    UnconfiguredDomainAdapter,
)
from app.services.monitoring_core import is_root_domain_eligible
from app.services.ssl_inspector import (
    OUTCOME_BLOCKED_NETWORK,
    OUTCOME_HOSTNAME_MISMATCH,
    OUTCOME_VALID,
    SslInspectionResult,
    inspect_certificate_tls,
    match_hostname_pattern,
    validate_exact_hostname,
)
from app.services.status_service import (
    STATUS_ACTIVE,
    STATUS_EXPIRED,
    STATUS_RENEWAL_PROGRESS,
    STATUS_RENEWAL_UPCOMING,
    STATUS_UNKNOWN,
    calculate_expiry_status,
)


class _DummyCursor:
    def execute(self, _sql, _params=()):
        self.rowcount = 1

    def fetchone(self):
        return {"id": 1}

    def close(self):
        pass


class _DummyConn:
    def cursor(self):
        return _DummyCursor()

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


class _DummyPool:
    def acquire(self):
        return _DummyConn()


class TestPhase42DomainSslMonitoring(unittest.TestCase):
    def test_domain_status_rules_exact_15_day_boundary_ist(self):
        today = dt.date(2026, 2, 10)
        self.assertEqual(calculate_expiry_status(None, threshold_days=15, reference_date=today)["status"], STATUS_UNKNOWN)
        self.assertEqual(
            calculate_expiry_status(dt.date(2026, 2, 26), threshold_days=15, reference_date=today)["status"],
            STATUS_ACTIVE,
        )
        self.assertEqual(
            calculate_expiry_status(dt.date(2026, 2, 25), threshold_days=15, reference_date=today)["status"],
            STATUS_RENEWAL_UPCOMING,
        )
        self.assertEqual(
            calculate_expiry_status(dt.date(2026, 2, 10), threshold_days=15, reference_date=today)["status"],
            STATUS_RENEWAL_UPCOMING,
        )
        self.assertEqual(
            calculate_expiry_status(dt.date(2026, 2, 9), threshold_days=15, reference_date=today)["status"],
            STATUS_EXPIRED,
        )
        self.assertEqual(
            calculate_expiry_status(
                dt.date(2026, 2, 9), renewal_in_progress=True, threshold_days=15, reference_date=today
            )["status"],
            STATUS_RENEWAL_PROGRESS,
        )

    def test_subdomain_is_not_treated_as_independent_domain(self):
        eligible, reason = is_root_domain_eligible("Subdomain", parent_domain_id=1)
        self.assertFalse(eligible)
        self.assertEqual(reason, "SKIPPED_SUBDOMAIN")
        eligible_root, _ = is_root_domain_eligible("Root Domain", parent_domain_id=None)
        self.assertTrue(eligible_root)

    def test_ssl_exact_hostname_and_private_ip_blocking(self):
        self.assertFalse(validate_exact_hostname("https://example.com").valid)
        self.assertFalse(validate_exact_hostname("127.0.0.1").valid)
        self.assertFalse(validate_exact_hostname("example.com:8443").valid)
        self.assertTrue(validate_exact_hostname("portal.example.com").valid)
        self.assertTrue(match_hostname_pattern("a.example.com", "*.example.com"))
        self.assertFalse(match_hostname_pattern("a.b.example.com", "*.example.com"))

        res = inspect_certificate_tls(
            "internal.example.com",
            resolver=lambda *_a, **_k: [(2, 1, 6, "", ("10.0.0.5", 443))],
        )
        self.assertEqual(res.check_status, OUTCOME_BLOCKED_NETWORK)
        self.assertFalse(res.hostname_verified)

    def test_domain_rdap_observation_queues_pending_without_overwriting_expiry(self):
        wb = {"id": "wb-1", "is_active": True, "state": "ACTIVE", "expires_at": dt.datetime(2026, 3, 1)}
        asset = {
            "id": 11,
            "asset_id": "AST-DOM-1",
            "domain_or_subdomain": "example.org",
            "asset_type": "Root Domain",
            "parent_domain_id": None,
            "domain_expiry_date": dt.date(2026, 6, 1),
            "domain_renewal_in_progress": False,
            "extra_fields_json": {},
            "expires_at": dt.datetime(2026, 3, 1),
        }

        class _FakeAdapter:
            name = "RDAP"

            def verify_domain_expiry(self, _host):
                return DomainVerificationResult(
                    status="VERIFIED",
                    source_name="RDAP",
                    verified_root_domain="example.org",
                    observed_expiry_date=dt.date(2027, 6, 1),
                )

        with (
            patch("app.services.domain_ssl_monitoring_mysql_service.WorkbookRepository") as wb_cls,
            patch("app.services.domain_ssl_monitoring_mysql_service.AssetRepository") as asset_cls,
            patch("app.services.domain_ssl_monitoring_mysql_service.MonitoringRepository") as mon_cls,
            patch("app.services.domain_ssl_monitoring_mysql_service.PendingUpdateRepository") as pend_cls,
        ):
            wb_cls.return_value.find_by_id.return_value = wb
            asset_cls.return_value.find_by_id.return_value = asset
            mon_cls.return_value.insert_observation_log.return_value = (101, True)
            pend_cls.return_value.list_by_asset_code.return_value = []
            pend_cls.return_value.create_pending_update.return_value = {"id": 55, "update_id": "UPD-DOM-AAAAAA"}

            out = check_domain_for_asset_mysql(
                _DummyPool(),
                workbook_id="wb-1",
                asset_pk=11,
                adapter=_FakeAdapter(),
                threshold_days=15,
            )
            self.assertEqual(out["check_status"], "VERIFIED")
            self.assertEqual(out["confidence_status"], "CONFIRMED")
            self.assertEqual(out["approved_domain_expiry_date"], "2026-06-01")
            self.assertEqual(out["observed_expiry_date"], "2027-06-01")
            self.assertEqual(out["pending_update_code"], "UPD-DOM-AAAAAA")
            asset_cls.return_value.update_approved_fields.assert_not_called()

    def test_unconfigured_domain_adapter_reports_unavailable(self):
        res = UnconfiguredDomainAdapter().verify_domain_expiry("example.com")
        self.assertEqual(res.status, "UNAVAILABLE")
        self.assertIsNone(res.observed_expiry_date)

    def test_ssl_check_keeps_domain_untouched_and_queues_pending_on_change(self):
        wb = {"id": "wb-1", "is_active": True, "state": "ACTIVE", "expires_at": dt.datetime(2026, 3, 1)}
        asset = {
            "id": 12,
            "asset_id": "AST-SSL-1",
            "domain_or_subdomain": "example.org",
            "ssl_hostname": "app.example.org",
            "ssl_expiry_date": dt.date(2026, 4, 1),
            "ssl_fingerprint": "AA:BB",
            "ssl_renewal_in_progress": False,
            "expires_at": dt.datetime(2026, 3, 1),
        }

        def fake_inspect(*_args, **_kwargs):
            return SslInspectionResult(
                hostname="app.example.org",
                check_status=OUTCOME_VALID,
                verification_result="TRUSTED_VALID",
                checked_at_utc=dt.datetime(2026, 2, 10, 4, 0, tzinfo=dt.timezone.utc),
                certificate_expiry_date=dt.date(2026, 12, 1),
                certificate_fingerprint="CC:DD",
                days_remaining=294,
                hostname_verified=True,
                hostname_coverage_status="EXACT_MATCH",
            )

        with (
            patch("app.services.domain_ssl_monitoring_mysql_service.WorkbookRepository") as wb_cls,
            patch("app.services.domain_ssl_monitoring_mysql_service.AssetRepository") as asset_cls,
            patch("app.services.domain_ssl_monitoring_mysql_service.MonitoringRepository") as mon_cls,
            patch("app.services.domain_ssl_monitoring_mysql_service.PendingUpdateRepository") as pend_cls,
        ):
            wb_cls.return_value.find_by_id.return_value = wb
            asset_cls.return_value.find_by_id.return_value = asset
            mon_cls.return_value.insert_observation_log.return_value = (102, True)
            pend_cls.return_value.list_by_asset_code.return_value = []
            pend_cls.return_value.create_pending_update.return_value = {"id": 56, "update_id": "UPD-SSL-BBBBBB"}

            out = check_ssl_for_asset_mysql(
                _DummyPool(),
                workbook_id="wb-1",
                asset_pk=12,
                inspector_fn=fake_inspect,
                threshold_days=15,
            )
            self.assertEqual(out["check_status"], OUTCOME_VALID)
            self.assertTrue(out["observed_change_detected"])
            self.assertEqual(out["verified_ssl_expiry_date"], "2026-04-01")
            update_args = asset_cls.return_value.update_approved_fields.call_args[0][2]
            self.assertNotIn("ssl_expiry_date", update_args)
            self.assertNotIn("domain_expiry_date", update_args)

    def test_ssl_mismatch_constant_distinct_from_expired(self):
        self.assertNotEqual(OUTCOME_HOSTNAME_MISMATCH, "EXPIRED")


if __name__ == "__main__":
    unittest.main()
