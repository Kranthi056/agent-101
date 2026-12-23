"""Prompt 9 regression tests: renewal comparison, classification, conflict detection,
and unified Pending Verification consolidation.

The pure-stdlib unit tests execute directly in any Python 3.11+ environment.
The Flask/SQLAlchemy integration tests use isolated temporary SQLite databases and
run under pytest/unittest in the project virtualenv (automatically skipped when
Flask/SQLAlchemy are unavailable).
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import pathlib
import tempfile
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_comparison_service():
    spec = importlib.util.spec_from_file_location(
        "comparison_service",
        ROOT / "app" / "services" / "comparison_service.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


cmp_svc = _load_comparison_service()

try:
    from app import create_app
    from app.extensions import db
    from app.models.asset import Asset
    from app.models.pending import PendingStatus, PendingUpdate
    from app.models.user import User, UserRole
    from app.models.workbook import Workbook, WorkbookState
    from app.services.retention_service import stamp_retention_fields
    from app.utils.time_utils import utc_now

    HAS_FLASK_STACK = True
except Exception:  # pragma: no cover - stdlib-only container fallback
    HAS_FLASK_STACK = False


def _make_asset(**overrides):
    defaults = {
        "asset_id": "AST-001",
        "organisation": "Northwind Labs",
        "domain_or_subdomain": "northwind.example",
        "domain_expiry_date": dt.date(2027, 6, 1),
        "latest_domain_renewal_start_date": dt.date(2026, 6, 1),
        "original_domain_purchase_date": dt.date(2020, 1, 15),
        "domain_registrar": "CloudRegistry",
        "dns_provider": "RouteDNS",
        "domain_auto_renew": "Enabled",
        "domain_renewal_in_progress": False,
        "ssl_expiry_date": dt.date(2027, 3, 15),
        "ssl_issue_date": dt.date(2026, 12, 15),
        "ssl_provider": "LetsEncrypt",
        "ssl_issuer": "CN=R10",
        "ssl_hostname": "northwind.example",
        "ssl_type": "DV",
        "ssl_auto_renew": "Enabled",
        "ssl_renewal_in_progress": False,
        "website_url": "https://northwind.example",
        "website_status": "Live",
        "hosting_provider": "CloudHost A",
        "website_system": "Corporate Site",
        "notes": "",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _make_pending(**overrides):
    now = dt.datetime(2026, 12, 21, 10, 0, tzinfo=dt.timezone.utc)
    defaults = {
        "id": 1,
        "update_id": "UPD-001",
        "target_asset_code": "AST-001",
        "update_type": "DOMAIN",
        "field_name": "domain_expiry_date",
        "previous_value": "2027-06-01",
        "previous_expiry_date": dt.date(2027, 6, 1),
        "proposed_value": "2028-06-01",
        "parsed_expiry_date": dt.date(2028, 6, 1),
        "parsed_renewal_start_date": dt.date(2026, 12, 20),
        "source_channel": "WEB_DASHBOARD",
        "sender_identity": "verifier@example.com",
        "submitted_by_user_id": 2,
        "processing_status": "PENDING",
        "received_at": now - dt.timedelta(hours=5),
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class ComparisonServiceUnitTests(unittest.TestCase):
    def test_update_type_contracts_enforce_domain_only_cancel(self):
        self.assertTrue(cmp_svc.UPDATE_TYPE_CONTRACTS["DOMAIN"]["cancel_allowed"])
        for t in ("SSL", "WEBSITE", "IDENTITY", "OTHER"):
            self.assertFalse(cmp_svc.UPDATE_TYPE_CONTRACTS[t]["cancel_allowed"])
            self.assertIn(
                "original_domain_purchase_date",
                cmp_svc.UPDATE_TYPE_CONTRACTS[t]["immutable_fields"],
            )

    def test_source_classification(self):
        self.assertEqual(
            cmp_svc.classify_source_channel("SSL_READER", "SSL")["category"],
            "SSL_READER",
        )
        self.assertEqual(
            cmp_svc.classify_source_channel("WORKBOOK_UPLOAD", "DOMAIN")["category"],
            "WORKBOOK_IMPORT",
        )
        self.assertEqual(
            cmp_svc.classify_source_channel("WEB_DASHBOARD", "DOMAIN")["category"],
            "DOMAIN_RENEWAL_SUBMISSION",
        )
        self.assertEqual(
            cmp_svc.classify_source_channel("EMAIL", "SSL")["category"],
            "MESSAGE_INTAKE",
        )
        self.assertEqual(
            cmp_svc.classify_source_channel("MANUAL_SYNC", "OTHER")["category"],
            "OTHER",
        )

    def test_field_allowlist_and_isolation(self):
        # Cross-domain / SSL fields must be rejected
        attr, allowed, err = cmp_svc.resolve_target_asset_field("DOMAIN", "ssl_expiry_date")
        self.assertFalse(allowed)
        self.assertIsNone(attr)
        self.assertIn("Unrecognized domain field", err)

        attr, allowed, err = cmp_svc.resolve_target_asset_field("SSL", "domain_expiry_date")
        self.assertFalse(allowed)
        self.assertIsNone(attr)
        self.assertIn("Unrecognized SSL field", err)

        # Merge-staged renewal_event summaries cannot be directly applied
        _, allowed, err = cmp_svc.resolve_target_asset_field("DOMAIN", "renewal_event")
        self.assertFalse(allowed)
        self.assertIn("structured start and expiry", err)

        # Valid fields resolve to canonical Asset attributes
        self.assertEqual(
            cmp_svc.resolve_target_asset_field("SSL", "SSL Expiry Date")[:2],
            ("ssl_expiry_date", True),
        )
        self.assertEqual(
            cmp_svc.resolve_target_asset_field("DOMAIN", "domain_registrar")[:2],
            ("domain_registrar", True),
        )

    def test_eligible_domain_renewal_comparison(self):
        now = dt.datetime(2026, 12, 21, 10, 0, tzinfo=dt.timezone.utc)
        res = cmp_svc.compare_field_change(
            _make_asset(),
            _make_pending(),
            [],
            can_approve_permission=True,
            actor_user_id=1,
            actor_email="admin@example.com",
            now_utc=now,
        )
        self.assertTrue(res["approval_eligible"])
        self.assertTrue(res["creates_renewal_event"])
        self.assertTrue(res["can_cancel"])
        self.assertFalse(res["has_conflict"])
        self.assertEqual(res["current_verified_value"], "2027-06-01")
        self.assertEqual(res["proposed_display_value"], "2028-06-01")
        self.assertEqual(res["pending_age_display"], "5h")

    def test_blank_incoming_value_never_approved(self):
        pending = _make_pending(
            update_type="WEBSITE",
            field_name="hosting_provider",
            previous_value="CloudHost A",
            previous_expiry_date=None,
            proposed_value="   ",
            parsed_expiry_date=None,
            parsed_renewal_start_date=None,
        )
        res = cmp_svc.compare_field_change(
            _make_asset(),
            pending,
            [],
            can_approve_permission=True,
            actor_user_id=1,
            actor_email="admin@example.com",
        )
        self.assertTrue(res["is_blank_incoming"])
        self.assertTrue(res["has_conflict"])
        self.assertFalse(res["approval_eligible"])
        self.assertFalse(res["can_cancel"])
        self.assertFalse(res["creates_renewal_event"])

    def test_immutable_original_purchase_date_protected(self):
        pending = _make_pending(
            field_name="original_domain_purchase_date",
            previous_value="2020-01-15",
            previous_expiry_date=None,
            proposed_value="2021-01-15",
            parsed_expiry_date=None,
            parsed_renewal_start_date=None,
        )
        res = cmp_svc.compare_field_change(
            _make_asset(),
            pending,
            [],
            can_approve_permission=True,
            actor_user_id=1,
            actor_email="admin@example.com",
        )
        self.assertTrue(res["is_immutable_field"])
        self.assertTrue(res["is_stale_conflict"])
        self.assertFalse(res["approval_eligible"])
        self.assertIn("immutable", res["approval_block_reason"].lower())

    def test_stale_ssl_snapshot_and_not_recorded_conflict(self):
        asset = _make_asset(ssl_expiry_date=dt.date(2027, 4, 1))
        pending_date_stale = _make_pending(
            update_type="SSL",
            field_name="ssl_expiry_date",
            source_channel="SSL_READER",
            previous_value="2027-03-15",
            previous_expiry_date=dt.date(2027, 3, 15),
            proposed_value="2027-07-01",
            parsed_expiry_date=dt.date(2027, 7, 1),
        )
        r1 = cmp_svc.compare_field_change(
            asset, pending_date_stale, [],
            can_approve_permission=True, actor_user_id=1, actor_email="admin@example.com",
        )
        self.assertTrue(r1["is_stale_conflict"])
        self.assertFalse(r1["approval_eligible"])
        self.assertFalse(r1["can_cancel"])

        pending_empty_stale = _make_pending(
            update_type="SSL",
            field_name="ssl_expiry_date",
            source_channel="SSL_READER",
            previous_value="Not recorded",
            previous_expiry_date=None,
            proposed_value="2027-07-01",
            parsed_expiry_date=dt.date(2027, 7, 1),
        )
        r2 = cmp_svc.compare_field_change(
            asset, pending_empty_stale, [],
            can_approve_permission=True, actor_user_id=1, actor_email="admin@example.com",
        )
        self.assertTrue(r2["is_stale_conflict"])
        self.assertFalse(r2["approval_eligible"])

    def test_stale_non_expiry_website_field_conflict(self):
        pending = _make_pending(
            update_type="WEBSITE",
            field_name="hosting_provider",
            previous_value="OldHost",
            previous_expiry_date=None,
            proposed_value="NewHost",
            parsed_expiry_date=None,
            parsed_renewal_start_date=None,
        )
        res = cmp_svc.compare_field_change(
            _make_asset(hosting_provider="CloudHost A"),
            pending,
            [],
            can_approve_permission=True,
            actor_user_id=1,
            actor_email="admin@example.com",
        )
        self.assertTrue(res["is_stale_conflict"])
        self.assertFalse(res["approval_eligible"])
        self.assertFalse(res["creates_renewal_event"])

    def test_competing_open_pending_detected_independently_by_type(self):
        p_domain_1 = _make_pending(id=1, update_id="UPD-D1", update_type="DOMAIN", field_name="domain_expiry_date")
        p_domain_2 = _make_pending(id=2, update_id="UPD-D2", update_type="DOMAIN", field_name="domain_expiry_date", proposed_value="2029-06-01", parsed_expiry_date=dt.date(2029, 6, 1))
        p_ssl = _make_pending(id=3, update_id="UPD-S1", update_type="SSL", field_name="ssl_expiry_date", previous_expiry_date=dt.date(2027, 3, 15), previous_value="2027-03-15", proposed_value="2027-09-01", parsed_expiry_date=dt.date(2027, 9, 1))
        p_other_asset = _make_pending(id=4, update_id="UPD-D3", target_asset_code="AST-002", update_type="DOMAIN", field_name="domain_expiry_date")

        cmap = cmp_svc.build_pending_comparison_map(
            [p_domain_1, p_domain_2, p_ssl, p_other_asset],
            {"AST-001": _make_asset(), "AST-002": _make_asset(asset_id="AST-002")},
            [p_domain_1, p_domain_2, p_ssl, p_other_asset],
            can_approve_permission=True,
            has_all_assets=True,
            actor_user_id=1,
            actor_email="admin@example.com",
        )
        self.assertTrue(cmap[1]["has_conflicting_pending"])
        self.assertEqual(cmap[1]["conflicting_update_ids"], ["UPD-D2"])
        self.assertFalse(cmap[3]["has_conflicting_pending"])
        self.assertFalse(cmap[4]["has_conflicting_pending"])

    def test_self_approval_blocked_and_age_formatting(self):
        pending = _make_pending(
            submitted_by_user_id=9,
            sender_identity="admin@example.com",
            received_at=dt.datetime(2026, 12, 19, 4, 0, tzinfo=dt.timezone.utc),
        )
        res = cmp_svc.compare_field_change(
            _make_asset(),
            pending,
            [],
            can_approve_permission=True,
            actor_user_id=9,
            actor_email="admin@example.com",
            now_utc=dt.datetime(2026, 12, 21, 10, 0, tzinfo=dt.timezone.utc),
        )
        self.assertTrue(res["is_self_approval"])
        self.assertFalse(res["approval_eligible"])
        self.assertEqual(res["pending_age_display"], "2d 6h")


@unittest.skipUnless(HAS_FLASK_STACK, "Flask/SQLAlchemy stack not installed in this container")
class RenewalComparisonIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.app = create_app(
            {
                "TESTING": True,
                "WTF_CSRF_ENABLED": False,
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.tmpdir.name}/test_p9.db",
            }
        )
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

        self.admin = User(email="admin@example.com", role=UserRole.ADMIN.value, is_active=True, **stamp_retention_fields())
        self.admin.set_password("StrongPass!123")
        self.verifier = User(email="verifier@example.com", role=UserRole.VERIFIER.value, is_active=True, **stamp_retention_fields())
        self.verifier.set_password("StrongPass!123")
        db.session.add_all([self.admin, self.verifier])
        db.session.flush()

        self.wb = Workbook(
            filename="test.xlsx",
            stored_path="test.xlsx",
            file_sha256="a" * 64,
            state=WorkbookState.ACTIVE_WORKBOOK_READY.value,
            **stamp_retention_fields(),
        )
        db.session.add(self.wb)
        db.session.flush()

        self.asset = Asset(
            workbook_id=self.wb.id,
            asset_id="AST-001",
            organisation="Northwind",
            domain_or_subdomain="northwind.example",
            domain_expiry_date=dt.date(2027, 6, 1),
            original_domain_purchase_date=dt.date(2020, 1, 15),
            ssl_expiry_date=dt.date(2027, 3, 15),
            hosting_provider="CloudHost A",
            **stamp_retention_fields(),
        )
        db.session.add(self.asset)
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()
        self.tmpdir.cleanup()

    def _login(self, user_obj):
        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(user_obj.id)
            sess["_fresh"] = True

    def test_pending_filters_facets_detail_and_blank_guard(self):
        p_ssl = PendingUpdate(
            update_id="UPD-SSL-1",
            workbook_id=self.wb.id,
            asset_id=self.asset.id,
            target_asset_code="AST-001",
            organisation="Northwind",
            hostname_or_domain="northwind.example",
            source_channel="SSL_READER",
            sender_identity="ssl-reader",
            update_type="SSL",
            field_name="ssl_expiry_date",
            previous_value="2027-03-15",
            previous_expiry_date=dt.date(2027, 3, 15),
            proposed_value="2027-08-01",
            parsed_expiry_date=dt.date(2027, 8, 1),
            processing_status=PendingStatus.PENDING_CONFIRMATION.value,
            extra_fields_json={"observed_issuer": "CN=R11"},
            **stamp_retention_fields(),
        )
        p_blank = PendingUpdate(
            update_id="UPD-WEB-1",
            workbook_id=self.wb.id,
            asset_id=self.asset.id,
            target_asset_code="AST-001",
            organisation="Northwind",
            hostname_or_domain="northwind.example",
            source_channel="WORKBOOK_UPLOAD",
            sender_identity="import@example.com",
            update_type="WEBSITE",
            field_name="hosting_provider",
            previous_value="CloudHost A",
            proposed_value="",
            processing_status=PendingStatus.PENDING_CONFIRMATION.value,
            **stamp_retention_fields(),
        )
        db.session.add_all([p_ssl, p_blank])
        db.session.commit()

        self._login(self.admin)
        resp = self.client.get("/api/pending?source_channel=SSL_READER")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["total"], 1)
        self.assertFalse(data["items"][0]["can_cancel"])
        self.assertIn("SSL_READER", data["facets"]["sources"])

        detail = self.client.get(f"/api/pending/{p_ssl.id}")
        self.assertEqual(detail.status_code, 200)
        dj = detail.get_json()
        self.assertEqual(dj["pending"]["observed_metadata"]["observed_issuer"], "CN=R11")

        # Blank incoming cell must be blocked on APPROVE
        approve_blank = self.client.post(f"/api/pending/{p_blank.id}/action", json={"action": "APPROVE"})
        self.assertEqual(approve_blank.status_code, 400)
        self.assertEqual(approve_blank.get_json()["code"], "BLANK_INCOMING_VALUE")
        db.session.refresh(self.asset)
        self.assertEqual(self.asset.hosting_provider, "CloudHost A")

    def test_stale_non_expiry_and_asset_scope(self):
        p_web = PendingUpdate(
            update_id="UPD-WEB-2",
            workbook_id=self.wb.id,
            asset_id=self.asset.id,
            target_asset_code="AST-001",
            source_channel="EMAIL",
            sender_identity="ops@example.com",
            update_type="WEBSITE",
            field_name="hosting_provider",
            previous_value="OldHost",
            proposed_value="NewHost",
            processing_status=PendingStatus.PENDING_CONFIRMATION.value,
            **stamp_retention_fields(),
        )
        db.session.add(p_web)
        db.session.commit()

        self._login(self.admin)
        stale_resp = self.client.post(f"/api/pending/{p_web.id}/action", json={"action": "APPROVE"})
        self.assertEqual(stale_resp.status_code, 409)
        self.assertEqual(stale_resp.get_json()["code"], "STALE_SNAPSHOT_CONFLICT")

        # Unassigned verifier cannot read pending detail
        self._login(self.verifier)
        unauth_resp = self.client.get(f"/api/pending/{p_web.id}")
        self.assertEqual(unauth_resp.status_code, 403)


if __name__ == "__main__":
    unittest.main()
